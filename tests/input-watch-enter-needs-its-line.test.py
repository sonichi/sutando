#!/usr/bin/env python3
"""The input monitor types a line into Claude Code and presses Enter only while the box holds exactly that line.

On a real tmux server, with a stand-in Claude Code that shows a grey suggestion in its empty box. An Enter alone takes that
suggestion and runs it, so a line that the screen swallowed must not be followed by one.

Run: python3 tests/input-watch-enter-needs-its-line.test.py
"""
import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from _helpers.claude_pane import HAS_TMUX, OnTmux  # noqa: E402

_spec = importlib.util.spec_from_file_location("core_input_watch", REPO / "src/core-input-watch.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)
HINT = "delete the old branch"


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class EnterNeedsItsLine(OnTmux):
    def types(self, line, **say):
        self.pane(hint=HINT, **say)
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            ok = M.send_keys(self.sock, self.SEAT, (line, "Enter"))
        self.said = said.getvalue()
        return ok

    def test_a_line_that_is_swallowed_gets_no_enter(self):
        self.assertFalse(self.types("continue", deaf=True))
        self.assertEqual((self.got("enters"), self.got(), self.box()), ("", "", HINT), self.said)
        self.assertIn("'continue' was not sent", self.said)

    def test_a_line_that_lands_is_sent_once(self):
        for line in ("continue", "/startup", "/model"):
            with self.subTest(line):
                self.assertTrue(self.types(line), self.said)
                self.until(lambda: self.got() == line + "\n")
                self.assertEqual(self.got("enters"), "x")

    def test_a_draft_gets_neither_a_key_nor_an_enter(self):
        self.assertFalse(self.types("continue", draft="half a sentence"))
        self.assertEqual((self.got("enters"), self.box()), ("", "half a sentence"), self.said)


if __name__ == "__main__":
    unittest.main(verbosity=2)
