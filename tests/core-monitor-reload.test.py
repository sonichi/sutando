#!/usr/bin/env python3
"""A launcher replaces a core monitor that runs older code, and only that one.

The monitor is detached and outlives every core restart, so a launcher stamps the one it
starts and retires one on another stamp. Pinned here: the stamp's file list is read from the
monitor's own imports; an unchanged version keeps the process; a changed one stops exactly the
recorded pid and starts a new one; a process that is not this socket's and session's core
monitor is never signalled; and a monitor that holds something open is left for a later run.

The end-to-end cases run the shared launcher helper against stub processes on a socket path
inside a temp dir: no tmux server, no workspace and no real monitor is involved.
Run: python3 tests/core-monitor-reload.test.py
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
sys.path.insert(0, str(SRC))
import core_monitor_reload as cmr  # noqa: E402
from watcher_identity import proc_argv_vector  # noqa: E402

SOCK, SESSION, OUT, V = "/scratch/t.sock", "sutando-core", "/scratch/ws/state/core-supervisor.json", "v2"


def monitor_argv(stamp=V, socket=SOCK, session=SESSION, out=OUT, extra=()):
    argv = ["python3", "/repo/src/core-input-watch.py", "--socket", socket, "--session", session, "--out", out]
    return argv + list(extra) + (["--launch-stamp", stamp] if stamp else [])


class NoHold:
    @staticmethod
    def active_hold(workspace):
        return None

    @staticmethod
    def account_continue_open(workspace):
        return False


class Table:
    """A process table of stand-ins: `kill` records the signal and ends the process."""

    def __init__(self, procs, dies=True):
        self.procs, self.dies, self.killed, self.said = dict(procs), dies, [], []

    def argv_of(self, pid):
        return self.procs.get(pid)

    def kill(self, pid, sig):
        self.killed.append((pid, sig))
        if self.dies:
            self.procs.pop(pid, None)

    def retire(self, out=OUT, hold=NoHold, lineage=frozenset(), version=V, pids=None):
        return cmr.retire(SOCK, SESSION, out, version, list(self.procs) if pids is None else pids,
                          argv_of=self.argv_of, kill=self.kill, hold=hold, lineage=set(lineage),
                          wait_s=0.3, say=self.said.append)


class FileListIsReadFromTheMonitor(unittest.TestCase):
    def setUp(self):
        self.files = {p.relative_to(REPO).as_posix() for p in cmr.monitor_files()}

    def test_it_holds_the_monitor_and_what_it_imports_at_start_and_lazily(self):
        for name in ("src/core-input-watch.py", "src/core_limit_hold.py", "src/runtime-health.py",
                     "src/core_quota_notice.py", "src/limit_auto_switch.py", "src/recovery_actions.py",
                     "src/delivery/pane_gate.py", "src/hitl/manager.py", "src/tmux_pane_keys.py"):
            self.assertIn(name, self.files)

    def test_every_repo_module_a_started_monitor_has_loaded_is_in_it(self):
        probe = (
            "import importlib.util, os, sys\n"
            "sys.argv = ['probe']\n"
            f"spec = importlib.util.spec_from_file_location('ciw_probe', {str(SRC / 'core-input-watch.py')!r})\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "m._load_runtime_health()\n"
            f"repo = os.path.realpath({str(REPO)!r}) + os.sep\n"
            "for mod in list(sys.modules.values()):\n"
            "    f = os.path.realpath(getattr(mod, '__file__', None) or '')\n"
            "    if f.startswith(repo): print(os.path.relpath(f, repo))\n")
        run = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120,
                             cwd=tempfile.gettempdir())
        self.assertEqual(run.returncode, 0, run.stderr)
        loaded = {line.replace(os.sep, "/") for line in run.stdout.split("\n") if line}
        loaded = {f for f in loaded if not f.startswith("tests/_helpers/")}     # this probe's own isolation
        self.assertGreater(len(loaded), 10, loaded)
        self.assertEqual(sorted(loaded - self.files), [])

    def test_an_import_the_list_cannot_follow_fails_here(self):
        """A repo module the monitor or the limit hold loads from outside src/ would be unstamped."""
        stdlib = set(getattr(sys, "stdlib_module_names", ())) or None
        if stdlib is None:
            self.skipTest("needs sys.stdlib_module_names")
        for name in ("core-input-watch.py", "core_limit_hold.py"):
            tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
            for base, dotted in cmr._dotted(tree, SRC, SRC):
                if dotted.split(".")[0] in stdlib or cmr._resolve(base, dotted):
                    continue
                parent = dotted.rsplit(".", 1)[0]
                self.assertTrue(cmr._resolve(base, parent), f"{name} imports {dotted}, which is not under src/")

    def test_scripts_run_as_their_own_process_are_not_in_it(self):
        self.assertEqual([f for f in self.files if f.startswith("skills/")], [])

    def test_a_change_to_a_lazily_imported_module_changes_the_list_content(self):
        td = Path(tempfile.mkdtemp(prefix="cmr-files-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "pkg").mkdir()
        (td / "core-input-watch.py").write_text(
            "import os\nimport first\n\ndef later():\n    from pkg import deep\n    return 'dash-ed.py'\n")
        (td / "first.py").write_text("from . import nothing\nimport json\n")
        (td / "pkg" / "__init__.py").write_text("")
        (td / "pkg" / "deep.py").write_text("import first\n")
        (td / "dash-ed.py").write_text("")
        (td / "unrelated.py").write_text("")
        got = [p.relative_to(td.resolve()).as_posix() for p in cmr.monitor_files(td)]
        self.assertEqual(got, ["core-input-watch.py", "dash-ed.py", "first.py", "pkg/__init__.py", "pkg/deep.py"])


class Retire(unittest.TestCase):
    def test_a_match_that_is_no_monitor_starts_nothing_beside_it(self):
        t = Table({})
        self.assertEqual(t.retire(pids=[4242]), cmr.STAY)
        self.assertEqual(t.killed, [])

    def test_unchanged_version_is_not_replaced(self):
        t = Table({100: monitor_argv()})
        self.assertEqual(t.retire(), cmr.STAY)
        self.assertEqual((t.killed, t.said), ([], []))

    def test_changed_version_stops_the_recorded_pid_and_asks_for_a_start(self):
        t = Table({100: monitor_argv("v1")})
        self.assertEqual(t.retire(), cmr.START)
        self.assertEqual(t.killed, [(100, signal.SIGTERM)])

    def test_one_started_before_stamps_existed_is_replaced(self):
        t = Table({100: monitor_argv(stamp="")})
        self.assertEqual(t.retire(), cmr.START)
        self.assertEqual(t.killed, [(100, signal.SIGTERM)])

    def test_a_process_that_is_not_this_sessions_core_monitor_is_never_signalled(self):
        others = {
            "another session": monitor_argv("v1", session="sutando-witness"),
            "another socket": monitor_argv("v1", socket="/scratch/other.sock"),
            "another state file": monitor_argv("v1", out="/scratch/elsewhere/core-supervisor.json"),
            "a worker seat": monitor_argv("v1", extra=["--seat", "worker a"]),
            "a worker seat, joined": monitor_argv("v1", extra=["--seat=worker a"]),
        }
        for what, argv in others.items():
            with self.subTest(what):
                t = Table({100: argv})
                self.assertEqual(t.retire(), cmr.STAY)
                self.assertEqual(t.killed, [])
                self.assertIn("left running", t.said[0])

    def test_a_stale_monitor_beside_one_that_is_not_ours_is_left_too(self):
        t = Table({100: monitor_argv("v1"), 200: monitor_argv("v1", session="sutando-witness")})
        self.assertEqual(t.retire(), cmr.STAY)
        self.assertEqual(t.killed, [])

    def test_a_stale_one_beside_a_current_one_is_stopped_and_no_third_is_started(self):
        t = Table({100: monitor_argv("v1"), 200: monitor_argv()})
        self.assertEqual(t.retire(), cmr.STAY)
        self.assertEqual(t.killed, [(100, signal.SIGTERM)])

    def test_a_pid_that_is_no_monitor_is_ignored_and_never_signalled(self):
        t = Table({100: ["bash", "-c", f"tail -f log # core-input-watch.py --socket {SOCK}"],
                   200: monitor_argv("v1")})
        self.assertEqual(t.retire(), cmr.START)
        self.assertEqual(t.killed, [(200, signal.SIGTERM)])

    def test_a_pid_reused_by_another_process_before_the_signal_is_not_signalled(self):
        t = Table({100: monitor_argv("v1")})
        calls = []

        def argv_of(pid):
            calls.append(pid)
            return monitor_argv("v1") if len(calls) <= 2 else ["sleep", "600"]
        t.argv_of = argv_of
        self.assertEqual(t.retire(), cmr.START)
        self.assertEqual(t.killed, [])

    def test_the_monitor_that_started_this_launch_is_left(self):
        t = Table({100: monitor_argv("v1")})
        self.assertEqual(t.retire(lineage={100, 4242}), cmr.STAY)
        self.assertEqual(t.killed, [])
        self.assertIn("started this launch", t.said[0])

    def test_one_that_does_not_stop_is_left_and_no_second_is_started(self):
        t = Table({100: monitor_argv("v1")}, dies=False)
        self.assertEqual(t.retire(), cmr.STAY)
        self.assertEqual(t.killed, [(100, signal.SIGTERM)])
        self.assertIn("did not stop", t.said[0])


class OpenHoldDefersTheReplace(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cmr-hold-"))
        self.addCleanup(shutil.rmtree, self.td, True)
        (self.td / "state").mkdir()
        self.out = str(self.td / "state" / "core-supervisor.json")

    def stale(self, **kw):
        t = Table({100: monitor_argv("v1", out=self.out)})
        return t, t.retire(out=self.out, **kw)

    def signal_file(self, **payload):
        Path(self.out).write_text(json.dumps({"state": "running", "prompt": None, "kind": None, **payload}))

    def test_quiet_states_are_replaced(self):
        for state in ("running", "idle-ready", "crashed", "hung", "logged-out"):
            with self.subTest(state):
                self.signal_file(state=state)
                t, verdict = self.stale()
                self.assertEqual((verdict, t.killed), (cmr.START, [(100, signal.SIGTERM)]))

    def test_no_state_file_yet_is_replaced(self):
        t, verdict = self.stale()
        self.assertEqual((verdict, t.killed), (cmr.START, [(100, signal.SIGTERM)]))

    def test_a_gate_on_the_pane_defers(self):
        for state in cmr.GATE_STATES:
            with self.subTest(state):
                self.signal_file(state=state, kind="usage-limit")
                t, verdict = self.stale()
                self.assertEqual((verdict, t.killed), (cmr.STAY, []))
                self.assertIn("not replaced now: a gate is on the core's pane", t.said[0])

    def test_an_answer_just_typed_defers(self):
        self.signal_file(auto_answered={"kind": "trust", "key": "Enter", "at": time.time()})
        t, verdict = self.stale()
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))

    def test_a_limit_hold_in_force_defers(self):
        self.signal_file()

        class Held(NoHold):
            @staticmethod
            def active_hold(workspace):
                return {"status": "held", "workspace": str(workspace)}
        t, verdict = self.stale(hold=Held)
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))
        self.assertIn("a limit hold is in force", t.said[0])

    def test_an_open_account_continue_defers(self):
        self.signal_file()

        class Continuing(NoHold):
            @staticmethod
            def account_continue_open(workspace):
                return True
        t, verdict = self.stale(hold=Continuing)
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))

    def test_the_hold_is_read_for_the_monitors_own_workspace(self):
        self.signal_file()
        seen = []

        class Spy(NoHold):
            @staticmethod
            def active_hold(workspace):
                seen.append(Path(workspace))
        self.stale(hold=Spy)
        self.assertEqual(seen, [self.td])

    def test_the_real_hold_record_defers_and_its_end_releases(self):
        import core_limit_hold
        self.signal_file()
        hold = self.td / "state" / core_limit_hold.HOLD_FILE
        hold.write_text(json.dumps({"status": "held", "until": time.time() + 600}))
        t, verdict = self.stale(hold=core_limit_hold)
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))
        hold.write_text(json.dumps({"status": "held", "until": time.time() - 5}))
        t, verdict = self.stale(hold=core_limit_hold)
        self.assertEqual((verdict, t.killed), (cmr.START, [(100, signal.SIGTERM)]))

    def test_evidence_that_cannot_be_read_defers(self):
        Path(self.out).write_text("{not json")
        t, verdict = self.stale()
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))
        self.signal_file()

        class Broken(NoHold):
            @staticmethod
            def active_hold(workspace):
                raise RuntimeError("unreadable")
        t, verdict = self.stale(hold=Broken)
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))


class TheSmallParts(unittest.TestCase):
    def test_a_file_that_does_not_parse_is_still_in_the_list(self):
        td = Path(tempfile.mkdtemp(prefix="cmr-parse-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "core-input-watch.py").write_text("import broken\n")
        (td / "broken.py").write_text("def (:\n")
        self.assertEqual([p.name for p in cmr.monitor_files(td)], ["broken.py", "core-input-watch.py"])

    def test_a_process_with_no_socket_or_no_monitor_script_is_not_ours(self):
        self.assertEqual(cmr.not_ours(["sleep", "5"], SOCK, SESSION, OUT), "it is not a core monitor process")
        self.assertEqual(cmr.not_ours(["python3", "core-input-watch.py"], SOCK, SESSION, OUT),
                         "it watches another tmux socket")
        self.assertIsNone(cmr.not_ours(["python3", "core-input-watch.py", f"--socket={SOCK}", f"--out={OUT}"],
                                       SOCK, SESSION, OUT))

    def test_a_state_file_that_is_a_folder_or_not_a_record_counts_as_open(self):
        td = Path(tempfile.mkdtemp(prefix="cmr-busy-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "state" / "dir.json").mkdir(parents=True)
        self.assertEqual(cmr.busy(str(td / "state" / "dir.json"), NoHold), "its state file is unreadable")
        (td / "state" / "list.json").write_text("[1]")
        self.assertEqual(cmr.busy(str(td / "state" / "list.json"), NoHold), "its state file is unreadable")

    def test_with_no_hold_given_the_real_limit_hold_is_read(self):
        td = Path(tempfile.mkdtemp(prefix="cmr-real-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "state").mkdir()
        self.assertIsNone(cmr.busy(str(td / "state" / "core-supervisor.json")))

    @unittest.skipIf(os.name == "nt", "no ps on Windows, and no monitor is replaced there")
    def test_ancestors_are_this_process_and_its_parents(self):
        self.assertEqual(cmr.ancestors(30, {30: 20, 20: 10, 10: 1}.get), {30, 20, 10})
        mine = cmr.ancestors()
        self.assertIn(os.getpid(), mine)
        self.assertIn(os.getppid(), mine)
        with self.assertRaises(cmr.Indeterminate):
            cmr._parent(2 ** 30)

    @unittest.skipIf(os.name == "nt", "watcher-pid-checks reads a real one there")
    def test_the_argv_of_a_real_process_is_read(self):
        self.assertIn(sys.argv[0], cmr._argv(os.getpid()) or [])

    def test_stop_reads_a_process_already_gone_as_stopped_and_a_refused_signal_as_not(self):
        def gone(pid, sig):
            raise ProcessLookupError()

        def refused(pid, sig):
            raise PermissionError()
        self.assertTrue(cmr.stop(100, lambda p: True, kill=gone))
        self.assertFalse(cmr.stop(100, lambda p: True, kill=refused))
        self.assertTrue(cmr.stop(100, lambda p: False, kill=refused))

    def test_the_command_line_lists_the_files(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmr.main(["files"]), 0)
        self.assertIn(str(SRC / "core-input-watch.py"), out.getvalue().split("\n"))


class Unreadable:
    """An argv reader that answers from a table, then cannot answer from its Nth call on."""

    def __init__(self, table, after):
        self.table, self.after, self.calls = table, after, 0

    def __call__(self, pid):
        self.calls += 1
        if self.calls > self.after:
            raise cmr.Indeterminate(f"the command line of process {pid} could not be read")
        return self.table.procs.get(pid)


def completed(code, out=""):
    return subprocess.CompletedProcess(["pgrep"], code, out, "")


class ProbesFailClosed(unittest.TestCase):
    """A probe that cannot answer is never "absent" or "not ours": nothing is stopped or started."""

    PGREP_FAILURES = {
        "exit 2 (bad arguments)": completed(2),
        "exit 3 (fatal)": completed(3),
        "killed by a signal": completed(-9),
        "exit 1 with output": completed(1, "100\n"),
        "garbage": completed(0, "no such thing\n"),
        "a pid and a word": completed(0, "424242 claude\n"),
        "a match that names nothing": completed(0, ""),
        "absent from PATH": FileNotFoundError("pgrep"),
        "timed out": subprocess.TimeoutExpired("pgrep", 15),
    }

    def pgrep(self, answer):
        from unittest import mock
        kw = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with mock.patch.object(subprocess, "run", **kw):
            return cmr._pgrep(SOCK)

    @unittest.skipIf(os.name == "nt", "Windows has no pgrep: watcher-pid-checks covers its process table")
    def test_pgrep_exit_1_is_no_match_and_exit_0_is_its_pids(self):
        self.assertIsNone(self.pgrep(completed(1)))
        self.assertEqual(self.pgrep(completed(0, "100\n200\n")), [100, 200])

    def test_any_other_pgrep_answer_is_could_not_check(self):
        for what, answer in self.PGREP_FAILURES.items():
            with self.subTest(what):
                with self.assertRaises(cmr.Indeterminate):
                    self.pgrep(answer)

    def ensure(self, pgrep, procs=None, argv_of=None):
        td = Path(tempfile.mkdtemp(prefix="cmr-probe-")).resolve()
        self.addCleanup(shutil.rmtree, td, True)
        (td / "state").mkdir()
        out = str(td / "state" / "core-supervisor.json")
        table, events, said = Table(procs or {}), [], []

        def spawn(command, log):
            events.append("spawn")
            return Proc(900, code=0)
        got = cmr.ensure(SOCK, SESSION, out, V, ["python3", "core-input-watch.py"], str(td / "log"),
                         pgrep=pgrep, spawn=spawn, argv_of=argv_of or table.argv_of,
                         kill=lambda pid, sig: events.append(("kill", pid)), hold=NoHold, lineage=set(),
                         wait_s=0.2, confirm_s=0.2, say=said.append)
        return got, events, said

    @unittest.skipIf(os.name == "nt", "Windows has no pgrep: watcher-pid-checks covers its process table")
    def test_no_match_starts_one(self):
        got, events, said = self.ensure(lambda socket: self.pgrep(completed(1)))
        self.assertEqual((got, events, said), (900, ["spawn"], []))

    @unittest.skipIf(os.name == "nt", "Windows has no pgrep: watcher-pid-checks covers its process table")
    def test_a_pgrep_that_could_not_check_stops_nothing_starts_nothing_and_says_why(self):
        for what, answer in self.PGREP_FAILURES.items():
            with self.subTest(what):
                got, events, said = self.ensure(lambda socket, answer=answer: self.pgrep(answer),
                                                procs={100: monitor_argv("v1")})
                self.assertEqual((got, events), (None, []))
                self.assertEqual(len(said), 1)
                self.assertIn("core monitor not checked: pgrep", said[0])
                self.assertIn("nothing stopped, nothing started", said[0])

    def test_an_unreadable_command_line_while_sorting_the_matches_stops_and_starts_nothing(self):
        got, events, said = self.ensure(lambda socket: [100], argv_of=Unreadable(Table({}), 0))
        self.assertEqual((got, events), (None, []))
        self.assertIn("could not be read; nothing stopped, nothing started", said[0])

    def stale(self, after, dies=True):
        t = Table({100: monitor_argv("v1")}, dies=dies)
        t.argv_of = Unreadable(t, after)
        return t, t.retire()

    def test_an_unreadable_command_line_on_the_re_read_before_the_stop_sends_no_signal(self):
        for after in (1, 2):  # the read that fixes its identity, then the re-read before the signal
            with self.subTest(after=after):
                t, verdict = self.stale(after)
                self.assertEqual((verdict, t.killed), (cmr.STAY, []))
                self.assertIn("nothing stopped, nothing started", t.said[0])

    def test_an_unreadable_command_line_while_waiting_for_the_exit_is_not_read_as_gone(self):
        t, verdict = self.stale(3)
        self.assertEqual(t.killed, [(100, signal.SIGTERM)])
        self.assertEqual(verdict, cmr.STAY, "an exit nobody confirmed must not lead to a second monitor")
        self.assertIn("did not stop", t.said[0])

    @unittest.skipIf(os.name == "nt", "no ps on Windows, and no monitor is replaced there")
    def test_unreadable_ancestors_stop_nothing(self):
        from unittest import mock
        t = Table({100: monitor_argv("v1")})
        with mock.patch.object(cmr, "ancestors", side_effect=cmr.Indeterminate("ps could not run")):
            verdict = cmr.retire(SOCK, SESSION, OUT, V, [100], argv_of=t.argv_of, kill=t.kill, hold=NoHold,
                                 wait_s=0.2, say=t.said.append)
        self.assertEqual((verdict, t.killed), (cmr.STAY, []))
        self.assertIn("ps could not run; nothing stopped, nothing started", t.said[0])

    def test_a_parent_ps_cannot_name_is_indeterminate_not_the_top_of_the_tree(self):
        def parent(pid):
            raise cmr.Indeterminate("ps")
        with self.assertRaises(cmr.Indeterminate):
            cmr.ancestors(30, parent)
        from unittest import mock
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("ps")):
            with self.assertRaises(cmr.Indeterminate):
                cmr._parent(30)

    def test_a_pid_is_gone_only_when_that_is_confirmed(self):
        def gone(pid):
            raise ProcessLookupError()

        def refused(pid):
            raise PermissionError()
        none = lambda pid: None  # noqa: E731
        self.assertEqual(cmr._argv(5, read=lambda pid: ["x"]), ["x"])
        self.assertIsNone(cmr._argv(5, exists=gone, read=none))
        self.assertIsNone(cmr._argv(5, exists=none, read=none, exited=lambda pid: True))
        with self.assertRaises(cmr.Indeterminate):
            cmr._argv(5, exists=refused, read=none)
        with self.assertRaises(cmr.Indeterminate):
            cmr._argv(5, exists=none, read=none, exited=lambda pid: False)
        self.assertIsNone(cmr._argv(2 ** 30))

    def test_a_process_with_no_command_line_has_exited_only_if_ps_says_zombie_or_gone(self):
        from unittest import mock
        for answer, want in ((completed(0, "Z+\n"), True), (completed(1, ""), True), (completed(0, "S\n"), False)):
            with mock.patch.object(subprocess, "run", return_value=answer):
                self.assertEqual(cmr._exited(5), want)
        for answer in (completed(2, ""), completed(0, ""), FileNotFoundError("ps")):
            kw = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
            with mock.patch.object(subprocess, "run", **kw):
                with self.assertRaises(cmr.Indeterminate):
                    cmr._exited(5)

    def test_a_start_whose_process_cannot_be_read_is_reported_as_unconfirmed(self):
        def unreadable(pid):
            raise cmr.Indeterminate("x")
        self.assertEqual(cmr._confirm(Proc(4242), unreadable, 0.2), -1)
        td = Path(tempfile.mkdtemp(prefix="cmr-unconf-")).resolve()
        self.addCleanup(shutil.rmtree, td, True)
        said = []
        cmr.ensure(SOCK, SESSION, str(td / "state" / "s.json"), V, ["x"], "log", pgrep=lambda socket: None,
                   spawn=lambda command, log: Proc(4242), argv_of=lambda pid: None, confirm_s=0.2, say=said.append)
        self.assertIn("started but could not be confirmed running", said[0])


class Proc:
    def __init__(self, pid, code=None):
        self.pid, self.code = pid, code

    def poll(self):
        return self.code


class EnsureUnderTheLock(unittest.TestCase):
    """`ensure` with a stand-in process table: what it starts, and that it starts nothing unlocked."""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cmr-ensure-")).resolve()
        self.addCleanup(shutil.rmtree, self.td, True)
        (self.td / "state").mkdir()
        self.out = str(self.td / "state" / "core-supervisor.json")
        self.command = ["python3", "/repo/src/core-input-watch.py", "--socket", SOCK, "--session", SESSION,
                        "--out", self.out]
        self.events, self.said = [], []

    def run_ensure(self, procs, matched="table", version=V, started=None, **kw):
        table = Table(procs)

        def spawn(command, log):
            self.events.append(("spawn", command))
            if isinstance(started, Exception):
                raise started
            table.procs[900] = command
            return started or Proc(900)

        def kill(pid, sig):
            self.events.append(("kill", pid))
            table.kill(pid, sig)
        pgrep = (lambda socket: (list(table.procs) or None)) if matched == "table" else (lambda socket: matched)
        got = cmr.ensure(SOCK, SESSION, self.out, version, self.command, str(self.td / "log"), pgrep=pgrep,
                         spawn=spawn, argv_of=table.argv_of, kill=kill, hold=NoHold, lineage=set(),
                         wait_s=0.3, confirm_s=0.3, say=self.said.append, **kw)
        return got

    def mine(self, stamp=V):
        return monitor_argv(stamp, out=self.out)

    def test_none_running_starts_one_with_the_stamp(self):
        self.assertEqual(self.run_ensure({}), 900)
        self.assertEqual(self.events, [("spawn", self.command + ["--launch-stamp", V])])

    def test_a_current_one_is_kept(self):
        self.assertIsNone(self.run_ensure({100: self.mine()}))
        self.assertEqual(self.events, [])

    def test_a_stale_one_is_stopped_before_the_new_one_is_started(self):
        self.assertEqual(self.run_ensure({100: self.mine("v1")}), 900)
        self.assertEqual([e[0] for e in self.events], ["kill", "spawn"])
        self.assertEqual(self.events[0], ("kill", 100))

    def test_a_match_that_names_no_pid_starts_nothing(self):
        self.assertIsNone(self.run_ensure({}, matched=[]))
        self.assertEqual(self.events, [])

    def test_without_a_version_a_running_one_stays_and_none_gets_an_unstamped_start(self):
        self.assertIsNone(self.run_ensure({100: self.mine("v1")}, version=""))
        self.assertEqual(self.events, [])
        self.assertEqual(self.run_ensure({}, version=""), 900)
        self.assertEqual(self.events, [("spawn", self.command)])

    def test_another_launchers_copy_of_this_command_is_not_read_as_a_running_monitor(self):
        waiting = ["python3", "/repo/src/core_monitor_reload.py", "ensure", "--socket", SOCK, "--"] + self.command
        self.assertEqual(self.run_ensure({300: waiting}), 900)

    def test_a_pgrep_that_reports_this_very_command_is_not_read_as_a_running_monitor(self):
        """Linux pgrep lists its caller, whose own argv ends with the monitor's command line."""
        me = ["python3", "/repo/src/core_monitor_reload.py", "ensure", "--socket", SOCK, "--"] + self.command
        self.assertEqual(self.run_ensure({os.getpid(): me}), 900)
        self.assertEqual([e[0] for e in self.events], ["spawn"])

    def test_without_the_lock_nothing_is_read_stopped_or_started(self):
        import contextlib

        @contextlib.contextmanager
        def refused(path, wait_s):
            yield False
        self.assertIsNone(self.run_ensure({100: self.mine("v1")}, lock=refused))
        self.assertEqual(self.events, [])
        self.assertIn("another launcher holds its lock; nothing started", self.said[0])

    def test_everything_happens_inside_the_lock(self):
        import contextlib
        inside = []

        @contextlib.contextmanager
        def watched(path, wait_s):
            inside.append("in")
            yield True
            inside.append(("out", list(self.events)))
        self.run_ensure({100: self.mine("v1")}, lock=watched)
        self.assertEqual(inside[0], "in")
        self.assertEqual([e[0] for e in inside[1][1]], ["kill", "spawn"])

    def test_a_start_that_fails_or_does_not_stay_up_says_so(self):
        self.assertIsNone(self.run_ensure({}, started=FileNotFoundError()))
        self.assertIn("core monitor not started", self.said[0])
        self.assertEqual(self.run_ensure({}, started=Proc(901, code=3)), 901)
        self.assertIn("did not stay up (exit 3)", self.said[1])

    def test_a_start_never_seen_as_a_monitor_is_reported(self):
        class Silent(Proc):
            pass
        self.assertEqual(cmr._confirm(Silent(4242), lambda pid: None, 0.2), -1)

    def test_the_lock_is_one_per_socket_and_session_under_the_monitors_workspace(self):
        a = cmr.lock_path(SOCK, SESSION, self.out)
        self.assertEqual(a.parent, self.td / "state" / "locks")
        self.assertEqual(a, cmr.lock_path(SOCK, SESSION, self.out))
        self.assertNotEqual(a, cmr.lock_path(SOCK, "sutando-witness", self.out))
        self.assertNotEqual(a, cmr.lock_path(SOCK + ".other", SESSION, self.out))

    def test_a_lock_folder_that_cannot_be_made_is_no_lock(self):
        (self.td / "state" / "locks").write_text("a file where the folder goes")
        with cmr.locked(cmr.lock_path(SOCK, SESSION, self.out), 0.1) as mine:
            self.assertFalse(mine)


