"""What a bridge file does with its command line, asked before it connects, takes a lock or reads a login.

A bridge takes no arguments; its launchers pass none. Without this check any run of the file, `--help` included, starts
a second live bridge. Stdlib only: a bridge asks it before its other imports.
"""
from __future__ import annotations

import sys
from typing import Mapping, Optional

EXIT_USAGE = 64
_HELP = ("-h", "--help")


def check(argv: "list[str]", usage: str, *, commands: Optional[Mapping[str, int]] = None, flags_only: bool = False) -> None:
    """Return for a command line the file may run with; else print `usage` and exit: 0 for help, EXIT_USAGE for anything
    unknown. `commands`: a first word that is no bridge start, with how many words it needs after it. `flags_only`:
    a word that is no flag passes, for a file that other launchers run with their own command line."""
    words = argv[1:]
    if not words:
        return
    needed = (commands or {}).get(words[0])
    if needed is not None and len(words) > needed and words[1] not in _HELP:
        return
    if flags_only and not any(w.startswith("-") for w in words):
        return
    if words[0] in _HELP or needed is not None and words[1:2] and words[1] in _HELP:
        print(usage.strip())
        raise SystemExit(0)
    # Never a word that was passed: it may be a login, or a message.
    print(f"not started: {'too few words after the command' if needed is not None else 'a word it does not know'}"
          f"\n\n{usage.strip()}", file=sys.stderr)
    raise SystemExit(EXIT_USAGE)
