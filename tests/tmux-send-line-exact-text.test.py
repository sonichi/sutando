#!/usr/bin/env python3
"""A line that tmux could read as an option or as its command separator is typed as it is, and a key call that tmux
would refuse blocks nobody after it. On a real tmux server.

Run: python3 tests/tmux-send-line-exact-text.test.py
"""
import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, REPO, SENDER, OnTmux  # noqa: E402

sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys  # noqa: E402
from pane_key_policy import refused_option  # noqa: E402

LINES = ("--help", "-x and more", "-", "two; words;", "ends with \\;", "plain")
CODEX = r'''
import os, sys, tty
d = sys.argv[1]; typed = ""
tty.setraw(0)
while True:
    row = typed or "\x1b[2mAsk Codex to do anything\x1b[0m"
    os.write(1, ("\x1b[2J\x1b[Hhello\r\n\x1b[1m\u203a\x1b[0m " + row + "\r\n\r\n  gpt-5 \u00b7 90%% left\x1b[2;%dH" % (3 + len(typed))).encode())
    open(d + "/up", "w").close()
    for key in os.read(0, 4000).decode():
        if key == "\r":
            open(d + "/taken", "a").write(typed + "\n")
        typed = "" if key == "\r" else typed[:-1] if key == "\x7f" else typed + key
'''


class RefusedOption(unittest.TestCase):
    def test_only_what_send_keys_knows_passes(self):
        for args in (["Enter"], ["-l", "--", "--help"], ["-l", "-N", "3", "x"], ["-N3", "BSpace"], ["-"], ["--", "-x"], ["-lX", "x"],
                     ["Enter", "-x"], ["-t", "-pane", "Enter"], []):
            self.assertEqual(refused_option(args), "", args)
        for args in (["--help"], ["-x"], ["-l", "--help me"], ["-l", "-x"], ["-N", "3", "-z"], ["-lN"], ["-t"]):
            self.assertTrue(refused_option(args), args)


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class ExactText(OnTmux):
    def line(self, line, runtime):
        r = subprocess.run(["bash", SENDER, self.SEAT, line, "--socket", self.sock, "--runtime", runtime],
                           capture_output=True, text=True, timeout=60)
        self.said = r.stderr
        return r.returncode

    def codex(self):
        self.pane()
        (self.dir / "codex.py").write_text(CODEX)
        (self.dir / "up").unlink()
        subprocess.run(["tmux", "-S", self.sock, "respawn-pane", "-k", "-t", self.SEAT, f"exec '{sys.executable}' {self.dir}/codex.py {self.dir}"], check=True)
        self.until((self.dir / "up").exists)

    def test_every_line_arrives_as_it_is(self):
        def send(pane, case):
            runtime, line = case
            pane.codex() if runtime == "codex" else pane.pane()
            code = pane.line(line, runtime)
            if code == 0:
                pane.until(lambda: pane.got(), within=10)
            return (code, pane.got()), "" if code == 0 else pane.screen()
        for (runtime, line), (got, screen), said in self.each(send, [(r, text) for text in LINES for r in ("claude", "codex")]):
            self.assertEqual(got, (0, line + "\n"), (runtime, line, said, screen))

    def test_a_refused_key_call_sends_nothing_and_the_next_one_goes(self):
        self.pane()
        def keys(*args):
            return subprocess.run(["bash", str(REPO / "src/tmux-pane-keys.sh"), "--python", sys.executable, "-S", self.sock, "-t", self.SEAT, "--", *args],
                                  capture_output=True, text=True, timeout=30)
        for args in (("--help",), ("-l", "--help me")):
            r = keys(*args)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("nothing sent", r.stderr)
        self.assertEqual(self.box(), "")
        self.assertEqual(keys("-l", "--", "next").returncode, 0)
        self.until(lambda: self.box() == "next")

    def test_it_is_refused_before_the_lock_is_touched(self):
        with mock.patch.object(tmux_pane_keys, "prepare_guard", side_effect=AssertionError("claimed")), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(tmux_pane_keys.run_guarded("/nowhere.sock", ["-t", "a", "--", "-l", "--help me"]), 2)
        self.assertIn("'--help me' is no option of send-keys", said.getvalue())


if __name__ == "__main__":
    unittest.main()
