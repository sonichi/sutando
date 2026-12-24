"""The owner's decision-card clicks on pending questions, handed to one consumer at a time.

A card for a question is a HITL `choice` requirement with runtime `pending-questions`, guard and
`subject.ask_id` set to the ask id, and `subject.choices` = {action id: consequence}. The bridge
records a click (`chosen_action`) and forwards it as a `hitl_click` task; `clicks` turns each
recorded click into an actionable choice:

- Every pass runs under one exclusive lock beside the HITL store, so the lock's holder is the only
  live claimant. A pass waits LOCK_WAIT_SEC for it, the health probe not at all, and an ack does
  not take it. A claim still marked `claiming` was left by a pass that died; it is retried with
  the same token.
- The pass claims the click (a token, saved atomically), then the adapter closes the row as
  Answered in one guarded write that requires the owner's Status to be open and leaves the token
  beside the Closed mark. A refusal whose token is this claim's is its own earlier close;
  any other refusal makes the click stale (card cancelled). A close the room cannot verify (an
  outage) defers the click: nothing is handed over and the claim stays to be retried.
- On a close the claim is recorded `handed` with a new lease BEFORE the choice is returned. The
  lease is pending_questions_lease's elapsed-time lease: it expires once HANDED_LEASE_SEC has been
  credited across passes, each pass crediting at most LEASE_MAX_STEP_SEC and nothing for a
  backward step, so no wall-clock step can expire or stretch it. Later passes report the claim as
  "awaiting ack"; `ack_click` with its token settles it. Once expired it is re-offered ONCE with a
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
import time
from contextlib import contextmanager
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
# How long a pass waits for another pass's lock before giving up for this round. Unbounded, every
# scheduled reader queues behind one hung holder and the queue never drains.
LOCK_WAIT_SEC = 30.0
CORE = "core"


def session_asker(environ=None) -> str:
    """Which session this process belongs to: a pool worker's id, else `core`. Stable across its restarts."""
    env = os.environ if environ is None else environ
    return env.get("SUTANDO_WORKER_ID") or env.get("SUTANDO_INSTANCE_ID") or CORE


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


def clicks_lock(manager):
    """The pass lock; raises file_lock.LockTimeout when another pass holds it past LOCK_WAIT_SEC."""
    from file_lock import locked_file  # noqa: PLC0415
    return locked_file(Path(manager.store.root).parent / LOCK_NAME, create_mode=0o600, timeout=LOCK_WAIT_SEC)


class ClicksBusy(TimeoutError):
    """A clicks pass holds the lock; the probe does not wait for it."""


@contextmanager
def clicks_lock_nowait(manager):
    """The clicks lock, or ClicksBusy at once when a pass holds it: a pass can hold it for minutes,
    and the health check's probe must never queue behind it."""
    from file_lock import try_lock_fd, unlock_fd  # noqa: PLC0415
    path = Path(manager.store.root).parent / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not try_lock_fd(fd):
            raise ClicksBusy("a decision-card clicks pass is running")
        try:
            yield fd
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def answered_cards(manager) -> list:
    """Every question card the owner clicked that is not settled, oldest first."""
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
                    "words": req.answer if isinstance(req.answer, str) else (req.answer or {}).get("text")
                    if isinstance(req.answer, dict) else None,
                    "room": req.room or None,
                    "asker": subject.get("asker") or subject.get("by_worker") or CORE,
                    "claim": dict(subject.get("claim") or {})})
    return out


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


def cancel_if_pending(manager, hitl_id: str) -> bool:
    """Cancel the card only while it is still unclicked, re-read under the store lock a click takes."""
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    with manager.store.locked():
        req = manager.get(hitl_id)
        if req is None or req.status != STATUS_PENDING:
            return False
        manager.cancel(hitl_id)
        return True


def retire_cards(manager, ask_id: str) -> list:
    """Cancel every live card of this question (clicked or not); returns their ids."""
    gone = []
    for req in manager.active():
        if req.runtime == CARD_RUNTIME and ((req.subject or {}).get("ask_id") or req.guard) == ask_id:
            manager.cancel(req.id)
            gone.append(req.id)
    return gone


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


