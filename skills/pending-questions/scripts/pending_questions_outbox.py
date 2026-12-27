"""The local hold for an owner pending question: one JSON record per ask under
`<workspace>/state/pending-questions-outbox/`, written whole in one rename before anything
else is done with the question, and a close record under its `closed/` when an answer or
a closure arrives while no store can take it. The skill's own policy, over core's generic
record directory (src/local_record.py): the ask-id grammar, both record schemas and the
two markers below are defined here and nowhere else.

Record: {"question": {ask_id, question, context, asked_at, default_action, reason,
options, priority}, "sent": "<**Sent:** line>", "saved_at": "<iso>"}. The file stem is
the ask id and must equal the record's `question.ask_id`: an id outside ASK_ID_RE is
refused before any path is built, and a file whose stem or inner id does not match is
skipped — named on stderr, never deleted. Close record: {"ask_id", "status", "at", "note"}.

Two markers under state/, kept apart: STORE_HISTORY says a room row of this workspace was
confirmed (so a store that cannot be reached later is an outage, never a measured zero);
ROOM_INTRODUCED says the owner was told once where the database lives. A pre-split install
has only the second, so it still counts as history. So does a close record naming no held
question: it is only ever written with the row in view or in outage mode, so it is the
evidence of a row when the marker itself could not be written.
"""
from __future__ import annotations

import hashlib
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from file_lock import locked_file
from local_record import RecordDir, iso as _iso, write_text_whole
from result_markers import neutralize_markers
from workspace_default import status_path

OUTBOX_DIR = "pending-questions-outbox"
CLOSED_DIR = "closed"
ROOM_ASKS_DIR = "room-asks"
ROOM_ANSWERS_DIR = "room-answers"
ROOM_CHOICES_DIR = "room-choices"
ROOM_CLOSERS_DIR = "room-closers"
ROOM_INTRODUCED = "pending-questions-db-introduced"
STORE_HISTORY = "pending-questions-store-history"
ASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
TERMINAL = ("Answered", "Resolved")
# A close whose row the store has not shown this many times, an hour or more apart, is put aside.
NO_ROW_TRIES = 24
NO_ROW_EVERY_SEC = 3600
DROPPED_DIR = "dropped"


class BadAskId(ValueError):
    """An ask id no path may be built from."""


def safe_ask_id(ask_id) -> str:
    if not isinstance(ask_id, str) or not ASK_ID_RE.match(ask_id):
        raise BadAskId(f"ask id {ask_id!r} is not [A-Za-z0-9][A-Za-z0-9._-]{{0,119}}")
    return ask_id


def one_line_title(question: str) -> str:
    return " ".join(neutralize_markers(question or "").split())[:120] or "(empty question)"


def store_history(workspace) -> bool:
    """A room row was confirmed for this workspace once (a marker, or a close record naming no
    held question); losing the store is then an outage."""
    ws = Path(workspace)
    if status_path(STORE_HISTORY, ws).exists() or status_path(ROOM_INTRODUCED, ws).exists():
        return True
    return bool(local_closes(ws)[1])


def mark_store_used(workspace, ask_id: str) -> None:
    """Idempotent: the first confirmed row writes it; later calls leave it as it is."""
    p = status_path(STORE_HISTORY, Path(workspace))
    if p.exists():
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(safe_ask_id(ask_id) + "\n", encoding="utf-8")


def room_introduced(workspace) -> bool:
    return status_path(ROOM_INTRODUCED, Path(workspace)).exists()


def mark_room_introduced(workspace, ask_id: str) -> None:
    """The ask whose queued message carried the one-time introduction."""
    p = status_path(ROOM_INTRODUCED, Path(workspace))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(safe_ask_id(ask_id) + "\n", encoding="utf-8")


def _held_ident(d: dict):
    inner = d["question"]
    if not isinstance(inner, dict):
        raise TypeError("not an object")
    return inner.get("ask_id")


class _Records(RecordDir):
    """A file no record can be read from is named on stderr once: `said_skipped`, called by the pass that may write,
    notes which ones were, and they are named again only when the file changed."""

    def __init__(self, directory, ident):
        super().__init__(directory, ident)
        self._said, self._skipped = Path(directory) / ".named-unreadable", set()

    def _named(self) -> str:
        try:
            return self._said.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return ""

    def _skip(self, path: Path, why: str) -> None:
        try:
            line = f"{path.stat().st_mtime_ns} {path.name!r}"
        except OSError:
            line = f"0 {path.name!r}"
        if line not in self._skipped | set(self._named().splitlines()):
            super()._skip(path, why)
        self._skipped.add(line)

    def said_skipped(self) -> None:
        now = "".join(line + "\n" for line in sorted(self._skipped))
        if now != self._named():
            write_text_whole(self._said, now)


