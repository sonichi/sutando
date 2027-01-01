#!/usr/bin/env python3
"""A worker's durable identity: which worker, which conversation, which run.

Three questions with three different answers, and collapsing any two of them
loses information the others cannot recover:

    worker_id           which worker is this?      kept for the worker's life
    runtime_session_id  which conversation?        carried over on resume
    incarnation_id      which RUN of this worker?  new each execution instance

The runtime already distinguishes the two session cases — `--resume <id>` keeps
the session id, `--fork-session` mints a new one from the same history — so
lineage records the RELATION between sessions, never a flat list of ancestors.
A list cannot say whether a session continued from another or is unrelated, and
inventing a parent for an independent session is a fabrication every later
reader inherits.

Measured on this workspace before writing this: a core's own done-flags resolved
to three different sessions, because every restart began a new one. A worker maps
to MANY sessions over its life, so none of this is derivable after the fact — it
is recorded at start or it is lost.
"""
from __future__ import annotations

import contextlib
import fcntl
import itertools
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# helpers live in the core; repo root is parents[3] from this directory
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from workspace_default import resolve_workspace  # noqa: E402

RELATION_NEW = "new"
RELATION_RESUMED = "resumed"
RELATION_FORKED = "forked"
RELATIONS = (RELATION_NEW, RELATION_RESUMED, RELATION_FORKED)

END_REASONS = ("exited", "crashed", "killed", "superseded", "unknown")

# `[a-z0-9][a-z0-9-]{0,31}` is the recipient-id bound; uuid4().hex is exactly 32.
WORKER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# A session id becomes a file name and a glob, so only the runtime's own characters pass.
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,79}\Z")
FORK_HEAD_ROWS = 200
MAX_COPIES = 50


class IdentityError(Exception):
    """A record was asked for something its schema cannot express."""


def new_worker_id() -> str:
    """122 random bits. A counter cannot satisfy 'never reused' across hosts:
    two machines on a synced workspace compute the same next value."""
    return uuid.uuid4().hex


def new_incarnation_id() -> str:
    return uuid.uuid4().hex


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def worker_dir(workspace, worker_id: str) -> Path:
    """`workspace=None` resolves through the one sanctioned helper — a second
    resolution path is how readers and writers end up in different trees."""
    if not WORKER_ID_RE.match(worker_id):
        raise IdentityError(f"worker id must match {WORKER_ID_RE.pattern!r}: {worker_id!r}")
    root = Path(workspace) if workspace is not None else resolve_workspace()
    return root / "state" / "workers" / worker_id


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, payload) -> None:
    """Atomic FOR THE READER: no reader ever sees a truncated record.

    The suffix carries a uuid, not just the pid: two writers in ONE process
    share a pid, and the loser of that race gets FileNotFoundError from replace.
    `_appending` already serialises writers, so this is a second guard — keep it;
    it is what protects a caller that writes without the lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _appending(path: Path):
    """Read-modify-write under an exclusive lock, so no row is lost.

    `_write` alone protects the reader; it does not serialise two writers, and a
    lost lineage row is unrecoverable — it is recorded at start or never.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def sessions_path(workspace, worker_id): return worker_dir(workspace, worker_id) / "sessions.json"
def incarnations_path(workspace, worker_id): return worker_dir(workspace, worker_id) / "incarnations.json"
def current_path(workspace, worker_id): return worker_dir(workspace, worker_id) / "current.json"


def sessions(workspace, worker_id) -> list:
    return _read(sessions_path(workspace, worker_id), {}).get("sessions", [])


def incarnations(workspace, worker_id) -> list:
    return _read(incarnations_path(workspace, worker_id), {}).get("incarnations", [])


def current(workspace, worker_id) -> dict:
    return _read(current_path(workspace, worker_id),
                 {"session_id": None, "incarnation_id": None})


def transcript_path_for(workspace, cwd: str, session_id: str) -> str:
    """Where the runtime keeps this session's transcript, or "" if not there yet.

    Empty means "no file", never "unknown": a path to a file nobody wrote turns
    a not-yet-started session into a lost one.
    """
    if not (cwd and session_id):
        return ""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    f = (Path(workspace) / ".claude-sutando" / "projects" / slug
         / f"{session_id}.jsonl")
    return str(f) if f.is_file() else ""


