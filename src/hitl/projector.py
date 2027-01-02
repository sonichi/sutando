"""Projects HumanRequirement state into Matrix via an injected sender.

Requirement state is authority; every Matrix event is a projection of one
revision. First projection of a requirement is a CREATE (op:message carrying
the space.ag2.hitl content field, same additive extra_content mechanism as
the a2ui review card); every later revision is an EDIT targeting the CREATE
event. The Manager's projection ledger makes this idempotent: a send that
fails records nothing and is retried whole on the next drive; a duplicate
drive re-sends with the same dedupe key and the gateway absorbs it.

The sender is adapter-injected (a callable posting one room-op payload and
returning the gateway's dict answer) — this module never imports a bridge.
"""

from __future__ import annotations

import time
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

try:
    from ..send_failure_policy import ROOM_REFUSAL_ATTEMPTS, is_room_membership_refusal  # vendored
except ImportError:
    from send_failure_policy import ROOM_REFUSAL_ATTEMPTS, is_room_membership_refusal    # src/

from . import held as held_taps, renotify
from .manager import HitlManager
from .schema import (
    CATEGORY_BLOCKED,
    CATEGORY_DECISION,
    HumanRequirement,
    STATUS_CANCELLED,
    STATUS_EXPIRED,
    STATUS_RESOLVED,
    NOTICE_FIELD,
    WIRE_FIELD,
    category_of,
    wire_safe,
)

Sender = Callable[[Dict], Dict]
Clock = Callable[[], float]

# A card the relay refuses outright is retried this many times, spaced out, then marked failed.
PROJECTION_MAX_REFUSALS = 5
PROJECTION_RETRY_BASE_S = 30.0
PROJECTION_RETRY_MAX_S = 600.0
# The only answers that judge one payload; every other status is the endpoint's or the transport's.
_CARD_4XX = frozenset({400, 413, 422})
# (store root, id, revision) -> monotonic retry deadline; the persisted retry_at serves a restart.
_RETRY_DEADLINES: Dict[Tuple[str, str, int], float] = {}
# Seconds (monotonic) from the first refusal since an accepted send during which a pass that
# accepts nothing charges no card, the relay being as likely at fault; past it, each is charged.
PROJECTION_ENDPOINT_GRACE_S = 600.0
# A card whose first send stays unclear is only repeated under its own key, with growing pauses, for
# this long; then it is posted fresh once (a second card may then be on screen).
PROJECTION_UNCLEAR_MAX_S = 600.0
PROJECTION_UNCLEAR_PAUSE_S = 15.0
PROJECTION_UNCLEAR_PAUSE_MAX_S = 120.0
# store root -> monotonic time of the first refusal since the relay last accepted a send.
_NO_ACCEPT_SINCE: Dict[str, float] = {}


class ProjectionPass(NamedTuple):
    """One drive: accepted [(id, event_id)], refused [(id, attempt, error, retry_in_s)] still
    to be retried, and failed [(id, revision, error)] newly given up on."""
    done: List[Tuple[str, Optional[str]]]
    refused: List[Tuple[str, int, str, float]]
    failed: List[Tuple[str, int, str]]

# The card colours these two apart; a client that ignores the card field saw the
# blocking header for every kind, so a mere decision read as an alarm.
_CATEGORY_HEADS = {
    CATEGORY_BLOCKED: "⚠ Sutando needs your attention",
    CATEGORY_DECISION: "Sutando needs a decision",
}

_STATUS_LINES = {
    STATUS_RESOLVED: "✓ Resolved — Sutando has continued its work.",
    STATUS_EXPIRED: "— Expired, no longer applicable.",
    STATUS_CANCELLED: "— Cancelled.",
}
# A cleared Claude login is a sign-in; "reconnect" names restoring an AG2 Space agent token.
_KIND_STATUS_LINES = {("auth", STATUS_RESOLVED): "✓ Signed in — Sutando has continued its work."}
# A recovery button's card closes on its receipt (hitl.recovery); the message carries the outcome.
_RECEIPT_LINES = {"done": "✓ Done."}
_RECEIPT_NOT_DONE = "— Not done."
# Done, but the block it was meant to lift held: the card was closed for a fresh one.
_RECEIPT_STILL_BLOCKED = "— Still blocked."


