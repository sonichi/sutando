"""One interface to the terminal an agent runs in: start, send, read, status, attach, stop.

Callers name what they want done to a session and never spell a tmux command, so the
program underneath can change in one place. tmux is the only backend today. The rules
that already have an owner stay there: `tmux_probe` decides present / absent / unknown,
`scripts/tmux-send-line.sh` is the one sender for a line typed into a pane, and
`pane_typist` is the one way a person's own keys reach it.

Every target is exact (`=name`), so a session never resolves to a sibling that shares
its prefix. An operation that could not be observed says so; it never reads as absent.
Dependency-light: stdlib plus `tmux_probe`.
"""
from __future__ import annotations

import os
import secrets
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

import tmux_probe

SEND_LINE = Path(__file__).resolve().parent.parent / "scripts" / "tmux-send-line.sh"  # lint-workspace-resolution: allow-repo-root

SETTLE_S = 2.0
# Which run of a session: its id is given out again by a server started later on the same socket.
IDENTITY = "#{session_id} #{session_created} #{pid} #{start_time}"
STARTED, EXISTS, STOPPED, ABSENT, UNKNOWN = "started", "exists", "stopped", "absent", "unknown"


def shell_line(argv: Sequence[str]) -> str:
    """`argv` as one line that Bash and Zsh both run unchanged."""
    # shlex.quote leaves '=' bare, but Zsh expands a word starting with '='.
    return " ".join("'" + str(a).replace("'", "'\"'\"'") + "'" for a in argv)


class TerminalSession:
    """A named session on one server socket. Holds no state beyond its address."""

    def __init__(self, socket, name: str, *, tmux: Optional[str] = None,
                 runner: Callable = subprocess.run):
        name = str(name)
        name = name[1:] if name.startswith("=") else name
        if not name or ":" in name or "." in name:
            raise ValueError(f"not a session name: {name!r}")
        self.socket, self.name = str(socket), name
        self._tmux, self._runner = tmux, runner
        self._running: tuple[str, ...] = ()

    def sibling(self, name: str) -> "TerminalSession":
        """The session of that name on the same server."""
        return TerminalSession(self.socket, name, tmux=self._tmux, runner=self._runner)

    def pinned(self, *identity: str) -> "TerminalSession":
        """This session as it runs now: a later one that takes the same name is not it."""
        one = self.sibling(self.name)
        one._running = identity
        return one

    @property
    def pins(self) -> bool:
        return bool(self._running)

    @property
    def key(self) -> tuple:
        return (self.socket, self.name, *self._running)

    @property
    def target(self) -> str:
        return self._running[0] if self._running else "=" + self.name

    @property
    def pane_target(self) -> str:
        # The colon is required: tmux reads a bare `=name` as a pane name, not a session.
        return self.target + ":"

    @property
    def tmux(self) -> str:
        return self._tmux or tmux_probe.tmux_binary()

    def _argv(self, *args: str) -> list[str]:
        return [self.tmux, "-S", self.socket, *args]

    def _run(self, *args: str, timeout: float, **kw):
        """The completed process, or None when tmux could not be run or did not answer."""
        try:
            return self._runner(self._argv(*args), capture_output=True, text=True,
                                timeout=timeout, **kw)
        except (OSError, subprocess.SubprocessError):
            return None

    def status(self, timeout: float = 10) -> Optional[bool]:
        """True present, False absent, None unobserved (never to be read as absent)."""
        r = self._run("has-session", "-t", self.target, timeout=timeout)
        return None if r is None else tmux_probe.classify(r.returncode, r.stderr)

    def start(self, command: Sequence[str], *, cwd=None, env: Optional[Mapping[str, str]] = None,
              cols: int = 200, rows: int = 50, timeout: float = 15) -> str:
        """STARTED, EXISTS (left alone) or UNKNOWN. `env` is the server's when this starts it."""
        if self.status(timeout) is True:
            return EXISTS
        args = ["new-session", "-d", "-s", self.name, "-x", str(cols), "-y", str(rows)]
        if cwd is not None:
            args += ["-c", str(cwd)]
        kw = {} if env is None else {"env": dict(env)}
        r = self._run(*args, "--", *command, timeout=timeout, **kw)
        if r is not None and r.returncode == 0:
            return STARTED
        # A racing starter wins the name: its session is there, and this call did not make it.
        return EXISTS if r is not None and "duplicate session" in (r.stderr or "") else UNKNOWN

    def send_line(self, line: str, *, runtime: str = "claude", refuse_if_pending: bool = False,
                  timeout: float = 60) -> int:
        """Type `line` and Enter through the shared sender; its exit codes, 125 when unknown."""
        env = dict(os.environ)
        if self._tmux and os.path.isabs(self._tmux):
            env["PATH"] = os.path.dirname(self._tmux) + os.pathsep + env.get("PATH", "")
        argv = ["bash", str(SEND_LINE), self.name, line, "--socket", self.socket, "--runtime", runtime]
        if refuse_if_pending:
            argv.append("--refuse-if-pending")
        try:
            return self._runner(argv, capture_output=True, text=True, timeout=timeout, env=env).returncode
        except (OSError, subprocess.SubprocessError):
            return 125

    def typist(self):
        """A person's own turn at the keyboard, not yet taken; automated sends wait while it is held."""
        from pane_typist import Typist
        return Typist(self)

    def read(self, *, styled: bool = False, join: bool = False, history: int = 0,
             timeout: float = 10) -> Optional[str]:
        """The visible screen, with `history` lines above it; None when it could not be read."""
        args = ["capture-pane", *(["-e"] if styled else []), "-p", *(["-J"] if join else [])]
        if history:
            args += ["-S", f"-{int(history)}"]
        r = self._run(*args, "-t", self.pane_target, timeout=timeout)
        return r.stdout if r is not None and r.returncode == 0 else None

    def client_size(self, timeout: float = 10) -> Optional[tuple[int, int]]:
        """(cols, rows) of a client that shows the window whole and so never resizes it; None unread."""
        r = self._run("display-message", "-p", "-t", self.pane_target,
                      "#{window_width} #{window_height} #{status}", timeout=timeout)
        try:
            cols, rows, status = r.stdout.split() if r is not None and r.returncode == 0 else ()
            # The status line takes rows from the client, not the window: on is 1, off 0, else a count.
            return int(cols), int(rows) + int({"on": 1, "off": 0}.get(status, status))
        except ValueError:
            return None

    def is_running(self, identity: str) -> bool:
        """Whether an IDENTITY tmux printed is the one this session is pinned to."""
        return bool(self._running) and tuple(identity.split()) == self._running

    def shown_by(self, pid: int, timeout: float = 2) -> Optional[bool]:
        """True when the client with this pid shows this very session and never showed another, so all it has
        drawn so far is this session's. False when it does not; None when tmux did not say."""
        r = self._run("list-clients", "-F", "#{client_pid} " + IDENTITY + " #{client_last_session}", timeout=timeout)
        rows = [line.split(" ", 5) for line in r.stdout.splitlines()] if r is not None and r.returncode == 0 else []
        mine = [row for row in rows if len(row) == 6 and row[0] == str(pid)]
        return (self.is_running(" ".join(mine[0][1:5])) and not mine[0][5]) if len(mine) == 1 else None

    def attach_argv(self, *, read_only: bool = False) -> list[str]:
        """The command that shows this session in a terminal. Bare `tmux` unless one was given."""
        return [self._tmux or "tmux", "-S", self.socket, "attach-session", "-t", self.target,
                *(["-r"] if read_only else [])]

    def stop(self, timeout: float = 15) -> str:
        """STOPPED or ABSENT once the session is observed gone, else UNKNOWN."""
        if self.status(timeout) is False:
            return ABSENT
        self._run("kill-session", "-t", self.target, timeout=timeout)
        # Its last session takes the server along, and one that is exiting answers neither yes nor no.
        give_up = time.monotonic() + SETTLE_S
        while (seen := self.status(timeout)) is None and time.monotonic() < give_up:
            time.sleep(0.05)
        return STOPPED if seen is False else UNKNOWN


