"""A deliberate hold on an open task: a machine-readable marker naming why it waits.

An adapter places it when its worker parks a task on purpose; health readers read it
so a held task is reported as held, never as one nobody picked up. Every operation is
confined to the literal RESULT_DIR/.task-holds directory and never follows a symlink;
only a whole, well-formed marker counts, anything else is not a hold."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path

try:
    import fcntl
except ModuleNotFoundError:  # pragma: no cover - Windows, where file_lock.FLOCK answers the flock call
    from .file_lock import FLOCK as fcntl

from .delivery_core.contract import Defer

from . import bounded_file_read, gateway_instance, local_task_protocol
from .persisted_number import bounded_number

HOLD_DIR = ".task-holds"
LOCK_NAME = ".lock"
OWNER_GO = "owner-go"
_REASON_RE = re.compile(r"[a-z0-9-]{1,40}")
_MAX_BYTES = 4096
# A hold line about a task is named with its notice generation, far below any message timestamp.
NOTICE_GEN_LIMIT = 10**6
# The one name of each of an item's still-open lines, so whoever says it finds what became of an earlier try:
# work goes on elsewhere, nobody did anything, and not finished long after the first.
WAIT_TS, OVERDUE_TS, LATE_TS = STILL_OPEN = tuple(range(NOTICE_GEN_LIMIT, NOTICE_GEN_LIMIT + 3))
# Epoch seconds before year 5138: bounds `since` to a sane, finite range.
_MAX_EPOCH = 1e11
SINCE_SKEW_S = 5.0


def valid_tid(tid: str) -> bool:
    """A live task id, optionally under a named gateway instance (`task-<inst>~<id>`)."""
    return local_task_protocol.valid_local_task_id(tid)


def _name(tid: str) -> str:
    if not valid_tid(tid):
        raise ValueError(f"not a task id: {tid!r}")
    return f"{tid}.json"


def _valid_since(value) -> bool:
    """A hold time a writer produced: a bounded number, not ahead of now by more than SINCE_SKEW_S
    (a far-future time would never age, so it is no hold)."""
    since = bounded_number(value, 0, _MAX_EPOCH)
    return since is not None and since <= time.time() + SINCE_SKEW_S


_DIR_FDS = hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd


class HoldsUnavailable(OSError):
    """This system cannot confine a hold to its directory: a caller refuses, it never goes on as if nothing were held."""

    def __init__(self):
        super().__init__(errno.ENOTSUP, "task holds are not available on this system")


def available() -> bool:
    """Whether this system can hold a task at all; where it can't, trying again never helps."""
    return _DIR_FDS


def maybe_held(result_dir: Path, tid: str) -> bool:
    """Where holds can't be read: whether the hold dir may keep something about `tid`. One that can't be listed may."""
    try:
        return any(name.startswith(f"{tid}.") and not name.endswith(".asklock")  # a lock stays after a failed ask
                   for name in os.listdir(Path(result_dir) / HOLD_DIR))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _open_dir(result_dir: Path, create: bool) -> "int | None":
    """An fd on the literal hold dir; None when it does not exist. A symlink or a
    non-directory there raises ValueError: nothing is ever read or written through it."""
    path = Path(result_dir) / HOLD_DIR
    if create and not available():
        raise HoldsUnavailable()  # before the directory is made: an absent one says nothing is held
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not available():
        raise HoldsUnavailable()
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{path} is a symlink or not a directory")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if os.fstat(fd).st_ino != st.st_ino:
        os.close(fd)
        raise ValueError(f"{path} changed while it was opened")
    return fd


def _json_at(dfd: int, name: str, limit: int = _MAX_BYTES) -> "tuple[dict | None, str]":
    """(object, "") or (None, why): "" absent, else read_regular's refusal or "not a record"."""
    text, why = bounded_file_read.read_regular(name, limit, dir_fd=dfd, follow=False)
    if text is None:
        return None, why
    try:
        record = json.loads(text, parse_constant=lambda c: None)
    except ValueError:
        return None, "not a record"
    return (record, "") if isinstance(record, dict) else (None, "not a record")


def _read_at(dfd: int, name: str) -> "dict | None":
    return _marker(_json_at(dfd, name)[0])