def _closed_line(req: HumanRequirement) -> str:
    """A finished decision card's first line: that it is closed, and why where that is recorded."""
    if req.closed_note():
        return req.closed_note()
    label = next((a.label for a in req.actions if a.id == req.chosen_action), "")
    if label:
        return f"Answered: {label}"
    if req.status == STATUS_EXPIRED:
        return "Closed, no answer needed: it expired"
    return "Closed, no answer needed" if req.status == STATUS_CANCELLED else "Closed"


def fallback_body(req: HumanRequirement) -> str:
    """Plain-text rendering for clients that ignore the hitl content field."""
    device = req.wire_device() or {}
    name, host = device.get("name", ""), device.get("host", "")
    where = f" (on {host} · {name})" if host and name else f" (on {host or name})" if (host or name) else ""
    lead = _CATEGORY_HEADS.get(category_of(req.kind),
                               _CATEGORY_HEADS[CATEGORY_BLOCKED])
    # A card in plain words names who is stopped itself: no alarm and no machine name around it.
    head = req.shown_message() if (req.subject or {}).get("plain") else f"{lead} — {req.shown_message()}{where}"
    receipt = (req.subject or {}).get("receipt")
    if (req.terminal and not isinstance(receipt, dict) and category_of(req.kind) == CATEGORY_DECISION
            and not held_taps.closed(req)):
        # A client that shows only the first line must not read a finished card as an open question.
        return f"{_closed_line(req)}\n\nIt asked: {req.shown_message()}{where}"
    if req.terminal and isinstance(receipt, dict):
        closer = _RECEIPT_LINES.get(receipt.get("outcome"), _RECEIPT_NOT_DONE)
        if receipt.get("outcome") == "done" and (req.subject or {}).get("superseded"):
            closer = _RECEIPT_STILL_BLOCKED
    else:
        closer = _KIND_STATUS_LINES.get((req.kind, req.status)) or _STATUS_LINES.get(req.status)
    closer = req.closed_note() or closer
    if held_taps.closed(req):
        closer = None            # the message says how it closed; Sutando did not carry it on
    if closer:
        return f"{head}\n\n{closer}"
    return head


def _notices(manager: HitlManager, now: float) -> List[renotify.Notice]:
    return _notices_of(manager.store.entries(), now)


def _notices_of(entries: List[Tuple[HumanRequirement, Dict]], now: float) -> List[renotify.Notice]:
    entries = [(r, pj) for r, pj in entries if r.decided_by is None]
    return renotify.plan(entries, now) + renotify.failures(entries)


def _refusal_code(exc: BaseException) -> Optional[int]:
    """The status with which the relay refused this one payload, or None for anything else."""
    code = _status(exc)
    return code if code in _CARD_4XX else None


def _status(exc: BaseException) -> Optional[int]:
    code = getattr(exc, "code", None)
    code = code if isinstance(code, int) else getattr(exc, "status", None)
    return code if isinstance(code, int) else None


def _log_unclear(req: HumanRequirement) -> None:
    print(f"hitl: {req.id}: its first post stayed unclear; posting the card afresh, "
          "so a second card may be on screen", flush=True)


class _Unclear(Exception):
    """A send of this card whose result cannot be told: it may be on screen, so nothing new is posted."""


class _Held(Exception):
    """The sender sent nothing (it answered `{}`): the old key is tried again first, and the wait
    counts for nothing toward PROJECTION_UNCLEAR_MAX_S."""


