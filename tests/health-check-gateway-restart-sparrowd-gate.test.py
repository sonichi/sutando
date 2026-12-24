#!/usr/bin/env python3
"""health-check starts no gateway bridge of its own beside a core that sparrowd is opted in to run.

The restart helper decides from the launchd job and wrapper only. With the opt-in set and sparrowd
started outside launchd, that reads as "no supervisor", and the helper would evict and spawn a bare
bridge beside sparrowd's core. The helper now reads the opt-in at the moment it would spawn, and an
answer it cannot read refuses too. A workspace that is not opted in restarts as before.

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
            self.assertIn("this workspace opts its core gateway bridge in to sparrowd — not evicting or spawning", how)

    def test_an_opt_in_that_cannot_be_read_refuses_too(self):
        for stale in (False, True):
            self.host(None)
            ok, how = hc._restart_bridge("gateway-bridge", stale=stale)
            self.assertEqual((ok, self.acts), (False, []), f"stale={stale}")
            self.assertIn("could not be read — not evicting or spawning", how)

    def test_a_probe_that_raises_or_a_gate_check_that_cannot_run_is_unknown_not_unset(self):
        import sparrow_core_bridge
        with mock.patch.object(sparrow_core_bridge, "core_gate_answer", side_effect=RuntimeError("x")):
            self.assertIsNone(hc._sparrowd_core_opted_in())
        real = sparrow_core_bridge.core_gate_answer

        def no_bash(*a, **k):
            raise OSError("no bash")
        with mock.patch.object(sparrow_core_bridge, "core_gate_answer", lambda ws: real(ws, run=no_bash)):
            self.assertIsNone(hc._sparrowd_core_opted_in())
            self.host(OSError("left to the real probe"))
            ok, _ = hc._restart_bridge("gateway-bridge")
        self.assertEqual((ok, self.acts), (False, []))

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

    def test_a_launchd_job_of_this_checkout_is_still_driven_through_launchd(self):
        self.host(True, verdict=("supervised", "com.sutando.gateway-bridge"))
        with mock.patch.object(hc.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            ok, how = hc._restart_bridge("gateway-bridge")
        self.assertEqual((ok, self.acts, run.call_args[0][0][1:3]), (True, [], ["kickstart", "-k"]))
        self.assertIn("restarted through launchd supervisor", how)


if __name__ == "__main__":
    unittest.main()