def _marker(record) -> "dict | None":
    if not (isinstance(record, dict) and isinstance(record.get("reason"), str)
            and _REASON_RE.fullmatch(record["reason"]) and _valid_since(record.get("since"))
            and isinstance(record.get("token"), str) and record["token"]):
        return None
    return record


def place(result_dir: Path, tid: str, reason: str = OWNER_GO,
          now: "float | None" = None) -> "str | None":
    """Write the marker whole and exclusively in one step; its token, or None when one exists."""
    name = _name(tid)
    since = time.time() if now is None else now
    if not _REASON_RE.fullmatch(reason):
        raise ValueError(f"hold reason must be a [a-z0-9-]{{1,40}} slug: {reason!r}")
    if not _valid_since(since):
        raise ValueError(f"hold since must be a finite epoch: {since!r}")
    token = secrets.token_hex(16)
    body = json.dumps({"reason": reason, "since": since, "token": token}).encode("utf-8")
    return token if _create_at(result_dir, name, body) else None


def _held_dir(result_dir: Path, create: bool) -> int:
    """`_open_dir`, but a dir that is absent (or vanished mid-open) raises: a relative
    operation never falls back to the process CWD."""
    dfd = _open_dir(result_dir, create)
    if dfd is None:
        raise FileNotFoundError(f"{Path(result_dir) / HOLD_DIR} is absent")
    return dfd


def _create_at(result_dir: Path, name: str, body: bytes) -> bool:
    """Write `name` whole and exclusively under the held dir fd; False when it exists."""
    tmp = f".{name}.{secrets.token_hex(8)}.tmp"
    dfd = _held_dir(result_dir, create=True)
    published = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=dfd)
        try:
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            with _locked(dfd):
                os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                published = True
        except FileExistsError:
            return False
        except OSError:
            if not published:
                raise  # once linked, the whole record stands whatever cleanup does
        _quietly(os.fsync, dfd)
        return True
    finally:
        _quietly(os.unlink, tmp, dir_fd=dfd)  # a leftover dot-temp never reads as a record
        _quietly(os.close, dfd)


def first_for(result_dir: Path, key: str, tid: str) -> bool:
    """Whether `tid` is the first task to claim `key` in this results dir, for good. The same task may ask again, so
    one that stopped between its claim and its line is not refused."""
    name = f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.line"
    if _create_at(result_dir, name, json.dumps({"task": tid}).encode("utf-8")):
        return True
    dfd = _held_dir(result_dir, create=False)
    try:
        return (_json_at(dfd, name)[0] or {}).get("task") == tid
    finally:
        os.close(dfd)


_STRETCH_FILE = "sign-in-refused.stretch"


def refused_stretch(result_dir: Path) -> float:
    """When the stretch of refused sign-ins this install is in was first seen: kept before it is told, so a
    restart tells it under the same name."""
    now = time.time()
    if _create_at(result_dir, _STRETCH_FILE, json.dumps({"from": now}).encode("utf-8")):
        return now
    dfd = _held_dir(result_dir, create=False)
    try:
        return bounded_number((_json_at(dfd, _STRETCH_FILE)[0] or {}).get("from"), 0, _MAX_EPOCH) or 0.0
    finally:
        os.close(dfd)


def end_refused_stretch(result_dir: Path) -> None:
    """The server took the sign-in: the next refusal starts a stretch of its own."""
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_STRETCH_FILE, dir_fd=dfd)
    finally:
        os.close(dfd)


_NAME_FILE = "agent-name.json"


def keep_name(result_dir: Path, agent: str, name) -> None:
    """Remember the display name the server gave for this install's agent, for a reader that may not ask it."""
    if isinstance(name, str) and name.strip() and (agent_name(result_dir) != {agent: name.strip()}):
        dfd = _held_dir(result_dir, create=True)
        try:
            with _locked(dfd):
                _replace_at(dfd, _NAME_FILE, {"agent": agent, "name": name.strip()[:200]})
        finally:
            os.close(dfd)