HOLDER = (
    "import sys, time\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from file_lock import lock_fd\n"
    "import os\n"
    "os.makedirs(os.path.dirname(sys.argv[2]), exist_ok=True)\n"
    "fd = os.open(sys.argv[2], os.O_CREAT | os.O_RDWR, 0o644)\n"
    "lock_fd(fd)\n"
    "print('held', flush=True)\n"
    "time.sleep(600)\n")


STUB_MONITOR = "import time\n\ndef later():\n    import stub_dep\n\ntime.sleep(600)\n"
STUB_HOLD = (
    "from pathlib import Path\n"
    "def active_hold(workspace):\n"
    "    return {'status': 'held'} if (Path(workspace) / 'state' / 'hold-open').exists() else None\n"
    "def account_continue_open(workspace):\n"
    "    return False\n")


class StubMonitors:
    """A temp repo whose monitor is a stub that sleeps, and the stub processes started in it."""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cmr-e2e-")).resolve()
        self.addCleanup(self.cleanup)
        src = self.td / "repo" / "src"
        (src / "agent").mkdir(parents=True)
        shutil.copy2(SRC / "agent" / "core-monitor.sh", src / "agent" / "core-monitor.sh")
        for name in ("core_monitor_reload.py", "watcher_identity.py", "file_lock.py"):
            shutil.copy2(SRC / name, src / name)
        (src / "core-input-watch.py").write_text(STUB_MONITOR)
        (src / "core_limit_hold.py").write_text(STUB_HOLD)
        (src / "stub_dep.py").write_text("")
        (self.td / "ws" / "state").mkdir(parents=True)
        self.sock = str(self.td / "t.sock")  # a path only: no tmux server is ever started on it
        self.out = str(self.td / "ws" / "state" / "core-supervisor.json")
        self.spawned = []

    def cleanup(self):
        for pid in set(self.spawned) | set(self.monitors()):
            argv = proc_argv_vector(pid) or []
            if any(str(self.td) in word for word in argv):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        for proc in getattr(self, "children", []):
            proc.wait(timeout=10)
        shutil.rmtree(self.td, True)

    def monitors(self):
        """Live stub monitors whose own argv names this test's temp dir."""
        run = subprocess.run(["pgrep", "-f", f"core-input-watch\\.py .*{self.td}/"], capture_output=True, text=True)
        pids = []
        for word in run.stdout.split():
            argv = proc_argv_vector(int(word)) or []
            if cmr.is_monitor(argv) and any(str(self.td) in a for a in argv):
                pids.append(int(word))
        return sorted(pids)

    def ensure(self, session=SESSION, path_first="", path=None, wait=True):
        run = subprocess.run(
            ["bash", "-c", '. "$1/src/agent/core-monitor.sh"; '
                           'sutando_ensure_core_monitor "$2" "$1" "$3" "$4" "$5" "$6" --quota-card-script ""',
             "ensure", str(self.td / "repo"), sys.executable, self.sock, session, self.out,
             str(self.td / "monitor.log")],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            env={"PATH": path or (path_first + os.environ.get("PATH", "/usr/bin:/bin")), "HOME": str(self.td)})
        self.assertEqual(run.returncode, 0, run.stderr)
        deadline = time.monotonic() + (10 if wait else 0)
        while not self.monitors() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.spawned += self.monitors()
        return run

    def change_the_code(self):
        """An edit to a module the stub monitor imports only inside a function."""
        (self.td / "repo" / "src" / "stub_dep.py").write_text("CHANGED = True\n")

    def stamp(self, pid):
        return cmr._flag(proc_argv_vector(pid), cmr.STAMP_FLAG)

    def spawn(self, *argv):
        proc = subprocess.Popen([sys.executable, str(self.td / "repo" / "src" / "core-input-watch.py"), *argv],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children = getattr(self, "children", []) + [proc]
        self.spawned.append(proc.pid)
        deadline = time.monotonic() + 10
        while proc.pid not in self.monitors() and time.monotonic() < deadline:
            time.sleep(0.05)
        return proc


@unittest.skipUnless(shutil.which("pgrep") and shutil.which("bash"), "needs pgrep and bash")
class LauncherHelperEndToEnd(StubMonitors, unittest.TestCase):
    """src/agent/core-monitor.sh, as both launchers call it, against stub monitor processes."""

    def test_first_run_starts_one_stamped_monitor_and_a_rerun_keeps_it(self):
        self.ensure()
        [pid] = self.monitors()
        self.assertTrue(self.stamp(pid))
        argv = proc_argv_vector(pid)
        self.assertEqual(argv[2:8], ["--socket", self.sock, "--session", SESSION, "--out", self.out])
        run = self.ensure()
        self.assertEqual(self.monitors(), [pid], run.stderr)
        self.assertEqual(run.stderr, "")

    def test_a_pgrep_that_lists_its_own_caller_still_gets_one_started_and_kept(self):
        """As on Linux, where `pgrep -f` reports the calling command, whose argv names the monitor's."""
        real = shutil.which("pgrep")
        bind = self.td / "bin"
        bind.mkdir()
        (bind / "pgrep").write_text(f'#!/bin/bash\necho "$PPID"\n{real} "$@"\nexit 0\n')
        (bind / "pgrep").chmod(0o755)
        self.ensure(path_first=f"{bind}:")
        [pid] = self.monitors()
        self.ensure(path_first=f"{bind}:")
        self.assertEqual(self.monitors(), [pid])

    def bad_pgrep(self, body):
        bind = self.td / f"bin-{time.monotonic_ns()}"
        bind.mkdir()
        if body is not None:
            (bind / "pgrep").write_text("#!/bin/bash\n" + body)
            (bind / "pgrep").chmod(0o755)
            return f"{bind}:"
        for tool in ("cksum", "awk", "ps", "bash"):
            (bind / tool).symlink_to(shutil.which(tool))
        return None, str(bind)

    def test_a_pgrep_that_cannot_check_leaves_the_old_monitor_and_adds_none(self):
        legacy = self.spawn("--socket", self.sock, "--session", SESSION, "--out", self.out)
        bodies = {"exit 2": "exit 2\n", "exit 3": "exit 3\n", "killed by a signal": "kill -9 $$\n",
                  "garbage": "echo not-a-pid\nexit 0\n"}
        for what, body in bodies.items():
            with self.subTest(what):
                run = self.ensure(path_first=self.bad_pgrep(body), wait=False)
                self.assertIsNone(legacy.poll(), run.stderr)
                self.assertEqual(self.monitors(), [legacy.pid], run.stderr)
                self.assertIn("core monitor not checked: pgrep", run.stderr)
                self.assertIn("nothing stopped, nothing started", run.stderr)

    def test_a_pgrep_that_cannot_check_starts_none_when_none_may_be_running(self):
        run = self.ensure(path_first=self.bad_pgrep("exit 3\n"), wait=False)
        self.assertEqual(self.monitors(), [], run.stderr)
        self.assertIn("pgrep failed (exit 3); nothing stopped, nothing started", run.stderr)

    def test_with_pgrep_absent_from_path_nothing_is_stopped_or_started(self):
        legacy = self.spawn("--socket", self.sock, "--session", SESSION, "--out", self.out)
        _, only = self.bad_pgrep(None)
        run = self.ensure(path=only, wait=False)
        self.assertIsNone(legacy.poll(), run.stderr)
        self.assertEqual(self.monitors(), [legacy.pid], run.stderr)
        self.assertIn("pgrep could not run", run.stderr)

    def test_changed_code_replaces_exactly_that_monitor(self):
        self.ensure()
        [old] = self.monitors()
        stamp = self.stamp(old)
        worker = self.spawn(f"--socket={self.sock}", "--session=core-worker-a", f"--out={self.out}.w", "--seat=worker a")
        other = self.spawn("--socket", self.sock + ".other", "--session", SESSION, "--out", self.out)
        self.change_the_code()
        run = self.ensure()
        now = self.monitors()
        self.assertNotIn(old, now, run.stderr)
        self.assertIn(worker.pid, now)
        self.assertIn(other.pid, now)
        [new] = [p for p in now if p not in (worker.pid, other.pid)]
        self.assertNotEqual(self.stamp(new), stamp)
        self.assertIsNone(worker.poll(), "a worker seat's monitor was signalled")
        self.assertIsNone(other.poll(), "another socket's monitor was signalled")
        self.assertIn(f"core monitor {old} was on older code", run.stderr)

    def test_a_monitor_started_without_a_stamp_is_replaced(self):
        legacy = self.spawn("--socket", self.sock, "--session", SESSION, "--out", self.out)
        run = self.ensure()
        self.assertEqual(legacy.wait(timeout=10), -signal.SIGTERM, run.stderr)
        [new] = self.monitors()
        self.assertTrue(self.stamp(new))

    def test_another_sessions_monitor_on_the_socket_is_left_and_none_is_added(self):
        witness = self.spawn("--socket", self.sock, "--session", "sutando-witness", "--out", self.out)
        run = self.ensure()
        self.assertIsNone(witness.poll())
        self.assertEqual(self.monitors(), [witness.pid], run.stderr)
        self.assertIn("left running, not checked for new code: it watches another session", run.stderr)

    def test_an_open_hold_keeps_the_old_monitor_until_it_closes(self):
        self.ensure()
        [old] = self.monitors()
        self.change_the_code()
        flag = self.td / "ws" / "state" / "hold-open"
        flag.write_text("")
        run = self.ensure()
        self.assertEqual(self.monitors(), [old], run.stderr)
        self.assertIn("not replaced now: a limit hold is in force", run.stderr)
        flag.unlink()
        Path(self.out).write_text(json.dumps({"state": "blocked-human", "kind": "usage-limit"}))
        self.ensure()
        self.assertEqual(self.monitors(), [old])
        Path(self.out).write_text(json.dumps({"state": "running"}))
        self.ensure()
        [new] = self.monitors()
        self.assertNotEqual(new, old)

    def test_without_a_runnable_interpreter_a_running_monitor_stays(self):
        legacy = self.spawn("--socket", self.sock, "--session", SESSION, "--out", self.out)
        stub = self.td / "py-stub"
        stub.write_text("#!/bin/bash\nexit 0\n")
        stub.chmod(0o755)
        run = subprocess.run(
            ["bash", "-c", '. "$1/src/agent/core-monitor.sh"; sutando_ensure_core_monitor "$2" "$1" "$3" "$4" "$5" "$6"',
             "ensure", str(self.td / "repo"), str(stub), self.sock, SESSION, self.out, str(self.td / "monitor.log")],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIsNone(legacy.poll())
        self.assertEqual(self.monitors(), [legacy.pid])


DRIVER = (
    "import json, os, sys, time\n"
    "cfg = json.loads(sys.argv[1])\n"
    "sys.path.insert(0, cfg['src'])\n"
    "import core_monitor_reload as cmr\n"
    "def kill(pid, sig):\n"
    "    fd = os.open(cfg['kills'], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)\n"
    "    os.write(fd, (str(pid) + '\\n').encode()); os.close(fd)\n"
    "    os.kill(pid, sig)\n"
    "def pgrep(socket):\n"
    "    found = cmr._pgrep(socket)\n"
    "    time.sleep(cfg['pause'])\n"
    "    return found\n"
    "while not os.path.exists(cfg['go']):\n"
    "    time.sleep(0.002)\n"
    "cmr.ensure(cfg['sock'], cfg['session'], cfg['out'], cfg['version'], cfg['command'], cfg['log'],\n"
    "           kill=kill, pgrep=pgrep, lock_wait_s=cfg['lock_wait'])\n")


@unittest.skipUnless(shutil.which("pgrep") and shutil.which("bash"), "needs pgrep and bash")
class TwoLaunchersAtOnce(StubMonitors, unittest.TestCase):
    """Two real processes run `ensure` together. Each pauses after reading what runs, inside the
    critical section, so without the lock both have read the same state before either acts."""

    ROUNDS = 5

    def callers(self, n=2, version="v-new", lock_wait=30.0, pause=0.4):
        go = self.td / f"go-{len(self.spawned)}-{time.monotonic_ns()}"
        kills = self.td / "kills.log"
        cfg = {"src": str(self.td / "repo" / "src"), "kills": str(kills), "go": str(go), "sock": self.sock,
               "session": SESSION, "out": self.out, "version": version, "lock_wait": lock_wait, "pause": pause,
               "log": str(self.td / "monitor.log"),
               "command": [sys.executable, str(self.td / "repo" / "src" / "core-input-watch.py"),
                           "--socket", self.sock, "--session", SESSION, "--out", self.out]}
        driver = self.td / "driver.py"
        driver.write_text(DRIVER)
        procs = [subprocess.Popen([sys.executable, str(driver), json.dumps(cfg)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(n)]
        time.sleep(0.5)  # both imported and waiting at the gate
        go.write_text("")
        errs = [p.communicate(timeout=90)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * n, errs)
        self.spawned += self.monitors()
        return errs

    def kills(self):
        log = self.td / "kills.log"
        return [int(w) for w in log.read_text().split()] if log.exists() else []

    def stop_all(self):
        for pid in self.monitors():
            os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while self.monitors() and time.monotonic() < deadline:
            for proc in getattr(self, "children", []):
                proc.poll()
            time.sleep(0.05)
        (self.td / "kills.log").unlink(missing_ok=True)

    def test_with_none_running_exactly_one_is_started(self):
        for round_ in range(self.ROUNDS):
            with self.subTest(round=round_):
                errs = self.callers()
                [pid] = self.monitors()
                self.assertEqual(self.stamp(pid), "v-new", errs)
                self.assertEqual(self.kills(), [])
                self.stop_all()

    def test_with_a_stale_one_it_is_signalled_once_and_exactly_one_new_one_runs(self):
        for round_ in range(self.ROUNDS):
            with self.subTest(round=round_):
                old = self.spawn("--socket", self.sock, "--session", SESSION, "--out", self.out,
                                 "--launch-stamp", "v-old")
                errs = self.callers()
                self.assertEqual(old.wait(timeout=10), -signal.SIGTERM)
                [new] = self.monitors()
                self.assertEqual(self.stamp(new), "v-new", errs)
                self.assertEqual(self.kills(), [old.pid], "the old pid once, and no new monitor")
                self.stop_all()

    def test_three_callers_still_leave_one(self):
        self.callers(n=3, pause=0.2)
        self.assertEqual(len(self.monitors()), 1)
        self.assertEqual(self.kills(), [])

    def test_two_launcher_helpers_started_together_leave_one_monitor(self):
        for round_ in range(3):
            with self.subTest(round=round_):
                cmd = ["bash", "-c", '. "$1/src/agent/core-monitor.sh"; '
                                     'sutando_ensure_core_monitor "$2" "$1" "$3" "$4" "$5" "$6"',
                       "ensure", str(self.td / "repo"), sys.executable, self.sock, SESSION, self.out,
                       str(self.td / "monitor.log")]
                procs = [subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE, text=True) for _ in range(2)]
                errs = [p.communicate(timeout=90)[1] for p in procs]
                self.assertEqual([p.returncode for p in procs], [0, 0], errs)
                self.spawned += self.monitors()
                self.assertEqual(len(self.monitors()), 1, errs)
                self.stop_all()

    def test_the_command_line_in_this_process_starts_one_and_then_keeps_it(self):
        args = ["ensure", "--socket", self.sock, "--session", SESSION, "--out", self.out,
                "--log", str(self.td / "monitor.log"), "--version", "v-new", "--",
                sys.executable, str(self.td / "repo" / "src" / "core-input-watch.py"),
                "--socket", self.sock, "--session", SESSION, "--out", self.out]
        self.assertEqual(cmr.main(args), 0)
        [pid] = self.monitors()
        self.spawned.append(pid)
        self.assertEqual(cmr._pgrep(self.sock), [pid])
        self.assertEqual(cmr.main(args), 0)
        self.assertEqual(self.monitors(), [pid])
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)

    def holder(self):
        path = cmr.lock_path(self.sock, SESSION, self.out)
        proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.td / "repo" / "src"), str(path)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline().strip(), "held")
        return proc

    def test_while_another_process_holds_the_lock_nothing_is_started_and_the_step_still_exits_0(self):
        holder = self.holder()
        try:
            [err] = self.callers(n=1, lock_wait=0.5, pause=0)
            self.assertEqual(self.monitors(), [])
            self.assertIn("another launcher holds its lock; nothing started", err)
        finally:
            holder.kill()
            holder.wait(timeout=10)
            holder.stdout.close()

    def test_a_holder_that_dies_leaves_no_lock_behind(self):
        holder = self.holder()
        holder.kill()  # SIGKILL: no cleanup of its own runs
        holder.wait(timeout=10)
        holder.stdout.close()
        [err] = self.callers(n=1, lock_wait=2.0, pause=0)
        self.assertEqual(len(self.monitors()), 1, err)
        self.assertEqual(err, "")

    def test_the_started_monitor_does_not_keep_the_lock(self):
        self.callers(n=1, pause=0)
        self.assertEqual(len(self.monitors()), 1)
        with cmr.locked(cmr.lock_path(self.sock, SESSION, self.out), 0.5) as mine:
            self.assertTrue(mine, "the running monitor inherited the lock")


