#!/usr/bin/env python3
"""agent-glance's local interface: read the events, and answer a question.

    glance.py show [--agent ID]                     the events as JSON, one agent per item
    glance.py show --socket PATH --pane %N          the raw lines of an agent that has no record
    glance.py answer QUESTION PICK [PICK ...]       one PICK per part asked; join several with a comma

`answer` exits 0 when the agent's own report confirmed the answer, 3 when it was sent and not confirmed, 1 when not sent.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import glance_state as gs

EXIT = {"applied": 0, "sent": 3}


def events(root: Path) -> "list[dict]":
    records = [r for r in map(gs.load, sorted(Path(root).glob("*.json"))) if r]
    return [gs.event(r) for r in records]


def answer(root: Path, question: str, picks: "list[list[str]]", *, wait_s: float = 5.0, gone=gs.dialog_gone,
           clock=time.monotonic, sleep=time.sleep, allowed=None) -> str:
    """Give one answer and follow it for up to `wait_s`; a key of glance_state.SAID."""
    if not gs.answers_enabled():
        return "terminal"
    for path in Path(root).glob("*.json"):
        rec = gs.load(path)
        if rec is None or question not in ([q["id"] for q in rec["questions"]] + [(rec["answer"] or {}).get("question")]):
            continue
        q = next((x for x in rec["questions"] if x["id"] == question), None)
        if q and not q["given"] and rec["pane"] and gone(rec["pane"]):
            gs.update(path, lambda r: gs.withdraw(r, question))
            return "gone"

        def give(r):
            # A disconnect or loss of eligibility during the dialog check withdraws a pending tap.
            if allowed is not None and not allowed():
                return "gone"
            return gs.answer(r, question, picks, time.time())

        said, until = gs.update(path, give), clock() + wait_s
        while said == "sent" and clock() < until:
            sleep(0.1)
            done = (gs.load(path) or {}).get("answer") or {}
            if done.get("question") != question:
                break
            said = done["state"]
        return said or "gone"
    return "gone"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="glance")
    sub = ap.add_subparsers(dest="do", required=True)
    show = sub.add_parser("show")
    show.add_argument("--agent")
    show.add_argument("--socket")
    show.add_argument("--pane")
    give = sub.add_parser("answer")
    give.add_argument("question")
    give.add_argument("picks", nargs="+")
    a = ap.parse_args(argv)
    if not gs.glance_enabled():
        print("agent-glance is off (AGENT_GLANCE_ENABLED)", file=sys.stderr)
        return 1
    if a.do == "answer" and (os.environ.get("CLAUDECODE") or os.environ.get("CODEX_THREAD_ID")):
        print("agent-glance: an agent cannot answer for the owner; answer it in the terminal", file=sys.stderr)
        return 1
    if a.do == "answer":
        said = answer(gs.directory(), a.question, [p.split(",") for p in a.picks])
        print(json.dumps({"question": a.question, "result": said, "say": gs.SAID[said]}))
        return EXIT.get(said, 1)
    if a.socket and a.pane:
        out = [gs.raw_event(a.pane, gs.capture([a.socket, a.pane]), why="no_hooks")]
    else:
        out = [e for e in events(gs.directory()) if a.agent in (None, e["agent"])]
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