def record_session(workspace, worker_id: str, session_id: str, *, runtime: str,
                   relation: str, parent_session_id=None, host: str = "",
                   cwd: str = "", transcript_path: str = "") -> dict:
    """Add one session to the lineage. Resuming records NOTHING here — the
    conversation is unchanged; only a new run begins."""
    if relation not in RELATIONS:
        raise IdentityError(f"relation must be one of {RELATIONS}: {relation!r}")
    if relation == RELATION_FORKED and not parent_session_id:
        raise IdentityError("a forked session must name the session it came from")
    if relation == RELATION_NEW and parent_session_id:
        raise IdentityError("a new session has no parent — inventing one falsifies the lineage")

    path = sessions_path(workspace, worker_id)
    # The whole read-check-append-write is one critical section: the idempotence
    # check above is only meaningful if nobody appends between it and the write.
    with _appending(path):
        rows = sessions(workspace, worker_id)
        if any(r["session_id"] == session_id for r in rows):
            return next(r for r in rows if r["session_id"] == session_id)
        row = {"session_id": session_id, "runtime": runtime, "relation": relation,
               "parent_session_id": parent_session_id,
               "transcript": {"host": host, "cwd": cwd,
                              "path": transcript_path
                              or transcript_path_for(workspace, cwd, session_id)},
               "first_seen": _now()}
        rows.append(row)
        _write(path, {"sessions": rows})
    return row


def _transcript_file(workspace, session_id: str) -> "Path | None":
    """This session's transcript in whichever project folder the runtime filed it, or None."""
    if not SESSION_ID_RE.match(session_id or ""):
        return None
    root = Path(workspace) / ".claude-sutando" / "projects"
    return next((f for f in sorted(root.glob(f"*/{session_id}.jsonl")) if f.is_file()), None)


def forked_from(transcript: Path) -> str:
    """The session this transcript was copied from, or "" when it is not a copy.

    The runtime marks every copied row; the copied history leads the file, so the head answers.
    """
    try:
        with open(transcript, encoding="utf-8", errors="replace") as fh:
            for line in itertools.islice(fh, FORK_HEAD_ROWS):
                if '"forkedFrom"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                mark = row.get("forkedFrom") if isinstance(row, dict) else None
                if isinstance(mark, dict) and SESSION_ID_RE.match(str(mark.get("sessionId") or "")):
                    return mark["sessionId"]
    except OSError:
        pass
    return ""


def adopt_copy(workspace, worker_id: str, session_id: str) -> dict:
    """Record the conversation a worker was seen in when it is a copy of one it already owns.

    {"session_id": the recorded id or None, "why": a reason when it was not recorded}. Every
    copy between the two is recorded with its parent, so the lineage has no gap.
    """
    rows = {r["session_id"]: r for r in sessions(workspace, worker_id)}
    chain, at = [], session_id
    while at not in rows:
        owner = worker_for_session(workspace, at)
        if owner is not None:
            return {"session_id": None, "why": f"session {at!r} belongs to worker {owner!r}"}
        f = _transcript_file(workspace, at)
        if f is None:
            return {"session_id": None, "why": f"no transcript for session {at!r}"}
        parent = forked_from(f)
        if not parent:
            return {"session_id": None, "why": f"session {at!r} is not a copy of this worker's conversation"}
        chain.append((at, parent, str(f)))
        if len(chain) > MAX_COPIES or any(parent == c[0] for c in chain):
            return {"session_id": None, "why": f"the copies behind session {session_id!r} have no end"}
        at = parent
    base = rows[at]
    where = base.get("transcript") or {}
    for sid, parent, path in reversed(chain):
        record_session(workspace, worker_id, sid, runtime=base.get("runtime") or "claude",
                       relation=RELATION_FORKED, parent_session_id=parent,
                       host=where.get("host", ""), cwd=where.get("cwd", ""), transcript_path=path)
    return {"session_id": session_id, "why": ""}


def resumable(workspace, worker_id: str, session_id: str) -> dict:
    """The conversation to reopen for `session_id`: itself, else its nearest ancestor still on disk.

    {"session_id", "missing": [ids passed over]}. With none on disk the answer is `session_id`
    unchanged: the runtime refuses it, and nothing here starts an empty conversation instead.
    """
    rows = {r["session_id"]: r for r in sessions(workspace, worker_id)}
    missing, at = [], session_id
    while True:
        if _transcript_file(workspace, at) is not None:
            return {"session_id": at, "missing": missing}
        parent = (rows.get(at) or {}).get("parent_session_id")
        missing.append(at)
        if parent not in rows or parent in missing:
            return {"session_id": session_id, "missing": []}
        at = parent


def worker_for_session(workspace, session_id: str) -> "str | None":
    """Which worker owns this runtime session, or None.

    Resume needs the worker id BEFORE it can touch that worker's records, and
    the caller only has what the runtime knows — a session id. Scanning here
    keeps lineage questions in the module that owns lineage.
    """
    root = Path(workspace) / "state" / "workers"
    if not root.is_dir():
        return None
    for d in sorted(root.iterdir()):
        if d.is_dir() and any(r.get("session_id") == session_id
                              for r in sessions(workspace, d.name)):
            return d.name
    return None


