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


from ag2_sparrow.adapters.hatch import keepalive  # noqa: E402


def keepalive_task(directory: Path) -> None:
    """The scheduled keepawake task install writes: the keepalive is on."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / keepalive.task_file()).write_text(keepalive.TASK_MARKER + "\n", encoding="utf-8")


def installed_stub(home: Path, calls: Path, folder: str = "installed") -> Path:
    """REPLY_COMMAND as install writes it (an absolute path); records each keepalive run."""
    stub = home / folder / "ag2-sparrow-hatch"
    stub.parent.mkdir(exist_ok=True)
    ha.executable(stub, f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{calls}"\n')
    return stub


def complete_lines(calls: Path, want: int = 1) -> list:
    """The stub's complete lines (each ends in a newline), once `want` are there or 10 s pass."""
    def complete():
        return calls.read_text().split("\n")[:-1] if calls.exists() else []
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(complete()) < want:
        time.sleep(0.05)
    return complete()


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

    def restart_stub(self, folder="installed", keepalive_on=True):
        calls = self.home / "restart-calls"
        stub = installed_stub(self.home, calls, folder)
        cron = self.home / "cron"
        self.config.write_text(self.config.read_text() + f"REPLY_COMMAND='{stub}'\nCRON_DIR={cron}\n")
        if keepalive_on:
            keepalive_task(cron)
        return calls

    def quiet(self):
        """No heartbeat due: the last wake was just now."""
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": int(time.time() * 1000)}))

    def test_a_stopped_sparrow_is_restarted_between_heartbeats_not_left_for_the_wake(self):
        # Muse, 2026-12-19: the listener stopped and messages waited ~13 min for the 15-minute
        # keepawake, as the check ran only on a heartbeat and then only asked the agent to restart it.
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        self.quiet()
        r = self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(complete_lines(calls), ["keepalive keepawake"])
        events = self.events_list()
        self.assertIn("restarted", events)
        self.assertEqual(events[-1], "SILENT")
        self.assertFalse(self.wake_out.exists())

    def test_an_install_path_with_spaces_is_run_as_one_command(self):
        calls = self.restart_stub(folder="Application Support")
        self.sparrow_status(age_s=600)
        self.quiet()
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(complete_lines(calls), ["keepalive keepawake"])

    def test_a_heartbeat_while_sparrow_stays_down_says_so_even_after_a_restart_was_started(self):
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": 1}))
        r = self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(complete_lines(calls), ["keepalive keepawake"])
        self.assertIn("restarted", self.events_list())
        p = self.payload()
        self.assertIn("Sparrow is not running", p["sparrow_down"])
        self.assertIn("restart started:", p["sparrow_down"])

    def test_the_check_between_heartbeats_runs_once_a_minute(self):
        calls = self.restart_stub()
        self.sparrow_status(age_s=600)
        self.quiet()
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertEqual(complete_lines(calls), ["keepalive keepawake"])
        self.reset()
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertNotIn("restarted", self.events_list())
        self.assertEqual(complete_lines(calls, want=2), ["keepalive keepawake"])

    def test_no_restart_while_the_keepalive_is_off(self):
        # uninstall --keepalive (or a pinned install's marker gone) keeps Sparrow down.
        calls = self.restart_stub(keepalive_on=False)
        self.sparrow_status(age_s=600)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": 1}))
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertNotIn("restarted", self.events_list())
        self.assertIn("kept", self.events_list())
        p = self.payload()
        self.assertIn("keepalive is off", p["sparrow_down"])
        # Kept down on purpose: the worker is not told to restart it.
        self.assertNotIn("keepalive keepawake", p["sparrow_down"])
        self.assertIn("do not restart it", p["worker_note"])
        self.assertFalse(calls.exists())

    def test_no_restart_without_install_s_command(self):
        # The tests' PATH holds an ag2-sparrow-hatch stub; only install's recorded path is run.
        self.sparrow_status(age_s=600)
        self.state.write_text(json.dumps({"seen_ids": [], "last_wake_ms": 1}))
        self.run_script(ACTIVITY_FILE=str(self.home / "absent"))
        self.assertIn("sparrow_down", self.payload())
        self.assertNotIn("restarted", self.events_list())

    def test_a_named_install_s_hook_names_its_instance(self):
        with ha.mock.patch.dict(hatch_cli._INSTANCE, {"name": "blue"}):
            script = hatch_cli.hook_script()
        self.assertIn('HATCH_INSTANCE="blue"', script)
        self.assertIn('--restart-if-down ${HATCH_INSTANCE:+--instance "$HATCH_INSTANCE"}', script)


