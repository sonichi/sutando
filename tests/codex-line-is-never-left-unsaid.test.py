#!/usr/bin/env python3
"""A line typed into Codex whose Enter is withheld is taken out again, or the exit says that it may still stand there.

On a real tmux server with a stand-in for Codex. The exits 5 and 7 of scripts/tmux-send-line.sh mean that nothing was typed,
and every caller reads them so: after the typing they must not come.

Run: python3 tests/codex-line-is-never-left-unsaid.test.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from _helpers.tmux_screen import HAS_TMUX  # noqa: E402

# argv: a folder and what happens once something was typed.
CODEX = r'''
import os, sys, tty
d, then = sys.argv[1:]
tty.setraw(0)
text = "a draft" if then == "a draft" else ""
def draw():
    hint, foot, rows = "\x1b[2mAsk Codex to do anything\x1b[0m", "  gpt-6 default · /work", []
    if text and then == "its footer changes": foot = "  gpt-6 default · 98% left"
    if text and then == "a question below it": rows = ["", "  Login successful. Press Enter to continue"]
    rows = ["• done", "", "\x1b[1m›\x1b[0m " + (text or hint), "", foot] + rows
    if text and then == "a picker in its place": rows = ["  Select a model", "› 1. gpt-6", "  2. gpt-6 mini", "", "  Press enter to confirm or esc to go back"]
    sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(rows) + "\x1b[3;%dH" % (3 + len(text))); sys.stdout.flush()
draw(); open(d + "/up", "w").close()
while True:
    for ch in os.read(0, 1024).decode():
        if ch == "\r":
            open(d + "/taken", "a").write(text + "\n"); text = ""
        elif ch in "\x7f\x08": text = text[:-1]
        else: text += ch
    open(d + "/box", "w").write(text)
    draw()
'''


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class NeverUnsaid(unittest.TestCase):
    def send(self, then, tmux=None):
        """(the exit, what stands in the box, what Codex took, what the sender said)."""
        folder = Path(tempfile.mkdtemp(prefix="cx", dir="/tmp"))
        self.addCleanup(shutil.rmtree, folder, True)
        sock = str(folder / "s")
        self.addCleanup(subprocess.run, ["tmux", "-S", sock, "kill-server"], capture_output=True)
        (folder / "codex.py").write_text(CODEX)
        subprocess.run(["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "seat", "-x", "80", "-y", "20",
                        f"exec '{sys.executable}' {folder}/codex.py {folder} '{then}'"], check=True)
        end = time.monotonic() + 60
        while not (folder / "up").exists():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)
        env = None
        if tmux:
            (folder / "bin").mkdir()
            (folder / "bin/tmux").write_text(tmux.replace("REAL", shutil.which("tmux")).replace("DIR", str(folder)))
            (folder / "bin/tmux").chmod(0o755)
            env = {**os.environ, "PATH": f"{folder}/bin:{os.environ['PATH']}"}
        r = subprocess.run(["bash", str(REPO / "scripts/tmux-send-line.sh"), "seat", "continue", "--socket", sock, "--runtime", "codex",
                            "--refuse-if-pending"], capture_output=True, text=True, timeout=120, env=env)
        read = lambda name: (folder / name).read_text() if (folder / name).exists() else ""  # noqa: E731
        return r.returncode, read("box"), read("taken"), r.stderr

    def test_what_every_exit_leaves_behind(self):
        for then, code, box, taken in (("nothing", 0, "", "continue\n"), ("a draft", 5, "", ""),
                                       ("its footer changes", 10, "", ""),
                                       ("a question below it", 9, "continue", ""), ("a picker in its place", 9, "continue", "")):
            with self.subTest(then):
                got = self.send(then)
                self.assertEqual(got[:3], (code, box, taken), got[3])
                self.assertEqual("may still be in the composer" in got[3], code == 9)

    def test_a_screen_that_cannot_be_read_after_the_typing(self):
        """The first capture is before the typing, and its exit is 7; any later one is not."""
        blind = ("#!/bin/bash\ncase \" $* \" in *capture-pane*) echo x >> DIR/looks; [ \"$(wc -l < DIR/looks)\" -lt FROM ] || exit 1 ;; esac\n"
                 "exec REAL \"$@\"\n")
        self.assertEqual(self.send("nothing", blind.replace("FROM", "1"))[:3], (7, "", ""))
        self.assertEqual(self.send("nothing", blind.replace("FROM", "2"))[:3], (9, "continue", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
