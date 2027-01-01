#!/usr/bin/env python3
"""The Codex notifier presses Enter only while the input box shows exactly its prompt; otherwise the task stays queued."""
import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
spec = importlib.util.spec_from_file_location("pane_gate", REPO / "src/delivery/pane_gate.py")
gate = importlib.util.module_from_spec(spec)
sys.modules["pane_gate"] = gate
spec.loader.exec_module(gate)

LINE = "Sutando task ready: task-1.txt. Read /w/tasks/task-1.txt, follow AGENTS.md, and write the result to /w/results/task-1.txt."
FOOT = "\n\n  gpt-5.5 high · ~/work\n"

# Draws an input box the way Codex does. MODE: what it does with the text and the Enter it gets.
PROGRAM = r'''
import os, sys, textwrap, tty
mode, log = sys.argv[1], sys.argv[2]
tty.setraw(0)
text, enters = "", 0
def draw():
    rows = textwrap.wrap(text, 60, break_on_hyphens=False) or ["\x1b[2mAsk Codex to do anything\x1b[22m"]
    if mode == "question" and text:
        rows = ["1. Yes, proceed", "2. No"]
    out = ["\x1b[2J\x1b[H", "\x1b[1m›\x1b[0m " + rows[0], *("  " + r for r in rows[1:]), "", "  gpt-5.5 high · ~/work"]
    os.write(1, "\r\n".join(out).encode())
draw()
while True:
    got = os.read(0, 4096).decode(errors="replace")
    for ch in got:
        if ch == "\r":
            enters += 1
            open(log, "a").write("enter\n")
            if mode == "send" or (mode == "late" and enters == 2):
                text = ""
            elif mode == "added":
                text += " and mine"
        elif ch >= " " and mode != "deaf":
            text += ch
    if mode == "changed" and "task-1.txt." in text and not text.endswith("mine"):
        text += " and mine"
    draw()
'''


class WhatTheBoxHolds(unittest.TestCase):
    def holds(self, capture, staged=LINE):
        return gate.box_holds(capture, staged)

    def test_each_answer(self):
        words = LINE.split(" ")
        wrapped = "› " + " ".join(words[:6]) + "\n  " + " ".join(words[6:12]) + "\n  " + " ".join(words[12:])
        tail = "› " + " ".join(words[6:12]) + "   ↑\n  " + " ".join(words[12:])
        for capture, want in (
                ("› " + LINE + FOOT, "exact"), ("old › text\n\n" + wrapped + FOOT, "exact"), (wrapped, "exact"),
                (tail + FOOT, "exact"), (tail.replace("   ↑", "") + FOOT, "other"),
                (tail + " and mine" + FOOT, "other"), (wrapped + " and mine" + FOOT, "more"),
                ("› " + " ".join(words[:6]) + FOOT, "part"), ("› my own draft" + FOOT, "other"),
                ("› \x1b[2mAsk Codex to do anything\x1b[22m" + FOOT, "empty"), ("no box here\n", "unread"), ("", "unread"),
                ("› 1. Yes, proceed\n  2. No" + FOOT, "other")):
            self.assertEqual(self.holds(capture), want, capture)

    def test_a_paste_shown_as_its_length(self):
        long = "x" * 1100
        self.assertEqual(self.holds("› [Pasted Content 1100 chars]" + FOOT, long), "exact")
        self.assertEqual(self.holds("› [Pasted Content 1101 chars]" + FOOT, long), "other")
        self.assertEqual(self.holds("› [Pasted Content 1100 chars][Pasted Content 1100 chars]" + FOOT, long), "other")

    def test_the_command_prints_the_answer(self):
        for capture, want in (("› " + LINE + FOOT, "exact"), ("no box here\n", "unread")):
            with mock.patch.object(gate, "_read_stdin", return_value=capture), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(gate.main(["box-holds", "--staged", LINE]), 0)
            self.assertEqual(said.getvalue(), want + "\n")


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class WhenEnterIsPressed(unittest.TestCase):
    def send(self, mode):
        """(the notifier's exit code, how often Enter reached the program, its log) for one task."""
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            root = Path(d)
            (root / "draw.py").write_text(PROGRAM)
            for sub in ("tasks", "results", "logs", "state"):
                (root / sub).mkdir()
            (root / "tasks/task-1.txt").write_text("task: t\n")
            sock, log = str(root / "s"), root / "enters"
            tmux = ["tmux", "-S", sock, "-f", "/dev/null"]
            subprocess.run([*tmux, "new-session", "-d", "-s", "t", "-n", "core", "-x", "100", "-y", "30",
                            sys.executable, str(root / "draw.py"), mode, str(log)], check=True, timeout=10)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and "›" not in subprocess.run(
                        [*tmux, "capture-pane", "-p", "-t", "t"], capture_output=True, text=True, timeout=5).stdout:
                    time.sleep(0.05)
                env = {k: v for k, v in os.environ.items() if not k.startswith("SUTANDO_")}
                env.update(SUTANDO_TMUX_SOCKET=sock, SUTANDO_TMUX_SESSION="t", SUTANDO_WORKSPACE_DIR=d,
                           SUTANDO_TASKS_DIR=f"{d}/tasks", SUTANDO_RESULTS_DIR=f"{d}/results",
                           SUTANDO_NOTIFIER_POLL_INTERVAL="0.3", SUTANDO_NOTIFIER_COMPOSER_READY_TIMEOUT="5",
                           SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT="1", SUTANDO_NOTIFIER_SUBMIT_RETRIES="3")
                r = subprocess.run(["/bin/bash", str(REPO / "src/agent/codex/cli/task-notifier.sh"), "--event", "task-1.txt"],
                                   env=env, capture_output=True, text=True, timeout=60)
            finally:
                subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=10)
            return r.returncode, len(log.read_text().split()) if log.exists() else 0, r.stderr

    def test_its_own_line_is_sent_with_one_enter(self):
        code, enters, said = self.send("send")
        self.assertEqual((code, enters), (0, 1), said)

    def test_a_line_that_stays_gets_another_enter(self):
        code, enters, said = self.send("late")
        self.assertEqual((code, enters), (0, 2), said)

    def test_no_enter_when_its_line_is_not_in_the_box(self):
        for mode in ("deaf", "question", "changed"):
            with self.subTest(mode):
                code, enters, said = self.send(mode)
                self.assertEqual((code, enters), (1, 0), said)
                self.assertIn("not pressing C-m", said)
                self.assertEqual(said.count("typing prompt"), 2 if mode == "deaf" else 1, said)

    def test_no_further_enter_once_text_was_added(self):
        code, enters, said = self.send("added")
        self.assertEqual(enters, 1, said)
        self.assertIn("not re-pressing C-m", said)


if __name__ == "__main__":
    unittest.main()
