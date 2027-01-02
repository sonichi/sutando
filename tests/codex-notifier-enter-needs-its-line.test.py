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
import textwrap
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
WIDTH = 60
WRAPPED = "› " + "\n  ".join(textwrap.wrap(LINE, WIDTH - 3, break_on_hyphens=False))
FOOT = "\n\n  gpt-5.5 high · ~/work\n"

# Draws an input box the way Codex does. MODE: what it does with the text and the Enter it gets.
PROGRAM = r'''
import os, sys, textwrap, tty
mode, log = sys.argv[1], sys.argv[2]
import shutil, signal, time
tty.setraw(0)
text, enters, lost = "", 0, 0
def draw():
    cols, lines = shutil.get_terminal_size()
    rows = textwrap.wrap(text, cols - 3, break_on_hyphens=False) or ["\x1b[2mAsk Codex to do anything\x1b[22m"]
    if mode == "question" and text:
        rows = ["1. Yes, proceed", "2. No"]
    if mode == "short":
        rows = rows[-max(1, lines // 2 - 2):]
    out = ["\x1b[2J\x1b[H", "\x1b[1m›\x1b[0m " + rows[0], *("  " + r for r in rows[1:]), "", "  gpt-5.5 high · ~/work", *(["  2 agents are running"] if mode == "notes" else [])]
    at = "\x1b[%d;%dH" % (len(rows), 3 + len(rows[-1]) if text else 3)      # the cursor stands behind the text
    os.write(1, ("\r\n".join(out) + at).encode())
draw()
signal.signal(signal.SIGWINCH, lambda *_: draw())
while True:
    got = os.read(0, 4096).decode(errors="replace")
    for ch in got:
        if ch == "\r":
            enters += 1
            open(log, "a").write("enter\n")
            if mode in ("send", "short", "slow", "notes", "loses") or (mode == "late" and enters == 2):
                text = ""
            elif mode == "added":
                text += " and mine"
        elif ch == "\x0b":
            text = ""
        elif mode == "loses" and ch == "." and lost < 2 and text == "Sutando task ready: task-1.txt":
            lost += 1
        elif ch >= " " and mode != "deaf":
            text += ch
    if mode == "slow" and text:
        time.sleep(3)
    if mode == "changed" and "task-1.txt." in text and not text.endswith("mine"):
        text += " and mine"
    draw()
    if mode == "behind" and text:
        os.write(1, b"\x1b[" + str(len(textwrap.wrap(text, shutil.get_terminal_size().columns - 3, break_on_hyphens=False)) + 2).encode() + b";1H  and mine\x1b[K\r\n\r\n  gpt-5.5 high \xc2\xb7 ~/work")
'''


