"""Tri-state tmux session probe shared by every core-liveness reader.

`has_session()` answers True (session present), False (the server answered and
said the session is absent) or None (the probe observed nothing). Absence is
matched POSITIVELY: only the messages a tmux server or a socket lookup emits
for "no such session" / "no server" count as absent. Every other non-zero exit
is None — a missing, hung or signalled binary, and a client the server refused
(a vendored tmux of another version exits 1 with "server exited unexpectedly"
before any session is consulted). A pattern list guards the safe side: a
message this repo has never seen degrades to unobserved, never to death.

Dependency-light on purpose: stdlib only, so the 3-second liveness loop, the
supervisor gate and the heartbeat can all import it without the rest of src/.
"""

import os
import shutil
import subprocess
import tempfile
import time
from typing import Optional

# The server's own "no such session" answer, and the two forms a dead socket
# takes; a connect failure counts only with the definitive "No such file" reason.
ABSENT_SIGNATURES = (
    "can't find session",
    "no server running",
    "(No such file or directory)",
)

# A launchd or app-spawned PATH can lack Homebrew, where tmux usually lives.
TMUX_CANDIDATES = ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux")


POSIX_DEFAULT_SOCKET = "/tmp/sutando-tmux.sock"


def default_socket() -> str:
    """The socket the core runs on when SUTANDO_TMUX_SOCKET names none: what
    `scripts/sutando-config.sh tmux-socket` prints for an unset variable.

    Windows has no /tmp. Git Bash maps it to the user's temp directory and the shell side
    prints that path with forward slashes (`cygpath -m`); psmux keys its server on the path
    text, so a native reader must spell it the same way or it asks a server that is not
    there."""
    if os.name == "nt":
        return tempfile.gettempdir().replace(os.sep, "/").rstrip("/") + "/sutando-tmux.sock"
    return POSIX_DEFAULT_SOCKET


def env_socket() -> str:
    """The socket SUTANDO_TMUX_SOCKET names, spelled as `scripts/sutando-config.sh tmux-socket` spells it
    on Windows, else the default one."""
    named = os.environ.get("SUTANDO_TMUX_SOCKET")
    if not named:
        return default_socket()
    return named.replace("\\", "/") if os.name == "nt" else named


def tmux_binary() -> str:
    """Resolve tmux from PATH, else the first known install that exists, else bare "tmux"."""
    found = shutil.which("tmux")
    if found:
        return found
    for cand in TMUX_CANDIDATES:
        if os.path.exists(cand):
            return cand
    return "tmux"


def classify(returncode: Optional[int], stderr) -> Optional[bool]:
    """Map a has-session exit to True / False / None (unobserved).

    `stderr` may be bytes, str or None — subprocess doubles in tests hand back
    result objects without one, and a non-zero exit with no recognised absence
    message is unobserved, not absent."""
    if returncode is None:
        return None
    if returncode == 0:
        return True
    text = _text(stderr)
    if any(sig in text for sig in ABSENT_SIGNATURES):
        return False
    return None


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def confirm_absent(returncode: Optional[int], stderr, session: str, list_sessions) -> Optional[bool]:
    """classify(), plus the Windows multiplexer's answer for a missing session: exit 1 and no
    message. That is absence only when its own session list lacks the session or reports no
    server; `list_sessions()` returns a completed `list-sessions -F '#{session_name}'`."""
    verdict = classify(returncode, stderr)
    if verdict is not None or os.name != "nt" or returncode != 1 or _text(stderr).strip():
        return verdict
    try:
        listed = list_sessions()
    except (OSError, subprocess.SubprocessError):
        return None
    if listed is None:
        return None
    if listed.returncode != 0:
        return classify(listed.returncode, getattr(listed, "stderr", None))
    names = _text(getattr(listed, "stdout", None)).splitlines()
    return None if session.lstrip("=") in names else False


def has_session(socket: str, session: str, timeout: float = 10,
                tmux: Optional[str] = None, calls: Optional[list] = None) -> Optional[bool]:
    """Run `tmux -u -S <socket> has-session -t =<session>` and classify it. `calls` gets one
    (name, seconds, exit code or None) for each call made."""
    tmux = tmux or tmux_binary()
    # Exact: a bare name also matches as a prefix, so a dead seat's `-input` session reads it alive.
    target = session if session.startswith("=") else "=" + session

    def ask(*args):
        began, code = time.monotonic(), None
        try:
            r = subprocess.run([tmux, "-u", "-S", socket, *args], capture_output=True, timeout=timeout)
            code = r.returncode
            return r
        finally:
            if calls is not None:
                calls.append((args[0], time.monotonic() - began, code))

    try:
        r = ask("has-session", "-t", target)
    except (OSError, subprocess.SubprocessError):
        return None
    return confirm_absent(
        r.returncode, getattr(r, "stderr", None), session,
        lambda: ask("list-sessions", "-F", "#{session_name}"))


def tty_unread(path: str) -> bool:
    """Whether input written to this terminal waits for its program to read it; False when that cannot be told."""
    try:
        import fcntl
        import termios
        fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            return any(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)))
        finally:
            os.close(fd)
    except (ImportError, OSError):
        return False
