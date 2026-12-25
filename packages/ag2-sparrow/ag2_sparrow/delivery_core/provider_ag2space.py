"""Idempotent gateway result submission: acceptance closes the broker lease.

Transport-only by design: the adapter injects its authenticated request
callable (URL/token/User-Agent conventions live in ONE place, the bridge's
``_req``), and this provider owns classification — mapping the gateway's
responses onto the three-state receipt taxonomy.

A 2xx means the broker RECORDED the result; its Matrix send is asynchronous
and can still dead-letter. When the accept says ``delivery_readable``, the
provider reads ``GET /v1/results/<id>/delivery`` for a bounded window:
``delivered`` confirms (provider_ref ``delivered``), a ``dead`` send failure
is a refusal (the message never reached the room). A read that is still
sending when the window closes (a non-terminal status), or when a later read
in the window fails, is not a delivery: the
attempt is OUTCOME_UNKNOWN, the rid is remembered, and each retry the outbox
schedules re-reads the state instead of re-posting, so it ends delivered,
dead-lettered, or parked when the retry window runs out — never retired as
answered on the accept alone. No delivery state, an unreadable first read, or
another terminal status stays CONFIRMED on the accept with provider_ref
``accepted``/``duplicate``: recorded, delivery unconfirmed. An accept without
the flag (an older broker) is exactly that, with no read at all. A provider
built with ``read_back=False`` reads nothing either: the lane that builds it
owns the send downstream (a relay ask's result, posted to the room by the
broker with its own dead letter), so the accept is final for it.

idempotent_send is licensed by the gateway's rid-keyed done-window dedup,
live-verified on prod 2026-08-18: re-POSTing an already-recorded result id
returns ``{"ok": true, "duplicate": true}`` and does NOT re-deliver. An
OUTCOME_UNKNOWN may therefore safely re-send; a resend that finds the first
attempt landed comes back CONFIRMED via the duplicate flag instead of
double-posting to the room. reconcile stays undeclared: the delivery read
answers only for a result the broker recorded, so it cannot resolve a POST
that may never have arrived — the idempotent re-send IS this provider's
reconciliation (and runs the same delivery read).
"""
from __future__ import annotations

import http.client
import io
import json
import socket
from collections import OrderedDict
import time
import urllib.error
from urllib.parse import quote
from typing import Callable, Optional

from ..outbox import DeliveryOutcome as OutboxOutcome
from ..outbox_adapter import classify_response
from ..send_failure_policy import (ROOM_REFUSAL_ATTEMPTS, is_retryable_http_status,
                                   is_room_membership_refusal)

from .contract import (DeliveryAttempt, DeliveryOutcome, DeliveryReceipt, ProviderBoundedRefused,
                       ProviderCapabilities, ProviderIndeterminate,
                       ProviderRefused, ProviderPermanentRefused)

RESULTS_PATH = "/v1/results"
# Optional result field (docs/remote-gateway-protocol.md): only this value is sent;
# a 400 for it is a bug to investigate and parks like any other 4xx.
RESULT_THREAD_FIELD, RESULT_THREAD_ASK = "thread", "ask"
DELIVERY_PATH = "/v1/results/{}/delivery"
# Pauses between delivery reads after an accept (~6s total): long enough for
# a permanent send failure, which the broker decides within a second.
CONFIRM_WAITS = (0.25, 0.5, 1.0, 2.0, 2.0)


# Readable send failures remembered per process; older rids are parked by then.
DEAD_MEMORY_LIMIT = 512


# Answers on /v1/results that close the item: the lease ended, the task is terminal, or a
# waiting release found no blocker left (the lease lapses and the broker re-serves).
SETTLED_RESULT_CODES = {409: frozenset({"task_already_terminal", "stale_execution_generation",
                                        "task_cancelled"}),
                        400: frozenset({"waiting_input_without_blocker"})}


