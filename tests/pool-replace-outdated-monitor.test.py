#!/usr/bin/env python3
"""The pool's sweep replaces a worker's monitor that was started from older code than the checkout has.

Real tmux on a private socket: a stand-in checkout whose monitor writes its state file and holds its tick
lock as the real one does. At most one is replaced per sweep, never in the middle of a tick or an answer,
never the worker's own session, and a new one that gives no reading is reported and stops the others.

Run: python3 tests/pool-replace-outdated-monitor.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(REPO / "src")]

import core_monitor_reload as mr  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rem = _load("pool_remedy", SCRIPTS / "pool_remedy.py")
wi, ps = rem.wi, rem.ps
ciw = _load("core_input_watch", REPO / "src" / "core-input-watch.py")
W1, W2 = "1" * 32, "2" * 32
IDLE = {"session_alive": True, "pane": ps.PANE_IDLE}
MONITOR = f"""import json, os, sys, time
sys.path.insert(0, {str(REPO / "src")!r})
import core_monitor_reload as mr
import helper_mod
out = next(a for a in sys.argv if a.startswith("--out="))[6:]
lock = mr.TickLock(out); lock.held = not helper_mod.NO_LOCK; lock.take()
if not helper_mod.SILENT:
    open(out, "w").write(json.dumps({{"state": "idle-ready", "tick_lock": lock.reading()}}))
while True:
    lock.drop(); time.sleep(0.2); lock.take()
