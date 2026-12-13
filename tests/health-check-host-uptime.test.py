#!/usr/bin/env python3
"""check_host_uptime: a macOS host up past the TIME_WAIT counter wrap must be warned before it hits it."""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import ast
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DAY = 86400
NOW = 2_000_000_000.0


def _load():
    spec = importlib.util.spec_from_file_location("hc", REPO / "src" / "health-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestHostUptime(unittest.TestCase):
    def setUp(self):
        self.hc = _load()

    def _up(self, days, platform="darwin"):
        return self.hc.check_host_uptime(platform=platform, boottime=lambda: NOW - days * DAY, now=NOW)

    def test_39_days_ok(self):
        self.assertEqual(self._up(39)["status"], "ok")

    def test_41_days_warns_with_reason_and_action(self):
        r = self._up(41)
        self.assertEqual(r["status"], "warn", r)
        self.assertIn("TIME_WAIT", r["detail"])
        self.assertIn("EADDRNOTAVAIL", r["detail"])
        self.assertIn("reboot", r["detail"])
        self.assertLess(len(r["detail"]), 200)

    def test_exactly_at_threshold_is_ok(self):
        self.assertEqual(self._up(self.hc.UPTIME_WARN_DAYS)["status"], "ok")
        self.assertEqual(self._up(self.hc.UPTIME_WARN_DAYS + 0.01)["status"], "warn")

    def test_threshold_is_40_days(self):
        self.assertEqual(self.hc.UPTIME_WARN_DAYS, 40)

    def test_non_darwin_skipped(self):
        r = self._up(100, platform="linux")
        self.assertEqual(r["status"], "ok")
        self.assertIn("skipped", r["detail"])

    def test_unparsable_boottime_is_not_ok(self):
        r = self.hc.check_host_uptime(platform="darwin", boottime=lambda: None, now=NOW)
        self.assertEqual(r["status"], "warn")
        self.assertIn("did not run", r["detail"])

    def test_boottime_parser(self):
        out = "{ sec = 1700000000, usec = 123 } Tue Nov 14 22:13:20 2023\n"
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(self.hc._boottime_epoch(), 1700000000)
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="garbage")):
            self.assertIsNone(self.hc._boottime_epoch())
        with mock.patch.object(self.hc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(self.hc._boottime_epoch())

    def test_registered_in_run_all_checks(self):
        tree = ast.parse((REPO / "src" / "health-check.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_all_checks")
        called = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        self.assertIn("check_host_uptime", called)


if __name__ == "__main__":
    unittest.main()
