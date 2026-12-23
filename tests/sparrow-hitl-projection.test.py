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
        B._req = lambda method, path, payload=None, timeout=None: (
            registry_reply(B, method, path, payload, B._ROUTING["owner_dm"])
            or self.calls.append((method, path, payload)) or self.answer)
        owner_known(self)
        self.manager = hm.HitlManager(hm.HitlStore(hm.default_store(self.ws)))
        B._hitl_backoff_reset()  # module-level state: one test's backoff must not leak

    def tearDown(self):
        B._STATE, B.PROACTIVE_ROOM, B._req = self._saved
        B._ROUTING.update(owner_dm="", loaded=False, next=0.0)

    def _requirement(self, guard="g1"):
        return self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="answer me", guard=guard,
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))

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
        owner_known(self)  # before the cards are raised: each stores whom it is for
        ids = sorted(self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message=f"card {g}", guard=g,
            actions=[hs.Action(id="ok", kind="answer", label="OK")])).id for g in ("g1", "g2"))
        self.bad, self.good = ids  # the refused card sorts first: it is scanned before the other
        B._req = lambda method, path, payload=None, timeout=None: (
            registry_reply(B, method, path, payload, B._ROUTING["owner_dm"])
            or self._send(method, path, payload, timeout))
        B._hitl_backoff_reset()

    def tearDown(self):
        B._STATE, B.PROACTIVE_ROOM, B._req = self._saved
        B._ROUTING.update(owner_dm="", loaded=False, next=0.0)
        B._hitl_backoff_reset()

    def _send(self, method, path, payload=None, timeout=None):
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

    def _send(self, method, path, payload=None, timeout=None):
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

        def req(method, path, payload=None, timeout=None):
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

        def join_after_the_first_post(method, path, payload=None, timeout=None):
            answer = inner(method, path, payload, timeout)
            if (payload or {}).get("op") == "message":
                self.roster = [B._reenroll_identity(), B._hitl_owner(), "@intruder:example.invalid"]
            return answer
        B._req = join_after_the_first_post
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual(len(self.calls), 1, "the second card is checked again and held")
        held = {first.id, second.id} - {self.calls[0][2]["extra_content"][hs.WIRE_FIELD]["id"]}
        self.assertTrue(all(self.manager.needs_projection(i) for i in held), "held: nothing recorded")

    def test_a_card_stores_whom_it_was_raised_for_and_no_later_save_rewrites_it(self):
        req = self._requirement()
        stored = self.manager.store.recipients(req.id)
        self.assertEqual(stored, [{"agent": "@lane-agent:example.invalid", "owner": "@lane-owner:example.invalid",
                                   "room": "!room:example.invalid", "since": 1.0}])
        B._ROUTING.update(checked_owner="@new-owner:example.invalid", owner_since=5.0)
        B._stamp_owner_verified()
        self.manager.store.raised_for(req.id, [{"agent": "x"}])
        self.manager.store.save(req, self.manager.store.projection(req.id))
        self.assertEqual(self.manager.store.recipients(req.id), stored)

    def test_a_card_for_the_old_owner_dm_is_held_after_a_relink(self):
        req = self._requirement()
        stored = self.manager.store.recipients(req.id)
        # Relinked: another owner in the registry row, in the same room and in a new owner DM.
        new_owner, inner = "@new-owner:example.invalid", B._req

        def relinked(method, path, payload=None, timeout=None):
            if method == "GET" and path == "/v1/agents":
                return {"agents": [{"id": B._reenroll_identity(), "owner": new_owner, "owner_dm_room": "!new:example.invalid"}]}
            return inner(method, path, payload, timeout)
        B._req = relinked
        for dm, since in (("!room:example.invalid", 1.0), ("!new:example.invalid", 9.0)):
            B._ROUTING.update(owner_dm=dm, checked_owner=new_owner, owner_since=since)
            self.roster = [B._reenroll_identity(), new_owner]
            B._hitl_backoff_reset()
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "neither the old DM nor the new owner's gets the card")
        self.assertEqual(self.manager.store.recipients(req.id), stored, "its record is not rewritten")
        holds = B._read_private_json(B._private_holds_file())
        self.assertIn(f"hitl:{req.id}", holds, "the hold is recorded with a reason for the health surface")

    def test_a_relink_away_and_back_holds_a_card_raised_before_it(self):
        req = self._requirement()
        B._ROUTING.update(owner_since=7.0)  # the same owner again, read anew after another was
        self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "the same owner name in a later spell is not proof it was theirs")
        self.assertIn("earlier spell", B._read_private_json(B._private_holds_file())[f"hitl:{req.id}"]["reason"])

    def _raised_without_a_record(self, guard="old"):
        """A card as an earlier version, or a creator with no fresh verification, leaves it."""
        B._owner_verified_file().unlink()
        req = self._requirement(guard=guard)
        B._stamp_owner_verified()
        self.assertEqual(self.manager.store.recipients(req.id), [], "nobody is named on it")
        return req

    def test_a_stale_or_malformed_verification_names_nobody(self):
        root = self.manager.store.root
        self.assertEqual(len(hm.creation_recipients(root)), 1)
        self.assertEqual(hm.creation_recipients(root, now=B.time.time() + hm.VERIFIED_OWNER_MAX_AGE_S + 5), [])
        for text in ("{not json", "[]", '{"agent": "a", "owner": "o", "room": ""}',
                     '{"agent": "a", "owner": "o", "room": "r", "at": "now", "since": 1}'):
            B._owner_verified_file().write_text(text)
            self.assertEqual(hm.creation_recipients(root), [], text)

    def test_an_old_card_never_posted_is_held_after_the_upgrade(self):
        req = self._raised_without_a_record()
        for _ in range(2):
            B._hitl_backoff_reset()
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(self.calls, [], "a card that names nobody is not sent to today's owner")
        self.assertTrue(self.manager.needs_projection(req.id), "it stays pending, uncharged")
        self.assertIn("no stored owner and room record", B._read_private_json(B._private_holds_file())[f"hitl:{req.id}"]["reason"])
        new = self._requirement(guard="after")
        B._hitl_backoff_reset()
        self.assertEqual(B._project_hitl(log=lambda *a: None), 1)
        self.assertEqual([p["extra_content"][hs.WIRE_FIELD]["id"] for _, _, p in self.calls], [new.id],
                         "a card raised since, under its own id, is sent")

    def test_an_old_card_whose_send_had_no_known_outcome_is_held_after_the_upgrade(self):
        req = self._requirement()
        inner = B._req

        def lost_answer(method, path, payload=None, timeout=None):
            if (payload or {}).get("op") == "message":
                self.calls.append((method, path, payload))
                raise TimeoutError("the answer never came back")
            return inner(method, path, payload, timeout)
        B._req = lost_answer
        with self.assertRaises(TimeoutError):
            B._project_hitl(log=lambda *a: None)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.manager.projection_target(req.id), "no outcome was recorded for it")
        B._req = inner
        # As an earlier version left it: the record on disk names nobody.
        path = self.manager.store.root / f"{req.id}.json"
        raw = json.loads(path.read_text())
        del raw["recipients"]
        path.write_text(json.dumps(raw))
        for _ in range(2):
            B._hitl_backoff_reset()
            self.assertEqual(B._project_hitl(log=lambda *a: None), 0)
        self.assertEqual(len(self.calls), 1, "it is not sent again to whoever the owner is now")
        self.assertIsNone(self.manager.store.recipients(req.id), "and nothing writes a record onto it later")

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

    def test_a_room_card_is_not_owner_private_but_its_owner_dm_fallback_is(self):
        req = self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="in a room", guard="g9", room="!shared:example.invalid",
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))
        wire = {"extra_content": {hs.NOTICE_FIELD: {"ids": [req.id]}}}
        store = self.manager.store
        self.assertIsNone(B._hitl_send_hold({"room_id": "!shared:example.invalid", **wire}, store))
        self.assertEqual(self.reads, [], "its own room is room speech: no owner DM read")
        self.roster = [B._reenroll_identity(), "@someone-else:example.invalid"]
        self.assertIsNotNone(B._hitl_send_hold({"room_id": "!room:example.invalid", **wire}, store))
        self.assertIsNotNone(B._hitl_send_hold({"room_id": "!room:example.invalid"}, store), "a post naming no card is held")

    def test_a_card_for_the_owner_dm_is_not_rerouted_and_a_held_one_waits_between_checks(self):
        req = self._requirement()
        wire = {"extra_content": {hs.WIRE_FIELD: {"id": req.id}}}
        self.assertIn("not re-routed", B._hitl_send_hold({"room_id": "!elsewhere:example.invalid", **wire},
                                                         self.manager.store))
        self.roster, send = "unreadable", B._hitl_sender(self.manager.store)
        self.assertEqual((send({"room_id": "!room:example.invalid", **wire}), len(self.reads)), ({}, 1))
        self.assertEqual((send({"room_id": "!room:example.invalid", **wire}), len(self.reads)), ({}, 1),
                         "found held a moment ago: no second read yet")

        class Unreadable:
            def recipients(self, req_id):
                raise OSError("store unreadable")
        self.assertIsNone(B._card_recipient(Unreadable(), req.id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
