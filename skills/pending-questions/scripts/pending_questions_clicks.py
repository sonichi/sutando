"""The owner's decision-card clicks on pending questions, handed to one consumer at a time.

A card for a question is a HITL `choice` requirement with runtime `pending-questions`, guard and
`subject.ask_id` set to the ask id, and `subject.choices` = {action id: consequence}. The bridge
records a click (`chosen_action`) and forwards it as a `hitl_click` task; `clicks` turns each
recorded click into an actionable choice:

- Two locks beside the HITL store. The clicks lock covers a change of state (lease credit, a claim,
  a handoff) and is held for one local write at a time: never across a store call. The pass lock,
  one per calling session, lets one pass at a time close that session's clicks; only another pass
  of the same session waits for it. Both waits, and those for the HITL store's own lock, end after
  LOCK_WAIT_SEC. An older engine's pass holds the clicks lock throughout and saves its claim without
  re-reading, so a claim is never saved outside that lock.
- A pass is bounded: PASS_DEADLINE_SEC for all of it, a store call that never returns included, and
  at most MAX_CLOSES closes, newest tap first. A click it does not reach keeps its state and is due
  for the next pass; one whose close was deferred goes behind those tried less often, so a close
  that always fails never holds up the rest. The second close of each pass goes to the click that
  has waited longest since its tap or its last try, so newer taps never starve an older one.
- A claim still marked `claiming` was left by a pass that died or ran out of time; it is retried
  with the same token.
- One store read tells a pass which rows are closed already. Their cards are retired from that read,
  with no store call each and outside the cap. A stale verdict cancels a card only while its claim
  still carries the token that verdict was judged by: another pass may have claimed the click and
  closed the row in between.
- The pass claims the click (a token, saved atomically), then the adapter closes the row as
  Answered in one guarded write that requires the owner's Status to be open and leaves the token
  beside the Closed mark. A refusal whose token is this claim's is its own earlier close;
  any other refusal makes the click stale (card cancelled). A close the room cannot verify (an
  outage) defers the click: nothing is handed over and the claim stays to be retried.
- On a close the claim is recorded `handed` with a new lease BEFORE the choice is returned. The
  lease is pending_questions_lease's elapsed-time lease: it expires once HANDED_LEASE_SEC has been
  credited across passes, each pass crediting at most LEASE_MAX_STEP_SEC and nothing for a
  backward step, so no wall-clock step can expire or stretch it. Later passes report the claim as
  "awaiting ack"; `ack_click` with its token settles it. Every save re-reads the claim under the HITL
  store lock, so of two passes that closed one click only one hands it over. Once expired it is re-offered ONCE with a
  fresh token and a new lease: a choice is delivered at most twice, so a consumer re-checks current
  state before acting. After that single re-offer an expired claim is listed as needing attention,
  never offered again. An ack carrying a superseded token is refused.
- A pass handles only its caller's own cards: `subject.asker` names the session that sent the card
  (`session_asker`: a pool worker's id, else `core`); a card without it is its `by_worker`'s, else
  the core's. The core also takes the cards of a worker the roster no longer has (`asker_gone`).
  Another session's click is neither claimed nor returned; `held_clicks` lists it, read-only.
"""
from __future__ import annotations

import json
import os
import inspect
import re
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

import pending_questions_lease as lease_mod

CARD_RUNTIME = "pending-questions"
CLAIMING, HANDED = "claiming", "handed"
CLOSED, STALE, DEFERRED = "closed", "stale", "deferred"
LOCK_NAME = "pending-questions-clicks.lock"
# A handed choice not acked within this long is offered again, once: a consumer that died after
# the handoff must not strand it, and no choice is delivered more than twice.
HANDED_LEASE_SEC = 600
# The most one pass credits: the health check's launchd fallback runs every 300 s, so on a host
# where it runs real and credited time agree, and no single clock jump spends the whole lease.
LEASE_MAX_STEP_SEC = 300
MAX_REOFFERS = 1
# How long a wait for either lock lasts. Unbounded, every scheduled reader queues behind one hung
# holder and the queue never drains.
LOCK_WAIT_SEC = 30.0
# The health probe's wait: long enough for one state change, short enough for a check run every pass.
PROBE_WAIT_SEC = 2.0
# All of one pass, its store calls included. A click it does not reach is due for the next pass.
PASS_DEADLINE_SEC = 120.0
# The most clicks one pass closes and hands over: each must be acted on and acked within the lease.
MAX_CLOSES = 5
# A pass still holding its lock this long after it started is reported: it is past its deadline.
STUCK_PASS_SEC = 300.0
PASS_LOCK_PREFIX = "pending-questions-clicks-pass."
CORE = "core"


