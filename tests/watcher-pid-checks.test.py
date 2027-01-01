"""Exercise watcher verdicts and monitor reload decisions without operating on real processes."""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

# PowerShell keeps its module cache there; without it every start searches all modules.
POWERSHELL_PLACES = {name: os.environ[name] for name in ("LOCALAPPDATA", "USERPROFILE", "PSModulePath")
                     if name in os.environ}
isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import core_monitor_reload as monitor  # noqa: E402
import watcher_identity as watcher  # noqa: E402


class ShellPidChecks(unittest.TestCase):
    def setUp(self):
        self.windows = SimpleNamespace(**vars(os))
        self.windows.name = "nt"
        self.windows.kill = Mock(side_effect=AssertionError("unexpected native probe"))

    def verdict(self, system, seen):
        out = io.StringIO()
        with patch.object(watcher, "os", system), patch.object(watcher, "inspect_pid", return_value=seen), \
                contextlib.redirect_stdout(out):
            rc = watcher.main(["987"])
        return rc, out.getvalue().splitlines()

    def test_unreadable_shell_pid_keeps_the_sentinel_reserved(self):
        seen = watcher.Inspection(False, None, None, "", "no snapshot")
        self.assertEqual(self.verdict(self.windows, seen), (2, ["unknown", "why=no snapshot"]))
        self.windows.kill.assert_not_called()
        unix = SimpleNamespace(name="posix", kill=Mock(side_effect=ProcessLookupError))
        rc, lines = self.verdict(unix, seen)
        self.assertEqual((rc, lines[0]), (0, "dead"))
        unix.kill.assert_called_once_with(987, 0)

        seen = watcher.Inspection(True, True, ["inbox"], "watcher inbox", "")
        self.assertEqual(self.verdict(self.windows, seen), (0, ["watcher", "why=watcher inbox"]))
        self.windows.kill.assert_not_called()

    def test_on_windows_only_a_process_that_names_the_script_is_read(self):
        read = []
        def reader(pid):
            read.append(pid)
            return ["bash", "/r/src/watch-tasks-stream.sh", "/inbox"]
        with patch.object(watcher, "WINDOWS", True), patch.object(watcher, "proc_argv_vector", reader):
            for given in (None, watcher.proc_argv_vector):
                self.assertIs(watcher.is_watcher_argv("python other.py", 1, given), False)
                self.assertEqual(read, [])
                self.assertIs(watcher.is_watcher_argv("bash /r/src/watch-tasks-stream.sh /inbox", 2, given), True)
                self.assertEqual(read, [2])
                read.clear()

    def test_a_windows_watcher_is_known_by_any_name_of_its_shell(self):
        script = "F:/a b/src/watch-tasks-stream.sh"
        inbox = ["--role", "session", "--inbox", "/f/W/tasks"]
        shells = ("bash", "/usr/bin/bash", "bash.exe", "C:\\Program Files\\Git\\usr\\bin\\Bash.EXE")
        vectors = {n: [shell, script, *inbox] for n, shell in enumerate(shells, 1)}
        vectors[os.getpid()] = ["bash", script, *inbox]     # an MSYS pid may equal this process's own
        vectors[9] = ["C:/t/node.exe", script, *inbox]
        rows = "PID PPID ARGS\n" + "".join(f"{pid} 1 {' '.join(v)}\n" for pid, v in vectors.items())
        asked = []

        def host(argv, **_kwargs):
            asked.append(argv)
            if "--argv" in argv:
                return SimpleNamespace(returncode=0, stdout="\0".join(vectors[int(argv[-1])]).encode() + b"\0")
            return SimpleNamespace(returncode=0, stdout=rows)
        with patch.object(watcher, "WINDOWS", True), patch("host_bash.bash_exe", return_value="B"), \
                patch.object(watcher.subprocess, "run", side_effect=host), \
                patch.object(watcher.os.path, "realpath", side_effect=lambda p, **_: str(p)), \
                patch.object(watcher.os.path, "normcase", side_effect=str.lower):
            found = watcher.inbox_holders("F:/W/tasks", exclude_pid=2, run=host)
            self.assertTrue(watcher.role_present("session", "F:/W/tasks", run=host))
        with patch.object(watcher, "WINDOWS", True), patch("host_bash.bash_exe", return_value="B"), \
                patch.object(watcher.subprocess, "run", side_effect=OSError("no shell")):
            self.assertIsNone(watcher.proc_argv_vector(1))
        self.assertEqual((found.observed, found.undecided), (True, 0))
        self.assertEqual(sorted(found.holders), sorted((pid, "session") for pid in (1, 3, 4, os.getpid())))
        self.assertEqual({Path(argv[1]).name for argv in asked}, {"host-ps.sh"})

    def on_windows(self, table, alive=True):
        """Windows' process table and liveness check, imitated; `table` None: it can't be read."""
        rows = None if table is None else "PID PPID ARGS\n" + "".join(f"{pid} 1 {cmd}\n" for pid, cmd in table)
        stack = contextlib.ExitStack()
        for patcher in (patch.object(monitor, "os", self.windows),
                        patch("sutando_platform.process_snapshot", return_value=rows),
                        patch("outbox.pid_alive", return_value=alive)):
            stack.enter_context(patcher)
        return stack

    def ensure(self, version="v2"):
        """(what `ensure` returned, the commands it started, what it said), with its own probes."""
        started, notices = [], []

        def spawn(command, log):
            started.append(command)
            return SimpleNamespace(pid=987, poll=lambda: None)
        with tempfile.TemporaryDirectory() as tmp:
            pid = monitor.ensure("/s/sock", "seat", str(Path(tmp) / "out.json"), version, ["monitor"],
                                 str(Path(tmp) / "log"), spawn=spawn, kill=self.windows.kill,
                                 say=notices.append, confirm_s=0)
        return pid, started, " ".join(notices)

    MONITOR = '"C:\\Program Files\\py\\python.exe" "C:/a b/src/core-input-watch.py" --socket {} --session seat'

    def test_a_monitor_that_ended_is_started_again_on_windows(self):
        others = [(5, self.MONITOR.format("/s/other")),
                  (6, self.MONITOR.format("/s/sock") + " --seat w1"),
                  (7, "python C:/a/src/core_monitor_reload.py ensure -- python core-input-watch.py --socket /s/sock")]
        with self.on_windows(others):
            pid, started, _ = self.ensure()
        self.assertEqual((pid, len(started)), (987, 1))
        self.windows.kill.assert_not_called()

    def test_a_running_monitor_is_left_alone_on_windows_whatever_its_version(self):
        for stamp, said in ((" --launch-stamp v2", ""), (" --launch-stamp v1", "not replaced while it runs")):
            out = ""
            with self.on_windows([(5, self.MONITOR.format('"/s/sock"') + stamp)]):
                self.assertEqual(monitor._pgrep("/s/sock"), [5])
                with tempfile.TemporaryDirectory() as tmp:
                    out = str(Path(tmp) / "out.json")
                    notices = []
                    spawn = Mock(side_effect=AssertionError("unexpected start"))
                    row = monitor._windows_argvs()[5] + ["--out", out]
                    with patch.object(monitor, "_windows_argvs", return_value={5: row}):
                        self.assertIsNone(monitor.ensure("/s/sock", "seat", out, "v2", ["monitor"], "log",
                                                         spawn=spawn, kill=self.windows.kill, say=notices.append))
            self.assertIn(said, " ".join(notices))
            self.assertEqual(bool(notices), bool(said))
        self.windows.kill.assert_not_called()

    def test_a_socket_path_is_read_whole(self):
        for sock in ("/a b/sock", "/a\u00a0b/sock"):  # only a space or a tab gets quotes from Windows
            quoted = f'"{sock}"' if " " in sock else sock
            with self.on_windows([(5, self.MONITOR.format(quoted))]):
                self.assertEqual(monitor._pgrep(sock), [5])

    def test_an_unreadable_process_table_starts_nothing_until_it_can_be_read(self):
        with self.on_windows(None):
            pid, started, said = self.ensure()
            self.assertEqual((pid, started), (None, []))
            self.assertIn("the process table could not be read", said)
        with self.on_windows([]):
            self.assertEqual(self.ensure()[0], 987)

    def test_a_process_missing_from_the_table_is_gone_only_when_that_is_confirmed(self):
        with self.on_windows([(987, "python x.py")]):
            self.assertEqual(monitor._argv(987), ["python", "x.py"])
        with self.on_windows([], alive=False):
            self.assertIsNone(monitor._argv(987))
        with self.on_windows(None, alive=False):  # a dead process needs no table
            self.assertIsNone(monitor._argv(987))
        for alive in (True, None):
            with self.on_windows([], alive=alive), self.assertRaisesRegex(monitor.Indeterminate, "987"):
                monitor._argv(987)

    @unittest.skipUnless(os.name == "nt", "reads the real process table of Windows")
    def test_a_real_monitor_is_seen_while_it_runs_and_not_after(self):
        with patch.dict(os.environ, POWERSHELL_PLACES), tempfile.TemporaryDirectory(prefix="mon itor ") as tmp:
            script, sock = Path(tmp) / monitor.MONITOR, str(Path(tmp) / "sock")
            script.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, str(script), "--socket", sock])
            try:
                self.assertIn(proc.pid, monitor._pgrep(sock) or [])
                self.assertEqual(monitor._flag(monitor._argv(proc.pid), "--socket"), sock)
            finally:
                proc.kill()
                proc.wait(30)
            self.assertIsNone(monitor._pgrep(sock))
            self.assertIsNone(monitor._argv(proc.pid))

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_a_marker_whose_watcher_ended_never_holds_the_next_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker, python = Path(tmp) / "watcher.pid", Path(tmp) / "python"
            python.write_bytes(b"#!/bin/sh\necho unknown\nexit 2\n")
            python.chmod(0o755)
            sentinel = Path(__file__).resolve().parents[1] / "src" / "watcher_sentinel.sh"
            script = ('. "$1"; sleep 60 & live=$!; true & gone=$!; wait "$gone"; for p in "$live" "$gone"; do '
                      'printf "%s\\n" "$p" > "$2"; if sentinel_held_by_other_watcher "$2" "$$" "$3"; '
                      'then echo held; else echo free; fi; done; kill "$live"')
            done = subprocess.run([self.bash(), "-c", script, "bash", sentinel.as_posix(), marker.as_posix(),
                                   python.as_posix()], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.split(), ["held", "free"], done.stderr)

    @staticmethod
    def bash():
        """Git for Windows' bash on Windows: a bare `bash` there can be the WSL launcher."""
        git = shutil.which("git") if os.name == "nt" else None
        found = [str(up / "bin" / "bash.exe") for up in (list(Path(git).resolve().parents)[1:3] if git else ())
                 if (up / "bin" / "bash.exe").is_file()]
        return found[0] if found else "bash"

    def test_monitor_with_no_command_line_is_neither_retired_nor_duplicated(self):
        notices = []
        spawn = Mock(side_effect=AssertionError("unexpected start"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, "os", self.windows), \
                patch.object(monitor, "_windows_argvs", return_value={}), \
                patch("outbox.pid_alive", return_value=None):
            out = str(Path(tmp) / "supervisor.json")
            kwargs = dict(kill=self.windows.kill, say=notices.append)
            self.assertEqual(monitor.retire("sock", "seat", out, "v2", [987], **kwargs), monitor.STAY)
            result = monitor.ensure("sock", "seat", out, "v2", ["monitor"], str(Path(tmp) / "log"),
                                    pgrep=lambda _: [987], spawn=spawn, **kwargs)
            self.assertIsNone(result)
        self.assertEqual(len(notices), 2)
        for notice in notices:
            self.assertIn("987", notice)
            self.assertIn("nothing started", notice)
        self.windows.kill.assert_not_called()
        spawn.assert_not_called()

    def test_missing_argv_is_inconclusive_on_windows_but_unix_can_confirm_exit(self):
        with patch.object(monitor, "os", self.windows):
            self.assertEqual(monitor._argv(987, read=lambda _: ["other"]), ["other"])
            with self.assertRaisesRegex(monitor.Indeterminate, "987"):
                monitor._argv(987, read=lambda _: [])
        unix = SimpleNamespace(name="posix", kill=Mock(side_effect=ProcessLookupError))
        with patch.object(monitor, "os", unix):
            self.assertIsNone(monitor._argv(987, read=lambda _: None))
        unix.kill.assert_called_once_with(987, 0)


if __name__ == "__main__":
    unittest.main()