class Outbox:
    """The held questions and the local close records of one workspace."""

    def __init__(self, workspace):
        self.dir = status_path(OUTBOX_DIR, Path(workspace))
        self.closed_dir = self.dir / CLOSED_DIR
        self._held = _Records(self.dir, _held_ident)
        self._closed = _Records(self.closed_dir, lambda d: d.get("ask_id"))

    def path(self, ask_id: str) -> Path:
        return self._held.path(safe_ask_id(ask_id))

    def close_path(self, ask_id: str) -> Path:
        return self._closed.path(safe_ask_id(ask_id))

    def save(self, question: dict, sent_line: str, now: Optional[float] = None, redeliver: bool = False) -> Path:
        """Hold `question` (its dict shape; `ask_id` names the file) with its delivery record.
        `redeliver`: its row, if one exists, still carries an older record and must take this one."""
        ask_id = safe_ask_id((question or {}).get("ask_id"))
        record = {"question": dict(question), "sent": sent_line,
                  "saved_at": _iso(datetime.now(timezone.utc).timestamp() if now is None else now)}
        if redeliver:
            record["redeliver"] = True
        return self._held.write(ask_id, record)

    def entries(self) -> list:
        """Every held record, oldest name first: {"ask_id", "question", "sent", "saved_at", "path"}."""
        out = []
        for name, d, p in self._held.entries():
            if not ASK_ID_RE.match(name):
                self._held._skip(p, "is not named by an ask id")
                continue
            out.append({"ask_id": name, "question": d["question"], "sent": str(d.get("sent") or ""),
                        "saved_at": str(d.get("saved_at") or ""), "redeliver": bool(d.get("redeliver")),
                        "path": p})
        return out

    def delete(self, ask_id: str) -> None:
        self._held.delete(safe_ask_id(ask_id))

    def close(self, ask_id: str, status: str, note: str = "", now: Optional[float] = None,
              answer: str = "") -> Path:
        """Record a closure no store could take: replayed by the next reconcile with a store."""
        if status not in TERMINAL:
            raise ValueError(f"a close is Answered or Resolved, not {status!r}")
        at = datetime.now(timezone.utc).timestamp() if now is None else now
        record = {"ask_id": safe_ask_id(ask_id), "status": status, "at": _iso(at), "note": note,
                  **({"answer": answer} if answer else {})}
        with self._closes_lock():
            return self._closed.write(ask_id, record)

    def _closes_lock(self):
        """Held for a write of a close record, and from the read of one to its count or removal."""
        return locked_file(self.closed_dir / ".lock", create_mode=0o600, timeout=10)

    def closes(self) -> dict:
        """ask id -> close record, for every local close not yet applied to a row."""
        out = {}
        for name, d, p in self._closed.entries():
            if ASK_ID_RE.match(name) and d.get("status") in TERMINAL:
                out[name] = {**d, "path": p}
        return out

    def close_has_no_row(self, tried: dict, now: Optional[float] = None) -> Optional[Path]:
        """The store showed rows of this host and none for the close `tried` (from `closes`). Counted on its record, at
        most once an hour, so a few quick runs on an old copy of the room can't use the count up. Nothing is done when
        the record is gone or another by now. The last time it is moved to closed/dropped/, and that path returned."""
        ask_id = tried["ask_id"]
        with self._closes_lock():
            if self.closes().get(ask_id) != tried:
                return None
            rec = {k: v for k, v in tried.items() if k != "path"}
            now = datetime.now(timezone.utc).timestamp() if now is None else now
            if _iso(now - NO_ROW_EVERY_SEC) < str(rec.get("no_row_at") or "") <= _iso(now):
                return None
            try:
                rec.update(no_row=int(rec.get("no_row") or 0) + 1, no_row_at=_iso(now))
            except (TypeError, ValueError):
                rec.update(no_row=1, no_row_at=_iso(now))
            if rec["no_row"] < NO_ROW_TRIES:
                self._closed.write(ask_id, rec)
                return None
            return self._put_aside(tried["path"])

    def close_applied(self, applied: dict, keep: bool = False) -> Optional[Path]:
        """The row of the close `applied` (from `closes`) is closed, so its record goes. One saved since it was read
        stays for the next run. `keep`: it is moved to closed/dropped/ instead, and that path returned."""
        with self._closes_lock():
            if self.closes().get(applied["ask_id"]) != applied:
                return None
            if keep:
                return self._put_aside(applied["path"])
            self.delete_close(applied["ask_id"])
            return None

    def _put_aside(self, path: Path) -> Path:
        """Under the lock, so a free name stays free."""
        aside, n = self.closed_dir / DROPPED_DIR / path.name, 1
        aside.parent.mkdir(exist_ok=True)
        while aside.exists():
            n += 1
            aside = aside.with_name(f"{path.stem}.{n}.json")
        path.rename(aside)
        return aside

    def said_skipped(self) -> None:
        """The files this object could not read were named by now; see _Records."""
        self._held.said_skipped()
        self._closed.said_skipped()

    def delete_close(self, ask_id: str) -> None:
        self._closed.delete(safe_ask_id(ask_id))


