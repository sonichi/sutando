#!/usr/bin/env python3
"""has_exited and wait_exited (tests/_helpers/process_group.py): a process that is gone or a zombie has exited; one
that still answers has not, whatever `ps` does.

Run: python3 tests/process-group-exited.test.py
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers import process_group as pg  # noqa: E402


class Exited(unittest.TestCase):
    def setUp(self):
        self.child = pg.popen_bound([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (self.child.kill(), self.child.wait()))

    def ps(self, **said):
        """`ps` as it answers when it fails, or an error starting it."""
        if "error" in said:
            return mock.patch.object(pg.subprocess, "run", side_effect=said["error"])
        done = subprocess.CompletedProcess([], said.get("rc", 0), said.get("out", ""), said.get("err", ""))
        return mock.patch.object(pg.subprocess, "run", return_value=done)

    def test_a_running_one_has_not(self):
        self.assertFalse(pg.has_exited(self.child.pid))
        self.assertFalse(pg.wait_exited(self.child.pid, 0.2))

    def test_a_killed_one_has_before_and_after_it_is_reaped(self):
        self.child.kill()
        self.assertTrue(pg.wait_exited(self.child.pid), "a zombie")
        self.assertIsNone(self.child.returncode, "nobody reaped it yet")
        self.child.wait()
        self.assertTrue(pg.has_exited(self.child.pid), "gone")

    def test_a_ps_that_fails_is_no_exit(self):
        for said in ({"rc": 1}, {"rc": 1, "err": "ps: cannot get process list"}, {"rc": 0}, {"error": FileNotFoundError("ps")},
                     {"error": PermissionError("ps")}):
            with self.subTest(said=said), self.ps(**said):
                with self.assertRaisesRegex(RuntimeError, "ps gave no state for pid"):
                    pg.has_exited(self.child.pid)
                with self.assertRaises(RuntimeError):
                    pg.wait_exited(self.child.pid, 0.2)

    def test_a_ps_that_fails_once_is_asked_again(self):
        real, calls = subprocess.run, []

        def once(*a, **k):
            calls.append(a)
            return subprocess.CompletedProcess([], 1, "", "busy") if len(calls) == 1 else real(*a, **k)
        self.child.kill()
        with mock.patch.object(pg.subprocess, "run", side_effect=once):
            self.assertTrue(pg.wait_exited(self.child.pid))
        self.assertGreater(len(calls), 1)

    def test_one_that_goes_while_ps_is_asked_has(self):
        def gone(*_a, **_k):
            self.child.kill()
            self.child.wait()
            return subprocess.CompletedProcess([], 1, "", "")
        with mock.patch.object(pg.subprocess, "run", side_effect=gone):
            self.assertTrue(pg.has_exited(self.child.pid))


if __name__ == "__main__":
    unittest.main()
