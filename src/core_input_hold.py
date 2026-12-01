#!/usr/bin/env python3
"""The hold file a host sets around a core re-launch, and the lock that makes it exact.

core-input-watch.py (--hold-file) sends each key under an exclusive lock on
`<hold-file>.lock`, after re-reading the hold inside it. A launcher that sets the hold
through `set` takes the same lock, so when `set` returns no key is in flight and none
will start until `clear`. A hold file created any other way still stops later keys, but
one key already being sent can land after it.

usage: core_input_hold.py set|clear <hold-file>
"""
import contextlib
import fcntl
import os
import sys


def held(hold):
    return bool(hold) and os.path.exists(hold)


@contextlib.contextmanager
def locked(hold, wait=True):
    """Yield True holding the exclusive lock, or False when wait=False and another holds it."""
    fd = os.open(f"{hold}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def set_hold(hold):
    """Returns once the hold exists and no sender is inside the lock."""
    with locked(hold):
        with open(hold, "a"):
            pass


def clear_hold(hold):
    with contextlib.suppress(FileNotFoundError):
        os.remove(hold)


def main(argv):
    if len(argv) != 3 or argv[1] not in ("set", "clear"):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    (set_hold if argv[1] == "set" else clear_hold)(argv[2])
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    sys.exit(main(sys.argv))
