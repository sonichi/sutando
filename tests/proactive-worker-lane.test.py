#!/usr/bin/env python3
"""A proactive file a pool worker's session writes is sent by that worker's own lane, as its agent.

One rule, `proactive_routing.lane_claims_proactive(name, lane_worker)`, reached by every claimer:

- The worker's session stamps the name (`proactive-<ts>.by-<worker>[.to-<channel>].txt`), through
  `result_publish.py` or by writing it so; the core's session publishes unstamped names unchanged.
- A worker's lane claims exactly its worker's stamped files; a core lane never claims a stamped file,
  and the shared bridge rules (Discord, Slack, Telegram, their fallbacks) refuse one too.
- The gateway's drain hands an owner-directed file a non-primary lane names as its own
  (`PROACTIVE_OWN_FILE`) to that lane; the host wires that hook to the same rule.

Run: python3 tests/proactive-worker-lane.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import proactive_routing as pr  # noqa: E402
import result_publish  # noqa: E402

W, OTHER = "7c700e11" + "0" * 24, "9d9d9d9d" + "0" * 24
STAMPED, OTHERS, PLAIN = pr.proactive_filename(1, worker=W), pr.proactive_filename(2, worker=OTHER), pr.proactive_filename(3)


class Grammar(unittest.TestCase):
    def test_the_stamp_sits_before_the_destination_and_both_read_back(self):
        name = pr.proactive_filename(7, "ag2space", W)
        self.assertEqual(name, f"proactive-7.by-{W}.to-ag2space.txt")
        self.assertEqual((pr.proactive_worker(name), pr.proactive_destination(name)), (W, "ag2space"))
        self.assertEqual((pr.proactive_worker(STAMPED), pr.proactive_destination(STAMPED)), (W, None))
        self.assertIsNone(pr.proactive_worker(PLAIN))
        self.assertIsNone(pr.proactive_worker("proactive-1.to-ag2space.txt"))

    def test_about_task_names_carry_the_stamp_and_still_name_their_task(self):
        name = pr.about_task_filename("task-alpha~b1", 9, "ag2space", W)
        self.assertEqual((pr.about_task(name), pr.about_task_ts(name), pr.proactive_worker(name)), ("task-alpha~b1", 9, W))
        bare = pr.about_task_filename("task-alpha~b1", 9, worker=W)
        self.assertEqual((pr.about_task(bare), pr.proactive_destination(bare)), ("task-alpha~b1", None))

    def test_stamp_worker_is_idempotent_and_leaves_results_and_core_names_alone(self):
        self.assertEqual(pr.stamp_worker("proactive-5.txt", W), f"proactive-5.by-{W}.txt")
        self.assertEqual(pr.stamp_worker("proactive-5.to-ag2space.txt", W), f"proactive-5.by-{W}.to-ag2space.txt")
        self.assertEqual(pr.stamp_worker(f"proactive-5.by-{W}.txt", W), f"proactive-5.by-{W}.txt")
        self.assertEqual(pr.stamp_worker(f"proactive-5.by-{OTHER}.txt", W), f"proactive-5.by-{OTHER}.txt")
        self.assertEqual(pr.stamp_worker("task-5.txt", W), "task-5.txt")
        for bridge in ("discord", "slack", "telegram"):
            self.assertEqual(pr.stamp_worker(f"proactive-5.to-{bridge}.txt", W), f"proactive-5.to-{bridge}.txt",
                             "another bridge's file stays that bridge's")
        self.assertEqual(pr.stamp_worker("proactive-5.txt", ""), "proactive-5.txt")
        self.assertEqual(pr.stamp_worker("/x/results/proactive-5.txt", W), f"proactive-5.by-{W}.txt")

    def test_a_name_whose_time_is_over_is_claimed_by_no_lane_its_own_included(self):
        import worker_lane
        gate, until = worker_lane.claim_gate(W), 1_700_000_000
        name = Path(pr.expiring_filename("x", until, "ag2space", W))
        for now, claims in ((until - 1, True), (until, False)):
            with mock.patch.object(pr.time, "time", return_value=now):
                self.assertEqual(gate(name), claims)

    def test_a_malformed_worker_id_is_refused_not_spelled(self):
        for bad in ("Upper", "has space", "a" * 33, "-lead"):
            with self.assertRaises(ValueError):
                pr.proactive_filename(1, worker=bad)
            with self.assertRaises(ValueError):
                pr.stamp_worker("proactive-1.txt", bad)


class TheRule(unittest.TestCase):
    def test_a_stamped_file_is_its_workers_lanes_alone(self):
        self.assertTrue(pr.lane_claims_proactive(STAMPED, W))
        self.assertFalse(pr.lane_claims_proactive(STAMPED))
        self.assertFalse(pr.lane_claims_proactive(STAMPED, ""))
        self.assertFalse(pr.lane_claims_proactive(STAMPED, OTHER))
        self.assertTrue(pr.lane_claims_proactive(pr.proactive_filename(1, "ag2space", W), W))

    def test_an_unstamped_file_is_never_a_worker_lanes(self):
        self.assertTrue(pr.lane_claims_proactive(PLAIN))
        self.assertTrue(pr.lane_claims_proactive("proactive-3.to-ag2space.txt", ""))
        self.assertFalse(pr.lane_claims_proactive(PLAIN, W))
        self.assertFalse(pr.lane_claims_proactive("proactive-3.to-ag2space.txt", W))


class EveryBridgeRule(unittest.TestCase):
    """The shared claim functions the Discord, Slack, Telegram and gateway bridges call."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proactive-worker-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "last-owner-activity.json"

    def test_activity_routing_never_claims_a_stamped_file(self):
        for channel in sorted(pr.BRIDGE_CHANNELS):
            self.state.write_text(json.dumps({"channel": channel}))
            tagged = pr.proactive_filename(1, channel, W)
            with self.subTest(channel=channel):
                self.assertTrue(pr.should_claim_proactive_file(PLAIN, self.state, channel))
                self.assertFalse(pr.should_claim_proactive_file(STAMPED, self.state, channel))
                self.assertFalse(pr.should_claim_proactive_file(tagged, self.state, channel))
                self.assertFalse(pr.claims_unless_routed_elsewhere(STAMPED, self.state, channel))
                self.assertFalse(pr.claims_unless_routed_elsewhere(tagged, self.state, channel))
                self.assertFalse(pr.fallback_claims_name(STAMPED, channel))
                self.assertFalse(pr.fallback_claims_name(tagged, channel))
                self.assertTrue(pr.fallback_claims_name(PLAIN, channel))

    def test_a_body_addressed_to_the_bridge_does_not_override_the_stamp(self):
        self.state.write_text(json.dumps({"channel": "discord"}))
        body = "[channel: 123456789012345678]\nhello\n"
        self.assertTrue(pr.should_claim_proactive_peeked(PLAIN, body, self.state, "discord"))
        self.assertFalse(pr.should_claim_proactive_peeked(STAMPED, body, self.state, "discord"))
        self.assertFalse(pr.claims_unless_routed_elsewhere(STAMPED, self.state, "discord", body=body))


