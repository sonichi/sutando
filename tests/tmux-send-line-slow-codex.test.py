#!/usr/bin/env python3
"""A Codex that is busy draws the typed line late: the sender waits for it, and for nothing else.

Run: python3 tests/tmux-send-line-slow-codex.test.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TMUX = shutil.which("tmux") if os.name != "nt" else None
BOX = r'''
import os, sys, time, tty
top, late = sys.argv[1], float(sys.argv[2])
tty.setraw(0)
def draw(typed):
    os.write(1, ("\x1b[2J\x1b[H\x1b[1m\u203a\x1b[0m " + (typed or "\x1b[2mAsk Codex to do anything\x1b[0m")
                 + "\r\n\r\n  gpt-5 \u00b7 90%% left\x1b[1;%dH" % (3 + len(typed))).encode())
typed, read_at = "", 0
draw(typed)
while True:
    keys = os.read(0, 4000).decode()
    if keys == "\r":        # an Enter close behind the text is taken for a pasted line break
        open(os.path.join(top, "sent"), "a").write(("" if time.monotonic() - read_at > 0.12 else "pasted ") + typed + "\n")
        typed = ""
    elif set(keys) == {"\x7f"}:
        open(os.path.join(top, "removed"), "a").write(typed + "\n")
        typed = typed[:-len(keys)]
    else:
        time.sleep(late)        # busy: it gets to the keys only now
        typed, read_at = typed + sys.argv[3] + keys, time.monotonic()
    draw(typed)
'''


@unittest.skipUnless(TMUX, "tmux not installed")
class ASlowCodex(unittest.TestCase):
    def send(self, late, before="", line="hello there"):
        with tempfile.TemporaryDirectory(prefix="slw") as top:
            sock, box = f"{top}/s", Path(top, "box.py")
            box.write_text(BOX, encoding="utf-8")
            def tmux(*args):
                return subprocess.run([TMUX, "-S", sock, *args], capture_output=True, text=True, timeout=20).stdout
            try:
                tmux("-f", "/dev/null", "new-session", "-d", "-s", "c", "-x", "80", "-y", "20", sys.executable, str(box), top, str(late), before)
                end = time.monotonic() + 15
                while "gpt-5" not in tmux("capture-pane", "-p", "-t", "c") and time.monotonic() < end:
                    time.sleep(0.05)
                start = time.monotonic()
                done = subprocess.run(["bash", str(REPO / "scripts/tmux-send-line.sh"), "c", line, "--socket", sock, "--runtime", "codex"],
                                      capture_output=True, text=True, timeout=60)
                took = time.monotonic() - start
                time.sleep(0.5)
                return done.returncode, took, *(Path(top, n).read_text() if Path(top, n).exists() else "" for n in ("sent", "removed"))
            finally:
                tmux("kill-server")

    def test_the_line_is_waited_for_and_its_enter_is_no_paste(self):
        for late in (0, 1, 3):
            with self.subTest(late):
                code, _took, sent, removed = self.send(late)
                self.assertEqual((code, sent, removed), (0, "hello there\n", ""))

    def test_a_line_that_is_only_a_number_is_waited_for_too(self):
        code, _took, sent, _removed = self.send(1, line="1")
        self.assertEqual((code, sent), (0, "1\n"))

    def test_other_text_is_a_no_at_once_however_late_it_comes(self):
        code, took, sent, _removed = self.send(1, "mine ")
        self.assertEqual((code, sent), (9, ""))
        self.assertLess(took, 8)

    def test_a_box_that_stays_empty_gets_no_enter(self):
        code, took, sent, _removed = self.send(14)
        self.assertEqual((code, sent), (9, ""))
        self.assertGreater(took, 9)


if __name__ == "__main__":
    unittest.main()
