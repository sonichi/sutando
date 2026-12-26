#!/usr/bin/env python3
"""One set of rules for when an agent's stopped session may start again. It answers, and starts nothing.

Every keeper of a session (a standalone agent's, the cloud's) uses it, so waits, the hourly limit
and the usage limit are the same everywhere. A keeper calls `claim` before each launch: under one
lock it decides and, when the answer is start, records that start, so two keepers never both get
one and a keeper that dies before the launch still used one up. The answers:

    start   launch now, and name `start_id` in every later report about this session
    wait    not yet: `until` is the next try (null when no time can be given), `reason` says why
    stop    someone meant it to stop: launch nothing, and end what runs

A `wait` or `stop` that carries a `start_id` means a session may run. Look: report `alive` if one
does and `ended` if none does, which is how a launch that never came up is counted. A keeper whose
report is `ignored` calls `claim` for the current id. While it waits it calls `claim` every few
minutes; one that lives but reports nothing for 10 min is not replaced, but the owner is told.

Rules: the first restart after a crash is at once; each later one in a row waits 30 s, doubling to
at most 15 min; 10 min of being seen alive ends the row. At most 6 starts in any 60 min. None
without internet, while a usage limit holds, while a session runs, or while another keeper lives.
A start someone asked for (`wanted`) clears the waits and is not counted; only it takes back a stop.
A damaged record holds the session until someone asks for a start: it may have said stop. The
usage limit is judged in a process of its own, outside the lock; without an answer in 20 s the
session waits 5 min and the owner is told.

`tell` lists notices the owner has not had: `offline`, `hourly`, `damaged`, `limit-unread`,
`keeper-silent`, and `daily` for 10 starts in 24 h. After sending one the keeper calls `told`. The usage limit sends its own notice.

The record is `<record dir>/<seat>.json`; this module is its only writer. Keep that folder where the
agent cannot write, or it can lift its own limits. Run the keeper with the agent's own Claude folder
(CLAUDE_CONFIG_DIR), or the usage limit read is another account's.

    session_restart_rules.py SEAT claim --keeper PID [--offline] [--cwd DIR | --hold-seat SEAT]
    session_restart_rules.py SEAT alive START_ID    every minute or sooner; exit 75: it was told to stop
    session_restart_rules.py SEAT ended START_ID    the session is gone, however it ended
    session_restart_rules.py SEAT wanted            someone asks for a start or restart
    session_restart_rules.py SEAT stopped           someone means it to stop
    session_restart_rules.py SEAT told NOTICE       the owner has had that notice
    session_restart_rules.py SEAT show              the record, unchanged

`claim` exits 0 for start and 75 otherwise. `--keeper` is the keeper's own pid (`$$` in a shell).
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import holder_lock  # noqa: E402

FIRST_WAIT_S = 30.0
MAX_WAIT_S = 900.0
HEALTHY_S = 600.0
MAX_GAP_S = 150.0
SILENT_S = 600.0
UNREAD_WAIT_S = 300.0
LIMIT_TIMEOUT_S = 20.0
COPY_MAX = 4 << 20
MAX_STARTS = 6
WINDOW_S = 3600.0
DAY_S = 86400.0
DAILY_STARTS = 10
LOCK_WAIT_S = 5.0
START, WAIT, STOP, GO_ON, IGNORED = "start", "wait", "stop", "go on", "ignored"
NOTICES = ("offline", "hourly", "damaged", "daily", "limit-unread", "keeper-silent")
EX_TEMPFAIL = 75
_SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TIMES = ("running_since", "seen_at", "ended_at", "asked_at", "keeper_seen")


class Unusable(Exception):
    """The record cannot be used now (its lock is held, or its folder is a link)."""


def default_dir(workspace) -> Path:
    return Path(workspace) / "state" / "session-restarts"


def record_path(folder, seat: str) -> Path:
    if not _SEAT.fullmatch(seat or ""):
        raise ValueError("a seat name is 1 to 64 letters, digits, dots, dashes or underscores")
    return Path(folder) / f"{seat}.json"


def fresh() -> dict:
    return {"v": 1, "failures": 0, "starts": [], "start_id": None, "running_since": None, "seen_at": None,
            "healthy_s": 0.0, "ended_at": None, "asked_at": None, "stopped": False, "damaged": False,
            "told": {}, "keeper": None, "keeper_seen": None}


def _is_time(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid(r) -> bool:
    if not isinstance(r, dict) or r.get("v") != 1 or set(r) != set(fresh()):
        return False
    keeper, told = r["keeper"], r["told"]
    return (type(r["failures"]) is int and r["failures"] >= 0
            and isinstance(r["starts"], list) and all(map(_is_time, r["starts"]))
            and _is_time(r["healthy_s"]) and all(r[k] is None or _is_time(r[k]) for k in _TIMES)
            and (r["start_id"] is None or isinstance(r["start_id"], str))
            and (r["start_id"] is None) == (r["running_since"] is None)
            and type(r["stopped"]) is bool and type(r["damaged"]) is bool
            and isinstance(told, dict) and set(told) <= set(NOTICES) and all(map(_is_time, told.values()))
            and (keeper is None or isinstance(keeper, dict) and type(keeper.get("pid")) is int
                 and (keeper.get("started") is None or isinstance(keeper["started"], str))))


def _load(folder, seat: str) -> Optional[dict]:
    """The seat's record, a fresh one when there is none, or None for one that cannot be trusted."""
    try:
        fd = os.open(record_path(folder, seat), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as f:
            record = json.load(f)
    except FileNotFoundError:
        return fresh()
    except (OSError, ValueError, RecursionError):
        record = None
    return record if _valid(record) else None


def read(folder, seat: str) -> dict:
    """The seat's record, unchanged; an untrusted one comes back fresh but `damaged`."""
    return _load(folder, seat) or dict(fresh(), damaged=True)


@contextlib.contextmanager
def _locked(path: Path):
    if path.parent.is_symlink():
        raise Unusable("the folder of its record is a link")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise Unusable(f"its record cannot be locked ({e.strerror})") from e
    try:
        give_up = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise Unusable("its record is locked by another process") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _settle(r: dict, now: float) -> None:
    """A time ahead of the clock (it was set back) becomes now, so every wait still ends."""
    for key in _TIMES:
        if r[key] is not None:
            r[key] = min(r[key], now)
    r["starts"] = sorted(min(s, now) for s in r["starts"] if now - s < DAY_S)
    r["told"] = {n: min(at, now) for n, at in r["told"].items() if n != "daily" or now - at < DAY_S}


@contextlib.contextmanager
def _update(folder, seat: str, now: float):
    """The record under its lock, its times settled, written back atomically when it changed."""
    path = record_path(folder, seat)
    with _locked(path):
        r = _load(folder, seat)
        before = json.dumps(r)
        if r is None:
            # Whether a session runs is lost too, so one is presumed until a keeper has looked.
            r = dict(fresh(), damaged=True, start_id=uuid.uuid4().hex, running_since=now, seen_at=now)
        _settle(r, now)
        yield r
        if json.dumps(r) == before and path.exists():
            return
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{seat}.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(r, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def wait_after(failures: int) -> float:
    """How long to wait after the last of `failures` crashes in a row."""
    return 0.0 if failures < 2 else min(FIRST_WAIT_S * 2 ** min(failures - 2, 16), MAX_WAIT_S)


def _answer(action: str, reason: str, until: Optional[float] = None, tell=(), start_id: Optional[str] = None) -> dict:
    return {"action": action, "until": until, "reason": reason, "tell": list(tell), "start_id": start_id}


def decide(r: dict, now: float, *, online: bool = True) -> dict:
    """The answer a settled record of a session that is not running gives. Pure."""
    due = ["daily"] if len(r["starts"]) >= DAILY_STARTS else []

    def answer(action, reason, until=None, notice=None):
        return _answer(action, reason, until, [n for n in ([notice] if notice else []) + due if n not in r["told"]])

    if r["stopped"]:
        return _answer(STOP, "it was stopped on purpose")
    if r["damaged"]:
        return answer(WAIT, "its record was damaged and may have said stop", notice="damaged")
    if not online:
        return answer(WAIT, "there is no internet", notice="offline")
    waits = []
    recent = [s for s in r["starts"] if now - s < WINDOW_S]
    if len(recent) >= MAX_STARTS:
        waits.append((recent[-MAX_STARTS] + WINDOW_S,
                      f"it was started {len(recent)} times in the last hour", "hourly"))
    if r["ended_at"] is not None:
        waits.append((r["ended_at"] + wait_after(r["failures"]),
                      f"it stopped {r['failures']} times in a row", None))
    waits = [w for w in waits if w[0] > now]
    if not waits:
        return answer(START, "nothing holds it back")
    until, reason, notice = max(waits, key=lambda w: w[0])
    return answer(WAIT, reason, until, notice)


def keeper_of(pid: int) -> dict:
    return {"pid": pid, "started": holder_lock.start_time(pid)}


def _same(a: dict, b: dict) -> bool:
    return a["pid"] == b["pid"] and (None in (a["started"], b["started"]) or a["started"] == b["started"])


def _lives(keeper: dict) -> bool:
    """Whether that very process still runs. Unknown counts as alive: two keepers are worse than a wait."""
    try:
        os.kill(keeper["pid"], 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        pass
    return _same(keeper, keeper_of(keeper["pid"]))


def _heard(r: dict, at: float) -> None:
    """Its keeper reported. Kept to the minute, so a check every few seconds rarely writes."""
    if r["keeper_seen"] is None or at - r["keeper_seen"] >= 60.0:
        r["keeper_seen"] = at
        r["told"].pop("keeper-silent", None)


def claim(folder, seat: str, keeper: dict, now: Optional[float] = None, *, online: bool = True,
          limit: Optional[Callable[[float], Optional[dict]]] = None) -> dict:
    """Decide, and record the start when the answer is one. `limit(now)` is asked outside the lock and
    only for a start otherwise due: the usage-limit hold ({"until", "reason"}) in force, or None."""
    at = time.time() if now is None else now
    if limit is None:
        return _claim(folder, seat, keeper, at, online)
    got = _claim(folder, seat, keeper, at, online, record=False)
    if got["action"] != START:
        return got
    asked = time.monotonic()
    try:
        hold = limit(at)
    except Exception as e:  # noqa: BLE001 -- unread is neither a limit nor its absence
        tell = got["tell"] + ([] if "limit-unread" in read(folder, seat)["told"] else ["limit-unread"])
        return _answer(WAIT, f"the usage limit could not be read ({e})", at + UNREAD_WAIT_S, tell)
    if hold:
        return _answer(WAIT, hold.get("reason") or "a usage limit holds", hold.get("until"), got["tell"])
    return _claim(folder, seat, keeper, at + time.monotonic() - asked, online, limit_read=True)


def _claim(folder, seat: str, keeper: dict, at: float, online: bool, *, record: bool = True,
           limit_read: bool = False) -> dict:
    """One locked step of `claim`; with `record` off a start is answered but not recorded."""
    try:
        with _update(folder, seat, at) as r:
            other = r["keeper"]
            if other and not _same(other, keeper) and _lives(other):
                silent = at - (r["keeper_seen"] or 0.0) >= SILENT_S and "keeper-silent" not in r["told"]
                return _answer(WAIT, f"another keeper (pid {other['pid']}) looks after it",
                               tell=["keeper-silent"] if silent else [])
            r["keeper"] = keeper
            _heard(r, at)
            if limit_read:
                r["told"].pop("limit-unread", None)
            if r["start_id"]:
                why = "its record was damaged: a session may run" if r["damaged"] else "a session is running"
                tell = ["damaged"] if r["damaged"] and "damaged" not in r["told"] else []
                return _answer(STOP if r["stopped"] else WAIT, why, tell=tell, start_id=r["start_id"])
            if online:
                r["told"].pop("offline", None)
            got = decide(r, at, online=online)
            if got["action"] == START and record:
                if r["asked_at"] is None:
                    r["starts"].append(at)
                r.update(start_id=uuid.uuid4().hex, running_since=at, seen_at=at, healthy_s=0.0,
                         ended_at=None, asked_at=None)
                got["start_id"] = r["start_id"]
            return got
    except Unusable as e:
        return _answer(WAIT, str(e))
    except OSError as e:
        return _answer(WAIT, f"its record cannot be written ({e.strerror})")


def alive(folder, seat: str, start_id: str, now: Optional[float] = None) -> str:
    """Seen alive: GO_ON, STOP when someone meant it to stop, IGNORED for an older start. Only time
    between two checks close together counts as healthy: a longer gap is a sleep or a missing keeper."""
    at = time.time() if now is None else now
    with _update(folder, seat, at) as r:
        if r["start_id"] != start_id:
            return IGNORED
        _heard(r, at)
        if r["stopped"]:
            return STOP
        if r["healthy_s"] < HEALTHY_S:
            gap = at - r["seen_at"]
            r.update(seen_at=at, healthy_s=r["healthy_s"] + (gap if gap <= MAX_GAP_S else 0.0))
            if r["healthy_s"] >= HEALTHY_S:
                r.update(failures=0, told={n: t for n, t in r["told"].items() if n == "daily"})
        if r["asked_at"] is not None and at - r["asked_at"] >= HEALTHY_S:
            r["asked_at"] = None  # that restart never came, so a later end is a crash
        return GO_ON


def ended(folder, seat: str, start_id: str, now: Optional[float] = None) -> str:
    """The session is gone: a crash, unless someone asked for its end."""
    at = time.time() if now is None else now
    with _update(folder, seat, at) as r:
        if r["start_id"] != start_id:
            return IGNORED
        _heard(r, at)
        meant = r["stopped"] or r["damaged"] or r["asked_at"] is not None
        r.update(start_id=None, running_since=None, seen_at=None, healthy_s=0.0, ended_at=at,
                 failures=r["failures"] + (0 if meant else 1))
        return GO_ON


def wanted(folder, seat: str, now: Optional[float] = None) -> None:
    """Someone asks for a start: the waits, the counts and a stop are cleared; who runs is not."""
    at = time.time() if now is None else now
    with _update(folder, seat, at) as r:
        r.update(failures=0, starts=[], ended_at=None, stopped=False, damaged=False, asked_at=at,
                 told={n: t for n, t in r["told"].items() if n == "daily"})


def stopped(folder, seat: str, now: Optional[float] = None) -> None:
    with _update(folder, seat, time.time() if now is None else now) as r:
        r.update(stopped=True, asked_at=None)


def told(folder, seat: str, notice: str, now: Optional[float] = None) -> None:
    if notice not in NOTICES:
        raise ValueError(f"unknown notice {notice!r}")
    at = time.time() if now is None else now
    with _update(folder, seat, at) as r:
        r["told"][notice] = at


def plain_folders(workspace) -> None:
    """Refuse a workspace whose own folder is a link: what is written there would land in another
    install."""
    for name in ("state", "results", "tasks"):
        if (Path(workspace) / name).is_symlink():
            raise Unusable(f"the workspace's {name} folder is a link")


_NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


@contextlib.contextmanager
def _opened(workspace, name: str):
    """The workspace's own `name` folder, opened once; a link in its place is refused by that open."""
    path = Path(workspace) / name
    with contextlib.suppress(FileExistsError):
        path.mkdir(parents=True)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
    except OSError as e:
        raise Unusable(f"the workspace's {name} folder is a link or cannot be opened ({e.strerror})") from e
    try:
        yield fd
    finally:
        os.close(fd)


def _files_in(folder: int) -> dict:
    """{name: bytes} of the folder's own small plain files; links and anything else are left out."""
    found = {}
    for name in os.listdir(folder):
        try:
            fd = os.open(name, os.O_RDONLY | _NOFOLLOW, dir_fd=folder)
        except OSError:
            continue
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > COPY_MAX:
            os.close(fd)
            continue
        with open(fd, "rb") as fh:
            found[name] = fh.read(COPY_MAX)
    return found


def _put_in(folder: int, name: str, body: bytes) -> None:
    """Write `name` whole in the opened folder; what stood there, a link included, is replaced."""
    tmp = f".{name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=folder)
    try:
        with open(fd, "wb") as fh:
            fh.write(body)
        os.replace(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=folder)
        raise


@contextlib.contextmanager
def _private_copy(workspace, lock: str):
    """A copy of the workspace's state, and the names of its waiting tasks, for code that works by
    path. The agent can swap a folder for a link at any moment, so its folders are opened once, and
    read, locked and written through that."""
    with _opened(workspace, "state") as state, _opened(workspace, "results") as results, \
            _opened(workspace, "tasks") as tasks, tempfile.TemporaryDirectory() as mine:
        held = os.open(lock, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600, dir_fd=state)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            before = _files_in(state)
            for name in ("state", "results", "tasks"):
                (Path(mine) / name).mkdir()
            for name in os.listdir(tasks):
                with contextlib.suppress(OSError):
                    if stat.S_ISREG(os.stat(name, dir_fd=tasks, follow_symlinks=False).st_mode):
                        (Path(mine) / "tasks" / name).touch()
            for name, body in before.items():
                (Path(mine) / "state" / name).write_bytes(body)
            yield Path(mine)
            # The notice goes first: the state says it was queued.
            for folder, name, old in ((results, "results", {}), (state, "state", before)):
                for f in sorted((Path(mine) / name).iterdir()):
                    body = f.read_bytes()
                    if not f.name.endswith(".lock") and old.get(f.name) != body:
                        _put_in(folder, f.name, body)
        finally:
            os.close(held)


def _limit_now(workspace, cwd: Optional[str], seat: Optional[str], now: float) -> Optional[dict]:
    """The engine's own decision about the usage limit. For the core it judges the provider's record
    as its launcher does; for a worker `seat` it reads the hold its monitor keeps."""
    import core_limit_hold as clh
    with _private_copy(workspace, clh.hold_lock_name(seat)) as mine:
        if seat:
            hold = clh.active_hold(mine, now, seat)
            return hold and {"until": hold["until"], "reason": hold.get("reason")}
        got = clh.launch_gate(mine, cwd=cwd, now=now)
    return None if got.launch else {"until": (got.hold or {}).get("until"), "reason": got.line}


def usage_limit(workspace, *, cwd: Optional[str] = None, seat: Optional[str] = None) -> Callable:
    """`_limit_now` for `claim`, in a process of its own that is ended after LIMIT_TIMEOUT_S: it reads
    files the agent can write, so it may hang or fail."""
    def limit(now: float) -> Optional[dict]:
        plain_folders(workspace)
        ask = json.dumps({"workspace": str(workspace), "cwd": cwd, "seat": seat, "now": now})
        code = "import json,sys; import session_restart_rules as r; print(json.dumps(r._limit_now(**json.loads(sys.argv[1]))))"
        # The scratch folder is this process's, so it goes even when the check is killed.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryDirectory() as scratch:
            env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.abspath(__file__)), TMPDIR=scratch)
            p = subprocess.Popen([sys.executable, "-c", code, ask], stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.DEVNULL, env=env, start_new_session=True)
            try:
                rc = p.wait(LIMIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                raise TimeoutError(f"no answer in {LIMIT_TIMEOUT_S:.0f} s") from None
            finally:
                if p.returncode is None:
                    with contextlib.suppress(OSError):
                        os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
            if rc:
                raise RuntimeError(f"the check failed, exit {rc}")
            out.seek(0)
            return json.loads(out.read().decode("utf-8").splitlines()[-1])
    return limit


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="When may a stopped agent session start again?")
    ap.add_argument("seat")
    ap.add_argument("event", choices=("claim", "alive", "ended", "wanted", "stopped", "told", "show"))
    ap.add_argument("what", nargs="?", help="alive, ended: the start_id; told: the notice")
    ap.add_argument("--keeper", type=int, help="claim: the keeper's pid")
    ap.add_argument("--offline", action="store_true", help="claim: there is no internet")
    ap.add_argument("--cwd", help="claim: the session's working directory, to find its transcripts")
    ap.add_argument("--hold-seat", help="claim: read this worker seat's usage-limit hold, not the core's")
    ap.add_argument("--workspace")
    ap.add_argument("--record-dir", help="default: <workspace>/state/session-restarts")
    a = ap.parse_args(argv)
    if (a.event in ("alive", "ended", "told")) != bool(a.what):
        ap.error("alive and ended need a start_id, told a notice; the others take nothing")
    if a.event == "told" and a.what not in NOTICES:
        ap.error(f"the notices are {', '.join(NOTICES)}")
    if a.event == "claim" and (a.keeper is None or a.keeper < 1):
        ap.error("claim needs --keeper PID")
    if a.workspace:
        ws = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    folder = Path(a.record_dir) if a.record_dir else default_dir(ws)
    try:
        if not a.record_dir:
            plain_folders(ws)
        if a.event == "show":
            print(json.dumps(read(folder, a.seat)))
            return 0
        if a.event == "claim":
            got = claim(folder, a.seat, keeper_of(a.keeper), online=not a.offline,
                        limit=usage_limit(ws, cwd=a.cwd, seat=a.hold_seat))
            print(json.dumps(got))
            return 0 if got["action"] == START else EX_TEMPFAIL
        if a.event in ("alive", "ended"):
            got = {"alive": alive, "ended": ended}[a.event](folder, a.seat, a.what)
            print(got)
            return EX_TEMPFAIL if got == STOP else 0
        if a.event == "told":
            told(folder, a.seat, a.what)
        else:
            {"wanted": wanted, "stopped": stopped}[a.event](folder, a.seat)
        return 0
    except Unusable as e:
        if a.event == "claim":
            print(json.dumps(_answer(WAIT, str(e))))
            return EX_TEMPFAIL
        print(f"not recorded: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
