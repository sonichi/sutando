#!/usr/bin/env python3
"""pane_typist against a real throwaway tmux server: what is typed, what is withheld, and who yields to whom.

Run: python3 tests/pane-typist.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import pane_typist as pt  # noqa: E402
import terminal_session as ts  # noqa: E402
import tmux_pane_keys as pane_keys  # noqa: E402
import tmux_probe  # noqa: E402

TMUX = tmux_probe.tmux_binary()
HAVE_TMUX = shutil.which(TMUX) is not None


class Allowed(unittest.TestCase):
    def test_only_one_run_of_printable_text(self):
        for good in ("a", "héllo 世界", "-l", ";", "x" * pt.MAX_TEXT, "👍"):
            self.assertTrue(pt.allowed_text(good), good)
        for bad in ("", "x" * (pt.MAX_TEXT + 1), "a\rb", "a\n", "\x1b[A", "\x03", "\x7f", "\x9b", " ",
                    " ", "\ud800", None, 7, b"a", ["a"]):
            self.assertFalse(pt.allowed_text(bad), repr(bad))

    def test_the_keys_that_end_or_suspend_a_program_are_not_offered(self):
        for name in ("C-d", "C-z", "C-\\", "F1", "M-x", "", "Enter ; kill-server", "enter"):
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
        self.assertEqual(self.session.start(["sh", "-c", self.program], cols=90, rows=20), "started")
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

    def lease(self):
        return self.tmux("show-options", "-pqv", "-t", "=agent:", pane_keys.TYPIST_OPTION)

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
        for name in ("C-d", "C-z", "Enter ; kill-server", "nope", ["Enter"], None, 7):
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
        typist = self.taken()
        held = self.automated("-l", "robot")
        self.assertEqual((held.returncode, "a person is typing" in held.stderr), (pane_keys.BUSY, True))
        self.assertTrue(typist.text("person"))
        typist.release()
        self.assertEqual(self.automated("-l", "robot").returncode, 0)
        self.arrives(b"personrobot")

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
            self.assertFalse(pane_keys.person_typing(self.sock, ["--tmux", TMUX, "-t", "=agent:"]), value)
        self.assertEqual(self.automated("-l", "robot").returncode, 0)
        self.arrives(b"robot")

    def test_taking_waits_for_the_automated_send_in_progress(self):
        with pane_keys.prepare_guard(self.sock).open("ab") as busy:
            self.assertEqual(pane_keys.lock_mutex(busy.fileno()), 0)
            with unittest.mock.patch.object(pt, "TAKE_S", 0.2):
                self.assertFalse(self.session.typist().take())
            self.assertEqual(self.lease(), "")
        self.taken()

    def test_a_session_that_is_gone_is_not_taken(self):
        self.tmux("kill-server")
        self.assertFalse(self.session.typist().take())


if __name__ == "__main__":
    unittest.main()