def clicks(workspace: Path, closer, manager=None, now: Optional[float] = None,
           caller: Optional[str] = None) -> list:
    """One dict per unsettled click on `caller`'s own cards (default this session), oldest first:
    the choice plus `actionable` (True in the pass that hands it over, and once more when a
    handed claim outlived its deadline unacked: `reoffered`), `needs_attention` (unacked past the deadline after that single re-offer),
    `token` (what `ack_click` must carry), `stale`, `deferred`, `handed_before`, `closed` and
    `close_message`. `closer(ws, ask_id, token)` returns (closed | stale | deferred,
    message)."""
    ws = Path(workspace)
    manager = manager or manager_for(ws)
    caller = caller or session_asker()
    clock = time.time if now is None else (lambda: now)  # sampled at each transition, inside the lock
    out = []
    with clicks_lock(manager):
        for c in answered_cards(manager):
            if not is_callers(ws, c["asker"], caller):
                continue
            claim = c.pop("claim")
            handed = claim.get("state") == HANDED
            entry = {**c, "actionable": False, "reoffered": False, "needs_attention": False, "stale": False,
                     "deferred": False, "handed_before": handed, "closed": handed, "token": None,
                     "close_message": "closed earlier by this click"}
            if handed:
                claim = _advanced(manager, c, claim, clock())
                if lease_mod.expired(claim.get("lease"), HANDED_LEASE_SEC):
                    if int(claim.get("reoffers") or 0) < MAX_REOFFERS:
                        claim = {**claim, "lease": lease_mod.new(clock()), "handed_at": clock(), "token": _token(),
                                 "reoffers": int(claim.get("reoffers") or 0) + 1}
                        if stamp_claim(manager, c["hitl_id"], claim):
                            entry.update(actionable=True, reoffered=True, token=claim["token"])
                        else:
                            entry.update(_retired(manager, c))
                    else:
                        entry.update(needs_attention=True, token=claim.get("token"))
                out.append(entry)
                continue
            if not claim.get("token"):
                claim = {"token": _token(), "state": CLAIMING}
                if not stamp_claim(manager, c["hitl_id"], claim):
                    entry.update(_retired(manager, c))
                    out.append(entry)
                    continue
            outcome, entry["close_message"] = _close(closer, ws, c, claim["token"])
            if outcome == CLOSED:
                if stamp_claim(manager, c["hitl_id"], {**claim, "state": HANDED, "handed_at": clock(),
                                                       "lease": lease_mod.new(clock())}):
                    entry.update(actionable=True, closed=True, token=claim["token"])
                else:
                    entry.update(_retired(manager, c), closed=True)
            elif outcome == STALE:
                manager.cancel(c["hitl_id"])
                _archive_if_laneless(manager, ws, c, clock())
                entry["stale"] = True
            else:
                entry["deferred"] = True  # the claim stays `claiming`, to be retried
            out.append(entry)
    return out


def due_clicks(workspace: Path, manager=None, now: Optional[float] = None,
               caller: Optional[str] = None) -> list:
    """Ask ids `caller`'s `clicks` pass would act on, or that need the owner's attention: a click never
    processed, a claim left `claiming` (deferred, or its pass died), or a handed claim whose lease
    expired (to be re-offered, or listed NEEDS ATTENTION once its re-offer is used). Its only write
    is crediting this pass to each handed lease, any session's, under the clicks lock, so a host whose
    clicks pass runs only on demand still ages its leases on the health check's cadence. ClicksBusy
    while a pass holds the lock."""
    manager = manager or manager_for(workspace)
    caller = caller or session_asker()
    clock = time.time if now is None else (lambda: now)
    out = []
    with clicks_lock_nowait(manager):
        for c in answered_cards(manager):
            claim = c["claim"]
            owed = claim.get("state") != HANDED or lease_mod.expired(
                _advanced(manager, c, claim, clock()).get("lease"), HANDED_LEASE_SEC)
            if owed and is_callers(workspace, c["asker"], caller):
                out.append(c["ask_id"])
    return out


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
    first wins, and an acked choice is never re-offered."""
    manager = manager or manager_for(workspace)
    with manager.store.locked():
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
    return False, f"no handed-out click for {ask_id} to acknowledge"
