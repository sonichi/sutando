"""Slack reply-leg delivery state, bound to the shared outbox (Slack strangler).

The outbox owns claim, retry, idempotency, and the three-state outcome; the
bridge keeps chat_postMessage mechanics only. Receipt classification delegates
to outbox_adapter with Slack's receipt key (`ts`) pinned.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ag2_sparrow.delivery_core import DesignAClaimBackend
from ag2_sparrow.delivery_core.contract import ClaimToken, DeliveryOutcome

import outbox
import unsent_message
from outbox import DeliveryOutcome as ReceiptOutcome
from outbox_adapter import DeliveryReceipt, classify_response
from unsent_message import Fate

WORKER = "slack-results"
# The outbox only paces the tries here. When they end is unsent_message.Tries' to say: its window would count sleep.
RETRY_SCHEDULE = outbox.RetrySchedule(window_s=100 * 365 * 86400.0, max_delay_s=unsent_message.RETRY_PAUSE_MAX_S)
_PARTIAL, _NO_CONNECTION = "partial: ", "no connection was made"
_PARTLY_SENT, _GIVEN_UP = "partial-delivery", "given-up"
TRIES = unsent_message.Tries()
# Slack: these may have been carried out in part.
_UNCLEAR_ERRORS = frozenset({"fatal_error", "internal_error", "service_unavailable", "request_timeout"})

# chat.postMessage's receipt IS the message `ts` — excluded from the adapter's
# default keys (elsewhere a send time), but in Slack it is the message id.
SLACK_ID_KEYS = ("ts",)

_BACKENDS: dict = {}


def result_backend(results_dir: Path) -> DesignAClaimBackend:
    """Per-root singleton; the root lives INSIDE results/ so any harness that
    redirects RESULTS_DIR is hermetic for free (discord-results precedent)."""
    root = Path(results_dir) / ".outbox-slack-results"
    b = _BACKENDS.get(root)
    if b is None:
        b = _BACKENDS[root] = DesignAClaimBackend(root, retry_schedule=RETRY_SCHEDULE)
    return b


def is_delivered(results_dir: Path, task_id: str) -> bool:
    """DELIVERED means the send landed but a crash preceded the archive; the
    caller finishes the archive and never re-sends."""
    root = result_backend(results_dir).root
    return outbox.item_status(root, task_id) == "DELIVERED"


def is_parked(results_dir: Path, task_id: str) -> bool:
    """PARKED is terminal for the bridge: the disposition is already durable
    in the outbox, so the caller archives the result pair instead of looping."""
    root = result_backend(results_dir).root
    return outbox.item_status(root, task_id) == "PARKED"


def claim_for_send(results_dir: Path, task_id: str) -> Optional[ClaimToken]:
    """Publish (one-slot, idempotent) then claim. None = someone else holds
    it, it just completed, or a refused reply is still backing off — the caller skips this pass, never re-sends."""
    b = result_backend(results_dir)
    st = outbox.item_status(b.root, task_id)
    if st == "DELIVERED" or st == "PARKED":
        return None
    b.publish(task_id, b"")
    return b.claim(task_id, WORKER)


def confirm(results_dir: Path, token: ClaimToken, destination: str) -> bool:
    """CONFIRMED terminal. The §7 audit row stays in the bridge's _send_reply
    (already the Slack audit choke point) — recording here would double it."""
    return result_backend(results_dir).complete(
        token, DeliveryOutcome.CONFIRMED,
        provider="slack", destination=destination)


def outranks(before: "Optional[BaseException]", error: "Optional[BaseException]") -> "Optional[BaseException]":
    """`unsent_message.outranks`, read by what Slack's errors mean."""
    return unsent_message.outranks(before, error, lambda e: fate(receipt_for_error(e)))


def goes_on(error: "Optional[BaseException]") -> bool:
    """`unsent_message.goes_on`, read by what Slack's errors mean."""
    return unsent_message.goes_on(error, fate_of=lambda e: fate(receipt_for_error(e)))


def due_at(results_dir: Path, task_id: str) -> Optional[float]:
    """When the outbox planned the try that is on now."""
    retry = (outbox.read_item(result_backend(results_dir).root, task_id) or {}).get("retry") or {}
    return retry.get("next_attempt_at")


def release(results_dir: Path, token: ClaimToken) -> bool:
    """Back in the queue, for a try after the outbox's next pause."""
    return result_backend(results_dir).complete(token, DeliveryOutcome.NOT_DELIVERED)


def close(results_dir: Path, token: ClaimToken, what: Fate) -> bool:
    """Not tried again: parked, with what became of it."""
    b = result_backend(results_dir)
    if what is Fate.UNCONFIRMED:
        return b.complete(token, DeliveryOutcome.OUTCOME_UNKNOWN)
    return b.complete(token, DeliveryOutcome.NOT_DELIVERED,
                      terminal_reason=_PARTLY_SENT if what is Fate.PARTLY else _GIVEN_UP)


