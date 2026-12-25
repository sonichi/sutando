#!/usr/bin/env python3
"""apply_claude_tmux_defaults (session-launch.sh, shared by the core and pool workers) keeps tmux from
dropping the terminal features Claude Code's own terminal app uses: Shift+Enter (extended keys) and
OSC 8 hyperlinks. Real tmux on private sockets, no model, no clipboard tool on PATH.

Pinned: Shift+Enter reaches a pane that asks for extended keys as a distinct key, from send-keys and
from a client's bytes; Enter, Escape, arrows, text and paste are byte-identical with and without the
defaults; a pane that asks for no extended keys (a shell, Codex's kitty-only request) is untouched
whatever the key; running the defaults again adds nothing; a tmux that rejects the options does not
stop the rest. Left out on purpose (a server-wide setting cannot be limited to the clients that
support it): RGB, focus-events, set-titles.

Run:  python3 tests/start-cli-tmux-tui-features.test.py
Exit: 0 on pass, 1 on fail.
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import pty
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _helpers.hermetic_env import hermetic_env

REPO = Path(__file__).resolve().parent.parent
LAUNCH = REPO / "src" / "agent" / "claude" / "cli" / "session-launch.sh"
TMUX = os.environ.get("TUI_FEATURES_TMUX") or shutil.which("tmux")
FEATURE = "xterm*:extkeys:hyperlinks"

# Logs every chunk the pane reads as hex, after printing its request (mode switches, an OSC 8 link).
PANE = r"""
import os, sys, tty
log, req = sys.argv[1], sys.argv[2].encode().decode("unicode_escape")
tty.setraw(0)
open(log, "w").close()
os.write(1, req.encode())
while True:
    d = os.read(0, 64)
    if not d:
        break
    with open(log, "a") as f:
        f.write(d.hex() + "\n")