def session_asker(environ=None) -> str:
    """Which session this process belongs to: a pool worker's id, else `core`. Stable across its restarts."""
    env = os.environ if environ is None else environ
    return env.get("SUTANDO_WORKER_ID") or env.get("SUTANDO_INSTANCE_ID") or CORE


def asker_of(subject: dict) -> str:
    """The session a card's subject names: the one that sent it."""
    return subject.get("asker") or subject.get("by_worker") or CORE


def asker_gone(workspace, asker: str) -> bool:
    """A valid roster shows the worker that asked as retired, or no longer has it. A stopped worker is still
    in it, and a missing or unreadable roster proves nothing: each keeps its answers, however long."""
    import roster_membership  # noqa: PLC0415
    if asker == CORE:
        return False
    try:
        rows = json.loads((Path(workspace) / "state" / "roster.json").read_text(encoding="utf-8"))["workers"]
        return asker not in roster_membership.members(rows)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def is_callers(workspace, asker: str, caller: str) -> bool:
    """`caller` may take the click: it sent the card, or it is the core and the sender is gone."""
    return asker == caller or (caller == CORE and asker_gone(workspace, asker))


def manager_for(workspace):
    from hitl.cards import manager_for as store_manager  # noqa: PLC0415
    return store_manager(Path(workspace))


def _lock_dir(manager) -> Path:
    return Path(manager.store.root).parent


def _holder(path: Path) -> dict:
    """{pid, since} the lock's holder wrote on taking it; {} when it wrote none (an older engine)."""
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _holder_text(path: Path) -> str:
    h = _holder(path)
    if not h.get("pid"):
        return "a process that did not record its pid"
    since = h.get("since")
    age = max(0, int(time.time() - since)) if isinstance(since, (int, float)) else None
    return f"pid {h['pid']}" + (f", for {age // 60} min" if age is not None and age >= 60 else "")


@contextmanager
def _held_lock(path: Path, timeout: float, what: str):
    """`path` held and signed with this pid; file_lock.LockTimeout naming the holder after `timeout`."""
    from file_lock import LockTimeout, locked_file  # noqa: PLC0415
    lock = locked_file(path, create_mode=0o600, timeout=timeout)
    try:
        fd = lock.__enter__()
    except LockTimeout:
        raise LockTimeout(f"{what} is held by {_holder_text(path)}; gave up after {timeout:g}s") from None
    try:
        _sign(fd, {"pid": os.getpid(), "since": time.time()})
        yield fd
    finally:
        _sign(fd, None)
        lock.__exit__(None, None, None)


def _sign(fd: int, holder: Optional[dict]) -> None:
    try:
        os.ftruncate(fd, 0)
        if holder:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(holder).encode())
    except OSError:
        pass  # the record only names the holder in a message; the lock is the lock


def clicks_lock(manager, timeout: Optional[float] = None):
    """The state lock, for local writes only: no store call is ever made while it is held."""
    return _held_lock(_lock_dir(manager) / LOCK_NAME, LOCK_WAIT_SEC if timeout is None else timeout,
                      "the decision-card clicks lock")


@contextmanager
def _store_wait(manager, seconds: float):
    """Within the block, a wait for the card store's own lock ends after `seconds` with LockTimeout. The
    store's other users keep waiting as before."""
    store = manager.store
    was, store.lock_timeout = store.lock_timeout, seconds
    try:
        yield
    finally:
        store.lock_timeout = was


def _pass_path(manager, caller: str) -> Path:
    return _lock_dir(manager) / f"{PASS_LOCK_PREFIX}{re.sub(r'[^A-Za-z0-9_-]', '_', caller)[:64]}.lock"


def pass_lock(manager, caller: str):
    """One pass at a time per calling session."""
    return _held_lock(_pass_path(manager, caller), LOCK_WAIT_SEC, f"another clicks pass of {caller}: its lock")


class ClicksBusy(TimeoutError):
    """This session's clicks pass is running, within its time: it is already doing what is owed."""


def _is_held(path: Path) -> bool:
    """Whether another holder has the lock now. Never waits."""
    from file_lock import try_lock_fd, unlock_fd  # noqa: PLC0415
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return False
    try:
        if not try_lock_fd(fd):
            return True
        unlock_fd(fd)
        return False
    finally:
        os.close(fd)


