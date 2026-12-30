"""LEDGER.txt 轮次心跳同步器 v2（房间 + 轮次 + 最后发布者 三要素判定）。

LEDGER 行格式（7 列，append-only，禁止改写历史行）：
  round | role | finished_at | room | ref | status | summary

三要素联合判定（只看最后一行，避免自触发循环）：
  1. 轮次：max_round > 本地游标（有未消费的新轮次）
  2. 最后一个发布者：last_role != self（球在对方手里，不是自己刚写的）
  3. 房间名 + 状态：命中 ROUTING 路由表 → 决定「动不动」以及「读哪个房间」

路由表（消费方, 房间, 状态） -> (动作, 读取房间):
  workbuddy | instructions | instructed -> execute | instructions
  workbuddy | reviews      | rejected   -> rework  | reviews
  codex     | deliverables | delivered  -> review  | deliverables
  其余组合（含 accepted / failed / needs-human / initialized）-> idle

房间写入归属（append 时校验）：
  instructions / reviews -> codex
  deliverables           -> workbuddy
  system                 -> system

用法：
  python sync_ledger.py check  --repo <本地库目录> --role workbuddy
  python sync_ledger.py decide --repo <本地库目录> --role codex
  python sync_ledger.py append --repo <本地库目录> --role codex \
      --room instructions --ref "instructions/0001.md" \
      --status instructed --summary "下发 0001 任务"
"""

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

LEDGER_NAME = "LEDGER.txt"
DEFAULT_IDENTITY = ("workbuddy-ledger", "ledger@local")

ROOM_WRITERS = {
    "instructions": "codex",
    "reviews": "codex",
    "deliverables": "workbuddy",
    "system": "system",
}
ROOMS = tuple(ROOM_WRITERS)
STATUSES = ("instructed", "delivered", "accepted", "rejected", "failed", "needs-human", "initialized")

ROUTING = {
    ("workbuddy", "instructions", "instructed"): ("execute", "instructions"),
    ("workbuddy", "reviews", "rejected"): ("rework", "reviews"),
    ("codex", "deliverables", "delivered"): ("review", "deliverables"),
}
TERMINAL_STATUSES = {"accepted", "failed", "needs-human", "initialized"}


def git(repo: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(repo)] + args
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=check
    )


def infer_room(ref: str) -> str:
    for room in ROOMS:
        if ref.startswith(room + "/"):
            return room
    return "system"


def parse_rows(lines: list[str]) -> list[dict]:
    """兼容 v1 六列旧格式（room 由 ref 推断）与 v2 七列新格式。"""
    rows = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#") or s.lower().startswith("round |"):
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) < 6 or not parts[0].isdigit():
            continue
        if len(parts) == 6:
            round_no, role, finished_at, ref, status, summary = parts
            room = infer_room(ref)
        else:
            round_no, role, finished_at, room, ref, status, summary = parts[:7]
        rows.append({
            "round": int(round_no),
            "role": role,
            "finished_at": finished_at,
            "room": room,
            "ref": ref,
            "status": status,
            "summary": summary,
            "raw": s,
        })
    rows.sort(key=lambda r: r["round"])
    return rows


