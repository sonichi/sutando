#!/usr/bin/env python3
"""health-check starts no gateway bridge of its own beside a core that sparrowd is opted in to run.

The restart helper decides from the launchd job and wrapper only. With the opt-in set and sparrowd
started outside launchd, that reads as "no supervisor", and the helper would evict and spawn a bare
bridge beside sparrowd's core. Where this checkout owns the gateway's launchd job, the helper would
restart that job, whose wrapper takes an opt-in it cannot read for unset and starts a bare bridge.
The helper now reads the opt-in before every act (launchd restart, child kill, eviction, spawn), and
an answer it cannot read refuses too. A workspace proven not opted in restarts as before.

Run: python3 tests/health-check-gateway-restart-sparrowd-gate.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("CLAUDE_CONFIG_DIR", tempfile.mkdtemp(prefix="ccd-gw-gate-"))

REPO = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("hc_gw_gate", REPO / "src/health-check.py")
    mod = importlib.util.module_from_spec(spec)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


hc = _load()


class NoBridgeBesideSparrowd(unittest.TestCase):
    def host(self, opted, verdict=("absent", None)):
        """A host whose launchd says `verdict`, with every act of the restart helper recorded."""
        self.acts = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in (
                ("_bridge_supervision", lambda name: verdict),
                ("_sparrowd_core_opted_in", (lambda: opted) if not isinstance(opted, Exception) else None),
                ("_bridge_launch_plan", lambda name: self.acts.append("plan") or ("python3", {})),
                ("_evict_own_stale_bridge", lambda name: self.acts.append("evict") or (True, "")),
                ("_launch_bridge", lambda name, plan: self.acts.append("spawn") or True)):
            if value is not None:
                stack.enter_context(mock.patch.object(hc, name, value))

    def test_an_opted_in_core_is_never_evicted_or_spawned_beside(self):
        for stale in (False, True):
            self.host(True)
            ok, how = hc._restart_bridge("gateway-bridge", stale=stale)
            self.assertEqual((ok, self.acts), (False, []), f"stale={stale}")
            self.assertIn("this workspace opts its core gateway bridge in to sparrowd — not restarting its launchd job, evicting or spawning", how)

    def test_an_opt_in_that_cannot_be_read_refuses_too(self):
        for stale in (False, True):
            self.host(None)
            ok, how = hc._restart_bridge("gateway-bridge", stale=stale)
            self.assertEqual((ok, self.acts), (False, []), f"stale={stale}")
            self.assertIn("could not be read — not restarting its launchd job, evicting or spawning", how)

    def test_a_probe_that_raises_is_unknown_not_unset(self):
        import sparrow_core_bridge
        with mock.patch.object(sparrow_core_bridge, "core_gate_answer", side_effect=RuntimeError("x")):
            self.assertIsNone(hc._sparrowd_core_opted_in())
            self.host(OSError("left to the real probe"))
            ok, _ = hc._restart_bridge("gateway-bridge")
        self.assertEqual((ok, self.acts), (False, []))

    def test_an_opt_in_set_after_the_plan_stops_the_eviction_and_the_spawn(self):
        for stale in (False, True):
            self.host(False)
            with mock.patch.object(hc, "_sparrowd_core_opted_in", side_effect=[False, True]):
                ok, how = hc._restart_bridge("gateway-bridge", stale=stale)
            self.assertEqual((ok, self.acts), (False, ["plan"]), f"stale={stale}: planned, then nothing done")
            self.assertIn("evicting or spawning", how)
        self.host(False)
        with mock.patch.object(hc, "_sparrowd_core_opted_in", side_effect=[False, None]):
            self.assertFalse(hc._restart_bridge("gateway-bridge", stale=True)[0])
        self.assertEqual(self.acts, ["plan"], "an answer that turns unreadable stops it too")

    def test_an_opt_in_set_during_the_eviction_stops_the_spawn(self):
        self.host(False)
        with mock.patch.object(hc, "_sparrowd_core_opted_in", side_effect=[False, False, True]):
            ok, _ = hc._restart_bridge("gateway-bridge", stale=True)
        self.assertEqual((ok, self.acts), (False, ["plan", "evict"]), "the stale bridge is gone; none is put beside sparrowd")

    def test_the_answer_is_read_before_the_plan_before_the_eviction_and_before_the_spawn(self):
        self.host(False)
        order = []
        for name in ("_bridge_launch_plan", "_evict_own_stale_bridge", "_launch_bridge"):
            real = getattr(hc, name)
            patch = mock.patch.object(hc, name, lambda *a, n=name, r=real: order.append(n) or r(*a))
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.object(hc, "_sparrowd_core_opted_in", lambda: order.append("read") or False):
            self.assertTrue(hc._restart_bridge("gateway-bridge", stale=True)[0])
        self.assertEqual(order, ["read", "_bridge_launch_plan", "read", "_evict_own_stale_bridge", "read", "_launch_bridge"])

    def test_the_gate_is_read_from_the_workspace_when_the_restart_is_decided(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(hc, "WORKSPACE_DIR", Path(d)):
            self.assertIs(hc._sparrowd_core_opted_in(), False)
            (Path(d) / "state" / "sparrowd").mkdir(parents=True)
            (Path(d) / "state" / "sparrowd" / "core.enabled").touch()
            self.assertIs(hc._sparrowd_core_opted_in(), True)

    def test_a_down_row_from_before_the_opt_in_starts_nothing(self):
        """The row says DOWN; the opt-in is read when the restart is decided, not when the row was made."""
        self.host(True)
        said = []
        row = [{"name": "gateway-bridge", "status": "warn", "detail": hc.GATEWAY_DOWN_DETAIL}]
        with contextlib.redirect_stdout(io.StringIO()):
            restarted = hc.fix_down_bridges(row, action="restart", sender=lambda m: said.append(m) or True,
                                            guard=lambda repo: (True, ""), notifier=lambda m: True)
        self.assertEqual((restarted, self.acts), ([], []))
        self.assertIn("could NOT be auto-restarted (this workspace opts its core gateway bridge in to sparrowd", said[0])

    def test_a_workspace_that_is_not_opted_in_restarts_as_before(self):
        self.host(False)
        self.assertEqual(hc._restart_bridge("gateway-bridge"), (True, "spawned directly (supervision conclusively absent)"))
        self.assertEqual(self.acts, ["plan", "spawn"])
        self.host(False)
        self.assertTrue(hc._restart_bridge("gateway-bridge", stale=True)[0])
        self.assertEqual(self.acts, ["plan", "evict", "spawn"])
        self.host(False)
        with contextlib.redirect_stdout(io.StringIO()):
            restarted = hc.fix_down_bridges([{"name": "gateway-bridge", "status": "warn", "detail": hc.GATEWAY_DOWN_DETAIL}],
                                            action="restart", sender=lambda m: True, guard=lambda repo: (True, ""),
                                            notifier=lambda m: True)
        self.assertEqual((restarted, self.acts), (["gateway-bridge"], ["plan", "spawn"]))

    def test_other_bridges_never_ask_about_sparrowd(self):
        self.host(True)
        with mock.patch.object(hc, "_sparrowd_core_opted_in", side_effect=AssertionError("not asked")):
            self.assertTrue(hc._restart_bridge("slack-bridge")[0])
        self.assertEqual(self.acts, ["plan", "spawn"])


class TheLaunchdJobIsNotDrivenRoundSparrowd(unittest.TestCase):
    """This checkout owns the gateway's launchd job: the real helper, a fake launchctl and a fake child kill."""

    JOB = ("supervised", "com.sutando.gateway-bridge")

    def restart(self, answers, *, kickstart_rc=0, verdict=None, name="gateway-bridge", on_verdict=None):
        """Run the helper; `answers` are the opt-in reads in order. Returns (ok, how, calls, reads)."""
        calls, reads, answers = [], [], list(answers)

        def launchctl(argv, **kw):
            calls.append(argv[1:3])
            return mock.Mock(returncode=kickstart_rc)

        def supervision(n):
            if on_verdict:
                on_verdict(answers)
            return verdict or self.JOB

        def opted():
            reads.append(len(calls))
            return answers.pop(0) if len(answers) > 1 else answers[0]
        with mock.patch.object(hc, "_bridge_supervision", supervision), \
                mock.patch.object(hc, "_sparrowd_core_opted_in", opted), \
                mock.patch.object(hc.subprocess, "run", launchctl), \
                mock.patch.object(hc, "_kill_supervised_child", lambda n: calls.append("kill") or True), \
                mock.patch.object(hc, "_bridge_launch_plan", lambda n: calls.append("plan")), \
                mock.patch.object(hc, "_launch_bridge", lambda n, plan: calls.append("spawn")):
            ok, how = hc._restart_bridge(name)
        return ok, how, calls, reads

    def test_an_opt_in_that_cannot_be_read_is_not_kickstarted_or_killed(self):
        ok, how, calls, reads = self.restart([None])
        self.assertEqual((ok, calls, reads), (False, [], [0]), "one read, before anything was done")
        self.assertIn("could not be read — not restarting its launchd job, evicting or spawning", how)

    def test_an_opted_in_core_is_not_kickstarted_or_killed(self):
        ok, how, calls, reads = self.restart([True])
        self.assertEqual((ok, calls, reads), (False, [], [0]))
        self.assertIn("this workspace opts its core gateway bridge in to sparrowd — not restarting its launchd job", how)

    def test_a_workspace_proven_not_opted_in_is_kickstarted_as_before(self):
        ok, how, calls, reads = self.restart([False])
        self.assertEqual((ok, calls, reads), (True, [["kickstart", "-k"]], [0]), "the fake launchctl saw the one call")
        self.assertIn("restarted through launchd supervisor (com.sutando.gateway-bridge, kickstart -k)", how)

    def test_a_refused_kickstart_falls_to_the_child_kill_only_after_another_read(self):
        ok, how, calls, reads = self.restart([False], kickstart_rc=1)
        self.assertEqual((ok, calls, reads), (True, [["kickstart", "-k"], "kill"], [0, 1]))
        for later in (True, None):
            ok, how, calls, reads = self.restart([False, later], kickstart_rc=1)
            self.assertEqual((ok, calls, reads), (False, [["kickstart", "-k"]], [0, 1]), f"then {later}: no kill")

    def test_an_opt_in_set_or_lost_between_the_verdict_and_launchctl_stops_it(self):
        for now in (True, None):
            def flip(answers, now=now):
                answers[:] = [now]
            ok, how, calls, reads = self.restart([False], on_verdict=flip)
            self.assertEqual((ok, calls, reads), (False, [], [0]), f"read after the verdict saw {now}")

    def test_a_job_that_is_not_ours_or_cannot_be_told_refuses_as_before_whatever_the_opt_in(self):
        for verdict, word in ((("unknown", None), "UNKNOWN"), (("foreign", None), "NOT this"), (("mixed", None), "BOTH")):
            for answer in (False, True, None):
                ok, how, calls, reads = self.restart([answer], verdict=verdict)
                self.assertEqual((ok, calls, reads), (False, [], []), f"{verdict} {answer}")
                self.assertIn(word, how)

    def test_another_bridges_job_is_kickstarted_without_asking(self):
        ok, _, calls, reads = self.restart([True], verdict=("supervised", "com.sutando.slack-bridge"), name="slack-bridge")
        self.assertEqual((ok, calls, reads), (True, [["kickstart", "-k"]], []))


