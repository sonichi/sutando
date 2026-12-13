#!/usr/bin/env python3
"""check_ephemeral_port_pressure: warn on the symptom (stuck sockets over half the ephemeral range), not on uptime."""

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
FIRST, LAST = 49152, 65535  # 16384 ports inclusive; half = 8192
RANGE = {"net.inet.ip.portrange.first": FIRST, "net.inet.ip.portrange.last": LAST}


def _load():
    spec = importlib.util.spec_from_file_location("hc", REPO / "src" / "health-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPortPressure(unittest.TestCase):
    def setUp(self):
        self.hc = _load()

    def _run(self, counts, platform="darwin", up_days=59):
        reads = list(counts)
        sleeps = []

        def sysctl(key):
            return RANGE[key] if key in RANGE else reads.pop(0)

        r = self.hc.check_ephemeral_port_pressure(platform=platform, sysctl=sysctl, sleep=sleeps.append,
                                              boottime=lambda: NOW - up_days * DAY, now=NOW)
        return r, sleeps

    def test_long_uptime_with_healthy_count_does_not_warn(self):
        r, _ = self._run([500], up_days=59)
        self.assertEqual(r["status"], "ok", r)

    def test_high_count_that_drains_gives_no_warning(self):
        r, _ = self._run([31000, 20000])
        self.assertEqual(r["status"], "ok", r)

    def test_high_count_that_stays_flat_warns(self):
        r, _ = self._run([31000, 31000], up_days=59)
        self.assertEqual(r["status"], "warn", r)
        for word in ("sustained ephemeral-port pressure", "TIME_WAIT", "leaking", "EADDRNOTAVAIL", "reboot", "59 days"):
            self.assertIn(word, r["detail"])
        self.assertIn("some macOS builds", r["detail"])

    def test_exactly_at_threshold_is_ok_and_range_is_inclusive(self):
        self.assertEqual(self._run([8192])[0]["status"], "ok")
        self.assertEqual(self._run([8193, 8193])[0]["status"], "warn")

    def test_non_darwin_skipped(self):
        r, _ = self._run([], platform="linux")
        self.assertEqual((r["status"], r["detail"]), ("ok", "not macOS — skipped"))

    def test_failed_sysctl_is_warn_did_not_run(self):
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=lambda k: None)
        self.assertEqual(r["status"], "warn")
        self.assertIn("did not run", r["detail"])

    def test_failed_second_read_is_warn_did_not_run(self):
        seq = iter([31000, None])
        r = self.hc.check_ephemeral_port_pressure(
            platform="darwin", sleep=lambda s: None,
            sysctl=lambda k: RANGE[k] if k in RANGE else next(seq))
        self.assertEqual(r["status"], "warn")
        self.assertIn("did not run", r["detail"])

    def test_sysctl_int_parses_and_rejects(self):
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="123\n")):
            self.assertEqual(self.hc._sysctl_int("x"), 123)
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="junk")):
            self.assertIsNone(self.hc._sysctl_int("x"))
        with mock.patch.object(self.hc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(self.hc._sysctl_int("x"))

    def test_boottime_parser(self):
        out = "{ sec = 1700000000, usec = 123 } Tue Nov 14 22:13:20 2023\n"
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(self.hc._boottime_epoch(), 1700000000)
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="garbage")):
            self.assertIsNone(self.hc._boottime_epoch())

    def test_sleep_only_when_over_threshold(self):
        self.assertEqual(self._run([100])[1], [])
        self.assertEqual(self._run([31000, 31000])[1], [self.hc.PORT_RECHECK_S])

    def test_real_sleep_not_called_on_a_healthy_host(self):
        with mock.patch.object(self.hc.time, "sleep") as sl:
            self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=lambda k: RANGE.get(k, 5))
        sl.assert_not_called()

    def test_registered_in_run_all_checks(self):
        tree = ast.parse((REPO / "src" / "health-check.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_all_checks")
        called = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        self.assertIn("check_ephemeral_port_pressure", called)


if __name__ == "__main__":
    unittest.main()
