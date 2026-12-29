#!/usr/bin/env python3
"""remote-gateway-bridge: a card click on the TASK relay is applied to the HITL
store and consumed; ordinary messages, and clicks while the owner is unknown, stay on the task path."""
import contextlib
import json
import os
import sys
import tempfile
import time
import threading
import unittest
from unittest import mock
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="hitl-relay-click-"))
for p in (str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")):
    if p not in sys.path:
        sys.path.insert(0, p)
from ag2_sparrow._dirs import set_dirs  # noqa: E402

set_dirs(task_dir=TMP / "tasks", result_dir=TMP / "results", state_dir=TMP / "state")
import ag2_sparrow.remote_gateway_bridge as rgb  # noqa: E402

from hitl.manager import HitlManager, HitlStore, default_store  # noqa: E402
from hitl.schema import Action, HumanRequirement  # noqa: E402

OWNER = "@owner:ag2.space"


class TaskRelayClickTests(unittest.TestCase):
    def setUp(self):
        os.environ["SPARROW_HA_OWNER"] = OWNER
        rgb._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
        self.mgr = HitlManager(HitlStore(default_store(TMP)))
        self.req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Claude wants to run Bash: ls",
            guard=f"hook:{os.urandom(4).hex()}", device={"id": "core-1", "name": "core-1"},
            actions=[Action(id="allow", kind="allow_once", label="Allow"),
                     Action(id="deny", kind="reject_once", label="Deny")]))

    def _on_disk(self):
        """The requirement as a fresh manager reads it from the store file."""
        return HitlManager(HitlStore(default_store(TMP))).get(self.req.id)

    @contextlib.contextmanager
    def _registry(self, owner):
        """A gateway whose /v1/agents row for this agent names `owner`; yields the reads."""
        reads = []

        def req(method, path, *a, **k):
            reads.append(path)
            return {"agents": [{"id": "@me:ag2.space", "owner": owner}]}
        with mock.patch.object(rgb, "_req", req), \
                mock.patch.object(rgb, "_reenroll_identity", lambda: "@me:ag2.space"):
            yield reads

    def _task(self, **kw):
        t = {"id": f"task-{os.urandom(5).hex()}", "channel_id": "!dm:ag2.space",
             "user_id": OWNER, "source_message_id": "$click", "task": "Allow"}
        t.update(kw)
        return t

    def test_non_owner_typed_label_reply_stays_a_message(self):
        """A non-owner's typed "Deny" is a message and must reach the task path;
        a non-owner's real click is still consumed. Own card id: the store
        outlives one test and requirement_for_event returns the first match."""
        self.mgr.record_projection(self.req.id, self.req.revision, "$card-nonowner")
        t = self._task(user_id="@someone-else:ag2.space", reply_to_event="$card-nonowner", task="Deny")
        self.assertIs(rgb._handle_hitl_action(t), False)
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)
        click = self._task(user_id="@someone-else:ag2.space",
                           hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                        "action_id": "deny", "guard": self.req.guard})
        self.assertEqual(rgb._handle_hitl_action(click), "ignored")
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)

    def test_hitl_action_on_the_task_is_applied_and_consumed(self):
        t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                    "action_id": "allow", "guard": self.req.guard})
        self.assertTrue(rgb._handle_hitl_action(t))
        self.assertEqual(self.mgr.get(self.req.id).chosen_action, "allow")

    def test_task_tier_refusal_is_reported_without_applying_the_click(self):
        for tier in ("team", "guest"):
            with self.subTest(tier=tier):
                t = self._task(access_tier=tier, hitl_action={
                    "hitl_id": self.req.id, "expected_revision": self.req.revision,
                    "action_id": "allow", "guard": self.req.guard})
                out = rgb._handle_hitl_action(t)
                self.assertTrue(str(out).startswith("refused:"), out)
                self.assertIsNone(self.mgr.get(self.req.id).chosen_action)
                self.assertEqual(rgb._hitl_control_body(out), "Only the owner can answer this card.")

    def test_missing_and_owner_tier_allow_owner_clicks(self):
        missing = self._task(hitl_action={
            "hitl_id": self.req.id, "expected_revision": self.req.revision,
            "action_id": "allow", "guard": self.req.guard})
        self.assertEqual(rgb._handle_hitl_action(missing), "applied")
        self.assertEqual(self.mgr.get(self.req.id).chosen_action, "allow")

        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Approve this action",
            guard=f"hook:{os.urandom(4).hex()}",
            actions=[Action(id="allow", kind="allow_once", label="Allow")]))
        owner_tier = self._task(access_tier="owner", hitl_action={
            "hitl_id": req.id, "expected_revision": req.revision,
            "action_id": "allow", "guard": req.guard})
        self.assertEqual(rgb._handle_hitl_action(owner_tier), "applied")
        self.assertEqual(self.mgr.get(req.id).chosen_action, "allow")

    def test_local_tier_cap_refuses_a_claimed_owner_task(self):
        with patch.object(rgb, "_load_tier_map", return_value={OWNER: "team"}):
            t = self._task(access_tier="owner", hitl_action={
                "hitl_id": self.req.id, "expected_revision": self.req.revision,
                "action_id": "allow", "guard": self.req.guard})
            out = rgb._handle_hitl_action(t)
        self.assertTrue(str(out).startswith("refused:"), out)
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)

    def test_event_click_checks_the_attested_tier(self):
        handler = rgb._hitl_reply_handler(OWNER, log=lambda *_: None)
        self.assertIsNotNone(handler)
        for n, tier in enumerate(("team", "guest")):
            with self.subTest(tier=tier):
                handler.offer({
                    "type": "message.created", "event_id": f"$tiered{n}", "actor_id": OWNER,
                    "access_tier": tier,
                    "content": {"space.ag2.hitl.action": {
                        "hitl_id": self.req.id, "expected_revision": self.req.revision,
                        "action_id": "allow", "guard": self.req.guard}},
                })
                self.assertEqual(handler.last_outcome, "refused")
                self.assertIsNone(self.mgr.get(self.req.id).chosen_action)

    def test_capped_owner_typed_label_stays_a_message(self):
        self.mgr.record_projection(self.req.id, self.req.revision, "$card-capped")
        with patch.object(rgb, "_load_tier_map", return_value={OWNER: "team"}):
            out = rgb._handle_hitl_action(self._task(
                access_tier="owner", reply_to_event="$card-capped", task="Allow"))
        self.assertIs(out, False)
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)

    def test_reply_to_the_card_with_a_label_is_applied(self):
        self.mgr.record_projection(self.req.id, self.req.revision, "$card")
        self.assertTrue(rgb._handle_hitl_action(self._task(reply_to_event="$card", task="Deny")))
        self.assertEqual(self.mgr.get(self.req.id).chosen_action, "deny")

    def test_ordinary_message_stays_on_the_task_path(self):
        self.assertFalse(rgb._handle_hitl_action(self._task(task="Allow")))
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)

    def test_no_owner_anywhere_leaves_the_click_as_a_task_and_says_so(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        logs = []

        def offline(*a, **k):
            raise OSError("gateway unreachable")
        with mock.patch.object(rgb, "_req", offline), mock.patch.object(rgb, "_log", logs.append):
            t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                        "action_id": "allow", "guard": self.req.guard})
            self.assertIs(rgb._handle_hitl_action(t), False)
        self.assertIsNone(self._on_disk().chosen_action)
        self.assertTrue(any("hitl: card click ignored, owner unknown" in m for m in logs), logs)

    def test_registry_with_no_owner_row_fails_closed_too(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        logs = []
        with self._registry(""), mock.patch.object(rgb, "_log", logs.append):
            t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                        "action_id": "allow", "guard": self.req.guard})
            self.assertIs(rgb._handle_hitl_action(t), False)
        self.assertIsNone(self._on_disk().chosen_action)
        self.assertTrue(any("owner unknown" in m for m in logs), logs)

    def test_an_ordinary_reply_with_no_owner_logs_nothing(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        logs = []
        with self._registry(""), mock.patch.object(rgb, "_log", logs.append):
            self.assertIs(rgb._handle_hitl_action(self._task(reply_to_event="$not-a-card", task="hi")), False)
        self.assertFalse(any("owner unknown" in m for m in logs), logs)

    def test_unset_variable_uses_the_registry_owner(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        with self._registry(OWNER) as reads:
            t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                        "action_id": "allow", "guard": self.req.guard})
            self.assertEqual(rgb._handle_hitl_action(t), "applied")
            self.assertEqual(self._on_disk().chosen_action, "allow", "the store file records the click")
            rgb._handle_hitl_action(self._task(task="Allow"))
            rgb._handle_hitl_action(self._task(hitl_action=dict(t["hitl_action"])))
        self.assertEqual(len(reads), 1, "the registry is read once within the TTL")

    def test_unset_variable_owner_label_reply_to_the_card_is_applied(self):
        """The desktop shape: no SPARROW_HA_OWNER, and the owner answers by replying to the card."""
        os.environ.pop("SPARROW_HA_OWNER", None)
        self.mgr.record_projection(self.req.id, self.req.revision, "$card-desktop")
        with self._registry(OWNER):
            out = rgb._handle_hitl_action(self._task(access_tier="owner", reply_to_event="$card-desktop",
                                                     task="Allow"))
        self.assertEqual(out, "applied")
        self.assertEqual(self._on_disk().chosen_action, "allow")

    def test_unset_variable_non_owner_identical_reply_is_not_applied(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        self.mgr.record_projection(self.req.id, self.req.revision, "$card-desktop-other")
        with self._registry(OWNER):
            out = rgb._handle_hitl_action(self._task(user_id="@someone-else:ag2.space", access_tier="owner",
                                                     reply_to_event="$card-desktop-other", task="Allow"))
        self.assertIs(out, False, "a non-owner's typed label stays a message")
        self.assertIsNone(self._on_disk().chosen_action)

    def test_registry_owner_on_another_homeserver_is_never_the_owner(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        with self._registry("@owner:elsewhere.example"):
            click = self._task(user_id="@owner:elsewhere.example",
                               hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                            "action_id": "allow", "guard": self.req.guard})
            self.assertIs(rgb._handle_hitl_action(click), False)
        self.assertIsNone(self._on_disk().chosen_action)

    def test_event_channel_claimant_acts_on_the_owner_it_claimed_with(self):
        """A refresh between claims() and offer() must not re-judge the owner's own click."""
        os.environ.pop("SPARROW_HA_OWNER", None)
        claimant = rgb._HitlClicks(rgb._hitl_reply_handler("", log=lambda m: None), log=lambda m: None)
        e = {"type": "message.created", "event_id": "$claimed", "room_id": "!dm:ag2.space", "actor_id": OWNER,
             "content": {"space.ag2.hitl.action": {"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                                   "action_id": "allow", "guard": self.req.guard}}}
        with self._registry(OWNER):
            self.assertTrue(claimant.claims(e))
        with mock.patch.object(rgb, "_hitl_owner", lambda: ""):
            claimant.offer(e)
        self.assertEqual(self._on_disk().chosen_action, "allow")

    def test_registry_owner_does_not_let_a_non_owner_resolve(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        with self._registry(OWNER):
            click = self._task(user_id="@someone-else:ag2.space",
                               hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                            "action_id": "allow", "guard": self.req.guard})
            self.assertEqual(rgb._handle_hitl_action(click), "ignored")
        self.assertIsNone(self._on_disk().chosen_action)

    def test_explicit_variable_wins_over_the_registry(self):
        os.environ["SPARROW_HA_OWNER"] = "@configured:ag2.space"
        with self._registry(OWNER) as reads:
            t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                        "action_id": "allow", "guard": self.req.guard})
            self.assertEqual(rgb._handle_hitl_action(t), "ignored", "the registry owner is not the configured one")
            t2 = self._task(user_id="@configured:ag2.space", hitl_action=dict(t["hitl_action"]))
            self.assertEqual(rgb._handle_hitl_action(t2), "applied")
        self.assertEqual(reads, [], "an explicit owner never reads the registry")

    def test_event_channel_claimant_uses_the_registry_owner(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        claimant = rgb._HitlClicks(rgb._hitl_reply_handler("", log=lambda m: None), log=lambda m: None)

        def ev(actor):
            return {"type": "message.created", "event_id": f"$e{os.urandom(3).hex()}", "room_id": "!dm:ag2.space",
                    "actor_id": actor, "content": {"space.ag2.hitl.action": {
                        "hitl_id": self.req.id, "expected_revision": self.req.revision,
                        "action_id": "allow", "guard": self.req.guard}}}
        logs = []
        claimant._log = logs.append
        with self._registry(""), mock.patch.object(rgb, "_log", logs.append):
            self.assertFalse(claimant.claims(ev(OWNER)), "unknown owner: not claimed")
        self.assertTrue(any("owner unknown" in m for m in logs), logs)
        rgb._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
        with self._registry(OWNER):
            self.assertTrue(claimant.claims(ev("@someone-else:ag2.space")))
            claimant.offer(ev("@someone-else:ag2.space"))
            self.assertIsNone(self._on_disk().chosen_action, "a non-owner never resolves")
            e = ev(OWNER)
            self.assertTrue(claimant.claims(e))
            claimant.offer(e)
        self.assertEqual(self._on_disk().chosen_action, "allow")

    # -- owner lookup cost and freshness ------------------------------------------

    def _new_req(self):
        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Claude wants to run Bash: ls",
            guard=f"hook:{os.urandom(4).hex()}", device={"id": "core-1", "name": "core-1"},
            actions=[Action(id="allow", kind="allow_once", label="Allow"),
                     Action(id="deny", kind="reject_once", label="Deny")]))
        return req

    def _click(self, req, actor=OWNER):
        return self._task(user_id=actor, hitl_action={
            "hitl_id": req.id, "expected_revision": req.revision, "action_id": "allow", "guard": req.guard})

    @contextlib.contextmanager
    def _live_registry(self, state, now):
        """A registry whose owner (state["owner"]) or outage (state["offline"]) can change
        mid-test, read on a fake clock `now[0]`; yields the reads."""
        reads = []

        def req(method, path, *a, **k):
            reads.append(path)
            if state.get("offline"):
                raise OSError("gateway unreachable")
            return {"agents": [{"id": "@me:ag2.space", "owner": state["owner"]}]}
        with mock.patch.object(rgb, "_req", req), \
                mock.patch.object(rgb, "_reenroll_identity", lambda: "@me:ag2.space"), \
                mock.patch.object(rgb, "_hitl_owner_clock", lambda: now[0]), \
                mock.patch.object(rgb, "_log", lambda m: None):
            yield reads

    def test_an_ordinary_reply_never_reads_the_registry(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        now = [1000.0]
        with self._live_registry({"owner": ""}, now) as reads:
            for _ in range(5):
                self.assertIs(rgb._handle_hitl_action(self._task(reply_to_event="$not-a-card", task="hi")), False)
        self.assertEqual(reads, [], "only a recognised click looks the owner up")

    def test_a_failing_lookup_is_retried_only_after_the_backoff(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        now = [1000.0]
        state = {"offline": True, "owner": OWNER}
        with self._live_registry(state, now) as reads:
            for _ in range(3):
                self.assertIs(rgb._handle_hitl_action(self._click(self.req)), False)
            self.assertEqual(len(reads), 1, "a failed read is not retried on every click")
            state["offline"] = False
            now[0] += rgb.HITL_OWNER_RETRY_S + 1
            self.assertEqual(rgb._handle_hitl_action(self._click(self.req)), "applied")
            self.assertEqual(len(reads), 2)
        self.assertEqual(self._on_disk().chosen_action, "allow")

    def test_a_former_owner_loses_click_power_after_the_ttl(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        now = [1000.0]
        state = {"owner": OWNER}
        new_owner = "@new-owner:ag2.space"
        with self._live_registry(state, now) as reads:
            self.assertEqual(rgb._handle_hitl_action(self._click(self.req)), "applied")
            state["owner"] = new_owner  # the agent is re-linked
            now[0] += rgb.HITL_OWNER_TTL_S - 1
            within = self._new_req()
            self.assertEqual(rgb._handle_hitl_action(self._click(within)), "applied", "cached inside the TTL")
            now[0] += 2
            after = self._new_req()
            self.assertEqual(rgb._handle_hitl_action(self._click(after)), "ignored", "old owner refused after the TTL")
            self.assertIsNone(self.mgr.get(after.id).chosen_action)
            self.assertEqual(rgb._handle_hitl_action(self._click(after, actor=new_owner)), "applied")
        self.assertEqual(len(reads), 2)

    def test_a_failed_refresh_after_the_ttl_fails_closed(self):
        os.environ.pop("SPARROW_HA_OWNER", None)
        now = [1000.0]
        state = {"owner": OWNER}
        with self._live_registry(state, now):
            self.assertEqual(rgb._handle_hitl_action(self._click(self.req)), "applied")
            state["offline"] = True
            now[0] += rgb.HITL_OWNER_TTL_S + 1
            later = self._new_req()
            self.assertIs(rgb._handle_hitl_action(self._click(later)), False, "an expired owner is not reused")
        self.assertIsNone(self.mgr.get(later.id).chosen_action)

    def test_a_concurrent_refresh_never_lets_a_delayed_read_clobber_a_fresher_one(self):
        """Two callers refresh past the TTL at the same time: a registry read that
        started first but answers last must not re-authorize a former owner over
        one a faster, later-started read already committed."""
        os.environ.pop("SPARROW_HA_OWNER", None)
        OLD, NEW = OWNER, "@new-owner:ag2.space"
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def req(method, path, *a, **k):
            idx = len(calls)
            calls.append(idx)
            if idx == 0:
                entered.set()
                self.assertTrue(release.wait(timeout=5), "test setup: never released")
                return {"agents": [{"id": "@me:ag2.space", "owner": OLD}]}
            return {"agents": [{"id": "@me:ag2.space", "owner": NEW}]}

        results = {}
        b_done = threading.Event()

        def call_a():
            results["a"] = rgb._hitl_owner()

        def call_b():
            results["b"] = rgb._hitl_owner()
            b_done.set()

        with mock.patch.object(rgb, "_req", req), \
                mock.patch.object(rgb, "_reenroll_identity", lambda: "@me:ag2.space"), \
                mock.patch.object(rgb, "_log", lambda m: None):
            ta = threading.Thread(target=call_a)
            ta.start()
            self.assertTrue(entered.wait(timeout=5), "the first read never started")
            tb = threading.Thread(target=call_b)
            tb.start()
            self.assertFalse(b_done.wait(timeout=0.3),
                              "a second refresh completed while the first was still in flight")
            release.set()
            ta.join(timeout=5)
            tb.join(timeout=5)

        self.assertEqual(len(calls), 1, "only one registry read happens across the race window")
        self.assertEqual(results["a"], OLD)
        self.assertEqual(results["b"], OLD, "the second caller reuses the first's fresh result, not a stale re-read")
        self.assertEqual(rgb._HITL_OWNER["mxid"], OLD)

        # The cache this produced is genuinely fresh: a click from NEW alone must not
        # resolve until a real re-read happens (it was never the committed owner).
        click = self._click(self._new_req(), actor=NEW)
        self.assertEqual(rgb._handle_hitl_action(click), "ignored")

    def test_registry_owner_never_matches_a_row_keyed_by_the_same_empty_string(self):
        """A missing local identity (_reenroll_identity() == "") must not match a
        malformed registry row whose own id also reads as ""."""
        reads = []

        def req(method, path, *a, **k):
            reads.append(path)
            return {"agents": [{"id": "", "owner": "@other:ag2.space"}]}

        with mock.patch.object(rgb, "_req", req), mock.patch.object(rgb, "_reenroll_identity", lambda: ""):
            self.assertEqual(rgb._registry_owner(), ("", ""))
        self.assertEqual(reads, [], "no local identity to match: never even asks the registry")

    def test_no_hitl_store_on_this_host_leaves_the_click_a_task(self):
        with mock.patch.object(rgb, "_hitl_reply_handler", lambda *a, **k: None):
            self.assertIs(rgb._handle_hitl_action(self._click(self.req)), False)
        real = rgb._hitl_reply_handler
        with mock.patch.object(rgb, "_hitl_reply_handler",
                               side_effect=[real("", log=lambda m: None), None]):
            self.assertIs(rgb._handle_hitl_action(self._click(self.req)), False,
                          "the store went away after the click was recognised")
        self.assertIsNone(self._on_disk().chosen_action)


    def test_redelivered_click_is_consumed_without_a_second_apply(self):
        t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                    "action_id": "allow", "guard": self.req.guard})
        self.assertTrue(rgb._handle_hitl_action(t))
        rgb._queue_review_control_result(t)  # what the poll loop does after a consume
        rev = self.mgr.get(self.req.id).revision
        self.assertTrue(rgb._handle_hitl_action(t))
        self.assertEqual(self.mgr.get(self.req.id).revision, rev)

    def test_redelivered_label_reply_is_consumed_while_its_control_result_waits(self):
        """The fallback form carries no hitl_action. While the [no-send] control
        result is still queued (results plane down), a redelivery must be held
        as consumed, not fall through to _write_task as the owner's chat."""
        self.mgr.record_projection(self.req.id, self.req.revision, "$card-redeliver")
        t = self._task(reply_to_event="$card-redeliver", task="Deny")
        self.assertTrue(rgb._handle_hitl_action(t))
        rgb._queue_review_control_result(t)  # POST /v1/results has not succeeded yet
        rev = self.mgr.get(self.req.id).revision
        out = rgb._handle_hitl_action(t)
        self.assertTrue(out, out)
        self.assertFalse(str(out).startswith("rejected:"), out)
        self.assertEqual(self.mgr.get(self.req.id).revision, rev)
        self.assertEqual(self.mgr.get(self.req.id).chosen_action, "deny")


    def test_stale_click_is_consumed_and_the_owner_is_told(self):
        stale = {"hitl_id": self.req.id, "expected_revision": self.req.revision + 5,
                 "action_id": "allow", "guard": self.req.guard}
        t = self._task(hitl_action=stale)
        out = rgb._handle_hitl_action(t)
        self.assertTrue(str(out).startswith("rejected:"), out)
        self.assertIsNone(self.mgr.get(self.req.id).chosen_action)
        body = "That click did not apply" if str(out).startswith("rejected:") else "[no-send]"
        rgb._queue_review_control_result(t, body=body)
        rec = json.loads(rgb._control_result_path(t["id"]).read_text())
        self.assertIn("did not apply", rec["body"])

    def test_a_click_on_a_turn_requesting_card_is_applied_and_stays_a_task(self):
        """turn_on_action: the store records the click, and the same relay task goes on to the core
        (False = ordinary message) so the executor runs in the turn that follows, not later."""
        req = self.mgr.create(HumanRequirement(
            kind="choice", runtime="report-feedback", message="file the report?",
            guard=f"fb_{os.urandom(5).hex()}", device={"id": f"rf-{os.urandom(2).hex()}"},
            actions=[Action(id="file", kind="confirmation", label="File this bug report")],
            turn_on_action=True))
        t = self._task(hitl_action={"hitl_id": req.id, "expected_revision": req.revision,
                                    "action_id": "file", "guard": req.guard}, task="File this bug report")
        self.assertIs(rgb._handle_hitl_action(t), False, "not consumed: the core takes a turn on it")
        self.assertEqual(t.get("hitl_click"), "true", "the forwarded task says it is a recorded click")
        self.assertIn("hitl_click", rgb._TASK_FIELDS)
        self.assertLess(rgb._TASK_FIELDS.index("hitl_click"), rgb._TASK_FIELDS.index("task"), "a header below task: is body")
        after = self.mgr.get(req.id)
        self.assertEqual((after.status, after.chosen_action), ("in_progress", "file"))
        # Crash seam: applied, then died before _write_task; the redelivered task must pass
        # through again (idempotent write), not be rejected as stale — or the turn is lost.
        again = rgb._handle_hitl_action(t)
        self.assertIs(again, False, "the same click re-offered still owes its turn")
        self.assertEqual(t.get("hitl_click"), "true")
        same = self.mgr.get(req.id)
        self.assertEqual((same.status, same.chosen_action, same.revision), (after.status, after.chosen_action, after.revision), "store unchanged")
        # a DIFFERENT click on the now-answered card is stale as before
        other = self._task(hitl_action={"hitl_id": req.id, "expected_revision": req.revision,
                                        "action_id": "file", "guard": req.guard}, task="File this bug report", id="task-other")
        other["hitl_action"]["expected_revision"] = req.revision  # the pre-click revision, as a stale client would send
        other["hitl_action"]["action_id"] = "file"
        stale = dict(other); stale["hitl_action"] = dict(other["hitl_action"], action_id="skip")
        self.assertTrue(str(rgb._handle_hitl_action(stale)).startswith("rejected:"))

    def _asked_by(self, asker, answer=None):
        subject = {"ask_id": "a"} if asker is None else {"ask_id": "a", "asker": asker}
        req = self.mgr.create(HumanRequirement(
            kind="choice", runtime="pending-questions", message="ship it?", guard=f"ask-{os.urandom(5).hex()}",
            device={"id": f"pq-{os.urandom(2).hex()}"}, subject=subject, turn_on_action=True,
            actions=[Action(id="approve", kind="confirmation", label="Approve")]))
        return self._task(task="Approve", source_message_id=f"$tap-{os.urandom(4).hex()}", hitl_action={
            "hitl_id": req.id, "expected_revision": req.revision, "action_id": "approve", "guard": req.guard,
            **({} if answer is None else {"answer": answer})})

    def test_a_click_is_addressed_to_the_session_that_sent_the_card(self):
        t = self._asked_by("w1")
        for pass_ in ("applied", "redelivered"):
            t.pop("requested_worker", None)
            with self.subTest(pass_):
                self.assertIs(rgb._handle_hitl_action(t), False)
                self.assertEqual(t.get("requested_worker"), "w1")
        for asker in (None, 7):
            t = self._asked_by(asker)
            self.assertIs(rgb._handle_hitl_action(t), False)
            self.assertNotIn("requested_worker", t, "no recorded sender: routed as before")

    def _router(self, roster):
        """The worker pool's router, reading `roster` (None: no roster file)."""
        scripts = str(REPO / "skills" / "worker-pool" / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import pool_route_handler as prh
        path = TMP / "state" / "roster.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        if roster is not None:
            path.write_text(json.dumps(roster))
        self.addCleanup(path.unlink, missing_ok=True)
        return prh

    ROSTER = {"workers": {"w1": {"state": "live"}, "w2": {"state": "live"}, "w3": {"state": "retired"}},
              "bindings": {"!dm:ag2.space": "w2"}}

    def _served(self, tap, prh):
        """One relay task through the bridge's own intake: (its one task file's text, router's decision)."""
        self.assertTrue(rgb._take_served_task(tap, set(), []), "queued as a task")
        [path] = (TMP / "tasks").glob(f"*{tap['id']}*.txt")
        return path.read_text(), prh.classify(TMP, prh.read_task(str(path)))[:2]

    TYPED = "but only after noon"

    def test_a_tap_with_words_is_one_task_with_the_click_the_words_and_the_asker(self):
        prh = self._router(self.ROSTER)
        for how, tap in (("sent apart", self._asked_by("w1", self.TYPED)),
                         ("already in the text", {**self._asked_by("w1", self.TYPED),
                                                  "task": f"Approve: {self.TYPED}"})):
            with self.subTest(how):
                served = json.loads(json.dumps(tap))
                text, routed = self._served(tap, prh)
                headers, body = text.split("\ntask: ", 1)
                self.assertEqual(body.split("\n", 1)[0].count(self.TYPED), 1, body)
                self.assertTrue(body.startswith(f"Approve: {self.TYPED}"), body)
                self.assertIn("hitl_click: true", headers)
                self.assertIn("requested_worker: w1", headers)
                self.assertEqual(routed, (0, ["w1"]))
                rgb._take_served_task(served, set(), [])
                self.assertEqual([f.read_text() for f in (TMP / "tasks").glob(f"*{tap['id']}*.txt")], [text],
                                 "served again: still the one task")

    def test_a_tap_without_words_is_one_task_for_its_asker_with_the_text_unchanged(self):
        prh = self._router(self.ROSTER)
        for answer in (None, "", "  ", ["Approve"], "approve"):
            with self.subTest(answer=answer):
                text, routed = self._served(self._asked_by("w1", answer), prh)
                headers, body = text.split("\ntask: ", 1)
                self.assertEqual(body.split("\n", 1)[0], "Approve")
                self.assertIn("hitl_click: true", headers)
                self.assertEqual(routed, (0, ["w1"]))

    def test_words_on_a_card_whose_worker_is_gone_reach_the_core(self):
        for label, asker, roster in (("retired", "w3", self.ROSTER), ("unknown", "w9", self.ROSTER),
                                     ("no roster", "w1", None)):
            with self.subTest(label):
                prh = self._router(roster)
                text, (code, _targets) = self._served(self._asked_by(asker, self.TYPED), prh)
                self.assertEqual(code, prh.DECLINE, "left to the core")
                self.assertIn(f"task: Approve: {self.TYPED}", text)
                self.assertIn("hitl_click: true", text.split("\ntask: ", 1)[0])

    def test_words_on_a_card_withdrawn_with_its_worker_still_reach_the_core(self):
        prh = self._router(self.ROSTER)
        tap = self._asked_by("w3", self.TYPED)
        self.mgr.cancel(tap["hitl_action"]["hitl_id"])
        self.mgr.store.archive(tap["hitl_action"]["hitl_id"])
        text, (code, _targets) = self._served(tap, prh)
        headers, body = text.split("\ntask: ", 1)
        self.assertEqual(code, prh.DECLINE)
        self.assertTrue(body.startswith(self.TYPED), body)
        self.assertIn("this tap did nothing more", body)
        self.assertNotIn("hitl_click", headers, "a message to act on, not a recorded click")

    def test_a_refused_tap_gives_its_words_to_no_other_room_and_no_one_but_the_owner(self):
        for kw, outcome in (({"channel_id": "!elsewhere:ag2.space"}, "rejected:"),
                            ({"access_tier": "team"}, "refused:"),
                            ({"user_id": "@someone-else:ag2.space"}, "ignored")):
            with self.subTest(**kw):
                tap = self._asked_by("w1", self.TYPED)
                req = self.mgr.get(tap["hitl_action"]["hitl_id"])
                req.room = "!dm:ag2.space"
                self.mgr.store.save(req)
                tap.update(kw)
                self.assertTrue(str(rgb._handle_hitl_action(tap)).startswith(outcome))
                self.assertEqual((tap["task"], "requested_worker" in tap), ("Approve", False))

    def test_the_task_router_delivers_the_click_to_its_asker_or_the_core(self):
        prh = self._router(self.ROSTER)
        for asker, expected in (("w1", (0, ["w1"])), ("core", (prh.DECLINE, ["core"])),
                                ("w3", (prh.DECLINE, ["w3"])), (None, (0, ["w2"]))):
            with self.subTest(asker=asker):
                t = self._asked_by(asker)
                self.assertIs(rgb._handle_hitl_action(t), False)
                tid, _durable = rgb._write_task(t)
                routed = prh.read_task(str(TMP / "tasks" / f"{tid}.txt"))
                self.assertEqual(prh.classify(TMP, routed)[:2], expected)

    # -- words typed with a tap on a session's card --------------------------------

    SEAT_SESSION = "sutando-worker-ab12cd34"
    WORDS = "switch to opus 5.6"

    def _session_card(self, seat="worker Mira (ab12cd34)"):
        session = self.SEAT_SESSION if seat else "sutando-core"
        subject = {"session": session, "source": "tui", "recovery": True, "episode": "usage-limit"}
        req = self.mgr.create(HumanRequirement(
            kind="core-blocked", runtime="claude", message="At its usage limit.", title="usage limit",
            guard=f"usage-limit:{os.urandom(4).hex()}", device={"id": f"{session}-{os.urandom(3).hex()}"},
            actions=[Action(id="refresh_options", kind="recovery", label="Refresh options")],
            subject={**subject, "seat": seat} if seat else subject))
        self.mgr.record_projection(req.id, req.revision, f"$card-{req.id}", {"room_id": "!dm:ag2.space"})
        return req

    def _tap(self, req, answer=WORDS, revision=None, **kw):
        action = {"hitl_id": req.id, "expected_revision": revision or req.revision,
                  "action_id": "refresh_options", "guard": req.guard}
        if answer is not None:
            action["answer"] = answer
        return self._task(hitl_action=action, task="Refresh options",
                          source_message_id=f"$tap-{os.urandom(4).hex()}", **kw)

    def _handed_off(self, req):
        return (TMP / "state" / "recovery" / "actions" / f"{req.id}.json").exists()

    def test_words_typed_with_a_tap_reach_the_core_once_as_the_owners_message(self):
        req = self._session_card()
        tap = self._tap(req)
        served = json.loads(json.dumps(tap))
        acks = []
        self.assertTrue(rgb._take_served_task(tap, set(), acks), "queued as a task, not consumed")
        self.assertTrue(self._handed_off(req), "the button's own action still goes to its monitor")
        self.assertFalse(rgb._control_result_path(served["id"]).exists(), "the message is not closed unanswered")
        files = list((TMP / "tasks").glob(f"*{served['id']}*.txt"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text()
        headers, body = text.split("\ntask: ", 1)
        self.assertTrue(body.startswith(self.WORDS), body)
        for part in ("Refresh options", "worker Mira (ab12cd34)", self.SEAT_SESSION, req.id):
            self.assertIn(part, body.split("\n", 1)[0])
        self.assertIn("requested_worker: core", headers, "never the stopped worker a room may be bound to")
        self.assertNotIn("hitl_click", headers, "a message to act on, not a recorded click")
        # The monitor answered the tap and the card asks again; the relay then serves the same tap.
        (TMP / "state" / "recovery" / "actions" / f"{req.id}.json").unlink()
        self.mgr.reopen(req.id)
        before = self.mgr.get(req.id).revision
        rgb._take_served_task(served, set(), [])
        self.assertEqual([f.read_text() for f in (TMP / "tasks").glob(f"*{tap['id']}*.txt")], [text])
        self.assertEqual((self.mgr.get(req.id).revision, self._handed_off(req)), (before, False), "nothing ran again")

    def test_words_typed_with_a_yes_reach_the_core_and_the_card_stays_open(self):
        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Do you want to proceed?", title="Agent needs your confirmation",
            guard=f"tui:{os.urandom(4).hex()}", device={"id": f"{self.SEAT_SESSION}-{os.urandom(3).hex()}"},
            actions=[Action(id="deny", kind="reject_once", label="No"), Action(id="allow", kind="allow_once", label="Yes")],
            subject={"session": self.SEAT_SESSION, "source": "tui", "option_for_action": {"deny": 1, "allow": 0}}))
        self.mgr.record_projection(req.id, req.revision, f"$card-{req.id}", {"room_id": "!dm:ag2.space"})
        tap = self._task(task="Yes", source_message_id="$held", hitl_action={
            "hitl_id": req.id, "expected_revision": req.revision, "action_id": "allow", "guard": req.guard,
            "answer": "if safe, and only if " + "it stays in the copy and " * 150 + "THE LAST WORD"})
        self.assertTrue(rgb._take_served_task(tap, set(), []), "queued as a task, not consumed")
        text = next((TMP / "tasks").glob(f"*{tap['id']}*.txt")).read_text()
        self.assertIn("\ntask: if safe, and only if it stays", text)
        self.assertIn("THE LAST WORD [", text, "the whole condition, however long")
        self.assertIn("was not pressed", text)
        self.assertIn("requested_worker: core", text)
        held = self.mgr.get(req.id)
        self.assertEqual(held.status, "pending")
        again = self._task(task="Yes", source_message_id="$again", hitl_action={
            "hitl_id": req.id, "expected_revision": held.revision, "action_id": "allow", "guard": req.guard})
        self.assertEqual(rgb._hitl_control_body(rgb._handle_hitl_action(again)),
                         "Still checking your words. “No” is open.", "the owner reads why, not that the card had moved")
        self.assertEqual(self.mgr.get(req.id).status, "pending")

    def test_a_typed_yes_is_refused_until_the_finding_is_in_the_room(self):
        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Do you want to proceed?", title="Agent needs your confirmation",
            guard=f"tui:{os.urandom(4).hex()}", device={"id": f"{self.SEAT_SESSION}-{os.urandom(3).hex()}"},
            actions=[Action(id="deny", kind="reject_once", label="No"), Action(id="allow", kind="allow_once", label="Yes")],
            subject={"session": self.SEAT_SESSION, "source": "tui", "option_for_action": {"deny": 1, "allow": 0}}))
        card = f"$card-{req.id}"

        def draw():
            self.mgr.record_projection(req.id, self.mgr.get(req.id).revision, card, {"room_id": "!dm:ag2.space"})

        def typed(text, at):
            return rgb._handle_hitl_action(self._task(
                reply_to_event=card, task=text, source_message_id=f"${os.urandom(4).hex()}",
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))))
        draw()
        self.assertIs(typed("Yes: if safe", time.time()), False, "a message for the agent, not a click")
        code = self.mgr.get(req.id).subject["held"]["code"]
        self.assertIsNotNone(self.mgr.note_held(req.id, "It deletes your work.", code))
        said = "The card changed after you wrote. Read what it says now, then press or type “Yes” again."
        self.assertEqual(rgb._hitl_control_body(typed("Yes", time.time() + 60)), said, "stored, not in the room yet")
        draw()
        self.assertEqual(rgb._hitl_control_body(typed("Yes", time.time() - 60)), said, "written before it was there")
        self.assertIsNone(self.mgr.get(req.id).chosen_action)
        self.assertEqual(typed("Yes", time.time() + 5), "applied")

    def test_twelve_long_sets_of_words_are_in_the_task_file_whole(self):
        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Do you want to proceed?", title="Agent needs your confirmation",
            guard=f"tui:{os.urandom(4).hex()}", device={"id": f"{self.SEAT_SESSION}-{os.urandom(3).hex()}"},
            actions=[Action(id="deny", kind="reject_once", label="No"), Action(id="allow", kind="allow_once", label="Yes")],
            subject={"session": self.SEAT_SESSION, "source": "tui", "option_for_action": {"deny": 1, "allow": 0}}))
        self.mgr.record_projection(req.id, req.revision, f"$card-{req.id}", {"room_id": "!dm:ag2.space"})
        sets = [f"set {n}: “é” " + "only  if it stays; " * 110 for n in range(1, 13)]
        sets = [s[:1990] + f"end {n:02d}" for n, s in enumerate(sets, 1)]
        for n, words in enumerate(sets):
            now = self.mgr.get(req.id)
            tap = self._task(task="Yes", source_message_id=f"$set{n}", hitl_action={
                "hitl_id": req.id, "expected_revision": now.revision, "action_id": "allow", "guard": req.guard,
                "answer": words})
            self.assertTrue(rgb._take_served_task(tap, set(), []))
        data = next((TMP / "tasks").glob(f"*{tap['id']}*.txt")).read_bytes()
        whole = " ".join(f"{n} of 12: “{w}”" for n, w in enumerate(sets, 1))
        self.assertIn(b"one card. " + whole.encode() + b" [The owner typed set 12 of 12", data)
        code = self.mgr.get(req.id).subject["held"]["code"]
        self.assertIn(f"Code for the finding: {code}\n".encode(), data + b"\n")

    def _yes_card(self):
        req = self.mgr.create(HumanRequirement(
            kind="permission", runtime="claude", message="Do you want to proceed?", title="Agent needs your confirmation",
            guard=f"tui:{os.urandom(4).hex()}", device={"id": f"{self.SEAT_SESSION}-{os.urandom(3).hex()}"},
            actions=[Action(id="deny", kind="reject_once", label="No"), Action(id="allow", kind="allow_once", label="Yes"),
                     Action(id="open_terminal", kind="open_terminal", label="Open terminal")],
            subject={"session": self.SEAT_SESSION, "source": "tui", "option_for_action": {"deny": 1, "allow": 0}}))
        self.mgr.record_projection(req.id, req.revision, f"$card-{req.id}", {"room_id": "!dm:ag2.space"})
        return req

    def _press(self, req, action="allow", revision=None, **kw):
        tap = self._task(task="Yes", source_message_id=f"$tap-{os.urandom(4).hex()}", hitl_action={
            "hitl_id": req.id, "expected_revision": revision or self.mgr.get(req.id).revision,
            "action_id": action, "guard": req.guard, **kw})
        return rgb._handle_hitl_action(tap)

    def _packaged(self):
        """The packaged copy's own manager on the same store, and what a card says through it."""
        from ag2_sparrow.hitl.manager import HitlManager as Manager, HitlStore as Store
        from ag2_sparrow.hitl.projector import fallback_body
        mgr = Manager(Store(default_store(TMP)))

        def stands(req):
            shown, sent = mgr.get(req.id).to_wire()["message"], fallback_body(mgr.get(req.id))
            self.assertIn(shown, sent, "the card and its text fallback say the same")
            return sent
        return mgr, stands

    def test_a_card_whose_yes_came_with_words_says_where_it_stands_at_each_stage(self):
        req, mgr, stands = self._yes_card(), *self._packaged()
        self.assertIs(self._press(req, answer="if safe"), False, "a message for an agent, not a click")
        self.assertIn("Your words are being checked first, and the answer will appear here. “No” is open.", stands(req))
        mgr.note_held(req.id, late=True)
        self.assertIn("Nobody checked your words. Nothing was run.", stands(req))
        self.assertEqual([a.label for a in mgr.get(req.id).actions], ["No", "Run it without the check", "Open terminal"])
        code = mgr.get(req.id).subject["held"]["code"]
        self.assertIsNotNone(mgr.note_held(req.id, "It is safe.", code))
        self.assertIn("What I found: It is safe.\n\nTo run it, press “Yes” without typing anything.", stands(req))
        self.assertEqual(self._press(req), "applied")
        self.assertNotIn("Not run yet", stands(req))

    def test_a_card_whose_yes_came_with_words_says_how_it_closed(self):
        mgr, stands = self._packaged()
        closed, opened, taken = self._yes_card(), self._yes_card(), self._yes_card()
        self._press(closed, answer="if safe")
        mgr.expire(closed.id)
        self.assertIn("Closed without a second “Yes”.", stands(closed))
        self._press(opened, answer="if safe")
        self.assertEqual(self._press(opened, "open_terminal"), "applied")
        self.assertIn("the check of your words was dropped on this card. No “Yes” was sent from here.", stands(opened))
        before = mgr.get(taken.id).revision
        self.assertEqual(self._press(taken), "applied")
        self._press(taken, revision=before, answer="if safe")
        self.assertIn("Your words came too late: “Yes” had already been taken.", stands(taken))

    def test_the_packaged_copy_refuses_words_and_notes_for_a_card_that_is_gone_or_a_finding_with_an_old_code(self):
        from ag2_sparrow.hitl.schema import ActionReply, MalformedActionError
        mgr, stands = self._packaged()
        gone = ActionReply(hitl_id="hitl_000000000000", expected_revision=1, action_id="allow", guard="g")
        with self.assertRaises(MalformedActionError):
            mgr.hold_action(gone, lambda req: self.fail("nothing to change"))
        self.assertIsNone(mgr.note_held(gone.hitl_id, late=True))
        self.assertIsNone(mgr.note_words_after(gone.hitl_id))
        req = self._yes_card()
        self._press(req, answer="if safe")
        before = stands(req)
        self.assertIsNone(mgr.note_held(req.id, "It is safe.", "old"))
        self.assertEqual(stands(req), before)
        card = mgr.get(req.id)
        card.transition("in_progress")
        self.assertNotIn("being checked", card.to_wire()["message"])

    def test_words_survive_a_stop_between_the_tap_and_its_task(self):
        """A typed `<label>: <words>` reply names no revision, so a second serve would press the button again."""
        req = self._session_card()
        typed = self._task(reply_to_event=f"$card-{req.id}", task=f"Refresh options: {self.WORDS}",
                           source_message_id="$typed-once")
        first, again = dict(typed), dict(typed)
        self.assertIs(rgb._handle_hitl_action(first), False)
        (TMP / "state" / "recovery" / "actions" / f"{req.id}.json").unlink()
        self.mgr.reopen(req.id)
        self.assertIs(rgb._handle_hitl_action(again), False)
        self.assertEqual(again["task"], first["task"])
        self.assertFalse(self._handed_off(req), "the button is not pressed a second time")
        self.assertEqual(self.mgr.get(req.id).status, "pending")

    def test_words_arrive_even_when_the_button_could_not_be_handed_over(self):
        from ag2_sparrow.hitl import recovery
        tap = self._tap(self._session_card())
        with mock.patch.object(recovery, "write_action", side_effect=OSError("disk full")):
            self.assertIs(rgb._handle_hitl_action(tap), False)
        self.assertTrue(tap["task"].startswith(self.WORDS), tap["task"])

    def test_words_on_the_cores_own_card_wait_in_its_queue(self):
        req = self._session_card(seat=None)
        tap = self._tap(req)
        self.assertIs(rgb._handle_hitl_action(tap), False)
        self.assertIn("about the core, tmux session sutando-core", tap["task"])
        self.assertEqual(tap["requested_worker"], "core")

    def test_words_on_a_card_that_moved_on_still_arrive_and_say_the_button_did_nothing(self):
        req = self._session_card()
        tap = self._tap(req, revision=req.revision + 5)
        self.assertIs(rgb._handle_hitl_action(tap), False)
        self.assertTrue(tap["task"].startswith(self.WORDS))
        self.assertIn("that button did nothing", tap["task"])
        self.assertFalse(self._handed_off(req))

    def test_a_tap_with_no_words_is_consumed_as_before(self):
        for answer in (None, "", "   ", ["a label"], "Refresh options", "refresh_options"):
            with self.subTest(answer=answer):
                req = self._session_card()
                tap = self._tap(req, answer=answer)
                self.assertEqual(rgb._handle_hitl_action(tap), "applied")
                self.assertEqual((tap["task"], "requested_worker" in tap), ("Refresh options", False))

    def test_words_give_no_one_but_the_owner_anything(self):
        req = self._session_card()
        for kw, outcome in (({"user_id": "@someone-else:ag2.space"}, "ignored"),
                            ({"access_tier": "team"}, "refused:"),
                            ({"channel_id": "!elsewhere:ag2.space"}, "rejected:")):
            with self.subTest(**kw):
                tap = self._tap(req, **kw)
                self.assertTrue(str(rgb._handle_hitl_action(tap)).startswith(outcome))
                self.assertEqual((tap["task"], "requested_worker" in tap), ("Refresh options", False))
                self.assertFalse(self._handed_off(req))

    def test_a_note_on_a_card_that_is_not_about_a_session_stays_with_the_card(self):
        tap = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                      "action_id": "allow", "guard": self.req.guard, "answer": "only this once"})
        self.assertEqual(rgb._handle_hitl_action(tap), "applied")
        self.assertEqual(self.mgr.get(self.req.id).answer, "only this once")

    def test_applied_click_closes_silently(self):
        t = self._task(hitl_action={"hitl_id": self.req.id, "expected_revision": self.req.revision,
                                    "action_id": "allow", "guard": self.req.guard})
        self.assertEqual(rgb._handle_hitl_action(t), "applied")
        rgb._queue_review_control_result(t)
        self.assertEqual(json.loads(rgb._control_result_path(t["id"]).read_text())["body"], "[no-send]")


