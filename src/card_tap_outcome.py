"""A card tap the task watcher ran in the core's place, recorded so it never runs twice.

The watcher acts on the owner's tap on the account, model and runtime cards itself (switch_card_intercept.tap),
and a core that reaches the tap first acts under the same claim (`act`). The watcher
claims the tap here before it runs the card's handler and records the handler's answer once it has it.
Whoever reaches the same task later (a retry of the watcher, or the core once it is back) answers from
this record and runs nothing: the recorded answer, or, for a claim whose outcome was never recorded (a
handler that timed out, crashed or printed nothing it could read), that the outcome is unconfirmed. Only
the claim's own run (its nonce in CLAIM_ENV) is let through by the handler; any other run waits, up to
WAIT_S, for a live claim's answer.

A claim whose owner can still finish (its process alive, or still inside the handler's time limit) is
live: another watcher holds the task rather than answer it. The task's one result has one writer: whoever
first records its reply (`<task>.reply.json`: the line to say) holds a publishing lease; the reply is
committed once published. A lease whose holder died or whose time ran out is taken over, with the same line.

One JSON file per task under <workspace>/state/card-taps/, written whole. A file that exists but cannot
be read counts as a claim with no outcome. Standard library plus local_record.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Callable, Optional

DIR = ("state", "card-taps")
CLAIM_ENV = "SUTANDO_CARD_TAP_CLAIM"
KEEP_S = 14 * 86400
STARTED, DONE = "started", "done"
CORE = "core"
RUN_S = 120.0      # how long a card's handler may take
MARGIN_S = 30.0
LEASE_S = 60.0
WAIT_S = 60.0      # shorter than the time a core gives one command
UNCONFIRMED = ("I started acting on that tap but couldn't confirm how it ended, so I won't run it again. "
               "Ask me for that card again to see where things stand now.")
_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_~-]{0,199}")


def _path(workspace, task: str) -> Path:
    if not _TASK_RE.fullmatch(task or ""):
        raise ValueError("not a task id")
    return Path(workspace).joinpath(*DIR, task + ".json")


def read(workspace, task: str) -> dict:
    """The task's record: {} when the watcher never claimed it; a claim with no outcome when unreadable."""
    try:
        path = _path(workspace, task)
    except ValueError:
        return {}
    if not path.exists():
        return {}
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": STARTED}
    return rec if isinstance(rec, dict) and rec.get("state") else {"state": STARTED}


def answer(rec: dict) -> str:
    """What the owner is told for a recorded tap."""
    line = rec.get("line") if rec.get("state") == DONE else None
    return line if isinstance(line, str) and line.strip() else UNCONFIRMED


def claim(workspace, task: str, now: Optional[float] = None, limit_s: float = 0.0, by: str = "") -> Optional[str]:
    """Claim the tap before its handler runs: the claim's nonce, or None when it was not written (one
    already exists, or the write failed), so the handler must not run. `limit_s`: how long the handler
    may run; the claim stays live that long past `now` even if this process is gone. `by`: CORE for the core's."""
    from local_record import create_text_whole
    nonce = secrets.token_hex(16)
    now = time.time() if now is None else now
    try:
        path = _path(workspace, task)
        _prune(path.parent, now)
        create_text_whole(path, json.dumps({"state": STARTED, "claim": nonce, "at": now,
                                            "until": now + limit_s + MARGIN_S, "by": by, **_me()}))
    except (OSError, ValueError):
        return None
    return nonce


def live(rec: dict, now: Optional[float] = None) -> bool:
    """Whether a claim with no outcome can still get one: inside its time limit, or its process runs."""
    if rec.get("state") != STARTED:
        return False
    now = time.time() if now is None else now
    try:
        if now < float(rec.get("until") or 0):
            return True
    except (TypeError, ValueError):
        pass
    return _alive(rec)


def _me() -> dict:
    import holder_lock
    return {"pid": os.getpid(), "start": holder_lock.start_time(os.getpid())}


def _alive(rec: dict) -> bool:
    import holder_lock
    try:
        return holder_lock.verify_lineage(int(rec.get("pid")), rec.get("start")) is True
    except (TypeError, ValueError):
        return False


def settle_reply(workspace, task: str, line: str, now: Optional[float] = None) -> tuple:
    """(what to do, the line): the task's one result. "publish": this call holds the publishing lease and
    must publish the line, then call published(); "done": it is published already; "held": a live lease
    holder may still publish, or nothing could be recorded. The first answer recorded is the line; a
    lease whose holder died or ran out is taken over with that same line."""
    from file_lock import locked_file
    from local_record import write_whole
    now = time.time() if now is None else now
    try:
        path = _path(workspace, task).with_suffix(".reply.json")
        with locked_file(path.with_suffix(".lock"), create_mode=0o600):
            rec = _load(path) if path.exists() else {"line": line}
            if not isinstance(rec, dict) or not isinstance(rec.get("line"), str):
                return "held", ""
            if rec.get("published"):
                return "done", rec["line"]
            if rec.get("pid") and _alive(rec) and now < float(rec.get("lease_until") or 0):
                return "held", rec["line"]
            write_whole(path, {"line": rec["line"], "lease_until": now + LEASE_S, **_me()})
    except (OSError, ValueError, TypeError):
        return "held", ""
    return "publish", rec["line"]


