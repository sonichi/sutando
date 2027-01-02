#!/usr/bin/env python3
"""What the core's heartbeat, monitor and status read about processes on Windows.

Every case runs on any host: the module under test sees `os.name == "nt"`, the system calls are stand-ins.
Run: python3 tests/windows-process-readers.test.py
"""
import contextlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import core_heartbeat as hb, core_runtime_record as record  # noqa: E401, E402
import outbox, sutando_platform as platform, windows_process  # noqa: E401, E402

_spec = importlib.util.spec_from_file_location("core_input_watch", ROOT / "src" / "core-input-watch.py")
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

SCRIPT = r"C:\Users\O'Neil\repo\src\core_heartbeat.py"
PYTHON = r"C:\Program Files\Python\python.exe"


# src/claude_routing.sh's wrapper around the CLI: with quotes around its words, and as psmux records it.
ROUTED = (
    """sh -c '. "$1"; shift; claude_unset_local_proxy; exec "$@"' sh C:/r/src/claude_routing.sh C:/n/claude.exe --name sutando-core""",
    'sh -c ". \\"$1\\"; shift; claude_unset_local_proxy; exec \\"$@\\"" sh "C:/a b/src/claude_routing.sh" "C:/a b/claude.exe" --name sutando-core',
    '"sh -c . "$1"; shift; claude_unset_local_proxy; exec "$@" sh C:/r/src/claude_routing.sh C:/n/claude.exe --name sutando-core"',
    '"sh -c . "$1"; shift; claude_unset_local_proxy; exec "$@" sh C:/a b/src/claude_routing.sh C:/a b/claude.exe --name sutando-core"')


class NtOs:
    """`os` as a module sees it on Windows, without changing it for pathlib and the tests."""
    name = "nt"

    def __getattr__(self, key):
        return getattr(os, key)


