#!/usr/bin/env python3
"""Names the test files of a CI leg that took long, before one is stopped at the per-file limit in somebody else's PR.

usage: slow_test_files.py <recdir> <cost-table>
<recdir> holds `files` (one path a line) and `<line number>.time`, as scripts/parallel-suite-lane.sh leaves them.
CHANGED_TESTS: the test files the pull request adds or changes, separated by spaces; empty on a push.

Over WARN_S: a warning. Exits 1 only when a file of this pull request took over FAIL_S and the cost table does not
already have it as slow; a slow file that was there before fails nobody.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

WARN_S = 90
# One file's time varies by up to 2.6 times between runners, and a leg cannot tell which of its files that hits.
# So a changed file that normally takes 60 s may take 156 s and must not fail.
FAIL_S = 160
# A longer file is a suite of its own: a test file's name in it says nothing about what it runs.
WRAPPER_LINES = 60


def costs(table: Path) -> dict:
    rows = (line.split() for line in table.read_text(encoding="utf-8").splitlines() if not line.startswith("#"))
    return {row[1]: int(row[0]) for row in rows if len(row) == 2 and row[0].isdigit()}


def is_changed(path: str, changed: list) -> bool:
    """Itself, or, for one that only runs another file (a package's suite, a part), the file it names."""
    if path in changed:
        return True
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return text.count("\n") < WRAPPER_LINES and any(os.path.basename(c) in text for c in changed)


def judge(times: list, known: dict, changed: list) -> tuple:
    """(annotations, whether one of them fails the leg) for [(path, seconds)]."""
    said, bad = [], False
    for path, took in times:
        if took <= WARN_S:
            continue
        cost = known.get(path)
        mine = is_changed(path, changed)
        fails = mine and took > FAIL_S and (cost or 0) <= WARN_S
        table = "not in the table" if cost is None else f"{cost} s"
        what = "This pull request adds or changes it: please make it faster or split it before the merge." if mine else \
            "Please make it faster or split it before it is stopped in somebody else's pull request."
        if fails:
            what += " If neither is possible, put its time into the cost table and say why in the pull request."
        said.append(f"::{'error' if fails else 'warning'} file={path},title=Slow test file::{path} took {took} s; "
                    f"tests/python-suite-costs.txt: {table}. A file is stopped at its time limit, and a slow runner may "
                    f"take 2.6 times as long. {what} tests/_helpers/suite_parts.py splits one suite into several files.")
        bad = bad or fails
    return said, bad


def main(argv: list) -> int:
    if len(argv) != 2:
        print("usage: slow_test_files.py <recdir> <cost-table>", file=sys.stderr)
        return 2
    records, times = Path(argv[0]), []
    for n, path in enumerate((records / "files").read_text(encoding="utf-8").splitlines(), 1):
        try:
            times.append((path, int((records / f"{n}.time").read_text())))
        except (OSError, ValueError):       # it left no time: its own failure is reported already
            continue
    said, bad = judge(times, costs(Path(argv[1])), os.environ.get("CHANGED_TESTS", "").split())
    print("\n".join(said), end="\n" if said else "")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
