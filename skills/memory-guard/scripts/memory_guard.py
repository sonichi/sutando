#!/usr/bin/env python3
"""Keep heavy local work under the container's memory limit (cgroup v2).

    memory_guard.py status [--json]
    memory_guard.py run [--max-fraction F] -- CMD [ARG...]

`status` prints the limit, what is in use and the headroom. `run` starts CMD in its own
process group and stops that group when the container's working set (memory.current minus
file cache, which the kernel reclaims before it kills) reaches F of memory.max; it then
prints one `memory-guard: stopped ...` line on stderr and exits 3. With no cgroup v2 limit
found (a Mac, cgroup v1, an unlimited cgroup) `run` only runs CMD and returns its exit status.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
MANIFEST = SKILL_DIR / "manifest.json"
sys.path.insert(0, str(SKILL_DIR.parent.parent / "src"))  # lint-workspace-resolution: allow-repo-root

DEFAULT_CGROUP = Path("/sys/fs/cgroup")
DEFAULT_FRACTION = 0.85
STOPPED_EXIT = 3
MIB = 1024 * 1024
# memory.max past this is the kernel's "no limit" spelled as a number.
_UNLIMITED = 1 << 60


def _read(cg: Path, name: str) -> "str | None":
    try:
        return (cg / name).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _int(text: "str | None") -> "int | None":
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def _field(text: "str | None", key: str) -> "int | None":
    for line in (text or "").splitlines():
        k, _, v = line.partition(" ")
        if k == key:
            return _int(v.strip())
    return None


def _keyed(cg: Path, name: str, key: str) -> "int | None":
    return _field(_read(cg, name), key)


def limit_bytes(cg: Path) -> "int | None":
    """memory.max in bytes, or None when there is no limit to guard."""
    value = _int(_read(cg, "memory.max"))
    return value if value and value < _UNLIMITED else None


def working_set(cg: Path) -> "int | None":
    current = _int(_read(cg, "memory.current"))
    # One read, so a page moving between the two lists is not missed or counted twice.
    stat = _read(cg, "memory.stat")
    inactive, active = _field(stat, "inactive_file"), _field(stat, "active_file")
    if current is None or inactive is None or active is None:
        return None
    return max(0, current - inactive - active)


def snapshot(cg: Path) -> dict:
    limit, used = limit_bytes(cg), working_set(cg)
    return {"limit_bytes": limit, "working_set_bytes": used,
            "headroom_bytes": None if limit is None or used is None else max(0, limit - used),
            "peak_bytes": _int(_read(cg, "memory.peak")),
            "oom_kills": _keyed(cg, "memory.events", "oom_kill"),
            "oom_kills_whole_container": _read(cg, "memory.oom.group") == "1"}


def status_line(snap: dict) -> str:
    limit, used = snap["limit_bytes"], snap["working_set_bytes"]
    if limit is None:
        return "memory-guard: found no cgroup v2 memory limit (memory.max) here; nothing to guard."
    if used is None:
        return f"memory-guard: limit {limit // MIB} MiB; current use unreadable."
    line = (f"memory-guard: limit {limit // MIB} MiB, in use {used // MIB} MiB "
            f"({100 * used // limit}%), headroom {snap['headroom_bytes'] // MIB} MiB.")
    if snap["oom_kills_whole_container"]:
        line += " Going over the limit restarts the whole container, this session included."
    return line


def fraction(cli: "str | None") -> float:
    raw = ""
    try:
        from skill_config import config_value
        raw = config_value("MEMORY_GUARD_MAX_FRACTION", MANIFEST, cli=cli)
    except Exception:  # noqa: BLE001 - an unreadable setting is the default
        raw = cli or ""
    try:
        value = float(raw) if raw else DEFAULT_FRACTION
    except ValueError:
        value = None
    if value is not None and 0.1 <= value <= 0.98:
        return value
    # Only a value typed for this run may refuse it; a stored one must not block every command.
    if cli is not None and cli.strip():
        raise SystemExit(f"memory-guard: --max-fraction must be a number from 0.1 to 0.98, got {raw!r}")
    print(f"memory-guard: ignoring MEMORY_GUARD_MAX_FRACTION={raw!r} (need a number from 0.1 to "
          f"0.98); using {DEFAULT_FRACTION}.", file=sys.stderr, flush=True)
    return DEFAULT_FRACTION


def _live_group_members(pgid: int, proc_dir: Path = Path("/proc")) -> "int | None":
    """How many processes in the group are not zombies, or None where /proc is not readable or
    any member's record could not be read (the caller then keeps the signal probe's answer)."""
    try:
        pids = [n for n in os.listdir(proc_dir) if n.isdigit()]
    except OSError:
        return None
    live = 0
    for pid in pids:
        try:
            fields = (proc_dir / pid / "stat").read_text().rpartition(")")[2].split()
            state, group = fields[0], int(fields[2])
        except FileNotFoundError:
            continue  # exited between the listing and the read
        except (OSError, ValueError, IndexError):
            return None  # an unreadable or malformed record is unknown, not a dead process
        if group == pgid and state not in ("Z", "X"):
            live += 1
    return live


def _group_alive(proc: subprocess.Popen) -> bool:
    proc.poll()  # reap the leader, or its zombie keeps the group alive
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM when only a zombie is left
        return False
    # Linux: signalling succeeds on a zombie nobody reaped (a PID 1 that never waits), so count live ones.
    live = _live_group_members(proc.pid)
    return live is None or live > 0


def _stop_group(proc: subprocess.Popen, grace_s: float, first: int = signal.SIGTERM,
                emergency=None) -> None:
    """Signal the whole group, then SIGKILL whatever in it outlives the grace, or at once when
    `emergency()` says memory kept climbing after the first signal."""
    try:
        os.killpg(proc.pid, first)
    except (ProcessLookupError, PermissionError):
        proc.wait()
        return
    deadline = time.monotonic() + grace_s
    while _group_alive(proc):
        if time.monotonic() >= deadline or (emergency is not None and emergency()):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            break
        time.sleep(0.05)
    proc.wait()


def _exit_status(returncode: int) -> int:
    """A command killed by signal N exits 128+N, as a shell reports it."""
    return 128 - returncode if returncode < 0 else returncode


class _Cancelled(Exception):
    pass


def run(cmd: "list[str]", cg: Path, max_fraction: float, interval_s: float = 0.25,
        grace_s: float = 5.0) -> int:
    limit = limit_bytes(cg)
    try:
        proc = subprocess.Popen(cmd, start_new_session=True)
    except OSError as exc:
        print(f"memory-guard: cannot run {os.path.basename(cmd[0])}: {exc.strerror}",
              file=sys.stderr, flush=True)
        return 127 if isinstance(exc, FileNotFoundError) else 126
    cancelled: "list[int]" = []

    def forward(signum, _frame):
        if not cancelled:  # Popen's own wait may hold its lock here, so stop the group outside
            cancelled.append(signum)
            raise _Cancelled

    # The command has its own session, so the wrapper forwards cancellation on every path.
    sigs = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    # One the caller ignores (nohup, a script's background job) stays ignored.
    previous = {sig: signal.signal(sig, forward) for sig in sigs
                if signal.getsignal(sig) != signal.SIG_IGN}
    try:
        if limit is None:
            return _exit_status(proc.wait())
        return _watch(proc, cmd, cg, limit, max_fraction, interval_s, grace_s)
    except _Cancelled:
        _stop_group(proc, grace_s, cancelled[0])
        return 128 + cancelled[0]
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _describe(cmd: "list[str]") -> str:
    """The program and how many arguments it had; arguments can carry secrets, so never them."""
    n = len(cmd) - 1
    return f"{os.path.basename(cmd[0])} ({n} argument{'' if n == 1 else 's'})"


def _watch(proc: subprocess.Popen, cmd: "list[str]", cg: Path, limit: int, max_fraction: float,
           interval_s: float, grace_s: float) -> int:
    threshold = int(limit * max_fraction)
    # Halfway between the stop point and the limit: past it the TERM grace is no longer safe.
    emergency_at = int(limit * (1 + max_fraction) / 2)

    def emergency() -> bool:
        now = working_set(cg)
        return now is not None and now >= emergency_at

    warned = False
    while True:
        if proc.returncode is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=interval_s)
        else:
            time.sleep(interval_s)
        # Workers left behind by an exited leader are still guarded until the group is empty.
        if proc.returncode is not None and not _group_alive(proc):
            return _exit_status(proc.returncode)
        used = working_set(cg)
        if used is None and not warned:
            warned = True
            print(f"memory-guard: cannot read memory.current or memory.stat; "
                  f"{_describe(cmd)} is running unguarded until both can be read.",
                  file=sys.stderr, flush=True)
        if used is not None and used >= threshold:
            _stop_group(proc, grace_s, emergency=emergency)
            print(f"memory-guard: stopped {_describe(cmd)}: container memory "
                  f"{used // MIB} MiB reached {int(max_fraction * 100)}% of the "
                  f"{limit // MIB} MiB limit. Run less at once (fewer workers, one suite "
                  f"at a time) or leave this suite to CI.", file=sys.stderr, flush=True)
            return STOPPED_EXIT


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="memory_guard.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--cgroup-dir", type=Path, default=DEFAULT_CGROUP, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="print the limit, current use and headroom")
    st.add_argument("--json", action="store_true")
    rn = sub.add_parser("run", help="run a command, stopping it before the container hits its limit")
    rn.add_argument("--max-fraction", help=f"share of memory.max to stop at (default {DEFAULT_FRACTION})")
    rn.add_argument("--interval", type=float, default=0.25, help=argparse.SUPPRESS)
    rn.add_argument("--grace", type=float, default=5.0, help=argparse.SUPPRESS)
    rn.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if args.cmd == "status":
        snap = snapshot(args.cgroup_dir)
        print(json.dumps(snap) if args.json else status_line(snap))
        return 0
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        ap.error("run needs a command after --")
    return run(cmd, args.cgroup_dir, fraction(args.max_fraction), args.interval, args.grace)


if __name__ == "__main__":
    sys.exit(main())