def start_incarnation(workspace, worker_id: str, session_id,
                      incarnation_id=None, tmux_socket: str = "",
                      tmux_session: str = "", runtime: str = "", cwd: str = "") -> dict:
    """Begin one run. A watcher restart, a terminal reattach, or a delivered
    message is NOT a new run and must not call this.

    The tmux locator belongs to the RUN: a later run may land in a fresh tmux
    session while `worker_id` stays put. Record the socket and the session NAME
    — tmux's own `$28`/`%28` ids are server-assigned counters, reassigned when
    the server restarts, so they point at nothing after one.
    """
    if session_id is None and runtime != "codex":
        raise IdentityError("only a Codex incarnation may have an unknown session id")
    if session_id is None and not worker_dir(workspace, worker_id).is_dir():
        raise IdentityError(f"worker {worker_id!r} has no identity record")
    if session_id is not None and not any(
            r["session_id"] == session_id for r in sessions(workspace, worker_id)):
        raise IdentityError(f"session {session_id!r} is not in this worker's lineage")
    row = {"incarnation_id": incarnation_id or new_incarnation_id(),
           "session_id": session_id, "started_at": _now(),
           "tmux": {"socket": tmux_socket, "session_name": tmux_session},
           "ended_at": None, "end_reason": None}
    if runtime == "codex":
        row["runtime"] = runtime
        row["cwd"] = cwd
    path = incarnations_path(workspace, worker_id)
    with _appending(path):
        rows = incarnations(workspace, worker_id)
        rows.append(row)
        _write(path, {"incarnations": rows})
    _write(current_path(workspace, worker_id),
           {"session_id": session_id, "incarnation_id": row["incarnation_id"]})
    return row


def end_incarnation(workspace, worker_id: str, incarnation_id: str,
                    end_reason: str = "unknown") -> dict:
    if end_reason not in END_REASONS:
        raise IdentityError(f"end_reason must be one of {END_REASONS}: {end_reason!r}")
    path = incarnations_path(workspace, worker_id)
    # Same critical section as the appends: this rewrites the WHOLE list, so a
    # concurrent start_incarnation would otherwise be dropped by this write.
    with _appending(path):
        rows = incarnations(workspace, worker_id)
        for row in rows:
            if row["incarnation_id"] == incarnation_id:
                row["ended_at"], row["end_reason"] = _now(), end_reason
                _write(path, {"incarnations": rows})
                if current(workspace, worker_id).get("incarnation_id") == incarnation_id:
                    _write(current_path(workspace, worker_id),
                           {"session_id": None, "incarnation_id": None})
                return row
    raise IdentityError(f"no such incarnation: {incarnation_id!r}")


def tmux_session_name(worker_id: str) -> str:
    """Derived from the id, never the label — renaming a worker is a one-field
    edit, not a process migration. Look it up as `-t "=<name>"`: without the
    `=`, tmux prefix-matches and a short id attaches to the wrong worker."""
    return f"sutando-worker-{worker_id}"


def create_worker(workspace, *, runtime: str, host: str = "", cwd: str = "",
                  session_id=None, resume=False, fork_from=None,
                  transcript_path: str = "", tmux_socket: str = "",
                  worker_id=None) -> dict:
    """Mint a worker and open its first run.

    `resume` keeps the given session id and its lineage is the caller's to have
    recorded; `fork_from` records a new session descended from that one; neither
    means the new worker owns the earlier history — that stays with whoever ran it.
    """
    if resume and fork_from:
        raise IdentityError("resume and fork are different operations — pick one")
    if runtime == "codex" and (resume or fork_from or session_id):
        raise IdentityError("Codex does not accept a caller-assigned session id")
    if (resume or fork_from) and not session_id:
        raise IdentityError("resuming or forking needs the session id to act on")

    # A caller that must check a precondition against this worker's derived
    # names — its tmux session — has to know the id before the record exists.
    if worker_id is None:
        worker_id = new_worker_id()
    elif worker_dir(workspace, worker_id).exists():
        raise IdentityError(f"worker {worker_id} already exists")
    sid = session_id or (None if runtime == "codex" else uuid.uuid4().hex)
    relation = RELATION_RESUMED if resume else (RELATION_FORKED if fork_from else RELATION_NEW)
    if sid is None:
        worker_dir(workspace, worker_id).mkdir(parents=True, exist_ok=False)
    else:
        record_session(workspace, worker_id, sid, runtime=runtime, relation=relation,
                       parent_session_id=fork_from, host=host, cwd=cwd,
                       transcript_path=transcript_path)
    inc = start_incarnation(workspace, worker_id, sid, tmux_socket=tmux_socket,
                            tmux_session=tmux_session_name(worker_id), runtime=runtime,
                            cwd=cwd)
    return {"worker_id": worker_id, "runtime_session_id": sid,
            "incarnation_id": inc["incarnation_id"], "relation": relation,
            "tmux_session": inc["tmux"]["session_name"]}
