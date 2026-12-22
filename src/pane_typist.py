"""A person's turn at an agent's keyboard: a short lease on one pane that holds automated senders back.

The lease is a tmux user option on the pane. `tmux_pane_keys` reads it before every automated send and
answers BUSY while it is live. Each key is sent by one server command that first checks that the lease is
still this holder's and the pane still runs the same process, so nothing is typed into a successor.
A holder that dies stops renewing and the lease lapses by itself. Reached through `TerminalSession.typist()`.
"""
from __future__ import annotations

import secrets
import time
import unicodedata

import tmux_pane_keys as pane_keys

LEASE_S, RENEW_S = 30, 10
# A command may take COMMAND_S, so none starts with less than that left on the lease.
COMMAND_S, MARGIN_S = 2.0, 3.0
TAKE_S = 2.0
MAX_TEXT = 1024
WITHHELD = "WITHHELD"
# Ctrl-D and Ctrl-Z are left out: they end or suspend the program, which is not a way to talk to it.
KEYS = frozenset(["Enter", "Escape", "Tab", "BTab", "BSpace", "DC", "Up", "Down", "Left", "Right",
                  "Home", "End", "PPage", "NPage", *(f"C-{c}" for c in "abcefghijklmnopqrstuvwxy")])


def allowed_text(value) -> bool:
    """One run of printable text: no control character or line break, so it can never act as a key."""
    return (isinstance(value, str) and 0 < len(value) <= MAX_TEXT
            and not any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in value))


class Typist:
    """One holder's lease. False from any method means nothing was typed and the lease is not to be used."""

    def __init__(self, session):
        self._session, self._token = session, secrets.token_hex(16)
        self._pane, self._pid, self._until = "", "", 0.0

    def take(self) -> bool:
        """Take the pane, from another person too, once the automated send in progress has finished."""
        try:
            with pane_keys.prepare_guard(self._session.socket).open("ab") as mutex:
                give_up = time.monotonic() + TAKE_S
                while pane_keys.lock_mutex(mutex.fileno()) == pane_keys.BUSY:
                    if time.monotonic() > give_up:
                        return False
                    time.sleep(0.05)
                r = self._session._run("display-message", "-p", "-t", self._session.pane_target,
                                       "#{pane_id} #{pane_pid}", timeout=COMMAND_S)
                pane, _, pid = (r.stdout.strip() if r is not None and r.returncode == 0 else "").partition(" ")
                if not (pane.startswith("%") and pid.isdigit()):
                    return False
                self._pane, self._pid = pane, pid
                started = time.monotonic()
                r = self._session._run("set-option", "-p", "-t", pane, pane_keys.TYPIST_OPTION, self._value(),
                                       timeout=COMMAND_S)
                if r is None or r.returncode != 0:
                    return False
                self._until = started + LEASE_S
                return True
        except (OSError, ValueError):
            return False

    def renew(self) -> bool:
        started = time.monotonic()
        if not self._while_mine(f"set-option -p -t {self._pane} {pane_keys.TYPIST_OPTION} {self._value()}"):
            return False
        self._until = started + LEASE_S
        return True

    def text(self, value: str) -> bool:
        if not allowed_text(value):
            raise ValueError("not a run of printable text")
        return self._send("-l -- " + pane_keys.tmux_quote(value))

    def key(self, name: str) -> bool:
        if not isinstance(name, str) or name not in KEYS:
            raise ValueError("not a key that may be sent")
        return self._send(name)

    def release(self) -> None:
        """Give the pane back, unless someone else has taken it since."""
        self._until = 0.0
        if self._pane:
            self._command(f"set-option -pu -t {self._pane} {pane_keys.TYPIST_OPTION}")

    def _value(self) -> str:
        return f"{self._token}:{int(time.time()) + LEASE_S}"

    def _send(self, keys: str) -> bool:
        # A pane left scrolled back would swallow the key, so its mode is closed first, as automated sends do.
        return self._while_mine(f"copy-mode -q -t {self._pane} ; send-keys -t {self._pane} {keys}")

    def _while_mine(self, command: str) -> bool:
        return time.monotonic() < self._until - MARGIN_S and self._command(command)

    def _command(self, command: str) -> bool:
        mine = "#{&&:#{m:%s:*,#{%s}},#{==:#{pane_pid},%s}}" % (self._token, pane_keys.TYPIST_OPTION, self._pid)
        r = self._session._run("if-shell", "-F", "-t", self._pane, mine, command,
                               f"display-message -p {WITHHELD}", timeout=COMMAND_S)
        return r is not None and r.returncode == 0 and WITHHELD not in r.stdout
