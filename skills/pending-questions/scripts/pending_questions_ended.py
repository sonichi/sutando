"""Questions that no longer need an answer are withdrawn. A question stays open unless

- the owner stopped its task after it was asked, by the server's own record (`NO_ANSWER_NEEDED`). Any other end of
  a task says nothing: an agent asks, ends its task with a reply, and carries on when the answer comes;
- the session that asked it named it as replaced (`ask-owner.py --replaces`) by a newer one, and that one is posted.
  Two that read the same are two questions: each may have somebody waiting for its answer. A note on disk
  (`Replacements`) keeps this when the newer one is answered before the older one is closed; or
- it asks to merge a pull request that was merged after it was asked, or closed then and over an hour ago.

A press wins. A card is cancelled first, under the store lock a press takes, and its row is closed only after
that; a note on disk (`Withdrawals`) lets a later pass finish what this one could not. The server decides between a
press and the close of a room question, which goes out as `no_longer_needed`. The card and the row say why.

A reason is confirmed once: it is written down with the question before the first close is tried (`_Over`), and the
next passes go on from there, whatever the server's list of tasks or GitHub says by then. The server keeps an ended
task ended, and a merge is final. A pull request closed without a merge can be opened again: then the question is
needed again and its note goes, unless the server has closed it already or a close sent earlier may still do so.

The server lists only the tasks of the agent that asks it, so a pass acts on its own agent's questions. Only asks
recorded with a `withdraw` part, and cards that name their task or their pull request, are looked at for the first
and the last: the ones made before are left as they are. Each refused or lost close is counted on the ask's record before it is sent, waits
longer each time, and after `MAX_TRIES` is reported by every pass until somebody closes it.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

import pending_questions_clicks as cards
import pending_questions_pr as pull
import pending_questions_room_question as room_q
from file_lock import LockTimeout, locked_file
from pending_questions_outbox import Replacements, RoomAsks, Withdrawals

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
# What the server's list of tasks says of one the owner stopped, with the words for the owner: the stop was
# confirmed, or the owner closed the task without waiting for that. The list names no reason for a task's end.
NO_ANSWER_NEEDED = {"cancel_confirmed": TASK_STOPPED, "closed_by_owner_unconfirmed": TASK_STOPPED}
MAX_TRIES, FIRST_WAIT_SEC = 5, 600.0


class _Over(NamedTuple):
    """Why a question needs no answer any more, in words, and the pull request that makes it needed again once that
    is open again: None for a reason that is final."""
    reason: str
    reopens: Optional[str] = None


def _over_of(note: dict) -> _Over:
    return _Over(str(note["reason"]), str(note.get("reopens") or "") or None)


def tasks_needing_no_answer(ws: Path, room: str, wanted: set) -> dict:
    """{task id: (when, the words)} for each of `wanted` the server lists in `room` with an end in `NO_ANSWER_NEEDED`.
    One that is not found, or listed without a time, or in a list that cannot be read, is not known to have one."""
    found, cursor = {}, None
    for _ in range(MAX_PAGES):
        args = {"status": "all", "phases": list(ENDED_PHASES), "limit": PAGE, **({"cursor": cursor} if cursor else {})}
        got = room_q.platform_read(ws, "read", room, TASK_LIST, args)
        result = got.get("result") if got.get("ok") else None
        tasks = result.get("tasks") if isinstance(result, dict) else None
        for t in tasks if isinstance(tasks, list) else []:
            if (isinstance(t, dict) and t.get("task_id") in wanted and t.get("terminal") is True
                    and t.get("execution_phase") in ENDED_PHASES):
                found[t["task_id"]] = (t.get("updated_at"), t.get("cancellation_state"))  # no time of the end is listed
        cursor = result.get("next_cursor") if isinstance(result, dict) else None
        if not cursor or wanted <= set(found):
            break
    return {t: (at, NO_ANSWER_NEEDED[why]) for t, (at, why) in found.items()
            if why in NO_ANSWER_NEEDED and isinstance(at, (int, float))}


def _waiting_asks(ws: Path) -> list:
    return [(a, r) for a, r in RoomAsks(ws).entries()
            if isinstance(r.get("withdraw"), dict) and r.get("question_id") and r.get("task_id")
            and r.get("room") and not r.get("texted_at")]


def _waiting_cards(manager) -> list:
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    return [r for r in manager.active() if r.runtime == cards.CARD_RUNTIME and r.status == STATUS_PENDING
            and (r.subject or {}).get("ask_id")]


def _withdrawn(question: dict) -> bool:
    """Closed with no answer. One closed as answered in chat is left to the agent, which records the answer."""
    return question.get("status") == "cancelled" and question.get("cancel_reason") in WITHDRAWN


def _close_question(ws: Path, ask_id: str, rec: dict, now: float, over: _Over, needed: Optional[bool]) -> tuple:
    """(closed, why not): the question is withdrawn on the server, now or before. `why not` is '' while
    there is nothing to report: answered or expired, not readable now, or waiting for its next try. `needed` is False
    for a reason that holds, True when its pull request is open again, None when that is not known now: nothing is
    sent for the last two."""
    asks, noted = RoomAsks(ws), rec["withdraw"].get("over")
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], rec["question_id"])
    if state == room_q.FOUND and rcpt["status"] != "pending" and not _withdrawn(rcpt):
        if noted:
            asks.withdrawing(ask_id, over=None)  # answered or expired
        return False, ""
    if over.reason != REPLACED and noted != over._asdict():  # `Replacements` keeps that one
        asks.withdrawing(ask_id, over=over._asdict())  # also while the question cannot be read
    if state != room_q.FOUND:
        return False, ""
    if rcpt["status"] != "pending":
        return True, ""
    if needed is not False:
        if needed:
            lands = rec["withdraw"].get("lands", bool(rec["withdraw"].get("tries")))
            asks.withdrawing(ask_id, tries=0, last=0, why="", lands=lands, over=over._asdict() if lands else None)
        return False, ""
    tries, last = int(rec["withdraw"].get("tries") or 0), float(rec["withdraw"].get("last") or 0)
    op = int(rec["withdraw"].get("op") or 1)
    if tries >= MAX_TRIES:
        return False, f"not withdrawn after {tries} tries ({rec['withdraw'].get('why') or 'no answer'})"
    if tries and now - last < FIRST_WAIT_SEC * 4 ** (tries - 1):
        return False, ""
    tries += 1
    asks.withdrawing(ask_id, tries=tries, last=now, op=op, why="", lands=True)
    got = room_q.platform_execute(ws, rec["room"], CLOSE, {"question_id": rec["question_id"], "reason": NO_LONGER_NEEDED},
                                  f"pqw-{ask_id}-{op}")
    result = got.get("result") if got.get("ok") else None
    if isinstance(result, dict) and result.get("status"):
        return bool(result.get("closed")) or _withdrawn(result), ""
    why = str(got.get("reason") or got.get("state") or "no answer")
    not_done = got.get("state") in NOT_DONE
    asks.withdrawing(ask_id, op=op + not_done, why=why, lands=not not_done)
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


class _Question(NamedTuple):
    """A waiting question, checked. `who` is the session that asked, `pr` is what it asks to merge, and `task` is
    the server's task behind it with its room."""
    id: str
    asked: float
    who: str
    pr: Optional[str]
    task: Optional[tuple]


