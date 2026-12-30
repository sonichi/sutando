#!/usr/bin/env python3
"""The hold file a host sets around a core re-launch, and the lock that makes it exact.

The one key sender (tmux_pane_keys.py, behind tmux-pane-keys.sh) sends under an exclusive
lock on `<hold-file>.lock`, after reading the hold inside it, whenever SUTANDO_CORE_INPUT_HOLD
names the hold file. core-input-watch.py --hold-file sets that for itself and every script it
starts; a host exports it for every other sender (task notifier, a model switch run by hand).
A launcher that sets the hold through `set` takes the same lock, so when `set` returns no key
is in flight and none will start until `clear`. A hold file created any other way still stops
later keys, but one key already being sent can land after it.

usage: core_input_hold.py set|clear <hold-file>
`set` exits 0 when the hold is exact, 1 when it is not (the hold file is still created if it
can be): the launcher should then wait before it replaces the pane.
"""
import contextlib
import os
import sys

from tmux_pane_keys import HOLD_ENV, hold_held as held, hold_lock  # noqa: F401  (the sender owns the lock)


def locked(hold, wait=True):
    """The sender's lock, waiting by default: hold it for one claim only, never across a child."""
    return hold_lock(hold, wait=wait)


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