class BothLaunchersUseTheOneHelper(unittest.TestCase):
    LAUNCHERS = ("src/agent/claude/cli/start-cli.sh", "src/agent/codex/cli/start-cli.sh")

    def test_each_sources_it_and_starts_the_monitor_through_it(self):
        for name in self.LAUNCHERS:
            text = (REPO / name).read_text()
            self.assertIn('. "$REPO/src/agent/core-monitor.sh"', text, name)
            self.assertIn("sutando_ensure_core_monitor ", text, name)

    def test_neither_keeps_its_own_start_or_its_own_version_pipeline(self):
        for name in self.LAUNCHERS:
            text = (REPO / name).read_text()
            self.assertNotIn("pgrep -f \"core-input-watch", text, name)
            self.assertNotIn('src/core-input-watch.py" \\', text, name)
            self.assertNotIn('cksum "${version_files[@]}"', text, name)
            self.assertIn('sutando_files_version "${version_files[@]}"', text, name)

    def test_the_helper_never_signals_by_pattern(self):
        text = (REPO / "src/agent/core-monitor.sh").read_text() + (SRC / "core_monitor_reload.py").read_text()
        for word in ("pkill", "killall", "kill -9", "SIGKILL"):
            self.assertNotIn(word, text)

    def test_the_monitor_accepts_the_stamp(self):
        spec = importlib.util.spec_from_file_location("ciw_stamp", SRC / "core-input-watch.py")
        text = Path(spec.origin).read_text()
        self.assertIn(f'"{cmr.STAMP_FLAG}"', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
