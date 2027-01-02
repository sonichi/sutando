"""Questions that close by themselves: what they ask about has been overtaken.

A question may be asked with triggers (`src/state_triggers.py`). Once every one of them has fired, the
reconcile pass closes it: first the card, with the reason on it, then its row, then the session that
asked is told. In doubt the question stays open: a trigger that cannot be read closes nothing.

- A press wins. A decision card is cancelled under the store lock a press takes, and only while nobody
  has pressed it; a room question is closed by the server, which lets a press or the close win.
- The reason is saved before anything is closed, so a pass that died goes on where it stopped.
- Only the agent that asked may close a room question. Another session's pass asks that one, once, to
  run the pass itself.
- The server tells the task behind a room question that no answer is needed; the sender of any other
  question gets a task file.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import local_task_protocol as ltp
import pending_questions_clicks as cards
import pending_questions_room_question as room_q
import state_triggers as triggers
from file_lock import LockTimeout, locked_file
from pending_questions_outbox import MootTriggers, RoomAsks, one_line_title
from task_body_guard import confine_user_content, header_safe_value
from task_envelope import stamp_text

REASON = "No longer needed: "
NO_LONGER_NEEDED = "no_longer_needed"
READ_TIMEOUT_SEC = 15.0
SOURCE = "pending-questions"
PASS = "python3 src/check-pending-questions.py"


def watch(ws: Path, out: dict, specs) -> None:
    """Keep the triggers of the question just asked (`out`: what `ask_owner` reports)."""
    for spec in specs:
        triggers.parse(spec)
    MootTriggers(ws).save(out["ask_id"], {
        "triggers": list(specs), "question": out["question"]["question"], "asker": cards.session_asker(),
        "card": out.get("card"), "room_question": bool(out.get("room_question")),
        "created_at": datetime.now(timezone.utc).isoformat()})


def environment(ws: Path) -> triggers.Env:
    """The checks of one pass. After one call that cannot be run or hangs, the pass makes no more of them."""
    down = []

    def run(argv, timeout=READ_TIMEOUT_SEC):
        if down:
            return 127, down[0]
        rc, out = triggers.run_command(argv, min(timeout, READ_TIMEOUT_SEC))
        if rc == 127:
            down.append(out)
        return rc, out

    def read(room):
        command = room_q.room_ops_cli(ws)
        if command is None:
            raise RuntimeError("no room command installed")
        return triggers.room_reader(command, run)(room)
    return triggers.Env(run=run, read_room=read, workspace=lambda: ws)


def _reason(rec: dict, env: triggers.Env) -> str:
    """Why the question is overtaken, or "" while any of its triggers has not fired."""
    said = []
    for spec in rec["triggers"]:
        what = triggers.what_happened(triggers.parse(spec), rec["created_at"], env)
        if not what:
            return ""
        said.append(what)
    return f"{REASON}{', '.join(said)}." if said else ""


def close_overtaken(ws: Path, close_row: Callable, closed: Callable[[], set], refused: str, manager=None,
                    env: Optional[triggers.Env] = None) -> tuple:
    """(closed, errors), one line each. `close_row(ask_id, reason)` -> (ok, message), a message that starts
    with `refused` meaning that the row is closed already; `closed()` is the ask ids closed some other way."""
    held = MootTriggers(ws)
    if not held.entries():
        return [], []
    done, errors = [], []
    try:
        with locked_file(held.dir / ".lock", timeout=0):
            manager, env, over = manager or cards.manager_for(ws), env or environment(ws), closed()
            for ask_id, rec in held.entries():
                try:
                    line = _close_one(ws, ask_id, rec, manager, env, over, close_row, refused)
                except Exception as e:  # noqa: BLE001 — one question that cannot be judged stays open
                    errors.append(f"question {ask_id} stays open: {type(e).__name__}: {e}")
                    continue
                if line:
                    done.append(f"{ask_id}: {line}")
    except LockTimeout:
        pass  # another pass is at it
    return done, errors


def _close_one(ws: Path, ask_id: str, rec: dict, manager, env, over: set, close_row, refused: str) -> str:
    """The reason when this pass closed the question, else ""."""
    held, line = MootTriggers(ws), rec.get("reason") or ""
    asked = RoomAsks(ws).get(ask_id) if rec.get("room_question") else None
    on_server = bool(asked) and not asked.get("texted_at")
    if not line:
        if ask_id in over or _card_settled(manager, rec) or (rec.get("room_question") and not asked):
            held.delete(ask_id)
            return ""
        line = _reason(rec, env)
        if not line:
            return ""
        rec = {**rec, "reason": line}
        held.save(ask_id, rec)
    if rec.get("card"):
        cards.cancel_if_pending(manager, rec["card"], line)
        req = manager.get(rec["card"])
        if req is not None and req.closed_note() != line:
            held.delete(ask_id)  # the owner pressed it first, or it was closed for another reason
            return ""
    elif on_server and not _closed_on_server(ws, ask_id, rec, asked):
        return ""
    ok, msg = close_row(ask_id, line)
    if not ok and not msg.startswith(refused):
        raise RuntimeError(f"its card is closed, its row is not: {msg}")
    if not on_server and (ok or rec.get("card")):
        _tell(ws, ask_id, rec["asker"], f"The owner no longer has to answer your question "
              f"“{one_line_title(rec.get('question'))}” ({ask_id}). {line} It closed by itself and nobody answered it. No "
              "answer is not a yes: do not do what it asked about for that reason. Go on with what still makes sense, and "
              "do not ask again. Write this task's result as [no-send].")
    held.delete(ask_id)
    return line


def _card_settled(manager, rec: dict) -> bool:
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    if not rec.get("card"):
        return False
    req = manager.get(rec["card"])
    return req is None or req.status != STATUS_PENDING


def _closed_on_server(ws: Path, ask_id: str, rec: dict, asked: dict) -> bool:
    """Whether the room question is closed as no longer needed, by this pass or an earlier one. False leaves it
    for a later pass, or, answered or closed otherwise, drops its triggers."""
    held, question_id = MootTriggers(ws), asked.get("question_id")
    if not question_id:
        return False  # not linked yet
    if rec["asker"] != cards.session_asker():
        if not rec.get("told") and not cards.asker_gone(ws, rec["asker"]):
            _tell(ws, ask_id, rec["asker"], f"The owner no longer has to answer your question “"
                  f"{one_line_title(rec.get('question'))}” ({ask_id}). {rec['reason']} Only you can close its card: run "
                  f"`{PASS}` now, which closes it unless the owner has pressed it. Write this task's result as [no-send].")
            held.save(ask_id, {**rec, "told": True})
        return False
    state, rcpt, why = room_q.inspect_question(ws, asked["room"], question_id)
    if state == room_q.FOUND and rcpt["status"] == "pending":
        tries = int(rec.get("tries") or 0)
        got = room_q.platform_execute(ws, asked["room"], room_q.CLOSE,
                                      {"question_id": question_id, "reason": NO_LONGER_NEEDED}, f"pqm-{ask_id}-{tries}")
        if got.get("state") in ("failed", "refused"):  # any other outcome may still land under the same id
            held.save(ask_id, {**rec, "tries": tries + 1})
        state, rcpt, why = room_q.inspect_question(ws, asked["room"], question_id)
        why = why or str(got.get("reason") or got.get("state") or "no answer")
    if state != room_q.FOUND or rcpt["status"] == "pending":
        raise RuntimeError(f"its card could not be closed ({why})")
    if rcpt["status"] == "cancelled" and rcpt.get("cancel_reason") == NO_LONGER_NEEDED:
        return True
    held.delete(ask_id)
    return False


def _tell(ws: Path, ask_id: str, asker: str, text: str) -> None:
    """A task for the session that asked; a worker that is gone is answered for by the core."""
    headers = [("timestamp", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), ("source", SOURCE),
               ("interaction_type", "system_event"), ("access_tier", "owner"), ("priority", "normal")]
    if asker != cards.CORE and not cards.asker_gone(ws, asker):
        headers.append(("requested_worker", header_safe_value(asker)))
    ltp.set_task_stamper(lambda body: stamp_text(body, Path(ws)))
    try:
        ltp.write_task_file(Path(ws) / "tasks", f"task-moot-{ask_id}", headers, confine_user_content(text))
    finally:
        ltp.set_task_stamper(None)
