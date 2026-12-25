#!/usr/bin/env python3
"""AG2SpaceResultProvider contract — classification of every gateway answer
shape onto the three-state receipt taxonomy, and the capability the provider
exists for: OUTCOME_UNKNOWN resolved by an idempotent re-send whose
rid-deduped answer (duplicate:true) confirms the FIRST attempt landed.

Run: python3 tests/ag2space-provider.test.py"""
# ruff: noqa: E402 — imports follow the sys.path insert below
import http.client
import io
import sys
import tempfile
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

import json

from ag2_sparrow.delivery_core import (DeliveryAttempt, DeliveryCore,
                                       DeliveryOutcome, DesignAClaimBackend,
                                       DrainStatus, ProviderIndeterminate,
                                       ProviderRefused, RetryPolicy)
from ag2_sparrow.delivery_core.provider_ag2space import AG2SpaceResultProvider
from ag2_sparrow.outbox import read_item

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok: {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL: {name} {detail}", file=sys.stderr)


class ScriptedGateway:
    """Request double: pops one scripted answer per call. An answer may be an
    exception instance (raised) or a dict (returned)."""

    def __init__(self, *answers, delivery=()):
        self.answers = list(answers)
        self.delivery = list(delivery)    # GET answers; exhausted = 404
        self.calls = []

    def __call__(self, method, path, payload):
        self.calls.append((method, path, payload))
        if method == "GET":
            a = self.delivery.pop(0) if self.delivery else _http_error(404)
        else:
            a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def _http_error(code):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(b""))


ENVELOPE = json.dumps({"id": "task-X", "body": "hello"}).encode()
READABLE = {"ok": True, "delivery_readable": True}


def outcome_of(answer):
    gw = ScriptedGateway(answer)
    p = AG2SpaceResultProvider(gw)
    try:
        return p.deliver("task-X", ENVELOPE, "task-X#0"), gw
    except (ProviderRefused, ProviderIndeterminate) as e:
        return e, gw


