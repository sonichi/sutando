#!/usr/bin/env python3
"""The lock helper a shell uses where it cannot hand its own open file to Python."""

from __future__ import annotations

import errno
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import lock_holder  # noqa: E402
import tmux_pane_keys  # noqa: E402

from file_lock import try_lock_fd  # noqa: E402

HOLDER = str(REPO / "src" / "lock_holder.py")


class _Stdin:
    """Runs `then` at the moment the holder starts waiting, which is while the lock is held."""

    def __init__(self, then):
        self._then = then

    def read(self):
        self._then()
        return b""


class LockHolderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "a.lock")

    def _free(self) -> bool:
        with open(self.path, "ab") as stream:
            return try_lock_fd(stream.fileno())

    def test_it_says_held_and_keeps_the_lock_until_stdin_closes(self):
        seen, out = [], io.StringIO()
        rc = lock_holder.hold(self.path, 1.0, stdin=_Stdin(lambda: seen.append((out.getvalue(), self._free()))), stdout=out)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [("held\n", False)])
        self.assertTrue(self._free())

    def test_a_failure_that_is_not_another_holder_is_raised(self):
        failed = OSError(errno.EIO, "Input/output error")
        with mock.patch("file_lock.lock_fd", side_effect=failed), self.assertRaises(OSError) as raised:
            lock_holder.hold(self.path, 1.0, stdin=_Stdin(lambda: None), stdout=io.StringIO())
        self.assertEqual(raised.exception.errno, errno.EIO)

    def test_a_lock_kept_elsewhere_for_the_whole_wait_is_busy_and_nothing_is_said(self):
        first = subprocess.Popen([sys.executable, HOLDER, self.path, "5"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(first.stdout.readline().strip(), b"held")
            second = subprocess.run([sys.executable, HOLDER, self.path, "0.2"], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30)
            self.assertEqual((second.returncode, second.stdout), (lock_holder.BUSY, b""))
            out = io.StringIO()
            self.assertEqual(lock_holder.hold(self.path, 0.1, stdin=_Stdin(self.fail), stdout=out), lock_holder.BUSY)
            self.assertEqual(out.getvalue(), "")
            with open(self.path, "ab") as stream:
                self.assertEqual(tmux_pane_keys._lock_fd(stream.fileno()), tmux_pane_keys.BUSY)
        finally:
            first.stdin.close()
            self.assertEqual(first.wait(timeout=30), 0)
        self.assertTrue(self._free())

    def test_a_waiting_holder_takes_the_lock_once_it_is_freed(self):
        first = subprocess.Popen([sys.executable, HOLDER, self.path, "5"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(first.stdout.readline().strip(), b"held")
        second = subprocess.Popen([sys.executable, HOLDER, self.path, "20"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            first.stdin.close()
            first.wait(timeout=30)
            self.assertEqual(second.stdout.readline().strip(), b"held")
        finally:
            second.stdin.close()
            self.assertEqual(second.wait(timeout=30), 0)

    def test_settling_a_line_locks_the_mutex_once(self):
        # Windows refuses a second lock on the same open file, also to the process that holds it.
        with tempfile.TemporaryDirectory(dir="/tmp" if sys.platform == "darwin" else None) as tmp, \
                mock.patch.object(tmux_pane_keys, "_typist", return_value=("%1", False, "t")), \
                mock.patch.object(tmux_pane_keys, "_lock_fd", side_effect=[0, tmux_pane_keys.BUSY]), \
                mock.patch.object(tmux_pane_keys, "_pane_run"), \
                mock.patch.object(tmux_pane_keys, "settle_left", return_value=(0, "cut", 0)):
            self.assertEqual(tmux_pane_keys.settle_line(str(Path(tmp) / "s"), "=core:"), (0, "cut"))

    def test_a_killed_holder_frees_the_lock(self):
        first = subprocess.Popen([sys.executable, HOLDER, self.path, "5"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(first.stdout.readline().strip(), b"held")
        first.kill()
        first.wait(timeout=30)
        first.stdin.close()
        first.stdout.close()
        self.assertTrue(self._free())


if __name__ == "__main__":
    unittest.main()
