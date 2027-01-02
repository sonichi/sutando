#!/usr/bin/env python3
"""The owner's press on the core's model or runtime card is acted on by the task watcher, whatever the core is
doing: the pressed card says "Switching" at once, the switch is started once, and a core that reads the same
press later repeats its answer and starts nothing. A press on an older card goes through the newest one when
that offers the same choice, else it is told so in one line.

The Action call, the core's row and the process launch are the card suites' fakes; no network, no tmux.
Run: python3 tests/switch-card-press-at-once.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_suite", ROOT / "tests" / f"{name}.test.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


model, runtime = load("model-card"), load("runtime-card")
import card_tap_outcome, switch_card_intercept as sci, task_envelope  # noqa: E401,E402


class Press:
    """Mixed into a card suite: one press, run by the watcher's intercept or by the core itself."""

    def press_setup(self):
        (self.ws / "results").mkdir()
        (self.ws / "tasks").mkdir()
        task_envelope.load_or_create_key(self.ws)

    def press(self, suite, label, card_id, event="$card1", name="task-press"):
        text = suite.task(label, reply_to_event=event, card_click=json.dumps({"card_id": card_id, "action": label}))
        path = self.ws / "tasks" / f"{name}.txt"
        path.write_text(task_envelope.stamp_text(text.replace("task-1", name), self.ws))
        return path

    def handler(self, argv, env=None):
        """The card script as its own process would run it, on the suite's fakes."""
        out = io.StringIO()
        with mock.patch.dict(os.environ, {k: v for k, v in (env or {}).items() if k == card_tap_outcome.CLAIM_ENV}), \
                contextlib.redirect_stdout(out):
            rc = self.main(argv[2:])
        return subprocess.CompletedProcess(argv, rc, stdout=out.getvalue(), stderr="")

    def watcher(self, path):
        return sci.intercept(path, self.ws, self.ws / "results", ROOT, log=lambda m: None,
                             run=lambda argv, **kw: self.handler(argv, kw.get("env")))

    def core(self, script, path):
        done = self.handler([sys.executable, script, "--workspace", str(self.ws), "reply", "--task-file", str(path)])
        return json.loads(done.stdout)

    def said(self, path):
        got = self.ws / "results" / path.name
        return got.read_text().strip() if got.exists() else ""


class ModelPress(Press, model.Base):
    def setUp(self):
        super().setUp()
        self.press_setup()
        self.using("opus")
        self.run_(["post", "--room", model.DM])

    def main(self, argv):
        return model.mc.main(argv, core=model.CORE, popen=self.launch, execute=self.fake.execute,
                             sleep=lambda s: None, once=card_tap_outcome.run_once)

    def test_the_card_says_switching_at_once_and_the_switch_starts_once(self):
        path = self.press(model, "Switch the core to Fable", model.mc.CARD_ID)
        self.assertEqual(self.watcher(path), sci.ANSWERED)
        (event, words), = self.fake.edits()
        self.assertEqual((event, "Switching the core to Fable; it takes effect after this turn" in words), ("$card1", True))
        self.assertEqual(self.said(path), "[no-send]")
        self.assertEqual(len(self.launch.calls), 1)
        self.assertEqual(self.watcher(path), sci.ANSWERED)
        self.assertEqual(self.core("model_card.py", path), {"status": "say", "say": "[no-send]"})
        self.assertEqual(len(self.launch.calls), 1, "never a second switch for one press")

    def test_a_press_on_an_older_card_goes_through_the_newest_one(self):
        self.run_(["post", "--room", model.DM])
        path = self.press(model, "Switch the core to Fable", model.mc.CARD_ID)
        self.assertEqual(self.watcher(path), sci.ANSWERED)
        self.assertEqual(len(self.launch.calls), 1)

    def test_a_choice_the_newest_card_no_longer_has_is_told_so_in_one_line(self):
        kept = [c for c in model.mc.choices() if c[0] != "fable"]
        with mock.patch.object(model.mc, "choices", lambda: kept):
            self.run_(["post", "--room", model.DM])
            path = self.press(model, "Switch the core to Fable", model.mc.CARD_ID)
            self.assertEqual(self.watcher(path), sci.ANSWERED)
        self.assertEqual(self.said(path), model.ac.STALE_CLICK)
        self.assertEqual(self.launch.calls, [])

    def test_a_press_a_newer_one_overtook_says_nothing(self):
        self.assertEqual(card_tap_outcome.answer_of('{"status": "superseded", "why": "a newer switch was accepted"}'),
                         "[no-send]")


class RuntimePress(Press, runtime.Base):
    def setUp(self):
        super().setUp()
        self.press_setup()
        self.claude_json = {"loggedIn": True}
        self.post()

    def main(self, argv):
        return runtime.rtc.main(argv, core=runtime.CORE, popen=self.launch, run=self.claude_run,
                                codex_read=self.codex_read, execute=self.fake.execute, restart=self.restart,
                                sleep=self.clock.sleep, clock=self.clock, once=card_tap_outcome.run_once)

    def test_the_card_says_switching_at_once_and_the_restart_waits_for_the_turn(self):
        path = self.press(runtime, "Switch the core to Claude Code", runtime.rtc.CARD_ID)
        self.assertEqual(self.watcher(path), sci.ANSWERED)
        edit = [c[1] for c in self.fake.calls if c[0] == "room.message.edit"]
        self.assertEqual([e["event_id"] for e in edit], ["$card1"])
        self.assertIn("It restarts once this turn has finished", edit[0]["body"])
        self.assertEqual(self.said(path), "[no-send]")
        self.assertEqual(len(self.launch.calls), 1)
        self.assertEqual(self.core("runtime_card.py", path)["say"], "[no-send]")
        self.assertEqual(len(self.launch.calls), 1, "never a second restart for one press")


del model.Base, runtime.Base
if __name__ == "__main__":
    unittest.main()
