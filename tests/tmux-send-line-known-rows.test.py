#!/usr/bin/env python3
"""Our "continue" goes out with every row Claude Code draws below its input box, on a real tmux server.

Run: python3 tests/tmux-send-line-known-rows.test.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, REPO, RULE, OnTmux, drawn  # noqa: E402


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class KnownRows(OnTmux):
    def test_with_what_real_sessions_drew_there_it_goes_out(self):
        seen = sorted((REPO / "tests/fixtures/claude-below-box").glob("*.txt"))
        self.assertGreaterEqual(len(seen), 9)

        notes = (REPO / "tests/fixtures/claude-below-box-notes.txt").read_text().splitlines()
        seen += [Path(f"/{i}") for i in range(len(notes))]

        def real(pane, path):
            text = drawn(path) if path.suffix else RULE + "  Opus 5.6 · 7d 3%\n  ⏵⏵ bypass permissions on · " + notes[int(path.name)] + "\n"
            rows = text.replace(" · esc to interrupt", "")     # drawn while a turn runs, and such a one gets no word
            pane.pane(rows=rows, helpers=True, columns=max(80, len(rows.split("\n")[0])) if path.suffix else 100)
            return pane.send(), pane.got(), pane.got("enters")
        for path, got, said in self.each(real, seen):
            with self.subTest(path.stem if path.suffix else notes[int(path.name)]):
                self.assertEqual(got, (0, "continue\n", "x"), said)


if __name__ == "__main__":
    unittest.main()