def done(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


@contextlib.contextmanager
def heartbeat(argvs):
    """core_heartbeat on Windows; `argvs` is pid -> the argument list that process has now."""
    script = type("Script", (), {"name": "core_heartbeat.py", "__str__": lambda self: SCRIPT})()
    path = SimpleNamespace(**{k: getattr(os.path, k) for k in ("isabs", "realpath", "join")}, abspath=lambda p: SCRIPT)
    nt = NtOs()
    nt.path = path
    with patch.object(hb, "os", nt), patch.object(hb, "_SCRIPT", script), \
            patch.object(windows_process, "argv_vector", side_effect=lambda pid: argvs.get(pid)):
        yield nt


class Writers(unittest.TestCase):
    ARGVS = {
        11: [PYTHON, SCRIPT],
        12: [PYTHON, SCRIPT.replace("\\", "/"), "--interval", "5"],
        13: [PYTHON, SCRIPT, "--stop"],
        14: [PYTHON, "inspect.py", "--description", f"use python {SCRIPT}"],
        15: [r"C:\vim.exe", SCRIPT],
        16: [PYTHON, r"D:\other\src\core_heartbeat.py"],
        17: [PYTHON],
        18: [PYTHON, r"D:\other\src\core_heartbeat.py", "--status", f"python {SCRIPT}"],
    }

    def test_only_this_checkouts_writer_is_ended(self):
        with heartbeat(self.ARGVS), patch.object(hb, "_recorded_writer_pids", return_value=[*self.ARGVS, 99]), \
                patch.object(hb, "_terminate") as end:
            self.assertEqual(hb.stop_other_writers(), 2)
        self.assertEqual(end.call_args.args[0], [11, 12])

    def test_a_pid_given_to_another_program_is_left_alone(self):
        argvs = dict(self.ARGVS)
        with heartbeat(argvs), patch.object(hb, "_recorded_writer_pids", return_value=[11]), patch.object(hb, "_terminate") as end:
            self.assertEqual(hb.stop_other_writers(), 1)
            argvs[11] = [r"C:\editor.exe", "notes.txt"]
            self.assertEqual(hb.stop_other_writers(), 0)
        self.assertEqual(end.call_args.args[0], [])

    def test_a_writer_no_record_names_is_found_in_the_process_list(self):
        table = "PID PPID ARGS\n" + "".join(f'{pid} 1 "{argv[0]}" {" ".join(argv[1:])}\n' for pid, argv in self.ARGVS.items())
        with heartbeat(self.ARGVS), patch.object(hb, "_recorded_writer_pids", return_value=[]), \
                patch.object(hb.subprocess, "run", side_effect=FileNotFoundError("pgrep")), \
                patch.object(platform, "process_snapshot", return_value=table):
            self.assertEqual(hb.running_writer_pids(), [11, 12])
            platform.process_snapshot.return_value = None
            self.assertEqual(hb.running_writer_pids(), [])      # the writer lock decides then

    def test_ending_one_uses_the_only_way_there_is(self):
        with heartbeat({}) as nt:
            sent = []
            nt.kill = lambda pid, sig: sent.append((pid, sig))
            with patch.object(outbox, "process_identity", return_value=SimpleNamespace(state=outbox.OwnerState.ALIVE)):
                self.assertTrue(hb._pid_running(11))
                hb._terminate([11], 0)
            self.assertEqual(sent, [(11, hb.signal.SIGTERM)] * 2)
            with patch.object(outbox, "process_identity", return_value=SimpleNamespace(state=outbox.OwnerState.DEAD)):
                self.assertFalse(hb._pid_running(11))

    def test_one_that_ended_by_itself_meanwhile_is_no_error(self):
        for error in (OSError(22, "gone"), PermissionError(13, "just exited"), ProcessLookupError()):
            with heartbeat({}) as nt:
                nt.kill = Mock(side_effect=error)
                for state, raises in ((outbox.OwnerState.DEAD, False), (outbox.OwnerState.ALIVE, True)):
                    with self.subTest(error=error, state=state), \
                            patch.object(outbox, "process_identity", return_value=SimpleNamespace(state=state)):
                        if raises and not isinstance(error, ProcessLookupError):
                            with self.assertRaises(OSError):
                                hb._terminate([11], 0)
                        else:
                            hb._terminate([11], 0)

    def test_an_error_elsewhere_still_stops_it(self):
        posix = NtOs()
        posix.name, posix.kill = "posix", Mock(side_effect=PermissionError)
        with patch.object(hb, "os", posix), patch.object(hb, "_pid_running", return_value=False):
            with self.assertRaises(PermissionError):
                hb._terminate([11], 0)


class CorePane(unittest.TestCase):
    def pid(self, listed):
        with patch.object(hb, "_tmux", return_value=listed):
            return hb._windows_named_pane_pid("C:/t/s.sock", "sutando-core")

    def test_the_pane_is_the_claude_started_with_the_sessions_name(self):
        rows = ('5 1 claude --name sutando-core\n'                                           # dead
                '6 0 python.exe log.py --message "restart --name sutando-core later"\n'
                '7 0 claude --name sutando-core-watcher\n'
                "8 0 'C:/x y/claude.exe' --name sutando-core\n")
        self.assertEqual(self.pid(done(rows)), 8)
        self.assertIsNone(self.pid(done("\n".join(rows.splitlines()[:3]))))
        for routed in ROUTED:
            self.assertEqual(self.pid(done(f"9 0 {routed}\n")), 9, routed)
            self.assertIsNone(self.pid(done(f"9 1 {routed}\n")), routed)
            self.assertIsNone(self.pid(done(f"9 0 {routed.replace('sutando-core', 'sutando-core-2')}\n")), routed)
        self.assertIsNone(self.pid(done("", 1)))
        self.assertIsNone(self.pid(None))
        with patch.object(hb, "_tmux", side_effect=OSError("gone")):
            self.assertIsNone(hb._windows_named_pane_pid("s", "sutando-core"))

    def test_core_pid_takes_that_pane(self):
        with heartbeat({}), patch.object(hb, "_session_present", return_value=True), \
                patch.object(hb, "_session_runtime", return_value="claude"), patch.object(hb, "_tmux", return_value=None), \
                patch.object(hb, "_windows_named_pane_pid", return_value=8):
            self.assertEqual(hb.core_pid("s", "sutando-core"), 8)

    def test_an_exit_without_a_message_is_checked_against_the_session_list(self):
        import tmux_probe
        for names, present in (("other\n", False), ("sutando-core\n", None)):
            with self.subTest(names=names), heartbeat({}), patch.object(tmux_probe, "os", NtOs()), \
                    patch.object(hb, "_tmux", side_effect=lambda sock, *a: done(names) if a[0] == "list-sessions" else done("", 1)):
                self.assertIs(hb._session_present("s", "sutando-core"), present)

    def test_the_socket_is_spelled_as_the_launcher_spells_it(self):
        import tmux_probe
        with heartbeat({}), patch.object(tmux_probe, "os", NtOs()), patch.object(tmux_probe, "default_socket", return_value="C:/t/d.sock"):
            for named, expected in (("", "C:/t/d.sock"), (r"C:\t\s.sock", "C:/t/s.sock")):
                with patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": named}):
                    self.assertEqual(hb._socket_path(), expected)

    def test_the_runtime_record_reads_the_panes_own_program(self):
        rows = ('0 "C:\\tools\\claude tools\\codex.exe" --flag\n1 claude --name sutando-core\n'
                '0 "vim C:/tools/claude.exe"\n')

        def run(argv, **_):
            if argv[0] == "ps":
                raise FileNotFoundError("ps")
            return done(rows if "pane_start_command" in argv[-1] else "4\n")
        with patch.object(record, "os", NtOs()), patch.object(record.subprocess, "run", side_effect=run):
            self.assertEqual(record.pane_runtimes("s", "sutando-core"), {"codex"})
        with patch.object(record.subprocess, "run", return_value=done("", 1)):
            self.assertEqual(record._windows_pane_runtimes("s", "sutando-core", "tmux"), set())
        for routed in ROUTED:
            with patch.object(record.subprocess, "run", return_value=done(f"0 {routed}\n")):
                self.assertEqual(record._windows_pane_runtimes("s", "sutando-core", "tmux"), {"claude"}, routed)

    def test_elsewhere_a_process_list_that_fails_is_still_an_error(self):
        posix = NtOs()
        posix.name = "posix"
        with patch.object(record, "os", posix), patch.object(record, "_process_table", side_effect=FileNotFoundError("ps")), \
                patch.object(record.subprocess, "run", return_value=done("4\n")) as run:
            with self.assertRaises(FileNotFoundError):
                record.pane_runtimes("s", "sutando-core")
        self.assertEqual(run.call_count, 1)


class PaneProgram(unittest.TestCase):
    CASES = (
        ('"vim C:/tools/claude.exe"', "vim"), ('"C:\\tools\\claude tools\\codex.exe" --flag', "codex"),
        ("'C:/Program Files/x/claude.exe' --name a", "claude"), ('"C:/x y/claude.exe --name a"', "claude"),
        ("claude --name x", "claude"), ("C:/a/codex.EXE -C x", "codex"), ("env 'C:/n/claude' -c", "claude"),
        ("/usr/bin/env claude", "claude"), ("env  claude.exe --name test", "claude"), ('"/usr/local/bin/codex --yolo"', "codex"),
        ('"C:/no such/codex" --yolo', "no"), ('"C:/a b/codex --x" y', "a"), ('python.exe log.py "claude"', "python"), ('"C:/x/claude"', "claude"))

    def test_python_and_shell_name_the_same_program(self):
        there = tempfile.TemporaryDirectory(prefix="pane program")
        self.addCleanup(there.cleanup)
        Path(there.name, "claude").touch()
        others = ('"sh -c /usr/bin/claude"', 'sh -c "tail -f claude_routing.sh" sh /usr/bin/claude')
        for command, program in (*self.CASES, (f'"{Path(there.name).as_posix()}/claude" --name a', "claude"),
                                 *((routed, "claude") for routed in ROUTED), *((other, "sh") for other in others)):
            with self.subTest(command=command):
                self.assertEqual(platform.windows_pane_program(command), program)
                if os.name != "nt":
                    shell = subprocess.run(["/bin/bash", "-c", 'OSTYPE=msys; . "$0"; _sutando_core_window_host_windows; '
                                            'sutando_windows_pane_program "$(sutando_unwrap_routed_cmd "$1")"',
                                            str(ROOT / "src/agent/core-window.sh"), command], capture_output=True, text=True)
                    self.assertEqual(shell.stdout, program, shell.stderr)


class Lookups(unittest.TestCase):
    def script(self, pattern):
        with patch.object(platform, "is_macos", return_value=False), patch.object(platform, "is_linux", return_value=False), \
                patch.object(platform, "is_windows", return_value=True), \
                patch.object(platform.subprocess, "run", return_value=done("41\n")) as run:
            self.assertEqual(platform.probe_pids(pattern), (["41"], True))
        return run.call_args.args[0][-1]

    def test_each_alternative_keeps_its_own_anchor(self):
        script = self.script(r"web\-server\.py([[:space:]]|$)")
        self.assertIn("($cl.Contains('web-server.py ') -or $cl.EndsWith('web-server.py'))", script)
        self.assertIn("""$cl.Replace('"', '')""", script)
        script = self.script(r"remote-(gateway|relay)-bridge\.py$")
        self.assertIn("($cl.EndsWith('remote-gateway-bridge.py') -or $cl.EndsWith('remote-relay-bridge.py'))", script)

    def test_a_search_leaves_its_own_query_out(self):
        for search in (platform.is_process_running, platform.kill_process):
            with self.subTest(search=search.__name__), patch.object(platform, "is_macos", return_value=False), \
                    patch.object(platform, "is_linux", return_value=False), patch.object(platform, "is_windows", return_value=True), \
                    patch.object(platform.subprocess, "run", return_value=done()) as run:
                search("web-server.py")
                self.assertIn("Where-Object { $_.ProcessId -ne $PID -and ", run.call_args.args[0][-1])

    def test_the_monitor_asks_once_in_fifteen_seconds(self):
        watch._WINDOWS_PGREP.clear()
        with patch.object(watch, "os", NtOs()), \
                patch.object(platform, "process_snapshot", return_value="PID PPID ARGS\n7 1 X.exe\n") as ask, \
                patch.object(watch.time, "monotonic", side_effect=[100.0, 110.0, 116.0, 116.0]):
            self.assertEqual([watch._pgrep("x.exe"), watch._pgrep("x.exe"), watch._pgrep("x.exe")], [True] * 3)
        self.assertEqual(ask.call_count, 2)

    def test_a_list_nobody_could_read_never_says_the_gateway_is_down(self):
        watch._WINDOWS_PGREP.clear()
        now = [100.0]
        with patch.object(watch, "os", NtOs()), patch.object(platform, "process_snapshot", return_value=None) as table, \
                patch.object(watch.time, "monotonic", side_effect=lambda: now[0]):
            self.assertIsNone(watch.gateway_alive(None))
            asked = table.call_count
            self.assertNotEqual(watch.compose_state("", "idle", watch.gateway_alive(None))[0], "gateway-down")
            self.assertEqual(table.call_count, asked)          # a failure too is asked about once in 15 s
            table.return_value, now[0] = "PID PPID ARGS\n", 116.0
            self.assertIs(watch.gateway_alive(None), False)
            self.assertEqual(watch.compose_state("", "idle", watch.gateway_alive(None))[0], "gateway-down")

    def test_a_process_that_may_not_be_opened_is_looked_up_in_the_list(self):
        api = SimpleNamespace(OpenProcess=lambda *_: 0)
        for listed, state in (((None, None), "UNKNOWN"), ((True, 5), "ALIVE"), ((False, None), "DEAD")):
            with self.subTest(listed=listed), patch.object(outbox, "_windows_api", return_value=api), \
                    patch.object(outbox.ctypes, "get_last_error", return_value=5, create=True), \
                    patch.object(windows_process, "creation_usec", return_value=listed):
                self.assertEqual(outbox._windows_process_identity(7).state, outbox.OwnerState[state])


if __name__ == "__main__":
    unittest.main()