def _overdue(path: Path) -> bool:
    since = _holder(path).get("since")
    return isinstance(since, (int, float)) and time.time() - since > STUCK_PASS_SEC


def stuck_holder(manager) -> Optional[str]:
    """Who keeps clicks from being taken, and whose: a pass far past its deadline (its own session's), or
    a holder of the state lock or of the card store's lock that one write does not explain, such as a
    pass of an older engine (everyone's). None when nothing does. Read-only."""
    root, store_lock = _lock_dir(manager), Path(manager.store.root) / ".lock"
    for path in sorted(root.glob(PASS_LOCK_PREFIX + "*.lock")):
        if _is_held(path) and _overdue(path):
            who = path.name[len(PASS_LOCK_PREFIX):-len(".lock")]
            return (f"the clicks pass of {who} ({_holder_text(path)}) is past its {PASS_DEADLINE_SEC:g} s limit: "
                    "that session takes no click until that process ends; other sessions still take theirs")
    for path, what in ((root / LOCK_NAME, "the decision-card clicks lock"), (store_lock, "the card store's lock")):
        until = time.monotonic() + PROBE_WAIT_SEC
        while _is_held(path):
            if time.monotonic() >= until:
                return f"{what} is held by {_holder_text(path)}: no session can take a click until that process ends"
            time.sleep(0.05)
    return None


def answered_cards(manager) -> list:
    """Every question card the owner clicked that is not settled, oldest first."""
    from chat_redaction import redact_chat_body  # noqa: PLC0415
    from hitl.replies import words_with  # noqa: PLC0415
    from hitl.schema import STATUS_IN_PROGRESS  # noqa: PLC0415
    out = []
    for req in sorted(manager.active(), key=lambda r: r.created_at):
        if req.runtime != CARD_RUNTIME or req.status != STATUS_IN_PROGRESS or not req.chosen_action:
            continue
        subject = req.subject or {}
        label = next((a.label for a in req.actions if a.id == req.chosen_action), req.chosen_action)
        out.append({"hitl_id": req.id, "ask_id": subject.get("ask_id") or req.guard,
                    "action_id": req.chosen_action, "label": label,
                    "consequence": (subject.get("choices") or {}).get(req.chosen_action, ""),
                    "question": req.message, "tapped_at": req.updated_at,
                    "words": redact_chat_body(words_with(req, req.chosen_action, req.answer)) or None,
                    "room": req.room or None,
                    "asker": asker_of(subject),
                    "claim": dict(subject.get("claim") or {})})
    return out


def open_cards(workspace: Path, manager=None, caller: Optional[str] = None) -> list:
    """[{ask_id, question, asked_at, pressed_at, event_id}]: this session's own cards that are still open, oldest
    first: unanswered (`pressed_at` None), or pressed and never handed out by a clicks pass. Local and read-only."""
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    caller, manager = caller or session_asker(), manager or manager_for(workspace)
    pressed = {c["hitl_id"]: c["tapped_at"] for c in answered_cards(manager) if c["claim"].get("state") != HANDED}
    return [{"ask_id": (r.subject or {}).get("ask_id") or r.guard, "question": r.message.split("\n", 1)[0],
             "asked_at": r.created_at, "pressed_at": pressed.get(r.id), "event_id": manager.projection_target(r.id)}
            for r in sorted(manager.active(), key=lambda r: r.created_at)
            if r.runtime == CARD_RUNTIME and (r.status == STATUS_PENDING or r.id in pressed)
            and (r.subject or {}).get("asker") == caller]


def cards_of(manager, ask_id: str) -> tuple:
    """(every card of this question, live or archived, oldest first; ids of records that would not
    load, skipped so one bad record hides no other question). Read-only."""
    store, out, bad = manager.store, [], []
    ids = {p.stem for root in (store.root, store.archive_root) if root.is_dir() for p in root.glob("hitl_*.json")}
    for hitl_id in sorted(ids):
        try:
            req = manager.get(hitl_id) if store.valid_id(hitl_id) else None
        except Exception:  # noqa: BLE001
            bad.append(hitl_id)
            continue
        if req is not None and req.runtime == CARD_RUNTIME and ((req.subject or {}).get("ask_id") or req.guard) == ask_id:
            out.append(req)
    return sorted(out, key=lambda r: r.created_at), bad


def stamp_subject(manager, hitl_id: str, **fields) -> bool:
    """Merge `fields` into the card's subject in one atomic store write under the store lock. False
    when the card is gone or terminal (retired meanwhile, e.g. by a concurrent `resolve`): not saved."""
    with manager.store.locked():
        req = manager.get(hitl_id)
        if req is None or req.terminal:
            return False
        req.subject = {**(req.subject or {}), **fields}
        manager.store.save(req)
        return True


