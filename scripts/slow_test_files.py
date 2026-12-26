#!/usr/bin/env python3
"""Names the test files of a CI leg that took long, before one is stopped at its time limit in somebody else's PR.

usage: slow_test_files.py <recdir> <cost-table>                                warns of each file over WARN_S
       slow_test_files.py --again <recdir> <cost-table> <workers> <seconds>     then, in a leg that is green otherwise
<recdir> holds `files` (one path a line) and `<line number>.time`, as scripts/parallel-suite-lane.sh leaves them.
CHANGED_TESTS: the test files the pull request adds or changes, separated by spaces; empty on a push.

--again runs each slow file of this pull request once more and exits 1 when that takes over WARN_S too. One that the
cost table already has as slow is left out, and a slow file that was there before fails nobody. <seconds>: how long the
leg's step has run.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

WARN_S = 90
# The second runs are over by then, whatever they do: the job has 20 minutes, setup and upload included.
STEP_S = 900
# What one round of them takes at most: a file is stopped once it is over WARN_S, and the worktrees need a moment.
ROUND_S = 110
LANE = ["bash", "scripts/parallel-suite-lane.sh"]
# As the leg's first run, except for the limit.
COMMAND = ["env", "SUTANDO_TEST_SUBPROCESS_COVERAGE=1", "PYTHONFAULTHANDLER=1", "timeout", "-k", "5", "-s", "ABRT",
           str(WARN_S + 1), "python3", "-m", "coverage", "run", "--rcfile=.coveragerc"]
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


def note(kind: str, path: str, text: str) -> str:
    return f"::{kind} file={path},title=Slow test file::{path} {text}"


def warnings(times: list, known: dict, changed: list) -> list:
    said = []
    for path, took in times:
        if took > WARN_S:
            cost = f"{known[path]} s" if path in known else "not in the table"
            what = "This pull request adds or changes it: please make it faster or split it" if is_changed(path, changed) \
                else "Please make it faster or split it before it is stopped in somebody else's pull request"
            said.append(note("warning", path, f"took {took} s; tests/python-suite-costs.txt: {cost}. A file is stopped at its "
                             f"time limit, and a slow runner may take 2.6 times as long. {what} (tests/_helpers/suite_parts.py "
                             "makes several files of one suite)."))
    return said


def read_times(records: Path) -> list:
    """[(path, seconds)] of the files that left a time; one that did not has its own failure."""
    times = []
    for n, path in enumerate((records / "files").read_text(encoding="utf-8").splitlines(), 1):
        try:
            times.append((path, int((records / f"{n}.time").read_text())))
        except (OSError, ValueError):
            continue
    return times


def run_again(paths: list, workers: int) -> dict:
    """{path: seconds, or None when it did not end well for another reason}."""
    fragments = set(Path().glob(".coverage.*"))
    with tempfile.TemporaryDirectory() as tmp:
        records = Path(tmp)
        (records / "files").write_text("".join(f"{p}\n" for p in paths), encoding="utf-8")
        subprocess.run([*LANE, str(min(workers, len(paths))), str(records / "files"), tmp, *COMMAND], check=False)
        took = dict(read_times(records))
        for n, path in enumerate(paths, 1):
            code = (records / f"{n}.rc").read_text().strip() if (records / f"{n}.rc").exists() else ""
            if code in ("124", "137"):
                took[path] = max(took.get(path, 0), WARN_S + 1)
            elif code != "0":
                took[path] = None
    for extra in set(Path().glob(".coverage.*")) - fragments:       # this run's; the leg's own data is complete
        extra.unlink()
    return took


def again(times: list, known: dict, changed: list, workers: int, elapsed: int) -> int:
    first = {path: took for path, took in times
             if took > WARN_S and known.get(path, 0) <= WARN_S and is_changed(path, changed)}
    room = max(0, (STEP_S - elapsed) // ROUND_S) * workers
    paths, bad = list(first)[:room], 0
    for path in list(first)[room:]:
        print(note("warning", path, f"took {first[path]} s, and there was no time left to run it again."))
    for path, took in (run_again(paths, workers) if paths else {}).items():
        if took is not None and took > WARN_S:
            bad = 1
            print(note("error", path, f"took {first[path]} s, and over {WARN_S} s again in a second run. This pull request adds or "
                       "changes it, so please make it faster or split it before the merge (tests/_helpers/suite_parts.py makes "
                       "several files of one suite). If neither is possible, put its time into tests/python-suite-costs.txt "
                       "and say why in the pull request."))
        else:
            how = f"took {took} s" if took is not None else "failed, which its first run did not"
            print(f"{path}: {first[path]} s at first; the second run {how}. It fails nothing here.")
    return bad


def main(argv: list) -> int:
    second = argv[:1] == ["--again"]
    args = argv[1:] if second else argv
    if len(args) != (4 if second else 2):
        print("usage: slow_test_files.py <recdir> <cost-table>\n"
              "       slow_test_files.py --again <recdir> <cost-table> <workers> <seconds>", file=sys.stderr)
        return 2
    times, known = read_times(Path(args[0])), costs(Path(args[1]))
    changed = os.environ.get("CHANGED_TESTS", "").split()
    if second:
        return again(times, known, changed, int(args[2]), int(args[3]))
    for line in warnings(times, known, changed):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
