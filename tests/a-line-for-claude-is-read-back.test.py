#!/usr/bin/env python3
"""A line typed into Claude Code gets its Enter only while the input box holds exactly that line.

On a real tmux server, with a stand-in Claude Code that shows a grey suggestion in its empty box and takes it on an Enter
alone. Asked for by whoever sends a plain line: the shared sender, the session class, and the health check's nudge.

Run: python3 tests/a-line-for-claude-is-read-back.test.py
"""
import importlib.util
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from _helpers.claude_pane import HAS_TMUX, OnTmux  # noqa: E402
from terminal_session import TerminalSession  # noqa: E402

_spec = importlib.util.spec_from_file_location("health_check", REPO / "src/health-check.py")
hc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hc)
HINT = "delete the old branch"


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class ReadBack(OnTmux):
    """Each sender: how it is asked on this pane, the line it types, and whether that went."""
    SENDERS = {
        "the shared sender": (lambda t: t.send("--refuse-if-pending") == 0, "continue"),
        "the shared sender, whatever stands there": (lambda t: t.send("--runtime", "claude") == 0, "continue"),
        "the session class": (lambda t: TerminalSession(t.sock, t.SEAT).send_line("/model", refuse_if_pending=True) == 0, "/model"),
        "the health check": (lambda t: hc._default_cron_nudge(tmux_bin=shutil.which("tmux"), sock=t.sock, session=t.SEAT) == "", "/schedule-crons"),
    }

    def test_a_line_that_the_screen_swallows_gets_no_enter(self):
        for name, (sends, _line) in self.SENDERS.items():
            with self.subTest(name):
                self.pane(hint=HINT, deaf=True)
                self.assertFalse(sends(self))
                self.assertEqual((self.got("enters"), self.got(), self.box()), ("", "", HINT))

    def test_a_line_that_lands_is_sent_once(self):
        for name, (sends, line) in self.SENDERS.items():
            for late in (0, 2.5):
                with self.subTest(name, late=late):
                    self.pane(hint=HINT, late=late)
                    self.assertTrue(sends(self))
                    self.until(lambda: self.got() == line + "\n")
                    self.assertEqual(self.got("enters"), "x")

    def test_text_that_stands_there_already(self):
        for name, (sends, line) in self.SENDERS.items():
            with self.subTest(name):
                self.pane(draft="half a sentence ")
                if name.endswith("whatever stands there"):      # as before: the line goes behind it, and both are sent
                    self.assertTrue(sends(self))
                    self.until(lambda: self.got() == "half a sentence " + line + "\n")
                else:
                    self.assertFalse(sends(self))
                    self.assertEqual((self.got("enters"), self.box()), ("", "half a sentence"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