def _load_shim():
    spec = importlib.util.spec_from_file_location("rgb_proactive_worker", ROOT / "src" / "remote-gateway-bridge.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["rgb_proactive_worker"] = m
    spec.loader.exec_module(m)
    return m


class TheGatewayHost(unittest.TestCase):
    """The loader's gates, and the canonical drain's owner-directed decision they feed."""

    @classmethod
    def setUpClass(cls):
        cls.rgb = _load_shim()

    def setUp(self):
        rgb = self.rgb
        self.tmp = Path(tempfile.mkdtemp(prefix="proactive-worker-lane-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for d in ("results", "state"):
            (self.tmp / d).mkdir()
        self.saved = {k: getattr(rgb, k) for k in ("WS", "RESULTS_DIR", "TASK_ADDRESSEE", "PROACTIVE_CLAIM_GATE",
                                                   "PROACTIVE_OWN_FILE", "OWNS_UNADDRESSED", "_log")}
        rgb.WS, rgb.RESULTS_DIR = self.tmp, self.tmp / "results"
        rgb._log = lambda *a: None

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(self.rgb, k, v)

    def file(self, name, body="note\n"):
        p = self.tmp / "results" / name
        p.write_text(body)
        return p

    def test_a_core_lane_never_claims_a_workers_file_whatever_else_says_so(self):
        gate = self.rgb._ag2space_proactive_claim_gate
        self.assertFalse(gate(self.file(pr.proactive_filename(1, "ag2space", W))))
        self.assertFalse(gate(self.file(STAMPED, "[channel: !room:alpha-fixture.net]\nnote\n")))
        self.assertTrue(gate(self.file("proactive-3.to-ag2space.txt")))

    def test_a_worker_lane_claims_and_owns_exactly_its_workers_files(self):
        rgb = self.rgb
        rgb._install_worker_lane(W)
        self.assertEqual(rgb.TASK_ADDRESSEE(), W)
        for gate in (rgb.PROACTIVE_CLAIM_GATE, rgb.PROACTIVE_OWN_FILE):
            self.assertTrue(gate(self.file(STAMPED)))
            self.assertTrue(gate(self.file(pr.proactive_filename(1, "ag2space", W))))
            self.assertFalse(gate(self.file(OTHERS)))
            self.assertFalse(gate(self.file(PLAIN)))
            self.assertFalse(gate(self.file("proactive-4.to-ag2space.txt", "[channel: !r:alpha-fixture.net]\n")))

    def test_a_decision_card_is_its_askers_lane_alone(self):
        rgb = self.rgb
        workers_card = mock.Mock(subject={"by_worker": W})
        cores_card = mock.Mock(subject={"ask_id": "a"})
        others_card = mock.Mock(subject={"by_worker": "other1"})
        cases = [("", True, {workers_card: False, cores_card: True, others_card: False}),
                 ("", False, {workers_card: False, cores_card: False, others_card: False}),
                 (W, False, {workers_card: True, cores_card: False, others_card: False})]
        import connections as C
        inst = C.worker_instance_for("alpha.example", W)
        C.record_path(self.tmp).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": [
            dict(server="alpha.example", gateway_url="https://x", added_by="owner", added_at="2026-11-01T00:00:00Z",
                 verified=True, server_source="identity", primary=False, instance=inst,
                 token_ref=C.token_ref_for(inst), worker=W, agent_mxid="@worker:alpha.example")]}))
        saved = (rgb._LANE_WORKER, rgb.GATEWAY_INSTANCE)
        self.addCleanup(lambda: (setattr(rgb, "_LANE_WORKER", saved[0]), setattr(rgb, "GATEWAY_INSTANCE", saved[1])))
        rgb.GATEWAY_INSTANCE = inst
        for lane, primary, want in cases:
            rgb._LANE_WORKER = lane
            with mock.patch.object(rgb, "owns_unaddressed", return_value=primary):
                for card, mine in want.items():
                    with self.subTest(lane=lane, primary=primary, subject=card.subject):
                        self.assertIs(rgb.CARD_CLAIM(card), mine)

    def test_a_card_claim_given_the_lanes_role_does_not_read_it_again(self):
        rgb = self.rgb
        card = mock.Mock(subject={}, room="", id="c0")
        with mock.patch.object(rgb, "owns_unaddressed", side_effect=AssertionError("read again")):
            rgb._LANE_WORKER = ""
            self.assertEqual((rgb.CARD_CLAIM(card, True), rgb.CARD_CLAIM(card, False)), (True, False))

    def test_a_workers_card_no_lane_can_reach_is_logged_undeliverable_once(self):
        import connections as C
        rgb = self.rgb
        base = dict(gateway_url="https://x", added_by="owner", added_at="2026-11-01T00:00:00Z", verified=True,
                    server_source="identity", primary=False)
        rows = [dict(base, server="gamma.example", instance="gamma", token_ref=C.token_ref_for("gamma"),
                     primary=True, agent_mxid="@core:gamma.example")]
        lanes = {}
        for server in ("alpha.example", "beta.example"):
            lanes[server] = inst = C.worker_instance_for(server, W)
            rows.append(dict(base, server=server, instance=inst, token_ref=C.token_ref_for(inst), worker=W,
                             agent_mxid="@worker:" + server))
        C.record_path(self.tmp).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))
        lines = []
        saved = (rgb._LANE_WORKER, rgb.GATEWAY_INSTANCE)
        self.addCleanup(lambda: (setattr(rgb, "_LANE_WORKER", saved[0]), setattr(rgb, "GATEWAY_INSTANCE", saved[1])))
        rgb._LANE_WORKER, rgb._log = W, lines.append
        to_beta = mock.Mock(subject={"by_worker": W}, room="!dm:beta.example", id="c1")
        stranded = mock.Mock(subject={"by_worker": W}, room="!dm:gamma.example", id="c2")
        with mock.patch.object(rgb, "owns_unaddressed", return_value=False):
            claims = {}
            for server, inst in lanes.items():
                rgb.GATEWAY_INSTANCE = inst
                claims[server] = (rgb.CARD_CLAIM(to_beta), rgb.CARD_CLAIM(stranded), rgb.CARD_CLAIM(stranded))
        self.assertEqual(claims, {"alpha.example": (False, False, False), "beta.example": (True, False, False)})
        told = [line for line in lines if "c2" in line]
        self.assertEqual(len(told), 1, told)
        self.assertIn("undeliverable", told[0])

    def test_the_only_active_lane_does_not_claim_a_card_for_its_disabled_siblings_server(self):
        import connections as C
        rgb = self.rgb
        base = dict(gateway_url="https://x", added_by="owner", added_at="2026-11-01T00:00:00Z", verified=True,
                    server_source="identity", primary=False)
        rows = [dict(base, server="alpha.example", instance="alpha", token_ref=C.token_ref_for("alpha"),
                     primary=True, agent_mxid="@core:alpha.example")]
        lanes = {}
        for server in ("alpha.example", "beta.example"):
            lanes[server] = inst = C.worker_instance_for(server, W)
            rows.append(dict(base, server=server, instance=inst, token_ref=C.token_ref_for(inst), worker=W,
                             agent_mxid="@worker:" + server, disabled=server.startswith("beta")))
        C.record_path(self.tmp).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))
        lines = []
        saved = (rgb._LANE_WORKER, rgb.GATEWAY_INSTANCE, rgb._log)
        self.addCleanup(lambda: (setattr(rgb, "_LANE_WORKER", saved[0]), setattr(rgb, "GATEWAY_INSTANCE", saved[1]),
                                 setattr(rgb, "_log", saved[2])))
        rgb._LANE_WORKER, rgb._log, rgb.GATEWAY_INSTANCE = W, lines.append, lanes["alpha.example"]
        to_beta = mock.Mock(subject={"by_worker": W}, room="!dm:beta.example", id="c3")
        to_alpha = mock.Mock(subject={"by_worker": W}, room="!dm:alpha.example", id="c4")
        with mock.patch.object(rgb, "owns_unaddressed", return_value=False):
            self.assertEqual((rgb.CARD_CLAIM(to_beta), rgb.CARD_CLAIM(to_alpha)), (False, True))
        told = [line for line in lines if "c3" in line]
        self.assertEqual(len(told), 1, told)
        self.assertIn("undeliverable", told[0])

    def test_the_drain_hands_an_owner_directed_file_to_the_lane_that_names_it_its_own(self):
        rgb = self.rgb
        rgb.OWNS_UNADDRESSED = lambda: False
        rgb.PROACTIVE_OWN_FILE = None
        self.assertFalse(rgb.owner_directed_is_mine(self.file(PLAIN)), "standalone: only the primary")
        rgb._install_worker_lane(W)
        self.assertTrue(rgb.owner_directed_is_mine(self.file(STAMPED)))
        self.assertFalse(rgb.owner_directed_is_mine(self.file(PLAIN)))
        self.assertFalse(rgb.owner_directed_is_mine(self.file(OTHERS)))
        rgb.PROACTIVE_OWN_FILE = mock.Mock(side_effect=RuntimeError("boom"))
        self.assertFalse(rgb.owner_directed_is_mine(self.file(STAMPED)), "an unanswerable host keeps the primary-only rule")
        rgb.OWNS_UNADDRESSED = lambda: True
        self.assertTrue(rgb.owner_directed_is_mine(self.file(PLAIN)), "the primary delivers every one")

    def test_an_unnamed_primary_running_under_its_launch_key_alias_drains_unaddressed_results(self):
        import connections as C
        rgb = self.rgb
        rgb.OWNS_UNADDRESSED, rgb.PROACTIVE_OWN_FILE = rgb._owns_unaddressed, None
        row = dict(server="alpha.example", gateway_url="https://x", added_by="env", added_at="2026-11-01T00:00:00Z",
                   verified=True, server_source="identity", primary=True, instance="", token_ref=C.PRIMARY_TOKEN_REF,
                   launch_keys=["AG2_REMOTE_TOKEN_S_DSPACE"])
        C.record_path(self.tmp).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": [row]}))
        saved = rgb.GATEWAY_INSTANCE
        self.addCleanup(setattr, rgb, "GATEWAY_INSTANCE", saved)
        result = self.file("proactive-result-task-1-1.txt")
        want = {"s_dspace": True, "": True, "other": False}
        for inst, mine in want.items():
            rgb.GATEWAY_INSTANCE = inst
            with self.subTest(instance=inst):
                self.assertIs(rgb.owner_directed_is_mine(result), mine)