def agent_name(result_dir: Path) -> dict:
    """{agent id: its display name} as last kept; {} when none was, or it cannot be read."""
    try:
        dfd = _open_dir(result_dir, create=False)
        if dfd is None:
            return {}
        try:
            record = _json_at(dfd, _NAME_FILE)[0] or {}
        finally:
            os.close(dfd)
    except (OSError, ValueError):
        return {}
    agent, name = record.get("agent"), record.get("name")
    return {agent: name} if isinstance(agent, str) and isinstance(name, str) else {}


def _quietly(op, *args, **kwargs) -> None:
    try:
        op(*args, **kwargs)
    except OSError:
        pass


def read(result_dir: Path, tid: str) -> "dict | None":
    """{"reason", "since", "token"} for a whole, well-formed marker; None for anything else. HoldsUnavailable is raised."""
    try:
        name = _name(tid)
        dfd = _open_dir(result_dir, create=False)
    except HoldsUnavailable:
        raise
    except (ValueError, OSError):
        return None
    if dfd is None:
        return None
    try:
        return _read_at(dfd, name)
    finally:
        os.close(dfd)


def read_checked(result_dir: Path, tid: str) -> "dict | None":
    """`read`, but an unreadable hold dir or marker raises OSError instead of reading as None:
    one that cannot be read now is not one that is absent. Nor is one from ahead of the clock, until settle_clock ran."""
    name = _name(tid)
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return None
    try:
        record, why = _json_at(dfd, name)
        if record is None and bounded_file_read.unreadable(why):
            raise OSError(f"the hold marker of {tid} is {why}")
        if _ahead((record or {}).get("since")):
            raise OSError(f"the hold marker of {tid} is from a clock that was ahead")
        return _marker(record)
    finally:
        os.close(dfd)


def _lock_file(name: str, dfd: int) -> int:
    """A lock file in the hold dir, made when it isn't there. macOS may answer "no such file" to one of two that make it
    at the same moment; by the next try it is there."""
    for left in range(19, -1, -1):
        try:
            return os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        except FileNotFoundError:
            if not left:
                raise
            time.sleep(0.005)
    raise AssertionError("unreachable")  # pragma: no cover