"""
ASKS_EXTENDED = r"\x1b[>4;2m\x1b[>5u"   # what Claude Code sends: modifyOtherKeys 2, kitty flags
ASKS_KITTY_ONLY = r"\x1b[>7u"           # what Codex sends
ASKS_NOTHING = ""
LINK = r"\x1b]8;;http://example.test/\x1b\\LINK\x1b]8;;\x1b\\"
# The keys the repo's own senders type into a pane (Enter, Escape, Up/Down, Space, -l text, paste) plus
# the other plain editing keys.
PLAIN_KEYS = ["Enter", "Escape", "Up", "Down", "Left", "Right", "Home", "End", "Tab", "BSpace", "Space"]
MODIFIED_KEYS = ["S-Enter", "C-c", "C-m", "C-d", "M-Enter", "M-b"]
MOK_SHIFT_ENTER = bytes.fromhex("1b5b32373b323b31337e")  # ESC [ 27 ; 2 ; 13 ~, an outer terminal's Shift+Enter


@unittest.skipUnless(TMUX, "tmux not installed")
class TuiFeatures(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tuifeat-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        bindir = self.dir / "bin"
        bindir.mkdir()
        for name in ("tmux", "grep"):  # no clipboard tool, nothing else
            (bindir / name).symlink_to(TMUX if name == "tmux" else shutil.which("grep"))
        self.bindir = bindir
        self.env = hermetic_env(self.dir / "home", PATH=str(bindir))
        (self.dir / "pane.py").write_text(PANE)
        self.n = 0

    def tmux(self, sock, *args, check=True):
        r = subprocess.run([TMUX, "-S", str(sock), *args], env=self.env, capture_output=True, text=True, timeout=15)
        if check and r.returncode:
            raise AssertionError(f"tmux {args}: {r.stderr}")
        return r.stdout

    def server(self, ask=ASKS_EXTENDED, show="", defaults=False):
        """A private server that already has a sibling window (as the core's does), with the defaults applied
        when asked, then a session whose pane runs the logging program; returns (socket, log)."""
        self.n += 1
        sock, log = self.dir / f"s{self.n}.sock", self.dir / f"pane{self.n}.log"
        subprocess.run([TMUX, "-f", os.devnull, "-S", str(sock), "new-session", "-d", "-s", "base", "/bin/cat"],
                       env=self.env, check=True, timeout=15)
        self.addCleanup(lambda: subprocess.run([TMUX, "-S", str(sock), "kill-server"], env=self.env,
                                               capture_output=True, timeout=15))
        if defaults:
            self.assertEqual(self.apply(sock).returncode, 0)
        # A pane's request for extended keys counts only when the option is already on, so it starts last.
        self.tmux(sock, "new-session", "-d", "-s", "s", "-x", "100", "-y", "30",
                  shlex.join([sys.executable, str(self.dir / "pane.py"), str(log), ask + show]))
        deadline = time.monotonic() + 5
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.4)  # the server reads the pane's mode request before the first key
        return sock, log

    def apply(self, sock, times=1, path=None):
        env = dict(self.env, PATH=str(path or self.bindir))
        script = f'REPO="{REPO}"; TMUX_SOCKET="{sock}"; . "{LAUNCH}"; ' + "apply_claude_tmux_defaults; " * times
        return subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)

    def lines(self, log):
        return log.read_text().split()

    def typed(self, sock, log, keys):
        """The bytes the pane read for each send-keys argument list, by name."""
        out = {}
        for key in keys:
            before = len(self.lines(log))
            self.tmux(sock, "send-keys", "-t", "s", *(key if isinstance(key, tuple) else (key,)))
            deadline = time.monotonic() + 3
            while len(self.lines(log)) == before and time.monotonic() < deadline:
                time.sleep(0.03)
            out[key] = "".join(self.lines(log)[before:])
        return out

    def pasted(self, sock, log, text):
        before = len(self.lines(log))
        self.tmux(sock, "set-buffer", "-b", "tuifeat", text)
        self.tmux(sock, "paste-buffer", "-b", "tuifeat", "-d", "-t", "s")
        deadline = time.monotonic() + 3
        while len(self.lines(log)) == before and time.monotonic() < deadline:
            time.sleep(0.03)
        return "".join(self.lines(log)[before:])

    def client(self, sock, send=(), seconds=3.0):
        """Attach on a pty as an xterm-256color terminal, type `send` chunks, return what tmux wrote to it."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(TMUX, [TMUX, "-S", str(sock), "attach", "-t", "s"], dict(self.env, TERM="xterm-256color"))
        data, start, sent = b"", time.monotonic(), 0
        try:
            while time.monotonic() - start < seconds:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    data += chunk
                if sent < len(send) and time.monotonic() - start > 1.2 + 0.7 * sent:
                    os.write(fd, send[sent])
                    sent += 1
        finally:
            os.kill(pid, 15)
            os.waitpid(pid, 0)
        return data

    # --- Shift+Enter ---

    def test_shift_enter_is_a_distinct_key_for_a_pane_that_asks_for_extended_keys(self):
        plain, plain_log = self.server()
        with_defaults, log = self.server(defaults=True)
        before = self.typed(plain, plain_log, ["Enter", "S-Enter"])
        after = self.typed(with_defaults, log, ["Enter", "S-Enter"])
        self.assertEqual(after["Enter"], before["Enter"])
        self.assertNotEqual(after["S-Enter"], after["Enter"])
        if before["S-Enter"] == before["Enter"]:  # tmux 3.5 and 3.6: the bug the defaults fix
            self.assertEqual(after["S-Enter"], MOK_SHIFT_ENTER.hex())
        else:  # tmux 3.4 already sends it as CSI u; the defaults must not change that
            self.assertEqual(after["S-Enter"], before["S-Enter"])

    def test_shift_enter_typed_in_a_client_reaches_the_pane_distinct(self):
        plain, plain_log = self.server()
        with_defaults, log = self.server(defaults=True)
        self.client(plain, [b"\r", MOK_SHIFT_ENTER])
        self.client(with_defaults, [b"\r", MOK_SHIFT_ENTER])
        enter, shift_enter = self.lines(log)[-2:]
        self.assertEqual(enter, "0d")
        self.assertNotEqual(shift_enter, "0d")
        if self.lines(plain_log)[-1] == "0d":  # tmux 3.5 and 3.6 turn it into Enter without the defaults
            self.assertEqual(shift_enter, MOK_SHIFT_ENTER.hex())
        else:
            self.assertEqual(shift_enter, self.lines(plain_log)[-1])

    def test_plain_keys_text_and_paste_arrive_byte_for_byte_as_before(self):
        plain, plain_log = self.server()
        with_defaults, log = self.server(defaults=True)
        keys = PLAIN_KEYS + [("-l", "ab c"), ("-l", "line one")]
        self.assertEqual(self.typed(with_defaults, log, keys), self.typed(plain, plain_log, keys))
        self.assertEqual(self.pasted(with_defaults, log, "a\nb"), self.pasted(plain, plain_log, "a\nb"))

    def test_a_pane_that_asks_for_no_extended_keys_is_untouched_whatever_the_key(self):
        for ask in (ASKS_NOTHING, ASKS_KITTY_ONLY):
            with self.subTest(ask=ask or "nothing"):
                plain, plain_log = self.server(ask)
                with_defaults, log = self.server(ask, defaults=True)
                keys = PLAIN_KEYS + MODIFIED_KEYS
                self.assertEqual(self.typed(with_defaults, log, keys), self.typed(plain, plain_log, keys))

    # --- hyperlinks ---

    def test_osc8_links_reach_the_client_only_with_the_defaults(self):
        plain, _ = self.server(show=LINK)
        with_defaults, _ = self.server(show=LINK, defaults=True)
        self.assertNotIn(b"\x1b]8;", self.client(plain))
        self.assertIn(b"\x1b]8;id=", self.client(with_defaults))

    # --- one append, nothing else changed ---

    def test_running_the_defaults_again_adds_nothing(self):
        once, _ = self.server()
        thrice, _ = self.server()
        self.assertEqual(self.apply(once).returncode, 0)
        self.assertEqual(self.apply(thrice, times=3).returncode, 0)
        for sock in (once, thrice):
            self.assertEqual(self.tmux(sock, "show-options", "-sv", "terminal-features").split("\n").count(FEATURE), 1)
            self.assertEqual(self.tmux(sock, "show-options", "-sv", "extended-keys").strip(), "on")
        for what in (("show-options", "-sv", "terminal-features"), ("list-keys", "-T", "root"),
                     ("show-options", "-gv", "mouse")):
            self.assertEqual(self.tmux(once, *what), self.tmux(thrice, *what), what)

    def test_an_entry_the_owner_already_has_is_not_added_again(self):
        sock, _ = self.server()
        self.tmux(sock, "set-option", "-sa", "terminal-features", FEATURE)
        self.apply(sock)
        self.assertEqual(self.tmux(sock, "show-options", "-sv", "terminal-features").split("\n").count(FEATURE), 1)

    def test_the_builtin_features_and_the_owners_extended_keys_choice_are_kept(self):
        sock, _ = self.server()
        builtin = self.tmux(sock, "show-options", "-sv", "terminal-features").split("\n")
        self.tmux(sock, "set-option", "-s", "extended-keys", "always")
        self.apply(sock)
        now = self.tmux(sock, "show-options", "-sv", "terminal-features").split("\n")
        self.assertEqual([e for e in now if e != FEATURE], builtin)
        self.assertEqual(self.tmux(sock, "show-options", "-sv", "extended-keys").strip(), "always")

    def test_settings_a_server_wide_option_cannot_make_safe_are_left_alone(self):
        sock, _ = self.server()
        before = {o: self.tmux(sock, "show-options", "-gv", o) for o in ("focus-events", "set-titles")}
        self.apply(sock)
        self.assertEqual({o: self.tmux(sock, "show-options", "-gv", o) for o in before}, before)
        self.assertNotIn("RGB", self.tmux(sock, "show-options", "-sv", "terminal-features"))

    def test_the_existing_defaults_still_apply(self):
        sock, _ = self.server()
        self.apply(sock)
        self.assertEqual(self.tmux(sock, "show-options", "-gv", "mouse").strip(), "on")
        self.assertIn("WheelUpPane", self.tmux(sock, "list-keys", "-T", "root"))

    # --- tmux versions without the options ---

    def test_a_tmux_that_rejects_the_options_does_not_stop_the_defaults(self):
        shim = self.dir / "shim"
        shim.mkdir()
        (shim / "grep").symlink_to(shutil.which("grep"))
        (shim / "tmux").write_text(
            '#!/bin/bash\ncase "$*" in *extended-keys*|*terminal-features*) echo "unknown option" >&2; exit 1;; esac\n'
            f'exec "{TMUX}" "$@"\n')
        (shim / "tmux").chmod(0o755)
        sock, _ = self.server()
        result = self.apply(sock, path=shim)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux(sock, "show-options", "-gv", "mouse").strip(), "on")
        self.assertIn("WheelDownPane", self.tmux(sock, "list-keys", "-T", "root"))
        self.assertEqual(self.tmux(sock, "show-options", "-sv", "extended-keys").strip(), "off")


if __name__ == "__main__":
    unittest.main()