def stamp_claim(manager, hitl_id: str, claim: dict) -> bool:
    return stamp_subject(manager, hitl_id, claim=dict(claim))


def _save_unhanded(manager, hitl_id: str, change) -> Optional[dict]:
    """Save `change(claim)` on a click no pass has handed over, re-read under the store lock. The claim
    saved, or None when the card is settled or handed over meanwhile: nothing is saved."""
    with manager.store.locked():
        req = manager.get(hitl_id)
        if req is None or req.terminal:
            return None
        claim = dict((req.subject or {}).get("claim") or {})
        if claim.get("state") == HANDED:
            return None
        new = change(claim)
        return new if new == claim or stamp_claim(manager, hitl_id, new) else None


def cancel_if_pending(manager, hitl_id: str, note: str = "") -> bool:
    """Cancel the card, with `note` as its last line, only while it is still unclicked, re-read under the store
    lock a click takes."""
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    with manager.store.locked():
        req = manager.get(hitl_id)
        if req is None or req.status != STATUS_PENDING:
            return False
        manager.cancel(hitl_id, *([note] if note else []))
        return True


def retire_cards(manager, ask_id: str, note: str = "") -> list:
    """Cancel every live card of this question (clicked or not); returns their ids. `note`, the
    closed card's first line, goes on those nobody tapped."""
    gone = []
    for req in manager.active():
        if req.runtime == CARD_RUNTIME and ((req.subject or {}).get("ask_id") or req.guard) == ask_id:
            manager.cancel(req.id, "" if req.chosen_action else note)
            gone.append(req.id)
    return gone


ANSWERED_IN_CHAT = "Answered in chat: "
CLOSED_BEFORE_TAP = "Closed: the question was already closed when this tap was read"


def close_with_choice(manager, ask_id: str, chose: str) -> tuple:
    """(label, why): in one locked step, cancel this question's live cards with the note naming the option
    whose id or exact label is `chose`, unless a tap answered one or `chose` is no option: (None, why),
    nothing changed. A card an earlier run closed with this same note counts as closed now."""
    with manager.store.locked():
        mine = [r for r in manager.active()
                if r.runtime == CARD_RUNTIME and ((r.subject or {}).get("ask_id") or r.guard) == ask_id]
        now = time.time()
        live = [r for r in mine if not r.overdue(now)]
        if mine and not live:
            return None, f"the card for {ask_id} ran out of time and takes no answer; nothing changed"
        if live:
            tapped = next((r for r in live if r.chosen_action), None)
            if tapped:
                what = next((a.label for a in tapped.actions if a.id == tapped.chosen_action), tapped.chosen_action)
                return None, (f"the owner's tap on “{what}” answered the card for {ask_id}; that tap is the answer, "
                              "not the words. Nothing changed")
            found = [a for r in live for a in r.actions if chose in (a.id, a.label)]
            if not found:
                have = ", ".join(f"“{a.label}”" for a in live[0].actions)
                return None, f"“{chose}” is not an option of that card (options: {have}); nothing changed"
            for r in live:
                manager.cancel(r.id, ANSWERED_IN_CHAT + found[0].label)
            return found[0].label, ""
        earlier, _ = cards_of(manager, ask_id)
        for r in reversed(earlier):
            label = next((a.label for a in r.actions if chose in (a.id, a.label)), None)
            if label and not r.chosen_action and r.closed_note() == ANSWERED_IN_CHAT + label:
                return label, ""
        return None, f"no live decision card for {ask_id}; nothing changed"


def _token() -> str:
    return os.urandom(8).hex()


def _advanced(manager, c: dict, claim: dict, now: float) -> dict:
    """Credit this pass to a handed claim's lease (pending_questions_lease) and persist it."""
    lease = lease_mod.advance(claim.get("lease"), now, LEASE_MAX_STEP_SEC)
    if lease != claim.get("lease"):
        claim = {**claim, "lease": lease}
        stamp_claim(manager, c["hitl_id"], claim)
    return claim


def _archive_if_laneless(manager, ws: Path, c: dict, now: float) -> None:
    """A gone worker's lane never posts its settled card's last state, so it is archived here."""
    if asker_gone(ws, c["asker"]):
        from hitl.cards import archive_unposted  # noqa: PLC0415
        archive_unposted(manager, c["hitl_id"], now)