def _settled_result_code(e: urllib.error.HTTPError) -> "str | None":
    """The code in `e`'s body that closes the item, "" when it names none, None when the body arrived broken."""
    if e.code not in SETTLED_RESULT_CODES:
        return ""
    try:
        body = json.loads((e.read() or b"").decode("utf-8", "replace") or "{}")
    except (http.client.HTTPException, OSError, ValueError):
        return None
    code = body.get("error_code") if isinstance(body, dict) else None
    return code if code in SETTLED_RESULT_CODES[e.code] else ""


class AG2SpaceResultProvider:
    """``request``: ``(method, path, payload_dict) -> parsed-json dict``,
    raising urllib errors on failure — the bridge's ``_req`` signature."""

    capabilities = ProviderCapabilities(reconcile_capable=False,
                                        idempotent_send=True)

    def __init__(self, request: Callable[..., dict], *,
                 confirm_waits=CONFIRM_WAITS,
                 sleep: Callable[[float], None] = time.sleep,
                 read_back: bool = True,
                 empty_is_lost: Callable[[], bool] = lambda: False):
        self._request = request
        self._empty_is_lost = empty_is_lost
        self.read_back = read_back
        self._confirm_waits = tuple(confirm_waits)
        self._sleep = sleep
        # rid -> reason for each readable send failure seen here, newest last, capped:
        # an unreadable later poll must not turn a known dead-letter into a delivery.
        self._dead: OrderedDict = OrderedDict()
        # item -> (rid, idempotency key, last status) of a send the broker recorded but had not posted.
        self._owed: OrderedDict = OrderedDict()

    def _settled(self, rid: str, waits=None) -> Optional[dict]:
        """The broker's latest delivery state for `rid`: terminal, or the last
        non-terminal one when the window closed or a later read failed first;
        None when no read in the window was readable."""
        last = None
        for pause in (0.0, *(self._confirm_waits if waits is None else waits)):
            if pause:
                self._sleep(pause)
            try:
                st = self._request(
                    "GET", DELIVERY_PATH.format(quote(rid, safe="")), None)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
                return last     # includes 404 and a truncated read: nothing new readable
            if not isinstance(st, dict) or not st.get("status"):
                return last     # not a delivery answer: nothing to wait for
            if st.get("terminal"):
                return st
            last = st
        return last

    @staticmethod
    def _remember(memory: OrderedDict, key: str, value) -> None:
        memory[key] = value
        memory.move_to_end(key)
        while len(memory) > DEAD_MEMORY_LIMIT:
            memory.popitem(last=False)

    def deliver(self, item_id: str, payload: bytes,
                idempotency_key: str) -> DeliveryReceipt:
        try:
            envelope = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            # Nothing was sent; a malformed envelope must not burn retries
            # as if the gateway had refused it — but it maps the same way.
            raise ProviderPermanentRefused(f"malformed envelope for {item_id}: {e}") from e
        if not isinstance(envelope, dict) or not envelope.get("id"):
            raise ProviderPermanentRefused(f"envelope for {item_id} lacks a result id")
        rid = str(envelope["id"])
        if self._owed.get(item_id, ())[:2] == (rid, idempotency_key):
            # Recorded by an earlier POST of this same send, which a re-POST would only dedupe.
            return self._classify(item_id, rid, idempotency_key, "accepted",
                                  self._settled(rid, waits=()))
        try:
            resp = self._request("POST", RESULTS_PATH, envelope) or {}
        except urllib.error.HTTPError as e:
            settled = _settled_result_code(e)
            if settled:
                # The task closed or moved on server-side: nothing is left to deliver.
                return DeliveryReceipt(outcome=DeliveryOutcome.CONFIRMED,
                                       provider_ref=f"settled:{settled}",
                                       detail=f"broker answered {e.code} {settled}")
            if settled is None:
                raise ProviderIndeterminate(f"gateway answered {item_id} with HTTP {e.code} and a broken body") from e
            # The bridge refreshes credentials through its polling loop.
            if not is_retryable_http_status(e.code, auth_recoverable=True):
                raise ProviderPermanentRefused(
                    f"gateway refused {item_id}: HTTP {e.code}") from e
            raise ProviderIndeterminate(
                f"gateway retryable response for {item_id}: HTTP {e.code}") from e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
            # urllib can't separate connect-refused from response-lost-after-send, and an answer cut on its way
            # (a ValueError: no JSON) may follow a stored result; the idempotent re-send resolves the ambiguity.
            raise ProviderIndeterminate(
                f"transport failure for {item_id}: {e}") from e
        if not resp and self._empty_is_lost():
            raise ProviderIndeterminate(f"empty answer for {item_id}")
        # A 2xx is the broker RECORDING the result, not its Matrix send; only an
        # explicit decline envelope on it is a refusal.
        if resp.get("ok") is False or resp.get("error") or resp.get("errcode"):
            raise ProviderPermanentRefused(f"gateway declined {item_id}: {str(resp)[:200]}")
        ref = "duplicate" if resp.get("duplicate") else "accepted"
        if envelope.get("no_send") or not self.read_back or not resp.get("delivery_readable"):
            return DeliveryReceipt(
                outcome=DeliveryOutcome.CONFIRMED, provider_ref=ref,
                detail="no_send" if envelope.get("no_send")
                else "delivery unconfirmed (this lane takes the accept as final)"
                if not self.read_back
                else "delivery unconfirmed (broker exposes no delivery read)")
        return self._classify(item_id, rid, idempotency_key, ref, self._settled(rid))

    def _classify(self, item_id: str, rid: str, key: str, ref: str,
                  st: Optional[dict]) -> DeliveryReceipt:
        """The receipt for an accepted result, from the broker's delivery read `st`."""
        owed = self._owed.pop(item_id, None)
        status = str((st or {}).get("status") or "")
        reason = str((st or {}).get("reason") or "")
        if status == "dead" and reason.startswith("send-failed"):
            # Re-posting is deduped by rid, so the retries this earns end in a park.
            self._remember(self._dead, rid, reason)
            raise ProviderRefused(
                f"broker dead-lettered {item_id} after accepting it: {reason}")
        if status == "delivered":
            self._dead.pop(rid, None)
            return DeliveryReceipt(outcome=DeliveryOutcome.CONFIRMED,
                                   provider_ref="delivered")
        if rid in self._dead:
            # Known non-delivery stays known: an unreadable or non-terminal poll after a
            # readable send failure is not evidence the broker sent it.
            raise ProviderRefused(
                f"broker dead-lettered {item_id} earlier and has not reported it delivered "
                f"since: {self._dead[rid]} (latest read: "
                f"{(status + ('/' + reason if reason else '')) or 'unreadable'})")
        if (st is not None and not st.get("terminal")) or (st is None and owed):
            # Still owed to the room: retried (as reads) until it settles or the window parks it.
            seen = status or f"unreadable, last {owed[2]}"
            self._remember(self._owed, item_id, (rid, key, status or owed[2]))
            raise ProviderIndeterminate(
                f"broker recorded {item_id} but has not posted it to the room yet ({seen})")
        return DeliveryReceipt(
            outcome=DeliveryOutcome.CONFIRMED, provider_ref=ref,
            detail=(f"delivery unconfirmed ({status or 'unsettled'})"
                    + ("; rid-deduped resend" if ref == "duplicate" else "")))

    def reconcile(self, attempt: DeliveryAttempt) -> Optional[DeliveryReceipt]:
        # Declines to answer: ambiguity is resolved by this provider's
        # idempotent re-send, not by reconciliation (see module doc).
        return None