def main() -> int:
    # -- answer-shape classification -------------------------------------
    r, gw = outcome_of({"ok": True})
    check("2xx ok -> CONFIRMED/accepted",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "accepted")
    check("wire shape: POST /v1/results with the envelope verbatim",
          gw.calls[0] == ("POST", "/v1/results", {"id": "task-X", "body": "hello"}))
    check("an accept without delivery_readable (older broker) reads nothing",
          len(gw.calls) == 1)

    r, _ = outcome_of({"ok": True, "duplicate": True})
    check("rid-deduped resend -> CONFIRMED/duplicate",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "duplicate")

    r, _ = outcome_of({})
    check("legacy empty 200 -> CONFIRMED (accept IS confirmation here)",
          getattr(r, "outcome", None) is DeliveryOutcome.CONFIRMED)

    r, _ = outcome_of({"ok": False})
    check("explicit ok:false -> Refused", isinstance(r, ProviderRefused))
    r, _ = outcome_of({"error": "nope"})
    check("explicit error envelope -> Refused", isinstance(r, ProviderRefused))

    r, _ = outcome_of(_http_error(400))
    check("HTTP 400 -> Refused (no side effect performed)",
          isinstance(r, ProviderRefused))
    r, _ = outcome_of(_http_error(500))
    check("HTTP 500 -> Indeterminate (may have crossed the boundary)",
          isinstance(r, ProviderIndeterminate))
    r, _ = outcome_of(urllib.error.URLError("refused"))
    check("URLError -> Indeterminate", isinstance(r, ProviderIndeterminate))
    r, _ = outcome_of(TimeoutError("t"))
    check("timeout -> Indeterminate", isinstance(r, ProviderIndeterminate))

    # -- the optional thread field (docs/remote-gateway-protocol.md) -------
    from ag2_sparrow.delivery_core import provider_ag2space as pa
    check("one owner for the thread field: RESULT_THREAD_FIELD/ASK constants",
          getattr(pa, "RESULT_THREAD_FIELD", None) == "thread"
          and getattr(pa, "RESULT_THREAD_ASK", None) == "ask")
    threaded = json.dumps({"id": "task-X", "body": "hello", "thread": "ask"}).encode()

    def threaded_outcome(*answers):
        gw = ScriptedGateway(*answers)
        try:
            return AG2SpaceResultProvider(gw).deliver("task-X", threaded, "task-X#0"), gw
        except (ProviderRefused, ProviderIndeterminate) as e:
            return e, gw

    r, gw = threaded_outcome(_http_error(400), {"ok": True})
    check("thread + 400 -> Refused after ONE call (single attempt, no private retry)",
          isinstance(r, ProviderRefused) and len(gw.calls) == 1, str(gw.calls))
    r, gw = threaded_outcome(_http_error(503))
    check("thread + 503 -> Indeterminate, one call, field kept for the retry",
          isinstance(r, ProviderIndeterminate) and len(gw.calls) == 1
          and gw.calls[0][2].get("thread") == "ask", str(gw.calls))
    r, gw = threaded_outcome(_http_error(422))
    check("thread + 422 -> Refused, one call (only 400 is the no-side-effect contract)",
          isinstance(r, ProviderRefused) and len(gw.calls) == 1, str(gw.calls))
    r, gw = outcome_of(_http_error(400))
    check("no thread field + 400 -> one call", len(gw.calls) == 1, str(gw.calls))

    gw = ScriptedGateway({"ok": True})
    p = AG2SpaceResultProvider(gw)
    try:
        p.deliver("task-X", b"\xff not json", "task-X#0")
        check("malformed envelope refused", False)
    except ProviderRefused:
        check("malformed envelope refused", True)
    check("malformed envelope never reaches the gateway", gw.calls == [])

    check("capabilities: idempotent_send licensed by rid-dedup, no reconcile",
          p.capabilities.idempotent_send and not p.capabilities.reconcile_capable)
    check("reconcile answers None (the idempotent re-send reconciles)",
          p.reconcile(DeliveryAttempt("task-X", b"{}", "task-X#0")) is None)

    # Timeout on the send, duplicate:true on the idempotent re-send: the
    # FIRST attempt landed; the resend's dedup answer confirms it.
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(TimeoutError("response lost"),
                             {"ok": True, "duplicate": True})
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw),
                            policy=RetryPolicy(max_attempts=10), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        res = core.deliver_one("task-X", ENVELOPE)
        check("UNKNOWN resolved by idempotent re-send -> CONFIRMED",
              res.status is DrainStatus.ATTEMPTED
              and res.outcome is DeliveryOutcome.CONFIRMED)
        check("exactly two POSTs (send + safe resend)",
              [c[0] for c in gw.calls] == ["POST", "POST"])

    # Double-UNKNOWN completes retryable under the idempotent-send license —
    # parking would strand an item a later safe re-send could still deliver.
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(TimeoutError("t1"), TimeoutError("t2"),
                             {"ok": True, "duplicate": True})
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw),
                            policy=RetryPolicy(max_attempts=10), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        res = core.deliver_one("task-X", ENVELOPE)
        check("double-UNKNOWN completes NOT_DELIVERED (retryable), not parked",
              res.outcome is DeliveryOutcome.NOT_DELIVERED)
        res = core.deliver_one("task-X", ENVELOPE)
        check("next pass re-claims and the rid-dedup answer confirms",
              res.outcome is DeliveryOutcome.CONFIRMED)

    # A DELIVERED id is a completed lifecycle, not a live item: the same
    # broker tid can carry a later, distinct send (fresh cycle, C-parity).
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway({"ok": True}, {"ok": True})
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw),
                            policy=RetryPolicy(max_attempts=10), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        check("first cycle confirms",
              core.deliver_one("task-X", ENVELOPE).outcome
              is DeliveryOutcome.CONFIRMED)
        check("re-publish after DELIVERED starts a fresh cycle",
              core.backend.publish("task-X", ENVELOPE) is True)
        check("fresh cycle delivers independently",
              core.deliver_one("task-X", ENVELOPE).outcome
              is DeliveryOutcome.CONFIRMED)
        core.backend.publish("task-Y", ENVELOPE)
        t = core.backend.claim("task-Y", "w")
        core.backend.complete(t, DeliveryOutcome.OUTCOME_UNKNOWN)
        # UNKNOWN park is unreachable for THIS provider, planted directly:
        check("PARKED still refuses re-publish (operator holds it)",
              core.backend.publish("task-Y", ENVELOPE) is False)

    # Repeated refusals PARK at the ceiling. A retry that never terminates is a
    # duplicate generator (#2959/#2960), so the cap is not optional here.
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(*([_http_error(400)] * 5 + [{"ok": True}]))
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw),
                            policy=RetryPolicy(max_attempts=3), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        res = core.deliver_one("task-X", ENVELOPE)
        check("permanent refusal parks after one call",
              res.outcome is DeliveryOutcome.NOT_DELIVERED
              and core.backend.attempts("task-X") == 1 and len(gw.calls) == 1)
        # The 4th pass must NOT reach the provider: the item is parked, so the
        # still-scripted {"ok": True} is never consumed.
        res = core.deliver_one("task-X", ENVELOPE)
        check("at the ceiling the item is PARKED, not retried forever",
              res.status is DrainStatus.TERMINAL)
        check("and the ceiling is not reported as contention",
              res.status is not DrainStatus.NOT_CLAIMED)
        check("a parked item refuses re-publish (operator holds it)",
              core.backend.publish("task-X", ENVELOPE) is False)

    # -- the broker's own outcome after an accept ------------------------
    def settle(*delivery, waits=(0.25, 0.5, 1.0), envelope=ENVELOPE):
        gw = ScriptedGateway(READABLE, delivery=delivery)
        slept = []
        p = AG2SpaceResultProvider(gw, confirm_waits=waits, sleep=slept.append)
        try:
            return p.deliver("task-X", envelope, "task-X#0"), gw, slept
        except (ProviderRefused, ProviderIndeterminate) as e:
            return e, gw, slept

    r, gw, _ = settle({"status": "delivered", "terminal": True})
    check("the read is GET /v1/results/<id>/delivery",
          gw.calls[1] == ("GET", "/v1/results/task-X/delivery", None))
    r, gw, slept = settle({"ok": True})
    check("a 200 that is not a delivery answer ends the read at once",
          r.provider_ref == "accepted" and slept == [] and len(gw.calls) == 2)
    r, gw, _ = settle(_http_error(404))
    check("a 404 (no state for this result) -> CONFIRMED on the accept",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "accepted")
    DEAD = {"status": "dead", "terminal": True,
            "reason": "send-failed:permanent-masquerade-failure"}
    r, gw, slept = settle({"status": "delivered", "terminal": True})
    check("broker delivered -> CONFIRMED/delivered, no wait",
          r.outcome is DeliveryOutcome.CONFIRMED
          and r.provider_ref == "delivered" and slept == [])
    r, gw, slept = settle({"status": "responded", "terminal": False}, DEAD)
    check("accepted, then dead-lettered -> Refused, never CONFIRMED",
          isinstance(r, ProviderRefused)
          and "send-failed:permanent-masquerade-failure" in str(r))
    check("the read polled until the broker settled", slept == [0.25])
    SENDING = {"status": "responded", "terminal": False}
    r, gw, slept = settle(*([SENDING] * 9))
    check("never settles in the window -> Indeterminate, never CONFIRMED on the accept (#6990)",
          isinstance(r, ProviderIndeterminate) and "not posted it to the room yet (responded)" in str(r))
    check("...and the window is bounded",
          slept == [0.25, 0.5, 1.0]
          and [c[0] for c in gw.calls].count("GET") == 4)
    # Within the first window: a readable `responded`, then a failed or malformed read.
    for later, label in ((_http_error(503), "a read error"), ({"ok": True}, "a malformed read")):
        r, gw, slept = settle(SENDING, later)
        check(f"responded, then {label} in the same window -> Indeterminate, not CONFIRMED",
              isinstance(r, ProviderIndeterminate)
              and "not posted it to the room yet (responded)" in str(r) and slept == [0.25])

    # A retry of the same send reads the delivery state once and does not re-post it.
    def owed_then(*later, key="task-X#0"):
        gw = ScriptedGateway(READABLE, READABLE, delivery=[SENDING, *later])
        slept = []
        p = AG2SpaceResultProvider(gw, confirm_waits=(), sleep=slept.append)
        first = None
        try:
            p.deliver("task-X", ENVELOPE, "task-X#0")
        except ProviderIndeterminate as e:
            first = e
        try:
            return first, p.deliver("task-X", ENVELOPE, key), gw, p
        except (ProviderRefused, ProviderIndeterminate) as e:
            return first, e, gw, p

    first, r, gw, p = owed_then({"status": "delivered", "terminal": True})
    check("owed, then delivered on the retry -> CONFIRMED/delivered",
          isinstance(first, ProviderIndeterminate) and r.outcome is DeliveryOutcome.CONFIRMED
          and r.provider_ref == "delivered" and not p._owed)
    check("...the retry was one read, no second POST",
          [c[0] for c in gw.calls] == ["POST", "GET", "GET"])
    first, r, gw, p = owed_then(SENDING)
    check("owed, still sending on the retry -> Indeterminate again",
          isinstance(r, ProviderIndeterminate) and "task-X" in p._owed)
    first, r, gw, p = owed_then(_http_error(503))
    check("owed, then an unreadable read -> still Indeterminate, not taken as delivered",
          isinstance(r, ProviderIndeterminate) and "unreadable, last responded" in str(r))
    first, r, gw, p = owed_then(DEAD)
    check("owed, then dead-lettered -> Refused",
          isinstance(r, ProviderRefused) and "send-failed" in str(r) and not p._owed)
    first, r, gw, p = owed_then(SENDING, {"status": "delivered", "terminal": True},
                                key="task-X#1")
    check("a new resend epoch (an operator requeue) posts again",
          [c[0] for c in gw.calls] == ["POST", "GET", "POST", "GET"])
    r, _, _ = settle({"status": "dead", "terminal": True, "reason": "expired"})
    check("a dead that is not a send failure is not proof of non-delivery",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "accepted")
    r, gw, _ = settle(_http_error(503))
    check("unreadable delivery state -> CONFIRMED on the accept",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "accepted")
    r, gw, _ = settle(DEAD, envelope=json.dumps(
        {"id": "task-X", "body": "[no-send]", "no_send": True}).encode())
    check("no_send closes the lease only: no delivery read",
          r.outcome is DeliveryOutcome.CONFIRMED
          and [c[0] for c in gw.calls] == ["POST"])
    # A lane whose send belongs to the broker takes the accept as final: no read, no memory.
    gw = ScriptedGateway(READABLE, dict(READABLE, duplicate=True), delivery=[DEAD, DEAD])
    p = AG2SpaceResultProvider(gw, sleep=lambda _s: None, read_back=False)
    r1 = p.deliver("task-X", ENVELOPE, "task-X#0")
    r2 = p.deliver("task-X", ENVELOPE, "task-X#0")
    check("read_back=False: the accept is final, a dead letter is never read",
          r1.outcome is DeliveryOutcome.CONFIRMED and r1.provider_ref == "accepted"
          and r2.provider_ref == "duplicate" and "accept as final" in r1.detail
          and [c[0] for c in gw.calls] == ["POST", "POST"] and not p._dead)
    check("read_back defaults on", AG2SpaceResultProvider(gw).read_back is True)

    # A known dead-letter stays known: the retry's status read fails, and the
    # provider must not fall through to CONFIRMED on the rid-deduped accept.
    DEAD = {"status": "dead", "terminal": True,
            "reason": "send-failed:permanent-masquerade-failure"}
    gw = ScriptedGateway(READABLE, dict(READABLE, duplicate=True),
                         dict(READABLE, duplicate=True),
                         delivery=[DEAD, urllib.error.URLError("boom"),
                                   {"status": "dead", "terminal": True, "reason": "expired"}])
    p = AG2SpaceResultProvider(gw, sleep=lambda _s: None)
    outs = []
    for _ in range(3):
        try:
            outs.append(p.deliver("task-X", ENVELOPE, "task-X#0"))
        except (ProviderRefused, ProviderIndeterminate) as e:
            outs.append(e)
    check("dead-lettered, then an unreadable status on the retry -> still Refused",
          isinstance(outs[0], ProviderRefused) and isinstance(outs[1], ProviderRefused)
          and "unreadable" in str(outs[1]))
    check("dead-lettered, then an unknown terminal status -> still Refused",
          isinstance(outs[2], ProviderRefused) and "expired" in str(outs[2]))
    gw = ScriptedGateway(READABLE, dict(READABLE, duplicate=True),
                         delivery=[DEAD, {"status": "delivered", "terminal": True}])
    p = AG2SpaceResultProvider(gw, sleep=lambda _s: None)
    first = None
    try:
        p.deliver("task-X", ENVELOPE, "task-X#0")
    except ProviderRefused as e:
        first = e
    r = p.deliver("task-X", ENVELOPE, "task-X#0")
    check("...but a later readable `delivered` clears the memory and confirms",
          isinstance(first, ProviderRefused) and r.outcome is DeliveryOutcome.CONFIRMED
          and r.provider_ref == "delivered")
    # The memory is bounded: driven through deliver(), the oldest dead-lettered rids fall
    # out once the limit is reached, and only remembered rids stay refused on an unreadable read.
    from ag2_sparrow.delivery_core import provider_ag2space as _pm
    n = _pm.DEAD_MEMORY_LIMIT + 5
    gw = ScriptedGateway(*([READABLE] * n), delivery=[DEAD] * n)
    p = AG2SpaceResultProvider(gw, sleep=lambda _s: None)
    for i in range(n):
        try:
            p.deliver(f"task-{i}", json.dumps({"id": f"task-{i}", "body": "x"}).encode(), f"task-{i}#0")
        except ProviderRefused:
            pass
    check("the dead-letter memory is bounded and drops the oldest rid first",
          len(p._dead) == _pm.DEAD_MEMORY_LIMIT and "task-0" not in p._dead
          and f"task-{n - 1}" in p._dead)
    # A truncated status read is an unreadable read, not an escape that strands the claim.
    r, gw, _ = settle(http.client.IncompleteRead(b""))
    check("IncompleteRead on the delivery read -> unreadable -> CONFIRMED on the accept",
          r.outcome is DeliveryOutcome.CONFIRMED and r.provider_ref == "accepted"
          and "unconfirmed" in r.detail)
    try:
        r = AG2SpaceResultProvider(ScriptedGateway({}), empty_is_lost=lambda: True).deliver("task-X", ENVELOPE, "task-X#0")
    except ProviderIndeterminate as e:
        r = e
    check("an empty 200 from a gateway that always answers with an object -> Indeterminate, also as its first answer",
          isinstance(r, ProviderIndeterminate), repr(r))
    class CutBody(io.BytesIO):
        def read(self, *a):
            raise http.client.IncompleteRead(b"{")
    for name, body in (("cut", CutBody()), ("no JSON", io.BytesIO(b'{"error_code": "task_al'))):
        r, _ = outcome_of(urllib.error.HTTPError("http://x", 409, "conflict", {}, body))
        check(f"a 409 whose body arrived {name} -> Indeterminate: it may say the item is closed",
              isinstance(r, ProviderIndeterminate), repr(r))
    for broken in (http.client.IncompleteRead(b"{"), json.JSONDecodeError("cut", "{", 1)):
        def send(*a, exc=broken):
            raise exc
        room = _pm.AG2SpaceRoomMessageProvider(send, lambda *a: None)
        try:
            r = room.deliver("m", json.dumps({"room_id": "!r:x", "body": "x"}).encode(), "m#0")
        except ProviderIndeterminate as e:
            r = e
        check(f"a room message whose answer was cut ({type(broken).__name__}) -> Indeterminate",
              isinstance(r, ProviderIndeterminate), repr(r))
    r, gw = outcome_of(json.JSONDecodeError("cut", "{", 1))
    check("an answer that is no JSON -> Indeterminate: the reply may be stored, and is sent again",
          isinstance(r, ProviderIndeterminate), repr(r))
    r, gw = outcome_of(http.client.IncompleteRead(b""))
    check("IncompleteRead on the POST -> Indeterminate (re-send resolves it)",
          isinstance(r, ProviderIndeterminate))

    # Through the core: the accept no longer completes the item DELIVERED, and
    # every rid-deduped re-POST reads the same `dead` until the ceiling parks it.
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(READABLE, dict(READABLE, duplicate=True),
                             dict(READABLE, duplicate=True),
                             delivery=[DEAD, urllib.error.URLError("boom"), DEAD])
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw, sleep=lambda _s: None),
                            policy=RetryPolicy(max_attempts=3), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        res = core.deliver_one("task-X", ENVELOPE)
        check("broker accepts then dead-letters -> NOT_DELIVERED, not CONFIRMED",
              res.outcome is DeliveryOutcome.NOT_DELIVERED
              and "send-failed" in res.detail)
        check("the item is not recorded DELIVERED",
              not core.backend.is_terminal("task-X")
              and core.backend.attempts("task-X") == 1)
        outs = [core.deliver_one("task-X", ENVELOPE) for _ in range(3)]
        check("re-sends never confirm; the ceiling parks it for the operator",
              [o.outcome for o in outs[:2]] == [DeliveryOutcome.NOT_DELIVERED] * 2
              and outs[2].status is DrainStatus.TERMINAL)
    # Through the core: accepted but never posted is retried as reads, then parked — never DELIVERED.
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(READABLE, delivery=[SENDING] * 4)
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw, confirm_waits=(), sleep=lambda _s: None),
                            policy=RetryPolicy(max_attempts=3, defer_idempotent_resend=True),
                            worker="w")
        core.backend.publish("task-X", ENVELOPE)
        outs = [core.deliver_one("task-X", ENVELOPE) for _ in range(4)]
        check("accepted, never posted -> NOT_DELIVERED each pass, then parked (#6990)",
              [o.outcome for o in outs[:3]] == [DeliveryOutcome.NOT_DELIVERED] * 3
              and outs[3].status is DrainStatus.TERMINAL
              and (read_item(Path(td), "task-X") or {}).get("status") == "PARKED")
        check("...with one POST and a read per pass",
              [c[0] for c in gw.calls] == ["POST", "GET", "GET", "GET"])
    with tempfile.TemporaryDirectory() as td:
        gw = ScriptedGateway(READABLE,
                             delivery=[{"status": "delivered", "terminal": True}])
        core = DeliveryCore(DesignAClaimBackend(Path(td)),
                            AG2SpaceResultProvider(gw), worker="w")
        core.backend.publish("task-X", ENVELOPE)
        res = core.deliver_one("task-X", ENVELOPE)
        check("the drain result carries how the provider vouched for it",
              res.outcome is DeliveryOutcome.CONFIRMED
              and res.provider_ref == "delivered")

    # The ceiling cannot be removed: None/0/negative are rejected at construction.
    for bad in (None, 0, -1):
        try:
            RetryPolicy(max_attempts=bad)
            check(f"RetryPolicy(max_attempts={bad!r}) must raise", False)
        except ValueError:
            check(f"RetryPolicy(max_attempts={bad!r}) rejected", True)

    if FAILS:
        print(f"\nFAILED {len(FAILS)}: {FAILS}", file=sys.stderr)
        return 1
    print("\nPASS: AG2SpaceResultProvider — classification, idempotent-resend "
          "confirmation, mandatory retry ceiling")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
