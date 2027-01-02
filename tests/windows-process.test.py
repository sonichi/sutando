#!/usr/bin/env python3
"""What src/windows_process.py makes of the system's answers, with the system calls imitated.

On Windows the last class asks about this very process as well.
Run: python3 tests/windows-process.test.py
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes  # noqa: F401 - loaded before a test names this system Windows
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import outbox  # noqa: E402
import windows_process as wp  # noqa: E402

EPOCH = 116444736000000000  # 1970 in the system's 100 ns ticks since 1601


class Row(ctypes.Structure):
    _fields_ = [("next", ctypes.c_uint32), ("threads", ctypes.c_uint32), ("reserved", ctypes.c_int64 * 3),
                ("created", ctypes.c_int64), ("user", ctypes.c_int64), ("kernel", ctypes.c_int64),
                ("name_len", ctypes.c_ushort), ("name_max", ctypes.c_ushort), ("name", ctypes.c_void_p),
                ("priority", ctypes.c_int32), ("pid", ctypes.c_void_p), ("parent", ctypes.c_void_p)]


class Imitated(unittest.TestCase):
    def windows(self, **libraries):
        """This system named Windows, with `libraries` as its DLLs."""
        stack = [mock.patch.object(wp.os, "name", "nt"),
                 mock.patch.object(ctypes, "WinDLL", create=True, side_effect=lambda name, **_: libraries[name])]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)

    def process_list(self, *rows, too_small=0, status=0, cut=False):
        calls = []

        def query(_kind, buf, size, needed):
            calls.append(size)
            if len(calls) <= too_small:
                needed._obj.value = size + 10
                return 0xC0000004
            step = ctypes.sizeof(Row)
            for n, (pid, created) in enumerate(rows):
                row = Row.from_buffer(buf, n * step)
                row.next, row.pid, row.created = (step if n + 1 < len(rows) or cut else 0), pid, created
                row.parent = None if n == 0 else rows[n - 1][0]  # each started by the one before it
            needed._obj.value = len(rows) * step
            return status
        library = mock.Mock()
        library.NtQuerySystemInformation = mock.Mock(side_effect=query)
        self.windows(ntdll=library)
        return calls

    def test_a_listed_process_has_its_start_and_another_is_absent(self):
        sizes = self.process_list((None, 0), (41, EPOCH + 70), (42, EPOCH + 90), too_small=2)
        self.assertEqual(wp.creation_usec(42), (True, 9))
        self.assertEqual(wp.creation_usec(43), (False, None))
        self.assertGreater(sizes[2], sizes[0])
        self.assertEqual(wp.processes(), [(0, 0, -EPOCH // 10), (41, 0, 7), (42, 41, 9)])
        for bad in (0, -1, True, "7", 1 << 40):
            self.assertEqual(wp.creation_usec(bad), (None, None))

    def test_a_list_that_cannot_be_read_is_no_answer(self):
        self.process_list((41, EPOCH), status=0xC0000001)
        self.assertEqual((wp.creation_usec(41), wp.processes()), ((None, None), None))
        self.windows(ntdll=mock.Mock(spec=[]))
        self.assertEqual((wp.creation_usec(41), wp.processes()), ((None, None), None))

    def test_a_list_cut_short_never_says_a_process_ended(self):
        self.process_list((41, EPOCH + 70), cut=True)
        self.assertEqual((wp.creation_usec(41), wp.creation_usec(42)), ((True, 7), (None, None)))
        self.assertIsNone(wp.processes())

    def test_a_process_that_may_not_be_opened_is_judged_by_the_list(self):
        api = mock.Mock()
        api.OpenProcess.return_value = 0
        for listed, state, start in (((True, 9), "ALIVE", 9), ((False, None), "DEAD", None), ((None, None), "UNKNOWN", None)):
            with mock.patch.object(outbox, "_windows_api", return_value=api), \
                    mock.patch.object(outbox.ctypes, "get_last_error", create=True, return_value=5), \
                    mock.patch.object(wp, "creation_usec", return_value=listed):
                seen = outbox._windows_process_identity(41)
            self.assertEqual((seen.state.value, seen.start_usec), (state, start))

    def command(self, text, *, opens=True, status=0):
        kernel, ntdll = mock.Mock(), mock.Mock()
        kernel.OpenProcess.return_value = 5 if opens else 0
        held = ctypes.create_unicode_buffer(text or "")

        class Text(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort), ("at", ctypes.c_void_p)]

        def query(_handle, _kind, buf, _size, needed):
            needed._obj.value = 0 if text is None else ctypes.sizeof(Text)
            if buf is not None and status == 0:
                answer = Text.from_buffer(buf)
                answer.length, answer.at = 2 * len(text), ctypes.addressof(held)
            return status
        ntdll.NtQueryInformationProcess = mock.Mock(side_effect=query)
        self.windows(kernel32=kernel, ntdll=ntdll)
        with mock.patch.object(ctypes, "wstring_at", side_effect=lambda _at, n: held.value[:n]):
            found = wp.command_line("41")
        self.assertEqual(kernel.CloseHandle.call_count, int(opens))
        return found

    def test_the_command_line_of_a_process(self):
        self.assertEqual(self.command('"C:/a b/python.exe" x'), '"C:/a b/python.exe" x')
        self.assertIsNone(self.command("x", opens=False))
        self.assertIsNone(self.command(None))
        self.assertIsNone(self.command("x", status=1))
        for bad in ("x", None, 0):
            self.assertIsNone(wp.command_line(bad))
        self.windows(kernel32=mock.Mock(), ntdll=mock.Mock(spec=[]))
        self.assertIsNone(wp.command_line(41))

    def test_it_is_split_by_the_system_and_the_memory_is_given_back(self):
        shell, kernel = mock.Mock(), mock.Mock()

        def split(line, count):
            words = line.split("|")
            count._obj.value = len(words)
            return words
        shell.CommandLineToArgvW = mock.Mock(side_effect=split)
        self.windows(shell32=shell, kernel32=kernel)
        self.assertEqual(wp.split_command_line("a b|c"), ["a b", "c"])
        self.assertEqual(kernel.LocalFree.call_count, 1)
        self.assertIsNone(wp.split_command_line("  "))
        shell.CommandLineToArgvW.side_effect = lambda *_: None
        self.assertIsNone(wp.split_command_line("a"))
        self.windows(shell32=mock.Mock(spec=[]))
        self.assertIsNone(wp.split_command_line("a"))

    @unittest.skipIf(sys.platform == "win32", "other systems")
    def test_other_systems_get_no_answer(self):
        self.assertEqual(wp.creation_usec(os.getpid()), (None, None))
        self.assertIsNone(wp.command_line(os.getpid()))
        self.assertIsNone(wp.split_command_line("a"))


@unittest.skipUnless(sys.platform == "win32", "real Windows processes")
class Real(unittest.TestCase):
    def test_a_running_child_is_read_as_it_was_started(self):
        words = [sys.executable, "-c", "import sys; sys.stdin.read()", 'a "b" c', "日本 \\"]
        child = subprocess.Popen(words, stdin=subprocess.PIPE)
        try:
            self.assertEqual(wp.argv_vector(child.pid), words)
            self.assertEqual(wp.creation_usec(child.pid), (True, outbox.process_identity(child.pid).start_usec))
        finally:
            child.communicate(timeout=20)


if __name__ == "__main__":
    unittest.main()
