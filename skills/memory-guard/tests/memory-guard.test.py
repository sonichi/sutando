#!/usr/bin/env python3
"""skills/memory-guard: reading a cgroup v2 memory limit, and stopping a command before it.

Every test points the guard at a fake cgroup directory, so it runs the same on a Mac and in CI.
Run: python3 skills/memory-guard/tests/memory-guard.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "memory_guard.py"  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(SCRIPT.parent))
import memory_guard as mg  # noqa: E402

GIB = 1024 ** 3
MIB = 1024 ** 2


def fake_cgroup(root: Path, limit="3221225472", current=str(800 * MIB), inactive_file=0,
                oom_group="1", oom_kill=0, active_file=0) -> Path:
    cg = root / "cg"
    cg.mkdir(exist_ok=True)
    (cg / "memory.max").write_text(f"{limit}\n")
    (cg / "memory.current").write_text(f"{current}\n")
    (cg / "memory.stat").write_text(f"anon 1\ninactive_file {inactive_file}\nactive_file {active_file}\n")
    (cg / "memory.oom.group").write_text(f"{oom_group}\n")
    (cg / "memory.events").write_text(f"low 0\nhigh 0\nmax 0\noom 0\noom_kill {oom_kill}\n")
    return cg


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while alive(pid) and time.time() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def wait_for(path: Path, timeout: float = 10.0) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = path.read_text().strip() if path.exists() else ""
        if text:
            return int(text)
        time.sleep(0.05)
    raise AssertionError(f"{path.name} never appeared")


# A child that ignores SIGTERM and records its pid, under a shell leader that exits on SIGTERM.
def stubborn_child_script(pidfile: Path) -> str:
    child = ("import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             f"open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(60)")
    return f"{shlex.join([sys.executable, '-c', child])} & wait"


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_limit_and_working_set_subtract_inactive_file_cache(self):
        cg = fake_cgroup(self.tmp, current=str(2 * GIB), inactive_file=GIB // 2)
        snap = mg.snapshot(cg)
        self.assertEqual(snap["limit_bytes"], 3 * GIB)
        self.assertEqual(snap["working_set_bytes"], 2 * GIB - GIB // 2)
        self.assertEqual(snap["headroom_bytes"], 3 * GIB - (2 * GIB - GIB // 2))
        self.assertTrue(snap["oom_kills_whole_container"])
        self.assertEqual(snap["oom_kills"], 0)

    def test_no_limit_spellings_read_as_none(self):
        for spelling in ("max", "9223372036854771712", "", "garbage"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(mg.limit_bytes(fake_cgroup(self.tmp, limit=spelling)))
        self.assertIsNone(mg.limit_bytes(self.tmp / "absent"))

    def test_status_line_names_the_whole_container_risk_only_when_oom_group_is_set(self):
        line = mg.status_line(mg.snapshot(fake_cgroup(self.tmp, current=str(768 * MIB))))
        self.assertIn("limit 3072 MiB, in use 768 MiB (25%), headroom 2304 MiB", line)
        self.assertIn("restarts the whole container", line)
        line = mg.status_line(mg.snapshot(fake_cgroup(self.tmp, oom_group="0")))
        self.assertNotIn("whole container", line)
        self.assertIn("found no cgroup v2 memory limit",
                      mg.status_line(mg.snapshot(fake_cgroup(self.tmp, limit="max"))))

    def test_unreadable_figures_read_as_unknown(self):
        cg = fake_cgroup(self.tmp)
        (cg / "memory.current").unlink()
        (cg / "memory.events").write_text("low 0\n")
        snap = mg.snapshot(cg)
        self.assertIsNone(snap["working_set_bytes"])
        self.assertIsNone(snap["headroom_bytes"])
        self.assertIsNone(snap["oom_kills"])
        self.assertIn("limit 3072 MiB; current use unreadable", mg.status_line(snap))

    def test_status_cli_json(self):
        cg = fake_cgroup(self.tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(mg.main(["--cgroup-dir", str(cg), "status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["limit_bytes"], 3 * GIB)


class RunTests(unittest.TestCase):
    """`run` called in-process, so the guard's own code is what the assertions exercise."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def run_guard(self, cg: Path, *cmd: str, fraction=0.85, grace=1.0):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = mg.run(list(cmd), cg, fraction, interval_s=0.05, grace_s=grace)
        return code, err.getvalue()

    def test_command_exit_status_passes_through_under_the_limit(self):
        cg = fake_cgroup(self.tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mg.main(["--cgroup-dir", str(cg), "run", "--max-fraction", "0.85",
                            "--interval", "0.05", "--", sys.executable, "-c", "import sys; sys.exit(7)"])
        self.assertEqual(code, 7)

    def test_without_a_limit_the_command_only_runs(self):
        cg = fake_cgroup(self.tmp, limit="max", current=str(100 * GIB))
        self.assertEqual(self.run_guard(cg, sys.executable, "-c", "import sys; sys.exit(5)"), (5, ""))

    def test_a_command_killed_by_a_signal_exits_128_plus_the_signal(self):
        kill_self = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        for limit in ("3221225472", "max"):
            with self.subTest(limit=limit):
                cg = fake_cgroup(self.tmp, limit=limit)
                self.assertEqual(self.run_guard(cg, sys.executable, "-c", kill_self)[0],
                                 128 + signal.SIGTERM)

    def test_reclaimable_cache_does_not_stop_a_run(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB), inactive_file=GIB)
        self.assertEqual(self.run_guard(cg, sys.executable, "-c", "import time; time.sleep(0.4)"),
                         (0, ""))

    def test_active_file_cache_does_not_stop_a_run(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB), active_file=GIB)
        self.assertEqual(mg.working_set(cg), 2 * GIB)
        self.assertEqual(self.run_guard(cg, sys.executable, "-c", "import time; time.sleep(0.4)"),
                         (0, ""))

    def test_an_unreadable_memory_stat_is_unknown_and_the_command_runs(self):
        for stat in (None, "", "inactive_file 0\n", "active_file 0\n"):
            with self.subTest(stat=stat):
                cg = fake_cgroup(self.tmp, current=str(3 * GIB))
                if stat is None:
                    (cg / "memory.stat").unlink()
                else:
                    (cg / "memory.stat").write_text(stat)
                self.assertIsNone(mg.working_set(cg))
                code, err = self.run_guard(cg, "sh", "-c", "sleep 0.3")
                self.assertEqual(code, 0)
                self.assertEqual(err.count("cannot read memory.current or memory.stat"), 1)

    def test_signals_the_caller_ignores_stay_ignored(self):
        def ignore():
            for sig in (signal.SIGHUP, signal.SIGINT):
                signal.signal(sig, signal.SIG_IGN)

        for sig in (signal.SIGHUP, signal.SIGINT):
            for limit in ("3221225472", "max"):
                with self.subTest(sig=sig.name, limit=limit):
                    cg = fake_cgroup(self.tmp, limit=limit)
                    pidfile = self.tmp / f"{sig.name}-{limit}.pid"
                    guard = subprocess.Popen(
                        [sys.executable, str(SCRIPT), "--cgroup-dir", str(cg), "run", "--grace", "0.2",
                         "--", "sh", "-c", f"echo $$ > {pidfile}; sleep 1; exit 6"], preexec_fn=ignore)
                    wait_for(pidfile)
                    time.sleep(0.2)
                    guard.send_signal(sig)
                    self.assertEqual(guard.wait(timeout=15), 6)

    def test_crossing_the_threshold_stops_the_whole_process_group(self):
        cg = fake_cgroup(self.tmp)
        pidfile = self.tmp / "grandchild.pid"
        # The shell backgrounds a grandchild and waits: both must be gone when the guard returns.
        script = f"sleep 60 & echo $! > {pidfile}; wait"

        def climb():
            wait_for(pidfile)
            (cg / "memory.current").write_text(f"{int(2.9 * GIB)}\n")

        t = threading.Thread(target=climb)
        t.start()
        started = time.monotonic()
        code, err = self.run_guard(cg, "sh", "-c", script)
        t.join()
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn("memory-guard: stopped sh (2 arguments):", err)
        self.assertNotIn("sleep", err)
        self.assertIn("reached 85% of the 3072 MiB limit", err)
        self.assertTrue(wait_gone(int(pidfile.read_text().strip())),
                        "the guard left the command's background child running")

    def test_the_stop_line_never_prints_the_command_arguments(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB))
        secret = "--token=sk-live-SECRET123"
        url = "https://example.test/x?X-Amz-Signature=SIGNED456"
        code, err = self.run_guard(cg, sys.executable, "-c", "import time; time.sleep(60)", secret, url)
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertIn(f"stopped {Path(sys.executable).name} (4 arguments):", err)
        for leaked in ("SECRET123", "SIGNED456", "time.sleep", "Signature"):
            self.assertNotIn(leaked, err)
        self.assertEqual(mg._describe(["/usr/bin/make"]), "make (0 arguments)")

    def test_a_command_that_ignores_sigterm_is_killed_after_the_grace(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB))
        code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        started = time.monotonic()
        self.assertEqual(self.run_guard(cg, sys.executable, "-c", code)[0], mg.STOPPED_EXIT)
        self.assertLess(time.monotonic() - started, 15)

    def test_a_worker_that_outlives_its_launcher_is_killed(self):
        # The leader exits on SIGTERM at once; the worker in its group ignores it.
        cg = fake_cgroup(self.tmp)
        pidfile = self.tmp / "worker.pid"

        def climb():
            wait_for(pidfile)
            (cg / "memory.current").write_text(f"{int(2.9 * GIB)}\n")

        t = threading.Thread(target=climb)
        t.start()
        code, _ = self.run_guard(cg, "sh", "-c", stubborn_child_script(pidfile))
        t.join()
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertTrue(wait_gone(int(pidfile.read_text().strip())),
                        "the guard reported stopped while a worker in the group survived")

    def test_memory_that_keeps_climbing_after_term_is_killed_before_the_grace_ends(self):
        # Over the stop point but under the limit at first, then past the halfway mark while the
        # worker ignores TERM: the guard must not wait out the whole grace.
        cg = fake_cgroup(self.tmp)
        pidfile = self.tmp / "worker.pid"

        def climb():
            wait_for(pidfile)
            (cg / "memory.current").write_text(f"{int(2.7 * GIB)}\n")
            time.sleep(0.6)
            (cg / "memory.current").write_text(f"{int(2.95 * GIB)}\n")

        t = threading.Thread(target=climb)
        t.start()
        started = time.monotonic()
        code, _ = self.run_guard(cg, "sh", "-c", stubborn_child_script(pidfile), grace=8.0)
        t.join()
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertLess(time.monotonic() - started, 5, "the guard waited out the TERM grace")
        self.assertTrue(wait_gone(int(pidfile.read_text().strip())))

    def test_a_group_of_only_zombies_is_not_alive(self):
        proc_dir = self.tmp / "proc"
        for pid, state, group in ((11, "Z", 500), (12, "S", 500), (13, "R", 600), (14, "X", 500)):
            (proc_dir / str(pid)).mkdir(parents=True)
            # comm may hold spaces and parentheses; the fields that count follow the last ")".
            (proc_dir / str(pid) / "stat").write_text(f"{pid} (a (b) c) {state} 1 {group} 0 0\n")
        self.assertEqual(mg._live_group_members(500, proc_dir), 1)
        (proc_dir / "12" / "stat").write_text("12 (x) Z 1 500 0 0\n")
        self.assertEqual(mg._live_group_members(500, proc_dir), 0)
        self.assertIsNone(mg._live_group_members(500, self.tmp / "no-proc"))

    def test_an_unreadable_or_malformed_record_is_unknown_not_a_dead_process(self):
        proc_dir = self.tmp / "proc2"
        for pid in (21, 22):
            (proc_dir / str(pid)).mkdir(parents=True)
        (proc_dir / "21" / "stat").write_text("21 (x) Z 1 500 0 0\n")
        # 22 is listed but its stat is missing: it exited, so the scan still answers.
        self.assertEqual(mg._live_group_members(500, proc_dir), 0)
        (proc_dir / "22" / "stat").write_text("garbage without fields\n")
        self.assertIsNone(mg._live_group_members(500, proc_dir))
        (proc_dir / "22" / "stat").write_text("22 (x) S 1\n")
        self.assertIsNone(mg._live_group_members(500, proc_dir))
        (proc_dir / "22" / "stat").write_text("22 (x) S 1 500 0 0\n")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertIsNone(mg._live_group_members(500, proc_dir))

    def test_a_group_the_probe_finds_stays_alive_when_the_process_view_is_incomplete(self):
        proc = subprocess.Popen(["sleep", "5"], start_new_session=True)
        try:
            with mock.patch.object(mg, "_live_group_members", return_value=None):
                self.assertTrue(mg._group_alive(proc))
        finally:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()

    def test_a_group_whose_only_members_are_zombies_lets_the_guard_return(self):
        cg = fake_cgroup(self.tmp)
        with mock.patch.object(mg, "_live_group_members", return_value=0):
            code, _ = self.run_guard(cg, "sh", "-c", "sleep 1 & exit 0")
        self.assertEqual(code, 0)

    def test_stopping_a_command_that_already_finished_is_a_no_op(self):
        proc = subprocess.Popen(["true"], start_new_session=True)
        proc.wait()
        mg._stop_group(proc, 1.0)
        self.assertEqual(proc.returncode, 0)

    def test_cancelling_the_guard_without_a_limit_stops_the_command(self):
        cg = fake_cgroup(self.tmp, limit="max")
        pidfile = self.tmp / "worker.pid"
        before = signal.getsignal(signal.SIGINT)

        def cancel():
            wait_for(pidfile)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=cancel)
        t.start()
        code, _ = self.run_guard(cg, "sh", "-c", stubborn_child_script(pidfile))
        t.join()
        self.assertEqual(code, 128 + signal.SIGINT)
        self.assertTrue(wait_gone(int(pidfile.read_text().strip())), "cancel left the command running")
        self.assertIs(signal.getsignal(signal.SIGINT), before, "run left its signal handlers installed")

    def test_sigterm_to_the_guard_process_stops_the_command(self):
        cg = fake_cgroup(self.tmp, limit="max")
        pidfile = self.tmp / "worker.pid"
        guard = subprocess.Popen([sys.executable, str(SCRIPT), "--cgroup-dir", str(cg), "run",
                                  "--grace", "1", "--", "sh", "-c", stubborn_child_script(pidfile)])
        worker = wait_for(pidfile)
        guard.send_signal(signal.SIGTERM)
        self.assertEqual(guard.wait(timeout=15), 128 + signal.SIGTERM)
        self.assertTrue(wait_gone(worker), "SIGTERM to the guard left the command running")


    def test_cancelling_a_plain_command_exits_128_plus_the_signal(self):
        # A TERM-honouring command leaves only a zombie leader, which macOS reports as EPERM.
        cg = fake_cgroup(self.tmp, limit="max")
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                guard = subprocess.Popen([sys.executable, str(SCRIPT), "--cgroup-dir", str(cg),
                                          "run", "--grace", "1", "--", "sleep", "20"],
                                         stderr=subprocess.PIPE, text=True)
                time.sleep(0.6)
                guard.send_signal(signal.SIGTERM)
                _, err = guard.communicate(timeout=15)
                self.assertEqual((guard.returncode, err), (128 + signal.SIGTERM, ""))

    def test_cancelling_in_process_stops_a_plain_command(self):
        cg = fake_cgroup(self.tmp, limit="max")
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        self.assertEqual(self.run_guard(cg, "sleep", "20"), (128 + signal.SIGTERM, ""))

    def test_a_plain_command_over_the_threshold_is_stopped(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB))
        code, err = self.run_guard(cg, "sleep", "20")
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertIn("memory-guard: stopped sleep (1 argument):", err)

    def test_workers_left_by_an_exited_leader_stay_guarded(self):
        cg = fake_cgroup(self.tmp)
        pidfile = self.tmp / "worker.pid"
        script = f"sleep 60 & echo $! > {pidfile}; exit 0"

        def climb():
            wait_for(pidfile)
            time.sleep(0.3)  # the leader has exited by now; only the worker is left
            (cg / "memory.current").write_text(f"{int(2.9 * GIB)}\n")

        t = threading.Thread(target=climb)
        t.start()
        code, err = self.run_guard(cg, "sh", "-c", script)
        t.join()
        self.assertEqual(code, mg.STOPPED_EXIT)
        self.assertIn("memory-guard: stopped sh", err)
        self.assertTrue(wait_gone(int(pidfile.read_text().strip())), "the worker was left unguarded")

    def test_the_leader_status_returns_once_its_workers_finish(self):
        cg = fake_cgroup(self.tmp)
        started = time.monotonic()
        code, err = self.run_guard(cg, "sh", "-c", "sleep 0.6 & exit 4")
        self.assertEqual((code, err), (4, ""))
        self.assertGreaterEqual(time.monotonic() - started, 0.5)

    def test_an_unreadable_memory_current_is_reported_once(self):
        cg = fake_cgroup(self.tmp)
        (cg / "memory.current").unlink()
        code, err = self.run_guard(cg, "sh", "-c", "sleep 0.3", "secret-arg")
        self.assertEqual(code, 0)
        self.assertEqual(err.count("cannot read memory.current"), 1)
        self.assertIn("sh (3 arguments) is running unguarded", err)
        self.assertNotIn("secret-arg", err)

    def test_a_command_that_cannot_start_exits_127_or_126(self):
        cg = fake_cgroup(self.tmp)
        code, err = self.run_guard(cg, str(self.tmp / "no-such-tool"), "--token=SECRET")
        self.assertEqual(code, 127)
        self.assertIn("memory-guard: cannot run no-such-tool:", err)
        self.assertNotIn("SECRET", err)
        script = self.tmp / "not-executable.sh"
        script.write_text("echo hi\n")
        self.assertEqual(self.run_guard(cg, str(script))[0], 126)


