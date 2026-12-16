#!/usr/bin/env python3
"""Reading a source `import-desktop` copies from: a missing one is told apart from one that cannot be used.

A folder, index or file the desktop app kept is one of four things, and only the first means there is
nothing to import:

- ABSENT: it is not there;
- OK: it was read and is the shape its reader expects;
- UNREADABLE: it is there and could not be listed or read (permissions, an I/O error);
- MALFORMED: it was read and is not JSON, or JSON of another shape, or not the kind of thing expected
  (a folder where a file belongs, a file where a folder belongs).

An importer reports the last two in `left` with `retry: true` and the state as `reason`, so its caller does
not take a source it could not read for an empty one and mark the import done. The entry names the source by
its file name only: never a path, never anything read from it, never an error's own text.

Stdlib only; nothing here writes.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

ABSENT, OK, UNREADABLE, MALFORMED = "absent", "ok", "unreadable", "malformed"
WHY = {UNREADABLE: "it could not be read", MALFORMED: "it is not what the desktop app keeps there"}


def read_json(path: Path, shaped: Optional[Callable[[object], bool]] = None) -> tuple:
    """(state, data): the JSON document at `path`; data is None unless the state is OK."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ABSENT, None
    except IsADirectoryError:
        return MALFORMED, None
    except UnicodeDecodeError:
        return MALFORMED, None
    except OSError:
        return UNREADABLE, None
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