def room_response_refused(resp) -> bool:
    """An explicit refusal in a room-op response wins over any id the same response carries."""
    return isinstance(resp, dict) and bool(resp.get("ok") is False or resp.get("error")
                                           or resp.get("errcode"))


def room_refused_sender(e: urllib.error.HTTPError) -> bool:
    """The room, not the bearer, refused this send: the 403's own body says so. The body is
    read once and kept on the error, so every later reader of it sees the same bytes."""
    buffered = getattr(e, "sparrow_body", None)
    if buffered is None:
        try:
            buffered = io.BytesIO(e.read() or b"")
        except Exception:  # noqa: BLE001 - an unreadable body names no room refusal
            buffered = io.BytesIO()
        e.sparrow_body = buffered
    return is_room_membership_refusal(e.code, buffered.getvalue())


def _never_connected(exc: BaseException) -> bool:
    """A failure urllib can only raise before the request was written: no connection was made."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


class AG2SpaceRoomMessageProvider:
    """Sends one message to an AG2 Space room, optionally inside a thread (`thread_root`), through
    the injected room sender. Only a Matrix event id proves delivery, and it is durably recorded
    before the send counts as delivered."""

    capabilities = ProviderCapabilities(reconcile_capable=False, idempotent_send=False)

    def __init__(self, send: Callable[..., dict],
                 record_receipt: Callable[[str, str], None],
                 repeats_dropped: "Callable[[str], bool] | None" = None):
        self._send = send
        self._record_receipt = record_receipt
        # item id -> whether the gateway drops a repeat of it under the same key; None: for no item.
        self._repeats_dropped = repeats_dropped

    def deliver(self, item_id: str, payload: bytes,
                idempotency_key: str) -> DeliveryReceipt:
        try:
            return self._deliver(item_id, payload, idempotency_key)
        except ProviderIndeterminate as e:
            if self._repeats_dropped is None or not self._repeats_dropped(item_id):
                raise
            raise ProviderRefused(f"{e}; sent again under the same key") from e

    def _deliver(self, item_id: str, payload: bytes, idempotency_key: str) -> DeliveryReceipt:
        try:
            message = json.loads(payload.decode("utf-8"))
            room, body = message["room_id"], message["body"]
            thread_root = message.get("thread_root")
        except (UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ProviderPermanentRefused(f"malformed room message for {item_id}: {e}") from e
        if thread_root is not None and not (isinstance(thread_root, str) and thread_root.startswith("$")
                                            and len(thread_root.strip()) > 1):
            raise ProviderPermanentRefused(f"malformed thread root for {item_id}")
        try:
            resp = (self._send(room, body, idempotency_key, thread_root) if thread_root
                    else self._send(room, body, idempotency_key))
        except urllib.error.HTTPError as e:
            if 500 <= e.code <= 599:
                raise ProviderIndeterminate(f"gateway error for {item_id}: HTTP {e.code}") from e
            if room_refused_sender(e):
                # Membership is not a credential; a few sends cover a join still landing.
                raise ProviderBoundedRefused(
                    f"room {room} refused {item_id}: the sender is not in it (HTTP 403)",
                    ROOM_REFUSAL_ATTEMPTS) from e
            if is_retryable_http_status(e.code, auth_recoverable=True):
                raise ProviderRefused(f"gateway refused {item_id} for now: HTTP {e.code}") from e
            raise ProviderPermanentRefused(f"gateway refused {item_id}: HTTP {e.code}") from e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
            if _never_connected(e):
                raise ProviderRefused(f"gateway unreachable for {item_id}: {e}") from e
            raise ProviderIndeterminate(f"transport failure for {item_id}: {e}") from e
        if room_response_refused(resp):
            raise ProviderPermanentRefused(f"gateway declined {item_id}: {str(resp)[:200]}")
        receipt = classify_response(200, resp, id_keys=("event_id",))
        event_id = resp.get("event_id") if isinstance(resp, dict) else None
        if not (receipt.outcome is OutboxOutcome.CONFIRMED and isinstance(event_id, str)
                and event_id.startswith("$") and len(event_id.strip()) > 1):
            raise ProviderIndeterminate(f"accepted without a Matrix event id for {item_id}")
        try:
            self._record_receipt(item_id, event_id)
        except Exception as e:  # noqa: BLE001 — sent, but not provably recorded as sent
            raise ProviderIndeterminate(f"confirmed {item_id} but its receipt was not recorded: {e}") from e
        return DeliveryReceipt(outcome=DeliveryOutcome.CONFIRMED, provider_ref=event_id,
                               destination=room, detail=receipt.detail)

    def reconcile(self, attempt: DeliveryAttempt) -> Optional[DeliveryReceipt]:
        return None