def _first_card(manager: HitlManager, send: Sender, req: HumanRequirement, payload: Dict,
                target: Optional[str]) -> Optional[str]:
    """The event id to edit for `req`, which may be one this process never heard of; None to post.
    The first post of a card is tried under its own key and that key is recorded before it is sent.
    When the card has moved on with no event id kept, the relay answers that key with the first
    message and posts no second one, so repeating it gives the event id to edit (or posts the card
    if it never went out). An answer that says ok without an event id cannot be told from a post
    that went out, and so can a refusal of the repeat (the relay refuses a send for the room, the
    rate or the sender before it looks at the key): both raise `_Unclear`, and nothing under a new
    key is sent for a while. A first post that was itself clearly refused is forgotten (see
    `_forget_refused`), so the card is posted afresh at once."""
    if target:
        return target
    ledger = manager.store.projection(req.id)
    tried = ledger.get("posted_revision")
    if not isinstance(tried, int):
        manager.record_notice(req.id, {"posted_revision": req.revision})
        return None
    if tried >= req.revision:
        return None
    try:
        first = send(wire_safe({**payload, "dedupe_key": f"hitl:{req.id}:{tried}", "op": "message"}))
    except Exception as e:  # noqa: BLE001 — a clear refusal of a repeat is unclear, not "never posted"
        if _refusal_code(e) is not None:
            raise _Unclear() from e
        raise
    if first is None or first == {}:
        raise _Held()
    event_id = str(first.get("event_id") or "") if isinstance(first, dict) else ""
    if event_id:
        manager.record_projection(req.id, tried, event_id, {"room_id": payload["room_id"], **_CLEAR_UNCLEAR})
        return event_id
    raise _Unclear()                             # a refusal too: it may come before the key is looked at


def _forget_refused(manager: HitlManager, req: HumanRequirement, target: Optional[str],
                    tried_before: bool) -> None:
    """The very first post of a card, clearly refused, used no key: the card counts as never tried.
    A refusal of anything after an earlier try says nothing about whether that try went out."""
    if not target and not tried_before and isinstance(
            manager.store.projection(req.id).get("posted_revision"), int):
        manager.record_notice(req.id, {"posted_revision": None})


def _held(manager: HitlManager, req: HumanRequirement, now: float) -> None:
    """Time the sender held the repeat back is not time the card was unclear: the clock moves on."""
    ledger = manager.store.projection(req.id)
    since = ledger.get("unclear_since")
    if not isinstance(since, (int, float)):
        return
    last = ledger.get("unclear_last")
    last = last if isinstance(last, (int, float)) else now
    manager.record_notice(req.id, {"unclear_since": since + max(0.0, now - last), "unclear_last": now})


def _unclear(manager: HitlManager, req: HumanRequirement, now: float) -> None:
    """Note, in the card's ledger so a restart keeps it, that its first send is unclear: when that
    began, and when the repeat may be tried again (pauses grow, to PROJECTION_UNCLEAR_PAUSE_MAX_S)."""
    ledger = manager.store.projection(req.id)
    since = ledger.get("unclear_since")
    since = since if isinstance(since, (int, float)) else now
    tries = int(ledger.get("unclear_tries") or 0) + 1
    pause = min(PROJECTION_UNCLEAR_PAUSE_S * 2 ** (tries - 1), PROJECTION_UNCLEAR_PAUSE_MAX_S)
    manager.record_notice(req.id, {"unclear_since": since, "unclear_tries": tries,
                                   "unclear_next_at": now + pause, "unclear_last": now})


_CLEAR_UNCLEAR = {"unclear_since": None, "unclear_tries": None, "unclear_next_at": None,
                  "unclear_last": None}


def _send_card(send: Sender, payload: Dict, target: Optional[str]) -> Tuple[Dict, bool]:
    """Send one card revision -> (answer, created). An EDIT the relay answers 404 for has a
    target this homeserver does not hold, so the revision is sent again as a new card; a 404
    for that send is the endpoint's and propagates."""
    if target:
        try:
            return send(wire_safe({**payload, "op": "edit", "event_id": target})), False
        except Exception as e:  # noqa: BLE001 — only a missing target is handled here
            if _status(e) != 404:
                raise
    return send(wire_safe({**payload, "op": "message"})), True


def _detail(describe: Optional[Callable[[BaseException], str]], exc: BaseException) -> str:
    try:
        return " ".join(str(describe(exc) or "").split()) if describe else ""
    except Exception:  # noqa: BLE001 — a body that cannot be read never hides the refusal
        return ""


