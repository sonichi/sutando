#!/usr/bin/env python3
"""Claude Code hook: folds this session's events into its glance record, and holds a permission request
open for the owner's answer.

Claude Code shows the main agent's dialog while a PermissionRequest hook runs, and the first answer wins, so
waiting keeps nobody at the computer from answering. It does not for a subagent, so nothing waits there. Always exits 0 and prints nothing but a
decision the owner gave: a hook that fails must leave the agent exactly as it was without it.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import glance_state as gs

POLL_S, LOOK_S = 0.2, 1.0


def about_process(environ=os.environ) -> dict:
    """The Claude Code this hook serves: its release, its process and the tmux pane it is in."""
    release = re.match(r"claude-code_(\d+)-(\d+)-(\d+)_", environ.get("AI_AGENT") or "")
    pid = environ.get("CLAUDE_PID") or ""
    socket, pane = (environ.get("TMUX") or "").rsplit(",", 2)[0], environ.get("TMUX_PANE") or ""
    return {"claude": [int(n) for n in release.groups()] if release else None,
            "pid": int(pid) if pid.isdigit() else os.getppid(),
            "pane": [socket, pane] if socket and re.fullmatch(r"%\d+", pane) else None}


def wait(path: Path, question: str, pane, *, clock=time.monotonic, sleep=time.sleep, gone=gs.dialog_gone,
         parent=os.getppid) -> "list | None":
    """The owner's picks, or None once the question is closed, settled in the terminal, or orphaned."""
    mother, looked = parent(), clock()
    while True:
        rec = gs.load(path)
        q = next((x for x in (rec or {}).get("questions", []) if x["id"] == question), None)
        if q is None or parent() != mother or not gs.answers_enabled():
            return None
        if q["given"]:
            return gs.update(path, lambda r: gs.take(r, question))
        if pane and clock() - looked >= LOOK_S:
            looked = clock()
            if gone(pane) and gs.update(path, lambda r: gs.withdraw(r, question)):
                return None
        sleep(POLL_S)


def main() -> int:
    if not gs.glance_enabled() or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli") != "cli":
        return 0
    payload = json.load(sys.stdin)
    session, name = payload.get("session_id"), payload.get("hook_event_name")
    if not isinstance(session, str) or not session:
        return 0
    root, now, process = gs.directory(), time.time(), about_process()
    path = gs.record_path(root, session)
    if name != "PermissionRequest":
        def fold(rec):
            rec.update(process)
            gs.apply(rec, payload, now)
        # Text arrives on its own time, so it never brings back a record that is gone.
        gs.update(path, fold, session="" if name == "MessageDisplay" else session)
        if name == "SessionStart":
            gs.tidy(root, path, now)
        return 0

    def opened(rec):
        rec.update(process)
        ready = gs.answers_enabled() and gs.supported(rec)
        return gs.ask(rec, payload, now, waiter=os.getpid() if ready else None)
    q = gs.update(path, opened, session=session)
    if q["waiter"]:
        picks = wait(path, q["id"], process["pane"])
        if picks:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": name, "decision": gs.decision(q, picks, payload.get("tool_input") or {})}}))
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:  # noqa: BLE001 - the type only: a message could quote the payload
        print(f"agent-glance: {type(e).__name__}", file=sys.stderr)
        code = 0
    sys.exit(code)
