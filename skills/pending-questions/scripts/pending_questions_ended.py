"""Questions that no longer need an answer are withdrawn. A question stays open unless

- the owner stopped its task, by the server's own record (`NO_ANSWER_NEEDED`). Any other end of a task says
  nothing: an agent asks, ends its task with a reply, and carries on when the answer comes;
- the same session asked the same thing with the same choices again about the same pull request, and that one is
  posted; or
- it asks to merge a pull request that was merged after it was asked, or closed then and over an hour ago.

A press wins. A card is cancelled first, under the store lock a press takes, and its row is closed only after
that; a note on disk (`Withdrawals`) lets a later pass finish what this one could not. The server decides between a
press and the close of a room question, which goes out as `no_longer_needed`. The card and the row say why.

The server lists only the tasks of the agent that asks it, so a pass acts on its own agent's questions. Only asks
recorded with a `withdraw` part, and cards that name their task or their pull request, take part: the ones made
before are left as they are. Each refused or lost close is counted on the ask's record before it is sent, waits
longer each time, and after `MAX_TRIES` is reported by every pass until somebody closes it.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pending_questions_clicks as cards
import pending_questions_pr as pull
import pending_questions_room_question as room_q
from file_lock import LockTimeout, locked_file
from pending_questions_outbox import RoomAsks, Withdrawals

TASK_LIST, CLOSE, NO_LONGER_NEEDED = "room.task.list", "room.question.close", "no_longer_needed"
ENDED_PHASES = ("responded", "suppressed", "dead")
PAGE, MAX_PAGES = 200, 5
PR_READS, PR_TURN_SEC = 20, 600
# What the server calls a question closed with no answer: no longer needed, or its task was stopped.
WITHDRAWN = frozenset({NO_LONGER_NEEDED, "asker_stopped"})
# The states of a close that surely did not happen; any other may still land, under the id it was sent with.
NOT_DONE = frozenset({"refused", "failed", "not_sent"})
REASON = "No longer needed: "
TASK_STOPPED, REPLACED = "its task was stopped", "a newer question replaced it"
# The server's reasons for a task's end that mean no answer is needed any more, with the words for the owner.
NO_ANSWER_NEEDED = {"cancelled_by_user": TASK_STOPPED, "owner_forced_close_outcome_unknown": TASK_STOPPED}
MAX_TRIES, FIRST_WAIT_SEC = 5, 600.0


def tasks_needing_no_answer(ws: Path, room: str, wanted: set) -> dict:
    """{task id: the words} for each of `wanted` the server lists in `room` with an end in `NO_ANSWER_NEEDED`. One
    that is not found, or in a list that cannot be read, is not known to have such an end."""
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
    return {t: NO_ANSWER_NEEDED[why] for t, why in found.items() if why in NO_ANSWER_NEEDED}


def _waiting_asks(ws: Path) -> list:
    return [(a, r) for a, r in RoomAsks(ws).entries()
            if isinstance(r.get("withdraw"), dict) and r.get("question_id") and r.get("task_id")
            and r.get("room") and not r.get("texted_at")]


def _waiting_cards(manager) -> list:
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    return [r for r in manager.active() if r.runtime == cards.CARD_RUNTIME and r.status == STATUS_PENDING
            and (r.subject or {}).get("ask_id") and (r.subject.get("platform_task") or r.subject.get("about"))]


def _withdrawn(question: dict) -> bool:
    """Closed with no answer. One closed as answered in chat is left to the agent, which records the answer."""
    return question.get("status") == "cancelled" and question.get("cancel_reason") in WITHDRAWN


def _close_question(ws: Path, ask_id: str, rec: dict, now: float) -> tuple:
    """(closed, why not): the question is withdrawn on the server, now or before. `why not` is '' while
    there is nothing to report: answered or expired, not readable now, or waiting for its next try."""
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], rec["question_id"])
    if state != room_q.FOUND:
        return False, ""
    if rcpt["status"] != "pending":
        return _withdrawn(rcpt), ""
    tries, last = int(rec["withdraw"].get("tries") or 0), float(rec["withdraw"].get("last") or 0)
    op = int(rec["withdraw"].get("op") or 1)
    if tries >= MAX_TRIES:
        return False, f"not withdrawn after {tries} tries ({rec['withdraw'].get('why') or 'no answer'})"
    if tries and now - last < FIRST_WAIT_SEC * 4 ** (tries - 1):
        return False, ""
    asks, tries = RoomAsks(ws), tries + 1
    asks.withdrawing(ask_id, tries, now, op)
    got = room_q.platform_execute(ws, rec["room"], CLOSE, {"question_id": rec["question_id"], "reason": NO_LONGER_NEEDED},
                                  f"pqw-{ask_id}-{op}")
    result = got.get("result") if got.get("ok") else None
    if isinstance(result, dict) and result.get("status"):
        return bool(result.get("closed")) or _withdrawn(result), ""
    why = str(got.get("reason") or got.get("state") or "no answer")
    asks.withdrawing(ask_id, tries, now, op + (got.get("state") in NOT_DONE), why)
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
    """The ask ids that a newer waiting question of the same session repeats: the same about the same pull
    request with the same choices. Only one the owner can see takes an older one's place."""
    def key(who, on):
        return who, on["pr"], on["asks"], tuple(on["choices"])

    newest: dict = {}
    for ask_id, at, who, on, posted in items:
        if on and posted:
            newest[key(who, on)] = max(newest.get(key(who, on), (0.0, "")), (at, ask_id))
    return {a for a, at, who, on, _ in items if on and newest.get(key(who, on), (0.0, "")) > (at, a)}


