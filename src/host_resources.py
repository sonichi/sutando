#!/usr/bin/env python3
"""Share one computer between jobs of several agents and workspaces: core and memory budgets, and
named leases that one job holds at a time. No service runs: each job has a wrapper, and all wrappers
of a user decide under one file lock in one folder.

    host_resources.py run    --name TEXT [--need cores=4,memory_mb=5000] [--lease NAME]... -- COMMAND...
    host_resources.py submit (as run) [--id ID] [--log FILE]     starts it apart from the caller
    host_resources.py status [--json]          who holds what, who waits, and for what
    host_resources.py cancel ID [--wait]       requested | never_started | interrupted | finished_first | unknown
    host_resources.py result ID [--wait]

`run` exits as its command did; 125 is the scheduler's own refusal. What a lease names is up to the
caller. Commands, their environment and their output are never stored.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_pressure  # noqa: E402

from file_lock import lock_fd, locked_file, try_lock_fd  # noqa: E402
from workspace_lock import proc_start, same_start  # noqa: E402

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None

REFUSED = 125
JOB_ENV, LEASES_ENV = "HOST_RESOURCES_JOB", "HOST_RESOURCES_LEASES"
POLL_S, GRACE_S = 1.0, 10.0
# After AGED_S the oldest waiting job is no longer passed on its budget. A job younger than SETTLE_S
# may not have taken its memory yet.
AGED_S, SETTLE_S = 600.0, 60.0
SWAP_WINDOW_S, SWAP_GROWTH_MB = 60.0, 256.0
KEEP_ENDED = 500
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class Refused(Exception):
    """The job can never run as asked."""


@dataclass(frozen=True)
class Budget:
    cores: float
    memory_mb: int
    min_disk_mb: int = 10_240
    max_load_per_core: float = 4.0

    @classmethod
    def load(cls, folder: Path, reading: host_pressure.Reading) -> "Budget":
        base = {"cores": float(os.cpu_count() or 1), "memory_mb": (reading.total_mb or 8192) * 3 // 4}
        try:
            given = json.loads((folder / "budget.json").read_text())
        except FileNotFoundError:
            given = {}
        except (OSError, ValueError) as exc:
            raise Refused(f"cannot read budget.json: {exc}") from exc
        known = {f.name for f in fields(cls)}
        if not isinstance(given, dict) or set(given) - known or \
                any(isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0 for v in given.values()):
            raise Refused(f"budget.json takes positive numbers for {', '.join(sorted(known))}")
        return cls(**{**base, **given})


def default_folder() -> Path:
    given = os.environ.get("SUTANDO_HOST_RESOURCES_DIR")
    return Path(given) if given else Path.home() / ".local" / "state" / "sutando" / "host-resources"


def volume_of(path: str) -> tuple[list[int], int]:
    """The volume a folder is on, as [device, total bytes], and its free MB."""
    usage = shutil.disk_usage(path)
    return [os.stat(path).st_dev, usage.total], usage.free // (1 << 20)


def same_room(one: list[int], other: list[int]) -> bool:
    """APFS volumes of one container share its free space: other devices, the same total."""
    return one[0] == other[0] or one[1] == other[1]


# --- the processes of a job -------------------------------------------------------------------

def processes() -> dict[int, tuple[int, int]] | None:
    """pid -> (parent, group) of every process that still runs; None when they cannot be listed."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode:
        return None
    rows = (line.split() for line in out.stdout.splitlines())
    return {int(r[0]): (int(r[1]), int(r[2])) for r in rows if len(r) >= 4 and not r[3].startswith("Z")}


def left(job: dict, table: dict[int, tuple[int, int]]) -> tuple[dict[str, str], bool]:
    """The job's processes that still run, as pid -> start mark, and whether that is certain.

    Known ones are compared by start mark. The command's process group counts as the job's only while
    a known process is in it: once it is empty, its number may belong to somebody else."""
    group = job.get("pid")
    alive = {pid: mark for pid, mark in job.get("seen", {}).items()
             if int(pid) in table and same_start(mark, proc_start(int(pid)))}
    in_group = [pid for pid, (_, g) in table.items() if g == group]
    ours = any(table[int(pid)][1] == group for pid in alive)
    certain = ours or not in_group or group in table
    found = set(in_group) if ours else set()
    found |= {int(pid) for pid in alive}
    grew = True
    while grew:
        more = {pid for pid, (parent, _) in table.items() if parent in found and pid not in found}
        grew = bool(more)
        found |= more
    for pid in found:
        mark = alive.get(str(pid)) or proc_start(pid)
        if mark:
            alive[str(pid)] = mark
    return alive, certain


