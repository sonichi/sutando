"""The Hatch hook restarts a stopped Sparrow itself, within a minute, instead of only waking the
agent to do it: `ag2-sparrow-hatch sparrow --restart-if-down` and the hook's check cadence. Uses
test_hatch_adapter's harness. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_hook_restart.py
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hatch_adapter as ha  # noqa: E402
from ag2_sparrow.adapters.hatch import cli as hatch_cli  # noqa: E402


class HookRestart(ha.Base):
    """The hook script, run as HookScript runs it."""

    def setUp(self):
        super().setUp()
        self.hook_setup()

    hook_setup = ha.HookScript.hook_setup
    sparrow_status = ha.HookScript.sparrow_status
    run_script = ha.HookScript.run_script
    events_list = ha.HookScript.events_list
    payload = ha.HookScript.payload
    reset = ha.HookScript.reset

    def restart_stub(self):
        """REPLY_COMMAND as install writes it (an absolute path); records each keepalive run."""
        calls = self.home / "restart-calls"
        stub = self.home / "installed" / "ag2-sparrow-hatch"
        stub.parent.mkdir(exist_ok=True)
        ha.executable(stub, f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{calls}"\n')
        self.config.write_text(self.config.read_text() + f"REPLY_COMMAND={stub}\n")
        return calls

    def restart_calls(self, calls, want=1):
        """The stub's complete lines (each ends in a newline), once `want` are there or 10 s pass."""
        def complete():
            return calls.read_text().split("\n")[:-1] if calls.exists() else []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(complete()) < want:
            time.sleep(0.05)
        return complete()

    def test_a_stopped_sparrow_is_restarted_between_heartbeats_not_left_for_the_wake(self):
        # Muse, 2026-12-19: the listener stopped and messages waited ~13 min for the 15-minute
        # keepawake, as the check ran only on a heartbeat and then only asked the agent to restart it.
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        now_ms = int(time.time() * 1000)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": now_ms}))
        r = self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.restart_calls(calls), ["keepalive keepawake"])
        events = self.events_list()
        self.assertIn("restarted", events)
        self.assertEqual(events[-1], "SILENT")
        self.assertFalse(self.wake_out.exists())

    def test_a_heartbeat_after_a_started_restart_wakes_plain(self):
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": 1}))
        r = self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.restart_calls(calls), ["keepalive keepawake"])
        p = self.payload()
        self.assertNotIn("sparrow_down", p)
        self.assertIn("Do nothing", p["worker_note"])

    def test_the_check_between_heartbeats_runs_once_a_minute(self):
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        now_ms = int(time.time() * 1000)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": now_ms}))
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(self.restart_calls(calls), ["keepalive keepawake"])
        self.reset()
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertNotIn("restarted", self.events_list())
        self.assertEqual(self.restart_calls(calls, want=2), ["keepalive keepawake"])

    def test_no_restart_through_a_command_name_on_path(self):
        # The tests' PATH holds an ag2-sparrow-hatch stub; only install's absolute path is run.
        self.sparrow_status(age_s=600)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": 1}))
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertIn("sparrow_down", self.payload())
        self.assertNotIn("restarted", self.events_list())


class SparrowRestartCommand(ha.Base):
    """`ag2-sparrow-hatch sparrow --restart-if-down` and start_hook_restart, run as Cli runs them."""

    cli = ha.Cli.cli
    state = ha.Cli.state
    sparrow_status = ha.Cli.sparrow_status

    def test_start_hook_restart(self):
        state = self.home / "restart-state"
        started = []

        class Proc:
            pid = 4242

        def popen(argv, **kw):
            started.append((argv, kw))
            return Proc()

        cmd = str(self.reply_stub)
        ok, how = hatch_cli.start_hook_restart(state, cmd, now=1000.0, popen=popen)
        self.assertTrue(ok, how)
        argv, kw = started[0]
        self.assertEqual(argv[-3:], [cmd, "keepalive", "keepawake"])
        self.assertTrue(kw["start_new_session"])
        self.assertIn("pid 4242", how)
        self.assertEqual(hatch_cli.hook_restart_stamp(state).read_text().strip(), "1000")
        # Not again inside the window, then again after it.
        ok, how = hatch_cli.start_hook_restart(state, cmd, now=1000.0 + hatch_cli.HOOK_RESTART_RETRY_S - 1,
                                               popen=popen)
        self.assertFalse(ok)
        self.assertIn("not started again yet", how)
        ok, _ = hatch_cli.start_hook_restart(state, cmd, now=1000.0 + hatch_cli.HOOK_RESTART_RETRY_S,
                                             popen=popen)
        self.assertTrue(ok)
        self.assertEqual(len(started), 2)
        # A named instance keeps its own stamp, and its command's own words.
        ok, _ = hatch_cli.start_hook_restart(state, f"{cmd} --instance blue", "blue", now=1000.0,
                                             popen=popen)
        self.assertTrue(ok)
        self.assertEqual(started[-1][0][-5:], [cmd, "--instance", "blue", "keepalive", "keepawake"])
        self.assertTrue(hatch_cli.hook_restart_stamp(state, "blue").is_file())

    def test_start_hook_restart_refuses_what_it_cannot_run(self):
        state = self.home / "restart-state"

        def popen(argv, **kw):
            raise AssertionError("nothing may be started")

        for command, why in (("", "no restart command"), ("'", "no restart command"),
                             (hatch_cli.REPLY_COMMAND, "not an absolute path"),
                             (str(self.home / "missing"), "not an absolute path")):
            ok, how = hatch_cli.start_hook_restart(state, command, now=1.0, popen=popen)
            self.assertFalse(ok, command)
            self.assertIn(why, how)

        def broken(argv, **kw):
            raise OSError("exec format error")

        ok, how = hatch_cli.start_hook_restart(state, str(self.reply_stub), now=1.0, popen=broken)
        self.assertFalse(ok)
        self.assertIn("could not be started", how)

    def test_sparrow_subcommand_restarts_a_down_sparrow_on_request(self):
        calls = self.home / "calls"
        stub = self.home / "installed" / "ag2-sparrow-hatch"
        stub.parent.mkdir()
        ha.executable(stub, f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{calls}"\n')
        r = self.cli("sparrow", "--restart-if-down", str(stub))
        self.assertEqual(r.returncode, hatch_cli.SPARROW_RESTARTING, r.stdout)
        self.assertIn("restart started:", r.stdout)
        # The detached stub may have opened the file but not written its line yet: wait for the line.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (calls.exists() and calls.read_text().endswith("\n")):
            time.sleep(0.05)
        self.assertEqual(calls.read_text().split("\n")[0], "keepalive keepawake")
        r = self.cli("sparrow", "--restart-if-down", str(stub))
        self.assertEqual(r.returncode, hatch_cli.SPARROW_DOWN, r.stdout)
        self.assertIn("not started again yet", r.stdout)
        self.sparrow_status()
        r = self.cli("sparrow", "--restart-if-down", str(stub))
        self.assertEqual(r.returncode, hatch_cli.SPARROW_OK, r.stdout)


if __name__ == "__main__":
    unittest.main()
