#!/usr/bin/env python3
"""The account-switch "continue" and its Enter on a pane that draws late, on a real tmux server.

Claude Code draws what was typed in its own time. After an account switch every seat draws at once, and a
sender that read the pane back a single time withheld Enter for good and left the word in the input box.

Run: python3 tests/tmux-send-line-late-draw.test.py
"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, OnTmux  # noqa: E402


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class LateDraw(OnTmux):
    def test_a_pane_that_draws_at_once_or_late_gets_its_enter_once(self):
        for late in (0, 2.5):
            with self.subTest(late=late):
                self.pane(late=late)
                self.assertEqual(self.send(), 0, self.said)
                self.until(lambda: self.got() == "continue\n")
                self.until(lambda: "Thinking" in self.screen() and self.box() == "")

    def test_a_notifiers_stop_file_does_not_hold_back_a_line_sent_by_itself(self):
        self.pane()
        with mock.patch.dict(os.environ, SUTANDO_NOTIFIER_STOP_FILE=__file__):
            self.assertEqual(self.send(), 0, self.said)
        self.until(lambda: self.got() == "continue\n")

    def test_an_enter_that_is_not_taken_is_pressed_again(self):
        self.pane(ignore=2)
        self.assertEqual(self.send(), 0, self.said)
        self.assertEqual((self.got(), self.got("enters")), ("continue\n", "xxx"))

    def test_after_three_enters_only_our_own_word_is_removed_and_it_says_so(self):
        self.pane(ignore=99)
        self.assertEqual(self.send(), 10, self.said)
        self.assertIn("'continue' was removed again", self.said)
        self.assertEqual((self.got(), self.got("enters"), self.box()), ("", "xxx", ""))

    def test_a_menu_the_first_enter_opens_late_is_never_answered_by_a_second(self):
        self.pane(menu_after=5)
        self.send()
        self.until(lambda: "What do you want" in self.screen())
        time.sleep(1)
        self.assertEqual((self.got("enters"), self.got("answered")), ("x", ""), self.said)

    def test_a_window_that_never_draws_again_gets_no_second_enter(self):
        self.pane(ignore=99, frozen=True)
        self.assertIn(self.send(), (10, 125), self.said)
        self.assertEqual(self.got("enters"), "x")

    def test_a_pane_that_never_draws_it_gets_no_enter(self):
        self.pane(late=60)
        self.assertEqual(self.send(), 9, self.said)
        self.assertEqual(self.got("enters"), "")

    def test_a_turn_that_started_meanwhile_gets_no_enter(self):
        self.pane(busy=True)
        self.assertEqual(self.send(), 10, self.said)
        self.assertEqual((self.got("enters"), self.box()), ("", ""), "nothing left behind either")


if __name__ == "__main__":
    unittest.main()
