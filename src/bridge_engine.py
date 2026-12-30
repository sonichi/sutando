"""Whether each running channel bridge runs from this core's engine checkout.

A bridge resolves its workspace from the checkout it was started from, so a
bridge left running from another install's engine can write tasks this core
never reads. Read-only: the probe takes each live bridge's script path from its
real argv vector, as the Python interpreter's first script operand (trailing
arguments allowed; cwd only for a relative path), and compares it with this
engine directory. A non-Python process naming the script (an editor, a pager) is
ignored; a process whose argv vector cannot be read is unknown.
"""
from __future__ import annotations

import ntpath
import os
import re
import subprocess
import sys
from functools import cached_property
from pathlib import Path
from typing import Callable, Optional

CHECK_NAME = "bridge-engine-match"
BRIDGE_SCRIPTS = {
    "telegram-bridge": "telegram-bridge.py",
    "discord-bridge": "discord-bridge.py",
    "slack-bridge": "slack-bridge.py",
}


_VALUE_FLAGS = "XWQ"  # a short flag whose value is attached or is the next token
_MODE_FLAGS = "cm"  # the interpreter runs a string or a module, not a file


def _option(tok: str) -> str:
    """"mode" (-c/-m, attached or combined), "takes-next" or "flag" for a
    option token. Of the long options only one takes a value."""
    if tok.startswith("--"):
        return "takes-next" if tok == "--check-hash-based-pycs" else "flag"
    for i, ch in enumerate(tok[1:], start=1):
        if ch in _MODE_FLAGS:
            return "mode"
        if ch in _VALUE_FLAGS:
            return "flag" if i + 1 < len(tok) else "takes-next"
    return "flag"


def _is_interpreter(token: str) -> bool:
    return re.fullmatch(r"[Pp]ython(3(\.\d+)?t?d?)?", os.path.basename(token)) is not None


def _first_operand(tokens: "list[str]") -> Optional[str]:
    """The script operand of `<interpreter> [options] <script> ...`, or None."""
    i = _skip_options(tokens, 1)
    if i is None or i >= len(tokens):
        return None
    return tokens[i]


def _skip_options(tokens: "list[str]", i: int) -> Optional[int]:
    """Index of the first operand at or after `i`, or None for an execution mode."""
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-":
            return None
        if tok == "--":
            return i + 1
        if not tok.startswith("-"):
            return i
        kind = _option(tok)
        if kind == "mode":
            return None
        i += 2 if kind == "takes-next" else 1
    return i


class WindowsBridges:
    """A single lazy process snapshot for the bridges in one status report."""

    @cached_property
    def rows(self):
        from sutando_platform import windows_process_rows
        return windows_process_rows()

    def running(self, pattern: str) -> Optional[list[str]]:
        """PIDs for one of the registry's script patterns; None when a scan can't rule the bridge out."""
        scripts = (*BRIDGE_SCRIPTS.values(), "remote-gateway-bridge.py")
        script = next((name for name in scripts if re.fullmatch(pattern, name)), None)
        if not script:
            return None
        paths = self.operands(script)
        if paths is None:
            return None
        found = [pid for pid, path in paths.items() if path]
        return found if found or not paths else None

    def operands(self, script: str) -> Optional[dict[str, Optional[str]]]:
        """Map candidate PIDs to scripts. A missing path means the command could not be read.
        A bridge starts with no words after its script; with some it is a one-off command."""
        from sutando_platform import split_windows_command
        if self.rows is None:
            return None
        paths, arguments, parents = {}, {}, {}
        for pid, parent, command in self.rows:
            if not command:
                paths[str(pid)] = None
                continue
            if script not in command.replace('"', "").casefold():
                continue
            argv = split_windows_command(command)
            if not argv or "\ufffd" in command:
                paths[str(pid)] = None
                continue
            program = ntpath.basename(argv[0]).casefold().removesuffix(".exe")
            if program != "pythonw" and not _is_interpreter(program):
                continue
            index = _skip_options(argv, 1)
            if index is None or index >= len(argv) or index != len(argv) - 1:
                continue
            if ntpath.basename(argv[index]).casefold() == script:
                paths[str(pid)] = argv[index]
                arguments[str(pid)], parents[str(pid)] = argv[1:], str(parent)
        # A venv's python.exe runs the real interpreter as a child with the same arguments.
        launchers = {parent for pid, parent in parents.items() if arguments.get(parent) == arguments[pid]}
        return {pid: path for pid, path in paths.items() if pid not in launchers}