def _ended_prs(items: list, now: float) -> dict:
    """{ask id: the reason} for each that asks to merge a pull request merged or closed after it was asked.
    `PR_READS` are looked up at a time, the next ones on a later pass; GitHub not answering at all ends the look-up."""
    items = [i for i in items if i[3] and i[3]["asks"] == "merge"]
    prs = sorted({i[3]["pr"] for i in items})
    at = int(now // PR_TURN_SEC) * PR_READS % len(prs) if len(prs) > PR_READS else 0
    ended = {}
    for pr in (prs[at:] + prs[:at])[:PR_READS]:
        try:
            ended[pr] = pull.ended(pr, now)
        except (OSError, subprocess.TimeoutExpired):
            break
    return {a: ended[on["pr"]][1] for a, asked, _, on, _ in items if ended.get(on["pr"]) and ended[on["pr"]][0] > asked}


def withdraw_ended(ws: Path, close_row, manager=None, now=None, only_replaced: bool = False) -> tuple:
    """(withdrawn, errors), a line each. `close_row(ws, ask_id, line)` closes the row with `line` as its reason:
    (whether this closed it, message, whether nothing is left to do). `only_replaced` asks neither the server
    about tasks nor GitHub: it is for the moment a new question has gone out."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    manager = manager or cards.manager_for(ws)
    if not (_waiting_asks(ws) or _waiting_cards(manager) or Withdrawals(ws).entries()):
        return [], []  # and nothing is written
    try:
        with locked_file(Withdrawals(ws).dir / ".lock", timeout=0):
            return _withdraw(ws, close_row, manager, now, only_replaced)
    except LockTimeout:
        return [], []  # another pass is at it


def _withdraw(ws: Path, close_row, manager, now: float, only_replaced: bool) -> tuple:
    notes, asks, live = Withdrawals(ws), _waiting_asks(ws), _waiting_cards(manager)
    items = [(a, float(r["question"].get("asked_at") or 0), r.get("asker") or cards.CORE, r.get("about"), True)
             for a, r in asks if _mine(ws, r)]
    items += [(r.subject["ask_id"], r.created_at, cards.asker_of(r.subject), r.subject.get("about"),
               bool(manager.projection_target(r.id))) for r in live]
    over = dict.fromkeys(_replaced(items), REPLACED)
    if not only_replaced:
        over.update(_ended_prs([i for i in items if i[0] not in over], now))
        _add_ended_tasks(ws, asks, live, over)
    done, errors = [], []
    for ask_id, rec in asks:
        if ask_id not in over:
            continue
        closed, why = _close_question(ws, ask_id, rec, now)
        if why:
            errors.append(f"question {ask_id}: {over[ask_id]}, but it is {why}")
        if closed:
            _, msg, settled = close_row(ws, ask_id, f"{REASON}{over[ask_id]}.")
            if settled:
                RoomAsks(ws).delete(ask_id)
                done.append(f"{ask_id}: withdrawn, {over[ask_id]}")
            else:
                errors.append(_row_open(ask_id, over[ask_id], msg))
    for req in live:
        ask_id = req.subject["ask_id"]
        if ask_id in over:
            notes.save(ask_id, {"card": req.id, "reason": over[ask_id]})
    for ask_id, note in notes.entries():
        if _finish(ws, close_row, manager, ask_id, note, errors):
            done.append(f"{ask_id}: withdrawn, {note['reason']}")
    return done, errors


def _row_open(ask_id: str, reason: str, msg: str) -> str:
    return f"question {ask_id}: {reason}, but its row is still open ({msg})"


def _finish(ws: Path, close_row, manager, ask_id: str, note: dict, errors: list) -> bool:
    """Whether the card was withdrawn. Its note stays while the row cannot be closed."""
    line = f"{REASON}{note['reason']}."
    cards.cancel_if_pending(manager, note["card"], line)
    req = manager.get(note["card"])
    withdrawn = req is not None and req.closed_note() == line  # else pressed first, or closed for another reason
    if withdrawn:
        _, msg, settled = close_row(ws, ask_id, line)
        if not settled:
            errors.append(_row_open(ask_id, note["reason"], msg))
            return False
    Withdrawals(ws).delete(ask_id)
    return withdrawn


def _add_ended_tasks(ws: Path, asks: list, live: list, over: dict) -> None:
    of = [(a, r["room"], r["task_id"]) for a, r in asks]
    of += [(r.subject["ask_id"], r.subject["task_room"], r.subject["platform_task"]) for r in live
           if r.subject.get("platform_task") and r.subject.get("task_room")]
    wanted: dict = {}
    for _, room, task in of:
        wanted.setdefault(room, set()).add(task)
    ended = {room: tasks_needing_no_answer(ws, room, tasks) for room, tasks in wanted.items()}
    for ask_id, room, task in of:
        if task in ended[room]:
            over.setdefault(ask_id, ended[room][task])
