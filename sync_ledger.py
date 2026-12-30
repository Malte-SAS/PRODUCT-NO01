"""LEDGER.txt 轮次心跳同步器（标准库实现，可重复运行）。

用法：
  python sync_ledger.py check  --repo <本地库目录> --role workbuddy
  python sync_ledger.py append --repo <本地库目录> --role workbuddy \
      --ref "PR#42" --status delivered --summary "完成 CRF 映射底稿"
  python sync_ledger.py append --repo <本地库目录> --role codex \
      --ref "instructions/0001.md" --status instructed --summary "下发任务" --no-push

设计要点：
  - LEDGER.txt 仅追加，不改写历史行；轮次号取当前最大轮次 + 1
  - 游标存在 repo 外的 .cursor/<role>.txt，避免被 git 跟踪
  - check 只输出 JSON，不改任何文件；append 成功并 push 后才更新游标
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

LEDGER_NAME = "LEDGER.txt"
DEFAULT_IDENTITY = ("workbuddy-ledger", "ledger@local")


def git(repo: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(repo)] + args
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=check
    )


def read_ledger(repo: Path) -> tuple[int, list[str]]:
    path = repo / LEDGER_NAME
    if not path.exists():
        raise FileNotFoundError(f"找不到 {path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    max_round = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.lower().startswith("round |"):
            continue
        first = line.split("|", 1)[0].strip()
        if first.isdigit():
            max_round = max(max_round, int(first))
    return max_round, lines


def cursor_path(role: str, cursor_dir: str | None) -> Path:
    base = Path(cursor_dir).resolve() if cursor_dir else Path.home() / ".workbuddy" / "ledger-cursor"
    return base / f"{role}.txt"


def read_cursor(path: Path) -> int:
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    return int(text) if text.isdigit() else 0


def write_cursor(path: Path, round_no: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{round_no}\n", encoding="utf-8")


def cmd_check(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    pull_error = None
    if not args.no_pull:
        res = git(repo, ["pull", "--ff-only"], check=False)
        if res.returncode != 0:
            pull_error = (res.stderr or res.stdout).strip()
    max_round, lines = read_ledger(repo)
    cur = read_cursor(cursor_path(args.role, args.cursor_dir))
    new_lines = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#") or s.lower().startswith("round |"):
            continue
        first = s.split("|", 1)[0].strip()
        if first.isdigit() and cur < int(first) <= max_round:
            new_lines.append(s)
    print(json.dumps({
        "repo": str(repo),
        "role": args.role,
        "cursor": cur,
        "max_round": max_round,
        "has_new": max_round > cur,
        "new_lines": new_lines,
        "pull_error": pull_error,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not args.no_push:
        res = git(repo, ["pull", "--ff-only"], check=False)
        if res.returncode != 0:
            print("pull 失败，为避免覆盖已中止追加：" + (res.stderr or res.stdout).strip(), file=sys.stderr)
            return 1

    max_round, _ = read_ledger(repo)
    round_no = args.round if args.round is not None else max_round + 1
    if round_no != max_round + 1:
        print(f"轮次不连续：当前最大 {max_round}，请求 {round_no}", file=sys.stderr)
        return 1

    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    summary = args.summary.replace("|", "/").replace("\n", " ")
    row = f"{round_no:04d} | {args.role} | {now} | {args.ref} | {args.status} | {summary}"
    with (repo / LEDGER_NAME).open("a", encoding="utf-8", newline="\n") as f:
        f.write(row + "\n")

    if not args.no_push:
        git(repo, ["add", LEDGER_NAME])
        name, email = args.git_name, args.git_email
        msg = f"LEDGER {round_no:04d} {args.role} {args.status} {args.ref}"
        git(repo, ["-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-m", msg])
        git(repo, ["push"])

    cp = cursor_path(args.role, args.cursor_dir)
    write_cursor(cp, round_no)
    print(json.dumps({"appended": row, "cursor_file": str(cp), "pushed": not args.no_push},
                     ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="LEDGER 轮次心跳同步器")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name, handler in (("check", cmd_check), ("append", cmd_append)):
        sp = sub.add_parser(name)
        sp.add_argument("--repo", required=True, help="本地克隆目录")
        sp.add_argument("--role", default="workbuddy", choices=["codex", "workbuddy", "system"])
        sp.add_argument("--cursor-dir", default=None,
                        help="本地游标目录（默认 ~/.workbuddy/ledger-cursor，不进 git）")
        sp.add_argument("--no-pull", action="store_true")
        if name == "append":
            sp.add_argument("--ref", required=True, help="关联 instructions/NNNN.md 或 PR#NN")
            sp.add_argument("--status", required=True,
                            choices=["instructed", "delivered", "accepted", "rejected", "failed", "needs-human"])
            sp.add_argument("--summary", required=True)
            sp.add_argument("--round", type=int, default=None)
            sp.add_argument("--no-push", action="store_true")
            sp.add_argument("--git-name", default=DEFAULT_IDENTITY[0])
            sp.add_argument("--git-email", default=DEFAULT_IDENTITY[1])
        sp.set_defaults(func=handler)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
