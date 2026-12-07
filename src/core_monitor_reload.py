#!/usr/bin/env python3
"""Keep the core's detached input monitor on the code that is on disk.

The monitor (core-input-watch.py) is started once, outside the core's session, and outlives
every core restart, so a monitor started before a change never runs it. The launchers stamp
the monitor they start (`--launch-stamp`) with a version of every repo file it loads in its own
process, and on each later run retire one whose stamp differs, then start a new one.

    core_monitor_reload.py files
        the repo files the monitor loads in its own process, one per line
    core_monitor_reload.py retire --socket S --session N --out F --version V --pids "P ..."
        exit 0: the monitor on another version was stopped, start one
        exit 10: what is running stays (current, not ours to stop, or busy); the reason is on stderr

`files` is read from the monitor's source: its imports, followed through every module under
src/ they reach (imports inside functions too), plus any sibling script a module names by file
name. That is a superset of what one monitor loads. Scripts the monitor runs as a separate
process (the account card and what it imports) load fresh on every run and need no stamp.

A stale monitor is stopped only when it is this socket's and session's core monitor by its own
argv, is not an ancestor of the caller, and holds nothing open: no gate on the pane, no answer
it just typed, no limit hold and no account continue. Otherwise it is left for the next run.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

SRC = Path(__file__).resolve().parent
MONITOR = "core-input-watch.py"
STAMP_FLAG = "--launch-stamp"
DEFAULT_SESSION = "sutando-core"
START, STAY = 0, 10
STOP_WAIT_S = 10.0
# Supervisor states in which the monitor has typed at, or raised a card for, what is on the pane.
GATE_STATES = ("blocked-known", "blocked-human")


def _dotted(tree: ast.AST, here: Path, src: Path) -> Iterable[Tuple[Path, str]]:
    """(directory to resolve from, dotted name) for every import statement in `tree`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield src, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = src
            if node.level:
                base = here
                for _ in range(node.level - 1):
                    base = base.parent
            if node.module:
                yield base, node.module
            for alias in node.names:
                yield base, f"{node.module}.{alias.name}" if node.module else alias.name


def _resolve(base: Path, dotted: str) -> List[Path]:
    """The repo files a dotted name loads from `base`: each package's __init__ and the module."""
    hits, at = [], base
    for part in dotted.split("."):
        if (at / part).is_dir():
            at = at / part
            if (at / "__init__.py").is_file():
                hits.append(at / "__init__.py")
        elif (at / f"{part}.py").is_file():
            hits.append(at / f"{part}.py")
            break
        else:
            break
    return hits


def _named_scripts(tree: ast.AST, here: Path) -> List[Path]:
    """Sibling scripts named by file name: how a module with a dash in its name is loaded."""
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(".py"):
            name = node.value.replace("\\", "/").rsplit("/", 1)[-1]
            if name and (here / name).is_file():
                hits.append(here / name)
    return hits


def monitor_files(src: Path = SRC, entry: str = MONITOR) -> List[Path]:
    """Every repo file the monitor loads in its own process, sorted."""
    src = Path(src).resolve()
    seen, todo = set(), [src / entry]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            continue
        for base, dotted in _dotted(tree, path.parent, src):
            todo.extend(_resolve(base, dotted) or _resolve(path.parent, dotted))
        todo.extend(_named_scripts(tree, path.parent))
    return sorted(seen)


def _flag(argv: List[str], name: str) -> Optional[str]:
    """The value of `name` in argv, spelled `name value` or `name=value`; the last one wins."""
    found = None
    for i, word in enumerate(argv):
        if word == name and i + 1 < len(argv):
            found = argv[i + 1]
        elif word.startswith(name + "="):
            found = word[len(name) + 1:]
    return found


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return a == b or os.path.realpath(a) == os.path.realpath(b)


def is_monitor(argv: Optional[List[str]]) -> bool:
    return bool(argv) and any(os.path.basename(word) == MONITOR for word in argv[:3])


def not_ours(argv: Optional[List[str]], socket: str, session: str, out: str) -> Optional[str]:
    """Why this process is not this socket's and session's core monitor, else None."""
    if not is_monitor(argv):
        return "it is not a core monitor process"
    if not _same_path(_flag(argv, "--socket"), socket):
        return "it watches another tmux socket"
    if (_flag(argv, "--session") or DEFAULT_SESSION) != session:
        return "it watches another session"
    if _flag(argv, "--seat"):
        return "it is a worker seat's monitor"
    if not _same_path(_flag(argv, "--out"), out):
        return "it writes another state file"
    return None


