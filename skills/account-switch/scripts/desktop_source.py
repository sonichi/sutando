#!/usr/bin/env python3
"""Reading a source `import-desktop` copies from: a missing one is told apart from one that cannot be used.

A folder, index or file the desktop app kept is one of four things, and only the first means there is
nothing to import:

- ABSENT: it is not there;
- OK: it was read and is the shape its reader expects;
- UNREADABLE: it is there and could not be listed or read (permissions, an I/O error);
- MALFORMED: it was read and is not JSON, or JSON of another shape, or it is not the kind of thing expected
  (a file where a folder belongs; where a file belongs, a folder, pipe, socket or device, which is never
  opened, so a pipe cannot hold the import up).

A link is followed: one to a regular file reads as that file, one whose target is missing is UNREADABLE
(the link is there, so its source may come back), one to anything else is MALFORMED.

An importer reports the last two in `left` with `retry: true` and the state as `reason`, so its caller does
not take a source it could not read for an empty one and mark the import done. The entry names the source by
its file name only: never a path, never anything read from it, never an error's own text.

A MALFORMED source stays so until it changes, so a caller that runs often may compare `snapshot` and try
again only when it differs. An UNREADABLE one can become readable with nothing about it changing (a lock, a
passing I/O or permission error), so it is also tried again after a time, whatever the snapshot says.

Stdlib only; nothing here writes.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Callable, Optional

ABSENT, OK, UNREADABLE, MALFORMED = "absent", "ok", "unreadable", "malformed"
WHY = {UNREADABLE: "it could not be read", MALFORMED: "it is not what the desktop app keeps there"}


def _kind(path: Path) -> str:
    """OK when `path` is a regular file (a link is followed), decided without opening it."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return ABSENT
    except OSError:
        return UNREADABLE
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return UNREADABLE  # a link is there and what it names is not, or cannot be reached
    return OK if stat.S_ISREG(mode) else MALFORMED


def _text(path: Path) -> tuple:
    """(state, text) of the regular file at `path`; a pipe, socket or device put there meanwhile is not read."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return ABSENT, None
    except OSError:
        return UNREADABLE, None
    try:
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return MALFORMED, None
            return OK, f.read().decode("utf-8")
    except UnicodeDecodeError:
        return MALFORMED, None
    except OSError:
        return UNREADABLE, None


def read_json(path: Path, shaped: Optional[Callable[[object], bool]] = None) -> tuple:
    """(state, data): the JSON document at `path`; data is None unless the state is OK. Only a regular file is
    opened: anything else there (a folder, a pipe, a socket, a device) is MALFORMED, unread."""
    state = _kind(path)
    if state != OK:
        return state, None
    state, text = _text(path)
    if state != OK:
        return state, None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return MALFORMED, None
    if shaped is not None and not shaped(data):
        return MALFORMED, None
    return OK, data


def listing(folder: Path) -> tuple:
    """(state, paths): what is in `folder`, by name; paths is [] unless the state is OK."""
    try:
        return OK, sorted(Path(folder).iterdir())
    except FileNotFoundError:
        return ABSENT, []
    except NotADirectoryError:
        return MALFORMED, []
    except OSError:
        return UNREADABLE, []


def left(field: str, path: Path, reason: str) -> dict:
    """The `left` entry for a source in state `reason`, named under `field` by its file name."""
    return {field: Path(path).name, "why": WHY[reason], "retry": True, "reason": reason}


def snapshot(store: Path) -> tuple:
    """(digest, newest): what a caller compares to learn whether `store` or anything in it has changed. The
    digest is of the mode, inode, size and change times of the folder and of each entry (no content, no name
    kept); None when the folder cannot be listed. `newest` is the latest of those times, in ns."""
    def one(path: Path) -> Optional[list]:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return [st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    state, paths = listing(store)
    top = one(store)
    if state != OK or top is None:
        return None, 0
    seen = [top, *([p.name, one(p)] for p in paths)]
    newest = max(max(e[3:]) for e in [top, *(e[1] for e in seen[1:] if e[1])])
    return hashlib.sha256(json.dumps(seen).encode("utf-8")).hexdigest()[:32], newest