def _room_refusal(describe: Optional[Callable[[BaseException], str]], exc: BaseException) -> Optional[str]:
    """The relay's detail when the card's room refused the sender (a 403 no retry changes), else None."""
    code = getattr(exc, "code", None)
    code = code if isinstance(code, int) else getattr(exc, "status", None)
    if code != 403:
        return None
    detail = _detail(describe, exc)
    return detail if is_room_membership_refusal(403, detail) else None


def _backing_off(manager: HitlManager, req: HumanRequirement, now: float, mono: float,
                 ledger: Optional[Dict] = None) -> bool:
    key = (str(manager.store.root), req.id, req.revision)
    ledger = manager.store.projection(req.id) if ledger is None else ledger
    if ledger.get("refused_revision") != req.revision or ledger.get("failed_revision") == req.revision:
        _RETRY_DEADLINES.pop(key, None)
        return False
    if key in _RETRY_DEADLINES:
        return mono < _RETRY_DEADLINES[key]
    retry_at = ledger.get("retry_at") or 0
    # Past the longest wait from now, the deadline was written under a skewed clock: due now.
    return now < retry_at <= now + PROJECTION_RETRY_MAX_S


def _refuse(manager: HitlManager, req: HumanRequirement, code: int, detail: str, now: float,
            mono: float, out: "ProjectionPass", max_refusals: int = PROJECTION_MAX_REFUSALS) -> None:
    error = f"HTTP {code}: {detail[:200]}" if detail else f"HTTP {code}"
    delays: Dict[int, float] = {}

    def retry_fields(n: int) -> Dict:
        delays[n] = min(PROJECTION_RETRY_BASE_S * 2 ** (n - 1), PROJECTION_RETRY_MAX_S)
        return {"retry_at": now + delays[n]}

    got = manager.refuse_projection(req.id, req.revision, error, max_refusals, retry_fields)
    key = (str(manager.store.root), req.id, req.revision)
    if got is None:
        return  # the revision moved on or another writer's send was accepted
    n, failed = got
    if failed:
        _RETRY_DEADLINES.pop(key, None)
        out.failed.append((req.id, req.revision, error))
        return
    _RETRY_DEADLINES[key] = mono + delays[n]
    out.refused.append((req.id, n, error, delays[n]))


def pending_ids(manager: HitlManager, clock: Optional[Clock] = None,
                monotonic: Optional[Clock] = None) -> List[str]:
    """Requirement ids whose revision is ahead of their projection, or that owe
    the owner a follow-up notice (hitl.renotify).

    A caller owning retry cadence needs to tell "nothing to send" from "every
    send was refused"; `project()` returns an empty list for both.

    This WRITES: a card nobody answered by its `expires_at` is expired first, so
    this drive projects that update; and every terminal record that owes nothing
    is moved to the archive, so the per-pulse scan stays the size of the live set.
    A failed move is skipped, warned once per id, and counted in the status
    health-check reads (`archive_health`); cleanup never blocks delivery.
    """
    now, mono = (clock or time.time)(), (monotonic or time.monotonic)()
    entries = manager.store.entries()  # one read of the store: this runs every pulse
    expired = set(manager.expire_overdue(now, [r for r, _ in entries]))
    if expired:  # a card just expired is read again by its id
        fresh = ((manager.store.load(r.id) if r.id in expired else r, ledger) for r, ledger in entries)
        entries = [(r, ledger) for r, ledger in fresh if r is not None]
    owed = {r.id for n in _notices_of(entries, now) for r, _ in n.members}
    out: List[str] = []
    failed: Dict[str, BaseException] = {}
    for r, ledger in entries:
        if (manager.behind(r, ledger) and not _backing_off(manager, r, now, mono, ledger)) or r.id in owed:
            out.append(r.id)
        elif r.terminal:
            try:
                manager.archive_if_settled(r.id, now)
            except OSError as e:
                failed[r.id] = e
    manager.store.report_archive_failures(failed, now)
    return out