def _question(ask_id: str, asked, who: str, about: Optional[dict], room, task) -> _Question:
    """`room` is where its task is. Raises when a part of the record has not the form it is written in."""
    # "merge" was the word kept for one that asks that, before there was a flag for it.
    merge = bool(about) and (about["merge"] if "merge" in about else about["asks"] == "merge")
    hash((room, task))
    return _Question(ask_id, float(asked), who, about["pr"] if merge else None, (room, task) if room and task else None)


def _apart(errors: list, ask_id: str, step):
    """What `step` returns. A question it fails on skips only itself, and is reported."""
    try:
        return step()
    except Exception as e:  # noqa: BLE001
        errors.append(f"question {ask_id}: skipped, {type(e).__name__}: {e}")
        return None


def _questions(ws: Path, manager, asks: list, live: list, errors: list) -> list:
    def of_ask(ask_id, r):
        return _question(ask_id, r["question"]["asked_at"], r.get("asker") or cards.CORE, r.get("about"),
                         r["room"], r["task_id"]) if _mine(ws, r) else None

    def of_card(r):
        s = r.subject
        return _question(s["ask_id"], r.created_at, cards.asker_of(s), s.get("about"),
                         s.get("task_room") or r.room, s.get("platform_task"))

    found = [_apart(errors, a, lambda a=a, r=r: of_ask(a, r)) for a, r in asks]
    found += [_apart(errors, r.subject["ask_id"], lambda r=r: of_card(r)) for r in live]
    return [q for q in found if q]


