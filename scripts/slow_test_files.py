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
# Files that run another test file in a way their text alone doesn't prove: they import or load it, then run its tests.
LISTED = {
    "tests/ag2-sparrow-claude-code-connect.test.py": "packages/ag2-sparrow/tests/test_claude_code_connect.py",
    "tests/ag2-sparrow-codex-local-connect.test.py": "packages/ag2-sparrow/tests/test_codex_local_connect.py",
    "tests/claude-local-exit-copy-mode.test.py": "packages/ag2-sparrow/tests/test_claude_code_adapter.py",
    "tests/gateway-poll-stall-exit.test.py": "packages/ag2-sparrow/tests/test_poll_stall_exit.py",
    "tests/pr-decision-mutations.test.py": "tests/pr-decision-evidence.test.py",
    "tests/room-history-window-mutations.test.py": "tests/room-history-window.test.py",
    "tests/room-ops-media.test.py": "skills/agent-room-ops/test_room_ops.py",
    "tests/room-ops-mention-body.test.py": "skills/agent-room-ops/test_room_ops.py",
    "tests/room-ops-refusal-skill-tests.test.py": "skills/agent-room-ops/test_room_ops.py",
}


def costs(table: Path) -> dict:
    rows = (line.split() for line in table.read_text(encoding="utf-8").splitlines() if not line.startswith("#"))
    return {row[1]: int(row[0]) for row in rows if len(row) == 2 and row[0].isdigit()}


def place(node, names: dict, here: str) -> "str | None":
    """The path an expression stands for, from the repository's root: Path(__file__).resolve().parents[1] / "tests" / "a.py".
    None as soon as a piece of it is anything else."""
    if isinstance(node, ast.Name):
        return here if node.id == "__file__" else place(names[node.id], {**names, node.id: ast.Constant(None)}, here) if node.id in names else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
        folder = place(node.left, names, here)
        return None if folder is None else os.path.normpath(os.path.join(folder, node.right.value))
    if isinstance(node, ast.Call) and ast.unparse(node.func) in ("Path", "str") and len(node.args) == 1:
        return place(node.args[0], names, here)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "resolve":
        return place(node.func.value, names, here)
    up = 1 if isinstance(node, ast.Attribute) and node.attr == "parent" else 0
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents" \
            and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
        node, up = node.value, node.slice.value + 1
    folder = place(node.value, names, here) if up else None
    for _ in range(up):
        folder = None if folder in (None, "", ".") else os.path.dirname(folder)     # None: above the root
    return folder


def at_import(tree) -> list:
    """The nodes that running the file runs: not the inside of a function, a class or a lambda."""
    found, todo = [], [tree]
    while todo:
        node = todo.pop()
        found.append(node)
        todo += [n for n in ast.iter_child_nodes(node)
                 if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))]
    return found


def runs(path: str) -> set:
    """The test files that `path` provably runs: what it gives to runpy.run_path as "__main__", the suite it is a part of
    (tests/_helpers/suite_parts.py), or what LISTED says. Naming, importing or loading one doesn't show that it runs."""
    found = {LISTED[path]} if path in LISTED else set()
    try:
        nodes = at_import(ast.parse(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, SyntaxError):
        return found
    names: dict = {}
    for n in nodes:
        if isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):     # a second value: which one counts isn't shown
                    names[target.id] = ast.Constant(None) if target.id in names else n.value
    for call in (n for n in nodes if isinstance(n, ast.Call)):
        said = ast.unparse(call.func)
        if said == "runpy.run_path" and len(call.args) == 1 and [ast.unparse(k) for k in call.keywords] == ["run_name='__main__'"]:
            found.add(place(call.args[0], names, path))
        elif said == "suite_parts.main" and [ast.unparse(a) for a in call.args] == ["__file__"]:
            base = re.sub(r"-part[1-9][0-9]*(?=\.test\.py$)", "", path)
            if base != path:
                found |= {base} | runs(base)
    return found - {None}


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
