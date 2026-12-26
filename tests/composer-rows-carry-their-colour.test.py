#!/usr/bin/env python3
"""An input box of more than one row: which rows are somebody's text, and in whose colour a row begins.

Every screen is drawn on a real tmux server and read back: tmux writes a colour once and carries it into the rows below, so a
row on its own does not say how it is drawn.

Run: python3 tests/composer-rows-carry-their-colour.test.py
"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from _helpers.tmux_screen import HAS_TMUX, shown  # noqa: E402
import pane_composer  # noqa: E402

RULE = "\x1b[38;5;244m" + "─" * 60
FOOT = "\x1b[39m  ⏵⏵ bypass permissions on (shift+tab to cycle)"
MARK, DIM, GREY, OFF = "\x1b[39m❯\xa0", "\x1b[2m", "\x1b[38;5;246m", "\x1b[0m"

SCREENS = {
    # What stands under typed text is typed too, in whatever colour the program draws it.
    "a grey second row under typed text": (f"{MARK}look at this\n  {GREY}def f(x):{OFF}", "look at this  def f(x):"),
    "a dim second row under typed text": (f"{MARK}look at this\n  {DIM}a quoted line{OFF}\n  and this", "look at this  a quoted line  and this"),
    "a grey second row under an empty first one": (f"{MARK}\n  {GREY}pasted in grey{OFF}", "  pasted in grey"),
    # A suggestion that wraps goes on in the next row, and in the one after it.
    "a dim suggestion of three rows": (f"{MARK}{DIM}run the tests and\n  then tell me what\n  went wrong{OFF}", ""),
    "a grey suggestion of two rows": (f"{MARK}{GREY}run the tests and\n  then tell me{OFF}", ""),
    "typed words, their suggested rest wraps": (f"{MARK}run{DIM} the tests and\n  then tell me{OFF}", "run"),
    # The rule, the mark and the suggestion in one grey: tmux writes it once, above the box.
    "a suggestion in the colour of the rule above it": ("❯\xa0run the tests", ""),
    "typed under a rule of another colour": (f"{MARK}run the tests", "run the tests"),
}


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class Rows(unittest.TestCase):
    def test_every_reader_of_the_box(self):
        screens = shown({name: f"{RULE}\n{box}\n{RULE}\n{FOOT}" for name, (box, _typed) in SCREENS.items()})
        for name, (_box, typed) in SCREENS.items():
            screen = screens[name]
            with self.subTest(name):
                self.assertEqual(pane_composer.composer_text(pane_composer.frame_plain(screen)), typed, repr(screen))
                self.assertEqual(pane_composer.box_text(screen), typed.strip(), repr(screen))
                # The prompt row alone, read out of the whole screen.
                self.assertTrue(typed.startswith(pane_composer.pending_text(screen, pane_composer.CLAUDE_COMPOSER)), repr(screen))


class InTheBox(unittest.TestCase):
    def test_only_what_stands_in_the_box_is_a_draft(self):
        """The command the notifier asks, which also answers for Codex: it draws no box, so nothing is ruled out."""
        from delivery import pane_gate
        rule, trust = "─" * 60, (REPO / "tests/fixtures/pane-claude-trust-question.txt").read_text()
        for what, runtime, screen, code in (
                ("one row", "claude", f"{rule}\n❯ half a line\n{rule}\n", 0),
                ("three rows, a session's name in the rule", "claude", f"{rule} a-name ─\n❯ one\n  two\n  three\n{rule}\n", 0),
                ("the trust question", "claude", trust, pane_gate.EXIT_UNSAFE), ("no rule above", "claude", f"❯ half a line\n{rule}\n", pane_gate.EXIT_UNSAFE),
                ("no rule below", "claude", f"{rule}\n❯ half a line\n", pane_gate.EXIT_UNSAFE), ("nothing", "claude", "", pane_gate.EXIT_UNSAFE),
                ("Codex", "codex", "› half a line\n", 0)):
            with self.subTest(what), mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(screen.encode()), encoding="utf-8")):
                self.assertEqual(pane_gate.main(["in-box", "--runtime", runtime]), code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
