#!/usr/bin/env python3
"""room-observe's queue of notes for the owner: at most one DM per room per ten minutes, each message once.

The record lives in <workspace>/state/room-observe.json, one entry per room id. Whether the agent observes a
room is the platform's to say, on each task (`watch_mode: observe`); there is no switch here.

Usage:
  observe_state.py classify  --task-file <task> --owner <mxid> [--owner-name <name>]...
                           [--answered] [--needs-input <why>]
      prints `report: <reason>` (exit 0) or `[no-send]` (exit 3)
  observe_state.py report    --room <id> --event <event id> --reason <reason> --summary <text>
                           [--sender <name>] [--link <url>] [--window 600] [--lease 300]
      queues one item for the owner's DM. Prints the batch claimed for sending now as JSON
      (exit 0), or `duplicate` or `batched: <why>` (exit 3)
  observe_state.py flush     [--room <id>] [--window 600] [--lease 300]
      asks after every DM handed over and not confirmed yet, then claims each room's due batch and
      prints it as one JSON line (exit 0), or nothing (exit 3)
  observe_state.py deliver   --claim <id> --title <one line>
      hands the batch to the owner's DM (src/owner_notice.py). Prints `delivered <n>` (exit 0) once
      the DM has its receipt, `queued: ...` while it has none, or why it was refused (exit 3)

How a batch is handed over, asked after and set aside: src/room_observe.py, which holds the queue and the
rules; this is its command line for the agent.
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
import owner_notice  # noqa: E402,F401

from room_observe import (  # noqa: E402,F401
    DM_WINDOW, LEASE, REASONS, StateCorrupt, _ask_after, _close, bound_owner, deliver, flush, owner_watch_reason,
    reason_to_report, report, settle)

HOLD = 3


def _main(argv, workspace: Optional[Path] = None, now: Optional[float] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("classify")
    c.add_argument("--task-file", required=True)
    c.add_argument("--owner", default="")
    c.add_argument("--owner-name", action="append", default=[])
    c.add_argument("--answered", action="store_true")
    c.add_argument("--needs-input", default=None)
    p = sub.add_parser("report")
    p.add_argument("--room", required=True)
    p.add_argument("--event", required=True)
    p.add_argument("--reason", choices=REASONS, required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--sender", default="")
    p.add_argument("--link", default="")
    p.add_argument("--window", type=float, default=DM_WINDOW)
    p.add_argument("--lease", type=float, default=LEASE)
    fl = sub.add_parser("flush")
    fl.add_argument("--room", default=None)
    fl.add_argument("--window", type=float, default=DM_WINDOW)
    fl.add_argument("--lease", type=float, default=LEASE)
    dv = sub.add_parser("deliver")
    dv.add_argument("--claim", required=True)
    dv.add_argument("--title", required=True)
    args = ap.parse_args(argv)
    now = time.time() if now is None else now
    try:
        return _dispatch(args, workspace, now)
    except StateCorrupt as e:
        print(f"state unreadable, so nothing is queued or sent: {e}")
        return HOLD


def _dispatch(args, workspace: Optional[Path], now: float) -> int:
    if args.cmd == "classify":
        try:
            text = Path(args.task_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            print("[no-send]")
            return HOLD
        why = reason_to_report(workspace, text, args.owner_name, args.answered, args.needs_input,
                               now=now, owner=args.owner, log=lambda line: print(line, file=sys.stderr))
        print("[no-send]" if why is None else f"report: {why}")
        return HOLD if why is None else 0
    elif args.cmd == "report":
        item = {"event": args.event, "reason": args.reason, "summary": args.summary[:500],
                "sender": args.sender[:120], "link": args.link[:500], "at": now,
                "owner": bound_owner(workspace, args.room, args.event)}
        settle(workspace, args.room, now)
        batch, why = report(workspace, args.room, item, args.window, now, args.lease)
        if batch is None:
            print(why)
            return HOLD
        print(json.dumps(batch, ensure_ascii=False))
    elif args.cmd == "flush":
        settle(workspace, args.room, now)
        batches = flush(workspace, args.room, args.window, now, args.lease)
        for b in batches:
            print(json.dumps(b, ensure_ascii=False))
        return 0 if batches else HOLD
    elif args.cmd == "deliver":
        verdict = deliver(workspace, args.claim, args.title, now)
        print(verdict)
        return 0 if verdict.startswith("delivered") else HOLD
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
