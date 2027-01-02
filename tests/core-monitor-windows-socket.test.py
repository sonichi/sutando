#!/usr/bin/env python3
"""On Windows one tmux socket has one core monitor, in whatever case or slashes its path is written.

Windows opens C:\\Ws\\t.sock and c:/ws/T.SOCK as one file, so a monitor on the one is a monitor on the
other. The reload (src/core_monitor_reload.py) reads a made-up process table here with Windows' path rules, and
the launcher's own part (src/agent/core-monitor.sh) hands it native paths. On Windows real ones run too.

Run: python3 tests/core-monitor-windows-socket.test.py
"""
from __future__ import annotations

import contextlib
import ctypes  # noqa: F401 - loaded before a test names this system Windows
import ntpath
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from host_bash import bash_exe  # noqa: E402

BASH = bash_exe()       # named by variables the isolation takes away
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Without these PowerShell needs more than half a minute to read the process table.
PROFILE = {k: os.environ[k] for k in ("LOCALAPPDATA", "USERPROFILE", "PSModulePath") if k in os.environ}
isolate_os_environ()

import core_monitor_reload as cmr  # noqa: E402
import sutando_platform  # noqa: E402

RUNS = r'"C:\Py\python.exe" "C:\App Dir\src\core-input-watch.py" --socket "C:\Users\Ann B\Ws\t.sock" --session sutando-core'
LAUNCH = """. "$1/src/agent/host-proc.sh"; . "$1/src/agent/core-monitor.sh"
sutando_host_windows() { return 0; }
cygpath() { printf 'C:%s\\n' "$2"; }
C:/py() { case "$2" in files) printf '%s\\r\\n' "$HERE/src/core-input-watch.py" "$HERE/src/file_lock.py" ;; *) printf '%s\\n' "$@" ;; esac; }
HERE=$1; sutando_ensure_core_monitor /py /repo /ws/t.sock sutando-core /ws/out.json /tmp/log --more
"""