class ConfigTests(unittest.TestCase):
    def test_fraction_is_bounded(self):
        for bad in ("0.99", "0", "lots"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as cm:
                mg.fraction(bad)
            self.assertIn("--max-fraction", str(cm.exception.code))

    def test_a_bad_stored_setting_warns_once_and_uses_the_default(self):
        for bad in ("85", "85%", "0.99", "nan"):
            with self.subTest(bad=bad), mock.patch.dict(os.environ, {"MEMORY_GUARD_MAX_FRACTION": bad}):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(mg.fraction(None), mg.DEFAULT_FRACTION)
                self.assertEqual(len(err.getvalue().splitlines()), 1)
                self.assertIn("MEMORY_GUARD_MAX_FRACTION", err.getvalue())
                self.assertNotIn("--max-fraction", err.getvalue())
                self.assertEqual(mg.fraction("0.6"), 0.6)

    def test_fraction_reads_cli_then_env_then_manifest(self):
        with mock.patch.dict(os.environ, {"MEMORY_GUARD_MAX_FRACTION": "0.5"}):
            self.assertEqual(mg.fraction("0.6"), 0.6)
            self.assertEqual(mg.fraction(None), 0.5)

    def test_an_unreadable_setting_falls_back_to_the_cli_or_default(self):
        broken = types.ModuleType("skill_config")
        with mock.patch.dict(sys.modules, {"skill_config": broken}):
            self.assertEqual(mg.fraction("0.6"), 0.6)
            self.assertEqual(mg.fraction(None), mg.DEFAULT_FRACTION)

    def test_run_needs_a_command(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            mg.main(["run", "--"])
        self.assertEqual(cm.exception.code, 2)

    def test_manifest_declares_the_default(self):
        cfg = json.loads((SCRIPT.parent.parent / "manifest.json").read_text())["config"]
        self.assertEqual(float(cfg["MEMORY_GUARD_MAX_FRACTION"]), mg.DEFAULT_FRACTION)


if __name__ == "__main__":
    unittest.main()