"""


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class Replace(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pm", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.sock = str(self.dir / "s")
        self.addCleanup(subprocess.run, ["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        self.repo, self.ws = self.dir / "repo", self.dir / "ws"
        (self.repo / "src").mkdir(parents=True)
        (self.ws / "state").mkdir(parents=True)
        (self.repo / "src" / "core-input-watch.py").write_text(MONITOR)
        self.code("v = 1")
        (self.ws / "state" / "roster.json").write_text(json.dumps(
            {"workers": {w: {"state": "live", "label": w[:2]} for w in (W1, W2)}}))
        for w in (W1, W2):
            wi.record_session(self.ws, w, "s", runtime="claude", relation=wi.RELATION_NEW)
            wi.start_incarnation(self.ws, w, "s", tmux_socket=self.sock, tmux_session=self.name(w))
            subprocess.run(["tmux", "-S", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", self.name(w), "cat"],
                           check=True, capture_output=True)
        for const, value in (("WATCH_TICK_WAIT_S", 1.0), ("WATCH_START_S", 6.0)):
            p = mock.patch.object(rem, const, value)
            p.start()
            self.addCleanup(p.stop)
        self.obs = {W1: dict(IDLE), W2: dict(IDLE)}

    def name(self, w):
        return wi.tmux_session_name(w)

    def code(self, text, silent=False, no_lock=False):
        (self.repo / "src" / "helper_mod.py").write_text(f"{text}\nSILENT = {silent}\nNO_LOCK = {no_lock}\n")

    def reads(self, w, held=True, **reading):
        """The monitor's state file as it would write it."""
        lock = {} if held is None else {"tick_lock": {"pid": self.pids(w)[0], "held": held}}
        self.out(w).write_text(json.dumps({**reading, **lock}))

    def out(self, w):
        return rem._watch_out(self.ws, self.name(w))

    def sweep(self):
        return rem.ensure_input_watches(self.ws, self.repo, self.obs)

    def pids(self, w):
        return rem._watch_pids(self.sock, self.name(w), subprocess.run)

    def pane(self, w):
        return subprocess.run(["tmux", "-S", self.sock, "display-message", "-p", "-t", f"={self.name(w)}:",
                               "#{pane_id} #{pane_pid}"], capture_output=True, text=True).stdout

    def started(self):
        """Both monitors running and past their first reading."""
        self.sweep()
        end = time.time() + 10
        while not all(self.out(w).exists() and len(self.pids(w)) == 1 for w in (W1, W2)):
            self.assertLess(time.time(), end, "the monitors never started")
            time.sleep(0.1)
        return {w: self.pids(w) for w in (W1, W2)}

    def test_changed_code_replaces_one_monitor_per_sweep_and_never_the_workers_session(self):
        before, panes = self.started(), {w: self.pane(w) for w in (W1, W2)}
        self.assertFalse([r for r in self.sweep().values() if "replaced" in r], "the code is what they run")
        self.code("v = 2")
        got = self.sweep()
        self.assertEqual([got[w].get("replaced") for w in (W1, W2)], [True, None])
        self.assertEqual((len(self.pids(W1)), self.pids(W2)), (1, before[W2]))
        self.assertNotEqual(self.pids(W1), before[W1])
        with self.assertRaises(ProcessLookupError):
            os.kill(before[W1][0], 0)
        got = self.sweep()
        self.assertEqual([got[w].get("replaced") for w in (W1, W2)], [None, True])
        self.assertFalse([r for r in self.sweep().values() if "replaced" in r])
        self.assertEqual({w: self.pane(w) for w in (W1, W2)}, panes, "the workers' own sessions are as they were")

    def test_a_monitor_in_a_tick_or_an_answer_is_left_for_the_next_sweep(self):
        before = self.started()
        self.obs.pop(W2)
        self.code("v = 2")
        with mr.locked(mr.tick_lock_path(str(self.out(W1))), 5) as mine:
            self.assertTrue(mine)
            self.assertEqual(self.sweep()[W1]["outdated"], "it is in the middle of a tick")
        self.reads(W1, state="running", auto_answered={"key": "Enter"})
        self.assertEqual(self.sweep()[W1]["outdated"], "it has just answered a prompt")
        self.reads(W1)
        with mock.patch("tmux_pane_keys.fence_status", return_value="busy"):
            self.assertEqual(self.sweep()[W1]["outdated"], "a key is being sent")
        self.out(W1).write_text("not json")
        self.assertEqual(self.sweep()[W1]["outdated"], "its last reading could not be read")
        self.assertEqual(self.pids(W1), before[W1])
        # A prompt only the owner can answer does not keep old code watching it.
        self.reads(W1, state="blocked-human")
        self.obs[W1]["pane"] = ps.PANE_GATE
        self.assertTrue(self.sweep()[W1]["replaced"])

    def test_a_monitor_from_before_the_stamp_is_replaced_only_with_no_prompt_on_screen(self):
        with mock.patch.object(rem, "watch_version", return_value=""):
            before = self.started()
        self.obs.pop(W2)
        for state, pane in (("blocked-human", ps.PANE_IDLE), ("idle-ready", ps.PANE_GATE), ("idle-ready", None)):
            self.reads(W1, held=None, state=state)
            self.obs[W1]["pane"] = pane
            self.assertEqual(self.sweep()[W1]["outdated"], "a prompt is on the worker's screen", (state, pane))
        self.assertEqual(self.pids(W1), before[W1])
        self.obs[W1]["pane"] = ps.PANE_WORKING
        self.assertTrue(self.sweep()[W1]["replaced"])

    def test_a_stamp_is_no_proof_of_the_lock_one_that_could_not_take_it_waits_for_an_empty_screen(self):
        self.code("v = 1", no_lock=True)
        before = self.started()
        self.obs.pop(W2)
        self.assertFalse(json.loads(self.out(W1).read_text())["tick_lock"]["held"])
        self.code("v = 2")
        self.obs[W1]["pane"] = ps.PANE_GATE
        self.assertEqual(self.sweep()[W1]["outdated"], "a prompt is on the worker's screen", "though its lock is free")
        # Another process's word for the lock, or none, is not this monitor's.
        for lock in ({"pid": 1, "held": True}, True, None):
            self.out(W1).write_text(json.dumps({"state": "idle-ready", "tick_lock": lock}))
            self.assertEqual(self.sweep()[W1]["outdated"], "a prompt is on the worker's screen", lock)
        self.assertEqual(self.pids(W1), before[W1])
        self.reads(W1, held=False, state="idle-ready")
        self.obs[W1]["pane"] = ps.PANE_IDLE
        with mock.patch.object(mr.os, "open", side_effect=OSError("no lock file")):  # the sweep cannot have it either
            self.assertTrue(self.sweep()[W1]["replaced"])

    def test_a_new_monitor_that_gives_no_reading_is_reported_and_the_others_are_kept(self):
        before = self.started()
        self.code("v = 2", silent=True)
        got = self.sweep()
        self.assertEqual((got[W1]["outcome"], got[W1]["why"]),
                         (rem.SUPERVISOR_FAILED, "the old monitor was stopped and the new monitor gave no reading"))
        for _ in range(2):
            self.assertFalse([r for r in self.sweep().values() if "replaced" in r])
        self.assertEqual(self.pids(W2), before[W2], "a working monitor is not given up for code that did not start")
        self.code("v = 3")
        self.assertTrue(self.sweep()[W1]["replaced"], "new code is tried")

    def test_a_late_reading_or_a_worker_that_is_gone_lifts_the_hold(self):
        path = self.ws / "state" / rem.WATCH_FAILED_FILE
        now = time.time()
        path.write_text(json.dumps({"version": "v", "worker": W1, "at": now - 5}))
        self.assertTrue(rem._watch_failed(self.ws, "v", self.obs))
        self.assertFalse(rem._watch_failed(self.ws, "v2", self.obs))
        self.assertFalse(rem._watch_failed(self.ws, "v", {W2: IDLE}))
        self.out(W1).write_text("{}")
        self.assertFalse(rem._watch_failed(self.ws, "v", self.obs))
        path.write_text("not json")
        self.assertTrue(rem._watch_failed(self.ws, "v", self.obs), "an unreadable record holds")

    def test_one_that_does_not_stop_or_cannot_be_read_is_never_doubled(self):
        before = self.started()
        self.obs.pop(W2)
        self.code("v = 2")
        with mock.patch.object(mr, "stop", return_value=False):
            self.assertEqual(self.sweep()[W1]["outdated"], "it did not stop")
        with mock.patch.object(rem, "_watch_pids", return_value=[]):
            self.assertEqual(self.sweep()[W1]["outdated"], "its process was not found")
        with mock.patch.object(rem, "_watch_pids", side_effect=mr.Indeterminate("unread")):
            self.assertEqual(self.sweep()[W1]["outdated"], "unread")
        self.assertEqual(self.pids(W1), before[W1])
        real = rem.ensure_input_watch
        with mock.patch.object(rem, "ensure_input_watch",
                               lambda *a, **k: {"outcome": rem.SUPERVISOR_FAILED, "why": "no tmux"}
                               if not self.pids_or_none(W1) else real(*a, **k)):
            self.assertEqual(self.sweep()[W1]["why"], "the old monitor was stopped and no tmux")

    def pids_or_none(self, w):
        try:
            return self.pids(w)
        except mr.Indeterminate:
            return []

    def test_probes_that_cannot_answer(self):
        def run(rcs):
            answers = iter(rcs)
            return lambda *a, **k: subprocess.CompletedProcess(a, *next(answers))
        with self.assertRaises(mr.Indeterminate):
            rem._watch_pids(self.sock, "x", run([(1, "", "")]))
        with self.assertRaises(mr.Indeterminate):
            rem._watch_pids(self.sock, "x", run([(0, "12\n", ""), (2, "", "")]))
        self.assertIsNone(rem.replace_input_watch(self.ws, self.repo, W1, "v", None, runner=run([(1, "", "")])))
        with mock.patch.object(rem.sup, "_open_tmux", return_value=(None, None)):
            self.assertIsNone(rem.replace_input_watch(self.ws, self.repo, W1, "v", None))
        with mock.patch.object(rem.subprocess, "run", side_effect=OSError("no tmux")):
            self.assertEqual(rem.replace_input_watch(self.ws, self.repo, W1, "v", None)["why"], "no tmux")