def _retired(manager, c: dict) -> dict:
    """The entry fields for a card whose claim save was refused: re-read, never actionable."""
    req = manager.get(c["hitl_id"])
    if req is not None and not req.terminal and ((req.subject or {}).get("claim") or {}).get("state") == HANDED:
        return {"actionable": False, "handed_before": True, "closed": True,
                "close_message": "handed out by another pass"}
    if req is not None and not req.terminal:
        return {"actionable": False, "deferred": True,
                "close_message": "deferred: another pass claimed this click meanwhile and hands it over, or a later pass does"}
    status = req.status if req is not None else "gone"
    return {"actionable": False, "retired": True,
            "close_message": f"not handed over: the card was settled meanwhile ({status})"}


def _close(closer, ws: Path, c: dict, token: str) -> tuple:
    """`closer(ws, ask_id, token[, answered])`: the pressed option goes along to a closer that takes it."""
    try:
        takes = len(inspect.signature(closer).parameters) >= 4
    except (TypeError, ValueError):
        takes = False
    if not takes:
        return closer(ws, c["ask_id"], token)
    return closer(ws, c["ask_id"], token, {"label": c["label"], "at": c["tapped_at"], "words": c["words"],
                                           "room": c["room"]})


class PassOverdue(TimeoutError):
    """The pass ran out of time inside a store call."""


_LEFT_BEHIND = []


def wait_for_left_behind(seconds: float) -> None:
    """Give a store call the pass gave up on time to end once its store is closed, so that this process
    does not exit while that call holds the store's own write lock."""
    until = time.monotonic() + seconds
    while _LEFT_BEHIND:
        _LEFT_BEHIND.pop().join(max(0.0, until - time.monotonic()))