def receipt_for_response(resp: Any) -> DeliveryReceipt:
    """A returned chat.postMessage response -> three-state receipt.

    Slack refuses at HTTP 200 with ok:false — a definite refusal the generic
    status mapping cannot see, so it is resolved before delegating.
    """
    status = getattr(resp, "status_code", None)
    body = getattr(resp, "data", None)
    if body is None and isinstance(resp, dict):
        body = resp
    body = body if isinstance(body, dict) else None
    # A held response means the HTTP leg completed; classify a status-less
    # body as accepted rather than as a transport failure.
    if status is None and body is not None:
        status = 200
    if body is not None and body.get("ok") is False and \
            status is not None and 200 <= int(status) < 300:
        if body.get("error") in _UNCLEAR_ERRORS:
            return DeliveryReceipt(ReceiptOutcome.OUTCOME_UNKNOWN, detail=f"slack failed in between: {body.get('error')}")
        return DeliveryReceipt(
            ReceiptOutcome.NOT_DELIVERED,
            detail=f"slack refused: {body.get('error', 'ok:false')}")
    return classify_response(status, body, SLACK_ID_KEYS)


def receipt_for_error(exc: BaseException) -> DeliveryReceipt:
    """A raised provider error -> receipt. SlackApiError carries the refusing
    response; one before any connection was made surely sent nothing; any other
    transport failure is OUTCOME_UNKNOWN."""
    resp = getattr(exc, "response", None)
    if resp is not None:
        return receipt_for_response(resp)
    if unsent_message.never_connected(exc):
        return DeliveryReceipt(ReceiptOutcome.NOT_DELIVERED, detail=_NO_CONNECTION)
    return classify_response(None, None, SLACK_ID_KEYS)


def receipt_for_send(delivered_ok: bool, response: Any = None,
                     error: Optional[BaseException] = None, *,
                     parts_visible: int = 0) -> DeliveryReceipt:
    """Bridge-observed send material -> three-state receipt.

    A provider error outranks the boolean (it says WHY); success classifies
    the last chunk's response; an attachment-only success is accept-is-confirm
    (files_upload_v2 returned); a failure with no provider material is a
    definite NOT_DELIVERED (nothing external is ambiguous). Any failure AFTER
    a part the user can already see (a chunk, a file, a notice) is
    OUTCOME_UNKNOWN: a retry would duplicate it — park, never re-send.
    """
    if not delivered_ok and parts_visible > 0:
        why = type(error).__name__ if error is not None else "a later part failed"
        return DeliveryReceipt(ReceiptOutcome.OUTCOME_UNKNOWN,
                               detail=f"{_PARTIAL}{parts_visible} part(s) visible before {why}")
    if error is not None:
        return receipt_for_error(error)
    if delivered_ok:
        if response is not None:
            return receipt_for_response(response)
        return DeliveryReceipt(ReceiptOutcome.CONFIRMED,
                               detail="no text body; attachments delivered")
    return DeliveryReceipt(ReceiptOutcome.NOT_DELIVERED,
                           detail="send leg reported failure without a raise")


def fate(receipt: DeliveryReceipt) -> "Optional[Fate]":
    """What a receipt means for the message (unsent_message); None for one that was delivered."""
    if receipt.outcome is ReceiptOutcome.CONFIRMED:
        return None
    detail = str(receipt.detail or "")
    if receipt.outcome is ReceiptOutcome.OUTCOME_UNKNOWN:
        return Fate.PARTLY if detail.startswith(_PARTIAL) else Fate.UNCONFIRMED
    return Fate.NO_CONNECTION if detail == _NO_CONNECTION else Fate.REFUSED


def fate_of_parked(results_dir: Path, task_id: str) -> Fate:
    """What became of a reply that is parked; REFUSED for one that was given up on."""
    reason = (outbox.read_item(result_backend(results_dir).root, task_id) or {}).get("reason")
    return {_PARTLY_SENT: Fate.PARTLY, "outcome-unknown": Fate.UNCONFIRMED}.get(reason, Fate.REFUSED)


def ask_slack_once(client) -> bool:
    """Slack's client by itself posts again after a cut connection, though the first post may have arrived. It keeps
    that for everything but the calls that post a message or publish a file. False when the client no longer has the
    handler this replaces: then it may still post twice."""
    try:
        from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler
    except ImportError:
        return False

    class NotForPosts(ConnectionErrorRetryHandler):
        def _can_retry(self, *, state, request, response=None, error=None) -> bool:
            if request.url.split("?")[0].endswith(("/chat.postMessage", "/files.completeUploadExternal")):
                return False
            return super()._can_retry(state=state, request=request, response=response, error=error)
    known = getattr(client, "retry_handlers", None)
    if not isinstance(known, list) or not any(isinstance(h, ConnectionErrorRetryHandler) for h in known):
        return False
    client.retry_handlers = [h for h in known if not isinstance(h, ConnectionErrorRetryHandler)] + [NotForPosts()]
    return True


MAY_REPEAT = "slack-may-post-twice.txt"


def note_repeats(state_dir: Path, once: bool) -> None:
    """Said at every start in the log, and in `state/` for the health check, while the client may post twice."""
    note = Path(state_dir) / MAY_REPEAT
    try:
        if once:
            note.unlink(missing_ok=True)
            return
        print("[Slack] WARNING: this slack_sdk has no retry handler the bridge knows, so its client may post a message twice "
              "after a cut connection", flush=True)
        note.write_text("the installed slack_sdk may post a message twice after a cut connection\n", encoding="utf-8")
    except OSError as e:
        print(f"[Slack] {note.name} not updated: {e}", flush=True)