def project(manager: HitlManager, send: Sender, room_id: str,
            clock: Optional[Clock] = None) -> List[Tuple[str, Optional[str]]]:
    """`project_pass`, returning only the projections accepted this drive."""
    return project_pass(manager, send, room_id, clock).done


def project_pass(manager: HitlManager, send: Sender, room_id: str, clock: Optional[Clock] = None,
                 describe: Optional[Callable[[BaseException], str]] = None,
                 monotonic: Optional[Clock] = None) -> ProjectionPass:
    """Drive every requirement whose revision is ahead of its projection, then
    send each follow-up notice that is due as a NEW message. Each goes to its
    requirement's `room` when set, else to `room_id` (the owner DM), which also takes a
    notice that the requirement's room refused.

    A rejected send is skipped (nothing recorded) so the next drive retries it.
    A 403 whose room refused the sender is charged to its card alone, failing it after ROOM_REFUSAL_ATTEMPTS.
    A 400, 413 or 422 never stops the other cards in the pass. It is charged to its card
    (backed off on its own and, after PROJECTION_MAX_REFUSALS, marked failed for that
    revision) as `_settle_refusals` decides; when no card was accepted the due notices are
    still sent, then the first refusal is re-raised, carrying this pass as `.projection`.
    Any other exception from the sender propagates at once — the caller owns transport retry
    cadence, this module owns idempotency. `describe` renders a refusal's response body for the log.
    An EDIT whose target the relay answers 404 for is sent as a new card (`_send_card`).
    """
    clock = clock or time.time
    now, mono = clock(), (monotonic or time.monotonic)()
    out = ProjectionPass([], [], [])
    held: List[Tuple[HumanRequirement, int, str, BaseException]] = []
    for req in manager.store.all():
        if held_taps.unread(req, now):
            req = manager.note_held(req.id, late=True) or req
        if not manager.needs_projection(req.id) or _backing_off(manager, req, now, mono):
            continue
        target = manager.projection_target(req.id)
        payload: Dict = {
            # A card names its room when it belongs to one conversation; the reply gate checks it.
            "room_id": req.room or room_id,
            "body": fallback_body(req),
            "dedupe_key": f"hitl:{req.id}:{req.revision}",
            "extra_content": {WIRE_FIELD: req.to_wire()},
        }
        led = manager.store.projection(req.id)
        tried_before = isinstance(led.get("posted_revision"), int)
        since, fresh = led.get("unclear_since"), False
        if isinstance(since, (int, float)) and not target:
            if now - since >= PROJECTION_UNCLEAR_MAX_S:
                fresh = True                     # waited long enough: the question must still reach the owner
                _log_unclear(req)
            elif now < (led.get("unclear_next_at") or 0):
                continue
        try:
            target = None if fresh else _first_card(manager, send, req, payload, target)
            answer, created = _send_card(send, payload, target)
        except _Unclear:
            _unclear(manager, req, now)
            continue
        except _Held:
            _held(manager, req, now)
            continue
        except Exception as e:  # noqa: BLE001 — classified; anything not this card's re-raises
            code = _refusal_code(e)
            if code is None:
                refused = _room_refusal(describe, e)
                if refused is None:
                    raise
                _refuse(manager, req, 403, refused, now, mono, out, max_refusals=ROOM_REFUSAL_ATTEMPTS)
                continue
            _forget_refused(manager, req, target, tried_before)
            held.append((req, code, _detail(describe, e), e))
            continue
        if not isinstance(answer, dict) or not (answer.get("ok") or answer.get("event_id")):
            if isinstance(answer, dict) and answer.get("ok") is False:
                _forget_refused(manager, req, target, tried_before)
            continue
        event_id = str(answer.get("event_id") or "") or None
        if created and event_id is None and not fresh:
            _unclear(manager, req, now)          # ok, but nothing to edit: maybe posted
            continue
        extra = renotify.on_create(req, clock()) if created else None
        if created and event_id is not None:
            extra = {**(extra or {}), **_CLEAR_UNCLEAR}
        if created:
            # The room the card was posted in: a recovery card's tap is accepted from it alone.
            extra = {**(extra or {}), "room_id": payload["room_id"]}
        manager.record_projection(req.id, req.revision, event_id if created else None, extra,
                                  replaces=target if created else None)
        _RETRY_DEADLINES.pop((str(manager.store.root), req.id, req.revision), None)
        out.done.append((req.id, event_id))
    if out.done:
        _accepted(manager)
    first = _settle_refusals(manager, held, now, mono, out) if held else None
    if first is None:
        _send_notices(manager, send, room_id, clock(), out.done, describe)
        return out
    try:
        _send_notices(manager, send, room_id, clock(), out.done, describe)
    except Exception:  # noqa: BLE001 — the card refusal is what the caller must back off on
        pass
    raise first


