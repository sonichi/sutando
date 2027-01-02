#!/usr/bin/env python3
"""Keep the core's detached input monitor on the code that is on disk.

The monitor (core-input-watch.py) is started once, outside the core's session, and outlives
every core restart, so a monitor started before a change never runs it. The launchers stamp
the monitor they start (`--launch-stamp`) with a version of every repo file it loads in its own
process, and on each later run retire one whose stamp differs, then start a new one.

    core_monitor_reload.py files
        the repo files the monitor loads in its own process, one per line
    core_monitor_reload.py ensure --socket S --session N --out F --log L --version V -- <monitor argv>
        one monitor for this socket, on version V: starts it when none runs, replaces one on
        another version, else leaves what runs (the reason is on stderr). Always exits 0.

A process probe that cannot answer (pgrep failing with anything but "no match", an unreadable
command line, an unreadable ancestor) is never read as "absent" or "not ours": nothing is
stopped and nothing is started, and one line says why. Windows has no pgrep or ps: its process
table is read instead, a monitor that ended is started again, and one that runs is never replaced.

`ensure` reads what is running, decides, stops, starts and confirms under one lock per socket
and session (an flock on <workspace>/state/locks/, released when its holder dies), so two
launchers racing never both start one, and neither stops the other's new monitor. A caller that
cannot have the lock in LOCK_WAIT_S starts nothing.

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
import contextlib
import hashlib
import json
import os
import re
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
START_CONFIRM_S = 5.0
# Longer than one holder's whole turn (a stop, then a start), so a waiter outlasts a normal one.
LOCK_WAIT_S = STOP_WAIT_S + START_CONFIRM_S + 5.0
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


def code_version(src: Path = SRC) -> str:
    """One hash of every repo file a monitor loads (`monitor_files`), names and contents; "" when one cannot
    be read, so a checkout caught half-way through an update names no version."""
    digest, src = hashlib.sha256(), Path(src).resolve()
    files = monitor_files(src)
    try:
        for path in files:
            digest.update(f"{path.relative_to(src)}\0".encode("utf-8") + hashlib.sha256(path.read_bytes()).digest())
    except (OSError, ValueError):
        return ""
    return digest.hexdigest()[:32] if files else ""


def tick_lock_path(out: str) -> Path:
    """The lock a worker seat's monitor holds through each of its ticks, by its state file."""
    return Path(os.path.dirname(os.path.abspath(out))) / "locks" / f"monitor-tick-{os.path.basename(out)}.lock"


class TickLock:
    """Held by a worker seat's monitor except while it sleeps between ticks, so whoever takes it knows no
    answer or key press of that monitor is under way. `held` is False from the first time it cannot be taken,
    for good: that monitor ticks without it and its reading says so (`reading`)."""

    def __init__(self, out: str):
        self._fd, self.held, self.told, self.out = None, True, False, out
        try:
            path = tick_lock_path(out)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            pass

    def __del__(self):
        if self._fd is not None:
            os.close(self._fd)

    def reading(self) -> dict:
        """What the monitor's state file says of its lock (`tick_lock`), bound to this process."""
        return {"pid": os.getpid(), "held": self.held}

    def take(self) -> bool:
        """Whether the lock was taken; once False, always False."""
        import file_lock
        try:
            if self.held and self._fd is not None:
                file_lock.lock_fd(self._fd)
                return True
        except OSError:
            pass
        self.held = False
        return False

    def drop(self) -> None:
        import file_lock
        if self._fd is not None:
            with contextlib.suppress(OSError):
                file_lock.unlock_fd(self._fd)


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
    # normcase: Windows takes a path in any case and either slash; elsewhere it changes nothing.
    return a == b or os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def is_monitor(argv: Optional[List[str]]) -> bool:
    return bool(argv) and any(os.path.normcase(os.path.basename(word)) == MONITOR for word in argv[:3])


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


class Indeterminate(Exception):
    """A process probe that could not answer. Never read as "absent" or "not ours": the caller
    stops nothing and starts nothing."""


def _parent(pid: int) -> int:
    import subprocess
    try:
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise Indeterminate(f"ps could not run ({type(e).__name__})")
    word = r.stdout.strip()
    if r.returncode != 0 or not word.isdigit():
        raise Indeterminate(f"ps did not name the parent of {pid}")
    return int(word)


def ancestors(pid: Optional[int] = None, parent: Callable[[int], int] = _parent) -> set:
    """This process and every process above it. Raises Indeterminate when one cannot be read."""
    found, at = set(), os.getpid() if pid is None else pid
    while at and at > 1 and at not in found:
        found.add(at)
        at = parent(at)
    return found


