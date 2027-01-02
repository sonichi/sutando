#!/usr/bin/env python3
"""A process this user may not open is still identified on Windows, from the system's process list.

Without it a holder record left by the last session, whose pid a service now has, read as
"unobserved" and kept the work root held until the next sign-in.

Run:
    python tests/windows-process-list.test.py
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow"))
from ag2_sparrow import outbox, windows_process  # noqa: E402

ABSENT = 0xFFFFFFF0


class OffWindows(unittest.TestCase):
    def test_other_systems_get_no_answer(self):
        with mock.patch.object(windows_process.os, "name", "posix"):
            self.assertEqual(windows_process.creation_usec(os.getpid()), (None, None))
            self.assertIsNone(windows_process.processes())


@unittest.skipUnless(os.name == "nt", "the Windows process list")
class ProcessList(unittest.TestCase):
    def denied(self):
        """OpenProcess refused with access denied, as for a service's process."""
        api = mock.Mock()
        api.OpenProcess.return_value = 0
        return mock.patch.multiple(outbox, _windows_api=lambda: api,
                                   ctypes=mock.Mock(get_last_error=lambda: 5))

    def test_the_list_and_the_handle_agree_on_this_process(self):
        listed, usec = windows_process.creation_usec(os.getpid())
        self.assertIs(listed, True)
        self.assertEqual(usec, outbox.process_identity(os.getpid()).start_usec)

    def test_this_process_is_listed_below_the_one_that_started_it(self):
        mine = [row for row in windows_process.processes() if row[0] == os.getpid()]
        self.assertEqual(mine, [(os.getpid(), os.getppid(), outbox.process_identity(os.getpid()).start_usec)])

    def test_a_pid_nobody_has_is_not_listed(self):
        self.assertEqual(windows_process.creation_usec(ABSENT), (False, None))
        for bad in (0, -1, True, "7", 1 << 40):
            self.assertEqual(windows_process.creation_usec(bad), (None, None))

    def test_a_process_that_cannot_be_opened_is_alive_with_its_start(self):
        me = outbox.process_identity(os.getpid())
        with self.denied():
            seen = outbox.process_identity(os.getpid())
            gone = outbox.process_identity(ABSENT)
        self.assertEqual((seen.state, seen.start_usec), (outbox.OwnerState.ALIVE, me.start_usec))
        self.assertEqual(gone.state, outbox.OwnerState.DEAD)

    def test_an_unreadable_list_stays_unknown(self):
        with self.denied(), mock.patch.object(windows_process, "creation_usec", lambda pid: (None, None)):
            self.assertEqual(outbox.process_identity(os.getpid()).state, outbox.OwnerState.UNKNOWN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
