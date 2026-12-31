#!/usr/bin/env python3
"""BEHAVIOURAL: the bridge's outbound HITL card driver, `_project_hitl`.

`packages/` sits outside `.coveragerc`'s `[run] source`, so this function is
neither covered nor uncovered — the gate reports on it by name via
`scripts/coverage_unmeasured.py` and stops there. A function that posts into a
room on every outbound pulse should not rest on that, hence this suite: it
drives the real function against a real requirement store, stubbing only the
one HTTP seam (`_req`).

What is pinned is what `_project_hitl` itself contributes, not what the
projector already guarantees: the room guard, the optional-tier guard, that a
pulse posts an un-projected requirement exactly once, and that a REJECTED send
records nothing so the next pulse retries it.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
# The bridge reads its credentials at import time; give it inert ones.
os.environ.setdefault("REMOTE_TASK_TOKEN", "test-token")
os.environ.setdefault("REMOTE_TASK_URL", "https://example.invalid/relay")
os.environ.setdefault("REMOTE_PROACTIVE_ROOM", "!test:example.invalid")
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
sys.path.insert(0, str(REPO / "src"))

from ag2_sparrow import remote_gateway_bridge as B  # noqa: E402
from hitl import manager as hm, schema as hs  # noqa: E402
from _helpers.proactive_lane import known_owner, registry_reply  # noqa: E402


def owner_known(test):
    """The agent's identity and its registry owner for `test`, on the owner DM's homeserver."""
    ctx = known_owner(B, "@lane-agent:example.invalid")
    ctx.__enter__()
    test.addCleanup(ctx.__exit__, None, None, None)


class ProjectHitl(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.calls = []
        self._saved = (B._STATE, B.PROACTIVE_ROOM, B._req)
        B._STATE = self.ws / "state"
        B.PROACTIVE_ROOM = "!room:example.invalid"
        # the card is owner-private: it goes to the gateway's owner DM reading, never the pin
        B._ROUTING.update(owner_dm="!room:example.invalid", loaded=True, next=B.time.time() + 3600)
        self.answer = {"ok": True, "event_id": "$card"}
        B._req = lambda method, path, payload=None, timeout=None, **_kw: (
            registry_reply(B, method, path, payload, B._ROUTING["owner_dm"])
            or self.calls.append((method, path, payload)) or self.answer)
        owner_known(self)
        self.manager = hm.HitlManager(hm.HitlStore(hm.default_store(self.ws)))
        B._hitl_backoff_reset()  # module-level state: one test's backoff must not leak
        B._OWNER_TURN.clear()

    def tearDown(self):
        B._STATE, B.PROACTIVE_ROOM, B._req = self._saved
        B._ROUTING.update(owner_dm="", loaded=False, next=0.0)

    def _requirement(self, guard="g1"):
        return self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="answer me", guard=guard,
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))

    def _claimed_pulse(self, claim):
        """How often a pulse over three cards asks which lane is the primary, under this CARD_CLAIM."""
        for g in ("g1", "g2", "g3"):
            self._requirement(guard=g)
        asked = []
        with mock.patch.object(B, "CARD_CLAIM", claim), \
                mock.patch.object(B, "owns_unaddressed", lambda: bool(asked.append(1)) or True):
            B._project_hitl(log=lambda *_: None)
            asked.clear()
            B._project_hitl(log=lambda *_: None)
        return len(asked)

    def test_a_claim_that_takes_the_lanes_role_is_given_the_pulses_own_answer(self):
        told = []

        def claim(req, primary=None):
            told.append(primary)
            return B.owns_unaddressed() if primary is None else primary
        once = self._claimed_pulse(None)
        self.calls.clear()
        self.assertEqual(self._claimed_pulse(claim), once)
        self.assertEqual(set(told), {True})

    def test_a_claim_that_takes_only_the_card_still_decides_what_a_lane_posts(self):
        mine, other = self._requirement(guard="mine"), self._requirement(guard="other")
        with mock.patch.object(B, "CARD_CLAIM", lambda req: req.id == mine.id):
            self.assertEqual(B._project_hitl(log=lambda *_: None), 1)
        self.assertTrue(self.manager.store.projection(mine.id)["event_id"])
        self.assertTrue(self.manager.needs_projection(other.id))

    def test_a_pulse_posts_an_unprojected_requirement_as_a_card(self):
        req = self._requirement()
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual(len(self.calls), 1)
        method, path, payload = self.calls[0]
        self.assertEqual((method, path), ("POST", "/v1/room"))
        self.assertEqual(payload["room_id"], "!room:example.invalid")
        self.assertEqual(payload["extra_content"][hs.WIRE_FIELD]["id"], req.id)
        self.assertIn("answer me", payload["body"], "the plain-text fallback carries the message")

    def test_a_second_pulse_re_sends_nothing(self):
        """The driver runs on EVERY outbound pulse; without the ledger holding,
        one card would become one card per pulse forever."""
        self._requirement()
        B._project_hitl(log=lambda *a: None)
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(len(self.calls), 1, "the second pulse must post nothing")

    def test_a_rejected_send_is_retried_once_the_backoff_elapses(self):
        """A refusal must record nothing — otherwise the card is lost silently
        and the requirement waits forever on a projection that never happened."""
        self._requirement()
        self.answer = {"ok": False}
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        B._hitl_backoff_reset()  # stand in for the deadline elapsing
        self.answer = {"ok": True, "event_id": "$card"}
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual(len(self.calls), 2)

    def test_a_refusing_relay_does_not_get_one_post_per_pulse(self):
        """The worker drives this every ~1s and `project()` assigns cadence to
        its caller, so without a backoff a refusing relay is hammered forever."""
        self._requirement()
        self.answer = {"ok": False}
        for _ in range(20):
            B._project_hitl(log=lambda *a: None)
        self.assertEqual(len(self.calls), 1,
                         f"20 pulses against a refusing relay sent {len(self.calls)} requests")
        self.assertGreater(B._HITL_BACKOFF["until"], 0.0)

    def test_the_backoff_grows_and_is_capped(self):
        self._requirement()
        self.answer = {"ok": False}
        seen = []
        for _ in range(12):
            B._HITL_BACKOFF["until"] = 0.0   # let each pulse through, keep the delay
            B._project_hitl(log=lambda *a: None)
            seen.append(B._HITL_BACKOFF["delay"])
        self.assertEqual(seen[:4], [1.0, 2.0, 4.0, 8.0])
        self.assertLessEqual(max(seen), B._HITL_BACKOFF_MAX_S)
        self.assertEqual(seen[-1], B._HITL_BACKOFF_MAX_S, "it must reach the cap and stay")

    def test_an_idle_pulse_clears_a_backoff_so_a_new_card_is_not_delayed(self):
        """Backing off on idle would make the next genuine card wait out a
        delay earned by an unrelated failure."""
        self._requirement()
        self.answer = {"ok": False}
        B._project_hitl(log=lambda *a: None)
        self.assertGreater(B._HITL_BACKOFF["until"], 0.0)
        for r in self.manager.store.all():      # resolve everything: nothing left to project
            self.manager.resolve(r.id)
            self.manager.record_projection(r.id, 99, "$x")
        B._HITL_BACKOFF["until"] = 0.0
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(B._HITL_BACKOFF["delay"], 0.0, "an idle pulse must reset the backoff")

    def _claimed(self, worker=""):
        req = self._requirement(guard=f"g-{worker or 'core'}")
        if worker:
            req.subject = {"by_worker": worker}
            self.manager.store.save(req)
        return req

    def test_a_secondary_lane_without_a_claim_hook_posts_nothing(self):
        self._claimed()
        with mock.patch.object(B, "owns_unaddressed", return_value=False), \
                mock.patch.object(B, "CARD_CLAIM", None):
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [])

    def test_a_lane_posts_only_the_cards_its_claim_hook_names(self):
        core, mine = self._claimed(), self._claimed("w1")
        claim = lambda req: (req.subject or {}).get("by_worker") == "w1"  # noqa: E731
        with mock.patch.object(B, "owns_unaddressed", return_value=False), \
                mock.patch.object(B, "CARD_CLAIM", claim):
            self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        posted = [payload["dedupe_key"] for _, _, payload in self.calls]
        self.assertEqual(posted, [f"hitl:{mine.id}:{mine.revision}"])
        self.assertTrue(self.manager.needs_projection(core.id))

    def test_a_secondary_lane_never_drives_the_claude_local_store(self):
        with mock.patch.object(B, "owns_unaddressed", return_value=False), \
                mock.patch.object(B, "CARD_CLAIM", lambda req: True), \
                mock.patch.object(B, "_project_claude_local") as local:
            B._project_hitl(log=lambda *a: None)
        local.assert_not_called()

    def test_a_claim_check_that_raises_leaves_the_card_unposted(self):
        self._claimed("w1")

        def boom(req):
            raise RuntimeError("no roster")
        with mock.patch.object(B, "CARD_CLAIM", boom):
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [])

    def test_a_healthy_primary_pulse_never_clears_a_lanes_archive_failure(self):
        req = self._claimed("w1")
        self.manager.cancel(req.id)
        self.manager.record_projection(req.id, self.manager.store.load(req.id).revision, "$card")
        claim = lambda r: (r.subject or {}).get("by_worker") == "w1"  # noqa: E731
        with mock.patch.object(B, "owns_unaddressed", return_value=False), \
                mock.patch.object(B, "CARD_CLAIM", claim), mock.patch.object(B, "GATEWAY_INSTANCE", "Lane_W1"), \
                mock.patch.object(B._hitl_modules()[0].HitlStore, "archive", side_effect=OSError("disk full")):
            B._project_hitl(log=lambda *a: None)
        root = hm.default_store(self.ws)
        self.assertTrue(hm.archive_status_path(root, "lane-w1").exists(), "the lane reports under its own scope")
        with mock.patch.object(B, "CARD_CLAIM", lambda r: not (r.subject or {}).get("by_worker")):
            B._project_hitl(log=lambda *a: None)  # the primary: nothing of its own fails
        health = hm.archive_health(root)
        self.assertEqual(health["failures"], 1, health)
        self.assertIn("disk full", health["error"])

    def test_a_lane_status_with_no_failures_is_ignored_even_when_stale(self):
        root = hm.default_store(self.ws)
        root.mkdir(parents=True, exist_ok=True)
        hm.archive_status_path(root, "gone-lane").write_text('{"failures": 0, "error": "", "updated_at": 1}')
        health = hm.archive_health(root)
        self.assertEqual((health["failures"], health["stale"]), (0, False))
        with self.assertRaises(ValueError):
            hm.archive_status_path(root, "../escape")

    def test_no_proactive_room_posts_nothing(self):
        self._requirement()
        B.PROACTIVE_ROOM = ""
        B._ROUTING["owner_dm"] = ""  # no owner DM reading: the card waits, whatever the pin says
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [])

    def test_an_absent_hitl_package_is_an_optional_tier_not_a_failure(self):
        """With neither the vendored `ag2_sparrow.hitl` nor the monorepo `src/hitl`, the pulse carries
        on without it rather than raising into the outbound worker."""
        self._requirement()
        saved = B._hitl_modules
        B._hitl_modules = lambda: None
        try:
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
            self.assertEqual(self.calls, [])
        finally:
            B._hitl_modules = saved

    def test_a_standalone_install_projects_through_the_vendored_hitl(self):
        """No monorepo `src/hitl`, and the wheel's own copy still projects the card."""
        self._requirement()
        saved = B._monorepo_src
        B._monorepo_src = lambda marker: ""
        try:
            self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
            self.assertEqual(len(self.calls), 1)
        finally:
            B._monorepo_src = saved


