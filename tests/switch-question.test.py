#!/usr/bin/env python3
"""Claude Code's "Switch model?" question on a screen, as skills/model-switch/scripts/switch_question.py reads it.

Run: python3 tests/switch-question.test.py
"""
import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("switch_question", REPO / "skills/model-switch/scripts/switch_question.py")
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

AT = "%1 42 2 6 0"
# As Claude Code 2.1.353 drew it.
ASKS = ("❯ /model haiku\n▔▔▔▔▔▔\n  Switch model?\n  Your next response will be slower and use more tokens\n\n"
        "  This conversation is cached for the current model. Switching to Haiku 5.5 means the full history gets re-read.\n\n"
        "  ❯ 1. Yes, switch to Haiku 5.5\n    2. No, go back\n\n  enter to confirm · esc to cancel\n\n\n")
ON_NO = ASKS.replace("  ❯ 1.", "    1.").replace("    2.", "  ❯ 2.")


class Question(unittest.TestCase):
    def test_it_is_there_for_the_model_that_was_asked_for(self):
        for model in ("haiku", "claude-haiku-4-5", "claude-haiku-5-5", "default", ""):
            self.assertEqual(bool(q.fence(AT, ASKS, model, True)), model != "claude-haiku-4-5", model)
        for model in ("opus", "fable", "claude-opus-5-5"):
            self.assertIsNone(q.fence(AT, ASKS, model, True), model)

    def test_enter_needs_yes_to_be_marked_and_escape_does_not(self):
        self.assertIsNone(q.fence(AT, ON_NO, "haiku", True))
        self.assertTrue(q.fence(AT, ON_NO))
        self.assertTrue(q.fence(AT, ASKS))
        self.assertIsNone(q.fence(AT, ASKS.replace("❯ 1.", "  1.")), "no choice is marked")

    def test_anything_else_is_not_it(self):
        gone = ASKS + "─" * 40 + "\n❯ \n" + "─" * 40 + "\n"
        for screen in ("", "one line\n", gone, ASKS.replace("No, go back", "Later"), ASKS.replace("Yes, switch", "Yes, delete"),
                       ASKS.replace("\n    2. No", "\n\n    2. No"), ASKS + "  a line below it\n"):
            self.assertIsNone(q.fence(AT, screen), screen)
        for at in ("", "%1 42 2 6", "%1 42 2 6 1"):
            self.assertIsNone(q.fence(at, ASKS), "no pane was read, or somebody scrolls in it")
        self.assertIsNone(q.fence(AT, "  ❯ 1. Yes, switch to Haiku 5.5\n" + ASKS), "the same choice stands further up: tmux could not tell")

    def test_the_condition_names_pane_cursor_and_both_rows(self):
        got = q.fence(AT, ASKS, "haiku", True)
        for part in ("#{==:#{pane_id} #{pane_pid},%1 42}", "#{==:#{cursor_x} #{cursor_y},2 6}", "#{==:#{pane_in_mode},0}",
                     "#{==:#{C/r:^  .+ 1.+ Yes.+ switch to Haiku 5.+5$},8}", ",9}"):
            self.assertIn(part, got)

    def test_the_command(self):
        for screen, flags, code in ((ASKS, ["--model", "haiku", "--answer"], 0), (ASKS, ["--model", "opus"], 1), ("", [], 1)):
            with mock.patch.object(sys, "argv", ["switch_question.py", *flags]), mock.patch.object(sys, "stdin", io.StringIO(AT + "\n" + screen)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(q.main(), code)
            self.assertEqual(bool(out.getvalue().strip()), code == 0)


if __name__ == "__main__":
    unittest.main()