def _bounded(fn, deadline: float):
    """`fn()` in a thread, given until `deadline`. A call that never returns is left behind: whatever it
    still does carries its claim's token, so the next pass recognises it as this click's own close."""
    box = {}

    def run():
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 — raised again in the caller
            box["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(max(0.0, deadline - time.monotonic()))
    if t.is_alive():
        _LEFT_BEHIND.append(t)
        raise PassOverdue(f"no answer from the store within this pass's {PASS_DEADLINE_SEC:g} s")
    if "error" in box:
        raise box["error"]
    return box["result"]


def _entry(c: dict, **fields) -> dict:
    return {**c, "actionable": False, "reoffered": False, "needs_attention": False, "stale": False,
            "deferred": False, "handed_before": False, "closed": False, "token": None, "close_message": "", **fields}


def _handed_entry(manager, c: dict, claim: dict, clock) -> dict:
    """The entry for a choice handed out before: awaiting its ack, re-offered once, or needing attention."""
    entry = _entry(c, handed_before=True, closed=True, close_message="closed earlier by this click")
    claim = _advanced(manager, c, claim, clock())
    if not lease_mod.expired(claim.get("lease"), HANDED_LEASE_SEC):
        return entry
    if int(claim.get("reoffers") or 0) >= MAX_REOFFERS:
        entry.update(needs_attention=True, token=claim.get("token"))
        return entry
    claim = {**claim, "lease": lease_mod.new(clock()), "handed_at": clock(), "token": _token(),
             "reoffers": int(claim.get("reoffers") or 0) + 1}
    if stamp_claim(manager, c["hitl_id"], claim):
        entry.update(actionable=True, reoffered=True, token=claim["token"])
    else:
        entry.update(_retired(manager, c))
    return entry


def _retire_stale(manager, ws: Path, c: dict, token: Optional[str], now: float) -> bool:
    """Cancel a click whose question was closed otherwise. `token` is the claim token the stale verdict was
    judged by (None: no claim yet). Under the store lock the claim must still carry it: with any other,
    the close that looked foreign may be this click's own, by the pass that claimed it meanwhile."""
    with manager.store.locked():
        claim = _save_unhanded(manager, c["hitl_id"], lambda claim: claim)
        if claim is None or claim.get("token") != token:
            return False
        manager.cancel(c["hitl_id"], CLOSED_BEFORE_TAP)
        _archive_if_laneless(manager, ws, c, now)
    return True


def _hand_over(manager, c: dict, token: str, clock) -> bool:
    """Record the closed click `handed`, with a new lease, before the choice is returned."""
    def handed(claim):
        return {"token": token, "state": HANDED, "handed_at": clock(), "lease": lease_mod.new(clock())}
    with clicks_lock(manager):
        return _save_unhanded(manager, c["hitl_id"], handed) is not None


def _take(manager, ws: Path, closer, c: dict, claim: dict, verdict: Optional[tuple], deadline: float, clock) -> tuple:
    """(entry, go on) for one click not handed over yet: claim it, close its row, hand it over. The claim
    and the handoff each take the clicks lock, the close never; `go on` is False once the store or the
    time has run out. A TimeoutError from a lock leaves the click to a later pass."""
    entry = _entry(c)
    with clicks_lock(manager):  # an older engine's pass would save its own token over one written beside it
        claim = _save_unhanded(manager, c["hitl_id"], lambda was: {**was, "token": was.get("token") or _token(),
                                                                   "state": CLAIMING})
    if claim is None:
        entry.update(_retired(manager, c))
        return entry, True
    go_on = True
    if verdict is None:
        try:
            verdict = _bounded(lambda: _close(closer, ws, c, claim["token"]), deadline)
        except PassOverdue as e:
            verdict, go_on = (DEFERRED, f"deferred: {e}"), False
        except Exception as e:  # noqa: BLE001 — the choices this pass handed over must still be returned
            verdict = DEFERRED, f"deferred: the close failed ({type(e).__name__}: {e})"
    outcome, entry["close_message"] = verdict
    if outcome == STALE:
        if _retire_stale(manager, ws, c, claim["token"], clock()):
            entry["stale"] = True
        else:
            entry.update(_retired(manager, c))
        return entry, go_on
    if outcome == CLOSED:
        try:
            if _hand_over(manager, c, claim["token"], clock):
                entry.update(actionable=True, closed=True, token=claim["token"])
            else:
                entry.update({"closed": True, **_retired(manager, c)})
            return entry, go_on
        except TimeoutError as e:  # closed under this claim's token: the next pass hands it over
            entry.update(deferred=True, close_message=f"{entry['close_message']}; not handed over yet: {e}")
            return entry, False
    entry["deferred"] = True  # the claim stays `claiming`, to be retried
    if getattr(closer, "down", None):
        return entry, False  # says nothing about this click, so it keeps its place in line
    _save_unhanded(manager, c["hitl_id"], lambda was: {**was, "tries": int(was.get("tries") or 0) + 1,
                                                       "tried_at": clock()})
    return entry, go_on


def _in_turn(todo: list, settled: dict) -> list:
    """The order a pass takes its (card, claim) pairs in: those tried less often first, newest tap first
    among equals. Of those that need a close the one waiting longest goes second: however many newer
    taps each pass finds, every click comes up in the end. Second, so the tap just made is not held up."""
    order = sorted(todo, key=lambda t: (int(t[1].get("tries") or 0), -t[0]["tapped_at"]))
    live = [t for t in order if (settled.get(t[0]["hitl_id"]) or (None,))[0] != STALE]
    if len(live) > 2:
        longest = min(live[1:], key=lambda t: t[1].get("tried_at") or t[0]["tapped_at"])
        order = [t for t in order if t is not longest]
        order.insert(next(i for i, t in enumerate(order) if t is live[0]) + 1, longest)
    return order


def clicks(workspace: Path, closer, manager=None, now: Optional[float] = None,
           caller: Optional[str] = None) -> list:
    """One dict per unsettled click on `caller`'s own cards (default this session) this pass reached,
    in the order of `_in_turn`: the choice plus `actionable` (True in the pass that hands it over, and once more when a
    handed claim outlived its deadline unacked: `reoffered`), `needs_attention` (unacked past the deadline after that single re-offer),
    `token` (what `ack_click` must carry), `stale`, `deferred`, `handed_before`, `closed` and
    `close_message`. A click it did not reach is still in `due_clicks`. `closer(ws, ask_id, token)`
    returns (closed | stale | deferred, message). It may have `settled({hitl_id: (ask_id, token)})`, the
    verdicts one store read gives by card, and `down`, truthy once the store itself does not answer."""
    ws = Path(workspace)
    manager = manager or manager_for(ws)
    caller = caller or session_asker()
    clock = time.time if now is None else (lambda: now)  # sampled at each transition, inside the lock
    out, todo = [], []
    with pass_lock(manager, caller), _store_wait(manager, LOCK_WAIT_SEC):
        deadline = time.monotonic() + PASS_DEADLINE_SEC
        with clicks_lock(manager):
            for c in sorted(answered_cards(manager), key=lambda c: -c["tapped_at"]):
                if not is_callers(ws, c["asker"], caller):
                    continue
                claim = c.pop("claim")
                if claim.get("state") == HANDED:
                    try:
                        out.append(_handed_entry(manager, c, claim, clock))
                    except TimeoutError:  # nothing saved for this one; what was re-offered must be returned
                        if not any(e["actionable"] for e in out):
                            raise
                        return out
                else:
                    todo.append((c, claim))
        settled, closes, go_on = {}, 0, True
        if todo and hasattr(closer, "settled"):
            try:
                settled = _bounded(lambda: closer.settled({c["hitl_id"]: (c["ask_id"], claim.get("token"))
                                                           for c, claim in todo}), deadline)
            except Exception:  # noqa: BLE001 — nothing was claimed: every click is due as before
                return out
        for c, claim in _in_turn(todo, settled):
            if time.monotonic() >= deadline:
                break
            verdict = settled.get(c["hitl_id"])
            try:
                if verdict is not None and verdict[0] == STALE:
                    done = _retire_stale(manager, ws, c, claim.get("token"), clock())
                    out.append(_entry(c, stale=True, close_message=verdict[1]) if done
                               else {**_entry(c), **_retired(manager, c)})
                elif go_on and closes < MAX_CLOSES:
                    closes += 1
                    entry, go_on = _take(manager, ws, closer, c, claim, verdict, deadline, clock)
                    out.append(entry)
            except TimeoutError as e:  # a local lock is held: every click left keeps its state
                out.append(_entry(c, deferred=True, close_message=f"deferred: {e}"))
                break
        _mark_alone(manager, out)
    return out


def _mark_alone(manager, out: list) -> None:
    """Where this pass handed over one choice and no other, note it on the claim: only then does the press task's
    result show which choice was acted on. Unmarked, the card waits for its `ack` as ever."""
    given = [e for e in out if e["actionable"]]
    if len(given) != 1:
        return
    with suppress(TimeoutError), manager.store.locked():
        for c in answered_cards(manager):
            if c["ask_id"] == given[0]["ask_id"] and c["claim"].get("token") == given[0]["token"]:
                stamp_claim(manager, c["hitl_id"], {**c["claim"], "alone": True})


def due_clicks(workspace: Path, manager=None, now: Optional[float] = None,
               caller: Optional[str] = None) -> list:
    """Ask ids `caller`'s `clicks` pass would act on, or that need the owner's attention: a click never
    processed, a claim left `claiming` (deferred, or its pass died), or a handed claim whose lease
    expired (to be re-offered, or listed NEEDS ATTENTION once its re-offer is used). Its only write
    is crediting this pass to each handed lease, any session's, under the clicks lock, so a host whose
    clicks pass runs only on demand still ages its leases on the health check's cadence. ClicksBusy
    while `caller`'s pass runs within its time; file_lock.LockTimeout after PROBE_WAIT_SEC when the
    clicks lock or the card store's lock is held."""
    manager = manager or manager_for(workspace)
    caller = caller or session_asker()
    clock = time.time if now is None else (lambda: now)
    out = []
    path = _pass_path(manager, caller)
    if _is_held(path) and not _overdue(path):
        raise ClicksBusy(f"a decision-card clicks pass is running ({_holder_text(path)})")
    with clicks_lock(manager, PROBE_WAIT_SEC), _store_wait(manager, PROBE_WAIT_SEC):
        for c in answered_cards(manager):
            claim = c["claim"]
            owed = claim.get("state") != HANDED or lease_mod.expired(
                _advanced(manager, c, claim, clock()).get("lease"), HANDED_LEASE_SEC)
            if owed and is_callers(workspace, c["asker"], caller):
                out.append(c["ask_id"])
    return out


def unhanded_clicks(workspace: Path, manager=None, caller: Optional[str] = None) -> list:
    """Ask ids of `caller`'s own clicks no pass has handed over yet. Read-only, and it takes no lock."""
    caller = caller or session_asker()
    return [c["ask_id"] for c in answered_cards(manager or manager_for(workspace))
            if c["claim"].get("state") != HANDED and is_callers(workspace, c["asker"], caller)]


def held_clicks(workspace: Path, manager=None, now: Optional[float] = None,
                caller: Optional[str] = None) -> list:
    """[{ask_id, asker, overdue, handed, handed_at}] for clicks waiting on a session other than `caller`:
    not handed out yet, or handed out (`handed`, last at `handed_at`) and its lease ran out unacked.
    `overdue`: that, or tapped HANDED_LEASE_SEC ago and still not handed out. Read-only: no claim, no
    lease credit."""
    manager = manager or manager_for(workspace)
    caller = caller or session_asker()
    now = time.time() if now is None else now
    out = []
    for c in answered_cards(manager):
        if is_callers(workspace, c["asker"], caller):
            continue
        handed = c["claim"].get("state") == HANDED
        overdue = (lease_mod.expired(c["claim"].get("lease"), HANDED_LEASE_SEC) if handed
                   else now - c["tapped_at"] >= HANDED_LEASE_SEC)
        if overdue or not handed:
            out.append({"ask_id": c["ask_id"], "asker": c["asker"], "overdue": overdue, "handed": handed,
                        "handed_at": c["claim"].get("handed_at") if handed else None})
    return out


def ack_click(workspace: Path, ask_id: str, token: str, manager=None) -> tuple:
    """(done, message): the consumer that holds this question's handed choice acted on it. The
    token must be the claim's current one: after a re-offer, the earlier consumer's ack is stale.
    It takes the HITL store lock, not the clicks lock, so a running pass never delays it past the
    lease. A pass's own claim save takes that lock too and refuses a settled card: whichever is
    first wins, and an acked choice is never re-offered. LockTimeout after LOCK_WAIT_SEC, nothing changed."""
    manager = manager or manager_for(workspace)
    with _store_wait(manager, LOCK_WAIT_SEC), manager.store.locked():
        for c in answered_cards(manager):
            claim = c["claim"]
            if c["ask_id"] != ask_id or claim.get("state") != HANDED:
                continue
            if claim.get("token") != token:
                return False, (f"stale ack for {ask_id}: that choice was re-offered to another consumer "
                               "after its lease ran out; nothing changed")
            manager.resolve(c["hitl_id"])
            _archive_if_laneless(manager, Path(workspace), c, time.time())
            return True, f"acknowledged {ask_id} ({c['hitl_id']})"
        for r in cards_of(manager, ask_id)[0]:
            claim = (r.subject or {}).get("claim") or {}
            if claim.get("by_result") and claim.get("token") == token:
                return True, f"{ask_id} was closed already, by its task's result"
    return False, f"no handed-out click for {ask_id} to acknowledge"


def ack_event(workspace: Path, event_id: str, manager=None, caller: Optional[str] = None) -> tuple:
    """(done, message): the task started by the press on card message `event_id` is finished, so that card is.
    Only a choice handed to `caller` by a pass that gave it no other: after a pass with several, or none, it is not
    known to be acted on, so it stays for its `ack` and is offered again."""
    manager = manager or manager_for(workspace)
    caller = caller or session_asker()
    with _store_wait(manager, LOCK_WAIT_SEC), manager.store.locked():
        for c in answered_cards(manager):
            if (manager.projection_target(c["hitl_id"]) == event_id and c["claim"].get("state") == HANDED
                    and c["claim"].get("alone") and is_callers(workspace, c["asker"], caller)):
                stamp_claim(manager, c["hitl_id"], {**c["claim"], "by_result": True})
                manager.resolve(c["hitl_id"])
                _archive_if_laneless(manager, Path(workspace), c, time.time())
                return True, (f"closed the card {c['label']!r} was pressed on ({c['ask_id']}) with this result; "
                              "if you haven't acted on it yet, do it now: it isn't offered again")
    return False, "no handed-out click on that message"


def settle_acted(workspace: Path, ask_id: str, record, manager=None, caller: Optional[str] = None) -> tuple:
    """(done, message): `caller` acted on this click from an ordinary message, so no pass may offer it.
    `record(card)` -> (recorded, message) keeps the question's close locally; no store call is made and
    no pass is waited for. Only a click of `caller`'s own card that no pass handed over: a handed one is
    settled by `ack_click`, whose token says which consumer acted."""
    manager = manager or manager_for(workspace)
    caller = caller or session_asker()
    with _store_wait(manager, LOCK_WAIT_SEC), manager.store.locked():
        for c in answered_cards(manager):
            if c["ask_id"] != ask_id:
                continue
            if not is_callers(workspace, c["asker"], caller):
                return False, f"{ask_id} was asked by {c['asker']}; only that session can say it acted on the answer"
            if c["claim"].get("state") == HANDED:
                return False, f"{ask_id} was handed out by a clicks pass: ack it with the token that pass printed"
            ok, msg = record(c)
            if not ok:
                return False, msg
            manager.resolve(c["hitl_id"])
            _archive_if_laneless(manager, Path(workspace), c, time.time())
            return True, f"settled {ask_id} ({c['hitl_id']}): acted on as a message; {msg}"
    return False, f"no unsettled click for {ask_id}"