def live(sessions: Sequence[TerminalSession], timeout: float = 5) -> "Optional[dict[str, TerminalSession]]":
    """{name: that session, pinned} for those of one server that run now; None when it could not be seen."""
    if not sessions:
        return {}
    r = sessions[0]._run("list-sessions", "-F", IDENTITY + " #{session_name}", timeout=timeout)
    if r is None or r.returncode != 0:
        return {} if r is not None and tmux_probe.classify(r.returncode, r.stderr) is False else None
    rows = {name: identity for *identity, name in
            (line.split(" ", 4) for line in r.stdout.splitlines() if line.count(" ") >= 4)}
    return {s.name: s.pinned(*rows[s.name]) for s in sessions if s.name in rows}


def panes(sessions: Sequence[TerminalSession], timeout: float = 5) -> "Optional[list[tuple[TerminalSession, str, str, bool]]]":
    """(session, pane id, its tty, whether the session shows it) for each pane of these pinned sessions of one
    server; None when it could not be seen."""
    if not sessions:
        return []
    r = sessions[0]._run("list-panes", "-a", "-F", "#{pane_id} #{pane_tty} #{window_active}#{pane_active} " + IDENTITY,
                         timeout=timeout)
    if r is None or r.returncode != 0:
        return [] if r is not None and tmux_probe.classify(r.returncode, r.stderr) is False else None
    rows = [line.split(" ", 3) for line in r.stdout.splitlines() if line.count(" ") >= 3]
    return [(s, pane, tty.removeprefix("/dev/"), front == "11") for pane, tty, front, identity in rows
            for s in sessions if s.is_running(identity)]


def screens(sessions: Sequence[TerminalSession], timeout: float = 5) -> Optional[list[str]]:
    """The styled screen of each pinned session, read in one command; None when any could not be read."""
    if not sessions:
        return []
    mark = secrets.token_hex(16)
    args = [a for s in sessions for a in ("capture-pane", "-e", "-p", "-t", s.pane_target, ";", "display-message",
                                          "-p", "-t", s.pane_target, f"{mark} {IDENTITY}", ";")]
    r = sessions[0]._run(*args[:-1], timeout=timeout)
    parts = r.stdout.split(mark + " ") if r is not None and r.returncode == 0 else []
    if len(parts) != len(sessions) + 1:
        return None
    ends = [part.partition("\n") for part in parts[1:]]
    if not all(s.is_running(identity) for s, (identity, _, _) in zip(sessions, ends)):
        return None
    return [parts[0], *(rest for _, _, rest in ends[:-1])]