class WhatTheBoxHolds(unittest.TestCase):
    def holds(self, capture, staged=LINE, below=FOOT, width=None):
        width = WIDTH if width is None else width
        return gate.box_holds(capture, staged, width, below)

    def test_each_answer(self):
        words, parts = LINE.split(" "), textwrap.wrap(LINE, WIDTH - 3, break_on_hyphens=False)
        self.assertGreater(len(parts), 2)
        wrapped, tail = WRAPPED, "› " + "\n  ".join(parts[1:])
        for capture, want in (
                (WRAPPED + FOOT, "exact"), ("old › text\n\n" + wrapped + FOOT, "exact"), (wrapped, "part"),
                (tail + FOOT, "other"), (tail.replace("\n", "   ↑\n") + FOOT, "other"),
                (wrapped + "\n\n  and mine" + FOOT, "part"), (wrapped + "\n\n\n  and mine", "part"),
                (WRAPPED + FOOT.replace("high", "low"), "more"), (wrapped + " and mine" + FOOT, "more"),
                ("› " + " ".join(words[:6]) + FOOT, "part"), ("› my own draft" + FOOT, "other"),
                ("› \x1b[2mAsk Codex to do anything\x1b[22m" + FOOT, "empty"), ("no box here\n", "unread"), ("", "unread"),
                ("› 1. Yes, proceed\n  2. No" + FOOT, "other")):
            self.assertEqual(self.holds(capture), want, capture)

    def test_text_behind_an_empty_row_of_a_short_line(self):
        self.assertEqual(self.holds("› short" + FOOT, "short"), "exact")
        self.assertEqual(self.holds("› short\n\n  and mine" + FOOT, "short"), "more")

    def test_the_rows_below_may_go_and_count(self):
        below = "\n\n  gpt-5.5 high · ~/work · 97% left\n  ← for agents · ? for shortcuts   ⚠ 1 warning · f2 to view\n"
        for now in (below, "\n\n  gpt-5.5 high · ~/work · 96% left\n", "\n\n  gpt-5.5 high · ~/work · 97% left\n  ⚠ 1 warning · f2 to view\n"):
            self.assertEqual(self.holds(WRAPPED + now, below=below), "exact", now)

    def test_the_footer_a_starting_codex_draws_after_its_box_is_no_added_text(self):
        for below in ("", "\n\n  ? for shortcuts\n"):
            self.assertEqual(self.holds(WRAPPED + FOOT, below=below), "exact", repr(below))
            self.assertEqual(self.holds("› short" + FOOT, "short", below=below), "exact", repr(below))
            for added in ("and mine", "gpt-5 · also delete the old logs"):      # the second reads like a footer itself
                self.assertEqual(self.holds("› short\n\n  " + added + FOOT, "short", below=below), "more", repr((below, added)))

    def test_only_our_line_or_what_came_through_of_it_may_be_taken_back(self):
        def ours(box, row=0, foot=FOOT):
            return gate.pane_composer.holds_only("› " + box + foot, gate.CODEX, LINE, row)
        half = len(LINE) // 2
        for box, row in ((LINE, 0), (LINE[:30], 0), (LINE.replace("t", "", 1), 0), (LINE[:40] + LINE[90:], 0), (LINE[:50] + "\n  " + LINE[50:], 1)):
            self.assertTrue(ours(box, row), box)
        for box, row in (("", 0), ("my own draft", 0), (LINE + " and mine", 0), ("x" + LINE, 0), (LINE[:half] + " and mine" + LINE[half:], 0),
                         (LINE[1:half - 10], 0), ("1. Yes, proceed\n  2. No", 0), (LINE, 3), (LINE + "\n\n  and mine", 2), (LINE + "\n\n  and mine", 0),
                         ("\n  " + LINE[:20], 1), ("\n\n  " + LINE, 2)):      # a draft below empty rows
            self.assertFalse(ours(box, row), (box, row))
        self.assertFalse(ours(LINE, foot=""))      # no whole box seen
        for row, want in ((0, 0), (5, 1)):
            with mock.patch.object(sys, "stdin", io.StringIO("› " + LINE + FOOT)):
                self.assertEqual(gate.main(["box-only", "--staged", LINE, "--cursor-row", str(row)]), want)

    def test_a_paste_shown_as_its_length(self):
        long = "x" * 1100
        self.assertEqual(self.holds("› [Pasted Content 1100 chars]" + FOOT, long), "exact")
        self.assertEqual(self.holds("› [Pasted Content 1101 chars]" + FOOT, long), "other")
        self.assertEqual(self.holds("› [Pasted Content 1100 chars][Pasted Content 1100 chars]" + FOOT, long), "other")

    def test_the_command_prints_the_answer(self):
        for capture, want in ((WRAPPED + FOOT, "exact"), ("no box here\n", "unread")):
            with mock.patch.object(gate, "_read_stdin", return_value=capture), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(gate.main(["box-holds", "--staged", LINE, "--below", FOOT, "--width", str(WIDTH)]), 0)
            self.assertEqual(said.getvalue(), want + "\n")


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class WhenEnterIsPressed(unittest.TestCase):
    def send(self, mode, size=(100, 30), runs=1):
        """(the notifier's last exit code, how often Enter reached the program, its log) for one task."""
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            root = Path(d)
            (root / "draw.py").write_text(PROGRAM)
            for sub in ("tasks", "results", "logs", "state"):
                (root / sub).mkdir()
            (root / "tasks/task-1.txt").write_text("task: t\n")
            sock, log = str(root / "s"), root / "enters"
            tmux = ["tmux", "-S", sock, "-f", "/dev/null"]
            subprocess.run([*tmux, "new-session", "-d", "-s", "t", "-n", "core", "-x", str(size[0]), "-y", str(size[1]),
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
                           SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT="1", SUTANDO_NOTIFIER_SUBMIT_RETRIES="3", SUTANDO_NOTIFIER_STAGE_CHECKS="14")
                said = ""
                for _ in range(runs):
                    r = subprocess.run(["/bin/bash", str(REPO / "src/agent/codex/cli/task-notifier.sh"), "--event", "task-1.txt"],
                                       env=env, capture_output=True, text=True, timeout=60)
                    said += r.stderr
                self.screen = subprocess.run([*tmux, "capture-pane", "-p", "-t", "t"], capture_output=True, text=True, timeout=5).stdout
                self.rows = subprocess.run([*tmux, "display-message", "-p", "-t", "t", "#{window_height}"],
                                           capture_output=True, text=True, timeout=5).stdout.strip()
            finally:
                subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=10)
            return r.returncode, len(log.read_text().split()) if log.exists() else 0, said

    def test_its_own_line_is_sent_with_one_enter(self):
        code, enters, said = self.send("send")
        self.assertEqual((code, enters), (0, 1), said)

    def test_a_row_that_stood_below_the_box_before_is_no_added_text(self):
        code, enters, said = self.send("notes")
        self.assertEqual((code, enters), (0, 1), said)

    def test_a_line_that_stays_gets_another_enter(self):
        code, enters, said = self.send("late")
        self.assertEqual((code, enters), (0, 2), said)

    def test_no_enter_when_its_line_is_not_in_the_box(self):
        for mode in ("deaf", "question", "changed", "behind"):
            with self.subTest(mode):
                code, enters, said = self.send(mode)
                self.assertEqual((code, enters), (1, 0), said)
                self.assertIn("not pressing C-m", said)
                self.assertEqual(said.count("typing prompt"), 2 if mode == "deaf" else 1, said)
                if mode in ("changed", "behind"):      # somebody's words: nothing is taken out
                    self.assertIn("and mine", self.screen)

    def test_a_line_that_lost_a_letter_is_taken_back_and_the_next_run_sends_it(self):
        code, enters, said = self.send("loses", runs=2)
        self.assertEqual((code, enters, said.count("took back"), said.count("typing prompt")), (0, 1, 2, 3), said)

    def test_a_window_too_small_for_the_line_grows_while_it_is_sent(self):
        code, enters, said = self.send("short", size=(40, 10))
        self.assertEqual((code, enters, self.rows), (0, 1, "10"), said)

    def test_a_line_drawn_late_is_typed_once(self):
        code, enters, said = self.send("slow")
        self.assertEqual((code, enters, said.count("typing prompt")), (0, 1, 1), said)

    def test_no_further_enter_once_text_was_added(self):
        code, enters, said = self.send("added")
        self.assertEqual(enters, 1, said)
        self.assertIn("not re-pressing C-m", said)


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
