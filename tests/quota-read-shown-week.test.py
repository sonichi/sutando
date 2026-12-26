#!/usr/bin/env python3
"""read-quota.py prints the same 7-day figure the app shows (quota_status.project with `shown`): a newer fresh usage
report's week, unless no report, an older one, or a standing refusal, which keep the stored figure as before."""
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
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_SCRIPT = REPO / "skills" / "quota-tracker" / "scripts" / "read-quota.py"


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


class ShownWeek(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="quota-shown-")); self._env = dict(os.environ)
        self.now = time.time(); self.reset = int(self.now) + 86400

    def tearDown(self):
        os.environ.clear(); os.environ.update(self._env); shutil.rmtree(self.tmp, ignore_errors=True)

    def _record(self, report_at=None, week=36.0, status="allowed", report_reset=None, lagged=False):
        rec = {"headers": {"anthropic-ratelimit-unified-status": status,
                           "anthropic-ratelimit-unified-5h-utilization": "0.10",
                           "anthropic-ratelimit-unified-7d-utilization": "0.99",
                           "anthropic-ratelimit-unified-7d-reset": str(self.reset)},
               "utilization_7d": 0.99, "resets_at_7d": _iso(self.reset), "last_checked": _iso(self.now - 600),
               **({"checked_at": {"7d": _iso(self.now - 4200)}} if lagged else {}),
               "limit_state": "rejected" if status == "rejected" else "allowed"}
        if report_at is not None:
            rec["usage_report"] = {"weekly_all": {"used_pct": week, "resets_at": _iso(report_reset or self.reset)},
                                   "weekly_scoped": [], "read_at": _iso(report_at), "stale_after_s": 1800}
        return rec

    def _run(self, record, argv, real_burn=False, since=None):
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps(record))
        sys.modules.pop("read_quota_shown_under_test", None)
        spec = importlib.util.spec_from_file_location("read_quota_shown_under_test", _SCRIPT)
        mod = importlib.util.module_from_spec(spec); sys.path.insert(0, str(REPO / "src"))
        spec.loader.exec_module(mod)
        if not real_burn:
            mod._update_burn_rate = lambda *a, **k: None
        else:
            mod._MIN_GAP_S = 1e-6                    # the reads of a test follow one another at once
        if since is not None:
            import quota_status
            patched = mock.patch.object(quota_status, "_core_move", lambda ws: (False, since))
            patched.start()
            self.addCleanup(patched.stop)
        os.environ["ANTHROPIC_BASE_URL"] = f"{mod._PROXY_SCHEME}://127.0.0.1:{mod._PROXY_PORT}"
        out = io.StringIO(); real = sys.argv; sys.argv = list(argv)
        try:
            with redirect_stdout(out):
                try: mod.main()
                except SystemExit: pass
        finally:
            sys.argv = real
        return out.getvalue()

    def test_a_newer_fresh_report_is_what_is_printed_and_what_the_tier_is_worked_out_from(self):
        rec = self._record(report_at=self.now - 60)
        self.assertIn("7d window: 36% used, 64% remaining", self._run(rec, ["read-quota.py"]))
        d = json.loads(self._run(rec, ["read-quota.py", "--json"]))
        self.assertEqual((d["utilization_7d"], d["remaining_7d_pct"]), (0.36, 64))

    def test_the_report_is_printed_with_its_own_reset_and_without_the_stored_figures_age(self):
        later = self.reset + 45                     # a reset the stored one is within the slack of: the same week, read later
        rec = self._record(report_at=self.now - 60, report_reset=later, lagged=True)
        out = self._run(rec, ["read-quota.py"])
        self.assertNotIn("before the rest)", out.split("7d window:")[1].split("\n")[0] if "7d window:" in out else "")
        self.assertIn("7d window: 36% used, 64% remaining\n", out.replace("\n  Resets", "\n"), "no note that it was read before the rest")
        d = json.loads(self._run(rec, ["read-quota.py", "--json"]))
        self.assertEqual(d["reset_7d"], datetime.fromtimestamp(later).isoformat())
        self.assertNotIn("7d", d.get("window_lag_seconds", {}))

    def test_a_report_from_before_the_core_moved_to_this_account_is_not_printed(self):
        rec = self._record(report_at=self.now - 60)
        self.assertIn("7d window: 99% used", self._run(rec, ["read-quota.py"], since=self.now - 30))
        self.assertIn("7d window: 36% used", self._run(rec, ["read-quota.py"], since=self.now - 120))

    def test_the_forecast_is_given_the_stored_figure_so_a_change_of_source_is_not_use(self):
        def read(report_at):
            return json.loads(self._run(self._record(report_at=report_at), ["read-quota.py", "--json"], real_burn=True))
        for _pass in range(3):                                          # the report is fresh: 36% is printed, 99% is forecast from
            read(self.now - 60)
        for report_at in (self.now - 100000, self.now - 60):            # aged out, then fresh again: nothing was used between
            burn = read(report_at).get("burn") or {}
            self.assertIsNone(burn.get("binding_window"), burn)
            self.assertNotIn("burn_rate_7d_pct_per_pass", burn)
            self.assertEqual(burn.get("estimated_passes_left"), None)

    def test_no_report_an_older_one_or_a_standing_refusal_keep_the_stored_figure_as_today(self):
        cases = {"no report": self._record(), "a report older than the figure": self._record(report_at=self.now - 3000),
                 "a stale report": self._record(report_at=self.now - 100000),
                 "a refusal that stands": self._record(report_at=self.now - 60, status="rejected")}
        for name, rec in cases.items():
            with self.subTest(name):
                self.assertIn("7d window: 99% used, 1% remaining", self._run(rec, ["read-quota.py"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
