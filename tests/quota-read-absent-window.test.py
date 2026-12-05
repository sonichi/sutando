#!/usr/bin/env python3
"""A quota window the record does not carry reads as absent, never as 0% used.

A status line record can hold the 7-day window alone. read-quota.py must not print the
missing 5-hour window as "0% used, 100% remaining", and quota-tier.py must still tier
the windows that were measured instead of giving the 7-day reset to the 5-hour window.
"""
import datetime
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_READ = REPO / "skills" / "quota-tracker" / "scripts" / "read-quota.py"
_TIER = REPO / "skills" / "proactive-loop" / "scripts" / "quota-tier.py"
_RESET_7D = int(time.time()) + 20 * 3600
_SEVEN_DAY_ONLY = {"anthropic-ratelimit-unified-status": "allowed",
                   "anthropic-ratelimit-unified-7d-utilization": "0.47",
                   "anthropic-ratelimit-unified-7d-reset": str(_RESET_7D)}


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AbsentFiveHourWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="quota-absent-"))
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear(); os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read(self, argv, burn=None):
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps({"headers": _SEVEN_DAY_ONLY}))
        sys.path.insert(0, str(REPO / "src"))
        sys.modules.pop("read_quota_absent_under_test", None)
        mod = _load("read_quota_absent_under_test", _READ)
        mod._update_burn_rate = burn or (lambda *a, **k: None)
        os.environ["ANTHROPIC_BASE_URL"] = f"{mod._PROXY_SCHEME}://127.0.0.1:{mod._PROXY_PORT}"
        out = io.StringIO(); real = sys.argv; sys.argv = list(argv)
        try:
            with redirect_stdout(out):
                try:
                    mod.main()
                except SystemExit:
                    pass
        finally:
            sys.argv = real
        return out.getvalue()

    def test_human_output_says_not_reported(self):
        out = self._read(["read-quota.py"])
        self.assertIn("5h window: not reported", out)
        self.assertNotIn("5h window: 0% used", out)
        self.assertIn("7d window: 47% used, 53% remaining", out)

    def test_json_carries_no_invented_five_hour_numbers(self):
        d = json.loads(self._read(["read-quota.py", "--json"]))
        self.assertNotIn("utilization_5h", d)
        self.assertNotIn("remaining_5h_pct", d)
        self.assertEqual(d["utilization_7d"], 0.47)

    def test_burn_rate_is_not_fed_an_invented_five_hour_reading(self):
        seen = []
        self._read(["read-quota.py"], burn=lambda *a, **k: seen.append(a))
        self.assertEqual(seen[0][0], None)

    def test_burn_forecast_never_names_an_absent_window(self):
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps({"headers": _SEVEN_DAY_ONLY}))
        sys.path.insert(0, str(REPO / "src"))
        mod = _load("read_quota_burn_under_test", _READ)
        mod.BURN_HISTORY_FILE = self.tmp / "burn.json"
        now = time.time()
        mod.BURN_HISTORY_FILE.write_text(json.dumps({
            "schema_version": 2, "last_read_ts": now - 300, "last_util_5h": 0.2,
            "burn_rate_5h_ewma": 0.001, "burn_samples": 9,
            "last_util_7d": 0.46, "burn_rate_7d_ewma": 0.001, "burn_samples_7d": 9}))
        res = mod._update_burn_rate(None, 0.47, None, _RESET_7D)
        self.assertNotEqual(res.get("binding_window"), "5h")
        self.assertNotIn("5h", res.get("unforecast_windows") or [])
        self.assertIsNone(res["burn_rate_pct_per_pass"])
        self.assertNotIn("last_util_5h", json.loads(mod.BURN_HISTORY_FILE.read_text()))

    def test_quota_tier_tiers_the_seven_day_window_alone(self):
        out = self._read(["read-quota.py"])
        qt = _load("quota_tier_absent_under_test", _TIER)
        real_stdin = sys.stdin
        sys.stdin = io.StringIO(out)
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = qt.main([])
        finally:
            sys.stdin = real_stdin
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("5h  not reported", buf.getvalue())
        self.assertRegex(buf.getvalue(), r"TIER \w+ \(bound by 7d\)")

    def test_quota_tier_refuses_when_the_seven_day_reset_is_missing(self):
        qt = _load("quota_tier_absent_under_test3", _TIER)
        real_stdin = sys.stdin
        sys.stdin = io.StringIO("5h window: not reported\n7d window: 47% used, 53% remaining\n")
        try:
            with redirect_stdout(io.StringIO()):
                rc = qt.main([])
        finally:
            sys.stdin = real_stdin
        self.assertEqual(rc, 2)

    def test_a_malformed_window_value_reads_as_absent(self):
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps({"headers": _SEVEN_DAY_ONLY}))
        sys.path.insert(0, str(REPO / "src"))
        mod = _load("read_quota_malformed_under_test", _READ)
        self.assertIsNone(mod._optional_float("n/a"))
        self.assertIsNone(mod._optional_float(None))
        self.assertEqual(mod._optional_float("0.5"), 0.5)

    def test_quota_tier_still_requires_the_five_hour_line_when_not_marked_absent(self):
        qt = _load("quota_tier_absent_under_test2", _TIER)
        with self.assertRaises(ValueError):
            qt.parse("7d window: 47% used, 53% remaining\n")


if __name__ == "__main__":
    unittest.main(verbosity=1)
