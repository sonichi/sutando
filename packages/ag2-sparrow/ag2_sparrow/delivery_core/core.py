"""DeliveryCore: the drain loop. The ONLY component that reads
DeliveryOutcome semantics and ProviderCapabilities — channel code never
decides retry/UNKNOWN rules (acceptance criterion 2).

Retry policy (normative):
- only a confirmed NOT_DELIVERED auto-retries;
- OUTCOME_UNKNOWN parks unless capabilities license reconcile (resolve,
  then act on the resolved outcome) or idempotent-send (safe re-send;
  still-ambiguous after the re-send completes as a retryable attempt —
  the license makes every later re-send exactly as safe as this one);
- absent such a license, ambiguous is never auto-relabeled NOT_DELIVERED;
  under `park_interrupted_send` a send is also marked before it leaves: a later
  claim that finds the mark with no recorded receipt parks it OUTCOME_UNKNOWN
  instead of sending again, and one that finds a receipt settles it CONFIRMED;
- an optional `revalidate` hook is asked right before the send; a reason
  withdraws the item (parked, never sent), and a `Defer` reason releases it
  unsent with no attempt recorded, for a later pass.

Delivered evidence is written only AFTER the send returns (evidence is
risk control, not proof — invariant 8)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .contract import (ClaimBackend, Defer, DeliveryAttempt, DeliveryOutcome, DeliveryProvider,
                       DrainResult, DrainStatus, ProviderBoundedRefused, ProviderIndeterminate,
                       ProviderRefused, ProviderPermanentRefused, ProviderRepeatSoon, RecoverReport)


# The park reason's prefix for an item `revalidate` withdrew before its send.
WITHDRAWN = "withdrawn"


@dataclass(frozen=True)
class RetryPolicy:
    """Attempt ceiling for default backends; timed backends enforce an elapsed window.
    Deferred resends require the provider's idempotent-send capability. A send a crash
    interrupted is parked, not resent, under `park_interrupted_send` (unlicensed providers)."""
    max_attempts: int = 3
    defer_idempotent_resend: bool = False
    park_interrupted_send: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise ValueError(
                f"max_attempts must be a positive int, got {self.max_attempts!r}")


def idempotency_key(item_id: str, resend_epoch: int = 0) -> str:
    """Stable per logical side effect; NEVER derived from claim material.
    resend_epoch changes on a DELIBERATE operator re-send, and when backend A's
    `replace_refused` swaps a new payload in for a refused one."""
    return f"{item_id}#{resend_epoch}"


def _resend_epoch(backend, item_id: str) -> int:
    """0 for a backend that does not track re-sends: the key stays `id#0`,
    which is exactly the pre-existing behaviour."""
    fn = getattr(backend, "resend_epoch", None)
    return int(fn(item_id)) if callable(fn) else 0


def _read_receipt(receipt):
    """(outcome, destination, provider_ref, detail) of one receipt."""
    return (receipt.outcome, getattr(receipt, "destination", None),
            getattr(receipt, "provider_ref", None),
            str(getattr(receipt, "detail", "") or ""))


class DeliveryCore:
    def __init__(self, backend: ClaimBackend, provider: DeliveryProvider,
                 policy: RetryPolicy | None = None,
                 worker: str = "delivery-core",
                 revalidate: Optional[Callable[[str, bytes], Optional[str]]] = None):
        self.backend = backend
        self.provider = provider
        self.policy = policy or RetryPolicy()
        self.worker = worker
        self.revalidate = revalidate

    def _complete(self, token, outcome, destination=None, ref=None, **extra) -> None:
        if ref and getattr(self.backend, "persists_provider_ref", False):
            extra["provider_ref"] = ref
        self.backend.complete(token, outcome, park_at_attempts=self.policy.max_attempts,
                              provider=type(self.provider).__name__,
                              destination=destination, **extra)

    def _guards_dispatch(self) -> bool:
        """Unlicensed resends need a durable mark of every send, from a backend that keeps one."""
        caps = self.provider.capabilities
        return (self.policy.park_interrupted_send
                and not caps.reconcile_capable and not caps.idempotent_send
                and callable(getattr(self.backend, "mark_dispatching", None)))

    def _attempt(self, item_id: str, payload: bytes,
                 key: str) -> tuple:
        """One provider call, classified by the typed failure taxonomy.
        Only a boundary-crossing failure is UNKNOWN; a refusal is
        NOT_DELIVERED; anything else (programming, config, capability
        violation) propagates rather than masquerading as ambiguity."""
        try:
            receipt = self.provider.deliver(item_id, payload, key)
            outcome, destination, ref, detail = _read_receipt(receipt)
            return outcome, destination, ref, False, detail
        except ProviderIndeterminate as exc:
            return DeliveryOutcome.OUTCOME_UNKNOWN, None, None, False, str(exc)
        except ProviderRefused as exc:
            note = getattr(self.backend, "note_refusal", None)
            if isinstance(exc, ProviderRepeatSoon) and callable(note):
                note(item_id, True, counted=False)
            spent = isinstance(exc, ProviderBoundedRefused) and self._refusals(item_id, exc) >= exc.attempts
            return (DeliveryOutcome.NOT_DELIVERED, None, None,
                    getattr(exc, "reason", "") if isinstance(exc, ProviderPermanentRefused)
                    else "" if not spent else "outcome-unknown" if exc.maybe_posted else "permanent-refusal", str(exc))

    def _refusals(self, item_id: str, exc: ProviderBoundedRefused) -> int:
        """How often the item was refused, this time included; its tries where no such count is asked for or kept."""
        note = getattr(self.backend, "note_refusal", None) if exc.maybe_posted is not None else None
        return note(item_id, exc.maybe_posted) if callable(note) else self.backend.attempts(item_id) + 1

    def _reconcile(self, item_id: str, payload: bytes, key: str):
        """Resolve a prior ambiguity, or None when reconciliation resolved
        NOTHING — the caller keeps the outcome it already had.

        A raise here describes the RECONCILE call, not the original send.
        ProviderRefused proves only that this second call never dispatched;
        the first may already have crossed the side-effect boundary. Only a
        reconciliation RECEIPT is a statement about the original attempt, so
        only a receipt may replace OUTCOME_UNKNOWN (sparrow-v1-contract:
        "Ambiguous is never auto-relabeled NOT_DELIVERED").
        """
        try:
            resolved = self.provider.reconcile(
                DeliveryAttempt(item_id, payload, key))
        except (ProviderIndeterminate, ProviderRefused):
            return None
        if resolved is None:
            return None
        return _read_receipt(resolved)

    def deliver_one(self, item_id: str, payload: bytes) -> DrainResult:
        """Claim -> deliver -> classify -> complete, with retry accounting."""
        token = self.backend.claim(item_id, self.worker)
        if token is None:
            # No provider call either way, so nothing external is ambiguous.
            # Terminal is unclaimable forever; contention is not.
            if self.backend.is_terminal(item_id):
                return DrainResult(status=DrainStatus.TERMINAL)
            return DrainResult(status=DrainStatus.NOT_CLAIMED)
        # A requeued item must present a NEW logical side effect, or the
        # provider dedupes the re-send against the attempt that parked it.
        stored_payload = getattr(self.backend, "payload_for_claim", None)
        if callable(stored_payload):
            payload = stored_payload(token)
        key = idempotency_key(item_id, _resend_epoch(self.backend, item_id))
        guarded = self._guards_dispatch()
        if guarded:
            receipt_ref, interrupted = self.backend.prior_dispatch(token)
            if receipt_ref:
                self._complete(token, DeliveryOutcome.CONFIRMED, ref=receipt_ref)
                return DrainResult(status=DrainStatus.ATTEMPTED, outcome=DeliveryOutcome.CONFIRMED,
                                   provider_ref=receipt_ref, detail="settled by a recorded receipt")
            if interrupted:
                self._complete(token, DeliveryOutcome.OUTCOME_UNKNOWN)
                return DrainResult(status=DrainStatus.ATTEMPTED,
                                   outcome=DeliveryOutcome.OUTCOME_UNKNOWN,
                                   detail="an earlier send was interrupted before its outcome")
        veto = self.revalidate(item_id, payload) if self.revalidate is not None else None
        if isinstance(veto, Defer):
            self.backend.release(token)
            return DrainResult(status=DrainStatus.DEFERRED, detail=str(veto))
        if veto:
            self._complete(token, DeliveryOutcome.NOT_DELIVERED,
                           terminal_reason=f"{WITHDRAWN}:{veto}")
            return DrainResult(status=DrainStatus.WITHDRAWN, detail=veto)
        if guarded and not self.backend.mark_dispatching(token):
            return DrainResult(status=DrainStatus.NOT_CLAIMED)
        # Asked again: the computer may have slept since the claim.
        too_late = getattr(self.backend, "too_late_to_repeat", None)
        if callable(too_late) and too_late(item_id):
            self._complete(token, DeliveryOutcome.OUTCOME_UNKNOWN)
            return DrainResult(status=DrainStatus.ATTEMPTED, outcome=DeliveryOutcome.OUTCOME_UNKNOWN,
                               detail="too late for another send: an earlier one may have been posted")
        outcome, destination, ref, permanent, detail = self._attempt(item_id, payload, key)
        if outcome is DeliveryOutcome.OUTCOME_UNKNOWN:
            caps = self.provider.capabilities
            if caps.reconcile_capable:
                resolved = self._reconcile(item_id, payload, key)
                if resolved is not None:
                    # The reconciliation receipt is the statement about THIS
                    # item; its destination replaces the ambiguous attempt's.
                    outcome, destination, ref, detail = resolved
            elif caps.idempotent_send:
                if not self.policy.defer_idempotent_resend:
                    outcome, destination, ref, permanent, detail = self._attempt(
                        item_id, payload, key)
                if outcome is DeliveryOutcome.OUTCOME_UNKNOWN:
                    # Retryable by license: parking would strand an item a
                    # later safe re-send could still deliver.
                    outcome = DeliveryOutcome.NOT_DELIVERED
        # The ceiling rides WITH the completion: parking after the claim
        # is released lets a successor confirm in the gap.
        terminal = {"terminal_reason": permanent} if permanent else {}
        self._complete(token, outcome, destination=destination, ref=ref, **terminal)
        return DrainResult(status=DrainStatus.ATTEMPTED, outcome=outcome,
                           provider_ref=ref, detail=detail)

    def recover(self) -> RecoverReport:
        return self.backend.recover()