def _replaced(ws: Path, manager, questions: list, errors: list) -> dict:
    """{ask id: `_Over`} for each that its own session named as replaced by a question the owner can see, or
    could: one answered at once still takes the older one's place, also when its own record or card is gone."""
    def of_note(r):
        seen = not r.get("card") or manager.projection_target(r["card"])
        return {(r.get("asker") or cards.CORE, r["replaces"])} if seen else set()

    newer = set()
    for ask_id, r in Replacements(ws).entries():
        newer |= _apart(errors, ask_id, lambda r=r: of_note(r)) or set()
    return {q.id: _Over(REPLACED) for q in questions if (q.who, q.id) in newer}


def _forget_settled(ws: Path, manager) -> None:
    """Drop each note of a replacement whose older question has no record and no waiting card any more, or
    went out as text, which nothing withdraws."""
    notes = Replacements(ws).entries()
    held = {r.subject["ask_id"] for r in _waiting_cards(manager)} if notes else set()
    for ask_id, note in notes:
        old = note.get("replaces")
        rec = RoomAsks(ws).get(old)
        if old not in held and (rec is None or rec.get("texted_at")):
            Replacements(ws).delete(ask_id)


def replaceable(ws: Path, ask_id: str, manager) -> bool:
    """Whether this session asked `ask_id` itself, as a card or a room question that is still held as waiting."""
    who = cards.session_asker()
    return (any(r.subject["ask_id"] == ask_id and cards.asker_of(r.subject) == who for r in _waiting_cards(manager))
            or any(a == ask_id and isinstance(r.get("withdraw"), dict) and not r.get("texted_at")
                   and (r.get("asker") or cards.CORE) == who and _mine(ws, r) for a, r in RoomAsks(ws).entries()))


