"""agy's own terminal sign-in, run by the connector so the owner can add a Google account from a phone.

`agy acp --login` prints a Google sign-in link, waits for the code that page shows, and exits 0 once it has
signed in ("Authentication successful!"). It talks to a terminal, so it runs on a pty: the link is read from
what it prints, the code is written to it, and its exit says how it ended.

What this never does: log or keep anything the process prints (a terminal echoes what is typed into it, so the
code would be among it), take a link that is not Google's own sign-in page, or outlive WAIT_S. One sign-in at
a time: starting another ends the one before. The sign-in changes the one Google account every Antigravity
agent on this Mac uses; the card says so and asks before this is started (agy_account).
"""
from __future__ import annotations

import fcntl
import os
import re
import select
import subprocess
import termios
import time
import urllib.parse

WAIT_S = 600.0          # the code is good for about this long; the card's key lives as long (card_seal.TTL_S)
LINK_WAIT_S = 30.0      # agy prints the link at once; longer than this and it is not going to
EXIT_WAIT_S = 90.0      # agy exchanges the code with Google before it exits
LINK_RE = re.compile(r"https://[^\s\x1b\"'<>]+")
# What Google's page shows, as agy takes it: one line, no spaces. Never a URL.
CODE_RE = re.compile(r"[A-Za-z0-9/_\-.%~+=]{8,512}")
_READ = 4096


def _own_terminal() -> None:
    """In the child, after its new session: make its stdin (the pty) the controlling terminal."""
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


class Refused(Exception):
    """The sign-in could not be started, in words the card can show."""


def login_argv(acp_argv) -> list:
    """The sign-in's command line from the agent's own ACP one (`<agy> acp ...` -> `<agy> acp --login`)."""
    argv = [str(a) for a in (acp_argv or [])]
    if len(argv) < 2 or argv[1] != "acp":
        raise Refused("this agent's Antigravity command is not one I can sign in with")
    return [argv[0], "acp", "--login"]


def page_ok(link: str) -> bool:
    """Only Google's own OAuth page, over https."""
    try:
        u = urllib.parse.urlsplit(link)
    except ValueError:
        return False
    return u.scheme == "https" and u.hostname == "accounts.google.com" and "/o/oauth2/" in u.path \
        and not u.username and not u.password and u.port in (None, 443)


class SignIn:
    """One running `agy acp --login`. `link` is its sign-in page."""

    def __init__(self, argv, env=None, popen=subprocess.Popen, clock=time.time, link_wait_s=None):
        self.clock, self.started, self.link = clock, clock(), ""
        master, slave = os.openpty()
        try:
            # Its own session with the pty as its controlling terminal, as a terminal emulator gives it: agy
            # asks its terminal for the code.
            self.proc = popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
                              close_fds=True, preexec_fn=_own_terminal)
        except OSError as e:
            os.close(master)
            raise Refused("Antigravity's sign-in did not start (%s)" % type(e).__name__)
        finally:
            os.close(slave)
        self.master = master
        try:
            self.link = self._read_link(LINK_WAIT_S if link_wait_s is None else link_wait_s)
        except Refused:
            self.end()
            raise

    def _read(self, wait_s: float) -> bytes:
        """What the process printed within `wait_s`; b"" for nothing yet, None once it has closed."""
        try:
            ready, _, _ = select.select([self.master], [], [], max(0.0, wait_s))
            return os.read(self.master, _READ) if ready else b""
        except OSError:
            return None

    def _read_link(self, wait_s: float) -> str:
        seen, deadline = "", self.clock() + wait_s
        while self.clock() < deadline:
            chunk = self._read(min(0.5, deadline - self.clock()))
            if chunk is None:
                break
            seen = (seen + chunk.decode("utf-8", "replace"))[-8192:]
            # A link is whole once something follows it (agy ends its line).
            for found in LINK_RE.finditer(seen):
                if found.end() < len(seen) and page_ok(found.group(0)):
                    return found.group(0)
            if self.proc.poll() is not None:
                break
        raise Refused("Antigravity's sign-in gave no Google sign-in page")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def expired(self, wait_s: float = WAIT_S) -> bool:
        return self.clock() - self.started > wait_s

    def give(self, code: str, exit_wait_s: float = EXIT_WAIT_S) -> bool:
        """Type `code` into the sign-in and wait for it to end; whether it signed in. The sign-in is over
        either way. Nothing it prints is kept: the terminal echoes the code."""
        try:
            if not CODE_RE.fullmatch(code or "") or not self.alive():
                return False
            os.write(self.master, code.encode("ascii") + b"\r")
            deadline = self.clock() + exit_wait_s
            while self.proc.poll() is None and self.clock() < deadline:
                self._read(0.2)
            return self.proc.poll() == 0
        except (OSError, UnicodeEncodeError):
            return False
        finally:
            self.end()

    def end(self) -> None:
        """Stop the process and close its terminal, which hangs up anything it left on it. Safe to call twice.
        Only this one child is ever signalled, never a process group."""
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None