class OneMonitorPerSocket(unittest.TestCase):
    def found(self, socket: str, command: str = RUNS):
        """The pids the reload finds for `socket` in a made-up Windows process table."""
        with mock.patch.object(cmr.os, "name", "nt"), mock.patch.object(cmr.os.path, "normcase", ntpath.normcase), \
                mock.patch.object(cmr.os.path, "realpath", lambda p: p), \
                mock.patch.object(cmr.os.path, "basename", ntpath.basename), \
                mock.patch.object(sutando_platform, "process_snapshot", lambda: f"PID PPID ARGS\n41 1 {command}"):
            return cmr._pgrep(socket)

    def test_a_running_monitor_is_found_in_any_case_and_with_either_slash(self):
        for socket in (r"C:\Users\Ann B\Ws\t.sock", "c:/users/ann b/ws/T.SOCK", "C:/Users/Ann B/Ws/t.sock"):
            self.assertEqual(self.found(socket), [41], socket)

        self.assertEqual(self.found("C:/Users/Ann B/Ws/t.sock", RUNS.replace("core-input-watch.py", "CORE-INPUT-WATCH.PY")), [41])

    @unittest.skipUnless(sys.platform == "win32", "Windows splits the command line itself")
    def test_a_socket_named_inside_a_quoted_argument_is_not_the_monitor_s(self):
        command = RUNS + subprocess.list2cmdline(["", "--retry-cmd", 'cmd /c "restart --socket C:/Ws/other.sock --wait"'])[2:]
        self.assertEqual(self.found("C:/Users/Ann B/Ws/t.sock", command), [41])
        self.assertIsNone(self.found("C:/Ws/other.sock", command))

    def test_another_socket_or_another_program_is_no_monitor_of_this_one(self):
        for socket in ("C:/Users/Ann B/Ws/other.sock", "C:/Users/Ann B/Ws/t.soc", "C:/Users/Ann B/Ws/txsock"):
            self.assertIsNone(self.found(socket), socket)
        for command in (RUNS.replace("core-input-watch", "other-watch"), RUNS.replace("t.sock", "txsock"),
                        RUNS.replace("t.sock", "t.sock backup"), r'python helper.py --socket "C:\Users\Ann B\Ws\t.sock" --inspect core-input-watch.py'):
            self.assertIsNone(self.found("C:/Users/Ann B/Ws/t.sock", command), command)

    def test_the_launcher_hands_native_paths_and_a_version_to_the_reload(self):
        # The Claude launcher loads core-monitor.sh without host-proc.sh.
        alone = LAUNCH.replace('. "$1/src/agent/host-proc.sh"; ', "OSTYPE=msys; ").replace("sutando_host_windows() { return 0; }\n", "")
        self.assertNotIn("host", alone)
        for launch in (LAUNCH, alone):
            with self.subTest(launch=launch):
                self.launched(launch)

    def launched(self, launch: str):
        done = subprocess.run([BASH, "-c", launch, "x", REPO.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        words = done.stdout.split("\n")
        self.assertEqual(words[:10], ["C:/repo/src/core_monitor_reload.py", "ensure", "--socket", "C:/ws/t.sock", "--session",
                                      "sutando-core", "--out", "C:/ws/out.json", "--log", "C:/tmp/log"])
        self.assertRegex(words[11], r"^\d+-\d+-a\d+$")
        self.assertEqual(words[12:-1], ["--", "C:/py", "C:/repo/src/core-input-watch.py", "--socket", "C:/ws/t.sock", "--session",
                                        "sutando-core", "--out", "C:/ws/out.json", "--more"])

    @unittest.skipUnless(sys.platform == "win32", "real Windows processes")
    @mock.patch.dict(os.environ, PROFILE if sys.platform == "win32" else {})
    def test_a_second_launch_starts_no_second_monitor(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            socket = Path(td) / "state" / "t.sock"
            script = '. "$1/src/agent/host-proc.sh"; . "$1/src/agent/core-monitor.sh"; ' \
                     'sutando_ensure_core_monitor "$2" "$1" "$3" core "$4" "$5"'
            args = [Path(p).as_posix() for p in (REPO, sys.executable, socket, socket.with_name("out.json"), socket.with_name("log"))]
            args = [subprocess.run([BASH, "-c", 'cygpath -u "$1"', "x", a], capture_output=True, text=True, timeout=30).stdout.strip() for a in args]
            socket.parent.mkdir()

            def launch():
                done = subprocess.run([BASH, "-c", script, "x", *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=120)
                return (cmr._pgrep(str(socket)) or []), done.stderr

            started = []

            def stop_all():
                for pid in started:
                    with contextlib.suppress(OSError):  # already ending
                        os.kill(pid, 9)

            self.addCleanup(stop_all)
            first, said = launch()
            started += first
            self.assertEqual(len(first), 1, said)
            self.assertEqual(launch(), (first, ""))
            os.kill(started.pop(), 9)  # its number may be another process's by the time of the cleanup
            again, said = launch()
            started += again
            self.assertEqual(len(again), 1, said)
            self.assertNotEqual(again, first)
            os.kill(started.pop(), 9)

    def test_the_reload_compares_and_locks_a_socket_as_windows_does(self):
        a, b = r"C:\Ws\t.sock", "c:/ws/T.SOCK"
        with mock.patch.object(cmr.os.path, "normcase", ntpath.normcase), \
                mock.patch.object(cmr.os.path, "realpath", lambda p: p):
            self.assertTrue(cmr._same_path(a, b))
            self.assertFalse(cmr._same_path(a, "c:/ws/other.sock"))
            self.assertEqual(cmr.lock_path(a, "s", "/ws/out"), cmr.lock_path(b, "s", "/ws/out"))
            self.assertNotEqual(cmr.lock_path(a, "s", "/ws/out"), cmr.lock_path(a, "S", "/ws/out"))

    @unittest.skipIf(sys.platform == "win32", "elsewhere case counts")
    def test_elsewhere_two_cases_are_two_sockets(self):
        self.assertFalse(cmr._same_path("/no/such/t.sock", "/no/such/T.sock"))
        self.assertNotEqual(cmr.lock_path("/ws/t.sock", "s", "/ws/out"), cmr.lock_path("/ws/T.sock", "s", "/ws/out"))


if __name__ == "__main__":
    unittest.main()