def end(alive: dict[str, str], signum: int) -> None:
    for pid, mark in alive.items():
        if same_start(mark, proc_start(int(pid))):
            with contextlib.suppress(OSError):
                os.kill(int(pid), signum)


# --- the shared folder ------------------------------------------------------------------------

class Host:
    """The jobs of one user on one computer. Everything that decides runs inside `locked`."""

    def __init__(self, folder: Path | None = None, read=host_pressure.read, now=time.time):
        self.folder, self.read, self.now = Path(folder or default_folder()), read, now
        for path in (self.folder, self.folder / "jobs", self.folder / "ended"):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)

    def locked(self):
        return locked_file(self.folder / "lock", create_mode=0o600)

    def _write(self, path: Path, value: dict) -> None:
        part = path.with_name(f".{path.name}.{os.getpid()}")
        with open(os.open(part, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as out:
            json.dump(value, out)
        os.replace(part, path)

    def save(self, job: dict) -> None:
        self._write(self.folder / "jobs" / f"{job['id']}.json", job)

    def jobs(self) -> list[dict]:
        """Every job that waits or runs, in the order they are served."""
        found = [json.loads(p.read_text()) for p in (self.folder / "jobs").glob("[!.]*.json")]
        return sorted(found, key=lambda j: (not j["first"], j["asked_at"], j["id"]))

    def find(self, job_id: str) -> dict | None:
        for part in ("jobs", "ended"):
            with contextlib.suppress(FileNotFoundError):
                return json.loads((self.folder / part / f"{job_id}.json").read_text())
        return None

    def close(self, job: dict, state: str, code: int | None = None, **more) -> None:
        job.update(state=state, exit_code=code, ended_at=self.now(), waits_for=None, **more)
        job.pop("seen", None)
        self._write(self.folder / "ended" / f"{job['id']}.json", job)
        for name in (f"{job['id']}.json", f"{job['id']}.alive"):
            (self.folder / "jobs" / name).unlink(missing_ok=True)
        ended = sorted((self.folder / "ended").glob("[!.]*.json"), key=lambda p: p.stat().st_mtime)
        for old in ended[:-KEEP_ENDED]:
            old.unlink(missing_ok=True)

    def hold_alive(self, job_id: str) -> int:
        """Held by the wrapper as long as it lives: the system lets go of it however the wrapper ends."""
        fd = os.open(self.folder / "jobs" / f"{job_id}.alive", os.O_CREAT | os.O_RDWR, 0o600)
        lock_fd(fd)
        return fd

    def has_wrapper(self, job: dict) -> bool:
        try:
            fd = os.open(self.folder / "jobs" / f"{job['id']}.alive", os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            return not try_lock_fd(fd)
        finally:
            os.close(fd)

    # --- decisions, all inside the lock ---

    def sweep(self) -> None:
        """Close jobs whose wrapper is gone; what such a command left running is ended first."""
        table: dict | None = {}
        looked = False
        for job in self.jobs():
            if self.has_wrapper(job):
                continue
            if job["state"] == "waiting" or not job.get("pid"):
                self.close(job, "stopped", outcome="never_started", reason="its wrapper ended")
                continue
            if not looked:
                table, looked = processes(), True
            if table is None:
                continue
            alive, certain = left(job, table)
            if not alive and certain:
                self.close(job, "stopped", outcome="interrupted", reason="its wrapper ended")
                continue
            job.update(state="orphaned", seen=alive or job["seen"])
            if not certain:
                job["note"] = "cannot tell whether its processes are gone"
            else:
                job.setdefault("ending_since", self.now())
                end(alive, signal.SIGKILL if self.now() - job["ending_since"] >= GRACE_S else signal.SIGTERM)
            self.save(job)

    def pressure(self, job: dict, budget: Budget, reading, running: list[dict]) -> str | None:
        """Why a heavy job must not start now, whatever the budget says."""
        on = []
        for path in job["disks"]:
            try:
                volume, free = volume_of(path)
            except OSError as exc:
                return f"disk: cannot read {path} ({exc.strerror})"
            # In full until the job is over: what it has written cannot be told from what others wrote.
            promised = sum(j["need"].get("disk_mb", 0) for j in running
                           if j.get("volumes") is None or any(same_room(volume, v) for v in j["volumes"]))
            wanted = budget.min_disk_mb + job["need"].get("disk_mb", 0)
            if free - promised < wanted:
                kept = f" ({promised:.0f} of it promised to running jobs)" if promised else ""
                return f"disk: {free} MB free at {path}{kept}, needs {wanted:.0f}"
            on.append(volume)
        job["volumes"] = on
        path = self.folder / "swap.json"
        try:
            seen = [s for s in json.loads(path.read_text()) if 0 <= self.now() - s[0] <= SWAP_WINDOW_S]
        except (OSError, ValueError):
            seen = []
        if reading.swap_mb is not None:
            self._write(path, [*seen, [self.now(), reading.swap_mb]][-300:])
            if seen and reading.swap_mb - min(s[1] for s in seen) > SWAP_GROWTH_MB:
                return "memory: swap is growing"
        if reading.level is not None and reading.level >= 2:
            return f"memory: the system reports pressure (level {reading.level})"
        if reading.available_mb is not None:
            young = sum(j["need"]["memory_mb"] for j in running if self.now() - j["started_at"] < SETTLE_S)
            if reading.available_mb - young < job["need"]["memory_mb"]:
                return f"memory: {max(0, reading.available_mb - young)} MB available, needs {job['need']['memory_mb']}"
        cores = os.cpu_count() or 1
        if reading.load is not None and reading.load > budget.max_load_per_core * cores:
            return f"load: {reading.load:.0f} on {cores} cores"
        return None

    def blocked(self, job: dict, budget: Budget, reading) -> str | None:
        """What this waiting job waits for; None when it may start now."""
        all_jobs = self.jobs()
        running = [j for j in all_jobs if j["state"] != "waiting"]
        for lease in job["leases"]:
            for other in running:
                if lease in other["leases"]:
                    return f"lease {lease}, held by {other['id']} ({other['name']})"
        ahead = []
        for other in all_jobs:
            if other["id"] == job["id"]:
                break
            if other["state"] == "waiting":
                ahead.append(other)
        for other in ahead:
            shared = set(job["leases"]) & set(other["leases"])
            if shared:
                return f"lease {sorted(shared)[0]}, {other['id']} ({other['name']}) is first in line"
        need = job["need"]
        for what, limit in (("cores", budget.cores), ("memory_mb", budget.memory_mb)):
            used = sum(j["need"][what] for j in running)
            if used + need[what] > limit:
                return f"{what}: {limit - used:g} of {limit:g} left, needs {need[what]:g}"
            if ahead and self.now() - ahead[0]["asked_at"] >= AGED_S and used + need[what] + ahead[0]["need"][what] > limit:
                return f"{what}: kept for {ahead[0]['id']} ({ahead[0]['name']}), which has waited longest"
        if need["cores"] > 1 or need["memory_mb"] > 1024 or need.get("disk_mb"):
            return self.pressure(job, budget, reading, running)
        return None


# --- one job, from its wrapper ----------------------------------------------------------------

def new_job(host: Host, args) -> dict:
    need = {"cores": 1.0, "memory_mb": 1024.0}
    for part in filter(None, (args.need or "").split(",")):
        what, _, amount = part.partition("=")
        if what not in ("cores", "memory_mb", "disk_mb") or not re.fullmatch(r"\d+(\.\d+)?", amount):
            raise Refused(f"--need takes cores=, memory_mb= and disk_mb= with numbers, not {part!r}")
        need[what] = float(amount)
    if args.id is not None and not _ID.fullmatch(args.id):
        raise Refused("--id takes up to 64 letters, digits, dots, dashes and underscores")
    budget = Budget.load(host.folder, host.read())
    for what, limit in (("cores", budget.cores), ("memory_mb", budget.memory_mb)):
        if need[what] > limit:
            raise Refused(f"needs {need[what]:g} {what}, and this computer's whole budget is {limit:g}")
    disks = [os.path.abspath(p) for p in args.disk] or ([os.getcwd()] if "disk_mb" in need else [])
    return {"id": args.id or uuid.uuid4().hex[:12], "name": args.name, "by": args.by, "need": need,
            "leases": sorted(set(args.lease)), "disks": disks, "first": args.first, "state": "waiting",
            "asked_at": host.now(), "waits_for": None}


def take_shared(paths: list[str]) -> list[int] | None:
    """Every lock file of an older queue, shared: its own jobs and these exclude each other."""
    taken: list[int] = []
    for path in paths:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        taken.append(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            for one in taken:
                os.close(one)
            return None
    return taken


class Wrapper:
    def __init__(self, host: Host, job: dict, command: list[str], also_lock: list[str]):
        self.host, self.job, self.command, self.also_lock = host, job, command, also_lock
        self.signalled = 0
        self.child: subprocess.Popen | None = None

    def run(self) -> int:
        host, job = self.host, self.job
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, lambda n, _frame: setattr(self, "signalled", n))
        with host.locked():
            if host.find(job["id"]):
                raise Refused(f"job {job['id']} exists already")
            alive = host.hold_alive(job["id"])
            host.save(job)
        try:
            code = self._wait_and_start()
            return self._watch() if code is None else code
        finally:
            os.close(alive)

    def _wait_and_start(self) -> int | None:
        """None once the command runs; else the exit code of a job that never started."""
        host, job, told = self.host, self.job, None
        while True:
            with host.locked():
                mine = host.find(job["id"])
                if mine is None or mine["state"] == "stopped":
                    return 143
                if self.signalled:
                    host.close(job, "stopped", outcome="never_started")
                    return 128 + self.signalled
                host.sweep()
                why = host.blocked(job, Budget.load(host.folder, reading := host.read()), reading)
                if why is None:
                    held = take_shared(self.also_lock)
                    if held is not None:
                        return self._start(held)
                    why = "a job of the older queue"
                if why != job["waits_for"]:
                    job["waits_for"] = why
                    host.save(job)
            kind = re.split(r"[:,]", why)[0]
            if kind != told:
                print(f"host-resources: {job['id']} waits for {why}", file=sys.stderr, flush=True)
                told = kind
            time.sleep(POLL_S)

    def _start(self, held: list[int]) -> int | None:
        """The command stands still until its record is written: a wrapper that dies here leaves nothing."""
        host, job = self.host, self.job
        gate, opened = os.pipe()
        env = {**os.environ, JOB_ENV: job["id"], LEASES_ENV: json.dumps(job["leases"])}
        argv = [sys.executable, str(Path(__file__).resolve()), "_exec", str(gate), *self.command]
        try:
            self.child = subprocess.Popen(argv, env=env, start_new_session=True, pass_fds=(gate, *held))
            mark = proc_start(self.child.pid)
            if mark is None:
                raise OSError("cannot read the start time of the command")
            job.update(state="running", started_at=host.now(), waits_for=None, pid=self.child.pid,
                       seen={str(self.child.pid): mark})
            host.save(job)
            os.write(opened, b"1")
        except OSError as exc:
            host.close(job, "stopped", REFUSED, outcome="never_started", reason=str(exc))
            print(f"host-resources: could not start: {exc}", file=sys.stderr)
            return REFUSED
        finally:
            for fd in (gate, opened, *held):
                os.close(fd)
        return None

    def _look(self) -> dict[str, str] | None:
        """The job's living processes, written down so that another wrapper can end them after this one's death."""
        table = processes()
        if table is None:
            return None
        alive, _ = left(self.job, table)
        if alive.keys() - self.job["seen"].keys():
            self.job["seen"] = alive
            with self.host.locked():
                stored = self.host.find(self.job["id"]) or {}
                self.job["stop_asked"] = stored.get("stop_asked", False)
                self.host.save(self.job)
        return alive

    def _watch(self) -> int:
        host, job, child = self.host, self.job, self.child
        stopping = None
        while child.poll() is None:
            alive = self._look()
            stored = host.find(job["id"]) or {}
            if stopping is None and (self.signalled or stored.get("stop_asked")):
                stopping = time.monotonic()
                self._end(alive, signal.SIGTERM)
            elif stopping is not None and time.monotonic() - stopping >= GRACE_S:
                self._end(alive, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=POLL_S)
        self._clear()
        code = child.returncode if child.returncode >= 0 else 128 - child.returncode
        with host.locked():
            if stopping is None:
                host.close(job, "finished", code, outcome="finished")
            else:
                host.close(job, "stopped", code, outcome="interrupted")
        return code if stopping is None else code or 128 + (self.signalled or signal.SIGTERM)

    def _end(self, alive: dict[str, str] | None, signum: int) -> None:
        # Not reaped yet, so the group's number is still the command's.
        with contextlib.suppress(OSError):
            os.killpg(self.child.pid, signum)
        end({p: m for p, m in (alive or self.job["seen"]).items() if int(p) != self.child.pid}, signum)

    def _clear(self) -> None:
        """What the command left running goes before its budget and leases do."""
        began, told = time.monotonic(), False
        while True:
            table = processes()
            alive, certain = left(self.job, table) if table is not None else ({}, False)
            if not alive and certain:
                return
            waited = time.monotonic() - began
            end(alive, signal.SIGKILL if waited >= GRACE_S else signal.SIGTERM)
            if waited >= GRACE_S and not told:
                print("host-resources: the command is over, and processes of it still run", file=sys.stderr, flush=True)
                told = True
            time.sleep(0.2)


# --- commands ---------------------------------------------------------------------------------

def run(host: Host, args) -> int:
    if fcntl is None:
        raise Refused("runs on macOS and Linux only")
    if not args.command:
        raise Refused("no command given")
    if os.environ.get(JOB_ENV):
        # Waiting for a second lease while holding one is how two jobs block each other for ever.
        missing = set(args.lease) - set(json.loads(os.environ.get(LEASES_ENV, "[]")))
        if missing:
            raise Refused(f"inside job {os.environ[JOB_ENV]}, which does not hold {', '.join(sorted(missing))}: "
                          "name every lease on the outer job")
        return _become(args.command)
    return Wrapper(host, new_job(host, args), args.command, args.also_lock).run()


def _become(command: list[str]) -> int:
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        print(f"host-resources: {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


def submit(host: Host, args, argv: list[str]) -> int:
    job = new_job(host, args)
    known = host.find(job["id"])
    if known is None:
        out = open(args.log, "ab") if args.log else subprocess.DEVNULL
        rest = argv[argv.index("submit") + 1:]
        given = [] if args.id else ["--id", job["id"]]
        env = {k: v for k, v in os.environ.items() if k not in (JOB_ENV, LEASES_ENV)}
        env["SUTANDO_HOST_RESOURCES_DIR"] = str(host.folder)
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", *given, *rest], env=env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        while (known := host.find(job["id"])) is None and child.poll() is None:
            time.sleep(0.05)
        known = known or host.find(job["id"])
        if known is None:
            raise Refused(f"the job did not start (exit code {child.returncode})")
    print(json.dumps(shown(host, known)))
    return 0


ENDED = ("finished", "stopped")
LEFT_ALONE = "its wrapper ended, and nobody has cleaned up after it"


def shown(host: Host, job: dict) -> dict:
    keep = ("id", "name", "by", "state", "need", "leases", "waits_for", "outcome", "reason", "note", "exit_code",
            "asked_at", "started_at", "ended_at")
    seen = {k: job[k] for k in keep if job.get(k) is not None}
    if job["state"] == "running" and not host.has_wrapper(job):
        seen.update(state="orphaned", note=LEFT_ALONE)
    return seen


def status(host: Host, args) -> int:
    with host.locked():
        jobs = host.jobs()
        reading = host.read()
        budget = Budget.load(host.folder, reading)
    if args.json:
        print(json.dumps({"budget": vars(budget), "reading": vars(reading), "jobs": [shown(host, j) for j in jobs]}))
        return 0
    for job in jobs:
        job.update(shown(host, job))
        since = int(host.now() - job.get("started_at", job["asked_at"]))
        what = f"waits for {job['waits_for'] or 'its turn'}" if job["state"] == "waiting" else job["state"]
        held = "".join(f", {'holds' if job['state'] != 'waiting' else 'wants'} {x}" for x in job["leases"])
        print(f"{job['id']}  {job['name']}{' by ' + job['by'] if job['by'] else ''}: {what}, {since // 60}m{since % 60:02}s, "
              f"{job['need']['cores']:g} cores, {job['need']['memory_mb']:g} MB{held}")
        if job.get("note"):
            print(f"    {job['note']}; " + (f"`cancel {job['id']}` does" if job["note"] == LEFT_ALONE else
                                            f"`cancel {job['id']} --force` lets go of what it holds"))
    if not jobs:
        print("nothing runs or waits")
    return 0


def cancel(host: Host, args) -> int:
    with host.locked():
        job = host.find(args.job)
        if job is None:
            answer = "unknown"
        elif job["state"] == "waiting":
            host.close(job, "stopped", outcome="never_started")
            answer = "never_started"
        elif job["state"] in ("finished", "stopped"):
            answer = {"finished": "finished_first"}.get(job["outcome"], job["outcome"])
        elif args.force and job["state"] == "orphaned":
            host.close(job, "stopped", outcome="unknown", reason="let go by hand")
            answer = "unknown"
        else:
            answer = "requested"
            host.save({**job, "stop_asked": True})
    if answer == "requested":
        # With no wrapper left to do it, the cleaning up is done here, for as long as it can take at most.
        ended = _until_ended(host, args.job, None if args.wait else 0 if host.has_wrapper(job) else 2 * GRACE_S)
        if ended["state"] in ENDED:
            answer = "finished_first" if ended["outcome"] == "finished" else ended["outcome"]
    print(answer)
    return 0 if answer != "unknown" else 1


def _until_ended(host: Host, job_id: str, most_s: float | None = None) -> dict | None:
    began = time.monotonic()
    while (job := host.find(job_id)) is not None and job["state"] not in ENDED:
        if most_s is not None and time.monotonic() - began >= most_s:
            break
        with host.locked():
            host.sweep()
        time.sleep(POLL_S)
    return job


def result(host: Host, args) -> int:
    job = _until_ended(host, args.job) if args.wait else host.find(args.job)
    print(json.dumps(shown(host, job) if job else {"id": args.job, "state": "unknown"}))
    return 0 if job else 1


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = top.add_subparsers(dest="do", required=True)
    for name in ("run", "submit"):
        p = sub.add_parser(name)
        p.add_argument("--name", required=True, help="what others see in `status`")
        p.add_argument("--by", help="who asked, free text")
        p.add_argument("--need", help="cores=, memory_mb=, disk_mb=; 1 core and 1024 MB when left out")
        p.add_argument("--lease", action="append", default=[], help="held by one job at a time")
        p.add_argument("--disk", action="append", default=[], help="a folder whose volume must have room")
        p.add_argument("--id", help="the same ID never runs twice")
        p.add_argument("--first", action="store_true", help="to the front of the line; stops nothing")
        p.add_argument("--also-lock", action="append", default=[], help="lock file of an older queue to respect")
        if name == "submit":
            p.add_argument("--log", help="where the command's output goes; nowhere when left out")
        else:
            p.add_argument("--log", help=argparse.SUPPRESS)
        p.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    for name in ("cancel", "result"):
        p = sub.add_parser(name)
        p.add_argument("job")
        p.add_argument("--wait", action="store_true")
        if name == "cancel":
            p.add_argument("--force", action="store_true", help="free an orphaned job's leases without knowing its processes are gone")
    return top


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_exec"]:
        go = os.read(int(argv[1]), 1)
        os.close(int(argv[1]))
        return _become(argv[2:]) if go else REFUSED
    args = parser().parse_args(argv)
    if getattr(args, "command", None) and args.command[0] == "--":
        args.command = args.command[1:]
    try:
        host = Host()
        if args.do == "submit":
            return submit(host, args, argv)
        return {"run": run, "status": status, "cancel": cancel, "result": result}[args.do](host, args)
    except Refused as exc:
        print(f"host-resources: refused: {exc}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