class SparrowRestartCommand(ha.Base):
    """`ag2-sparrow-hatch sparrow --restart-if-down` and start_hook_restart, run as Cli runs them."""

    cli = ha.Cli.cli
    state = ha.Cli.state
    sparrow_status = ha.Cli.sparrow_status

    def setUp(self):
        super().setUp()
        self.calls = self.home / "calls"
        self.stub = installed_stub(self.home, self.calls, "Application Support")
        self.cron = self.home / "cron"
        keepalive_task(self.cron)
        self.cfg = {"REPLY_COMMAND": str(self.stub), "CRON_DIR": str(self.cron)}
        self.started = []

    def popen(self, argv, **kw):
        self.started.append((argv, kw))

        class Proc:
            pid = 4242
        return Proc()

    def start(self, now, cfg=None, gateway=None):
        return hatch_cli.start_hook_restart(self.home / "restart-state", cfg or self.cfg, gateway, now=now,
                                            popen=self.popen)

    def test_it_runs_install_s_command_as_one_argument_detached(self):
        ok, how = self.start(1000.0)
        self.assertTrue(ok, how)
        argv, kw = self.started[0]
        self.assertEqual(argv[-3:], [str(self.stub), "keepalive", "keepawake"])
        self.assertTrue(kw["start_new_session"])
        self.assertIn("pid 4242", how)
        self.assertEqual(hatch_cli.hook_restart_stamp(self.home / "restart-state").read_text().split(), ["1000", "1"])

    def test_a_named_install_restarts_its_own_instance(self):
        with ha.mock.patch.dict(hatch_cli._INSTANCE, {"name": "blue"}):
            keepalive_task(self.cron)  # the named install's own keepawake task
            ok, _ = self.start(1000.0, gateway="blue")
        self.assertTrue(ok)
        self.assertEqual(self.started[-1][0][-5:], [str(self.stub), "--instance", "blue", "keepalive", "keepawake"])
        self.assertTrue(hatch_cli.hook_restart_stamp(self.home / "restart-state", "blue").is_file())

    def test_it_backs_off_while_sparrow_stays_down(self):
        wait = hatch_cli.HOOK_RESTART_RETRY_S
        self.assertLess(wait, 60, "under the hook's 60 s check, so the two do not race")
        self.assertTrue(self.start(1000.0)[0])
        ok, how = self.start(1000.0 + wait - 1)
        self.assertFalse(ok)
        self.assertIn("not started again yet", how)
        self.assertTrue(self.start(1000.0 + wait)[0])
        self.assertFalse(self.start(1000.0 + wait + 2 * wait - 1)[0])
        self.assertTrue(self.start(1000.0 + wait + 2 * wait)[0])
        self.assertEqual(len(self.started), 3)
        self.assertEqual([hatch_cli.hook_restart_wait_s(n) for n in (1, 2, 3)], [wait, 2 * wait, 4 * wait])
        self.assertEqual(hatch_cli.hook_restart_wait_s(30), hatch_cli.HOOK_RESTART_MAX_S)

    def test_it_refuses_what_it_should_not_run(self):
        off = {"REPLY_COMMAND": str(self.stub), "CRON_DIR": str(self.home / "no-cron")}
        for cfg, why in ((off, "keepalive is off"),
                         ({**self.cfg, "REPLY_COMMAND": ""}, "not an absolute path"),
                         ({**self.cfg, "REPLY_COMMAND": hatch_cli.REPLY_COMMAND}, "not an absolute path"),
                         ({**self.cfg, "REPLY_COMMAND": str(self.home / "missing")}, "not an absolute path")):
            ok, how = self.start(1.0, cfg)
            self.assertFalse(ok, cfg)
            self.assertIn(why, how)
        self.assertEqual(self.started, [])

        def broken(argv, **kw):
            raise OSError("exec format error")

        ok, how = hatch_cli.start_hook_restart(self.home / "restart-state", self.cfg, now=1.0, popen=broken)
        self.assertFalse(ok)
        self.assertIn("could not be started", how)

    def test_no_restart_while_the_keepalive_s_switch_lock_is_held(self):
        held = keepalive._take_switch(0)
        self.assertIsNotNone(held)
        try:
            ok, how = self.start(1.0)
        finally:
            ha.os.close(held)
        self.assertFalse(ok)
        self.assertIn("switch lock is held", how)
        self.assertEqual(self.started, [])
        self.assertTrue(self.start(1.0)[0])

    def test_a_pinned_install_follows_its_enabled_marker(self):
        pinned = {**self.cfg, "KEEPAWAKE_WHEEL": "/w.whl", "KEEPAWAKE_WHEEL_SHA256": "ab"}
        marker = keepalive.enabled_path()
        marker.unlink(missing_ok=True)
        self.assertFalse(self.start(1.0, pinned)[0])
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("")
        self.assertTrue(self.start(1.0, pinned)[0])

    def test_its_log_is_trimmed(self):
        state = self.home / "restart-state"
        state.mkdir()
        log = state / "hatch-hook-restart.log"
        log.write_bytes(b"x" * (3 * hatch_cli.HOOK_RESTART_LOG_KEEP))
        self.assertTrue(self.start(1.0)[0])
        self.assertEqual(log.stat().st_size, hatch_cli.HOOK_RESTART_LOG_KEEP)

    def test_sparrow_subcommand_restarts_a_down_sparrow_and_resets_once_it_is_up(self):
        # The config the CLI reads under its own environment (HOME is the test's home there).
        with ha.mock.patch.dict(ha.os.environ, ha.py_env(self.home), clear=True):
            config_file = hatch_cli.config_path()
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text(f"REPLY_COMMAND='{self.stub}'\nCRON_DIR={self.cron}\n")
        r = self.cli("sparrow", "--restart-if-down")
        self.assertEqual(r.returncode, hatch_cli.SPARROW_RESTARTING, r.stdout)
        self.assertIn("restart started:", r.stdout)
        self.assertEqual(complete_lines(self.calls), ["keepalive keepawake"])
        r = self.cli("sparrow", "--restart-if-down")
        self.assertEqual(r.returncode, hatch_cli.SPARROW_DOWN, r.stdout)
        self.assertIn("not started again yet", r.stdout)
        self.sparrow_status()
        r = self.cli("sparrow", "--restart-if-down")
        self.assertEqual(r.returncode, hatch_cli.SPARROW_OK, r.stdout)
        self.assertFalse(hatch_cli.hook_restart_stamp(self.state).exists())

    def test_sparrow_subcommand_says_kept_down_with_the_keepalive_off(self):
        with ha.mock.patch.dict(ha.os.environ, ha.py_env(self.home), clear=True):
            config_file = hatch_cli.config_path()
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text(f"REPLY_COMMAND='{self.stub}'\nCRON_DIR={self.home / 'no-cron'}\n")
        r = self.cli("sparrow", "--restart-if-down")
        self.assertEqual(r.returncode, hatch_cli.SPARROW_KEPT_DOWN, r.stdout)
        self.assertIn("kept down", r.stdout)
        self.assertNotIn("keepalive keepawake", r.stdout)
        # Without --restart-if-down (a person running the check) it reads as before.
        r = self.cli("sparrow")
        self.assertEqual(r.returncode, hatch_cli.SPARROW_DOWN, r.stdout)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