@contextlib.contextmanager
def _locked(dfd: int):
    """Exclusive lock on the hold dir's own `.lock` (opened through `dfd`, never a symlink):
    every create and owned unlink in it is serialized against each other."""
    fd = _lock_file(LOCK_NAME, dfd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _unlink_owned(dfd: int, name: str, token: "str | None") -> bool:
    """Unlink `name` when `token` is None or is the token the file records; under the
    dir lock, so the file read is the file removed."""
    with _locked(dfd):
        if token is not None and (_json_at(dfd, name)[0] or {}).get("token") != token:
            return False
        try:
            os.unlink(name, dir_fd=dfd)
        except FileNotFoundError:
            return False
        return True


def release(result_dir: Path, tid: str, token: "str | None" = None) -> bool:
    """Remove the marker; with `token`, only the hold that token placed. True when removed."""
    name = _name(tid)
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return False
    try:
        return _unlink_owned(dfd, name, token)
    finally:
        os.close(dfd)


def _notice_name(tid: str) -> str:
    return f"{_name(tid)[:-len('.json')]}.notice"


def mark_notice(result_dir: Path, tid: str) -> "str | None":
    """Record, durably and once, that this caller queues the task's first notice, generation 0,
    not yet armed: its token, or None when another caller already did."""
    token = secrets.token_hex(16)
    body = json.dumps({"token": token, "gen": 0, "armed": False}).encode("utf-8")
    return token if _create_at(result_dir, _notice_name(tid), body) else None


def _notice_fields(record: dict) -> dict:
    gen = record.get("gen")
    if not (isinstance(record.get("token"), str) and isinstance(record.get("armed", False), bool)
            and (gen is None or (type(gen) is int and 0 <= gen < NOTICE_GEN_LIMIT))):
        raise ValueError("the notice record is not one a hold wrote")
    return {"token": record["token"], "gen": gen, "armed": record.get("armed", False)}


def notice_record(result_dir: Path, tid: str) -> "dict | None":
    """{"token", "gen", "armed"} of the task's notice record, None when it has none. "gen" is
    None for a record from before generations. OSError or ValueError when it cannot be read."""
    name = _notice_name(tid)
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return None
    try:
        record, why = _json_at(dfd, name)
    finally:
        os.close(dfd)
    if record is None:
        if not why:
            return None
        raise OSError(f"the notice record of {tid} is unusable: {why}")
    return _notice_fields(record)


def _replace_at(dfd: int, name: str, record: dict) -> None:
    """Replace `name` with `record` in one step; the caller holds the dir lock."""
    tmp = f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    try:
        try:
            view = memoryview(json.dumps(record).encode("utf-8"))
            while view:  # a short write is legal: the record is whole or not replaced
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        _quietly(os.unlink, tmp, dir_fd=dfd)


def _rewrite_notice(result_dir: Path, tid: str, token: str, change) -> dict:
    """Replace the notice record `token` names with `change(fields)`, in one locked step."""
    name = _notice_name(tid)
    dfd = _held_dir(result_dir, create=False)
    try:
        with _locked(dfd):
            record, why = _json_at(dfd, name)
            fields = _notice_fields(record) if record is not None else None
            if fields is None or fields["token"] != token or fields["gen"] is None:
                raise ValueError(f"the notice record of {tid} changed ({why or 'another token'})")
            new = change(fields)
            _replace_at(dfd, name, new)
            return new
    finally:
        os.close(dfd)


def advance_notice(result_dir: Path, tid: str, token: str) -> "tuple[str, int]":
    """Retire the record's unarmed generation for the next one: (new token, new gen)."""
    new_token = secrets.token_hex(16)

    def nxt(fields):
        if fields["armed"] or fields["gen"] + 1 >= NOTICE_GEN_LIMIT:
            raise ValueError(f"the notice of {tid} is armed or out of generations")
        return {"token": new_token, "gen": fields["gen"] + 1, "armed": False}
    return new_token, _rewrite_notice(result_dir, tid, token, nxt)["gen"]


def arm_notice(result_dir: Path, tid: str, token: str) -> None:
    """Mark the record's generation as the one line a hold stands on, which a drain may send."""
    _rewrite_notice(result_dir, tid, token, lambda f: {**f, "armed": True})


def disarm_notice(result_dir: Path, tid: str, token: str) -> None:
    """Take back the arming of the record's generation, whose hold was never placed."""
    _rewrite_notice(result_dir, tid, token, lambda f: {**f, "armed": False})


def line_veto(result_dir: Path, tid: str, ts: "int | None") -> "str | None":
    """Asked at a drain's send of a message about `tid` named with `ts`: why a hold line (ts below
    NOTICE_GEN_LIMIT) must not be sent, or None. Only the record's own generation, once armed,
    with its hold standing, is sent; a record from before generations needs its hold standing.
    A still-open line is sent only while no hold stands: the hold said its own line."""
    if ts is None or not 0 <= ts <= STILL_OPEN[-1]:
        return None
    try:
        held = read_checked(result_dir, tid)
        if ts in STILL_OPEN:
            return "the item waits for the owner" if held is not None else None
        fields = notice_record(result_dir, tid)
    except (OSError, ValueError) as e:
        # Unreadable is not absent: the drain keeps the line for a later pass.
        return Defer(f"its hold could not be checked ({e})")
    if fields is not None and fields["gen"] is None:
        return None if held is not None else "no hold stands on it"
    if fields is None or fields["gen"] != ts:
        return "a later hold line replaced it, or no hold queued it"
    if not fields["armed"] or held is None:
        return "no hold stands on it"
    return None


def clear_notice(result_dir: Path, tid: str, token: str) -> None:
    """Forget this caller's notice record, whose notice was never queued."""
    dfd = _held_dir(result_dir, create=False)
    try:
        _unlink_owned(dfd, _notice_name(tid), token)
    finally:
        os.close(dfd)


def notice_marked(result_dir: Path, tid: str) -> bool:
    """Whether a notice was ever queued for this task; an unreadable dir counts as queued."""
    name = _notice_name(tid)
    try:
        dfd = _open_dir(result_dir, create=False)
    except (OSError, ValueError):
        return True
    if dfd is None:
        return False
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    finally:
        os.close(dfd)


# The moments a hold or a card record keeps, all of them past when they were written.
_MOMENTS = ("since", "at", "sent_at", "unclear_from", "unclear_at", "read_at", "replayed_at", "answered_at", "used_at", "held_at", "conflict_at",
            "refused_from", "refused_at")


def _ahead(value) -> bool:
    return (bounded_number(value, 0, _MAX_EPOCH) or 0) > time.time() + SINCE_SKEW_S


def settle_clock(result_dir: Path) -> None:
    """Bring each moment that lies ahead of the clock back to now, in the order they had: the clock was set back since
    they were written, and an item would else be left alone until the clock has caught up."""
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return
    try:
        with _locked(dfd):
            records = {n: _json_at(dfd, n, _ASK_MAX_BYTES)[0] or {} for n in os.listdir(dfd)
                       if n.endswith((".json", ".ask", ".act")) and valid_tid(n.rpartition(".")[0])}
            ahead = {n: [k for k in _MOMENTS if _ahead(r.get(k))] for n, r in records.items()}
            times, now = sorted({records[n][k] for n, keys in ahead.items() for k in keys}), time.time()
            settled = {t: now - (len(times) - i) / 1000 for i, t in enumerate(times)}      # a millisecond apart
            for name, keys in ahead.items():
                if keys:
                    _replace_at(dfd, name, {**records[name], **{k: settled[records[name][k]] for k in keys}})
    finally:
        os.close(dfd)


def prune(result_dir: Path, task_dir: Path) -> None:
    """Drop the holds of tasks no longer in `task_dir` (answered and archived)."""
    dfd = _open_dir(result_dir, create=False)
    if dfd is None:
        return
    try:
        for name in os.listdir(dfd):
            tid = next((name[:-len(x)] for x in (".json", ".notice", ".ask", ".act", ".asklock") if name.endswith(x)), "")
            if valid_tid(tid) and not (Path(task_dir) / f"{tid}.txt").exists():
                _unlink_owned(dfd, name, None)
    finally:
        os.close(dfd)


ASK_STATES = ("sending", "open", "unknown", "approved", "used", "declined", "expired", "cancelled", "changed", "unused",
              "doing", "held", "done", "not_done", "unconfirmed", "changed_since")
ASK_LOCK_WAIT_S = 30.0
_ASK_MAX_BYTES = 32 * 1024


def _ask_name(tid: str) -> str:
    return f"{_name(tid)[:-len('.json')]}.ask"


def _act_name(tid: str) -> str:
    return f"{_name(tid)[:-len('.json')]}.act"


# In a `.ask` file: the record is in the `.act` file beside it.
_ELSEWHERE = "act_elsewhere"


def _for_older_code(record: dict) -> dict:
    """What stands under the name an older version reads. It would hand the owner's yes for an act to a worker, so it
    finds a card that ended: that asks nobody, tells nobody and frees nothing, and closes the owner's answer quietly."""
    return {**{k: record[k] for k in ("operation_id", "room", "agent", "owner", "at")}, "prompt": "(kept by a newer version)",
            "state": "expired", _ELSEWHERE: True, **({"question_id": record["question_id"]} if record.get("question_id") else {})}


def _ask_fields(record) -> "dict | None":
    texts = ("operation_id", "room", "agent", "owner", "prompt")
    if not (isinstance(record, dict) and record.get("state") in ASK_STATES
            and all(isinstance(record.get(k), str) and record[k] for k in texts)
            and isinstance(record.get("question_id", ""), str) and bounded_number(record.get("at"), 0, _MAX_EPOCH) is not None
            and (record["state"] in ("sending", "unknown", "expired") or record.get("question_id"))):
        return None
    return record


def read_ask(result_dir: Path, tid: str) -> "dict | None":
    """The owner's question card kept for the task; None when it has none. An unusable record raises:
    a card may stand that it no longer names."""
    name, dfd = _ask_name(tid), _open_dir(result_dir, create=False)
    if dfd is None:
        return None
    try:
        record, why = _json_at(dfd, _act_name(tid), _ASK_MAX_BYTES)
        if record is None and not why:
            record, why = _json_at(dfd, name, _ASK_MAX_BYTES)
    finally:
        os.close(dfd)
    if (record is None and not why) or (record or {}).get(_ELSEWHERE):
        return None
    fields = _ask_fields(record)
    if fields is None:
        raise ValueError(f"the owner-card record of {tid} is unusable ({why or 'not one hold wrote'})")
    return fields


@contextlib.contextmanager
def ask_lock(result_dir: Path, tid: str, wait_s: float = ASK_LOCK_WAIT_S):
    """One writer of the task's card record at a time, from its read to its last change, the call to the
    server included. TimeoutError when another one holds it past `wait_s`."""
    dfd = _held_dir(result_dir, create=True)
    try:
        fd = _lock_file(f"{_name(tid)[:-len('.json')]}.asklock", dfd)
    finally:
        os.close(dfd)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"the owner card of {tid} is in use") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def write_ask(result_dir: Path, tid: str, record: dict) -> None:
    """Replace the task's card record whole."""
    if _ask_fields(record) is None:
        raise ValueError(f"not an owner-card record for {tid}")
    name, dfd = _ask_name(tid), _held_dir(result_dir, create=True)
    try:
        with _locked(dfd):
            if not record.get("act"):
                _replace_at(dfd, name, record)
                return
            older = _for_older_code(record)         # first: no moment shows an older version a card to act on
            if _json_at(dfd, name, _ASK_MAX_BYTES)[0] != older:
                _replace_at(dfd, name, older)
            _replace_at(dfd, _act_name(tid), record)
    finally:
        os.close(dfd)