def _accepted(manager: HitlManager) -> None:
    _NO_ACCEPT_SINCE.pop(str(manager.store.root), None)


def _settle_refusals(manager: HitlManager, held: List[Tuple[HumanRequirement, int, str, BaseException]],
                     now: float, mono: float, out: ProjectionPass) -> Optional[BaseException]:
    """Charge each refused card unless the refusal may be the relay's; return the refusal to
    re-raise when the relay accepted nothing this pass, so the caller's backoff engages.

    With a card accepted, every refusal is its card's and is charged at once. Otherwise no card,
    however many were refused, is charged until PROJECTION_ENDPOINT_GRACE_S has passed since the
    first refusal after an accepted send; past it each is charged, so a card's own defect still
    ends in failed.
    """
    if out.done:
        for req, code, detail, _ in held:
            _refuse(manager, req, code, detail, now, mono, out)
        return None
    in_grace = mono - _NO_ACCEPT_SINCE.setdefault(str(manager.store.root), mono) < PROJECTION_ENDPOINT_GRACE_S
    if not in_grace:
        for req, code, detail, _ in held:
            _refuse(manager, req, code, detail, now, mono, out)
    first = held[0][3]
    try:
        first.projection, first.endpoint_wide = out, in_grace  # type: ignore[attr-defined]
    except AttributeError:
        pass
    return first


def _send_notices(manager: HitlManager, send: Sender, room_id: str, now: float,
                  out: List[Tuple[str, Optional[str]]],
                  describe: Optional[Callable[[BaseException], str]] = None) -> None:
    for n in _notices(manager, now):
        ledger = dict(next(pj for r, pj in n.members if r.id == n.req.id))
        # No card field (a second card would never get the status edits); the notice field lets
        # a client tie this message to its cards and drop it once they are all cleared.
        device = n.req.wire_device() or {}
        notice = {"notice": n.notice, "ids": [r.id for r, _ in n.members],
                  "runtime": n.req.runtime, "device": device.get("id") or "",
                  "host": device.get("host") or ""}
        payload = {"op": "message",
                   "body": renotify.body(n.notice, n.req, now, since=n.since, queued=n.queued),
                   "dedupe_key": renotify.dedupe_key(n.notice, n.req, ledger, n.reminders),
                   "extra_content": {NOTICE_FIELD: notice}}
        # A card's room that refuses the sender is tried once, then the owner DM; a refusing DM ends it.
        rooms = [n.req.room or room_id] + ([room_id] if room_id and n.req.room and n.req.room != room_id else [])
        answer, refused = None, True  # stays True only when every room refused: stamped, never re-sent
        for room in rooms:
            try:
                answer, refused = send(wire_safe({"room_id": room, **payload})), False
                break
            except Exception as e:  # noqa: BLE001 — only a room's refusal of the sender is settled here
                if _room_refusal(describe, e) is None:
                    raise
        if not refused:
            if not isinstance(answer, dict) or not (answer.get("ok") or answer.get("event_id")):
                continue
            _accepted(manager)
        # Every card the notice covered is stamped, so none of them is ever sent again.
        for r, pj in n.members:
            manager.record_notice(r.id, renotify.after(n.notice, pj, now, n.reminders))
        if not refused:
            out.append((n.req.id, str(answer.get("event_id") or "") or None))