def _exited(pid: int) -> bool:
    """A pid that still exists but has no argv: True when ps says it is a zombie."""
    import subprocess
    try:
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        raise Indeterminate(f"ps could not run ({type(e).__name__})")
    if r.returncode == 1 and not r.stdout.strip():
        return True
    if r.returncode != 0 or not r.stdout.strip():
        raise Indeterminate(f"ps could not read process {pid}")
    return r.stdout.strip().startswith("Z")


def _argv(pid: int, exists=None, read=None, exited=_exited) -> Optional[List[str]]:
    """The argv of `pid`; None only when it is confirmed gone. Raises Indeterminate otherwise."""
    if read is None:
        if os.name == "nt" and exists is None:
            return _windows_argv(pid)
        from watcher_identity import proc_argv_vector as read
    argv = read(pid)
    if argv:
        return argv
    if os.name == "nt" and exists is None:
        raise Indeterminate(f"the command line of process {pid} could not be read")
    try:
        (exists or (lambda p: os.kill(p, 0)))(pid)
    except ProcessLookupError:
        return None
    except OSError as e:
        raise Indeterminate(f"process {pid} could not be read ({type(e).__name__})")
    if exited(pid):
        return None
    raise Indeterminate(f"the command line of process {pid} could not be read")


def _windows_argvs() -> dict:
    """pid -> argv from Windows' process table, for pgrep and ps, which it lacks. Raises Indeterminate
    when the table cannot be read. A process whose command line is hidden from this user is not in it."""
    from sutando_platform import process_snapshot
    from windows_process import split_command_line
    table = process_snapshot()
    if table is None:
        raise Indeterminate("the process table could not be read")
    found = {}
    for line in table.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            found[int(parts[0])] = split_command_line(parts[2]) or \
                [w.replace('"', "") for w in re.findall(r'(?:"[^"]*"|[^ \t"])+', parts[2])]
    return found


def _windows_argv(pid: int) -> Optional[List[str]]:
    """`_argv` on Windows: a process confirmed gone is None, so what cannot be read ends with its process."""
    from outbox import pid_alive
    if pid_alive(pid) is False:
        return None
    argv = _windows_argvs().get(pid)
    if argv:
        return argv
    raise Indeterminate(f"the command line of process {pid} could not be read")


def stop(pid: int, same: Callable[[int], bool], kill=os.kill, wait_s: float = STOP_WAIT_S,
         sleep=time.sleep) -> bool:
    """SIGTERM `pid` if it is still the process `same` accepts, and wait for it to be gone.
    Raises Indeterminate, with nothing signalled, when the read before the signal cannot answer."""
    if not same(pid):
        return True
    try:
        kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + wait_s
    while True:
        try:
            if not same(pid):
                return True
        except Indeterminate:
            pass  # not known to be gone: keep waiting, and at the deadline it counts as still there
        if time.monotonic() >= deadline:
            return False
        sleep(0.1)


