#!/usr/bin/env python3
"""TerminalSession: the one interface to an agent's terminal, on a real throwaway tmux server.

Run: python3 tests/terminal-session.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import terminal_session as ts  # noqa: E402
import tmux_probe  # noqa: E402

TMUX = tmux_probe.tmux_binary()
HAVE_TMUX = shutil.which(TMUX) is not None


def runner(returncode=0, stderr="", stdout="", calls=None):
    def run(argv, **kw):
        if calls is not None:
            calls.append((argv, kw))
        return SimpleNamespace(returncode=returncode, stderr=stderr, stdout=stdout)
    return run


def refused(argv, **kw):
    raise OSError("no such binary")


class Addressing(unittest.TestCase):
    def test_targets_are_exact_and_an_exact_name_is_not_doubled(self):
        for name in ("core", "=core"):
            t = ts.TerminalSession("/s", name)
            self.assertEqual((t.name, t.target, t.pane_target), ("core", "=core", "=core:"))

    def test_a_name_that_would_address_something_else_is_refused(self):
        for name in ("", "=", "core:0", "core.1"):
            with self.assertRaises(ValueError):
                ts.TerminalSession("/s", name)

    def test_attach_argv(self):
        t = ts.TerminalSession("/s", "core")
        self.assertEqual(t.attach_argv(), ["tmux", "-S", "/s", "attach-session", "-t", "=core"])
        self.assertEqual(t.attach_argv(read_only=True)[-1], "-r")
        self.assertEqual(ts.TerminalSession("/s", "core", tmux="/x/tmux").attach_argv()[0], "/x/tmux")

    def test_shell_line_survives_every_shell(self):
        argv = ["printf", "%s|", "=no-such-command", "it's", "a b"]
        shells = [s for s in ("bash", "zsh") if shutil.which(s)]
        for shell in shells:
            r = subprocess.run([shell, "-c", ts.shell_line(argv)], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, "=no-such-command|it's|a b|"), shell)


class ClientSize(unittest.TestCase):
    def test_the_status_line_is_added_to_the_window(self):
        for status, rows in (("on", 25), ("off", 24), ("2", 26)):
            t = ts.TerminalSession("/s", "core", runner=runner(stdout=f"80 24 {status}\n"))
            self.assertEqual(t.client_size(), (80, rows))

    def test_unread_is_none(self):
        for run in (refused, runner(1), runner(stdout=""), runner(stdout="80 24 odd\n")):
            self.assertIsNone(ts.TerminalSession("/s", "core", runner=run).client_size())


class Unobserved(unittest.TestCase):
    """A terminal that could not be asked is never reported absent, stopped or empty."""

    def test_when_tmux_cannot_run(self):
        t = ts.TerminalSession("/s", "core", runner=refused)
        self.assertIsNone(t.status())
        self.assertIsNone(t.read())
        self.assertEqual((t.start(["true"]), t.stop(), t.send_line("x")), (ts.UNKNOWN, ts.UNKNOWN, 125))

    def test_when_the_server_refuses_the_client(self):
        t = ts.TerminalSession("/s", "core", runner=runner(1, "server exited unexpectedly"))
        self.assertIsNone(t.status())
        self.assertEqual((t.start(["true"]), t.stop()), (ts.UNKNOWN, ts.UNKNOWN))

    def test_a_server_still_exiting_is_asked_again(self):
        answers = iter([(0, ""), (0, ""), (1, "server exited unexpectedly"), (1, "no server running on /s")])
        t = ts.TerminalSession("/s", "core", runner=lambda argv, **kw: runner(*next(answers))(argv, **kw))
        self.assertEqual(t.stop(), ts.STOPPED)

    def test_losing_a_start_race_reads_as_exists(self):
        t = ts.TerminalSession("/s", "core", runner=runner(1, "duplicate session: core"))
        self.assertEqual(t.start(["true"]), ts.EXISTS)


class Sending(unittest.TestCase):
    def test_goes_through_the_shared_sender_and_returns_its_code(self):
        calls = []
        t = ts.TerminalSession("/s", "core", tmux="/x/tmux", runner=runner(5, calls=calls))
        self.assertEqual(t.send_line("hello there", runtime="codex", refuse_if_pending=True), 5)
        argv, kw = calls[0]
        self.assertEqual(argv, ["bash", str(REPO / "scripts/tmux-send-line.sh"), "core", "hello there",
                                "--socket", "/s", "--runtime", "codex", "--refuse-if-pending"])
        self.assertTrue(ts.SEND_LINE.is_file())
        self.assertEqual(kw["env"]["PATH"].split(os.pathsep)[0], "/x")


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class RealTmux(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ts-", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(subprocess.run, [TMUX, "-S", self.sock, "kill-server"], capture_output=True)

    def session(self, name):
        return ts.TerminalSession(self.sock, name)

    def until(self, fn, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.1)
        return False

    def test_start_read_send_stop(self):
        t = self.session("core")
        self.assertIs(t.status(), False)
        self.assertEqual(t.start(["sh", "-c", 'pwd; echo "v=$TS_VAR"; exec cat'], cwd="/",
                                 env=isolated_child_env(TS_VAR="set"), cols=90, rows=20), ts.STARTED)
        self.assertIs(t.status(), True)
        self.assertEqual(t.start(["cat"]), ts.EXISTS)
        self.assertTrue(self.until(lambda: "v=set" in (t.read() or "")), t.read())
        self.assertEqual(t.read().splitlines()[0], "/")
        self.assertEqual(t.send_line("typed line"), 0)
        self.assertTrue(self.until(lambda: (t.read() or "").count("typed line") >= 2), t.read())
        self.assertEqual((t.stop(), t.status(), t.stop()), (ts.STOPPED, False, ts.ABSENT))

    def test_history_reaches_above_the_screen(self):
        t = self.session("core")
        t.start(["sh", "-c", "seq 1 60; exec cat"], cols=80, rows=10)
        self.assertTrue(self.until(lambda: "60" in (t.read() or "")))
        self.assertNotIn("1", t.read().split())
        self.assertIn("1", t.read(history=100).split())

    def test_a_sibling_with_the_same_prefix_is_never_touched(self):
        sib = self.session("core-watcher")
        sib.start(["sh", "-c", "echo sibling; exec cat"])
        t = self.session("core")
        self.assertEqual((t.status(), t.read(), t.stop()), (False, None, ts.ABSENT))
        self.assertEqual(t.send_line("x"), 3)
        self.assertIs(sib.status(), True)


class RawWatch(unittest.TestCase):
    def test_a_bad_session_name_is_a_configuration_error(self):
        cli = REPO / "src" / "runtime-cli" / "sutando-runtime.py"
        done = subprocess.run(
            [sys.executable, str(cli), "task", "watch", "--raw"], capture_output=True, text=True,
            timeout=60, env=isolated_child_env(
                SUTANDO_TMUX_SESSION="core:0", SUTANDO_TMUX_SOCKET="/nonexistent/tmux.sock"))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("SUTANDO_TMUX_SESSION", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(done.stdout, "")


if __name__ == "__main__":
    sys.exit(unittest.main())
