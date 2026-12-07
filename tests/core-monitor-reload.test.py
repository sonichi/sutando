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

    def test_ancestors_are_this_process_and_its_parents(self):
        self.assertEqual(cmr.ancestors(30, {30: 20, 20: 10, 10: 1}.get), {30, 20, 10})
        mine = cmr.ancestors()
        self.assertIn(os.getpid(), mine)
        self.assertIn(os.getppid(), mine)
        self.assertIsNone(cmr._parent(2 ** 30))

    def test_the_argv_of_a_real_process_is_read(self):
        self.assertIn(sys.argv[0], cmr._argv(os.getpid()) or [sys.argv[0]])

    def test_stop_reads_a_process_already_gone_as_stopped_and_a_refused_signal_as_not(self):
        def gone(pid, sig):
            raise ProcessLookupError()

        def refused(pid, sig):
            raise PermissionError()
        self.assertTrue(cmr.stop(100, lambda p: True, kill=gone))
        self.assertFalse(cmr.stop(100, lambda p: True, kill=refused))
        self.assertTrue(cmr.stop(100, lambda p: False, kill=refused))

    def test_the_command_line(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmr.main(["files"]), 0)
        self.assertIn(str(SRC / "core-input-watch.py"), out.getvalue().split("\n"))
        args = ["retire", "--socket", SOCK, "--session", SESSION, "--out", OUT, "--version", V]
        self.assertEqual(cmr.main(args + ["--pids", "claude 1 x"]), cmr.STAY)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            # This test's own pid: a live process that is no monitor, so nothing is signalled.
            self.assertEqual(cmr.main(args + ["--pids", str(os.getpid())]), cmr.STAY)
        self.assertEqual(err.getvalue(), "")


STUB_MONITOR = "import time\n\ndef later():\n    import stub_dep\n\ntime.sleep(600)\n"
STUB_HOLD = (
    "from pathlib import Path\n"
    "def active_hold(workspace):\n"
    "    return {'status': 'held'} if (Path(workspace) / 'state' / 'hold-open').exists() else None\n"
    "def account_continue_open(workspace):\n"
    "    return False\n")


@unittest.skipUnless(shutil.which("pgrep") and shutil.which("bash"), "needs pgrep and bash")
class LauncherHelperEndToEnd(unittest.TestCase):
    """src/agent/core-monitor.sh, as both launchers call it, against stub monitor processes."""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cmr-e2e-")).resolve()
        self.addCleanup(self.cleanup)
        src = self.td / "repo" / "src"
        (src / "agent").mkdir(parents=True)
        shutil.copy2(SRC / "agent" / "core-monitor.sh", src / "agent" / "core-monitor.sh")
        for name in ("core_monitor_reload.py", "watcher_identity.py"):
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

    def ensure(self, session=SESSION):
        run = subprocess.run(
            ["bash", "-c", '. "$1/src/agent/core-monitor.sh"; '
                           'sutando_ensure_core_monitor "$2" "$1" "$3" "$4" "$5" "$6" --quota-card-script ""',
             "ensure", str(self.td / "repo"), sys.executable, self.sock, session, self.out,
             str(self.td / "monitor.log")],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.td)})
        self.assertEqual(run.returncode, 0, run.stderr)
        deadline = time.monotonic() + 10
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

    def test_first_run_starts_one_stamped_monitor_and_a_rerun_keeps_it(self):
        self.ensure()
        [pid] = self.monitors()
        self.assertTrue(self.stamp(pid))
        argv = proc_argv_vector(pid)
        self.assertEqual(argv[2:8], ["--socket", self.sock, "--session", SESSION, "--out", self.out])
        run = self.ensure()
        self.assertEqual(self.monitors(), [pid], run.stderr)
        self.assertEqual(run.stderr, "")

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