class Version(unittest.TestCase):
    def test_it_follows_the_contents_of_every_file_the_monitor_loads_and_nothing_else(self):
        src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, src, True)
        self.assertEqual(mr.code_version(src / "none"), "")
        (src / "core-input-watch.py").write_text("def f():\n    import used\n")
        (src / "used.py").write_text("a = 1\n")
        (src / "unused.py").write_text("a = 1\n")
        first = mr.code_version(src)
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        (src / "unused.py").write_text("a = 2\n")
        os.utime(src / "used.py", (1, 1))
        self.assertEqual(mr.code_version(src), first, "neither another file nor a date")
        (src / "used.py").write_text("a = 2\n")
        self.assertNotEqual(mr.code_version(src), first)
        self.assertRegex(mr.code_version(), r"^[0-9a-f]{32}$")


class TickLock(unittest.TestCase):
    def test_the_monitors_wait_is_the_only_time_its_lock_is_free(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        out = str(d / "state.json")
        tick, free = mr.TickLock(out), []

        def is_free(*_):
            with mr.locked(mr.tick_lock_path(out), 0) as mine:
                free.append(mine)
        tick.take()
        is_free()
        with mock.patch.object(ciw, "_sleep", is_free):
            ciw._rest(1, tick)
            is_free()
            ciw._rest(1, None)
        self.assertEqual(free, [False, True, False, False])
        del tick
        is_free()
        self.assertTrue(free[-1], "a monitor that ended leaves it free")

    def test_a_monitor_without_its_lock_says_so_before_it_acts_again(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        out = d / "s.json"
        said = lambda: json.loads(out.read_text()).get("tick_lock")  # noqa: E731
        with mock.patch.object(mr.os, "open", side_effect=OSError):
            never = mr.TickLock(str(out))
        slept = []
        with mock.patch.object(ciw, "_sleep", lambda s: slept.append(out.exists() and said())):
            ciw._hold_tick(never, 3)                             # no lock file at start, and no reading yet
            self.assertEqual(slept, [{"pid": os.getpid(), "held": False}], "said, then one more wait")
            ciw._rest(3, never)
            self.assertEqual(len(slept), 2, "said once")
            out.write_text(json.dumps({"state": "idle-ready", "tick_lock": {"pid": os.getpid(), "held": True}}))
            tick = mr.TickLock(str(out))
            ciw._hold_tick(tick, 3)
            self.assertEqual((tick.held, len(slept)), (True, 2))
            with mock.patch("file_lock.lock_fd", side_effect=OSError):
                ciw._rest(3, tick)                               # lost later on
        self.assertEqual(json.loads(out.read_text()),
                         {"state": "idle-ready", "tick_lock": {"pid": os.getpid(), "held": False}})
        self.assertFalse(tick.take(), "never claimed again")


if __name__ == "__main__":
    unittest.main()
