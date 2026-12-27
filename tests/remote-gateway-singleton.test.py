#!/usr/bin/env python3
"""MC1 slice-2: the gateway bridge's per-workspace singleton glue.

Verifies the thin wiring around workspace_lock (the primitive itself is tested in
tests/workspace-lock.test.py, incl. the O_EXCL concurrency + heartbeat-P1 cases):
acquire/release round-trip, the SUTANDO_BRIDGE_LOCK kill-switch, the deferred
path (a live holder → the bridge must NOT poll), and fail-open (a lock-layer
error must never stop the bridge from polling — task delivery must not wedge).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent

# Point the bridge's dirs at a temp tree + pin the host label BEFORE importing,
# so _STATE (and thus _LOCK_WS = _STATE.parent) resolve into the sandbox.
_TMP = tempfile.mkdtemp()
os.environ["AGENT_CONNECT_STATE_DIR"] = str(Path(_TMP) / "state")
os.environ["AGENT_CONNECT_TASK_DIR"] = str(Path(_TMP) / "tasks")
os.environ["AGENT_CONNECT_RESULT_DIR"] = str(Path(_TMP) / "results")
os.environ["SUTANDO_HOST_LABEL"] = "testhost"
os.environ.setdefault("REMOTE_TASK_TOKEN", "https://example|secret")

sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
import ag2_sparrow.remote_gateway_bridge as rgb  # noqa: E402


class SingletonGlueTest(unittest.TestCase):
    def _lockfile(self) -> Path:
        return rgb._LOCK_WS / "state" / "locks" / "gateway-bridge.lock"

    def setUp(self):
        os.environ.pop("SUTANDO_BRIDGE_LOCK", None)
        self._lockfile().unlink(missing_ok=True)   # force-clear (foreign or ours)

    def tearDown(self):
        os.environ.pop("SUTANDO_BRIDGE_LOCK", None)
        self._lockfile().unlink(missing_ok=True)

    def test_acquire_release_roundtrip(self):
        self.assertTrue(rgb._acquire_singleton())
        self.assertTrue(self._lockfile().exists())
        rgb._release_singleton()
        self.assertFalse(self._lockfile().exists())

    def test_kill_switch_disables(self):
        os.environ["SUTANDO_BRIDGE_LOCK"] = "0"
        self.assertTrue(rgb._acquire_singleton())        # proceeds
        self.assertFalse(self._lockfile().exists())      # but never touches the lock
        self.assertTrue(rgb._heartbeat_singleton())      # lock disabled → fail-open True
        rgb._release_singleton()

    def test_heartbeat_lost_ownership_stops_poll(self):
        # Regression (Codex review on #2153): after a stale takeover a replacement
        # reaps our lock, so workspace_lock.heartbeat() returns False. The bridge
        # MUST treat that as lost ownership and stop polling — else the reaped
        # process and the new owner dual-poll the relay bearer. Force the False
        # and prove _heartbeat_singleton propagates it (the main loop's
        # `if not _heartbeat_singleton(): return` then exits before the next poll).
        self.assertTrue(rgb._acquire_singleton())        # we hold it
        orig = rgb._ws_heartbeat
        rgb._ws_heartbeat = lambda *a, **k: False        # reaped by a replacement
        try:
            self.assertFalse(rgb._heartbeat_singleton(), "lost lock must signal stop-poll")
        finally:
            rgb._ws_heartbeat = orig
        self.assertTrue(rgb._heartbeat_singleton())      # still-held → keep polling
        rgb._release_singleton()

    def test_heartbeat_fail_open_on_error(self):
        # A heartbeat backend error must NOT be read as lost ownership (fail-open):
        # a lock bug can't be allowed to wedge task delivery.
        self.assertTrue(rgb._acquire_singleton())
        orig = rgb._ws_heartbeat

        def boom(*a, **k):
            raise RuntimeError("heartbeat backend exploded")
        rgb._ws_heartbeat = boom
        try:
            self.assertTrue(rgb._heartbeat_singleton())  # error → keep polling
        finally:
            rgb._ws_heartbeat = orig
        rgb._release_singleton()

    def _with_heartbeat(self, fake):
        orig_hb, orig_stale = rgb._ws_heartbeat, rgb._LOCK_STALE_S
        rgb._ws_heartbeat, rgb._LOCK_STALE_S = fake, 1
        rgb._OWNERSHIP_RELINQUISHED.clear()
        self.addCleanup(setattr, rgb, "_ws_heartbeat", orig_hb)
        self.addCleanup(setattr, rgb, "_LOCK_STALE_S", orig_stale)

    def test_heartbeat_loop_records_a_lost_lock_and_stops(self):
        # Run in the calling thread: coverage does not trace other threads here.
        self.assertTrue(rgb._acquire_singleton())
        calls = []
        self._with_heartbeat(lambda *a, **k: calls.append(a) or False)
        rgb._lock_heartbeat_loop()
        self.assertEqual(len(calls), 1, "the loop must stop at the first loss")
        self.assertTrue(rgb._LOCK_LOST.is_set(), "a lost heartbeat must set the flag")
        self._lockfile().unlink(missing_ok=True)
        self.assertTrue(rgb._acquire_singleton())
        self.assertFalse(rgb._LOCK_LOST.is_set(), "a fresh acquire starts un-lost")
        rgb._release_singleton()

    def test_heartbeat_loop_refreshes_until_relinquished(self):
        calls = []

        def held(*a, **k):
            calls.append(a)
            if len(calls) == 2:
                rgb._OWNERSHIP_RELINQUISHED.set()
            return True
        self._with_heartbeat(held)
        rgb._lock_heartbeat_loop()
        self.assertEqual(len(calls), 2, "relinquishing ownership must stop the loop")
        self.assertFalse(rgb._LOCK_LOST.is_set())

    def test_heartbeat_loop_stops_refreshing_while_the_main_loop_stalls(self):
        import threading
        calls, logged = [], []
        saved = (rgb._LOCK_PASS_MAX_S, rgb._LOOP_TICK["at"], rgb._log)
        self.addCleanup(setattr, rgb, "_LOCK_PASS_MAX_S", saved[0])
        self.addCleanup(rgb._LOOP_TICK.__setitem__, "at", saved[1])
        self.addCleanup(setattr, rgb, "_log", saved[2])
        rgb._log = logged.append

        def held(*a, **k):
            calls.append(a)
            rgb._OWNERSHIP_RELINQUISHED.set()
            return True
        self._with_heartbeat(held)
        rgb._LOCK_PASS_MAX_S = 10
        rgb._LOOP_TICK["at"] = time.monotonic() - 100   # the loop has been stuck
        # Progress resumes after a few idle intervals; the refresh resumes with it.
        threading.Timer(1.3, rgb._stamp_loop_progress).start()
        t0 = time.monotonic()
        rgb._lock_heartbeat_loop()
        self.assertGreaterEqual(time.monotonic() - t0, 1.3, "the loop must wait for progress")
        self.assertEqual(len(calls), 1, "no refresh while stalled; one once progress resumes")
        self.assertFalse(rgb._LOCK_LOST.is_set())
        self.assertEqual(sum("made no progress" in m for m in logged), 1, logged)

    def test_pass_bound_covers_a_full_pass_with_margin(self):
        # Data pin: the bound is twice one pass, and it exceeds the stale window.
        one_pass = rgb.POLL_READ_TIMEOUT_S + rgb._POLL_BACKOFF_MAX_S + 2 * rgb._REQ_TIMEOUT_S
        self.assertEqual(rgb._LOCK_PASS_MAX_S, 2 * one_pass)
        self.assertGreater(rgb._LOCK_PASS_MAX_S, rgb._LOCK_STALE_S)

    def test_start_lock_heartbeat_runs_the_loop_on_a_daemon_thread(self):
        import threading
        calls = []
        self._with_heartbeat(lambda *a, **k: calls.append(a) or True)
        rgb._start_lock_heartbeat()
        th = next(t for t in threading.enumerate() if t.name == "sparrow-lock-heartbeat")
        self.assertTrue(th.daemon)
        deadline = time.time() + 5
        while not calls and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(calls, "the thread must refresh the lock")
        rgb._OWNERSHIP_RELINQUISHED.set()
        th.join(5)
        self.assertFalse(th.is_alive())

    def test_main_loop_stops_on_a_lost_flag_before_polling(self):
        import threading
        reached = []

        def must_not_run(name):
            def _stub(*a, **k):
                reached.append(name)
                raise KeyboardInterrupt(name)   # escapes the loop's catch-all
            return _stub

        def finished_thread(_inflight):
            t = threading.Thread(target=lambda: None)
            t.start()
            return t
        stubs = {"_acquire_singleton": lambda: True, "_start_lock_heartbeat": lambda: None,
                 "_load_inflight": set, "_recover_orphan_proactive": lambda: None,
                 "_emit_gateway_status": lambda *a, **k: None,
                 "refresh_routing": lambda **k: None,
                 "_maybe_start_event_channel": lambda: None,
                 "_start_results_watcher": lambda: None,
                 "_start_outbound_worker": finished_thread,
                 "_heartbeat_singleton": must_not_run("_heartbeat_singleton"),
                 "_req": must_not_run("_req")}
        saved = {k: getattr(rgb, k) for k in stubs}
        logged = []
        saved["_log"] = rgb._log
        for k, v in stubs.items():
            setattr(rgb, k, v)
        rgb._log = logged.append
        rgb._LOCK_LOST.set()
        try:
            th = threading.Thread(target=rgb.main, daemon=True)
            th.start()
            th.join(10)
            self.assertFalse(th.is_alive(), "main() must return once the lock is lost")
        finally:
            for k, v in saved.items():
                setattr(rgb, k, v)
            rgb._LOCK_LOST.clear()
            rgb._OUTBOUND_STOP.clear()
            rgb._OUTBOUND_WAKE.clear()
        self.assertEqual(reached, [], "the flag must stop the loop before any poll")
        self.assertTrue(any("lost workspace poller lock" in m for m in logged), logged)

    def test_main_heartbeats_before_it_waits_to_settle_the_room(self):
        # The settle can wait on the connections record lock; the lease must stay fresh meanwhile.
        order = []

        def settle():
            order.append("settle")
            raise KeyboardInterrupt("stop")
        stubs = {"_acquire_singleton": lambda: True, "_start_lock_heartbeat": lambda: order.append("heartbeat"),
                 "_settle_proactive_room": settle}
        saved = {k: getattr(rgb, k) for k in stubs}
        for k, v in stubs.items():
            setattr(rgb, k, v)
        try:
            with self.assertRaises(KeyboardInterrupt):
                rgb.main()
        finally:
            for k, v in saved.items():
                setattr(rgb, k, v)
        self.assertEqual(order, ["heartbeat", "settle"])

    def _run_main_with_gate(self, gate):
        order = []

        def settle():
            order.append("settle")
            raise KeyboardInterrupt("stop")
        stubs = {"_acquire_singleton": lambda: True, "_start_lock_heartbeat": lambda: order.append("heartbeat"),
                 "_settle_proactive_room": settle, "STAND_DOWN_GATE": gate, "_log": order.append}
        saved = {k: getattr(rgb, k) for k in stubs}
        for k, v in stubs.items():
            setattr(rgb, k, v)
        try:
            try:
                rgb.main()
            except SystemExit as e:
                order.append(("exit", e.code))
            except KeyboardInterrupt:
                pass
        finally:
            for k, v in saved.items():
                setattr(rgb, k, v)
        return order

    def test_main_stands_down_with_exit_75_when_the_host_parked_it(self):
        # After the lease, before the room settles or anything polls: rc 75 is never relaunched.
        order = self._run_main_with_gate(lambda: "parked by a primary move")
        self.assertEqual(order, ["heartbeat", "standing down: parked by a primary move", ("exit", 75)])

    def test_main_runs_when_the_gate_says_nothing_or_cannot_answer(self):
        self.assertEqual(self._run_main_with_gate(lambda: None), ["heartbeat", "settle"])

        def boom():
            raise OSError("record unreadable")
        order = self._run_main_with_gate(boom)
        self.assertEqual((order[0], order[-1]), ("heartbeat", "settle"))
        self.assertTrue(order[1].startswith("stand-down check failed"), order)

    def test_main_stands_down_with_exit_75_when_deferred(self):
        # A supervising wrapper (gateway-bridge-wrapper.sh) relaunches any child
        # that exits, except rc 75: so a deferral must exit 75, not return 0.
        orig = rgb._acquire_singleton
        rgb._acquire_singleton = lambda: False
        try:
            with self.assertRaises(SystemExit) as ctx:
                rgb.main()
        finally:
            rgb._acquire_singleton = orig
        self.assertEqual(ctx.exception.code, 75)

    def test_deferred_when_live_holder(self):
        lf = self._lockfile()
        lf.parent.mkdir(parents=True, exist_ok=True)
        live = os.getppid()                              # a running process that is not us
        lf.write_text(json.dumps({"role": "gateway-bridge", "pid": live,
                                  "host": rgb._stable_host_label(),
                                  "heartbeat_at": int(time.time()),
                                  "schema_version": 1}))
        self.assertFalse(rgb._acquire_singleton())       # live holder → must defer (no poll)
        self.assertEqual(json.loads(lf.read_text())["pid"], live)  # holder untouched

    @unittest.skipIf(os.name == "nt", "no pid probe on Windows: heartbeat rule only")
    def test_dead_holder_on_this_host_is_taken_over_at_once(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"]); child.wait()
        lf = self._lockfile()
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text(json.dumps({"role": "gateway-bridge", "pid": child.pid,
                                  "host": rgb._stable_host_label(),   # the label the lock compares
                                  "heartbeat_at": int(time.time()),
                                  "schema_version": 1}))
        self.assertTrue(rgb._acquire_singleton())        # no stale-window wait for a corpse
        self.assertEqual(json.loads(lf.read_text())["pid"], os.getpid())
        rgb._release_singleton()

    def test_a_held_exit_retains_the_lock_past_its_own_pid(self):
        self.assertTrue(rgb._acquire_singleton())
        orig = rgb._join_push_thread
        rgb._join_push_thread = lambda *a, **k: False    # a publication still in flight
        try:
            rgb._release_singleton()
        finally:
            rgb._join_push_thread = orig
        held = json.loads(self._lockfile().read_text())
        self.assertEqual(held["pid"], os.getpid())       # not released
        self.assertTrue(held.get("retained"))            # so a dead-pid probe will not reap it

    def test_a_held_exit_keeps_the_lock_when_retain_fails(self):
        self.assertTrue(rgb._acquire_singleton())
        orig_join, orig_retain = rgb._join_push_thread, rgb._ws_retain
        rgb._join_push_thread = lambda *a, **k: False

        def boom(*a, **k):
            raise OSError("locks dir unwritable")
        rgb._ws_retain = boom
        try:
            rgb._release_singleton()                     # an exit hook must not raise
        finally:
            rgb._join_push_thread, rgb._ws_retain = orig_join, orig_retain
        held = json.loads(self._lockfile().read_text())
        self.assertEqual(held["pid"], os.getpid())       # still held, never released
        self.assertNotIn("retained", held)

    def test_a_held_exit_logs_a_failed_retain_and_returns(self):
        import io
        lines = self._with_signal_sinks(io.StringIO())
        self.assertTrue(rgb._acquire_singleton())
        orig_join, orig_retain = rgb._join_push_thread, rgb._ws_retain
        rgb._join_push_thread = lambda *a, **k: False

        def boom(*a, **k):
            raise OSError("locks dir unwritable")
        rgb._ws_retain = boom
        try:
            rgb._release_singleton()
        finally:
            rgb._join_push_thread, rgb._ws_retain = orig_join, orig_retain
        failed = [l for l in lines if "singleton: retain failed (OSError at " in l and "unwritable" not in l]
        self.assertEqual(len(failed), 1, lines)
        self.assertEqual(json.loads(self._lockfile().read_text())["pid"], os.getpid())

    def test_fail_open_on_acquire_error(self):
        orig = rgb._ws_acquire

        def boom(*a, **k):
            raise RuntimeError("lock backend exploded")
        rgb._ws_acquire = boom
        try:
            self.assertTrue(rgb._acquire_singleton())    # error → proceed to poll (fail-open)
        finally:
            rgb._ws_acquire = orig

    def _with_signal_sinks(self, stdout):
        """Route the handler's two sinks: stdout to `stdout`, the file line to a
        list. Returns the list."""
        lines = []
        saved = (sys.stdout, rgb._append_log_file)
        sys.stdout, rgb._append_log_file = stdout, lines.append
        self.addCleanup(lambda: setattr(sys, "stdout", saved[0]))
        self.addCleanup(setattr, rgb, "_append_log_file", saved[1])
        return lines

    def test_signal_exit_names_the_signal_and_exits_0(self):
        import io
        out = io.StringIO()
        lines = self._with_signal_sinks(out)
        with self.assertRaises(SystemExit) as ctx:
            rgb._exit_on_signal(signal.SIGTERM, None)
        self.assertEqual(ctx.exception.code, 0)
        want = "[remote-gateway-bridge] received SIGTERM — exiting"
        self.assertEqual(lines, [want])
        self.assertEqual(out.getvalue(), want + "\n")

    def test_signal_exit_logs_the_file_line_when_print_is_reentrant(self):
        # The signal landed inside print: the next print raises, as the
        # BufferedWriter does on re-entry. The file line must still be written.
        class Reentrant:
            def write(self, _data):
                raise RuntimeError("reentrant call inside <_io.BufferedWriter>")

            def flush(self):
                raise RuntimeError("reentrant call inside <_io.BufferedWriter>")
        lines = self._with_signal_sinks(Reentrant())
        with self.assertRaises(SystemExit) as ctx:
            rgb._exit_on_signal(signal.SIGINT, None)
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(lines, ["[remote-gateway-bridge] received SIGINT — exiting"])

    def test_signal_exit_survives_a_closed_stdout_fd(self):
        # Both stdout sinks refuse (stream re-entry, then the raw fd): the file
        # line is still written and the exit is still 0.
        class Reentrant:
            def write(self, _data):
                raise RuntimeError("reentrant call inside <_io.BufferedWriter>")

            def flush(self):
                raise RuntimeError("reentrant call inside <_io.BufferedWriter>")

        class NoFd:
            def __getattr__(self, name):
                return getattr(os, name)

            @staticmethod
            def write(_fd, _data):
                raise OSError(9, "Bad file descriptor")
        lines = self._with_signal_sinks(Reentrant())
        rgb.os = NoFd()
        self.addCleanup(setattr, rgb, "os", os)
        with self.assertRaises(SystemExit) as ctx:
            rgb._exit_on_signal(signal.SIGTERM, None)
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(lines, ["[remote-gateway-bridge] received SIGTERM — exiting"])

    def test_signal_exit_survives_a_failing_log(self):
        def boom(_line):
            raise OSError("disk gone")
        import io
        out = io.StringIO()
        self._with_signal_sinks(out)
        rgb._append_log_file = boom
        with self.assertRaises(SystemExit) as ctx:
            rgb._exit_on_signal(signal.SIGINT, None)
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("received SIGINT — exiting", out.getvalue())


class BoundedExitTest(unittest.TestCase):
    """run() is the process entry: a code main() returns becomes a bounded exit.
    The real-process cases live in packages/ag2-sparrow/tests/test_lock_heartbeat_thread.py."""

    def _patched(self, **attrs):
        saved = {k: getattr(rgb, k) for k in attrs}
        for k, v in attrs.items():
            setattr(rgb, k, v)
        self.addCleanup(lambda: [setattr(rgb, k, v) for k, v in saved.items()])

    def test_run_exits_bounded_with_the_code_main_returns(self):
        exits = []
        self._patched(main=lambda: rgb.LOCK_LOST_EXIT_CODE, _exit_bounded=exits.append)
        rgb.run()
        self.assertEqual(exits, [70])

    def test_run_does_not_exit_when_main_returns_nothing(self):
        exits = []
        self._patched(main=lambda: None, _exit_bounded=exits.append)
        rgb.run()
        self.assertEqual(exits, [])

    def test_the_deadline_is_armed_before_any_output_and_does_no_io(self):
        order = []

        class Timer:
            def __init__(self, interval, fn, args=()):
                self.interval, self.fn, self.args, self.daemon = interval, fn, args, False

            def start(self):
                order.append(("armed", self.interval, self.fn, self.args, self.daemon))
        self._patched(_log=lambda m: order.append(("log", m)))
        real_timer = rgb.threading.Timer
        rgb.threading.Timer = Timer
        self.addCleanup(setattr, rgb.threading, "Timer", real_timer)
        with self.assertRaises(SystemExit) as ctx:
            rgb._exit_bounded(70)
        self.assertEqual(ctx.exception.code, 70)
        self.assertEqual(order[0], ("armed", rgb._EXIT_HOOKS_BOUND_S, os._exit, (70,), True),
                         "the deadline calls os._exit itself: no write or flush can block it")
        self.assertEqual(order[1][0], "log")

    def test_the_package_entry_is_run(self):
        import ag2_sparrow.__main__ as entry
        from unittest import mock
        with mock.patch.object(rgb, "run") as run, mock.patch.object(sys, "argv", ["ag2-sparrow"]):
            entry.main()
        run.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