class OnlyAProvenAbsenceIsNotOptedIn(unittest.TestCase):
    """The strict answer on real folders: False needs the marker proven absent; the lib's own check
    answers "unset" for every case here but the marker itself."""

    def setUp(self):
        import sparrow_core_bridge
        self.core = sparrow_core_bridge
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "ws"
        self.ws.mkdir()
        self.marker = self.ws.joinpath(*self.core.GATE_PARTS)

    def answer(self):
        return self.core.core_gate_answer(self.ws)

    def closed(self, folder):
        """`folder` with no permission at all for the length of the block; skipped where that cannot hold."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("a folder cannot be closed to its owner here (Windows modes, or running as root)")
        stack = contextlib.ExitStack()
        mode = folder.stat().st_mode
        stack.callback(os.chmod, folder, mode)
        os.chmod(folder, 0)
        return stack

    def test_a_marker_proven_absent_in_a_readable_tree_is_not_opted_in(self):
        self.assertIs(self.answer(), False, "no state folder")
        (self.ws / "state").mkdir()
        self.assertIs(self.answer(), False, "no sparrowd folder")
        self.marker.parent.mkdir()
        self.assertIs(self.answer(), False, "no marker")
        self.assertFalse(self.core.core_gate(self.ws), "and the lib agrees")

    def test_a_marker_that_is_a_regular_file_is_opted_in(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.touch()
        self.assertEqual((self.answer(), self.core.core_gate(self.ws)), (True, True))
        self.marker.unlink()
        target = self.ws / "elsewhere"
        target.touch()
        self.marker.symlink_to(target)
        self.assertEqual((self.answer(), self.core.core_gate(self.ws)), (True, True), "as the lib reads a link to a file")

    def test_a_state_folder_that_cannot_be_read_is_unknown(self):
        self.marker.parent.mkdir(parents=True)
        for present in (False, True):
            if present:
                self.marker.touch()
            with self.closed(self.ws / "state"):
                self.assertIsNone(self.answer(), f"marker present: {present}")
                self.assertFalse(self.core.core_gate(self.ws), "the lib says unset either way")
        with self.closed(self.marker.parent):
            self.assertIsNone(self.answer(), "nor the folder the marker is in")

    def test_a_workspace_that_cannot_be_read_is_unknown(self):
        for made in (False, True):
            if made:
                self.marker.parent.mkdir(parents=True)
                self.marker.touch()
            with self.closed(self.ws):
                self.assertIsNone(self.answer(), f"marker present: {made}")

    def test_a_marker_that_is_not_a_regular_file_is_unknown(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.mkdir()
        self.assertIsNone(self.answer(), "a folder")
        self.marker.rmdir()
        self.marker.symlink_to(self.ws / "nothing-here")
        self.assertIsNone(self.answer(), "a link to nothing")
        self.assertFalse(self.core.core_gate(self.ws), "the lib says unset")

    def test_a_folder_on_the_way_that_is_not_a_folder_is_unknown(self):
        (self.ws / "state").touch()
        self.assertIsNone(self.answer(), "state is a file")
        (self.ws / "state").unlink()
        (self.ws / "state").symlink_to(self.ws / "nothing-here")
        self.assertIsNone(self.answer(), "state is a link to nothing")

    def test_a_workspace_that_is_missing_or_not_a_folder_is_unknown(self):
        self.assertIsNone(self.core.core_gate_answer(self.ws / "no-such-workspace"))
        (self.ws / "a-file").touch()
        self.assertIsNone(self.core.core_gate_answer(self.ws / "a-file"))
        self.assertIsNone(self.core.core_gate_answer("\0"), "a path that is no path")

    def test_an_unknown_answer_from_the_real_folders_stops_the_restart(self):
        self.marker.parent.mkdir(parents=True)
        acts = []
        with self.closed(self.ws / "state"), mock.patch.object(hc, "WORKSPACE_DIR", self.ws), \
                mock.patch.object(hc, "_bridge_supervision", lambda name: ("absent", None)), \
                mock.patch.object(hc, "_bridge_launch_plan", lambda name: acts.append("plan")), \
                mock.patch.object(hc, "_launch_bridge", lambda name, plan: acts.append("spawn")):
            ok, how = hc._restart_bridge("gateway-bridge")
        self.assertEqual((ok, acts), (False, []))
        self.assertIn("could not be read", how)


if __name__ == "__main__":
    unittest.main()