def busy(out: str, hold=None) -> Optional[str]:
    """What the running monitor holds open, else None. Unreadable evidence counts as open."""
    try:
        text = Path(out).read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError:
        return "its state file is unreadable"
    if text.strip():
        try:
            signal_ = json.loads(text)
        except ValueError:
            return "its state file is unreadable"
        if not isinstance(signal_, dict):
            return "its state file is unreadable"
        if signal_.get("state") in GATE_STATES:
            return "a gate is on the core's pane"
        if signal_.get("auto_answered"):
            return "it has just typed an answer"
    workspace = Path(os.path.dirname(os.path.dirname(os.path.abspath(out))))
    try:
        if hold is None:
            import core_limit_hold as hold
        if hold.active_hold(workspace):
            return "a limit hold is in force"
        if hold.account_continue_open(workspace):
            return "an account continue is open"
    except Exception:  # noqa: BLE001 - unknown is treated as open
        return "its limit hold could not be read"
    return None


def _parent(pid: int) -> Optional[int]:
    import subprocess
    try:
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def ancestors(pid: Optional[int] = None, parent: Callable[[int], Optional[int]] = _parent) -> set:
    found, at = set(), os.getpid() if pid is None else pid
    while at and at > 1 and at not in found:
        found.add(at)
        at = parent(at)
    return found


def _argv(pid: int) -> Optional[List[str]]:
    from watcher_identity import proc_argv_vector
    return proc_argv_vector(pid)


def stop(pid: int, same: Callable[[int], bool], kill=os.kill, wait_s: float = STOP_WAIT_S,
         sleep=time.sleep) -> bool:
    """SIGTERM `pid` if it is still the process `same` accepts, and wait for it to be gone."""
    if not same(pid):
        return True
    try:
        kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not same(pid):
            return True
        sleep(0.1)
    return not same(pid)


def retire(socket: str, session: str, out: str, version: str, pids: Iterable[int], *,
           argv_of: Callable[[int], Optional[List[str]]] = _argv, kill=os.kill, hold=None,
           lineage: Optional[set] = None, wait_s: float = STOP_WAIT_S,
           say: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> int:
    """START when a monitor on another version was stopped and none is left, else STAY."""
    stale, current = [], []
    for pid in pids:
        argv = argv_of(pid)
        if not is_monitor(argv):
            continue  # gone, or the pattern matched some other command line
        why = not_ours(argv, socket, session, out)
        if why:
            say(f"  ⚠ core monitor {pid} left running, not checked for new code: {why}")
            return STAY
        (current if _flag(argv, STAMP_FLAG) == version else stale).append(pid)
    if not stale:
        return STAY  # current, or a match that is no monitor: as before, nothing is started beside it
    lineage = ancestors() if lineage is None else lineage
    if any(pid in lineage for pid in stale):
        say("  ⚠ core monitor is on older code but started this launch; the next launcher run replaces it")
        return STAY
    why = busy(out, hold)
    if why:
        say(f"  ⚠ core monitor is on older code but not replaced now: {why}; the next launcher run "
            "after that replaces it")
        return STAY
    for pid in stale:
        first = argv_of(pid)

        def same(p, first=first):
            return first is not None and argv_of(p) == first and not_ours(first, socket, session, out) is None
        if not stop(pid, same, kill=kill, wait_s=wait_s):
            say(f"  ⚠ core monitor {pid} is on older code and did not stop; left running, no second one started")
            return STAY
        say(f"  core monitor {pid} was on older code: stopped, starting the current one")
    return STAY if current else START


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("files")
    r = sub.add_parser("retire")
    for name in ("--socket", "--session", "--out", "--version"):
        r.add_argument(name, required=True)
    r.add_argument("--pids", default="")
    a = ap.parse_args(argv)
    if a.cmd == "files":
        print("\n".join(str(p) for p in monitor_files()))
        return 0
    pids = [int(word) for word in a.pids.split() if word.isdigit() and int(word) > 1]
    if not pids:
        return STAY  # something matched but no pid is known: nothing can be confirmed
    return retire(a.socket, a.session, a.out, a.version, pids)


if __name__ == "__main__":
    sys.exit(main())
