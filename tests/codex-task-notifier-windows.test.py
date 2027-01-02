#!/usr/bin/env python3
"""On Windows the Codex notifier asks again before every key and presses Enter at most once."""
import json
import subprocess
import time
import unittest

from _helpers.windows_delivery import Delivery, DeliverySuite, SEAT, TASK, TMUX, process_incarnation, runtime_observation
from delivery import codex_pickup, codex_recovery


@unittest.skipUnless(TMUX, "tmux not installed")
class Codex(Delivery, unittest.TestCase):
    runtime = "codex"

    def test_worker_does_not_replay_after_the_dialog_is_answered(self):
        self.start("question")
        writer = self.top / "writer.py"
        writer.write_text("")
        inbox = self.ws / "deliveries/w"
        inbox.mkdir(parents=True)
        self.env.update(SUTANDO_INSTANCE_ID="w", SUTANDO_POOL_DELIVERY_SCRIPT=str(writer), SUTANDO_TASKS_DIR=str(inbox))
        core = self.marker
        self.marker = codex_pickup.inflight_dir(self.ws, "w") / TASK
        self.check_dialog_restart()
        self.assertFalse(core.exists())
        self.assertNotIn(core.parent, self.marker.parents)
        self.assertNotEqual(self.marker.parent, codex_pickup.inflight_dir(self.ws, "other"))
        (self.ws / "results" / TASK).write_text("done")
        self.deliver()
        self.assertFalse(self.marker.exists())

    def test_a_staged_line_with_somebodys_text_below_it_gets_no_enter(self):
        self.start("below")
        self.tmux("resize-window", "-x", "300")      # the whole line in one row
        self.wait_ready()
        (self.top / "refuse").write_text("75")
        self.deliver()
        (self.top / "refuse").unlink()
        self.tmux("send-keys", "-l", "~")
        time.sleep(.3)
        self.assertIn("and mine", self.tmux("capture-pane", "-p"))
        self.deliver()
        self.assertNotIn(b"\r", self.got(), self.said)

    def test_a_staged_line_over_codexs_closing_rule_goes_out(self):
        self.start("rule")
        self.test_refused_enter_resumes_only_the_staged_prompt(started=True)

    def test_a_staged_line_goes_out_in_a_window_of_another_width(self):
        self.start("rule")
        (self.top / "refuse").write_text("75")
        self.deliver()
        (self.top / "refuse").unlink()
        typed = self.got()
        self.tmux("resize-window", "-x", "150")
        self.tmux("send-keys", "-l", "~")        # drawn anew at the new width
        self.tmux("send-keys", "BSpace")
        time.sleep(.3)
        self.deliver()
        self.assertEqual(self.got(), typed + b"~\x7f\r", self.said)

    def test_sender_exit_two_withholds_enter(self):
        self.start(tracked=True)
        (self.top / "refuse").write_text("2")
        self.deliver()
        self.assertIn("Enter withheld", self.said)
        self.assertNotIn("not known whether", self.said)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(b"\r", self.got())
        (self.top / "refuse").write_text("125")
        self.deliver()
        self.assertIn("socket recovery", self.said)
        self.assertTrue(self.marker.exists())
        self.assertNotIn(b"\r", self.got())

    def recovery(self, mode):
        self.start(mode)
        pid = self.tmux("display-message", "-p", "#{pane_pid}").strip()
        incarnation = process_incarnation.incarnation(pid)
        now = time.time()
        runtime_observation.write(dict(schema=1, seat="core", observer="codex-observer", observer_version="test",
            observer_id="test", observer_started_at=now-1, session=SEAT, claude_session_id=None,
            heartbeat_at=now, changed_at=now, seq=1, condition_since=now, last_success_at=None,
            phase="failed", motion="idle", condition="abnormal", reason="api-error", core_incarnation=incarnation,
            failed_task=dict(turn_id="turn", prompt_sha256="a"*64, core_incarnation=incarnation,
                             accepted_at=now, completed_at=now, error_kind="server-overloaded")), self.ws)
        target = f"={SEAT}:0." + self.tmux("display-message", "-p", "#{pane_id}").strip()
        pickup = self.top / "repo/src/delivery/codex_pickup.py"
        return [self.env["SUTANDO_PY"], str(pickup), "recover", str(self.ws), SEAT, incarnation, self.sock, target]

    def test_a_stopped_recovery_takes_its_prompt_back(self):
        args = self.recovery("normal")
        self.env["SUTANDO_NOTIFIER_STOP_FILE"] = str(self.top / "stop-file")
        (self.top / "stop").write_text("asked")
        subprocess.run(args, env=self.env, text=True, capture_output=True, timeout=20, start_new_session=True)
        typed = codex_recovery.BOOTSTRAP_PROMPT.encode()
        end = time.monotonic() + 15
        while self.got() != typed + b"\x7f" * len(typed):
            self.assertLess(time.monotonic(), end, self.got())
            time.sleep(.05)

    def test_recovery_uses_guarded_enter_once(self):
        args = self.recovery("hang")
        first = subprocess.run(args, env=self.env, text=True, capture_output=True, timeout=20)
        self.assertIn("not known whether it arrived", first.stderr)
        self.assertEqual(first.returncode, 2)
        self.assertEqual(subprocess.run(args, env=self.env, timeout=10).returncode, 1)
        self.assertEqual(self.got(), codex_recovery.BOOTSTRAP_PROMPT.encode() + b"\r")
        self.assertEqual(len(self.calls()), 2)
        for call in self.calls():
            self.assertIn("--look-again", call)
            self.assertIn("--fence-keys", call)

    def test_tracked_delivery_keeps_the_fence(self):
        self.start(tracked=True)
        self.assertEqual(self.deliver(), 0, self.said)
        self.assertTrue(self.marker.exists(), self.said)
        self.assert_guarded()
        self.assertEqual(json.loads((self.ws / "state/codex-pickup.json").read_text())["counts"]["submitted"], 1)


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(Codex))


if __name__ == "__main__":
    unittest.main()
