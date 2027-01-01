#!/usr/bin/env python3
"""What stands in an input box is read from the screen as tmux shows it, which is never as the program wrote it.

tmux keeps a style for each cell and writes a code only where it changes, in its own order and across rows. So every case
is drawn on a real tmux server and read back with `capture-pane -e`. The captures are kept beside this test as well, for a
machine without tmux: `python3 tests/composer-as-tmux-shows-it.test.py --write` makes them anew.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from _helpers.tmux_screen import HAS_TMUX, shown  # noqa: E402
import pane_composer  # noqa: E402

from delivery import pane_gate  # noqa: E402

_spec = importlib.util.spec_from_file_location("core_input_watch", REPO / "src/core-input-watch.py")
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

KEPT = REPO / "tests/fixtures/composer-captures.json"
RULE = "\x1b[38;5;244m" + "─" * 60 + "\x1b[39m"
FOOT = "  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;248m (shift+tab to cycle)\x1b[39m"
PLAIN, GREY = "❯\xa0", "\x1b[38;5;246m❯\xa0\x1b[39m"
CODEX = "\x1b[1m›\x1b[0m "
WORDS = "run the tests"

# The rows of the box as a program writes them, and what a person has typed there.
CLAUDE = {
    "empty": (PLAIN, ""),
    "empty, a grey mark": (GREY, ""),
    "a plain mark, a dim suggestion": (PLAIN + f"\x1b[2m{WORDS}\x1b[22m", ""),
    "a plain mark, a grey suggestion": (PLAIN + f"\x1b[38;5;246m{WORDS}\x1b[39m", ""),
    "a grey mark, a dim suggestion": (GREY + f"\x1b[2m{WORDS}\x1b[22m", ""),
    "a grey mark, a grey suggestion": (GREY + f"\x1b[38;5;246m{WORDS}\x1b[39m", ""),
    "a grey mark, a dim and grey suggestion": (GREY + f"\x1b[2;38;5;246m{WORDS}\x1b[0m", ""),
    "a grey of 24 bits": (PLAIN + f"\x1b[38;2;153;153;153m{WORDS}\x1b[39m", ""),
    "the cursor on a suggestion": (GREY + f"\x1b[7m{WORDS[0]}\x1b[0m\x1b[2m{WORDS[1:]}\x1b[0m", ""),
    "a hint of the program": (GREY + "\x1b[2mPress up to edit queued messages\x1b[22m", ""),
    "a suggestion longer than the row": (GREY + "\x1b[2m" + f"{WORDS} and then " * 5 + "\x1b[22m", ""),
    "typed": (PLAIN + WORDS, WORDS),
    "typed, a grey mark": (GREY + WORDS, WORDS),
    "typed, the cursor behind it": (GREY + WORDS + "\x1b[7m \x1b[0m", WORDS),
    "typed, the cursor in it": (GREY + "r\x1b[7mu\x1b[0mn the tests", WORDS),
    "typed, the rest suggested in grey": (GREY + "run\x1b[38;5;246m the tests\x1b[39m", "run"),
    "typed, the rest suggested dim": (PLAIN + "run\x1b[2m the tests\x1b[22m", "run"),
    "typed, its spaces grey": (GREY + "run\x1b[38;5;248m \x1b[39mthe\x1b[38;5;248m  \x1b[39mtests", "run the  tests"),
    "typed, its spaces grey, the rest suggested": (GREY + "run\x1b[38;5;248m \x1b[39mthe\x1b[38;5;248m tests\x1b[39m", "run the"),
    "typed in 24-bit white": (GREY + f"\x1b[38;2;255;255;255m{WORDS}\x1b[39m", WORDS),
    "a command in its colour": (PLAIN + "\x1b[38;5;153m/compact\x1b[39m", "/compact"),
    "a command in its colour, a grey mark": (GREY + "\x1b[38;5;153m/compact\x1b[39m", "/compact"),
    "a command, its argument hint": (GREY + "\x1b[38;5;153m/model\x1b[39m \x1b[2m[model]\x1b[22m", "/model"),
    "a draft whose first row is empty": (GREY + "\n  a second row", "  a second row"),
}
CODEXES = {
    "empty": (CODEX, ""),
    "its hint": (CODEX + "\x1b[2mAsk Codex to do anything\x1b[0m", ""),
    "typed": (CODEX + WORDS, WORDS),
}
CASES = {**{f"claude: {k}": v for k, v in CLAUDE.items()}, **{f"codex: {k}": v for k, v in CODEXES.items()}}


def capture_all() -> "dict[str, str]":
    return shown({case: f"{RULE}\n{rows}\n{RULE}\n{FOOT}" if case.startswith("claude") else f"• done\n\n{rows}\n\n  gpt-6 default · /work"
                  for case, (rows, _typed) in CASES.items()}, columns=60)


class AsTmuxShowsIt(unittest.TestCase):
    def read(self, captures):
        for case, (_rows, typed) in CASES.items():
            screen, claude = captures[case], case.startswith("claude")
            adapter = pane_gate.CLAUDE if claude else pane_gate.CODEX
            with self.subTest(case):
                self.assertEqual(pane_composer.composer_text(pane_composer.frame_plain(screen, adapter), adapter), typed, screen)
                self.assertEqual(pane_composer.box_text(screen), typed.strip(), screen)
                self.assertEqual(self.asked("composer-text", screen, adapter.name), typed + "\n", "as the notifiers ask")
                if "first row is empty" not in case:
                    self.assertEqual(pane_composer.pending_text(screen, adapter), typed, screen)
                    self.assertEqual(pane_gate.classify_pane(screen, adapter).state, "pending" if typed else "idle-ready", screen)
                if claude:
                    self.assertEqual(watch._composer_is_empty(screen), typed == "", screen)

    @staticmethod
    def asked(what, screen, runtime):
        return subprocess.run([sys.executable, str(REPO / "src/delivery/pane_gate.py"), what, "--runtime", runtime], input=screen,
                              capture_output=True, text=True).stdout

    def test_as_kept(self):
        self.read(json.loads(KEPT.read_text(encoding="utf-8")))

    @unittest.skipUnless(HAS_TMUX, "tmux not installed")
    def test_as_this_tmux_shows_it(self):
        self.read(capture_all())

    def test_a_row_says_the_same_on_its_own(self):
        for case, screen in json.loads(KEPT.read_text(encoding="utf-8")).items():
            alone = pane_composer.self_contained(screen)
            with self.subTest(case):
                self.assertEqual([pane_composer.styled_cells(row)[0] for row in alone.split("\n")], pane_composer.styled_cells(screen))

    def test_every_way_to_write_a_style(self):
        def last(codes):
            return pane_composer.styled_cells(codes + "x")[-1][-1][1]
        for codes, hint in (("\x1b[2m", True), ("\x1b[2m\x1b[39m", True), ("\x1b[2;39m", True), ("\x1b[2m\x1b[22m", False), ("\x1b[2m\x1b[m", False),
                            ("\x1b[0;2m", True), ("\x1b[38;5;232m", True), ("\x1b[38;5;255m", True), ("\x1b[38;5;231m", False),
                            ("\x1b[38:5:246m", True), ("\x1b[38:2::153:153:153m", True), ("\x1b[38;2;153;153;153m", True),
                            ("\x1b[38;2;255;255;255m", False), ("\x1b[38;2;153;153;160m", False), ("\x1b[48;5;246m", False),
                            ("\x1b[48;5;2m", False), ("\x1b[38;5;246;1m", True), ("\x1b[38;5;246m\x1b[31m", False),
                            ("\x1b[38;5;246m\x1b]8;;http://a\x07", True), ("\x1b[4:3m", False), ("\x1b[2m\n", True)):
            with self.subTest(codes):
                self.assertEqual(last(codes).hint, hint)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        KEPT.write_text(json.dumps(capture_all(), ensure_ascii=True, indent=1) + "\n", encoding="utf-8")
    else:
        unittest.main(verbosity=2)
