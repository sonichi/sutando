#!/usr/bin/env python3
"""The pool-worker-identity probe lists the pool workers whose room tools and proactive notes are
refused: no serving identity of their own, and not covered by the pool's opt-in. Each is named with
its reason and the fix; the probe posts nothing.

Run: python3 tests/health-check-pool-worker-identity.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
spec = importlib.util.spec_from_file_location("hc", REPO / "src" / "health-check.py")
hc = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(hc)
except SystemExit:
    pass

import connections as C  # noqa: E402
import skill_config  # noqa: E402

SERVER = "alpha-fixture.net"
OWN, BARE, OFF, PARK, GONE = ("a" * 32, "b" * 32, "c" * 32, "d" * 32, "e" * 32)


def row(instance, agent, **extra):
    r = {"server": SERVER, "instance": instance, "gateway_url": f"https://chat.{SERVER}/relay",
         "token_ref": C.token_ref_for(instance), "primary": False, "added_by": "owner",
         "added_at": "2026-10-01T00:00:00Z", "verified": True, "server_source": "identity", "agent_mxid": agent}
    r.update(extra)
    return r


def own(worker, **extra):
    return row(C.worker_instance_for(SERVER, worker), f"@w{worker[:4]}:{SERVER}", worker=worker, **extra)


class Probe(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.ws = Path(self._t.name)
        (self.ws / "state").mkdir()
        old = hc.WORKSPACE_DIR
        hc.WORKSPACE_DIR = self.ws
        self.addCleanup(lambda: setattr(hc, "WORKSPACE_DIR", old))
        for patcher in (mock.patch.object(skill_config, "dotenv_value", return_value=""),
                        mock.patch("workspace_default.resolve_workspace", return_value=self.ws)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.roster({w: {"state": "live"} for w in (OWN, BARE, OFF, PARK)} | {GONE: {"state": "retired"}})
        self.record([row("core", f"@core:{SERVER}", primary=True), own(OWN), own(OFF, disabled=True),
                     own(PARK, parked=True)])

    def roster(self, workers):
        (self.ws / "state" / "roster.json").write_text(json.dumps({"version": 1, "workers": workers}))

    def record(self, rows):
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))

    def check(self, opt_in=""):
        with mock.patch.dict("os.environ", {C.POOL_ACT_AS_CORE_KEY: opt_in}):
            return hc.check_pool_worker_identity()

    def test_each_worker_acting_as_no_one_is_named_with_its_reason_and_the_fix(self):
        c = self.check()
        self.assertEqual(c["status"], "warn")
        self.assertIn(f"3 pool worker(s) will act as no one in rooms and proactive notes from their next launch: "
                      f"{BARE} (no_identity), {OFF} (disabled), {PARK} (disabled)", c["detail"])
        self.assertIn("a running seat takes only when reseated", c["detail"])
        self.assertIn("pool_identity.py add <worker> --device-flow", c["detail"])
        self.assertIn("for no_identity, run python3 skills/worker-pool/scripts/pool_identity.py link --missing", c["detail"])
        self.assertIn("for no_identity only, set WORKER_POOL_ACT_AS_CORE=1", c["detail"])
        self.assertNotIn(OWN, c["detail"])
        self.assertNotIn(GONE, c["detail"], "a retired worker is not listed")

    def test_the_opt_in_covers_only_a_worker_with_no_identity_row(self):
        for value in ("1", "on", "true", "yes"):
            with self.subTest(value=value):
                c = self.check(value)
                self.assertEqual(c["status"], "warn")
                self.assertNotIn(BARE, c["detail"])
                self.assertIn(f"{OFF} (disabled), {PARK} (disabled)", c["detail"])
                self.assertIn("never covers a disabled or parked identity", c["detail"])

    def test_a_value_the_launchers_never_accepted_covers_no_one(self):
        for value in ("TRUE", "On", "Yes", "enabled"):
            with self.subTest(value=value):
                self.assertIn(f"{BARE} (no_identity)", self.check(value)["detail"])

    def test_every_worker_with_its_own_agent_or_covered_is_ok(self):
        self.roster({OWN: {"state": "live"}, BARE: {"state": "live"}})
        ok = self.check("1")
        self.assertEqual(ok["status"], "ok")
        self.assertIn("from its next launch", ok["detail"])
        self.assertIn(f"1 of them have no agent of their own and act as the core's ({BARE})", ok["detail"])
        self.assertIn("pool_identity.py link --missing", ok["detail"])
        self.roster({OWN: {"state": "live"}})
        self.assertNotIn("link --missing", self.check("1")["detail"], "nothing to link when every worker has its agent")
        self.roster({OWN: {"state": "live"}, BARE: {"state": "live"}})
        self.assertEqual(self.check()["status"], "warn")

    def test_an_unreadable_or_missing_record_names_every_worker(self):
        C.record_path(self.ws).write_text("{not json")
        self.assertIn(f"{OWN} (record_unreadable)", self.check("1")["detail"])
        C.record_path(self.ws).unlink()
        self.assertIn(f"{BARE} (record_missing)", self.check("1")["detail"])

    def test_no_roster_is_ok_and_a_broken_one_is_unknown_not_a_finding(self):
        (self.ws / "state" / "roster.json").unlink()
        self.assertEqual(self.check()["status"], "ok")
        (self.ws / "state" / "roster.json").write_text("[]")
        self.assertEqual(self.check()["status"], "unknown")

    def test_two_manifests_declaring_the_switch_make_the_row_unknown_never_ok(self):
        import skill_roots
        for name in ("worker-pool", "other"):
            (self.ws / "skills" / name).mkdir(parents=True)
            cfg = {"config": {C.POOL_ACT_AS_CORE_KEY: "1"}}
            (self.ws / "skills" / name / "manifest.json").write_text(json.dumps(cfg))
        self.roster({OWN: {"state": "live"}})
        with mock.patch.object(skill_roots, "skill_roots", lambda workspace=None: [self.ws / "skills"]):
            for opt_in in ("", "1"):
                out = self.check(opt_in)
                self.assertEqual(out["status"], "unknown", out)
                self.assertIn("declared by 2 manifests: other, worker-pool", out["detail"])

    def test_the_probe_is_registered_beside_the_other_pool_probes(self):
        src = (REPO / "src" / "health-check.py").read_text()
        self.assertIn("    checks.append(check_pool_suspended())\n    checks.append(check_pool_worker_identity())\n", src)

    def test_the_gap_is_the_room_and_note_paths_own_decision(self):
        """Same reasons the room resolver refuses with, under the same switch."""
        for worker, opted in ((BARE, False), (BARE, True), (OFF, True), (OWN, False)):
            env = {C.SESSION_WORKER_ENV: worker, C.WORKER_ACT_AS_CORE_ENV: "1" if opted else ""}
            gap = C.worker_identity_gap(worker, self.ws, opted)
            try:
                C.connection_for_room(f"!r:{SERVER}", self.ws, env)
                refused = ""
            except C.WorkerHasNoIdentity as e:
                refused = e.reason
            self.assertEqual(gap, refused, (worker, opted))

    def test_the_switch_reads_env_then_the_hosts_env_file(self):
        self.assertFalse(C.pool_act_as_core_configured({}))
        self.assertTrue(C.pool_act_as_core_configured({C.POOL_ACT_AS_CORE_KEY: "yes"}))
        self.assertEqual(C.POOL_ACT_AS_CORE_KEY, "WORKER_POOL_ACT_AS_CORE")
        manifest = json.loads((REPO / "skills" / "worker-pool" / "manifest.json").read_text())
        self.assertIn(C.POOL_ACT_AS_CORE_KEY, manifest["config"])
        with mock.patch.object(skill_config, "dotenv_value", return_value="1"):
            self.assertTrue(C.pool_act_as_core_configured())


if __name__ == "__main__":
    unittest.main(verbosity=1)