def _ended_prs(questions: list, now: float) -> dict:
    """{ask id: `_Over`} for each that asks to merge a pull request merged or closed after it was asked.
    `PR_READS` are looked up at a time, the next ones on a later pass; GitHub not answering at all ends the look-up."""
    prs = sorted({q.pr for q in questions if q.pr})
    at = int(now // PR_TURN_SEC) * PR_READS % len(prs) if len(prs) > PR_READS else 0
    ended = {}
    for pr in (prs[at:] + prs[:at])[:PR_READS]:
        try:
            ended[pr] = pull.ended(pr, now)
        except (OSError, subprocess.TimeoutExpired):
            break
    return {q.id: _Over(ended[q.pr][1], None if ended[q.pr][2] else q.pr)
            for q in questions if ended.get(q.pr) and ended[q.pr][0] > q.asked}


def _open_again(prs: set) -> set:
    """Which of these pull requests GitHub says are open. `PR_READS` at most; not answering at all ends the look-up."""
    found = set()
    for pr in sorted(prs)[:PR_READS]:
        try:
            if pull.is_open(pr):
                found.add(pr)
        except (OSError, subprocess.TimeoutExpired):
            break
    return found


def _stopped_tasks(ws: Path, questions: list) -> dict:
    """{ask id: `_Over`} for each whose task the owner stopped after it was asked. One asked later, for example
    about what to do now, stays."""
    wanted: dict = {}
    for q in questions:
        if q.task:
            wanted.setdefault(q.task[0], set()).add(q.task[1])
    ended = {(room, t): end for room, tasks in wanted.items() for t, end in tasks_needing_no_answer(ws, room, tasks).items()}
    return {q.id: _Over(ended[q.task][1]) for q in questions if q.task in ended and ended[q.task][0] > q.asked}


def withdraw_ended(ws: Path, close_row, manager=None, now=None, only_replaced: bool = False) -> tuple:
    """(withdrawn, errors), a line each. `close_row(ws, ask_id, line)` closes the row with `line` as its reason:
    (whether this closed it, message, whether nothing is left to do). `only_replaced` asks neither the server
    about tasks nor GitHub: it is for the moment a new question has gone out."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    manager = manager or cards.manager_for(ws)
    if not (_waiting_asks(ws) or _waiting_cards(manager) or Withdrawals(ws).entries()
            or Replacements(ws).entries()):
        return [], []  # and nothing is written
    try:
        with locked_file(Withdrawals(ws).dir / ".lock", timeout=0):
            return _withdraw(ws, close_row, manager, now, only_replaced)
    except LockTimeout:
        return [], []  # another pass is at it


def _withdraw(ws: Path, close_row, manager, now: float, only_replaced: bool) -> tuple:
    notes, asks, live = Withdrawals(ws), _waiting_asks(ws), _waiting_cards(manager)
    done, errors = [], []
    questions = _questions(ws, manager, asks, live, errors)
    over = _replaced(ws, manager, questions, errors)
    found = {**dict(notes.entries()), **{a: r["withdraw"].get("over") for a, r in asks}}
    noted = {q.id: _apart(errors, q.id, lambda n=found[q.id]: _over_of(n))
             for q in questions if q.id not in over and found.get(q.id)}
    noted = {a: o for a, o in noted.items() if o}
    over.update({a: o for a, o in noted.items() if not o.reopens})
    if not only_replaced:
        over.update(_ended_prs([q for q in questions if q.id not in over], now))
        over.update(_stopped_tasks(ws, [q for q in questions if q.id not in over]))
    # Closed without a merge when it was noted, and not known to be now.
    unsure = {a: o for a, o in noted.items() if a not in over}
    opened = set() if only_replaced else _open_again({o.reopens for o in unsure.values()})
    needed = {**{a: False for a in over}, **{a: True if o.reopens in opened else None for a, o in unsure.items()}}
    over.update(unsure)
    for ask_id, rec in asks:
        if ask_id not in over:
            continue
        reason = over[ask_id].reason
        closed, why = _apart(errors, ask_id, lambda a=ask_id, r=rec: _close_question(ws, a, r, now, over[a], needed[a])) \
            or (False, "")
        if why:
            errors.append(f"question {ask_id}: {reason}, but it is {why}")
        if closed:
            row = _apart(errors, ask_id, lambda a=ask_id, r=reason: close_row(ws, a, f"{REASON}{r}."))
            if row is None:
                continue  # reported; the next pass closes the row
            _, msg, settled = row
            if settled:
                RoomAsks(ws).delete(ask_id)
                done.append(f"{ask_id}: withdrawn, {reason}")
            else:
                errors.append(_row_open(ask_id, reason, msg))
    for req in live:
        ask_id = req.subject["ask_id"]
        if needed.get(ask_id):
            notes.delete(ask_id)
        elif ask_id in over:
            notes.save(ask_id, {"card": req.id, **over[ask_id]._asdict()})
    for ask_id, note in notes.entries():
        if needed.get(ask_id, False) is not False:
            continue
        if _apart(errors, ask_id, lambda a=ask_id, n=note: _finish(ws, close_row, manager, a, n, errors)):
            done.append(f"{ask_id}: withdrawn, {note['reason']}")
    _forget_settled(ws, manager)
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
