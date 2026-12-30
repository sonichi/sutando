#!/usr/bin/env python3
"""The shared Claude Code sign-in handoff (src/claude_signin_handoff.py) and its process records
(src/detached_login.py), as the core imports them; ag2-sparrow ships byte-identical copies.

- `start` leaves `claude auth login <args>` waiting under a detached supervisor and returns its link only once
  the processes are on record; a second start ends the first; one that prints no link leaves nothing.
- The code goes in through the FIFO: the right one finishes the sign-in, a refused one is told in Claude
  Code's words, anything that is not a code never reaches it, and the sign-in is over either way.
- `give_checked` decides the code under the same lock; END ends exactly the sign-in it looked at.
- The supervisor ends an unfinished sign-in after its wait and deletes the card key; `sweep` removes what an
  ended or aged sign-in left; only a process whose pid AND start time match the record is ever signalled.

Fakes: a shell `claude` in a temp dir. Run: python3 tests/claude-signin-handoff.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import claude_signin_handoff as h
import detached_login as dl

FAKE_CLAUDE = r'''#!/bin/sh
d="$CLAUDE_CONFIG_DIR"
echo "$*" >> "$d/logins"
[ -f "$d/no-link" ] && exit 4
printf 'visit:\n\033[1mhttps://claude.ai/oauth/authorize?code=true&state=s1\033[0m\nPaste code > '
read code || exit 5
[ "$code" = "silent-code#s1" ] && exit 7
[ "$code" = "slow-code#s1" ] && { sleep 5; exit 0; }
[ "$code" = "good-code#s1" ] || { echo "Couldn't log in: That code wasn't accepted."; exit 1; }
touch "$d/signed-in"
exit 0
'''


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = self.tmp / "cfg"
        self.cfg.mkdir()
        self.claude = self.tmp / "claude"
        self.claude.write_text(FAKE_CLAUDE)
        self.claude.chmod(0o755)
        self.env = h.isolated_env({"PATH": "/usr/bin:/bin"}, self.cfg)
        self.wait = self.tmp / "sign-in"
        self.addCleanup(h.cancel, self.wait)

    def start(self, **kw):
        return h.start(self.env, self.wait, str(self.claude), ["--claudeai"], **kw)

    def pids(self):
        return json.loads((self.wait / "pids.json").read_text())

    def gone(self, entry):
        for _ in range(100):
            if not h.born(entry[0]):
                return True
            time.sleep(0.05)
        return False


class Handoff(Base):
    def test_the_right_code_finishes_the_sign_in_and_leaves_nothing(self):
        self.assertEqual(self.start(), "https://claude.ai/oauth/authorize?code=true&state=s1")
        self.assertTrue(h.waiting(self.wait))
        self.assertEqual((self.cfg / "logins").read_text().strip(), "auth login --claudeai")
        self.assertEqual(h.give_code(self.wait, "  good-code#s1\n"), (True, ""))
        self.assertTrue((self.cfg / "signed-in").exists())
        self.assertFalse(self.wait.exists())
        self.assertEqual(h.give_code(self.wait, "good-code#s1"), (False, h.NOT_WAITING))

    def test_a_refused_code_is_told_and_what_is_no_code_never_reaches_it(self):
        self.start()
        for bad in ("", "short", "two words here", "x" * 3000):
            self.assertIn("does not look like", h.give_code(self.wait, bad)[1])
        self.assertTrue(h.waiting(self.wait))
        self.assertEqual(h.give_code(self.wait, "wrong-code#s1"), (False, h.REFUSED_CODE))
        self.assertFalse(h.waiting(self.wait) or self.wait.exists())
        self.start()
        self.assertEqual(h.give_code(self.wait, "silent-code#s1"), (False, h.ENDED))
        self.start()
        self.assertEqual(h.give_code(self.wait, "slow-code#s1", wait_s=0, sleep=lambda s: None),
                         (False, h.NOT_FINISHED))

    def test_give_checked_decides_under_the_lock_and_end_ends_only_that_sign_in(self):
        self.start()
        self.assertEqual(h.give_checked(self.wait, lambda: None), (False, ""))
        self.assertTrue(h.waiting(self.wait))
        claude = self.pids()["claude"]
        self.assertEqual(h.give_checked(self.wait, lambda: h.END), (False, ""))
        self.assertTrue(self.gone(claude))
        self.start()
        self.assertIn("does not look like", h.give_checked(self.wait, lambda: "two words")[1])
        self.assertFalse(self.wait.exists())
        self.start()
        self.assertEqual(h.give_checked(self.wait, lambda: " good-code#s1 "), (True, ""))

    def test_a_second_start_ends_the_first_and_ready_runs_under_the_lock(self):
        self.start()
        first = self.pids()
        seen = []
        other = threading.Thread(target=lambda: seen.append(h.cancel(self.wait)))

        def ready(link, d):
            other.start()
            time.sleep(0.3)
            self.assertEqual(seen, [], "a cancel waits for what belongs to the sign-in")
            (d / "card").write_text("n")
        self.start(ready=ready)
        other.join()
        self.assertEqual(seen, [True])
        self.assertTrue(self.gone(first["claude"]))

        def broken(link, d):
            raise h.Refused("no key")
        with self.assertRaises(h.Refused):
            self.start(ready=broken)
        self.assertFalse(self.wait.exists())

    def test_no_link_no_launch_or_no_record_leaves_nothing_waiting(self):
        (self.cfg / "no-link").write_text("")
        with self.assertRaises(h.Refused) as r:
            self.start()
        self.assertIn("gave no link", str(r.exception))
        with self.assertRaises(h.Refused) as r:
            self.start(popen=mock.Mock(side_effect=OSError("no python")))
        self.assertIn("could not be started (OSError)", str(r.exception))

        def link_only(argv, **kw):
            (self.wait / "out.log").write_text("https://claude.ai/oauth/authorize?abc\n")
        with self.assertRaises(h.Refused):
            self.start(popen=link_only, wait_s=0.5)
        self.assertFalse(self.wait.exists())

    def test_the_supervisor_ends_an_unfinished_sign_in_and_deletes_its_key(self):
        self.wait.mkdir()
        os.mkfifo(str(self.wait / "code"))
        (self.wait / h.SEAL_FILE).write_bytes(b"k" * 32)
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(h.supervise(str(self.wait), str(self.claude), ["--claudeai"], wait_s=0.5), 0)
        self.assertEqual(json.loads((self.wait / "result.json").read_text()), {"exit": "timeout"})
        self.assertFalse((self.wait / h.SEAL_FILE).exists())
        self.assertEqual(h.give_code(self.wait, "good-code#s1"), (False, h.NOT_WAITING))
        self.assertFalse(self.wait.exists())
        self.wait.mkdir()
        os.mkfifo(str(self.wait / "code"))
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(h.supervise(str(self.wait), str(self.claude), [], wait_s=0.3), 0, "no key to delete")

    def test_without_mkfifo_a_start_is_refused_and_an_earlier_sign_in_stays(self):
        self.wait.mkdir()
        (self.wait / "out.log").write_text("an earlier sign-in")
        ran = []
        with mock.patch.object(h, "os", mock.Mock(wraps=os, spec=[n for n in dir(os) if n != "mkfifo"])):
            with self.assertRaisesRegex(h.Refused, "not available on Windows"):
                self.start(popen=lambda *a, **k: ran.append(a))
        self.assertEqual(ran, [])
        self.assertEqual((self.wait / "out.log").read_text(), "an earlier sign-in")

    def test_sweep_removes_what_an_ended_or_aged_sign_in_left(self):
        self.assertFalse(h.sweep(self.wait, 600))
        self.start()
        (self.wait / h.SEAL_FILE).write_bytes(b"k" * 32)
        self.assertFalse(h.sweep(self.wait, 600))
        claude = self.pids()["claude"]
        old = time.time() - 601
        os.utime(self.wait / h.SEAL_FILE, (old, old))
        self.assertTrue(h.sweep(self.wait, 600))
        self.assertTrue(self.gone(claude))
        self.wait.mkdir()
        self.assertTrue(h.sweep(self.wait, 600), "a folder with no process waiting goes")

    def test_the_supervisor_runs_from_this_file_outside_a_package(self):
        argv, env = h._supervisor_argv({"A": "1"})
        self.assertEqual((argv, env), ([sys.executable, str(ROOT / "src" / "claude_signin_handoff.py")], {"A": "1"}))
        r = subprocess.run([sys.executable, str(ROOT / "src" / "claude_signin_handoff.py")], capture_output=True)
        self.assertEqual(r.returncode, 2)


class Records(Base):
    def test_only_the_recorded_process_is_signalled(self):
        other = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(other.kill)
        self.assertEqual(dl.ours([other.pid, "Mon Jan  1 00:00:00 2001"]), 0)
        for bad in (None, [], ["x", "y"], [other.pid, ""]):
            self.assertEqual(dl.ours(bad), 0)
        self.assertFalse(dl.end([other.pid, "Mon Jan  1 00:00:00 2001"]))
        self.assertIsNone(other.poll())
        self.assertEqual(dl.born("nope"), "")
        self.assertTrue(dl.end([other.pid, dl.born(other.pid)]))
        other.wait(10)

    def test_stop_all_ends_a_process_and_its_children(self):
        parent = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; /bin/sleep 30 & wait"])
        self.addCleanup(parent.kill)
        for _ in range(50):
            kids = dl.descendants(parent.pid)
            if kids:
                break
            time.sleep(0.05)
        self.assertTrue(kids)
        entries = [[parent.pid, dl.born(parent.pid)]] + kids
        reaper = threading.Thread(target=parent.wait)
        reaper.start()
        self.assertEqual(dl.stop_all(entries + [None], 2.0), [])
        reaper.join(5)
        self.assertTrue(all(not dl.born(e[0]) or dl.born(e[0]) != e[1] for e in kids))

    def test_a_ps_or_signal_that_fails_ends_nothing(self):
        with mock.patch.object(dl.subprocess, "run", side_effect=OSError("no ps")):
            self.assertEqual((dl.born(1), dl.descendants(1)), ("", []))
            with mock.patch.object(dl, "ours", return_value=1):
                self.assertTrue(dl._running([1, "x"]), "unknown reads as still running")
        with mock.patch.object(dl, "ours", return_value=999999), mock.patch.object(dl.os, "kill", side_effect=OSError):
            self.assertFalse(dl.end([999999, "x"]))

    def test_write_private_and_read_json(self):
        path = self.tmp / "rec.json"
        dl.write_private(path, {"a": 1})
        self.assertEqual((dl.read_json(path), oct(path.stat().st_mode & 0o777)), ({"a": 1}, "0o600"))
        path.write_text("[1]")
        self.assertEqual(dl.read_json(path), {})
        self.assertEqual(dl.read_json(self.tmp / "missing"), {})


if __name__ == "__main__":
    unittest.main()