def _argv_vector(pid):
    import watcher_identity  # noqa: PLC0415
    return watcher_identity.proc_argv_vector(pid)


def read_argv(pid: str) -> Optional["list[str]"]:
    """The real argv vector, or None: a flattened `ps` line is never parsed."""
    return _argv_vector(pid) or None


def read_cwd(pid: str, proc_root: str = "/proc") -> str:
    proc = Path(proc_root) / str(pid) / "cwd"
    if os.path.lexists(proc):
        try:
            return os.readlink(proc)
        except OSError:
            return ""
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return next((ln[1:] for ln in out.splitlines() if ln.startswith("n")), "")


def _same_dir(a: str, b: str) -> bool:
    """Two spellings of one folder: equal, or a case variant on a case-insensitive volume."""
    if a == b:
        return True
    if a.casefold() != b.casefold():
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _judge(name: str, script: str, pid, engine: str, argv_of, cwd_of) -> "tuple[str, str]":
    """("match" | "other" | "unknown" | "ignored", a finished line) for one process."""
    argv = argv_of(pid)
    if not isinstance(argv, (list, tuple)) or not argv or \
            not all(isinstance(a, str) for a in argv):
        return "unknown", (f"{name} pid {pid}: argv vector unreadable "
                           "(a flattened ps command line is ambiguous, so it is not parsed)")
    if not _is_interpreter(argv[0]):
        return "ignored", ""
    token = _first_operand(list(argv))
    if token is None or os.path.basename(token) != script:
        return "unknown", (f"{name} pid {pid}: the interpreter's first script operand "
                           f"is not {script}")
    return _judge_path(name, pid, token, engine, cwd_of)


def _judge_path(name, pid, token, engine, cwd_of) -> tuple[str, str]:
    if token is None:
        return "unknown", f"{name} pid {pid}: command line unreadable"
    path = Path(token)
    if not path.is_absolute():
        cwd = cwd_of(pid) if cwd_of else ""
        if not cwd:
            return "unknown", f"{name} pid {pid}: relative script path and cwd unreadable"
        path = Path(cwd) / path
    runs_from = Path(os.path.realpath(path)).parent.parent
    if _same_dir(os.path.realpath(runs_from), engine):
        return "match", f"{name} pid {pid}"
    return "other", (f"{name} pid {pid} runs from {runs_from}, not this app's engine ({engine}); "
                     "its tasks may go to another workspace. Restart it from the desktop app")


def check_bridge_engine_match(engine_dir, list_pids: Callable[[str], "tuple[list, bool]"],
                              argv_of: Optional[Callable] = None,
                              cwd_of: Optional[Callable] = None,
                              platform: Optional[str] = None) -> dict:
    """`list_pids(script)` returns (pids, scanned); a failed scan is unknown, not absence."""
    windows = None
    if (platform or sys.platform).startswith("win") and argv_of is None:
        windows = WindowsBridges()
    else:
        argv_of = argv_of or read_argv
        cwd_of = cwd_of or read_cwd
    engine = os.path.realpath(engine_dir)
    found = {"match": [], "other": [], "unknown": [], "ignored": []}
    for name, script in BRIDGE_SCRIPTS.items():
        if windows:
            paths = windows.operands(script)
            pids, scanned = paths or (), paths is not None
        else:
            pids, scanned = list_pids(script)
        if not scanned:
            found["unknown"].append(f"{name}: process scan failed")
        for pid in pids:
            try:
                if windows:
                    kind, line = _judge_path(name, pid, paths[pid], engine, cwd_of)
                else:
                    kind, line = _judge(name, script, pid, engine, argv_of, cwd_of)
            except Exception as exc:  # noqa: BLE001 — one process never fails the probe
                kind, line = "unknown", f"{name} pid {pid}: unreadable ({type(exc).__name__})"
            found[kind].append(line)
    unknown = f"engine unknown: {'; '.join(found['unknown'])}" if found["unknown"] else ""
    if found["other"]:
        return {"name": CHECK_NAME, "status": "warn",
                "detail": "; ".join(found["other"]) + (f". Also {unknown}" if unknown else "")}
    if unknown:
        lead = f"{len(found['match'])} bridge(s) run from this engine; " if found["match"] else ""
        return {"name": CHECK_NAME, "status": "unknown", "detail": lead + unknown}
    if not found["match"]:
        return {"name": CHECK_NAME, "status": "ok", "detail": "no bridge running"}
    return {"name": CHECK_NAME, "status": "ok",
            "detail": f"{len(found['match'])} bridge(s) run from this engine"}
