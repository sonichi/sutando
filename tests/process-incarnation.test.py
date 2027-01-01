#!/usr/bin/env python3
"""`<pid>:<start time>`: the same text on every host, and a reused pid never passes for the process it replaced."""
import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import process_incarnation  # noqa: E402
from outbox import OwnerState, ProcessIdentity  # noqa: E402

LSTART = "%a %b %d %H:%M:%S %Y"


def ended_pid():
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    pid = gone.pid
    del gone        # on Windows an open handle keeps the ended process, and its number, findable
    return pid


class Incarnation(unittest.TestCase):
    def test_the_start_text_is_ps_lstart_in_utc_with_single_spaces(self):
        # A single-digit day: ps pads it with a space, this text does not.
        epoch = datetime(2026, 10, 8, 2, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(process_incarnation.lstart_text(epoch), "Thu Oct 8 02:00:00 2026")
        self.assertEqual(process_incarnation.lstart_text(epoch + 86400 * 10), "Sun Oct 18 02:00:00 2026")

    def test_this_process_has_one_stable_incarnation(self):
        first = process_incarnation.incarnation(os.getpid())
        self.assertTrue(first.startswith(f"{os.getpid()}:"), first)
        started = datetime.strptime(first.split(":", 1)[1], LSTART).replace(tzinfo=timezone.utc).timestamp()
        self.assertLess(abs(time.time() - started), 3600)
        self.assertEqual(process_incarnation.incarnation(str(os.getpid())), first)

    def test_no_process_no_incarnation(self):
        for pid in ("12x", "", ended_pid()):
            self.assertEqual(process_incarnation.incarnation(pid), "", pid)

    def test_the_command_prints_it_or_exits_1(self):
        script = str(REPO / "src/process_incarnation.py")
        out = subprocess.run([sys.executable, script, str(os.getpid())], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, process_incarnation.incarnation(os.getpid())))
        out = subprocess.run([sys.executable, script, str(ended_pid())], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertEqual(subprocess.run([sys.executable, script], capture_output=True).returncode, 2)

    def test_what_the_command_says_when_it_cannot_ask(self):
        said, told = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(told):
            self.assertEqual(process_incarnation.main([str(os.getpid())]), 0)
            self.assertEqual(said.getvalue().strip(), process_incarnation.incarnation(os.getpid()))
            self.assertEqual(process_incarnation.main([]), 2)
            self.assertIn("usage", told.getvalue())
            for failure in (OSError("no ps"), subprocess.TimeoutExpired("ps", 5)):
                with mock.patch.object(process_incarnation, "incarnation", side_effect=failure):
                    self.assertEqual(process_incarnation.main(["1"]), 1)

    def test_windows_builds_the_text_from_the_creation_time(self):
        for state, usec, text in ((OwnerState.ALIVE, 1_800_000_000_999_999, process_incarnation.lstart_text(1_800_000_000)),
                                  (OwnerState.ALIVE, None, ""), (OwnerState.DEAD, None, ""), (OwnerState.UNKNOWN, None, "")):
            with mock.patch("outbox.process_identity", return_value=ProcessIdentity(42, state, usec)) as asked:
                self.assertEqual(process_incarnation.incarnation("42", platform="win32"), text and f"42:{text}")
                asked.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main()