def drop_ask(result_dir: Path, tid: str) -> None:
    dfd = _held_dir(result_dir, create=False)
    try:
        _unlink_owned(dfd, _act_name(tid), None)
        _unlink_owned(dfd, _ask_name(tid), None)
    finally:
        os.close(dfd)


def asks(result_dir: Path) -> dict:
    """{task id: its card record} for every usable record."""
    try:
        dfd = _open_dir(result_dir, create=False)
        if dfd is None:
            return {}
        try:
            names = sorted(n for n in os.listdir(dfd) if n.endswith((".ask", ".act")) and valid_tid(n[:-len(".ask")]))
            read = {}
            for n in reversed(names):       # the `.act` one last: it is the record where both stand
                record = _json_at(dfd, n, _ASK_MAX_BYTES)[0]
                read[n[:-len(".ask")]] = None if (record or {}).get(_ELSEWHERE) else _ask_fields(record)
        finally:
            os.close(dfd)
    except (OSError, ValueError):
        return {}
    return {tid: record for tid, record in read.items() if record is not None}


_SENDERS_FILE = "ask-senders.json"
SENDERS_DAY_S, SENDERS_DAY_MAX = 24 * 3600.0, 200


def admit_ask(result_dir: Path, tid: str, sender: str, per_day: int, open_each: int, open_all: int) -> str:
    """"" when `sender`, who is not the owner, may cause one more card, which counts from here on; else "day",
    "sender" or "all", the limit that is reached. The same task counts once, however often it asks. Counted in one
    locked step; a count that cannot be read raises, so no card goes out on it."""
    now, key = time.time(), sender_key(sender)
    waiting = {t: r.get("sender_key") for t, r in asks(result_dir).items()
               if r.get("sender_key") and r["state"] in ("sending", "unknown", "open")}
    dfd = _held_dir(result_dir, create=True)
    try:
        with _locked(dfd):
            record, why = _json_at(dfd, _SENDERS_FILE, _ASK_MAX_BYTES)
            if record is None and why:
                raise OSError(f"the count of question cards is unusable: {why}")
            kept = [row for row in (record or {}).get("cards", []) if now - row[2] < SENDERS_DAY_S]
            if any(row[0] == tid for row in kept):
                return ""
            if sum(row[1] == key for row in kept) >= per_day or len(kept) >= SENDERS_DAY_MAX:
                return "day"
            if sum(k == key for t, k in waiting.items() if t != tid) >= open_each:
                return "sender"
            if len(waiting.keys() - {tid}) >= open_all:
                return "all"
            _replace_at(dfd, _SENDERS_FILE, {"cards": kept + [[tid, key, now]]})
            return ""
    finally:
        os.close(dfd)


def sender_key(sender: str) -> str:
    """How `admit_ask` knows a sender's open cards."""
    return hashlib.sha256(sender.lower().encode("utf-8")).hexdigest()[:24]
