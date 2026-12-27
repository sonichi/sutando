"""DesignAClaimBackend: the shipped outbox claim protocol behind the
ClaimBackend seam. Wrapper only — no call-site or disk-format change
(acceptance criterion 4); production callers keep using outbox.py directly
until Phase 2 routes an adapter through DeliveryCore."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

from .. import outbox
from .contract import (BackendCapabilities, ClaimToken, CleanupReport,
                       DeliveryOutcome, RecoverReport)


# The park reason's prefix under `replace_refused` once no replacement is left (the refused
# payload was itself one, or the hook had none for it); match it with is_refused_for_good().
REFUSED_FOR_GOOD = "refused-for-good"


def refused_for_good(terminal_reason: Optional[str]) -> str:
    """The park reason for a refusal for good, the refusal's own reason kept after a colon."""
    return f"{REFUSED_FOR_GOOD}:{terminal_reason}" if terminal_reason else REFUSED_FOR_GOOD


def is_refused_for_good(reason: object) -> bool:
    """Whether a park reason is a refusal for good, with or without the refusal's reason."""
    return isinstance(reason, str) and (reason == REFUSED_FOR_GOOD
                                        or reason.startswith(f"{REFUSED_FOR_GOOD}:"))


def is_really_delivered(record: object) -> bool:
    """A delivery the broker took as the answer, not one it settled by refusing it (a late generation,
    a closed task): both read DELIVERED."""
    return (isinstance(record, dict) and record.get("status") == "DELIVERED"
            and not str(record.get("provider_ref") or "").startswith("settled:"))


