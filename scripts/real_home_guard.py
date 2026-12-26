#!/usr/bin/env python3
"""Fails a test run that created something in the real home's ag2-sparrow folders.

The package keeps locks and keys under the home the user database names, not under HOME, so a test that
only sets HOME writes there unnoticed. This compares the names before and after the run, never contents.

    python3 scripts/real_home_guard.py before <file>
    python3 scripts/real_home_guard.py after <file>      # 1 and the new names when there are any
"""
import json
import os
import sys

FOLDERS = (".ag2-sparrow", ".config/ag2-sparrow", ".local/state/ag2-sparrow")
SHOWN = 20


def names(home: str) -> "list[str]":
    """Every file and folder under FOLDERS, relative to `home`; links are named, not followed."""
    found = []
    for folder in FOLDERS:
        root = os.path.join(home, folder)
        if os.path.lexists(root):
            found.append(folder)
        if os.path.islink(root):
            continue
        for at, dirs, files in os.walk(root):
            found += [os.path.relpath(os.path.join(at, n), home) for n in dirs + files]
    return found


def main(argv: "list[str]", home: "str | None" = None) -> int:
    if len(argv) != 2 or argv[0] not in ("before", "after"):
        print(__doc__, file=sys.stderr)
        return 2
    if home is None:
        import pwd
        home = pwd.getpwuid(os.geteuid()).pw_dir
    if argv[0] == "before":
        with open(argv[1], "w", encoding="utf-8") as out:
            json.dump(names(home), out)
        return 0
    with open(argv[1], encoding="utf-8") as known:
        new = sorted(set(names(home)) - set(json.load(known)))
    if not new:
        return 0
    print(f"::error::{len(new)} new file(s) or folder(s) in the real home's ag2-sparrow folders:")
    for name in new[:SHOWN]:
        print(f"  ~/{name}")
    if len(new) > SHOWN:
        print(f"  ... and {len(new) - SHOWN} more")
    print("A test of this run made them, unless an agent was installed or started on this computer meanwhile. "
          "Start the test's processes with tests/_helpers/hermetic_env.py: it gives them a home of their own.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
