#!/usr/bin/env python3
"""What a model switch does with an account switch's "continue" left in the input box, on a real tmux server.

Run: python3 tests/tmux-send-line-after-account-switch.test.py
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, REPO, OnTmux  # noqa: E402

sys.path.insert(0, str(REPO / "src"))
import core_limit_hold  # noqa: E402


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class AfterAccountSwitch(OnTmux):
    def switch(self, record):
        """switch-model.sh to haiku on this pane, with `record` as what is kept of the core's continue."""
        state = self.dir / "ws" / "state"
        state.mkdir(parents=True)
        (self.dir / "brain").mkdir()
        self.kept = state / "core-account-continue.json"
        if record is not None:
            self.kept.write_text(json.dumps(record))
        r = subprocess.run(["bash", str(REPO / "skills/model-switch/scripts/switch-model.sh"), "haiku", "--session", self.SEAT,
                            "--target", "core", "--socket", self.sock, "--state-dir", str(state), "--brain",
                            str(self.dir / "brain"), "--accept-timeout", "10"], capture_output=True, text=True, timeout=120)
        self.said = r.stderr
        return r.returncode

    def test_a_model_switch_removes_our_recorded_continue_and_goes_on(self):
        self.pane(draft="continue")
        self.assertEqual(self.switch({"key": "k:1", "at": time.time() - 480, "state": "unknown", "told": True}), 0, self.said)
        self.assertIn("removed the account switch's unsent 'continue'", self.said)
        self.assertEqual(self.got(), "/model haiku\n")
        self.assertTrue(json.loads(self.kept.read_text())["removed"], "once: a later one is not ours")

    def test_a_later_account_switch_does_not_lose_track_of_the_word(self):
        self.pane(draft="continue")
        self.assertEqual(self.switch({"key": "k:1", "at": time.time() - 480, "state": "superseded"}), 0, self.said)
        self.assertEqual(self.got(), "/model haiku\n")

    def test_a_model_switch_refuses_any_other_text_and_a_continue_nobody_recorded(self):
        ours = {"key": "k:1", "at": time.time() - 480, "state": "unknown"}

        def refused(pane, case):
            _, draft, record = case
            pane.pane(draft=draft)
            pane.assertEqual(pane.switch(record), 5, pane.said)
            pane.assertIn(f"prompt carries pending text ({draft})", pane.said)
            pane.assertEqual((pane.box(), pane.got("enters")), (draft, ""))
            pane.assertEqual(pane.kept.exists() and json.loads(pane.kept.read_text()), record or False)
        self.each(refused, (("more than our word", "continue please", ours), ("no record", "continue", None),
                            ("one that was taken", "continue", {**ours, "state": "sent"})))

    def monitor(self, record):
        """The core's own monitor on this pane, until stopped, with the owner's automatic switch on."""
        ws = self.dir / "ws"
        (ws / "state").mkdir(parents=True, exist_ok=True)
        (ws / ".claude-sutando").mkdir(exist_ok=True)
        kept = {"core-account-continue.json": record, "gateway-status.json": {"connected": True, "ts": time.time(), "last_ok_ts": time.time()}}
        for name, value in kept.items():
            (ws / "state" / name).write_text(json.dumps(value))
        (ws / "state" / "core-model").write_text("claude-fable-5-2\n")
        self.kept = ws / "state" / "core-account-continue.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SUTANDO_", "CLAUDE", "MODEL_SWITCH_"))}
        env.update(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws), SUTANDO_CORE_RUNTIME="claude")
        (ws / ".env").write_text("MODEL_SWITCH_AUTO_ON_LIMIT=on\n")
        self.log = open(self.dir / "monitor.log", "w+")
        self.addCleanup(self.log.close)
        proc = subprocess.Popen([sys.executable, str(REPO / "src/core-input-watch.py"), "--socket", self.sock, "--session", self.SEAT,
                                 "--out", str(ws / "state/core-supervisor.json"), "--interval", "0.3", "--no-chat-escalation",
                                 "--quota-card-script", ""], env=env, stdout=self.log, stderr=self.log)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

    def test_a_session_at_its_limit_with_our_continue_left_is_switched_without_a_tap(self):
        def goes_on(pane, screen):
            pane.pane(draft="continue", **screen)
            pane.monitor({"key": "k:1", "at": time.time() - 480, "state": "unknown", "told": True})
            # One switch that could not read the screen is tried again after RETRY_S, half a minute.
            pane.until(lambda: pane.got().count("\n") >= 3, within=100)
            pane.assertEqual(pane.got(), "/model\n/model claude-opus-5-5\ncontinue\n",
                             "the menu is read and closed, the free model set, and the refused turn goes on")
            pane.assertEqual(pane.got("answered"), "", "nothing is chosen in a menu")
            pane.assertTrue(json.loads(pane.kept.read_text())["removed"])
        self.each(goes_on, ({"limit": "own"}, {"limit": "Fable"}, {"limit": "Fable", "menu": True}))

    def switched(self):
        """The core's folder, launched on one account and signed in to another eight minutes ago, as recorded; the switch's key."""
        folder = self.dir / "ws" / ".claude-sutando"
        folder.mkdir(parents=True, exist_ok=True)

        def sign_in(who):
            (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {
                "accountUuid": f"uuid-{who}", "emailAddress": f"{who}@example.test", "organizationUuid": f"org-{who}"}}))
            return core_limit_hold.account_fingerprint(str(folder))
        launched = sign_in("a")
        core_limit_hold.observe_switch(self.dir / "ws", str(folder), launched, time.time() - 500)
        sign_in("b")
        return core_limit_hold.observe_switch(self.dir / "ws", str(folder), launched, time.time() - 480)["key"]

    def test_at_a_limit_for_all_models_our_continue_goes_out_again_for_a_recorded_switch_and_no_model_is_switched(self):
        def goes_on(pane, recorded):
            pane.pane(draft="continue", limit="usage")
            key = pane.switched() if recorded else "k:1"
            pane.monitor({"key": key, "at": time.time() - 480, "state": "unknown"})
            pane.until(lambda: json.loads(pane.kept.read_text()).get("removed" if not recorded else "again"))
            if recorded:
                pane.until(lambda: pane.got())
            time.sleep(4)
            pane.assertEqual(pane.got(), "continue\n" if recorded else "", "no /model either way")
            if not recorded:            # nobody's account changed: the limit stands, read as on any other session
                pane.assertEqual((pane.box(), json.loads((pane.dir / "ws/state/core-supervisor.json").read_text())["state"]),
                                 ("", "blocked-human"))
        self.each(goes_on, (True, False))

    def test_a_session_at_its_limit_with_another_draft_is_left_alone(self):
        self.pane(draft="continue the report", limit="Fable")
        self.monitor({"key": "k:1", "at": time.time() - 480, "state": "unknown"})
        self.until((self.dir / "ws/state/core-supervisor.json").exists)
        time.sleep(3)
        self.assertEqual((self.got("enters"), self.box()), ("", "continue the report"))


if __name__ == "__main__":
    unittest.main()
