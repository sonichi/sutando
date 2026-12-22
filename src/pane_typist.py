"""A person's turn at an agent's keyboard: a short lease on one pane that holds automated senders back.

The lease is a tmux user option on the pane. `tmux_pane_keys` reads it before every automated send and
answers BUSY while it is live. It is taken under the line lock, so never between an automated line and its
Enter. Each key is sent by one server command that first checks that the lease is this holder's and has not
passed its wall-clock expiry, and that the pane is still the session's active one, on its own (not
synchronized) and the same process. If that process is a shell running a program, the program is checked
too, just before. A holder that dies stops renewing and the lease lapses. Reached through
`TerminalSession.typist()`.
"""
from __future__ import annotations

import os
import secrets
import subprocess
import time
import unicodedata

import tmux_pane_keys as pane_keys

LEASE_S, RENEW_S = 30, 10
# A command may take COMMAND_S, so none starts with less than that left on the lease.
COMMAND_S, MARGIN_S = 2.0, 3.0
# How long to wait for an automated line to finish.
TAKE_S = 5.0
# By then the program has drawn the last key.
DRAWN_S = 0.3
MAX_TEXT = 1024
WITHHELD = "WITHHELD"
# Ctrl-D and Ctrl-Z are left out: they end or suspend the program, which is not a way to talk to it.
KEYS = frozenset(["Enter", "Escape", "Tab", "BTab", "BSpace", "DC", "Up", "Down", "Left", "Right",
                  "Home", "End", "PPage", "NPage", *(f"C-{c}" for c in "abcefghijklmnopqrstuvwxy")])
# Invisible, but emoji and some scripts are spelled with them.
JOINERS = "‌‍"
SHELLS = frozenset(["sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"])


def allowed_text(value) -> bool:
    """One run of text a person can see: no control character or line break, so it can never act as a key,
    and no invisible formatting, so what runs is what was shown."""
    return (isinstance(value, str) and 0 < len(value) <= MAX_TEXT
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") and c not in JOINERS
                        for c in value))