class ThePublisher(unittest.TestCase):
    """`result_publish.py` stamps exactly the files of a worker that acts as its own agent: one with an
    enabled identity row (`connections.worker_enabled_identity`). A worker with none is refused unless the
    pool's opt-in covers it; the core's session keeps the name."""

    def setUp(self):
        import connections as C
        self.C = C
        self.tmp = Path(tempfile.mkdtemp(prefix="proactive-publish-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "results").mkdir()
        self.ws = self.tmp / "workspace"
        (self.ws / "state").mkdir(parents=True)
        for patcher in (mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.tmp / "config")}),
                        mock.patch("workspace_default.resolve_workspace", return_value=self.ws)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.record(own=True)

    def record(self, own=True, **extra):
        C = self.C
        base = {"gateway_url": "https://chat.alpha-fixture.net/relay", "primary": False, "added_by": "owner",
                "added_at": "2026-10-01T00:00:00Z", "verified": True, "server_source": "identity", "server": "alpha-fixture.net"}
        rows = [{**base, "instance": "alpha", "token_ref": C.token_ref_for("alpha"), "primary": True,
                 "agent_mxid": "@core:alpha-fixture.net"}]
        if own:
            inst = C.worker_instance_for("alpha-fixture.net", W)
            rows.append({**base, "instance": inst, "token_ref": C.token_ref_for(inst), "worker": W,
                         "agent_mxid": "@helper:alpha-fixture.net", **extra})
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))

    def publish(self, name, worker):
        import os
        err = io.StringIO()
        with mock.patch.dict("os.environ", {"SUTANDO_WORKER_ID": worker} if worker else {}), redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO("[no-send] note\n")):
            if not worker:
                os.environ.pop("SUTANDO_WORKER_ID", None)
            rc = result_publish.main(["result_publish.py", str(self.tmp / "results" / name)])
        return rc, sorted(p.name for p in (self.tmp / "results").glob("*.txt")), err.getvalue()

    def test_a_worker_with_its_own_enabled_identity_publishes_its_proactive_file_stamped(self):
        rc, names, err = self.publish("proactive-11.txt", W)
        self.assertEqual((rc, names), (0, [f"proactive-11.by-{W}.txt"]))
        self.assertIn(f"proactive-11.by-{W}.txt", err)
        rc, names, _ = self.publish("proactive-12.to-ag2space.txt", W)
        self.assertEqual((rc, names[-1]), (0, f"proactive-12.by-{W}.to-ag2space.txt"))

    def refused(self, name, reason):
        rc, names, err = self.publish(name, W)
        self.assertEqual((rc, [n for n in names if n.startswith(name[:-len(".txt")])]), (2, []),
                         "nothing is published, so no core lane sends it")
        self.assertIn(f"result_publish: refused, {reason}: worker {W}", err)
        self.assertIn("rather than as the core; nothing was published", err)

    def test_a_worker_with_no_identity_of_its_own_is_refused_never_sent_by_a_core_lane(self):
        self.record(own=False)
        self.refused("proactive-31.txt", "no_identity")

    def test_a_worker_whose_identity_is_disabled_or_parked_is_refused(self):
        for extra in ({"disabled": True}, {"parked": True}):
            with self.subTest(**extra):
                self.record(own=True, **extra)
                self.refused("proactive-41.txt", "disabled")

    def test_an_unreadable_or_missing_record_is_refused(self):
        self.C.record_path(self.ws).write_text("{not json")
        self.refused("proactive-51.txt", "record_unreadable")
        self.C.record_path(self.ws).unlink()
        self.refused("proactive-52.txt", "record_missing")

    def test_the_packages_copy_refuses_the_same_way_and_a_copy_without_connections_knows_no_refusal(self):
        spec = importlib.util.spec_from_file_location(
            "vendored_result_publish", ROOT / "packages" / "ag2-sparrow" / "ag2_sparrow" / "result_publish.py")
        vendored = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vendored)
        self.record(own=False)
        err = io.StringIO()
        with mock.patch.dict("os.environ", {"SUTANDO_WORKER_ID": W}), redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO("[no-send] note\n")):
            rc = vendored.main(["result_publish.py", str(self.tmp / "results" / "proactive-71.txt")])
        self.assertEqual(rc, 2)
        self.assertIn("result_publish: refused, no_identity", err.getvalue())
        for module in (result_publish, vendored):
            with mock.patch.dict(sys.modules, {"connections": None}):
                self.assertEqual(module._identity_refusals(), ())

    def test_the_pools_opt_in_covers_only_a_worker_with_no_identity_row_at_all(self):
        on = {"SUTANDO_WORKER_ACT_AS_CORE": "1"}
        self.record(own=False)
        with mock.patch.dict("os.environ", on):
            rc, names, err = self.publish("proactive-61.txt", W)
        self.assertEqual((rc, names, err), (0, ["proactive-61.txt"], ""))
        self.assertTrue(pr.lane_claims_proactive("proactive-61.txt"), "a core lane sends it, as before")
        self.assertFalse(pr.lane_claims_proactive("proactive-61.txt", W))
        self.record(own=True, disabled=True)
        with mock.patch.dict("os.environ", on):
            self.refused("proactive-62.txt", "disabled")

    def test_the_cores_session_a_task_result_and_a_copy_without_connections_keep_their_names(self):
        rc, names, err = self.publish("proactive-21.txt", "")
        self.assertEqual((rc, names, err), (0, ["proactive-21.txt"], ""))
        rc, names, _ = self.publish("task-22.txt", W)
        self.assertEqual((rc, names[-1]), (0, "task-22.txt"))
        self.assertEqual(result_publish.worker_published_path("/r/proactive-1.txt", {"SUTANDO_WORKER_ID": "Not Valid"}),
                         Path("/r/proactive-1.txt"), "a seat variable that is no worker id stamps nothing")
        with mock.patch.dict(sys.modules, {"connections": None}):
            self.assertEqual(result_publish.worker_published_path("/r/proactive-1.txt", {"SUTANDO_WORKER_ID": W}),
                             Path("/r/proactive-1.txt"), "a copy shipped without the engine's connections publishes as given")
        self.assertEqual(self.C.session_proactive_name("proactive-9.txt", {"SUTANDO_WORKER_ID": W}, self.ws),
                         f"proactive-9.by-{W}.txt")
        self.assertEqual(self.C.session_proactive_name("proactive-9.txt", {}, self.ws), "proactive-9.txt")


if __name__ == "__main__":
    unittest.main(verbosity=1)