class DesignAClaimBackend:
    """A: free-standing claim records + flock-serialized transitions.
    Reclaim TTL is A's dead-owner recovery window; force-release exists
    (declared) as the administrative-destruction mechanism."""

    persists_receipt_metadata = True   # record_delivered() stores both
    persists_provider_ref = True       # ...and the provider's reference (an event id)
    records_source_digest = True       # publish(source_ready_sha256=) persists the source
    records_lifecycle = True           # publish(lifecycle=) persists the claim the item was published under
    records_made_for = True            # publish(made_for=) persists the agent and owner the item was first for

    capabilities = BackendCapabilities(supports_force_release=True)

    def __init__(self, root: Path, reclaim_ttl_s: float = 300.0,
                 retry_schedule: Optional[outbox.RetrySchedule] = None,
                 clock=lambda: time.time(), republish_delivered: bool = True,
                 replace_refused: Optional[Callable[[str], Optional[str]]] = None,
                 marks_refused: bool = True, dates_unclear: bool = False):
        self.root = Path(root)
        self.reclaim_ttl_s = reclaim_ttl_s
        self.retry_schedule = retry_schedule
        self.clock = clock
        self.republish_delivered = republish_delivered
        # Opt-in: a payload refused for good is replaced once by `replace_refused(stored)` and
        # retried as any failure is; with no replacement left it parks as `refused_for_good()`.
        self.replace_refused = replace_refused
        self.dates_unclear = dates_unclear      # its server knows a repeat for a while only (outbox.REPEAT_WITHIN_S)
        self.marks_refused = marks_refused      # False: such a park keeps the refusal's own reason

    def publish(self, item_id: str, payload: bytes, *,
                republish_delivered: Optional[bool] = None,
                source_ready_sha256: Optional[str] = None,
                lifecycle: Optional[dict] = None,
                made_for: Optional[dict] = None) -> bool:
        allow_republish = (self.republish_delivered if republish_delivered is None
                           else republish_delivered)
        with outbox._item_lock(self.root, item_id):
            if outbox._item_path(self.root, item_id).exists():
                # DELIVERED = completed lifecycle -> fresh cycle (C-parity);
                # PARKED stays refused: the operator holds it.
                if (not allow_republish
                        or outbox._read_item(self.root, item_id).get("status") != "DELIVERED"):
                    return False
                if outbox.read_delivery_claim(self.root, item_id) is not None:
                    return False
            text = payload.decode("utf-8", "replace")
            record = {
                "item_id": item_id,
                "payload": text,
                "status": "READY",
                "published_at": time.time(),
                **outbox.source_proof_fields(source_ready_sha256, text, outbox.new_publication_id()),
            }
            if lifecycle is not None:
                record["lifecycle"] = dict(lifecycle)
            if self.dates_unclear:
                record["refusals"] = 0
            if made_for is not None:
                record["made_for"] = dict(made_for)     # whose it was when it first entered delivery
            outbox._write_item(self.root, item_id, record)
            return True

    def _incarnation_of(self, item_id: str) -> Optional[str]:
        """The claim record's non-reusable identity: pid + process birth +
        claim stamp. A restarted worker of the same name cannot reproduce
        it, which is what makes a stale token detectable."""
        rec = outbox.read_delivery_claim(self.root, item_id)
        if rec is None or rec.state == "UNKNOWN":
            return None
        return f"{rec.drainer_id}:{rec.pid}:{rec.start_usec}:{rec.claimed_at}"

    TERMINAL = {"DELIVERED", "PARKED"}

    def claim(self, item_id: str, worker: str) -> Optional[ClaimToken]:
        # Eligibility, acquisition and capture in ONE critical section: a
        # later capture can adopt a successor's incarnation.
        with outbox._item_lock(self.root, item_id):
            if not outbox._item_path(self.root, item_id).exists():
                return None
            if outbox._read_item(self.root, item_id).get("status") in self.TERMINAL:
                # complete() writes the terminal status BEFORE releasing, so a
                # crash in that window leaves a claim no other path reclaims.
                rec = outbox.read_delivery_claim(self.root, item_id)
                if rec is not None and outbox.may_reclaim_delivery(
                        self.root, item_id, self.reclaim_ttl_s):
                    outbox._release_locked(self.root, item_id, rec.drainer_id)
                return None
            # A live sender owns timing too; torn claims need the grace-period sweep.
            rec = outbox.read_delivery_claim(self.root, item_id)
            recovered_torn = rec is not None and rec.state == "UNKNOWN"
            if recovered_torn:
                if not outbox._reclaim_locked(self.root, item_id, self.reclaim_ttl_s, worker):
                    return None
            elif rec is not None and not outbox.may_reclaim_delivery(
                    self.root, item_id, self.reclaim_ttl_s):
                return None
            # A recorded receipt or an interrupted send is settled first, never spent as a retry.
            record = outbox._read_item(self.root, item_id)
            if self.dates_unclear and outbox.date_older_tries(record):
                outbox._write_item(self.root, item_id, record)
            unsettled = outbox.dispatch_unsettled(record)
            too_late = not unsettled and outbox.too_late_to_repeat(record, self.clock())
            if too_late:
                outbox.park_item(self.root, item_id, "outcome-unknown")
            if too_late or self.retry_schedule is not None and not unsettled and not outbox.retry_ready_locked(
                    self.root, item_id, self.retry_schedule, self.clock()):
                if recovered_torn:
                    outbox._release_locked(self.root, item_id, worker)
                return None
            took = (recovered_torn or outbox._acquire_locked(self.root, item_id, worker)
                    or outbox._reclaim_locked(self.root, item_id,
                                              self.reclaim_ttl_s, worker))
            if not took:
                return None
            incarnation = self._incarnation_of(item_id)
            if incarnation is None:             # record vanished under us
                return None
            return ClaimToken(item_id=item_id, worker=worker,
                              incarnation=incarnation)

    def payload_for_claim(self, token: ClaimToken) -> bytes:
        """The claimed item's original payload, including across retries/restarts."""
        with outbox._item_lock(self.root, token.item_id):
            if self._incarnation_of(token.item_id) != token.incarnation:
                raise ValueError("delivery claim no longer owns its payload")
            return outbox._read_item(self.root, token.item_id)["payload"].encode("utf-8")

    def is_terminal(self, item_id: str) -> bool:
        with outbox._item_lock(self.root, item_id):
            if not outbox._item_path(self.root, item_id).exists():
                return False
            return outbox._read_item(
                self.root, item_id).get("status") in self.TERMINAL

    def complete(self, token: ClaimToken, outcome: DeliveryOutcome,
                 park_at_attempts: Optional[int] = None,
                 provider: Optional[str] = None,
                 destination: Optional[str] = None,
                 terminal_reason: Optional[str] = None,
                 provider_ref: Optional[str] = None) -> bool:
        item_id = token.item_id
        # Validate -> transition -> retire, all under the item lock: a stale
        # incarnation must not mutate or park its successor's item.
        with outbox._item_lock(self.root, item_id):
            rec = outbox.read_delivery_claim(self.root, item_id)
            if rec is None or rec.drainer_id != token.worker or \
                    self._incarnation_of(item_id) != token.incarnation:
                return False
            if outcome is DeliveryOutcome.CONFIRMED:
                outbox.record_delivered(self.root, item_id, provider=provider,
                                        destination=destination, provider_ref=provider_ref)
                return outbox._release_locked(self.root, item_id, token.worker)
            if outcome is DeliveryOutcome.OUTCOME_UNKNOWN:
                outbox.park_item(self.root, item_id, "outcome-unknown")
            elif terminal_reason and (self.replace_refused is None
                                      or not self._replace_refused_locked(item_id)):
                outbox.note_attempt(self.root, item_id)
                outbox.park_item(self.root, item_id, terminal_reason if self.replace_refused is None or not self.marks_refused
                                 else refused_for_good(terminal_reason))
            else:
                if self.retry_schedule is not None:
                    outbox.retry_failed_locked(self.root, item_id, self.clock())
                else:
                    attempts = outbox.note_attempt(self.root, item_id)
                    if park_at_attempts is not None and attempts >= park_at_attempts:
                        outbox.park_item(self.root, item_id, "max-attempts")
            # After the transition: a crash before it keeps the mark, which parks rather than resends.
            outbox.clear_dispatching(self.root, item_id)
            return outbox._release_locked(self.root, item_id, token.worker)

    def release(self, token: ClaimToken) -> bool:
        with outbox._item_lock(self.root, token.item_id):
            rec = outbox.read_delivery_claim(self.root, token.item_id)
            if rec is None or rec.drainer_id != token.worker or \
                    self._incarnation_of(token.item_id) != token.incarnation:
                return False
            return outbox._release_locked(self.root, token.item_id, token.worker)

    def park_unclaimed(self, item_id: str, reason: str, on_release=None) -> bool:
        """Park a live item no claimant holds; refused (False) once it settled or is claimed."""
        return outbox.park_unclaimed(self.root, item_id, reason, self.reclaim_ttl_s, on_release)

    def mark_dispatching(self, token: ClaimToken) -> bool:
        """Record that this incarnation is about to send; False (and nothing written) when
        the token no longer owns the claim or the item record cannot be parsed."""
        with outbox._item_lock(self.root, token.item_id):
            if self._incarnation_of(token.item_id) != token.incarnation:
                return False
            return outbox.record_dispatching(self.root, token.item_id, token.incarnation)

    def prior_dispatch(self, token: ClaimToken) -> "tuple[Optional[str], bool]":
        """(receipt, interrupted) an earlier incarnation left on the claimed item: the
        provider reference it recorded after a send landed, and whether it began a send
        that has no outcome."""
        with outbox._item_lock(self.root, token.item_id):
            d = outbox._read_item(self.root, token.item_id)
        ref = d.get("provider_ref")
        mark = d.get("dispatching")
        interrupted = isinstance(mark, dict) and mark.get("incarnation") != token.incarnation
        return (ref if isinstance(ref, str) and ref else None), interrupted

    def _replace_refused_locked(self, item_id: str) -> bool:
        """Under the item lock and the claim: the replacement becomes the stored payload, once.
        The refused one is kept, the source proof carries over (the replacement answers the
        same source), and a new resend epoch gives it its own idempotency key. False when no
        replacement is left: the refused payload was itself one, or the hook has none."""
        d = outbox._read_item(self.root, item_id)
        stored = d.get("payload") or ""
        replacement = None if "refused_payload" in d else self.replace_refused(stored)
        if replacement is None or replacement == stored:
            return False
        proof = outbox.source_proof(d)
        for field in ("proof_version", "source_ready_sha256", "source_payload_sha256"):
            d.pop(field, None)
        d.update(payload=replacement, refused_payload=stored,
                 resend_epoch=int(d.get("resend_epoch", 0) or 0) + 1,
                 **outbox.source_proof_fields(proof, replacement, outbox.new_publication_id()))
        outbox._write_item(self.root, item_id, d)
        return True

    def resend_epoch(self, item_id: str) -> int:
        """Operator re-send generation; 0 until a requeue bumps it."""
        return outbox.resend_epoch_for(self.root, item_id)

    def attempts(self, item_id: str) -> int:
        return outbox.attempts_for(self.root, item_id)

    def note_refusal(self, item_id: str, maybe_posted: bool, counted: bool = True) -> int:
        return outbox.note_refusal(self.root, item_id, self.clock(), maybe_posted, counted)

    def too_late_to_repeat(self, item_id: str) -> bool:
        return outbox.too_late_to_repeat(outbox._read_item(self.root, item_id), self.clock())

    def park(self, item_id: str, reason: str) -> None:
        outbox.park_item(self.root, item_id, reason)

    def recover(self) -> RecoverReport:
        """Startup reconciliation over the real claim records.

        Reports which items are reclaimable so the core can re-drive them, and
        RETIRES claims left on a TERMINAL item by a crash between complete()'s
        terminal write and its release. That crash leaves no body for the caller
        to re-derive an item id from, so claim() is never invoked for it again —
        this pass is the only path that reaches such a record.
        """
        rep = RecoverReport()
        claims = outbox._claims_dir(self.root)
        if not claims.exists():
            return rep
        for p in sorted(claims.glob("*.claim")):
            # The id comes from INSIDE the record: the filename is a lossy,
            # digest-suffixed safe key and cannot be reversed to an item id.
            rec = outbox._read_claim_at(p, "")
            if rec is None or not rec.item_id:
                continue
            item_id = rec.item_id
            with outbox._item_lock(self.root, item_id):
                current = outbox.read_delivery_claim(self.root, item_id)
                if current is None:
                    continue
                if not outbox.may_reclaim_delivery(self.root, item_id,
                                                   self.reclaim_ttl_s):
                    continue        # ALIVE or UNKNOWN owner: never displaced
                if outbox._read_item(self.root, item_id).get(
                        "status") in self.TERMINAL:
                    outbox._release_locked(self.root, item_id,
                                           current.drainer_id)
                    rep.retired.append(item_id)
                else:
                    rep.recovered.append(item_id)
        return rep

    def cleanup(self) -> CleanupReport:
        return CleanupReport(pruned=0, detail="A: bounded by lock striping")

    def force_release(self, item_id: str) -> bool:
        return outbox.release_delivery_claim(self.root, item_id, force=True)
