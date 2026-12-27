#!/usr/bin/env python3
"""pane_typist against a real throwaway tmux server: what is typed, what is withheld, and who yields to whom.

Run: python3 tests/pane-typist.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import io
import os
import shutil
import pty
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import pane_composer
import pane_typist as pt
import terminal_session as ts
import tmux_pane_keys as pane_keys
import tmux_probe

TMUX = tmux_probe.tmux_binary()
HAVE_TMUX = shutil.which(TMUX) is not None


# The input box of Claude Code, and the keys it cuts text with, `!` first switching it to shell mode.
# Ctrl-T hides a `view`'s box. `late` draws a second after it reads; `busy` reads nothing until a file appears; `deaf` ignores the keys that cut.
BOX = r"""
import os, sys, time, tty
tty.setraw(0)
text, shell, view, sent, how = "", False, False, open(sys.argv[1], "a", buffering=1), sys.argv[2:]
print("up", end="\r\n")
while True:
    if view: print("\x1b[2J\x1b[Hanother view", end="", flush=True)
    glyph = "!" if shell else "\u276f"
    if not view: print("\x1b[2J\x1b[H" + "\r\n".join(["up", "\u2500" * 40, glyph + "\u00a0" + text, "\u2500" * 40, "  \u23f5\u23f5 bypass permissions on"]) + "\x1b[3;%dH" % (3 + len(text)), end="", flush=True)
    while "busy" in how and not os.path.exists(sys.argv[1] + ".go"): time.sleep(0.05)
    read = os.read(0, 4096).decode()
    if "late" in how: time.sleep(1)
    for c in read:
        if c == "\r": sent.write(("!" if shell else "") + text + "\n"); text, shell = "", False
        elif c == "\x14" and "view" in how: view = not view
        elif c == "\x03": sys.exit()
        elif c in "\x15\x7f" and "deaf" in how: pass
        elif c == "\x15": text = ""
        elif c == "\x7f": shell, text = shell and bool(text), text[:-1]
        elif c == "!" and not text: shell = True
        elif c >= " ": text += c
