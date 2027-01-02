"""Questions that no longer need an answer are withdrawn: their task is over, by the server's own record of
it, a newer question repeats them, or the pull request they ask to merge was merged or closed.

- A room question ends when the server says its task ended while the question is still open. It is
  closed there as `no_longer_needed` and its row is closed with it.
- A decision card on a task the server serves ends only when the owner stopped that task. Its task
  publishes a result while the card still waits, so any other end says nothing about the question.
- A card the owner pressed is left to its press, also when that comes while this pass looks things up: `ack`,
  or the result of the task the press started, closes it.
- A task the server does not name as ended is not known to be over, and its question stays open. A
  published result file is never read as an end.
- The server lists only the tasks of the agent that asks it, so a pass acts on its own agent's questions.
- A question about a pull request (`pending_questions_pr.about`) ends when the same agent asks the same
  thing about it again. One that asks only to merge or approve it ends too when GitHub says it was merged
  or closed after the question was asked.

Only asks recorded with a `withdraw` part, and cards that name their task or their pull request, take
part: the ones made before are left as they are. Each refused or lost close is counted on the ask's record before it is
sent, waits longer each time, and after `MAX_TRIES` is reported by every pass until somebody closes it.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pending_questions_clicks as cards
import pending_questions_pr as pull
import pending_questions_room_question as room_q
from pending_questions_outbox import RoomAsks

TASK_LIST, CLOSE, NO_LONGER_NEEDED = "room.task.list", "room.question.close", "no_longer_needed"
# A consolidated task is left out: another task carries on with what it waited for.
ENDED_PHASES = ("responded", "suppressed", "dead")
STOPPED_BY_OWNER = frozenset({"cancelled_by_user", "owner_forced_close_outcome_unknown"})
PAGE, MAX_PAGES = 200, 5
PR_READS, PR_TURN_SEC = 20, 600
TASK_OVER, TASK_STOPPED = "its task is over", "the owner stopped its task"
REPLACED, PR_OVER = "a newer question repeats it", "its pull request was merged or closed"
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
            and (r.subject or {}).get("ask_id") and (r.subject.get("platform_task") or r.subject.get("about"))]


def _unpressed(manager, hitl_id: str) -> bool:
    """Whether the card still waits now: the look-ups since it was listed can take minutes."""
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    req = manager.get(hitl_id)
    return req is not None and req.status == STATUS_PENDING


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


def _mine(ws: Path, rec: dict) -> bool:
    """Whether this session acts as the agent that asked: only the asker may close its question."""
    import connections  # noqa: PLC0415
    named, worker = (rec.get("question") or {}).get("asked_by"), os.environ.get(connections.SESSION_WORKER_ENV)
    if not named or not worker:
        return not named and not worker
    try:
        return connections.room_agent_mxid(rec["room"], workspace=ws) == named
    except connections.ConnectionsError:
        return False


def _replaced(items: list) -> set:
    """The ask ids that a newer waiting question of the same agent repeats about the same pull request."""
    newest: dict = {}
    for ask_id, at, who, on in items:
        if on:
            key = (who, on["pr"], on["asks"])
            newest[key] = max(newest.get(key, (0.0, "")), (at, ask_id))
    return {a for a, at, who, on in items if on and newest[(who, on["pr"], on["asks"])] != (at, a)}


def _settled_prs(items: list, now: float) -> set:
    """The ask ids whose pull request was merged or closed after they were asked. `PR_READS` are looked up at
    a time, the next ones on a later pass; GitHub not answering at all ends the look-up."""
    items = [i for i in items if i[3] and i[3]["ends"]]
    prs = sorted({on["pr"] for *_, on in items})
    at = int(now // PR_TURN_SEC) * PR_READS % len(prs) if len(prs) > PR_READS else 0
    ended = {}
    for pr in (prs[at:] + prs[:at])[:PR_READS]:
        try:
            ended[pr] = pull.ended_at(pr)
        except (OSError, subprocess.TimeoutExpired):
            break
    return {a for a, asked, _, on in items if (ended.get(on["pr"]) or 0) > asked}


def withdraw_ended(ws: Path, close_row, manager=None, now=None, only_replaced: bool = False) -> tuple:
    """(withdrawn, errors), a line each. `close_row(ws, ask_id, status, how)` closes the row: (ok, message,
    whether the row is closed or refused, so that nothing is left to do). `only_replaced` asks neither the
    server about tasks nor GitHub: it is for the moment a new question has gone out."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    manager = manager or cards.manager_for(ws)
    asks, live = _waiting_asks(ws), _waiting_cards(manager)
    items = [(a, float(r["question"].get("asked_at") or 0), r["question"].get("asked_by") or "", r.get("about"))
             for a, r in asks if _mine(ws, r)]
    items += [(r.subject["ask_id"], r.created_at, r.subject.get("by_worker") or "", r.subject.get("about"))
              for r in live]
    over = dict.fromkeys(_replaced(items), REPLACED)
    if not only_replaced:
        for ask_id in _settled_prs([i for i in items if i[0] not in over], now):
            over[ask_id] = PR_OVER
        _add_ended_tasks(ws, asks, live, over)
    done, errors = [], []
    for ask_id, rec in asks:
        if ask_id not in over:
            continue
        closed, why = _close_question(ws, ask_id, rec, now)
        if why:
            errors.append(f"question {ask_id}: {over[ask_id]}, but it is {why}")
        if closed and _row_closed(ws, close_row, ask_id, over[ask_id], errors):
            RoomAsks(ws).delete(ask_id)
            done.append(f"{ask_id}: withdrawn, {over[ask_id]}")
    for req in live:
        ask_id = req.subject["ask_id"]
        # The row first: a card cancelled before a failed close would leave a row nothing looks at again.
        if ask_id in over and _unpressed(manager, req.id) and _row_closed(ws, close_row, ask_id, over[ask_id], errors) \
                and cards.cancel_if_pending(manager, req.id):
            done.append(f"{ask_id}: withdrawn, {over[ask_id]}")
    return done, errors


def _add_ended_tasks(ws: Path, asks: list, live: list, over: dict) -> None:
    served = [r for r in live if r.subject.get("platform_task") and r.subject.get("task_room")]
    wanted: dict = {}
    for room, task in [(r["room"], r["task_id"]) for _, r in asks] + \
            [(r.subject["task_room"], r.subject["platform_task"]) for r in served]:
        wanted.setdefault(room, set()).add(task)
    ended = {room: ended_tasks(ws, room, tasks) for room, tasks in wanted.items()}
    for ask_id, rec in asks:
        if rec["task_id"] in ended[rec["room"]]:
            over.setdefault(ask_id, TASK_OVER)
    for req in served:
        if ended[req.subject["task_room"]].get(req.subject["platform_task"]) in STOPPED_BY_OWNER:
            over.setdefault(req.subject["ask_id"], TASK_STOPPED)


def _row_closed(ws: Path, close_row, ask_id: str, why: str, errors: list) -> bool:
    _, msg, settled = close_row(ws, ask_id, "Resolved", "superseded" if why == REPLACED else None)
    if not settled:
        errors.append(f"question {ask_id}: {why}, but its row is still open ({msg})")
    return settled
