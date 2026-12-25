#!/usr/bin/env python3
"""No key goes to an input box with a dialog or an unknown row below it, on a real tmux server.

Run: python3 tests/tmux-send-line-below-box.test.py
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, MODE, RULE, OnTmux  # noqa: E402

# Dialogs and pickers Claude Code might draw below its box, none of which it is known to.
SHAPES = (
    "  Delete it? (yes/no)\n",
    "  Delete it? [Y/n]\n",
    "  Do you want to proceed?\n  › Yes\n    No\n",
    "  Do you want to proceed?\n  ❯ Yes\n    No\n",
    "  Pick one\n  ◉ Opus\n  ○ Haiku\n",
    "  Pick some\n  [x] Opus\n  [ ] Haiku\n",
    "  ☐ Opus\n  ☑ Haiku\n",
    "  Press Enter to continue\n",
    "  Press any key to continue\n",
    "  Allow Bash(rm x)?\n  Yes    No\n  Tab to amend\n",
    "  a) once\n  b) always\n",
    "  Name the branch:\n  Enter to submit · Esc to go back\n",
    "  Search sessions\n  Type to filter\n  one\n  two\n",
    "  Background tasks\n  shell 1 running\n  esc to close\n",
    "  ↑/↓ to select · x to stop · Enter to view\n",
    "  Background tasks\n  ▸ shell 1 (running)\n    shell 2 (running)\n  ↑/↓ to select · Enter to view · x to stop · ← to go back\n",
    "  1: Yes\n  2: No\n",
    "  /model   Switch the model\n  /mcp     Manage servers\n",
    "  ║ Really? ║\n",
    "  ╭───────╮\n   Really?\n",
    "  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n  1. Stop\n",
    "  Password for keychain:\n",
)
PLACES = {"below the box": lambda shape: RULE + shape, "below the status line": lambda shape: RULE + MODE + shape,
          "above the status line": lambda shape: RULE + shape + MODE}


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class BelowTheBox(OnTmux):
    """Neither our word nor its Enter goes while anything but Claude Code's own rows stands there."""

    def test_with_an_unknown_shape_there_nothing_is_typed_and_nothing_is_pressed(self):
        def shapes(pane, place):
            out = []
            for shape in SHAPES:
                if not out:
                    pane.pane(rows=PLACES[place](shape), helpers=True)
                (pane.dir / "next").write_text(PLACES[place](shape))
                os.replace(pane.dir / "next", pane.dir / "below")
                last = shape.rstrip("\n").split("\n")[-1].strip()
                pane.until(lambda: last in pane.screen())
                code = pane.send()
                out.append((shape, code, pane.box() if "❯ Yes" not in shape else "", pane.got("enters"), pane.said))
            return out
        for place, results, _ in self.each(shapes, PLACES):
            self.assertEqual(len(results), 22)
            for shape, code, box, enters, said in results:
                with self.subTest(place, shape=shape):
                    self.assertIn(code, (5, 8, 11), said)       # 5, 8: its rows were read as a draft, or as no limit any more
                    self.assertEqual((box, enters), ("", ""))
                    self.assertIn("not sent", said)

    def test_one_that_comes_after_the_word_gets_no_enter_and_one_after_an_enter_no_second(self):
        def late(pane, case):
            shape, then = case
            pane.pane(then_rows=RULE + shape + MODE, then=then, helpers=True, ignore=99)
            code = pane.send()
            return code, pane.box(), pane.got("enters"), pane.got()
        cases = [(s, "word") for s in (SHAPES[0], SHAPES[4], SHAPES[8])] + [(SHAPES[0], "enter")]
        for (shape, then), got, said in self.each(late, cases):
            with self.subTest(shape, then=then):
                self.assertEqual(got, (10, "", "x" if then == "enter" else "", ""), said)
                self.assertIn(shape.split("\n")[0].strip(), said, "the first line it did not know is named")


if __name__ == "__main__":
    unittest.main()
