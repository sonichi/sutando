#!/usr/bin/env python3
"""The hold file a host sets around a core re-launch, and the lock that makes it exact.

core-input-watch.py (--hold-file) sends each key under an exclusive lock on
`<hold-file>.lock`, after re-reading the hold inside it. A launcher that sets the hold
through `set` takes the same lock, so when `set` returns no key is in flight and none
will start until `clear`. A hold file created any other way still stops later keys, but
one key already being sent can land after it.

usage: core_input_hold.py set|clear <hold-file>
`set` exits 0 when the hold is exact, 1 when it is not (the hold file is still created if it
can be): the launcher should then wait before it replaces the pane.
"""
import contextlib
import fcntl
import os
import sys


def held(hold):
    return bool(hold) and os.path.exists(hold)


# Lock paths this process holds: flock would refuse a second descriptor of our own.
_MINE = set()


@contextlib.contextmanager
def locked(hold, wait=True):
    """Yield True holding the exclusive lock, False when it cannot be had: another holds it
    (wait=False) or the lock file cannot be opened. Re-entrant in one process; never raises."""
    path = f"{hold}.lock"
    if path in _MINE:
        yield True
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        print(f"hold lock unavailable ({path}): {exc}", file=sys.stderr, flush=True)
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        _MINE.add(path)
        try:
            yield True
        finally:
            _MINE.discard(path)
    finally:
        os.close(fd)


def set_hold(hold):
    """Create the hold. True when no sender is inside the lock on return; False when the lock
    could not be had, so a key being sent may still land."""
    with locked(hold) as exact:
        with open(hold, "a"):
            pass
    return exact


def clear_hold(hold):
    with contextlib.suppress(FileNotFoundError):
        os.remove(hold)


def main(argv):
    if len(argv) != 3 or argv[1] not in ("set", "clear"):
        print("usage: core_input_hold.py set|clear <hold-file>", file=sys.stderr)
        return 2
    if argv[1] == "clear":
        clear_hold(argv[2])
        return 0
    try:
        return 0 if set_hold(argv[2]) else 1
    except OSError as exc:
        print(f"hold not set ({argv[2]}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main(sys.argv))
