"""Single-instance guard for long-running bridge daemons.

Prevents two copies of the same bridge running simultaneously — a real
failure mode when startup.sh and Sutando.app's launchd agent race at boot
(observed 2026-05-xx: duplicate telegram-bridge caused API 409 errors;
duplicate discord-bridge caused double task delivery).

Usage (at the top of a bridge's main entry point):

    from single_instance import acquire
    acquire("telegram-bridge", TOKEN)   # or "discord-bridge" / "slack-bridge"

The lock is an OS-level exclusive non-blocking lock on a file in
`$WORKSPACE/state/locks/<name>.lock` — `fcntl.flock` on POSIX, the
equivalent `msvcrt.locking` byte-range lock on Windows. It auto-releases
on process death (OS closes all FDs), so no explicit cleanup is needed.
The FD is kept in `_held_fds` to prevent CPython's GC from closing it early.

Exit behavior: exits EXIT_STANDDOWN (75) on lock contention. NOT 0 -- a
supervisor cannot distinguish an inferred stand-down from a bridge whose
main loop merely returned, and treating the latter as deliberate leaves it
silently down. 75 cannot be reached by falling off __main__.
Historically 0, to stop launchd's KeepAlive
doesn't restart-loop when it's simply the second instance.
"""
from __future__ import annotations

import errno
import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from file_lock import lock_fd  # noqa: E402
from workspace_default import resolve_workspace  # noqa: E402

# Distinct from 0 so a supervisor can tell a deliberate stand-down from a main
# loop that simply returned. 75 == EX_TEMPFAIL.
EXIT_STANDDOWN = 75

# Beside no workspace, so every install and checkout of this user looks here.
LOGIN_LOCKS = Path(os.path.expanduser("~")) / ".config" / "sutando" / "bridge-logins"

_held_logins: set[Path] = set()  # a login this process already runs is no second bridge
_held_fds: list[int] = []  # keep refs so GC doesn't close them


def acquire(name: str, login: str = "") -> None:
    """Acquire an exclusive non-blocking lock for `name`, and with `login` (the bridge's token) one for that login on
    this computer, whatever workspace a bridge runs in.

    If another process already holds one, prints a one-line message
    to stderr and exits EXIT_STANDDOWN. Otherwise returns; caller continues.
    """
    lock_dir = resolve_workspace() / "state" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    _take(lock_dir / f"{name}.lock", name, "another instance already holds the lock")
    if not login:
        return
    # The name says nothing of the login: a one-way digest, of the bridge and the token together.
    digest = hashlib.sha256(f"{name}\0{login}".encode("utf-8")).hexdigest()[:32]
    try:
        LOGIN_LOCKS.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = LOGIN_LOCKS / f"{name}-{digest}.lock"
        if path not in _held_logins:
            _take(path, name, "another bridge on this computer already uses this login")
            _held_logins.add(path)
    except OSError as exc:      # no such folder to write in: the bridge is still one per workspace
        print(f"[{name}] the lock for its login could not be taken ({type(exc).__name__}); starting", file=sys.stderr, flush=True)


def _take(lock_path: Path, name: str, held: str) -> None:
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)

    try:
        lock_fd(fd, blocking=False)
    except OSError as exc:
        if isinstance(exc, BlockingIOError) or (os.name == "nt" and exc.errno == errno.EACCES):
            _exit_contended(fd, name, held)
        os.close(fd)
        raise

    # Overwrite PID so tooling can inspect who holds the lock (offset 0,
    # outside the Windows lock region).
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    _held_fds.append(fd)  # lock auto-releases on process exit (OS closes FD)


def _exit_contended(fd: int, name: str, held: str) -> None:
    os.close(fd)
    print(
        f"[{name}] {held} — exiting cleanly.",
        file=sys.stderr, flush=True,
    )
    os._exit(EXIT_STANDDOWN)
