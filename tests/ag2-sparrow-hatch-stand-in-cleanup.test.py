#!/usr/bin/env python3
"""A stand-in Sparrow started by a case of test_hatch_adapter.py never outlives that case's temp folder.

One still writing there while the folder is removed fails the case after every check has passed. Each test
here runs a small real case on that file's own Base and looks at what is left once its cleanups have run.

Run: python3 tests/ag2-sparrow-hatch-stand-in-cleanup.test.py
"""
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packages" / "ag2-sparrow" / "tests"))
import test_hatch_adapter as ha  # noqa: E402

# Ignores TERM, and it and its child keep writing into `state`; bounded, so a broken cleanup cannot fill a disk.
WRITER = """#!/bin/sh
trap '' TERM
state=$(dirname "$(dirname "$0")")/state
write() { i=0; while [ $i -lt 20000 ]; do : > "$state/$1$i"; i=$((i+1)); done; }
write child & write self
sleep 60
"""


def wait_until(true, seconds=10):
    deadline = time.monotonic() + seconds
    while not true() and time.monotonic() < deadline:
        time.sleep(0.02)
    return true()


def group_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:  # macOS, while only zombies are left
        pass
    return False


def run_case(body):
    """Run `body(case)` as one case; (the case, its result). The case is kept, so its processes can be looked at."""
    class Case(ha.Base):
        def test(self):
            (self.home / "state").mkdir()
            self.exe = self.bin / ha.hatch_cli.SPARROW_COMMAND
            ha.executable(self.exe, WRITER)
            body(self)
    case, result = Case("test"), unittest.TestResult()
    case.run(result)
    return case, result


def start_writer(case, **kw):
    proc = subprocess.Popen([str(case.exe)], **kw)
    for name in ("self0", "child0"):
        case.assertTrue(wait_until((case.home / "state" / name).exists), name)
    return proc


class StandInCleanup(unittest.TestCase):
    def passed(self, case, result):
        self.assertEqual([t for _, t in result.errors + result.failures], [])
        self.assertFalse(case.home.exists())

    def test_one_the_case_leaves_running_is_killed_with_its_child(self):
        case, result = run_case(lambda c: start_writer(c, start_new_session=True))
        self.passed(case, result)
        (proc,) = case.sparrows
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertTrue(wait_until(lambda: group_gone(proc.pid)), "its child is still running")

    def test_one_that_ended_by_itself_is_not_signalled(self):
        def body(c):
            ha.executable(c.exe, "#!/bin/sh\nexit 3\n")
            subprocess.Popen([str(c.exe)], start_new_session=True).wait(10)
        with mock.patch.object(os, "killpg", side_effect=AssertionError("signalled")):
            case, result = run_case(body)
        self.passed(case, result)
        self.assertEqual([p.returncode for p in case.sparrows], [3])

    def test_one_the_case_stops_itself_is_waited_for_and_not_signalled(self):
        def body(c):
            ha.executable(c.exe, "#!/bin/sh\nexec sleep 60\n")
            c.addCleanup(subprocess.Popen([str(c.exe)]).kill)
        with mock.patch.object(os, "killpg", side_effect=AssertionError("signalled")):
            case, result = run_case(body)
        self.passed(case, result)
        self.assertEqual([p.returncode for p in case.sparrows], [-signal.SIGKILL])

    def test_other_processes_a_case_starts_are_left_to_it(self):
        case, result = run_case(lambda c: subprocess.run(["true"], check=True))
        self.passed(case, result)
        self.assertEqual(case.sparrows, [])


if __name__ == "__main__":
    unittest.main()