def published(workspace, task: str) -> None:
    """The reply's writer published it: committed, nobody publishes it again."""
    from file_lock import locked_file
    from local_record import write_whole
    try:
        path = _path(workspace, task).with_suffix(".reply.json")
        with locked_file(path.with_suffix(".lock"), create_mode=0o600):
            rec = _load(path)
            write_whole(path, dict(rec if isinstance(rec, dict) else {}, published=True))
    except (OSError, ValueError):
        pass


def unlease(workspace, task: str) -> None:
    """This call could not publish the reply: its lease ends now, so the next call may."""
    from file_lock import locked_file
    from local_record import write_whole
    try:
        path = _path(workspace, task).with_suffix(".reply.json")
        with locked_file(path.with_suffix(".lock"), create_mode=0o600):
            rec = _load(path)
            if isinstance(rec, dict) and not rec.get("published"):
                write_whole(path, dict(rec, lease_until=0))
    except (OSError, ValueError):
        pass


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def finish(workspace, task: str, nonce: str, line: str) -> bool:
    """Record the handler's answer under the claim `nonce`; False when it was not kept."""
    from local_record import write_whole
    try:
        path = _path(workspace, task)
        rec = read(workspace, task)
        if rec.get("claim") != nonce:
            return False
        write_whole(path, {"state": DONE, "by": rec.get("by") or "", "claim": nonce, "line": line, "at": time.time()})
    except (OSError, ValueError):
        return False
    return True


def release(workspace, task: str, nonce: str) -> None:
    """Drop a claim whose handler never started, so the core may take the tap."""
    try:
        path = _path(workspace, task)
        if read(workspace, task).get("claim") == nonce:
            path.unlink()
    except (OSError, ValueError):
        pass


def owned_elsewhere(workspace, task: str) -> Optional[str]:
    """For a card's handler: the answer to give, without acting, when the watcher already claimed this
    tap and this run is not that claim's own; None when the handler may act."""
    rec, waited = read(workspace, task), 0.0
    while rec and os.environ.get(CLAIM_ENV) != rec.get("claim") and live(rec) and waited < WAIT_S:
        time.sleep(0.5)
        rec, waited = read(workspace, task), waited + 0.5
    if not rec or (rec.get("claim") and os.environ.get(CLAIM_ENV) == rec.get("claim")):
        return None
    return answer(rec)


def answer_of(stdout) -> str:
    """The line a card handler's last JSON line gives to say; "[no-send]" when it posted its own answer."""
    try:
        out = json.loads((stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return ""
    if not isinstance(out, dict):
        return ""
    # A handler that posted its own answer already showed its line there: saying it too is a second copy.
    if out.get("event_id") or out.get("status") in ("posted", "asked", "superseded"):
        return "[no-send]"
    return str(out.get("say") or out.get("why") or "").strip()


def act(workspace, task: str, run: Callable[[], int]) -> tuple:
    """(exit code, "") of `run`, a card handler's action, run under this task's claim with what it printed kept as the
    outcome; (None, the line to say) when it was not run: another run has the tap, or ("") it could not be claimed."""
    if os.environ.get(CLAIM_ENV) and os.environ[CLAIM_ENV] == read(workspace, task).get("claim"):
        return run(), ""        # the watcher's own run: it records the outcome
    nonce = claim(workspace, task, limit_s=RUN_S, by=CORE)
    if nonce is None:
        return None, owned_elsewhere(workspace, task) or ""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            code = run()
    finally:
        finish(workspace, task, nonce, answer_of(said.getvalue()))      # broken off with no answer: unconfirmed
        print(said.getvalue(), end="")
    return code, ""


def run_once(workspace, task_file, run: Callable[[], int]) -> int:
    """The exit code of `run`, a card handler's `reply`, run once per tap; a tap another run has is answered
    from its record."""
    task = Path(task_file).stem
    told = owned_elsewhere(workspace, task)
    if told is None:
        code, told = act(workspace, task, run)
        if code is not None:
            return code
    print(json.dumps({"status": "say", "say": told or UNCONFIRMED}, ensure_ascii=False))
    return 0


def _prune(folder: Path, now: float) -> None:
    try:
        for p in list(folder.glob("*.json")) + list(folder.glob("*.lock")):
            if now - p.stat().st_mtime > KEEP_S:
                p.unlink(missing_ok=True)
    except OSError:
        pass