def programs(pid: int, tty: str, *, run=subprocess.run) -> "list[int]":
    """What has the keyboard: `pid`, or while it is a shell, what that shell runs in the foreground.
    [] when it cannot be told."""
    try:
        r = run(["ps", "-o", "pid=,ppid=,pgid=,tpgid=,comm=", "-t", tty.removeprefix("/dev/")],
                capture_output=True, text=True, timeout=COMMAND_S)
        rows = {}
        for line in r.stdout.splitlines():
            child, parent, group, front, name = line.split(None, 4)
            rows[int(child)] = (int(parent), group == front, os.path.basename(name).lstrip("-"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    found = [pid] if pid in rows else []
    while len(found) == 1 and rows[found[0]][2] in SHELLS:
        inner = [child for child, (parent, front, _) in rows.items() if parent == found[0] and front]
        if not inner:
            break
        found = inner
    return found


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _all(*terms: str) -> str:
    out = terms[-1]
    for term in reversed(terms[:-1]):
        out = "#{&&:%s,%s}" % (term, out)
    return out


class Typist:
    """One holder's lease. False from any method means nothing was typed and the lease is not to be used."""

    def __init__(self, session):
        self._session, self._token = session, secrets.token_hex(16)
        self._pane, self._pid, self._programs = "", "", []
        self._lease, self._until, self._turn_ends = "", 0.0, 0.0

    def take(self) -> bool:
        """Take the pane, from another person too, once the automated line in progress has its Enter.
        False, holding nothing, when that takes longer than TAKE_S."""
        give_up = time.monotonic() + TAKE_S
        try:
            with pane_keys.line_lock_path(self._session.socket, self._session.name).open("ab") as line:
                if not pane_keys.wait_line(line.fileno(), TAKE_S):
                    return False
                with pane_keys.prepare_guard(self._session.socket).open("ab") as mutex:
                    while pane_keys.lock_mutex(mutex.fileno()) == pane_keys.BUSY:
                        if time.monotonic() > give_up:
                            return False
                        time.sleep(0.05)
                    return self._take()
        except (OSError, ValueError):
            return False

    def _take(self) -> bool:
        r = self._session._run("display-message", "-p", "-t", self._session.pane_target,
                               "#{pane_id} #{pane_pid} #{pane_tty}", timeout=COMMAND_S)
        pane, pid, tty = (r.stdout.split() if r is not None and r.returncode == 0 else ("", "", ""))
        if not (pane.startswith("%") and pid.isdigit()):
            return False
        self._pane, self._pid, self._programs = pane, pid, programs(int(pid), tty)
        if not self._programs:
            return False
        started, lease = time.monotonic(), self._value()
        r = self._session._run("set-option", "-p", "-t", pane, pane_keys.TYPIST_OPTION, lease, timeout=COMMAND_S)
        if r is None or r.returncode != 0:
            return False
        self._lease, self._until, self._turn_ends = lease, started + LEASE_S, started + pane_keys.TYPIST_TURN_S
        pane_keys.typist_taken(self._session.socket, pane)
        # A pane that is synchronized, or a tmux that cannot tell the time, would refuse every key.
        if self._while_mine("display-message -p held"):
            return True
        self.release()
        return False

    def renew(self) -> bool:
        started, lease = time.monotonic(), self._value()
        if started >= self._turn_ends or not self._while_mine(
                f"set-option -p -t {self._pane} {pane_keys.TYPIST_OPTION} {lease}"):
            return False
        self._lease, self._until = lease, started + LEASE_S
        return True

    def text(self, value: str) -> bool:
        if not allowed_text(value):
            raise ValueError("not a run of printable text")
        # On stdin: tmux logs its commands and `ps` shows their arguments. Without -p it arrives as typed keys do.
        return self._send(f"paste-buffer -d -r -b {self._buffer} -t {self._pane}", typed=value)

    def key(self, name: str) -> bool:
        if not isinstance(name, str) or name not in KEYS:
            raise ValueError("not a key that may be sent")
        return self._send(f"send-keys -t {self._pane} {name}")

    def release(self) -> None:
        """Give the pane back, unless someone else has taken it since. The lease stays, ended: text left unsent
        holds automated sends back until `tmux_pane_keys.settle_left` finds it gone or cuts it."""
        self._until = 0.0
        if self._pane:
            # The token alone: a pane respawned or left since is still this holder's to free.
            ended = self._value(0)
            r = self._session._run("if-shell", "-F", "-t", self._pane, self._mine_by_token(),
                                   f"set-option -p -t {self._pane} {pane_keys.TYPIST_OPTION} {ended} ;"
                                   " display-message -p mine", timeout=COMMAND_S)
            self._session._run("delete-buffer", "-b", self._buffer, timeout=COMMAND_S)
            if r is not None and "mine" in r.stdout:
                self._note_left(ended)

    def _note_left(self, ended: str) -> None:
        """Start the clock on what is left unsent. Whether anything is, a later look decides."""
        def run(*command):
            r = self._session._run(*command, timeout=COMMAND_S)
            return r.stdout if r is not None and r.returncode == 0 else None
        time.sleep(DRAWN_S)
        try:
            with pane_keys.prepare_guard(self._session.socket).open("ab") as mutex:
                if pane_keys.wait_line(mutex.fileno(), 1):
                    pane_keys.settle_left(self._session.socket, run, self._pane, ended, look=True)
        except (OSError, ValueError):
            pass  # the next automated send looks for itself

    @property
    def _buffer(self) -> str:
        return "sutando-typist-" + self._token

    def _value(self, lasts: int = LEASE_S) -> str:
        return f"{self._token}:{int(time.time()) + lasts}:{self._pid}"

    def _mine_by_token(self) -> str:
        return "#{m:%s:*,#{%s}}" % (self._token, pane_keys.TYPIST_OPTION)

    def _send(self, command: str, typed: str = "") -> bool:
        # A pane left scrolled back would swallow the key, so its mode is closed first, as automated sends do.
        return self._while_mine(f"copy-mode -q -t {self._pane} ; {command}", typed)

    def _while_mine(self, command: str, typed: str = "") -> bool:
        if time.monotonic() >= self._until - MARGIN_S or not all(map(_alive, self._programs)):
            return False
        # `=session:` is its active pane, which is what a viewer sees.
        # %s inside T: is the server's own clock, read as the command runs.
        mine = _all("#{==:#{pane_id},%s}" % self._pane, "#{==:#{pane_pid},%s}" % self._pid,
                    "#{==:#{%s},%s}" % (pane_keys.TYPIST_OPTION, self._lease),
                    "#{==:#{pane_synchronized},0}",
                    "#{e|<|:#{T:#{l:%%s}},%s}" % self._lease.split(":")[1])
        withhold, load, more = f"display-message -p {WITHHELD}", [], {}
        if typed:
            withhold = f"delete-buffer -b {self._buffer} ; {withhold}"
            load, more = ["load-buffer", "-b", self._buffer, "-", ";"], {"input": typed, "encoding": "utf-8"}
        r = self._session._run(*load, "if-shell", "-F", "-t", self._session.pane_target, mine, command, withhold,
                               timeout=COMMAND_S, **more)
        return r is not None and r.returncode == 0 and WITHHELD not in r.stdout
