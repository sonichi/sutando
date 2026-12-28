#!/usr/bin/env python3
"""room-watch's per-room record: whether this agent watches a room, and its reply budget there.

The record lives in <workspace>/state/room-watch.json, one entry per room id. It is a cache
of what the room says (room.watch.read, or the agent's own card from room.agent_policy.read),
never a grant: watching changes what the agent sees, not what a sender may make it do.

Usage:
  watch_state.py status    --room <id> [--max-age 1800]
      prints `watching`, `not_watching`, or `unknown` (no record, or older than --max-age s)
  watch_state.py record    --room <id> --agent <mxid> --source watch|policy   # Action result JSON on stdin
      prints the verdict it stored
  watch_state.py forget    --room <id>
      drops the watch verdict only; the room's reply history stays
  watch_state.py may-reply --room <id> --sender-kind human|agent [--window 600] [--agent-window 3600]
      prints `reply` (exit 0, and the reply is reserved under the lock) or `hold: <why>` (exit 3)
  watch_state.py replied   --room <id> --sender-kind human|agent
      notes that an unaddressed message in the room was answered just now
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from file_lock import locked_file  # noqa: E402
from workspace_default import status_path, write_status  # noqa: E402

STATE_NAME = "room-watch.json"
HOLD = 3
WATCH_FIELDS = ("watching", "source", "checked_at", "event_id")


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update(workspace: Optional[Path], room: str, change) -> dict:
    """Apply change(entry) to one room's entry under the file lock; returns the new entry."""
    path = status_path(STATE_NAME, workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(STATE_NAME + ".lock")):
        data = _load(path)
        entry = data.get(room) if isinstance(data.get(room), dict) else {}
        entry = change(dict(entry))
        if entry is None:
            data.pop(room, None)
        else:
            data[room] = entry
        write_status(STATE_NAME, data, workspace)
    return entry or {}


def _entry(workspace: Optional[Path], room: str) -> dict:
    entry = _load(status_path(STATE_NAME, workspace)).get(room)
    return entry if isinstance(entry, dict) else {}


def watching_from_result(result, agent: str, source: str) -> bool:
    """The verdict one Action result gives for `agent`; anything unreadable is not watching."""
    if isinstance(result, dict) and isinstance(result.get("result"), dict):
        result = result["result"]
    if not isinstance(result, dict):
        return False
    if source == "watch":
        watchers = result.get("watchers")
        return isinstance(watchers, list) and any(
            isinstance(w, dict) and w.get("member") == agent and w.get("kind") == "agent"
            for w in watchers)
    card = result.get("card")
    if not isinstance(card, dict) or result.get("agent") not in (None, agent):
        return False
    # A quiet watch is `watchMode: observe` alone, whatever the card's trigger says.
    return card.get("watchMode") == "observe" or (card.get("trigger") == "always" and card.get("visibility") == "all")


def status(workspace: Optional[Path], room: str, max_age: float, now: float) -> str:
    entry = _entry(workspace, room)
    checked = entry.get("checked_at")
    if not isinstance(checked, (int, float)) or now - checked > max_age or "watching" not in entry:
        return "unknown"
    return "watching" if entry["watching"] is True else "not_watching"


def record(workspace: Optional[Path], room: str, agent: str, source: str, result, now: float) -> str:
    verdict = watching_from_result(result, agent, source)
    inner = result.get("result") if isinstance(result, dict) and isinstance(result.get("result"), dict) else result
    event_id = inner.get("event_id") if isinstance(inner, dict) and source == "watch" else None

    def change(entry):
        entry.update(watching=verdict, source=source, checked_at=now)
        entry["event_id"] = event_id if isinstance(event_id, str) else None
        return entry
    _update(workspace, room, change)
    return "watching" if verdict else "not_watching"


def forget(workspace: Optional[Path], room: str) -> None:
    def change(entry):
        for field in WATCH_FIELDS:
            entry.pop(field, None)
        return entry or None
    _update(workspace, room, change)


def _hold_reason(entry: dict, sender_kind: str, window: float, agent_window: float,
                 now: float) -> Optional[str]:
    last = entry.get("last_reply_at")
    if isinstance(last, (int, float)):
        if now - last < window:
            return f"replied in this room {int(now - last)}s ago; batch into the next reply"
        if (sender_kind == "agent" and entry.get("last_reply_to") == "agent"
                and now - last < agent_window):
            return "last unaddressed reply here answered an agent; no agent-to-agent chain"
    return None


def may_reply(workspace: Optional[Path], room: str, sender_kind: str, window: float,
              agent_window: float, now: float) -> Optional[str]:
    """None when an unaddressed reply may go out now (and reserve it), else why it is held."""
    verdict = []

    def change(entry):
        why = _hold_reason(entry, sender_kind, window, agent_window, now)
        verdict.append(why)
        if why is None:
            entry.update(last_reply_at=now, last_reply_to=sender_kind)
        return entry
    _update(workspace, room, change)
    return verdict[0]


def replied(workspace: Optional[Path], room: str, sender_kind: str, now: float) -> None:
    def change(entry):
        entry.update(last_reply_at=now, last_reply_to=sender_kind)
        return entry
    _update(workspace, room, change)


def _main(argv, workspace: Optional[Path] = None, now: Optional[float] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--room", required=True)
    s.add_argument("--max-age", type=float, default=1800)
    r = sub.add_parser("record")
    r.add_argument("--room", required=True)
    r.add_argument("--agent", required=True)
    r.add_argument("--source", choices=("watch", "policy"), required=True)
    f = sub.add_parser("forget")
    f.add_argument("--room", required=True)
    m = sub.add_parser("may-reply")
    m.add_argument("--room", required=True)
    m.add_argument("--sender-kind", choices=("human", "agent"), required=True)
    m.add_argument("--window", type=float, default=600)
    m.add_argument("--agent-window", type=float, default=3600)
    d = sub.add_parser("replied")
    d.add_argument("--room", required=True)
    d.add_argument("--sender-kind", choices=("human", "agent"), required=True)
    args = ap.parse_args(argv)
    now = time.time() if now is None else now

    if args.cmd == "status":
        print(status(workspace, args.room, args.max_age, now))
    elif args.cmd == "record":
        try:
            result = json.loads(sys.stdin.read() or "null")
        except ValueError:
            result = None
        print(record(workspace, args.room, args.agent, args.source, result, now))
    elif args.cmd == "forget":
        forget(workspace, args.room)
    elif args.cmd == "may-reply":
        why = may_reply(workspace, args.room, args.sender_kind, args.window, args.agent_window, now)
        print("reply" if why is None else f"hold: {why}")
        return 0 if why is None else HOLD
    elif args.cmd == "replied":
        replied(workspace, args.room, args.sender_kind, now)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