"""


class Allowed(unittest.TestCase):
    def test_only_one_run_of_printable_text(self):
        for good in ("a", "héllo 世界", "-l", ";", "x" * pt.MAX_TEXT, "👍", "👩\u200d💻", "می\u200cخواهم"):
            self.assertTrue(pt.allowed_text(good), good)
        for bad in ("", "x" * (pt.MAX_TEXT + 1), "a\rb", "a\n", "\x1b[A", "\x03", "\x7f", "\x9b", " ",
                    " ", "\ud800", None, 7, b"a", ["a"],
                    "a\u202eb", "a\u200bb", "\ufeff", "\u2066", "\u00ad", "\U000e0041"):
            self.assertFalse(pt.allowed_text(bad), repr(bad))

    def test_the_keys_that_end_or_suspend_a_program_are_not_offered(self):
        for name in ("C-d", "C-s", "C-z", "C-\\", "F1", "M-x", "", "Enter ; kill-server", "enter"):
            self.assertNotIn(name, pt.KEYS)


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class Typing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pt-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock, self.typed = os.path.join(self.dir, "s"), Path(self.dir, "typed")
        self.addCleanup(self.tmux, "kill-server")
        self.session = ts.TerminalSession(self.sock, "agent", tmux=TMUX)
        # Raw and unechoed, so the file holds the exact bytes a program in the pane would read.
        self.program = f"stty raw -echo; echo up; exec cat > {self.typed}"
        self.run_in_pane(self.program)

    def run_in_pane(self, program):
        self.tmux("kill-server")
        self.wait(lambda: self.session.status() is False)
        self.typed.unlink(missing_ok=True)
        self.assertEqual(self.session.start(["sh", "-c", program], cols=90, rows=20), "started")
        self.settle()

    def settle(self):
        self.wait(lambda: "up" in self.tmux("capture-pane", "-p", "-t", "=agent:") and self.typed.exists())

    def tmux(self, *args):
        return subprocess.run([TMUX, "-S", self.sock, *args], capture_output=True, text=True).stdout.strip()

    def wait(self, fn):
        end = time.monotonic() + 10
        while not fn():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.02)

    def arrives(self, data: bytes):
        end = time.monotonic() + 5
        while self.typed.read_bytes() != data and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.typed.read_bytes(), data)

    def taken(self):
        typist = self.session.typist()
        self.assertTrue(typist.take())
        return typist

    def mark(self, pane="=agent:"):
        return self.tmux("show-options", "-pqv", "-t", pane, pane_keys.TYPIST_OPTION)

    def lease(self, pane="=agent:"):
        # One that ended stays as a mark where no input box can be read.
        value = self.mark(pane)
        return value if value and int(value.split(":")[1]) > time.time() else ""

    def automated(self, *keys):
        return subprocess.run(pane_keys.argv(self.sock, "=agent:", *keys, tmux=TMUX),
                              capture_output=True, text=True, timeout=30)

    def test_text_arrives_literally(self):
        typist, sent = self.taken(), ""
        for value in ("plain", "ends with;", ";", "\\;", "-t %0", "--", "'q' \"d\"", "#{pane_id} #(touch x)",
                      "$(id) `id` ~ $HOME", "\\n \\", "héllo 世界 👍", "Enter", "{a} } %if", "x" * pt.MAX_TEXT):
            self.assertTrue(typist.text(value), value)
            sent += value
        self.arrives(sent.encode())

    def test_named_keys(self):
        typist = self.taken()
        for name, data in (("Enter", b"\r"), ("Escape", b"\x1b"), ("Tab", b"\t"), ("BTab", b"\x1b[Z"),
                           ("BSpace", b"\x7f"), ("DC", b"\x1b[3~"), ("Up", b"\x1b[A"), ("Down", b"\x1b[B"),
                           ("Right", b"\x1b[C"), ("Left", b"\x1b[D"), ("PPage", b"\x1b[5~"),
                           ("NPage", b"\x1b[6~"), ("C-c", b"\x03"), ("C-o", b"\x0f")):
            before = self.typed.read_bytes()
            self.assertTrue(typist.key(name), name)
            self.arrives(before + data)

    def test_every_offered_key_is_a_key_tmux_knows(self):
        typist = self.taken()
        for name in sorted(pt.KEYS):
            size = self.typed.stat().st_size
            self.assertTrue(typist.key(name), name)
            self.wait(lambda: self.typed.stat().st_size > size)
            # tmux types a name it does not know as text.
            self.assertFalse(self.typed.read_bytes().endswith(name.encode()), name)

    def test_disallowed_input_raises_and_types_nothing(self):
        typist = self.taken()
        for value in ("a\r", "", None):
            self.assertRaises(ValueError, typist.text, value)
        for name in ("C-d", "C-s", "C-z", "Enter ; kill-server", "nope", ["Enter"], None, 7):
            self.assertRaises(ValueError, typist.key, name)
        self.assertTrue(typist.text("ok"))
        self.arrives(b"ok")

    def test_nothing_is_typed_without_the_lease(self):
        typist = self.session.typist()
        self.assertFalse(typist.text("early"))
        self.assertTrue(typist.take())
        typist.release()
        self.assertFalse(typist.text("late"))
        self.assertFalse(typist.renew())
        self.assertEqual((self.lease(), self.typed.read_bytes()), ("", b""))

    def test_a_program_that_replaced_the_one_taken_is_not_typed_into(self):
        typist = self.taken()
        self.tmux("respawn-pane", "-k", "-t", "=agent:", self.program)
        self.settle()
        self.assertFalse(typist.text("for the old one"))
        self.assertFalse(typist.renew())
        self.assertEqual(self.typed.read_bytes(), b"")

    def test_a_pane_scrolled_back_is_brought_to_its_prompt_first(self):
        typist = self.taken()
        self.tmux("copy-mode", "-t", "=agent:")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=agent:", "#{pane_in_mode}"), "1")
        self.assertTrue(typist.text("seen"))
        self.arrives(b"seen")

    def test_the_newest_holder_has_the_pane_and_the_older_cannot_release_it(self):
        first, second = self.taken(), self.taken()
        self.assertFalse(first.text("first"))
        first.release()
        self.assertTrue(second.text("second"))
        self.arrives(b"second")

    def test_a_lease_that_was_not_renewed_types_nothing(self):
        typist = self.taken()
        with unittest.mock.patch.object(pt.time, "monotonic", return_value=time.monotonic() + pt.LEASE_S):
            self.assertFalse(typist.text("late"))
            self.assertFalse(typist.renew())
        self.assertEqual(self.typed.read_bytes(), b"")

    def test_renewing_moves_the_expiry(self):
        typist = self.taken()
        with unittest.mock.patch.object(pt.time, "time", return_value=time.time() + 20):
            self.assertTrue(typist.renew())
        self.assertGreater(int(self.lease().split(":")[1]), time.time() + pt.LEASE_S + 10)

    def test_automated_sends_wait_for_the_person(self):
        self.box()
        typist = self.taken()
        held = self.automated("-l", "robot")
        self.assertEqual((held.returncode, "a person is typing" in held.stderr), (pane_keys.BUSY, True))
        self.assertTrue(typist.text("person"))
        self.assertTrue(typist.key("Enter"))
        typist.release()
        self.assertEqual(self.session.send_line("robot"), 0)
        self.arrives(b"person\nrobot\n")

    def box(self, how=""):
        path = Path(self.dir, "box.py")
        path.write_text(BOX)
        self.run_in_pane(f"exec '{sys.executable}' {path} {self.typed} {how}")

    def screen(self):
        return self.tmux("capture-pane", "-p", "-t", "=agent:")

    def leave(self, *texts, release=True):
        typist = self.taken()
        for text in texts:
            self.assertTrue(typist.text(text))
        self.wait(lambda: texts[-1] in self.screen())
        if release:
            typist.release()
        return typist

    def wait_out(self):
        [since] = pane_keys.guard_path(self.sock).glob("typist-left-*")
        since.write_text(" ".join([str(time.time() - pane_keys.LEFT_S - 1), *since.read_text().split()[1:]]))

    def test_an_automated_line_never_joins_or_sends_what_a_person_left(self):
        self.box()
        for texts, shown in ((("draft",), "draft"), (("!", "rm it"), "rm it")):
            self.typed.write_text("")
            self.leave(*texts)
            self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
            for keys in (["Enter"], ["-l", "robot"]):
                self.assertEqual(self.automated(*keys).returncode, pane_keys.BUSY)
            self.assertEqual(self.automated("Escape").returncode, 0, "stopping a turn does not wait")
            self.assertIn(shown, self.screen())
            self.assertEqual(self.typed.read_text(), "")
            self.wait_out()
            self.assertEqual(self.session.send_line("robot"), 0)
            self.arrives(b"robot\n")
            self.assertEqual(self.mark(), "")

    def test_text_drawn_after_the_turn_ended_is_still_seen(self):
        self.box("late")
        typist = self.taken()
        self.assertTrue(typist.text("rm x "))
        typist.release()
        self.assertNotIn("rm x", self.screen())
        self.assertEqual(self.automated("Enter").returncode, pane_keys.BUSY)
        self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
        self.assertEqual((self.typed.read_text(), "rm x" in self.screen()), ("", True))

    def test_text_a_program_has_not_read_yet_is_not_taken_for_none(self):
        self.box("busy")
        typist = self.taken()
        self.assertTrue(typist.text("rm x "))
        typist.release()
        self.wait_out()
        self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
        Path(f"{self.typed}.go").touch()
        self.wait(lambda: "rm x" in self.screen())
        self.assertEqual((self.session.send_line("robot"), self.typed.read_text()), (pane_keys.BUSY, ""))

    def test_an_empty_line_is_seen_twice_before_a_key_goes(self):
        self.box()
        self.taken().release()
        self.assertEqual(self.automated("Enter").returncode, pane_keys.BUSY)
        self.assertEqual(self.session.send_line("robot"), 0, "a line waits for the second look by itself")
        self.arrives(b"robot\n")
        self.assertEqual(self.mark(), "")

    def held_for_good(self, text):
        """Three automated keys, each after the longest wait, change nothing on the screen and get nowhere."""
        shown = self.screen()
        self.assertEqual(self.automated("Enter").returncode, pane_keys.BUSY)
        for _ in range(pane_keys.STUCK_TRIES):
            self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [])
            self.wait_out()
            r = self.automated("Enter")
            self.assertEqual((r.returncode, "no input box" in r.stderr, text in r.stderr), (pane_keys.BUSY, True, False))
        self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
        self.assertEqual((self.screen(), pane_keys.stuck_panes(self.sock, tmux=TMUX)), (shown, ["%0"]))

    def test_text_left_at_a_shell_prompt_is_never_added_to_or_run(self):
        for shell in ("bash --norc --noprofile", "zsh -f", "zsh -f -o vi"):
            if not shutil.which(shell.split()[0]):
                continue
            with self.subTest(shell=shell):
                self.typed.touch()
                self.tmux("kill-server")
                self.wait(lambda: self.session.status() is False)
                self.assertEqual(self.session.start(["env", "PS1=up> ", *shell.split()], cols=90, rows=20, cwd=self.dir), "started")
                self.wait(lambda: "up>" in self.screen())
                typist = self.taken()
                self.assertTrue(typist.text("touch HIT \\"))
                self.assertTrue(typist.key("Escape" if "vi" in shell else "Enter"))
                self.wait(lambda: "HIT" in self.screen())
                time.sleep(0.5)
                typist.release()
                self.held_for_good("HIT")
                self.assertEqual([p.name for p in Path(self.dir).glob("*HIT*")], [])

    def test_text_behind_another_view_is_never_sent(self):
        self.box("late view")
        self.leave("draft")
        self.tmux("send-keys", "-t", "=agent:", "C-t")
        self.wait(lambda: "another view" in self.screen())
        self.held_for_good("draft")
        self.tmux("send-keys", "-t", "=agent:", "C-t")
        self.wait(lambda: "draft" in self.screen())
        self.assertEqual((self.automated("Enter").returncode, self.typed.read_text()), (pane_keys.BUSY, ""))

    def test_text_taller_than_the_pane_under_a_wrapper_shell_is_never_sent(self):
        path = Path(self.dir, "box.py")
        path.write_text(BOX)
        self.run_in_pane(f"'{sys.executable}' {path} {self.typed} deaf; :")
        typist = self.taken()
        for _ in range(2):
            self.assertTrue(typist.text("x" * 1000))
        self.wait(lambda: self.screen().count("─" * 40) == 1)
        typist.release()
        self.held_for_good("xxx")
        self.assertEqual(self.typed.read_text(), "")

    def test_a_held_pane_can_be_stopped_and_started_again(self):
        # What the launcher does: /exit is refused, that reads as a person's doing, and the kill goes through.
        self.tmux("new-session", "-d", "-s", "other", "exec cat")
        typist = self.taken()
        typist.release()
        self.held_for_good("draft")

        def fenced(action):
            return subprocess.run(pane_keys.fence_argv(self.sock, typist._pane, "1", action, tmux=TMUX),
                                  capture_output=True, timeout=30).returncode
        self.assertEqual(fenced(f"send-keys -t {typist._pane} /exit Enter"), pane_keys.BUSY)
        self.assertTrue(pane_keys.person_typing(self.sock, ["--tmux", TMUX, "-t", typist._pane]))
        self.assertEqual(fenced("kill-session -t =agent"), 0)
        self.assertIs(self.session.status(), False)
        self.assertEqual(self.session.start(["sh", "-c", self.program], cols=90, rows=20), "started")
        self.settle()
        self.assertEqual((self.automated("-l", "robot").returncode, pane_keys.stuck_panes(self.sock, tmux=TMUX)), (0, []))

    def test_a_program_started_again_is_not_held(self):
        self.box("view")
        self.leave("draft")
        self.tmux("send-keys", "-t", "=agent:", "C-t")
        self.wait(lambda: "another view" in self.screen())
        self.held_for_good("draft")
        self.tmux("respawn-pane", "-k", "-t", "=agent:", self.program)  # shows no box at all
        self.settle()
        self.assertFalse(pane_keys.person_typing(self.sock, ["--tmux", TMUX, "-t", "=agent:"]))
        self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [])
        self.assertEqual(self.automated("-l", "robot").returncode, 0)

    def test_a_program_its_wrapper_starts_again_is_not_held_once_its_box_shows(self):
        path = Path(self.dir, "box.py")
        path.write_text(BOX)
        self.run_in_pane(f"while :; do '{sys.executable}' {path} {self.typed} view; sleep 1; done")
        self.leave("draft")
        self.tmux("send-keys", "-t", "=agent:", "C-t")
        self.wait(lambda: "another view" in self.screen())
        self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
        self.tmux("send-keys", "-t", "=agent:", "C-c")
        self.wait(lambda: "❯" in self.screen())
        self.assertEqual(self.session.send_line("robot"), 0)
        self.wait(lambda: self.typed.read_text() == "robot\n")

    def test_text_that_stays_after_several_tries_is_reported_and_never_sent(self):
        self.box("deaf")
        self.leave("draft")
        for tries in range(pane_keys.STUCK_TRIES):
            self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [])
            self.wait_out()
            r = self.automated("Enter")
            self.assertEqual((r.returncode, "could not be cut" in r.stderr, "draft" in r.stderr), (pane_keys.BUSY, True, False))
        self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), ["%0"])
        self.assertEqual(self.typed.read_text(), "")
        typist = self.taken()
        self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [], "a person has it in hand")
        typist.key("Enter")
        typist.release()
        self.assertEqual(self.session.send_line("robot"), 0)
        self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [])

    def settled(self):
        # In this process, as line-lock.sh asks it before each automated line.
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "argv", ["x", "settle-line", self.sock, "=agent:"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            return pane_keys._main(), out.getvalue()

    def test_what_is_asked_before_each_automated_line(self):
        self.box()
        self.assertEqual(self.settled(), (0, ""), "no person has typed here")
        self.taken().release()
        began = time.time()
        self.assertEqual(self.settled(), (0, ""))
        self.assertGreater(time.time() - began, pane_keys.SETTLE_S - 1)
        self.leave("draft")
        self.assertEqual(self.settled(), (pane_keys.BUSY, ""))
        self.wait_out()
        with unittest.mock.patch.object(pane_keys, "wait_line", return_value=False):
            self.assertEqual(self.settled(), (pane_keys.BUSY, ""), "another sender has the socket")
        with unittest.mock.patch.object(pane_keys, "acquire_guard", return_value=pane_keys.UNCERTAIN):
            self.assertEqual(self.settled(), (0, ""), "the key send refuses a fenced socket itself")
        hold = os.path.join(self.dir, "hold")
        Path(hold).touch()
        with unittest.mock.patch.dict(os.environ, {pane_keys.HOLD_ENV: hold}):
            self.assertEqual(self.settled(), (0, ""), "and a held input")
        self.assertIn("draft", self.screen())
        rc, said = self.settled()
        self.assertEqual((rc, "cut 5 characters" in said, self.mark()), (0, True, ""))

    def test_what_a_key_is_told_while_a_finished_turn_is_in_the_way(self):
        self.box("busy")
        typist = self.taken()
        self.assertTrue(typist.text("rm x "))
        typist.release()

        def told(*keys):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                return pane_keys._wait_for_person(self.sock, ["--tmux", TMUX, "-t", "=agent:", "--", *keys]), err.getvalue()
        self.assertEqual(told("Escape"), (0, ""))
        rc, said = told("Enter")
        self.assertEqual((rc, "nothing sent" in said), (pane_keys.BUSY, True))
        self.wait_out()
        rc, said = told("Enter")
        self.assertEqual((rc, "does not read its keyboard" in said), (pane_keys.BUSY, True))

    def test_an_unreadable_record_starts_the_clock_again(self):
        self.taken().release()
        [since] = pane_keys.guard_path(self.sock).glob("typist-left-*")
        since.write_text("not a record")
        self.assertEqual(pane_keys.stuck_panes(self.sock, tmux=TMUX), [])
        self.assertEqual(self.settled(), (pane_keys.BUSY, ""))
        self.wait_out()
        rc, said = self.settled()
        self.assertEqual((rc, "no input box" in said), (pane_keys.BUSY, True))
        self.assertIsNone(pane_keys._pane_run(self.sock, ["--tmux", os.path.join(self.dir, "none")])("x"))
        self.assertFalse(tmux_probe.tty_unread(os.path.join(self.dir, "none")))

    def test_a_bare_automated_key_cuts_it_too_and_says_so_without_the_text(self):
        self.box()
        self.leave("draft")
        self.wait_out()
        r = self.automated("Enter")
        self.assertEqual((r.returncode, "cut 5 characters" in r.stderr, "draft" in r.stderr), (0, True, False), r.stderr)
        self.arrives(b"\n")

    def test_the_wait_starts_again_when_the_text_changes_or_a_person_returns(self):
        self.box()
        self.leave("draft")
        self.wait_out()
        self.tmux("send-keys", "-t", "=agent:", "-l", " more")  # at the computer itself
        self.wait(lambda: "draft more" in self.screen())
        self.assertEqual(self.automated("Enter").returncode, pane_keys.BUSY)
        self.wait_out()
        typist = self.taken()
        self.assertTrue(typist.key("Enter"))
        self.arrives(b"draft more\n")
        typist.release()
        self.assertEqual((self.session.send_line("robot"), self.mark()), (0, ""))

    def test_a_lease_that_lapsed_with_text_left_holds_senders_too(self):
        self.box()
        self.leave("draft", release=False)
        self.tmux("set-option", "-p", "-t", "=agent:", pane_keys.TYPIST_OPTION, f"{'a' * 32}:{int(time.time()) - 1}")
        self.assertTrue(pane_keys.person_typing(self.sock, ["--tmux", TMUX, "-t", "=agent:"]))
        self.assertEqual(self.session.send_line("robot"), pane_keys.BUSY)
        self.wait_out()
        self.assertEqual(self.session.send_line("robot"), 0)
        self.arrives(b"robot\n")

    def test_text_that_cannot_be_cut_is_never_sent(self):
        self.box()
        self.leave("draft")
        self.wait_out()
        with unittest.mock.patch.object(pane_keys, "_left", return_value="draft"):
            rc, said = pane_keys.settle_line(self.sock, "=agent:")
        self.assertEqual((rc, "could not be cut" in said), (pane_keys.BUSY, True))

    def test_a_screen_tmux_does_not_show_is_not_taken_for_an_empty_one(self):
        self.assertEqual(pane_keys.settle_left(self.sock, lambda *a: None, "%0", "a:1")[:2], (pane_keys.BUSY, ""))

    def test_the_input_box_is_read_for_either_program(self):
        rule, model = "─" * 9, "\n  gpt-6 default · /work"
        for want, shown in (
                ("", f"{rule}\n\x1b[38;5;246m❯\u00a0\x1b[39m\n{rule}\n  footer"), ("a  b", f"{rule}\n❯ a\n  b\n{rule}"),
                ("!ls", f"{rule}\n\x1b[38;5;246m!\u00a0\x1b[39mls\n{rule}\n  ! for shell mode"), ("!", f"{rule}\n! \n{rule}"),
                ("", "\x1b[1m›\x1b[0m \x1b[2mAsk Codex\x1b[0m" + model), ("a", "› a" + model), ("!ls", "! ls" + model),
                ("a", "› a\n\n  ⌃c quit"), ("1. a", "› 1. a" + model), ("/m", "› /model  choose\n\n› /m" + model),
                (None, "› 1. Yes\n  2. No\n\n  Press enter to confirm"), (None, f"{rule}\n Trust?\n ❯ 1. Yes\n{rule}"),
                (None, "$ ls"), (None, "")):
            self.assertEqual(pane_composer.box_text(shown), want, shown)

    def test_a_send_to_another_pane_does_not_wait(self):
        self.taken()
        self.tmux("new-session", "-d", "-s", "other", "exec cat")
        r = subprocess.run(pane_keys.argv(self.sock, "=other:", "-l", "robot", tmux=TMUX), capture_output=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0)

    def test_a_lease_nobody_can_hold_does_not_stop_automated_sends(self):
        now, token = int(time.time()), "a" * 32
        for value in (f"{token}:{now - 1}", f"{token}:{now + 10 * pane_keys.TYPIST_MAX_S}", "junk",
                      f"{token}:", f"short:{now + 20}"):
            self.tmux("set-option", "-p", "-t", "=agent:", pane_keys.TYPIST_OPTION, value)
            self.assertFalse(pane_keys._typist(self.sock, ["--tmux", TMUX, "-t", "=agent:"])[1], value)
        self.assertEqual(self.automated("-l", "robot").returncode, 0)
        self.arrives(b"robot")

    def test_taking_waits_for_the_automated_send_in_progress(self):
        with pane_keys.prepare_guard(self.sock).open("ab") as busy:
            self.assertEqual(pane_keys.lock_mutex(busy.fileno()), 0)
            with unittest.mock.patch.object(pt, "TAKE_S", 0.2):
                self.assertFalse(self.session.typist().take())
            self.assertEqual(self.lease(), "")
        self.taken()

    def test_control_never_lands_between_an_automated_line_and_its_enter(self):
        # Echoing and line by line, with Codex's prompt: that sender pauses before its Enter.
        self.run_in_pane(f"echo up; printf '› '; exec cat > {self.typed}")
        codes = []
        sender = threading.Thread(target=lambda: codes.append(self.session.send_line("AUTOMATED", runtime="codex")))
        sender.start()
        self.wait(lambda: "AUTOMATED" in self.tmux("capture-pane", "-p", "-t", "=agent:"))
        typist = self.taken()
        self.assertTrue(typist.text("person"))
        self.assertTrue(typist.key("Enter"))
        sender.join(30)
        self.assertEqual(codes, [0])
        self.arrives(b"AUTOMATED\nperson\n")

    def test_taking_is_refused_when_an_automated_line_stays_open(self):
        with pane_keys.line_lock_path(self.sock, "agent").open("ab") as line:
            self.assertTrue(pane_keys.wait_line(line.fileno(), 0))
            with unittest.mock.patch.object(pt, "TAKE_S", 0.2):
                self.assertFalse(self.session.typist().take())
            self.assertEqual(self.lease(), "")
        self.taken()

    def test_typed_text_is_in_no_log_argument_or_buffer(self):
        master, slave = pty.openpty()
        viewer = subprocess.Popen([TMUX, "-S", self.sock, "attach", "-r", "-t", "=agent"], stdin=slave, stdout=slave,
                                  stderr=slave, env={**os.environ, "TERM": "xterm"})
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(viewer.wait)
        self.addCleanup(viewer.kill)
        self.wait(lambda: self.tmux("list-clients"))
        argvs = []

        def runner(argv, **kw):
            argvs.append(argv)
            return subprocess.run(argv, **kw)
        self.session._runner = runner
        typist = self.taken()
        self.assertTrue(typist.text("ZQ-SECRET"))
        self.arrives(b"ZQ-SECRET")
        logged = self.tmux("show-messages", "-t", self.tmux("list-clients", "-F", "#{client_name}"))
        self.assertIn("paste-buffer", logged, "the log is there to read")
        self.assertNotIn("ZQ-SECRET", logged + repr(argvs))
        self.assertEqual(self.tmux("list-buffers"), "")

    def test_withheld_text_is_not_left_in_a_buffer(self):
        typist = self.taken()
        self.tmux("set-option", "-pu", "-t", "=agent:", pane_keys.TYPIST_OPTION)
        self.assertFalse(typist.text("ZQ-SECRET"))
        self.assertEqual((self.tmux("list-buffers"), self.typed.read_bytes()), ("", b""))

    def test_text_is_not_marked_as_a_paste(self):
        self.run_in_pane(f"printf '\\033[?2004h'; {self.program}")
        self.assertTrue(self.taken().text("plain"))
        self.arrives(b"plain")

    def test_nothing_is_typed_once_the_clock_on_the_wall_passed_the_lease(self):
        # As after a sleep: the holder's own monotonic clock did not move.
        typist = self.taken()
        typist._lease = f"{typist._token}:{int(time.time()) - 1}"
        self.tmux("set-option", "-p", "-t", "=agent:", pane_keys.TYPIST_OPTION, typist._lease)
        self.assertFalse(typist.text("person"))
        self.assertFalse(typist.renew())
        self.assertEqual(self.typed.read_bytes(), b"")

    def test_a_program_a_wrapper_shell_starts_next_is_not_typed_into(self):
        first = Path(self.dir, "first")
        self.run_in_pane(f"stty raw -echo; echo up; sh -c 'echo $$ > {first}; exec cat'; exec cat > {self.typed}"
                         .replace("echo up;", f"touch {self.typed}; echo up;"))
        self.wait(lambda: first.exists() and first.read_text().strip())
        typist = self.taken()
        self.assertTrue(typist.key("Left"), "while the first runs")
        os.kill(int(first.read_text()), 15)
        self.wait(lambda: not pt._alive(int(first.read_text())))
        self.assertFalse(typist.text("rm -rf x"))
        self.assertFalse(typist.renew())
        time.sleep(0.2)
        self.assertEqual(self.typed.read_bytes(), b"")

    def test_programs_reads_through_shells_only(self):
        def ps(*rows):
            return lambda *a, **k: subprocess.CompletedProcess(a, 0, "\n".join(rows) + "\n")
        wrapper, inner = "10 1 10 10 /bin/sh", "11 10 10 10 claude"
        self.assertEqual(pt.programs(10, "/dev/ttys1", run=ps(wrapper, inner, "12 11 10 10 node")), [11])
        self.assertEqual(pt.programs(10, "ttys1", run=ps("10 1 10 11 -zsh", "11 10 11 11 vim", "12 10 12 11 bg")), [11])
        self.assertEqual(pt.programs(10, "ttys1", run=ps("10 1 10 10 -zsh")), [10], "a shell at its prompt")
        self.assertEqual(pt.programs(10, "ttys1", run=ps("10 1 10 10 claude", "11 10 10 10 sh")), [10])
        for unread in (ps(), ps("junk")):
            self.assertEqual(pt.programs(10, "ttys1", run=unread), [])
        self.assertTrue(pt._alive(1), "another user's process is alive, not gone")

    def test_control_ends_when_the_session_shows_another_pane(self):
        for look_away in (("new-window", "-t", "=agent:", "exec cat"), ("split-window", "-t", "=agent:", "exec cat")):
            typist = self.taken()
            pane = typist._pane
            self.tmux(*look_away)
            self.assertFalse(typist.text("unseen"), look_away)
            self.assertFalse(typist.renew())
            typist.release()
            self.assertEqual(self.lease(pane), "")
            self.tmux("kill-pane", "-t", "=agent:")
        self.assertEqual(self.typed.read_bytes(), b"")

    def test_synchronized_panes_are_not_typed_into(self):
        typist = self.taken()
        self.tmux("set-option", "-w", "-t", "=agent:", "synchronize-panes", "on")
        self.assertFalse(typist.key("Enter"))
        typist.release()
        self.assertFalse(self.session.typist().take())
        self.assertEqual((self.lease(), self.typed.read_bytes()), ("", b""))

    def test_a_respawned_pane_is_given_back(self):
        typist = self.taken()
        self.tmux("respawn-pane", "-k", "-t", "=agent:", self.program)
        self.settle()
        typist.release()
        self.assertEqual(self.lease(), "")

    def test_a_fenced_action_that_types_waits_and_one_that_ends_the_session_does_not(self):
        typist = self.taken()
        self.assertTrue(typist.text("draft "))

        def fenced(action):
            return subprocess.run(pane_keys.fence_argv(self.sock, typist._pane, "1", action, tmux=TMUX),
                                  capture_output=True, timeout=30).returncode
        self.assertEqual(fenced(f"copy-mode -q -t {typist._pane} ; send-keys -t {typist._pane} /exit Enter"),
                         pane_keys.BUSY)
        self.arrives(b"draft ")
        self.assertEqual(fenced("kill-session -t =agent"), 0)
        self.assertIs(self.session.status(), False)

    def test_a_lease_rewritten_for_ever_stops_automated_sends_for_one_turn_only(self):
        def forge(who):
            self.tmux("set-option", "-p", "-t", "=agent:", pane_keys.TYPIST_OPTION, f"{who * 32}:{int(time.time()) + 60}")
        forge("a")
        self.assertEqual(self.automated("-l", "one").returncode, pane_keys.BUSY)
        [since] = pane_keys.guard_path(self.sock).glob("typist-since-*")
        since.write_text(str(time.time() - pane_keys.TYPIST_TURN_S - 1))
        forge("b")
        self.assertEqual(self.automated("-l", "two").returncode, 0)
        self.taken()
        self.assertEqual(self.automated("-l", "three").returncode, pane_keys.BUSY, "a person's own turn counts afresh")
        self.arrives(b"two")

    def test_a_persons_turn_ends_before_automated_sends_stop_waiting_for_it(self):
        typist = self.taken()
        typist._turn_ends = time.monotonic()
        self.assertFalse(typist.renew())

    def test_who_is_typing_decides_whether_a_send_may_go(self):
        args = ["--tmux", TMUX, "-t", "=agent:", "--", "Enter"]

        def may(args=args):
            with contextlib.redirect_stderr(io.StringIO()):
                return pane_keys._wait_for_person(self.sock, args)
        since = pane_keys._held_since(self.sock, "%0")
        self.assertEqual((may(), may(["--tmux", TMUX, "-t", "=nosuch:"])), (0, 0))
        typist = self.taken()
        self.assertEqual((may(), may(), since.exists()), (pane_keys.BUSY, pane_keys.BUSY, True))
        since.write_text(str(time.time() - pane_keys.TYPIST_TURN_S - 1))
        self.assertEqual(may(), 0)
        since.write_text("not a time")
        self.assertEqual(may(), pane_keys.BUSY)
        typist.release()
        self.assertEqual((may(), since.exists()), (pane_keys.BUSY, False))
        self.wait_out()
        self.assertEqual(may(), pane_keys.BUSY)
        with unittest.mock.patch.object(pane_keys.subprocess, "run", side_effect=subprocess.TimeoutExpired("tmux", 2)):
            self.assertEqual(may(), 124)
        with unittest.mock.patch.object(pane_keys.subprocess, "run", side_effect=OSError):
            self.assertEqual(may(), 0, "the send itself reports a tmux that cannot run")

    def test_a_send_run_here_is_refused_before_it_makes_a_ticket(self):
        self.taken()
        for args in (["--tmux", TMUX, "-t", "%0", "--", "Enter"], ["--tmux", TMUX, "-t", "%0", "--fence", "1", "send-keys x"]):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(pane_keys.run_guarded(self.sock, args), pane_keys.BUSY)
        self.assertFalse((pane_keys.guard_path(self.sock) / "pending.json").exists())

    def test_the_shell_senders_take_the_same_line_lock(self):
        def main(*argv):
            with unittest.mock.patch.object(sys, "argv", ["x", *argv]), contextlib.redirect_stderr(io.StringIO()):
                return pane_keys._main()
        path = str(pane_keys.line_lock_path(self.sock, "=a/gent x"))
        sourced = f'. "{REPO}/src/line-lock.sh"; hold_line "{sys.executable}" "{self.sock}" "a/gent x" 0; echo $?; '
        for then, free in (("cat", False), ("drop_line; cat", True)):
            shell = subprocess.Popen(["bash", "-c", sourced + then], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            self.assertEqual(shell.stdout.readline(), "0\n")
            with open(path, "ab") as line:
                self.assertIs(pane_keys.wait_line(line.fileno(), 5 if free else 0), free)
            shell.communicate("")
        with open(path, "ab") as mine, open(path, "ab") as other:
            self.assertEqual(main("line-lock", self.sock, str(mine.fileno()), "0"), 0)
            self.assertEqual(main("line-lock", self.sock, str(other.fileno()), "0"), pane_keys.BUSY)

    def test_a_tmux_that_does_not_say_who_is_typing_gets_no_keys(self):
        log, fake = Path(self.dir, "log"), Path(self.dir, "tmux")
        fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in *display-message*) exec sleep 20;; esac\n')
        fake.chmod(0o755)
        r = subprocess.run(pane_keys.argv(os.path.join(self.dir, "x"), "=agent:", "Enter", tmux=str(fake)),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, "nothing sent" in r.stderr), (124, True), r.stderr)
        self.assertNotIn("send-keys", log.read_text())

    def test_a_session_that_is_gone_is_not_taken(self):
        self.assertFalse(ts.TerminalSession(self.sock, "other", tmux=TMUX).typist().take())
        self.tmux("kill-server")
        self.assertFalse(self.session.typist().take())

    def test_a_pane_whose_program_cannot_be_told_is_not_taken(self):
        with unittest.mock.patch.object(pt, "programs", return_value=[]):
            self.assertFalse(self.session.typist().take())
        self.assertEqual(self.lease(), "")


if __name__ == "__main__":
    unittest.main()