class OneRefusedCard(unittest.TestCase):
    """One card the relay refuses (a 4xx) never holds back the cards after it in the store's scan
    order, and is retried a bounded number of times before it is marked failed, said once."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.posts, self.notices = [], []
        self._saved = (B._STATE, B.PROACTIVE_ROOM, B._req)
        B._STATE = self.ws / "state"
        B.PROACTIVE_ROOM = "!room:example.invalid"
        B._ROUTING.update(owner_dm="!room:example.invalid", loaded=True, next=B.time.time() + 3600)
        self.manager = hm.HitlManager(hm.HitlStore(hm.default_store(self.ws)))
        self.addCleanup(B._hitl_modules()[1]._NO_ACCEPT_SINCE.clear)
        ids = sorted(self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message=f"card {g}", guard=g,
            actions=[hs.Action(id="ok", kind="answer", label="OK")])).id for g in ("g1", "g2"))
        self.bad, self.good = ids  # the refused card sorts first: it is scanned before the other
        B._req = lambda method, path, payload=None, timeout=None, **_kw: (
            registry_reply(B, method, path, payload, B._ROUTING["owner_dm"])
            or self._send(method, path, payload, timeout))
        owner_known(self)
        B._hitl_backoff_reset()

    def tearDown(self):
        B._STATE, B.PROACTIVE_ROOM, B._req = self._saved
        B._ROUTING.update(owner_dm="", loaded=False, next=0.0)
        B._hitl_backoff_reset()

    def _send(self, method, path, payload=None, timeout=None, **_kw):
        if hs.WIRE_FIELD not in payload["extra_content"]:
            self.notices.append((payload["extra_content"][hs.NOTICE_FIELD]["notice"], payload["body"]))
            return {"ok": True, "event_id": f"$n{len(self.notices)}"}
        card = payload["extra_content"][hs.WIRE_FIELD]["id"]
        self.posts.append(card)
        if card == self.bad:
            raise urllib.error.HTTPError("https://example.invalid/relay/v1/room", 400, "Bad Request", None,
                                         io.BytesIO(b'{"error": "invalid edit: bad content"}'))
        return {"ok": True, "event_id": f"$ev{len(self.posts)}"}

    def _pass(self, logs):
        try:
            B._project_hitl(log=logs.append)
        except urllib.error.HTTPError:
            pass  # the pre-fix driver re-raised into the worker; what was sent is what is checked

    def test_the_next_card_still_projects_in_the_same_pass(self):
        self._pass([])
        self.assertEqual(self.posts, [self.bad, self.good])
        self.assertFalse(self.manager.needs_projection(self.good), "the second card was projected")
        self.assertTrue(self.manager.needs_projection(self.bad), "the refused one recorded nothing")
        self.assertEqual(B._HITL_BACKOFF["delay"], 0.0, "one card's refusal is not a relay-wide backoff")

    def test_the_refused_card_stops_after_the_bound_and_is_said_once(self):
        bound = getattr(B._hitl_modules()[1], "PROJECTION_MAX_REFUSALS", 5)
        logs = []
        for _ in range(bound * 3):
            B._hitl_backoff_reset()
            later = 10 ** 7 * (len(self.posts) + 1)
            with mock.patch("time.time", return_value=B.time.time() + later), \
                    mock.patch("time.monotonic", return_value=B.time.monotonic() + later):
                self._pass(logs)
        # Charged at once beside the accepted card; one uncharged try opens the grace.
        self.assertEqual(self.posts.count(self.bad), bound + 1)
        self.assertEqual(self.posts.count(self.good), 1)
        self.assertEqual([n for n, _ in self.notices], ["failed"], "the owner is told once")
        self.assertIn(self.manager.get(self.bad).message, self.notices[0][1])
        failed = [line for line in logs if "could not be projected" in line]
        self.assertEqual(len(failed), 1, logs)
        self.assertIn(self.bad, failed[0])
        self.assertIn("HTTP 400", failed[0])
        self.assertIn("invalid edit: bad content", failed[0], "the relay's own reason reaches the log")


class EndpointWideRefusal(OneRefusedCard):
    """A relay that refuses every card with one status is the relay's fault for a grace period:
    the driver backs off relay-wide and no card is charged; past it, each card is charged."""

    def setUp(self):
        super().setUp()
        projector = B._hitl_modules()[1]
        for state in (projector._RETRY_DEADLINES, projector._NO_ACCEPT_SINCE):
            self.addCleanup(state.clear)

    def _send(self, method, path, payload=None, timeout=None, **_kw):
        self.posts.append(payload["extra_content"].get(hs.WIRE_FIELD, {}).get("id", "notice"))
        body = b'{"error": "bad request", "request_id": "r%d"}' % len(self.posts)
        raise urllib.error.HTTPError("https://example.invalid/relay/v1/room", 400, "Bad Request", None,
                                     io.BytesIO(body))

    def test_every_card_refused_backs_off_and_fails_none(self):
        logs = []
        for i in range(B._hitl_modules()[1].PROJECTION_MAX_REFUSALS * 3):
            B._HITL_BACKOFF["until"] = 0.0  # let each pulse through, keep the delay
            later = 10 * (i + 1)
            with mock.patch("time.time", return_value=B.time.time() + later), \
                    mock.patch("time.monotonic", return_value=B.time.monotonic() + later):
                with self.assertRaises(urllib.error.HTTPError):
                    B._project_hitl(log=logs.append)
            self.assertGreater(B._HITL_BACKOFF["delay"], 0.0, "the relay-wide backoff engages")
        for card in (self.bad, self.good):
            self.assertFalse(self.manager.projection_failed(card))
            self.assertNotIn("refusals", self.manager.store.projection(card))
        self.assertFalse([line for line in logs if "could not be projected" in line], logs)

    def test_past_the_grace_a_defect_both_cards_share_ends_in_failed(self):
        projector = B._hitl_modules()[1]
        logs = []
        for i in range(projector.PROJECTION_MAX_REFUSALS + 1):
            B._HITL_BACKOFF["until"] = 0.0
            later = 10 ** 7 * (i + 1)
            with mock.patch("time.time", return_value=B.time.time() + later), \
                    mock.patch("time.monotonic", return_value=B.time.monotonic() + later):
                with self.assertRaises(urllib.error.HTTPError):
                    B._project_hitl(log=logs.append)
        for card in (self.bad, self.good):
            self.assertTrue(self.manager.projection_failed(card))
        self.assertEqual(len([line for line in logs if "could not be projected" in line]), 2, logs)

    test_the_next_card_still_projects_in_the_same_pass = None
    test_the_refused_card_stops_after_the_bound_and_is_said_once = None


class LoneRefusedCard(OneRefusedCard):
    """The only card owed, refused: the first refusal opens the grace uncharged, later ones are
    charged toward the bound while the driver backs off; once failed and announced, it idles."""

    def setUp(self):
        super().setUp()
        self.manager.cancel(self.good)
        self.manager.record_projection(self.good, 99, "$x")

    def test_it_is_charged_backed_off_then_failed_and_the_driver_idles(self):
        bound = B._hitl_modules()[1].PROJECTION_MAX_REFUSALS
        logs = []
        for i in range(bound + 1):
            B._HITL_BACKOFF["until"] = 0.0
            later = 10 ** 7 * (i + 1)
            with mock.patch("time.time", return_value=B.time.time() + later), \
                    mock.patch("time.monotonic", return_value=B.time.monotonic() + later):
                with self.assertRaises(urllib.error.HTTPError):
                    B._project_hitl(log=logs.append)
            self.assertGreater(B._HITL_BACKOFF["delay"], 0.0)
        self.assertTrue(self.manager.projection_failed(self.bad))
        self.assertEqual(len([line for line in logs if "could not be projected" in line]), 1, logs)
        self.assertEqual([n for n, _ in self.notices], ["failed"])
        B._HITL_BACKOFF["until"] = 0.0
        self.assertEqual(B._project_hitl(log=logs.append), 0)
        self.assertEqual(B._HITL_BACKOFF["delay"], 0.0, "nothing owed: the backoff clears")

    test_the_next_card_still_projects_in_the_same_pass = None
    test_the_refused_card_stops_after_the_bound_and_is_said_once = None


class OwnerDmCheckedAtSend(unittest.TestCase):
    """A card for the owner DM is held, unsent and uncharged, when the DM has gained a member since
    the last routing refresh or its members cannot be read; it goes out once it is private (#5795)."""

    setUp_projection, tearDown, _requirement = ProjectHitl.setUp, ProjectHitl.tearDown, ProjectHitl._requirement

    def setUp(self):
        self.setUp_projection()
        self.roster, self.reads = None, []  # roster None: the gateway's own answer, the agent and its owner
        inner = B._req

        def req(method, path, payload=None, timeout=None, **_kw):
            if (payload or {}).get("op") == "members":
                self.reads.append(payload["room_id"])
                if self.roster == "unreadable":
                    raise OSError("members read timed out")
                if self.roster is not None:
                    return {"members": [{"user_id": u} for u in self.roster]}
            return inner(method, path, payload, timeout)
        B._req = req

    def test_a_member_who_joined_since_the_refresh_gets_no_card(self):
        req = self._requirement()
        self.roster = [B._reenroll_identity(), B._hitl_owner(), "@intruder:example.invalid"]
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "nothing is posted into a room someone else is in")
        self.assertTrue(self.manager.needs_projection(req.id), "held: nothing recorded")
        self.assertNotIn("refusals", self.manager.store.projection(req.id), "and nothing charged")
        self.assertEqual(B._ROUTING["next"], 0.0, "the routing refresh is made due")

    def test_an_unreadable_member_list_holds_and_a_private_dm_then_gets_the_card(self):
        req = self._requirement()
        self.roster = "unreadable"
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "fail closed")
        B._hitl_backoff_reset()
        B._hold_backoff_reset()  # a later pass, once the held card is due to be checked again
        self.roster = None
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual([p["extra_content"][hs.WIRE_FIELD]["id"] for _, _, p in self.calls], [req.id])

    def test_the_members_are_read_for_each_send(self):
        for guard in ("g1", "g2", "g3"):
            self._requirement(guard=guard)
        self.assertEqual(B._project_hitl(log=lambda *a: None), 3)
        self.assertEqual(self.reads, ["!room:example.invalid"] * 3)

    def test_a_member_who_joins_between_two_cards_of_one_pass_gets_the_second_of_neither(self):
        first, second = self._requirement(guard="g1"), self._requirement(guard="g2")
        inner = B._req

        def join_after_the_first_post(method, path, payload=None, timeout=None, **_kw):
            answer = inner(method, path, payload, timeout)
            if (payload or {}).get("op") == "message":
                self.roster = [B._reenroll_identity(), B._hitl_owner(), "@intruder:example.invalid"]
            return answer
        B._req = join_after_the_first_post
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual(len(self.calls), 1, "the second card is checked again and held")
        held = {first.id, second.id} - {self.calls[0][2]["extra_content"][hs.WIRE_FIELD]["id"]}
        self.assertTrue(all(self.manager.needs_projection(i) for i in held), "held: nothing recorded")

    def test_a_card_for_a_room_that_is_not_the_current_owner_dm_is_held_and_listed(self):
        req = self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="for the owner", guard="old-dm", room="!old-dm:example.invalid",
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))
        current = self._requirement(guard="now")
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual([p["room_id"] for _, _, p in self.calls], ["!room:example.invalid"],
                         "the card for the current owner DM is sent; the other is not sent unchecked")
        self.assertEqual(self.calls[0][2]["extra_content"][hs.WIRE_FIELD]["id"], current.id)
        self.assertTrue(self.manager.needs_projection(req.id), "held: nothing recorded")
        import owner_private_holds
        listed = owner_private_holds.held(self.ws)
        self.assertEqual([(what, why) for what, _, why in listed],
                         [(f"hitl:{req.id}", "a card for !old-dm:example.invalid, which is not this connection's "
                                             "current owner DM; held, not posted")])
        self.assertNotIn("!old-dm:example.invalid", self.reads, "no read is spent on a room that is not the owner DM")

    def _relink(self, new_owner="@new-owner:example.invalid", new_dm="!new-dm:example.invalid"):
        """The registry names another owner, and the connection reads that owner's own two-member DM."""
        inner, agent = B._req, B._reenroll_identity()

        def relinked(method, path, payload=None, timeout=None, **_kw):
            if method == "GET" and path == "/v1/agents":
                return {"agents": [{"id": agent, "owner": new_owner, "owner_dm_room": new_dm}]}
            if (payload or {}).get("op") == "members" and payload.get("room_id") == new_dm:
                self.reads.append(new_dm)
                return {"members": [{"user_id": agent}, {"user_id": new_owner}]}
            return inner(method, path, payload, timeout)
        B._req = relinked
        B._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
        B._ROUTING.update(owner_dm=new_dm)
        return new_dm

    def test_after_an_owner_switch_a_card_with_a_stored_room_is_held_never_rerouted(self):
        req = self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="for the first owner", guard="stored",
            room="!room:example.invalid", actions=[hs.Action(id="ok", kind="answer", label="OK")]))
        new_dm = self._relink()
        for _ in range(2):
            B._hitl_backoff_reset()
            B._hold_backoff_reset()
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "not posted in its stored room, and not re-routed to the current owner DM")
        self.assertTrue(self.manager.needs_projection(req.id))
        self.assertIn(f"hitl:{req.id}", B._read_private_json(B._private_holds_file()))
        self.assertNotIn(new_dm, [p.get("room_id") for _, _, p in self.calls])

    def test_known_limit_a_bare_card_raised_before_an_owner_switch_goes_to_the_current_owners_exact_dm(self):
        """A card that names no room stores nobody it was raised for (tracked as a follow-up): after
        a relink it goes, past the exact two-member check, to the current owner's DM. Never a shared room."""
        req = self._requirement()
        new_dm = self._relink()
        B._ROUTING["persisted_owner"] = ""  # no earlier person is known here, and
        B._OWNER_TURN.clear()               # this process has seen none (a restart): the card is shown
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual([(p["room_id"], p["extra_content"][hs.WIRE_FIELD]["id"]) for _, _, p in self.calls],
                         [(new_dm, req.id)])
        self.assertEqual(self.reads, [new_dm], "sent only after that room read as exactly the agent and its owner")

    def test_a_card_is_sent_to_the_new_owner_dm_reading_only_past_the_guard(self):
        req = self._requirement()
        new_owner, inner = "@new-owner:example.invalid", B._req

        def relinked(method, path, payload=None, timeout=None, **_kw):
            if method == "GET" and path == "/v1/agents":
                return {"agents": [{"id": B._reenroll_identity(), "owner": new_owner, "owner_dm_room": "!room:example.invalid"}]}
            return inner(method, path, payload, timeout)
        B._req = relinked
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "the registry names another owner than the room's members: held")
        self.assertTrue(self.manager.needs_projection(req.id))

    def test_a_card_is_held_when_the_registry_names_another_owner_dm_than_the_one_still_read(self):
        req = self._requirement()
        inner, agent, owner = B._req, B._reenroll_identity(), B._hitl_owner()
        B._req = lambda method, path, payload=None, timeout=None, **_kw: (
            {"agents": [{"id": agent, "owner": owner, "owner_dm_room": "!moved:example.invalid"}]}
            if method == "GET" and path == "/v1/agents" else inner(method, path, payload, timeout))
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "the older room still holds exactly the two, but is no longer the owner DM named")
        self.assertTrue(self.manager.needs_projection(req.id))
        self.assertEqual(B._ROUTING["next"], 0.0, "the routing refresh is made due")

    def test_a_held_card_waits_between_checks(self):
        req = self._requirement()
        wire = {"room_id": "!room:example.invalid", "extra_content": {hs.WIRE_FIELD: {"id": req.id}}}
        self.roster, send = "unreadable", B._hitl_sender()
        self.assertEqual((send(wire), len(self.reads)), ({}, 1))
        self.assertEqual((send(wire), len(self.reads)), ({}, 1), "found held a moment ago: no second read yet")
        B._hold_backoff_reset()
        self.assertEqual((send(wire), len(self.reads)), ({}, 2))

    def test_a_held_item_beyond_the_record_is_counted_once_and_not_after_it_resolves(self):
        import owner_private_holds
        with mock.patch.object(B, "_PRIVATE_HOLDS_KEPT", 3), mock.patch.object(B, "_PRIVATE_HOLD_RESEEN_S", 0):
            for _ in range(4):  # the same five items found held on four passes
                for i in range(5):
                    B._note_private_hold(f"hitl:card-{i}", "held")
            self.assertEqual((len(owner_private_holds.held(self.ws)), owner_private_holds.omitted(self.ws)), (3, 2))
            for i in range(5):
                B._clear_private_hold(f"hitl:card-{i}")
            self.assertEqual((owner_private_holds.held(self.ws), owner_private_holds.omitted(self.ws)), ([], 0))
            for i in range(5):
                B._note_private_hold(f"hitl:card-{i}", "held")
        later = B.time.time() + owner_private_holds.HOLD_EXPIRES_S + 5
        self.assertEqual((owner_private_holds.held(self.ws, later), owner_private_holds.omitted(self.ws, later)), ([], 0),
                         "a hold nothing renews is neither listed nor counted")