class _NoThread:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass


class EventChannelWiringTests(unittest.TestCase):
    """_maybe_start_event_channel: which claimants sit ahead of taskify, and when cards are posted."""

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in
                     ("SPARROW_EVENTS", "SPARROW_HA_OWNER", "SPARROW_HA_ROOM", "SPARROW_OBSERVE_REACT")}
        os.environ["SPARROW_EVENTS"] = "1"
        os.environ.pop("SPARROW_OBSERVE_REACT", None)
        rgb._STATE.mkdir(parents=True, exist_ok=True)  # the event inbox db lives there

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        rgb._EVENT_CHANNEL = None

    def _wire(self):
        from ag2_sparrow import event_consumer, human_action
        grabbed, posters = {}, []

        class Consumer:
            def __init__(self, inbox, handler, **kw):
                grabbed["handler"] = handler

        class Poster:
            def __init__(self, store, post, room, **kw):
                posters.append(room)
        with mock.patch("threading.Thread", _NoThread), \
                mock.patch.object(event_consumer, "EventConsumer", Consumer), \
                mock.patch.object(human_action, "CardPoster", Poster), \
                mock.patch.object(rgb, "_log", lambda m: None):
            rgb._maybe_start_event_channel()
        return grabbed["handler"], posters

    def _chain(self, handler):
        from ag2_sparrow.human_action import HandlerChain
        self.assertIsInstance(handler, HandlerChain)
        return handler._handlers

    def test_set_owner_and_room_wires_decisions_then_hitl_then_taskify_and_posts_cards(self):
        from ag2_sparrow.event_consumer import TaskifyHandler
        from ag2_sparrow.human_action import DecisionHandler
        from ag2_sparrow.outcome_reactions import OutcomeReactionHandler
        os.environ["SPARROW_HA_OWNER"] = OWNER
        os.environ["SPARROW_HA_ROOM"] = "!cards:ag2.space"
        handler, posters = self._wire()
        chain = self._chain(handler)
        self.assertEqual([type(h) for h in chain],
                         [DecisionHandler, rgb._ClaudeLocalClicks, rgb._HitlClicks, OutcomeReactionHandler,
                          TaskifyHandler])
        self.assertEqual(chain[0]._owner, OWNER, "decisions are judged against the configured owner")
        self.assertEqual(chain[1].owner, OWNER, "claude-local clicks keep the configured owner")
        self.assertEqual(rgb._hitl_owner(), OWNER, "the HITL claimant resolves the same owner")
        self.assertEqual(posters, ["!cards:ag2.space"])

    def test_real_bridge_chain_routes_cards_hitl_and_outcomes_without_tasks(self):
        from ag2_sparrow import correlation_log, event_consumer, event_inbox, human_action
        os.environ["SPARROW_HA_OWNER"] = OWNER
        os.environ.pop("SPARROW_HA_ROOM", None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, tasks = root / "state", root / "tasks"
            state.mkdir()
            tasks.mkdir()
            store = human_action.ActionStore(str(state / "human-actions"))
            Path(store.dir).mkdir()
            store.update({"action_id": "ha_wiring", "status": "pending",
                          "card_event_id": "$approval", "questions": [
                              {"question": "Proceed?", "options": [{"label": "Yes"}]}]})
            mgr = HitlManager(HitlStore(default_store(root)))
            req = mgr.create(HumanRequirement(
                kind="permission", runtime="claude", message="Run fixture",
                guard="hook:wiring", device={"id": "fixture", "name": "fixture"},
                actions=[Action(id="allow", kind="allow_once", label="Allow")]))
            def reaction(eid, target, key):
                return {"type": "reaction.added", "event_id": eid, "room_id": "!fixture:s.space",
                        "actor_id": OWNER, "reactor_id": OWNER, "reactor_relation": "owner",
                        "target_event_id": target, "key": key, "ts": 1,
                        "task_id": "task-1234567890abcdef12",
                        "content": {"m.relates_to": {"event_id": target, "key": key}}}
            card = reaction("$card-click", "$approval", "1️⃣")
            click = reaction("$hitl-click", "$hitl", "👍")
            click["type"] = "message.created"
            click["content"]["space.ag2.hitl.action"] = {
                "hitl_id": req.id, "expected_revision": req.revision,
                "action_id": "allow", "guard": req.guard}
            own = reaction("$own-reaction", "$agent-reply", "❤️")
            with mock.patch.object(rgb, "_STATE", state), mock.patch.object(rgb, "TASKS_DIR", tasks), \
                    mock.patch.object(rgb, "_req", side_effect=AssertionError("unexpected network")):
                handler, _ = self._wire()
                inbox = event_inbox.EventInbox(str(state / "fixture-inbox.db"))
                for cursor, ev in enumerate((card, click, own), 1):
                    ev["cursor"] = cursor
                    self.assertTrue(inbox.insert(ev))
                result = event_consumer.EventConsumer(inbox, handler).drain()
            self.assertEqual(result["consumed"], 3)
            self.assertEqual(inbox.unconsumed(), [])
            self.assertEqual(store.get("ha_wiring")["decision"]["answers"], {"Proceed?": "Yes"})
            self.assertEqual(mgr.get(req.id).chosen_action, "allow")
            signals = correlation_log.read("outcome_signal", path=state / "correlation.jsonl")
            self.assertEqual([s["source_event_id"] for s in signals], ["$own-reaction"])
            self.assertEqual(signals[0]["task_id"], own["task_id"])
            self.assertEqual(list(tasks.iterdir()), [])

    def test_set_owner_without_a_room_posts_no_cards(self):
        from ag2_sparrow.human_action import DecisionHandler
        os.environ["SPARROW_HA_OWNER"] = OWNER
        os.environ.pop("SPARROW_HA_ROOM", None)
        handler, posters = self._wire()
        self.assertIsInstance(self._chain(handler)[0], DecisionHandler)
        self.assertEqual(posters, [])

    def test_unset_owner_wires_only_the_hitl_claimants(self):
        from ag2_sparrow.outcome_reactions import OutcomeReactionHandler
        from ag2_sparrow.event_consumer import TaskifyHandler
        os.environ.pop("SPARROW_HA_OWNER", None)
        os.environ["SPARROW_HA_ROOM"] = "!cards:ag2.space"
        handler, posters = self._wire()
        chain = self._chain(handler)
        self.assertEqual([type(h) for h in chain],
                         [rgb._ClaudeLocalClicks, rgb._HitlClicks, OutcomeReactionHandler, TaskifyHandler])
        self.assertIsNone(chain[0].owner, "claude-local clicks read the owner at each click")
        self.assertEqual(posters, [], "no owner, no decision cards")


if __name__ == "__main__":
    unittest.main()