class RoomAsks:
    """Questions handed to the asking agent to post as room questions, kept until the ask is closed
    or falls back to text. Record: {"question": {...}, "room", "operation_id", "link", "saved_at",
    "owner", "task_id", "prompt", "options", "mark", "choices", "question_id", "linked_operation",
    "created_by"}; `mark` is this ask's own, in the ids of its options, and `choices` turns each id back;
    `question_id` is None until linked, and then `linked_operation` is the operation the server
    says posted it. The file stem is the ask id. Not a held question: nothing counts it."""

    def __init__(self, workspace):
        self.dir = status_path(OUTBOX_DIR, Path(workspace)) / ROOM_ASKS_DIR
        self._recs = RecordDir(self.dir, _held_ident)

    def save(self, question: dict, room: str, operation_id: str, link: Optional[str] = None,
             now: Optional[float] = None, owner: Optional[str] = None, task_id: Optional[str] = None,
             prompt: Optional[str] = None, options=None, mark: Optional[str] = None,
             choices: Optional[dict] = None) -> Path:
        ask_id = safe_ask_id((question or {}).get("ask_id"))
        return self._recs.write(ask_id, {
            "question": dict(question), "room": room, "operation_id": operation_id, "link": link,
            "owner": owner, "task_id": task_id, "prompt": prompt, "options": list(options or []),
            "mark": mark, "choices": dict(choices or {}),
            "question_id": None, "linked_operation": None, "created_by": None,
            "saved_at": _iso(datetime.now(timezone.utc).timestamp() if now is None else now)})

    def get(self, ask_id: str) -> Optional[dict]:
        p = self._recs.path(safe_ask_id(ask_id))
        return self._recs.read_file(p) if p.is_file() and self._recs.contains(p) else None

    def link(self, ask_id: str, question_id: str, operation: Optional[str] = None,
             created_by: Optional[str] = None) -> dict:
        """Name the posted question, the operation that posted it and its creator on the record;
        LookupError without one."""
        rec = self.get(ask_id)
        if rec is None:
            raise LookupError(f"no room question {ask_id} is held here")
        rec.update(question_id=question_id, linked_operation=operation, created_by=created_by)
        self._recs.write(safe_ask_id(ask_id), rec)
        return rec

    def checked(self, ask_id: str, now: float) -> None:
        """Stamp the last look-up of an unlinked request, so the next waits its turn."""
        rec = self.get(ask_id)
        if rec is not None:
            rec["checked_at"] = _iso(now)
            self._recs.write(safe_ask_id(ask_id), rec)

    def texted(self, ask_id: str, now: float) -> None:
        """The ask went out as text. The record stays, so a tap on the question that did post can
        still be linked and read, until the record would be dropped as older than any question."""
        rec = self.get(ask_id)
        if rec is not None:
            rec["texted_at"] = _iso(now)
            self._recs.write(safe_ask_id(ask_id), rec)

    def entries(self) -> list:
        """(ask id, record) per readable record, by ask id."""
        return [(name, rec) for name, rec, _ in self._recs.entries()]

    def delete(self, ask_id: str) -> None:
        self._recs.delete(safe_ask_id(ask_id))


class RoomAnswers:
    """Answers the platform's own record confirmed, kept until the row they close is closed.
    Record: {"ask_id", "receipt": {...}, "saved_at"}; the file stem is the ask id."""

    def __init__(self, workspace):
        self.dir = status_path(OUTBOX_DIR, Path(workspace)) / ROOM_ANSWERS_DIR
        self._recs = RecordDir(self.dir, lambda d: d.get("ask_id"))

    def save(self, ask_id: str, receipt: dict, now: Optional[float] = None) -> Path:
        ask_id = safe_ask_id(ask_id)
        return self._recs.write(ask_id, {
            "ask_id": ask_id, "receipt": dict(receipt),
            "saved_at": _iso(datetime.now(timezone.utc).timestamp() if now is None else now)})

    def entries(self) -> list:
        return [(name, rec) for name, rec, _ in self._recs.entries()]

    def delete(self, ask_id: str) -> None:
        self._recs.delete(safe_ask_id(ask_id))


def _question_name(question_id: str) -> str:
    """A question id may hold a colon, so its record is named by a digest."""
    return hashlib.sha256(question_id.encode("utf-8")).hexdigest()[:40]