def retire(socket: str, session: str, out: str, version: str, pids: Iterable[int], *,
           argv_of: Callable[[int], Optional[List[str]]] = _argv, kill=os.kill, hold=None,
           lineage: Optional[set] = None, wait_s: float = STOP_WAIT_S,
           say: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> int:
    """START when a monitor on another version was stopped and none is left, else STAY."""
    try:
        return _retire(socket, session, out, version, pids, argv_of, kill, hold, lineage, wait_s, say)
    except Indeterminate as e:
        say(f"  ⚠ core monitor not checked: {e}; nothing stopped, nothing started")
        return STAY


def _retire(socket, session, out, version, pids, argv_of, kill, hold, lineage, wait_s, say) -> int:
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
    if os.name == "nt" and lineage is None:
        say("  ⚠ core monitor is on older code; on Windows it is not replaced while it runs, a launch after "
            "it ended starts the current one")
        return STAY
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


def liveness_pattern(socket: str) -> str:
    """The `pgrep -f` pattern for a core monitor on this socket. Socket only: a host's own copy
    may spell --out differently. A worker seat's monitor spells `--socket=` and never matches."""
    return f"core-input-watch\\.py .*--socket {socket}( |$)"


def _pgrep(socket: str) -> Optional[List[int]]:
    """Pids matching the pattern; None when pgrep says nothing matches (exit 1). Any other
    exit, a pgrep that cannot run and output that is not a list of pids raise Indeterminate."""
    if os.name == "nt":
        return [pid for pid, argv in _windows_argvs().items()
                if is_monitor(argv) and not _flag(argv, "--seat")
                and _same_path(_flag(argv, "--socket"), socket)] or None
    import subprocess
    try:
        r = subprocess.run(["pgrep", "-f", liveness_pattern(socket)], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        raise Indeterminate(f"pgrep could not run ({type(e).__name__})")
    if r.returncode == 1 and not r.stdout.strip():
        return None
    words = r.stdout.split()
    if r.returncode != 0:
        raise Indeterminate(f"pgrep failed (exit {r.returncode})")
    if not words or not all(w.isdigit() and int(w) > 1 for w in words):
        raise Indeterminate("pgrep did not answer with a list of processes")
    return [int(w) for w in words]


def _spawn(command: List[str], log: str):
    import subprocess
    with open(log, "wb") as out:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)


def _is_this_command(argv: Optional[List[str]]) -> bool:
    return bool(argv) and any(os.path.basename(word) == os.path.basename(__file__) for word in argv[:3])


def lock_path(socket: str, session: str, out: str) -> Path:
    key = hashlib.sha256(f"{os.path.normcase(socket)}\0{session}".encode("utf-8")).hexdigest()[:16]
    return Path(os.path.dirname(os.path.abspath(out))) / "locks" / f"core-monitor-{key}.lock"


@contextlib.contextmanager
def locked(path: Path, wait_s: float, sleep=time.sleep):
    """True inside while this process holds the exclusive flock on `path`, False when it could
    not be had in `wait_s`. The kernel drops it when the holder exits, however it exits."""
    from file_lock import try_lock_fd, unlock_fd
    fd, mine = None, False
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
            deadline = time.monotonic() + wait_s
            while True:
                mine = try_lock_fd(fd)
                if mine or time.monotonic() >= deadline:
                    break
                sleep(0.1)
        except OSError:
            mine = False
        yield mine
    finally:
        if fd is not None:
            try:
                if mine:
                    unlock_fd(fd)
            finally:
                os.close(fd)


def _confirm(proc, argv_of, wait_s: float, sleep=time.sleep) -> Optional[int]:
    """None once the started monitor is a running monitor process, else its exit code (-1: not seen)."""
    deadline = time.monotonic() + wait_s
    while True:
        code = proc.poll()
        if code is not None:
            return code
        try:
            if is_monitor(argv_of(proc.pid)):
                return None
        except Indeterminate:
            pass
        if time.monotonic() >= deadline:
            return -1
        sleep(0.05)


def ensure(socket: str, session: str, out: str, version: str, command: List[str], log: str, *,
           pgrep: Callable[[str], Optional[List[int]]] = _pgrep, spawn=_spawn,
           argv_of: Callable[[int], Optional[List[str]]] = _argv, kill=os.kill, hold=None,
           lineage: Optional[set] = None, lock_wait_s: float = LOCK_WAIT_S, wait_s: float = STOP_WAIT_S,
           confirm_s: float = START_CONFIRM_S, lock=locked,
           say: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> Optional[int]:
    """The pid of the monitor this call started, else None. Everything from the first read of
    what runs to the confirmed start happens while this process holds the socket's lock."""
    with lock(lock_path(socket, session, out), lock_wait_s) as mine:
        if not mine:
            say("  ⚠ core monitor not checked: another launcher holds its lock; nothing started")
            return None
        try:
            pids = pgrep(socket)
            # This command, here or in another launcher, names the monitor's argv too; it is no monitor.
            if pids and not [p for p in pids if not _is_this_command(argv_of(p))]:
                pids = None
        except Indeterminate as e:
            say(f"  ⚠ core monitor not checked: {e}; nothing stopped, nothing started")
            return None
        if pids is not None:
            if not version:
                return None  # running, and nothing to compare it by
            if retire(socket, session, out, version, pids, argv_of=argv_of, kill=kill, hold=hold,
                      lineage=lineage, wait_s=wait_s, say=say) != START:
                return None
        try:
            proc = spawn(list(command) + ([STAMP_FLAG, version] if version else []), log)
        except OSError as e:
            say(f"  ⚠ core monitor not started: {type(e).__name__}")
            return None
        code = _confirm(proc, argv_of, confirm_s)
        if code == -1:
            say(f"  ⚠ core monitor {proc.pid} started but could not be confirmed running; its log: {log}")
        elif code:
            say(f"  ⚠ core monitor did not stay up (exit {code}); its log: {log}")
        return proc.pid


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("files")
    e = sub.add_parser("ensure")
    for name in ("--socket", "--session", "--out", "--log"):
        e.add_argument(name, required=True)
    e.add_argument("--version", default="")
    e.add_argument("command", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "files":
        print("\n".join(str(p) for p in monitor_files()))
        return 0
    ensure(a.socket, a.session, a.out, a.version, a.command, a.log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