class CardsMadeBeforeTheCurrentOwner(unittest.TestCase):
    """A stored card made before the current owner took over, on an install another person owned before, is not shown."""
    tearDown, _requirement = ProjectHitl.tearDown, ProjectHitl._requirement
    PREVIOUS = "@previous-owner:example.invalid"

    def setUp(self):
        ProjectHitl.setUp(self)
        self.logs = []
        for target, name, value in ((B, "_log", self.logs.append), (B._ROUTING, "persisted_owner", "")):
            patcher = mock.patch.object(target, name, value) if target is B else mock.patch.dict(target, {name: value})
            patcher.start()
            self.addCleanup(patcher.stop)
        for state in (B._OWNER_SCAN, B._OWNER_NOTICED, B._RECORD_SINCE, B._OWNER_TURN):
            state.clear()
            self.addCleanup(state.clear)
        self.owner = B._hitl_owner()

    def record(self, *entries):
        B._owners_file().parent.mkdir(parents=True, exist_ok=True)
        B._owners_file().write_text(json.dumps([{"owner": o, "at": t} for o, t in entries]))

    def made(self, seconds_ago):
        req = self._requirement()
        req.created_at = B.time.time() - seconds_ago
        self.manager.store.save(req, self.manager.store.projection(req.id))
        return req

    def pulse(self):
        B._hitl_backoff_reset()
        B._hold_backoff_reset()
        return B._project_hitl(log=lambda *a: None)

    def test_a_card_made_under_the_earlier_owner_and_never_shown_is_not_shown_to_the_next_one(self):
        self.record((self.PREVIOUS, None))
        req = self.made(3600)
        for _ in range(2):
            self.assertEqual(self.pulse(), 0)
        self.assertEqual(self.calls, [])
        self.assertTrue(self.manager.needs_projection(req.id), "it stays open in the store")
        self.assertEqual(self.manager.store.load(req.id).status, hs.STATUS_PENDING)
        said = [m for m in self.logs if "was made before this connection's owner took over" in m]
        self.assertTrue(said and all(req.id in m and "answer me" not in m for m in said), "its id, never its words")

    def test_the_same_person_sees_their_card(self):
        self.record((self.owner, None))
        self.made(3600)
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))

    def test_a_card_made_since_the_owner_was_recorded_is_shown(self):
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 100))
        self.made(10)
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))

    def test_a_card_made_before_the_record_is_held_even_when_the_owner_is_the_one_recorded(self):
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 100))
        self.made(3600)
        self.assertEqual((self.pulse(), self.calls), (0, []))

    def test_a_record_that_cannot_be_read_holds_the_card_and_it_is_shown_once_when_it_can(self):
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 100))
        self.made(10)
        real = Path.read_text

        def read(path, *a, **k):
            if path == B._owners_file():
                raise PermissionError("no")
            return real(path, *a, **k)
        with mock.patch.object(Path, "read_text", read):
            self.assertEqual((self.pulse(), self.calls), (0, []))
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))
        self.assertEqual(self.pulse(), 0)
        self.assertEqual(len(self.calls), 1, "once")

    def test_a_card_already_shown_is_not_touched_when_the_record_would_hold_it(self):
        self.record((self.owner, None))
        req = self.made(3600)
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 10))
        again = self.manager.store.load(req.id)
        again.revision += 1
        self.manager.store.save(again, self.manager.store.projection(req.id))
        self.assertEqual((self.pulse(), len(self.calls)), (1, 2), "its edit goes out")

    def shown_elsewhere(self, room="!earlier:example.invalid"):
        """A card the earlier owner was shown in their own DM, changed after the next one took over."""
        self.record((self.owner, None))
        req = self.made(3600)
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 10))
        again = self.manager.store.load(req.id)
        again.revision += 1
        self.manager.store.save(again, {**self.manager.store.projection(req.id), "room_id": room})
        self.calls.clear()
        return req

    def assert_the_change_is_held(self, room):
        req = self.shown_elsewhere(room)
        self.assertEqual((self.pulse(), self.calls), (0, []), "no edit, and no new card in its place")
        self.assertEqual(self.manager.store.load(req.id).status, hs.STATUS_PENDING)
        self.assertTrue(self.manager.needs_projection(req.id))

    def test_the_edit_of_a_card_shown_to_the_earlier_owner_does_not_reach_the_next_one(self):
        self.assert_the_change_is_held("!earlier:example.invalid")

    def test_a_held_card_does_not_slow_a_new_one(self):
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 100))
        self.made(3600)
        B._hitl_backoff_reset()
        for _ in range(4):
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(B._HITL_BACKOFF["delay"], 0.0, "a card kept here is no refusal by the relay")
        self._requirement(guard="fresh")
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)

    def test_a_held_card_says_so_in_its_ledger_until_it_is_shown(self):
        self.record((self.PREVIOUS, None))
        req = self.made(3600)
        self.pulse()
        self.assertIs(self.manager.store.projection(req.id).get("before_owner"), True)
        self.record((self.owner, None))
        self.assertEqual((self.pulse(), len(self.calls)), (1, 1))
        self.assertIs(self.manager.store.projection(req.id).get("before_owner"), False)

    def test_a_creation_time_that_is_no_number_holds_that_card_only(self):
        self.record((self.PREVIOUS, None), (self.owner, B.time.time() - 100))
        bad = self.made(3600)
        bad.created_at = None
        self.manager.store.save(bad, self.manager.store.projection(bad.id))
        good = self._requirement(guard="fresh")
        self.assertEqual(self.pulse(), 1)
        self.assertEqual([p["extra_content"][hs.WIRE_FIELD]["id"] for _, _, p in self.calls], [good.id])

    def test_the_edit_of_a_card_whose_room_was_not_stored_is_held(self):
        self.assert_the_change_is_held(None)

    def test_a_notice_about_a_card_shown_to_the_earlier_owner_is_held(self):
        req = self.shown_elsewhere()
        payload = {"op": "message", "room_id": B._ROUTING["owner_dm"], "body": "still waiting",
                   "extra_content": {hs.NOTICE_FIELD: {"notice": "reminder", "ids": [req.id]}}}
        B._hold_backoff_reset()
        self.assertEqual((B._hitl_sender(self.manager.store)(payload), self.calls), ({}, []))

    def test_a_card_unknown_to_the_store_or_a_pass_without_a_store_holds_nothing(self):
        self.assertIsNone(B._card_before_owner({"extra_content": {hs.WIRE_FIELD: {"id": "hitl_nope"}}}, self.manager.store))
        self.assertIsNone(B._card_before_owner({"extra_content": {hs.WIRE_FIELD: {"id": "hitl_nope"}}}, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