class RoomClosers:
    """Which task is about to close a question's card over an answer in words, written before it does: started
    again, that task still knows the close as its own. The first task's note stands while it closes the card.
    Record: {"question_id", "task", "saved_at"}."""

    # A note of a task that never closed the card gives way to the next one after this; a close takes seconds.
    HOLD_SEC = 180

    def __init__(self, workspace):
        self.dir = status_path(OUTBOX_DIR, Path(workspace)) / ROOM_CLOSERS_DIR
        self._recs = RecordDir(self.dir, lambda d: _question_name(d["question_id"]))

    def claim(self, question_id: str, task: str, now: Optional[float] = None) -> str:
        """The task that closes the card: this one, or another whose note is younger than HOLD_SEC. One caller
        at a time reads and writes, so of several at once exactly one gets it. Ask only while the card is open."""
        now = datetime.now(timezone.utc).timestamp() if now is None else now
        with locked_file(self.dir / ".lock", timeout=10):
            p = self._recs.path(_question_name(question_id))
            rec = self._recs.read_file(p) if p.is_file() and self._recs.contains(p) else None
            if rec and str(rec.get("saved_at") or "") > _iso(now - self.HOLD_SEC):
                return str(rec.get("task") or "")
            self._recs.write(_question_name(question_id), {"question_id": question_id, "task": task,
                                                          "saved_at": _iso(now)})
        return task

    def task_of(self, question_id: str) -> str:
        p = self._recs.path(_question_name(question_id))
        rec = self._recs.read_file(p) if p.is_file() and self._recs.contains(p) else None
        return str((rec or {}).get("task") or "")

    def entries(self) -> list:
        return [(rec["question_id"], rec) for _, rec, _ in self._recs.entries()]

    def delete(self, question_id: str) -> None:
        self._recs.delete(_question_name(question_id))


class RoomChoices:
    """What each choice of a closed ask was called by its asker, so its answer can still be verified by that name.
    Record: {"ask_id", "question_id", "choices": {id as sent: name}, "saved_at"}; the file stem is the ask id.
    Dropped with the other room records once older than any question could be."""

    def __init__(self, workspace):
        self.dir = status_path(OUTBOX_DIR, Path(workspace)) / ROOM_CHOICES_DIR
        self._recs = RecordDir(self.dir, lambda d: d.get("ask_id"))

    def save(self, ask_id: str, question_id: str, choices: dict, now: Optional[float] = None) -> Path:
        ask_id = safe_ask_id(ask_id)
        return self._recs.write(ask_id, {
            "ask_id": ask_id, "question_id": question_id, "choices": dict(choices),
            "saved_at": _iso(datetime.now(timezone.utc).timestamp() if now is None else now)})

    def entries(self) -> list:
        return [(name, rec) for name, rec, _ in self._recs.entries()]

    def delete(self, ask_id: str) -> None:
        self._recs.delete(safe_ask_id(ask_id))


def waiting_item(ask_id: str, title: str, body: str, asked_at: Optional[float], in_room: bool,
                 priority: Optional[str] = None) -> dict:
    """The one shape every reader lists: ask id, title, a one-line snippet, the body the
    reminder reads its **Sent:** record from, when it was asked, and whether its row exists."""
    lines = [ln.strip() for ln in (body or "").splitlines()
             if ln.strip() and not ln.lstrip().startswith(("#", "**Sent:**"))]
    return {"id": title[:40], "ask_id": ask_id, "title": title, "snippet": (lines[0] if lines else "")[:120],
            "body": body or "", "asked_at": asked_at, "priority": priority, "in_room": in_room}


def held_items(workspace) -> list:
    """Held questions still open (no local close record), as waiting items not yet in the room."""
    ob = Outbox(workspace)
    closed = ob.closes()
    out = []
    for e in ob.entries():
        if e["ask_id"] in closed:
            continue
        q = e["question"]
        body = neutralize_markers(str(q.get("question") or "")).strip()
        if (q.get("context") or "").strip():
            body += "\n\n" + neutralize_markers(str(q["context"])).strip()
        body += "\n\n" + e["sent"]
        asked = q.get("asked_at")
        out.append(waiting_item(e["ask_id"], one_line_title(str(q.get("question") or "")), body,
                                float(asked) if asked else None, False, q.get("priority")))
    return out


def local_closes(workspace) -> tuple:
    """(done, pending_close): local close records split by whether a held entry carries the
    ask id. A close of a held question is a measured closure; one of an unknown id waits for
    the row it names and is neither open nor done."""
    ob = Outbox(workspace)
    held = {e["ask_id"] for e in ob.entries()}
    closes = ob.closes()
    done = sorted(a for a in closes if a in held)
    return done, sorted(a for a in closes if a not in held)
