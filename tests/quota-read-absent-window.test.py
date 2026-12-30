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


class WindowGapInTheBurnHistory(unittest.TestCase):
    """Readings five minutes apart where one window is absent from the third: that pass
    reports no rate for it, and the fourth measures its change over the ten real minutes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="quota-gap-"))
        self._env = dict(os.environ)
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps({"headers": _SEVEN_DAY_ONLY}))
        sys.path.insert(0, str(REPO / "src"))
        self.mod = _load("read_quota_gap_under_test", _READ)
        self.mod.BURN_HISTORY_FILE = self.tmp / "state" / "quota-burn-history.json"
        self.clock = [1_800_000_000.0]
        self.mod.time = type("Clock", (), {"time": staticmethod(lambda: self.clock[0])})

    def tearDown(self):
        os.environ.clear(); os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pass(self, util_5h, util_7d):
        res = self.mod._update_burn_rate(util_5h, util_7d, None, None)
        self.clock[0] += 300
        return res or {}

    def test_absent_weekly_reading_reports_no_weekly_rate(self):
        self._pass(0.10, 0.40); self._pass(0.10, 0.41)
        self.assertNotIn("burn_rate_7d_pct_per_pass", self._pass(0.10, None))

    def test_returning_weekly_reading_is_measured_over_the_real_interval(self):
        self._pass(0.10, 0.40); self._pass(0.10, 0.41); self._pass(0.10, None)
        # 1.0 %/pass, then 4 points over 10 minutes = 2.0 %/pass: 0.3*2.0 + 0.7*1.0.
        self.assertEqual(self._pass(0.10, 0.45)["burn_rate_7d_pct_per_pass"], 1.3)

    def test_returning_five_hour_reading_is_measured_over_the_real_interval(self):
        self._pass(0.20, 0.40); self._pass(0.21, 0.40); self._pass(None, 0.40)
        self.assertEqual(self._pass(0.25, 0.40)["burn_rate_pct_per_pass"], 1.3)

    def test_a_window_absent_past_the_sample_limit_is_not_differenced(self):
        self._pass(0.10, 0.40); self._pass(0.10, 0.41)
        for _ in range(int(self.mod._MAX_GAP_S // 300) + 1):
            self._pass(0.10, None)
        self.assertEqual(self._pass(0.10, 0.90)["burn_rate_7d_pct_per_pass"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
