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

import ast
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WARN_S = 90
# The second runs are over by then, set-up and clean-up included: the job has 20 minutes.
STEP_S = 900
# What one round of them needs: a file is stopped once it is over WARN_S, and the worktrees take a moment.
ROUND_S = 110
# What a round that is out of time gets to clean up before it is killed; part of its time, not on top.
CLEAN_S = 10
LANE = ["bash", "scripts/parallel-suite-lane.sh"]
# As the leg's first run, except for the limit.
COMMAND = ["env", "SUTANDO_TEST_SUBPROCESS_COVERAGE=1", "PYTHONFAULTHANDLER=1", "timeout", "-k", "5", "-s", "ABRT",
           str(WARN_S + 1), "python3", "-m", "coverage", "run", "--rcfile=.coveragerc"]
# A longer file is a suite of its own, whatever it borrows from another one.
WRAPPER_LINES = 60


def costs(table: Path) -> dict:
    rows = (line.split() for line in table.read_text(encoding="utf-8").splitlines() if not line.startswith("#"))
    return {row[1]: int(row[0]) for row in rows if len(row) == 2 and row[0].isdigit()}


def spelled(node, names: dict) -> list:
    """The text parts of a path expression, left to right: ROOT / "tests" / "test_a.py" is ["tests", "test_a.py"]."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, ast.Name):
        return spelled(names[node.id], {k: v for k, v in names.items() if k != node.id}) if node.id in names else []
    if isinstance(node, ast.BinOp):
        return spelled(node.left, names) + spelled(node.right, names)
    if isinstance(node, ast.Call):
        method = spelled(node.func.value, names) if isinstance(node.func, ast.Attribute) else []
        return method + [part for arg in node.args for part in spelled(arg, names)]
    return spelled(node.value, names) if isinstance(node, (ast.Attribute, ast.Subscript)) else []


def runs(path: str) -> set:
    """The test files that `path` runs instead of tests of its own: a part's suite (tests/_helpers/suite_parts.py), or
    what a short file without a test of its own gives to run_path or to an import. A mere mention is none."""
    base = re.sub(r"-part[1-9][0-9]*(?=\.test\.py$)", "", path)
    if base != path:
        return {base} | runs(base)
    try:
        text = Path(path).read_text(encoding="utf-8")
        nodes = list(ast.walk(ast.parse(text)))
    except (OSError, ValueError, SyntaxError):
        return set()
    if text.count("\n") >= WRAPPER_LINES or any(isinstance(n, ast.FunctionDef) and n.name.startswith("test") for n in nodes):
        return set()
    names = {n.targets[0].id: n.value for n in nodes
             if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
    folders, modules, found = [[]], [], []
    for n in nodes:
        if isinstance(n, ast.Import):
            modules += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            modules.append(n.module or "")
        elif isinstance(n, ast.Call):
            called = ast.unparse(n.func)
            if called.endswith("run_path") and n.args and "'__main__'" in map(ast.unparse, [k.value for k in n.keywords]):
                found.append(spelled(n.args[0], names))
            elif called.endswith("spec_from_file_location") and len(n.args) > 1:
                found.append(spelled(n.args[1], names))
            elif called == "sys.path.insert" and len(n.args) > 1:
                folders.append(spelled(n.args[1], names))
    found += [[*folder, f"{module}.py"] for module in modules for folder in folders]
    return {os.path.normpath(os.path.join(start, *parts)) for parts in found if parts for start in ("", os.path.dirname(path))}


def is_changed(path: str, changed: list) -> bool:
    return path in changed or bool(runs(path) & set(changed))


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


def family(pid: int) -> set:
    """The process and everything it started, also what has a process group of its own."""
    listed = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=False).stdout
    children: dict = {}
    for row in (line.split() for line in listed.splitlines()):
        children.setdefault(int(row[1]), []).append(int(row[0]))
    found, todo = set(), [pid]
    while todo:
        one = todo.pop()
        if one not in found:
            found.add(one)
            todo += children.get(one, [])
    return found


def within(seconds: float, command: list, said) -> bool:
    """Runs the command; False when it had to be stopped. It is over after `seconds`, with all it started."""
    end = time.monotonic() + seconds
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        proc.wait(timeout=max(0.1, seconds - CLEAN_S))
        return True
    except subprocess.TimeoutExpired:
        started = family(proc.pid)
        proc.terminate()
        try:
            proc.wait(timeout=max(0.1, end - time.monotonic() - 1))
        except subprocess.TimeoutExpired:
            started |= family(proc.pid)
        for pid in started:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                continue
        proc.wait(timeout=5)
        return False


def run_again(paths: list, workers: int, seconds: float) -> "dict | None":
    """{path: seconds, or None when it did not end well for another reason}; None when the time ran out."""
    fragments = set(Path().glob(".coverage.*"))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        records = Path(tmp)
        (records / "files").write_text("".join(f"{p}\n" for p in paths), encoding="utf-8")
        # Its words go to a file: a process that is left over must not keep the step's output open.
        with open(records / "lane.log", "wb") as said:
            ended = within(seconds, [*LANE, str(min(workers, len(paths))), str(records / "files"), tmp, *COMMAND], said)
        took = dict(read_times(records))
        for n, path in enumerate(paths, 1):
            code = (records / f"{n}.rc").read_text().strip() if (records / f"{n}.rc").exists() else ""
            if code in ("124", "137"):
                took[path] = max(took.get(path, 0), WARN_S + 1)
            elif code != "0":
                took[path] = None
    for extra in set(Path().glob(".coverage.*")) - fragments:       # this run's; the leg's own data is complete
        extra.unlink(missing_ok=True)
    return took if ended else None


def again(times: list, known: dict, changed: list, workers: int, elapsed: int) -> int:
    first = {path: took for path, took in times
             if took > WARN_S and known.get(path, 0) <= WARN_S and is_changed(path, changed)}
    paths, bad = list(first)[:max(0, (STEP_S - elapsed) // ROUND_S) * workers], 0
    seconds = min(STEP_S - elapsed, -(-len(paths) // workers) * ROUND_S)
    second = (run_again(paths, workers, seconds) if paths else {}) or {}
    for path, took in first.items():
        if path not in second:
            print(note("warning", path, f"took {took} s, and there was not enough time to see what it takes in a second run."))
        elif second[path] is not None and second[path] > WARN_S:
            bad = 1
            print(note("error", path, f"took {took} s, and over {WARN_S} s again in a second run. This pull request adds or "
                       "changes it, so please make it faster or split it before the merge (tests/_helpers/suite_parts.py makes "
                       "several files of one suite). If neither is possible, put its time into tests/python-suite-costs.txt "
                       "and say why in the pull request."))
        else:
            how = f"took {second[path]} s" if second[path] is not None else "failed, which its first run did not"
            print(f"{path}: {took} s at first; the second run {how}. It fails nothing here.")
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
        try:
            return again(times, known, changed, int(args[2]), int(args[3]))
        except Exception as exc:  # noqa: BLE001 - whatever goes wrong here, the leg's first run has decided
            print(f"::warning title=Slow test file::the second run of a slow test file did not work: {exc!r}")
            return 0
    for line in warnings(times, known, changed):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
