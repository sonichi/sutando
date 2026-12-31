"""Questions whose task is over are withdrawn, by the server's own record of the task.

- A room question ends when the server says its task ended while the question is still open. It is
  closed there as `no_longer_needed` and its row is closed with it.
- A decision card on a task the server serves ends only when the owner stopped that task. Its task
  publishes a result while the card still waits, so any other end says nothing about the question.
- A task the server does not name as ended is not known to be over, and its question stays open. A
  published result file is never read as an end.
- The server lists only the tasks of the agent that asks it, so a pass acts on its own agent's questions.

Only asks recorded with a `withdraw` part, and cards that name their task, take part: the ones made
before are left as they are. Each refused or lost close is counted on the ask's record before it is
sent, waits longer each time, and after `MAX_TRIES` is reported by every pass until somebody closes it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pending_questions_clicks as cards
import pending_questions_room_question as room_q
from pending_questions_outbox import RoomAsks

TASK_LIST, CLOSE, NO_LONGER_NEEDED = "room.task.list", "room.question.close", "no_longer_needed"
# A consolidated task is left out: another task carries on with what it waited for.
ENDED_PHASES = ("responded", "suppressed", "dead")
STOPPED_BY_OWNER = frozenset({"cancelled_by_user", "owner_forced_close_outcome_unknown"})
PAGE, MAX_PAGES = 200, 5
MAX_TRIES, FIRST_WAIT_SEC = 5, 600.0


def ended_tasks(ws: Path, room: str, wanted: set) -> dict:
    """{task id: why it ended} for each of `wanted` the server lists as ended in `room`. One that is
    not found, or a list that cannot be read, is simply absent."""
    found, cursor = {}, None
    for _ in range(MAX_PAGES):
        args = {"status": "all", "phases": list(ENDED_PHASES), "limit": PAGE, **({"cursor": cursor} if cursor else {})}
        got = room_q.platform_read(ws, "read", room, TASK_LIST, args)
        result = got.get("result") if got.get("ok") else None
        tasks = result.get("tasks") if isinstance(result, dict) else None
        for t in tasks if isinstance(tasks, list) else []:
            if (isinstance(t, dict) and t.get("task_id") in wanted and t.get("terminal") is True
                    and t.get("execution_phase") in ENDED_PHASES):
                found[t["task_id"]] = t.get("terminal_reason")
        cursor = result.get("next_cursor") if isinstance(result, dict) else None
        if not cursor or wanted <= set(found):
            break
    return found


def _waiting_asks(ws: Path) -> list:
    return [(a, r) for a, r in RoomAsks(ws).entries()
            if isinstance(r.get("withdraw"), dict) and r.get("question_id") and r.get("task_id")
            and r.get("room") and not r.get("texted_at")]


def _waiting_cards(manager) -> list:
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    return [r for r in manager.active() if r.runtime == cards.CARD_RUNTIME and r.status == STATUS_PENDING
            and (r.subject or {}).get("platform_task") and r.subject.get("task_room") and r.subject.get("ask_id")]


def _close_question(ws: Path, ask_id: str, rec: dict, now: float) -> tuple:
    """(closed, why not): the question is withdrawn on the server, now or before. `why not` is '' while
    there is nothing to report: answered or expired, not readable now, or waiting for its next try."""
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], rec["question_id"])
    if state != room_q.FOUND:
        return False, ""
    if rcpt["status"] != "pending":
        return rcpt["status"] == "cancelled", ""
    tries, last = int(rec["withdraw"].get("tries") or 0), float(rec["withdraw"].get("last") or 0)
    if tries >= MAX_TRIES:
        return False, f"not withdrawn after {tries} tries ({rec['withdraw'].get('why') or 'no answer'})"
    if tries and now - last < FIRST_WAIT_SEC * 4 ** (tries - 1):
        return False, ""
    asks, tries = RoomAsks(ws), tries + 1
    asks.withdrawing(ask_id, tries, now)
    got = room_q.platform_execute(ws, rec["room"], CLOSE, {"question_id": rec["question_id"], "reason": NO_LONGER_NEEDED},
                                  f"pqw-{ask_id}-{tries}")
    result = got.get("result") if got.get("ok") else None
    if isinstance(result, dict) and result.get("status"):
        return result["status"] == "cancelled", ""
    why = str(got.get("reason") or got.get("state") or "no answer")
    asks.withdrawing(ask_id, tries, now, why)
    return False, f"not withdrawn, try {tries} of {MAX_TRIES} ({why})"


def withdraw_ended(ws: Path, close_row, manager=None, now=None) -> tuple:
    """(withdrawn, errors), a line each. `close_row(ws, ask_id, status)` closes the row: (ok, message, whether
    the row is closed or refused, so that nothing is left to do)."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    manager = manager or cards.manager_for(ws)
    asks, live = _waiting_asks(ws), _waiting_cards(manager)
    wanted: dict = {}
    for room, task in [(r["room"], r["task_id"]) for _, r in asks] + \
            [(r.subject["task_room"], r.subject["platform_task"]) for r in live]:
        wanted.setdefault(room, set()).add(task)
    ended = {room: ended_tasks(ws, room, tasks) for room, tasks in wanted.items()}
    done, errors = [], []
    for ask_id, rec in asks:
        if rec["task_id"] not in ended[rec["room"]]:
            continue
        closed, why = _close_question(ws, ask_id, rec, now)
        if why:
            errors.append(f"question {ask_id}: its task is over, but it is {why}")
        if closed:
            _, msg, settled = close_row(ws, ask_id, "Resolved")
            if settled:
                RoomAsks(ws).delete(ask_id)
                done.append(f"{ask_id}: withdrawn, its task is over")
            else:
                errors.append(f"question {ask_id}: withdrawn, but its row is still open ({msg})")
    for req in live:
        if ended[req.subject["task_room"]].get(req.subject["platform_task"]) not in STOPPED_BY_OWNER:
            continue
        ask_id = req.subject["ask_id"]
        # The row first: a card cancelled before a failed close would leave a row nothing looks at again.
        _, msg, settled = close_row(ws, ask_id, "Resolved")
        if not settled:
            errors.append(f"question {ask_id}: the owner stopped its task, but its row is still open ({msg})")
        elif cards.cancel_if_pending(manager, req.id):
            done.append(f"{ask_id}: withdrawn, the owner stopped its task")
    return done, errors
