#!/usr/bin/env python3
"""The skill's `quota_availability` shim stands in for `src/quota_availability.py` exactly.

The skill's scripts put their own directory first on sys.path, so `src/` modules they import
(quota_status, core_limit_hold, core_recovery_state) resolve `import quota_availability` to the
shim. Any name the shim lacked, a private one included, crashed those modules only when reached
from a script: read-quota.py with a usage report in the record died on `qa._parse_when`.
These run the real entry points as subprocesses, with their real sys.path order.

Run: python3 tests/quota-availability-shim-faithful.test.py
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from _helpers.hermetic_env import hermetic_env  # noqa: E402

SCRIPTS = ROOT / "skills" / "quota-tracker" / "scripts"
TIER = ROOT / "skills" / "proactive-loop" / "scripts" / "quota-tier.py"
USERS = ("src/quota_status.py", "src/core_limit_hold.py", "src/core_recovery_state.py")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class ScriptsWithAUsageReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "ws"
        (self.ws / "state").mkdir(parents=True)
        now = time.time()
        week = now + 2 * 86400
        (self.ws / "state" / "quota-state.json").write_text(json.dumps({
            "available": True, "last_checked": _iso(now),
            "headers": {"anthropic-ratelimit-unified-status": "allowed",
                        "anthropic-ratelimit-unified-5h-utilization": "0.1",
                        "anthropic-ratelimit-unified-5h-reset": str(int(now + 3600)),
                        "anthropic-ratelimit-unified-7d-utilization": "0.48",
                        "anthropic-ratelimit-unified-7d-reset": str(int(week))},
            "usage_report": {"weekly_scoped": [{"model": "Fable", "used_pct": 97.0,
                                                "resets_at": _iso(week)}],
                             "read_at": _iso(now - 60), "stale_after_s": 1800}}))
        self.env = hermetic_env(home=Path(self._tmp.name) / "home",
                                SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws),
                                ANTHROPIC_BASE_URL="http://localhost:7846")

    def _run(self, *argv, stdin=None):
        return subprocess.run([sys.executable, *argv], cwd=self._tmp.name, env=self.env,
                              input=stdin, capture_output=True, text=True, timeout=60)

    def test_read_quota_runs_and_shows_the_lane(self):
        r = self._run(str(SCRIPTS / "read-quota.py"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("7d-oi window (Fable): 97% used, 3% remaining", r.stdout)
        j = self._run(str(SCRIPTS / "read-quota.py"), "--json")
        self.assertEqual(j.returncode, 0, j.stderr)
        self.assertEqual(json.loads(j.stdout)["model_7d_oi"], "Fable")

    def test_quota_tier_binds_on_the_lane_read_quota_prints(self):
        out = self._run(str(SCRIPTS / "read-quota.py"))
        self.assertEqual(out.returncode, 0, out.stderr)
        t = self._run(str(TIER), stdin=out.stdout)
        self.assertEqual(t.returncode, 0, t.stderr)
        self.assertIn("bound by 7d-oi", t.stdout)


class ShimNames(unittest.TestCase):
    def test_the_shim_has_every_name_the_src_modules_use(self):
        used = set()
        for rel in USERS:
            used |= set(re.findall(r"\bqa\.([A-Za-z_][A-Za-z0-9_]*)", (ROOT / rel).read_text()))
        self.assertIn("record_for_account", used)
        probe = ("import sys, json; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2]);"
                 "import quota_availability as qa;"
                 "print(json.dumps(sorted(n for n in json.loads(sys.argv[3]) if not hasattr(qa, n))))")
        r = subprocess.run([sys.executable, "-c", probe, str(ROOT / "src"), str(SCRIPTS),
                            json.dumps(sorted(used))], capture_output=True, text=True, timeout=60,
                           env=hermetic_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [], "names the shim lacks")

    def test_the_shim_is_the_authority_module_itself(self):
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2]);"
                 "import quota_availability as qa; import quota_status;"
                 "print(qa.__file__); print(quota_status.qa is qa)")
        r = subprocess.run([sys.executable, "-c", probe, str(ROOT / "src"), str(SCRIPTS)],
                           capture_output=True, text=True, timeout=60, env=hermetic_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        path, same = r.stdout.split()
        self.assertEqual(Path(path).resolve(), (ROOT / "src" / "quota_availability.py").resolve())
        self.assertEqual(same, "True")


if __name__ == "__main__":
    unittest.main(verbosity=1)
