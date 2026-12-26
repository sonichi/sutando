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

    def _record(self, report_at=None, week=36.0, status="allowed"):
        rec = {"headers": {"anthropic-ratelimit-unified-status": status,
                           "anthropic-ratelimit-unified-5h-utilization": "0.10",
                           "anthropic-ratelimit-unified-7d-utilization": "0.99",
                           "anthropic-ratelimit-unified-7d-reset": str(self.reset)},
               "utilization_7d": 0.99, "resets_at_7d": _iso(self.reset), "last_checked": _iso(self.now - 600),
               "limit_state": "rejected" if status == "rejected" else "allowed"}
        if report_at is not None:
            rec["usage_report"] = {"weekly_all": {"used_pct": week, "resets_at": _iso(self.reset)},
                                   "weekly_scoped": [], "read_at": _iso(report_at), "stale_after_s": 1800}
        return rec

    def _run(self, record, argv):
        os.environ["SUTANDO_WORKSPACE"] = str(self.tmp); os.environ["SUTANDO_TEST_MODE"] = "1"
        state = self.tmp / "state"; state.mkdir(parents=True, exist_ok=True)
        (state / "quota-state.json").write_text(json.dumps(record))
        sys.modules.pop("read_quota_shown_under_test", None)
        spec = importlib.util.spec_from_file_location("read_quota_shown_under_test", _SCRIPT)
        mod = importlib.util.module_from_spec(spec); sys.path.insert(0, str(REPO / "src"))
        spec.loader.exec_module(mod)
        mod._update_burn_rate = lambda *a, **k: None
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

    def test_no_report_an_older_one_or_a_standing_refusal_keep_the_stored_figure_as_today(self):
        cases = {"no report": self._record(), "a report older than the figure": self._record(report_at=self.now - 3000),
                 "a stale report": self._record(report_at=self.now - 100000),
                 "a refusal that stands": self._record(report_at=self.now - 60, status="rejected")}
        for name, rec in cases.items():
            with self.subTest(name):
                self.assertIn("7d window: 99% used, 1% remaining", self._run(rec, ["read-quota.py"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