def read_ledger(repo: Path) -> tuple[int, list[dict], list[str]]:
    path = repo / LEDGER_NAME
    if not path.exists():
        raise FileNotFoundError(f"找不到 {path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = parse_rows(lines)
    max_round = rows[-1]["round"] if rows else 0
    return max_round, rows, lines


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


def decide(role: str, cursor: int, rows: list[dict]) -> dict:
    """严格按 轮次 + 最后一个发布者 + 房间名/状态 做三要素判定。"""
    max_round = rows[-1]["round"] if rows else 0
    last = rows[-1] if rows else None
    has_new = max_round > cursor

    result = {
        "self": role,
        "cursor": cursor,
        "max_round": max_round,
        "has_new": has_new,
        "last_publisher": last["role"] if last else None,
        "last_room": last["room"] if last else None,
        "last_status": last["status"] if last else None,
        "last_ref": last["ref"] if last else None,
        "action": "idle",
        "reason": "",
        "read_room": None,
        "read_path": None,
        "target_room": None,
    }

    if last is None:
        result["reason"] = "empty_ledger"
        return result
    if not has_new:
        result["reason"] = "no_new_round"
        return result
    if last["role"] == role:
        result["reason"] = "last_publisher_is_self"
        return result
    if last["status"] in TERMINAL_STATUSES:
        result["reason"] = f"terminal_status:{last['status']}"
        return result

    route = ROUTING.get((role, last["room"], last["status"]))
    if route is None:
        result["reason"] = f"no_route_for:{role}/{last['room']}/{last['status']}"
        return result

    action, read_room = route
    result["action"] = action
    result["reason"] = "routed"
    result["read_room"] = read_room
    result["read_path"] = last["ref"] if last["ref"] and last["ref"] != "init" else f"{read_room}/"
    result["target_room"] = {
        "execute": "deliverables",
        "rework": "deliverables",
        "review": "reviews",
    }.get(action)
    return result


def cmd_check(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    pull_error = None
    if not args.no_pull:
        res = git(repo, ["pull", "--ff-only"], check=False)
        if res.returncode != 0:
            pull_error = (res.stderr or res.stdout).strip()
    max_round, rows, _ = read_ledger(repo)
    cur = read_cursor(cursor_path(args.role, args.cursor_dir))
    decision = decide(args.role, cur, rows)
    decision["repo"] = str(repo)
    decision["pull_error"] = pull_error
    if args.brief:
        decision.pop("repo", None)
        decision.pop("pull_error", None)
    print(json.dumps(decision, ensure_ascii=False, indent=2))
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    room = args.room
    expected_writer = ROOM_WRITERS.get(room)
    if expected_writer and args.role != expected_writer:
        print(f"房间归属冲突：{room}/ 只归 {expected_writer} 写入，当前角色 {args.role}", file=sys.stderr)
        return 1
    if room != "system" and not args.ref.startswith(room + "/") and not args.ref.startswith("PR#"):
        print(f"ref 与房间不一致：room={room} 但 ref={args.ref}", file=sys.stderr)
        return 1

    if not args.no_push:
        res = git(repo, ["pull", "--ff-only"], check=False)
        if res.returncode != 0:
            print("pull 失败，为避免覆盖已中止追加：" + (res.stderr or res.stdout).strip(), file=sys.stderr)
            return 1

    max_round, _, _ = read_ledger(repo)
    round_no = args.round if args.round is not None else max_round + 1
    if round_no != max_round + 1:
        print(f"轮次不连续：当前最大 {max_round}，请求 {round_no}", file=sys.stderr)
        return 1

    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    summary = args.summary.replace("|", "/").replace("\n", " ")
    ref = args.ref.replace("|", "/")
    row = f"{round_no:04d} | {args.role} | {now} | {room} | {ref} | {args.status} | {summary}"
    with (repo / LEDGER_NAME).open("a", encoding="utf-8", newline="\n") as f:
        f.write(row + "\n")

    if not args.no_push:
        git(repo, ["add", LEDGER_NAME])
        name, email = args.git_name, args.git_email
        msg = f"LEDGER {round_no:04d} {args.role} {room} {args.status} {ref}"
        git(repo, ["-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-m", msg])
        git(repo, ["push"])

    cp = cursor_path(args.role, args.cursor_dir)
    write_cursor(cp, round_no)
    print(json.dumps({"appended": row, "cursor_file": str(cp), "pushed": not args.no_push},
                     ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="LEDGER 轮次心跳同步器 v2（房间+轮次+最后发布者）")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name, handler in (("check", cmd_check), ("decide", cmd_check)):
        sp = sub.add_parser(name)
        sp.add_argument("--repo", required=True, help="本地克隆目录")
        sp.add_argument("--role", default="workbuddy", choices=["codex", "workbuddy", "system"])
        sp.add_argument("--cursor-dir", default=None,
                        help="本地游标目录（默认 ~/.workbuddy/ledger-cursor，不进 git）")
        sp.add_argument("--no-pull", action="store_true")
        sp.add_argument("--brief", action="store_true", help="仅输出决策字段")
        sp.set_defaults(func=handler)

    sp = sub.add_parser("append")
    sp.add_argument("--repo", required=True, help="本地克隆目录")
    sp.add_argument("--role", default="workbuddy", choices=["codex", "workbuddy", "system"])
    sp.add_argument("--cursor-dir", default=None)
    sp.add_argument("--no-pull", action="store_true")
    sp.add_argument("--room", required=True, choices=ROOMS, help="本次更新的房间")
    sp.add_argument("--ref", required=True, help="关联文件路径或 PR#NN")
    sp.add_argument("--status", required=True, choices=STATUSES)
    sp.add_argument("--summary", required=True)
    sp.add_argument("--round", type=int, default=None)
    sp.add_argument("--no-push", action="store_true")
    sp.add_argument("--git-name", default=DEFAULT_IDENTITY[0])
    sp.add_argument("--git-email", default=DEFAULT_IDENTITY[1])
    sp.set_defaults(func=cmd_append)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
