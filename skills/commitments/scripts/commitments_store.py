#!/usr/bin/env python3
"""The owner's deferred commitments: one local cache, the only writer of it, and its room mirror.

A row keeps its source's audience, read only from the `--from` task file's own headers (never a
caller's word). Its full content (quote, link, action, trigger) is filed only when that task came
from the commitments room itself; a row from anywhere else (the owner's DM, another
room) is filed as its id, holder, trigger kind, status, deadline and the `--summary` the agent
wrote to be shared, and stays local-only without one.

`<workspace>/state/commitments.json` holds every commitment this host recorded. Each change goes
through `mutate` (a lock, then a staged file renamed whole) and bumps the record's `rev`; a record
whose `rev` is past its `synced_rev` is the outbox. `sync` files those rows into the shared
"Commitments" database in the owner's agents room, through the room client of the installed
pending-questions store (the same room and the same writer), and marks each row synced only
when the room confirmed it. An unreachable room leaves the rows held for the next pass.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

STORE_NAME = "commitments.json"
STATUSES = ("open", "due", "done", "dropped")
OPEN = ("open", "due")
ID_RE = re.compile(r"^cm-[0-9a-f]{8}$")
TEXT_MAX = 4000
FIELDS = ("id", "asked_by", "quote", "link", "holder", "trigger_kind", "trigger", "action", "status",
          "deadline", "created_at", "fired_at", "done_at")


def _opt(ident: str, name: str, color: str, group: str) -> dict:
    return {"id": ident, "name": name, "color": color, "group": group}


SCHEMA = {
    "id": "commitments",
    "name": "Commitments",
    "props": [
        {"id": "name", "name": "Action", "type": "title"},
        {"id": "status", "name": "Status", "type": "status",
         "options": [_opt("open", "Open", "red", "todo"), _opt("due", "Due", "yellow", "doing"),
                     _opt("done", "Done", "green", "done"), _opt("dropped", "Dropped", "gray", "done")]},
        {"id": "holder", "name": "Holder", "type": "text"},
        {"id": "asked_by", "name": "Asked by", "type": "text"},
        {"id": "quote", "name": "Quote", "type": "text"},
        {"id": "link", "name": "Link", "type": "text"},
        {"id": "trigger", "name": "Trigger", "type": "text"},
        {"id": "trigger_kind", "name": "Trigger kind", "type": "text"},
        {"id": "deadline", "name": "Deadline", "type": "text"},
        {"id": "created_at", "name": "Created", "type": "text"},
        {"id": "fired_at", "name": "Fired", "type": "text"},
        {"id": "done_at", "name": "Done", "type": "text"},
        {"id": "commitment_id", "name": "Commitment id", "type": "text"},
        {"id": "host", "name": "Host", "type": "text"},
        {"id": "recovery", "name": "Recovery", "type": "text"},
    ],
    "views": [
        {"id": "board", "name": "Board", "layout": "board", "groupBy": "status",
         "hidden": ["commitment_id", "host", "recovery", "trigger_kind"],
         "filter": [{"prop": "recovery", "op": "empty"}]},
        {"id": "table", "name": "Table", "layout": "table", "hidden": ["host", "recovery"],
         "filter": [{"prop": "recovery", "op": "empty"}]},
    ],
}


class StoreError(RuntimeError):
    """The cache exists but is not a commitments record list, or an id is unknown."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def store_path(workspace: Path) -> Path:
    from workspace_default import status_path  # noqa: PLC0415 — heavy loader
    return status_path(STORE_NAME, Path(workspace))


def read(workspace: Path) -> List[dict]:
    path = store_path(workspace)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StoreError(f"{path}: not JSON ({exc})") from exc
    recs = data.get("commitments") if isinstance(data, dict) else None
    if not isinstance(recs, list) or not all(isinstance(r, dict) for r in recs):
        raise StoreError(f"{path}: no 'commitments' list")
    return recs


def _write(path: Path, records: List[dict]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"commitments": records}, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _locked(workspace: Path):
    from file_lock import locked_file  # noqa: PLC0415
    path = store_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".lock")):
        yield path


def mutate(workspace: Path, fn: Callable[[List[dict]], object]):
    """Run `fn` on the records under the lock; whatever it leaves is published whole."""
    with _locked(workspace) as path:
        records = read(workspace)
        out = fn(records)
        _write(path, records)
    return out


def touch(rec: dict, **changes) -> dict:
    rec.update(changes)
    rec["rev"] = int(rec.get("rev") or 0) + 1
    return rec


def _clean(value, name: str, required: bool = True) -> Optional[str]:
    value = (value or "").strip()
    if required and not value:
        raise ValueError(f"--{name.replace('_', '-')} is required")
    if len(value) > TEXT_MAX:
        raise ValueError(f"--{name.replace('_', '-')} is over {TEXT_MAX} characters")
    return value or None


def task_room(workspace: Path, task_id: str) -> Optional[str]:
    """The room the task came from (`source_room_id`, else `channel_id`); None when unknown."""
    import local_task_protocol as protocol  # noqa: PLC0415
    import task_archive as archive  # noqa: PLC0415
    tasks = Path(workspace) / "tasks"
    try:
        found = archive.find_task_file(tasks, task_id) or protocol.find_archived_task(tasks, task_id)
        if found is None:
            return None
        h = protocol.parse_task_headers(found.read_text(encoding="utf-8")).headers
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return (h.get("source_room_id") or h.get("channel_id") or "").strip() or None


def add(workspace: Path, *, asked_by, quote, holder, trigger, action, from_task,
        link=None, deadline=None, summary=None) -> dict:
    from commitments_triggers import parse  # noqa: PLC0415
    spec = parse(trigger)
    if deadline:
        deadline = _parse_iso(deadline, "--deadline").isoformat(timespec="seconds")
    rec = {"id": "", "asked_by": _clean(asked_by, "asked_by"), "quote": _clean(quote, "quote"),
           "link": _clean(link, "link", False), "holder": _clean(holder, "holder"),
           "trigger_kind": spec.kind, "trigger": spec.text, "action": _clean(action, "do"),
           "status": "open", "deadline": deadline or None, "created_at": now_iso(), "fired_at": None,
           "done_at": None, "from_task": _clean(from_task, "from"), "rev": 1, "synced_rev": 0,
           "summary": _clean(summary, "summary", False)}
    room = task_room(workspace, rec["from_task"])
    rec["source_audience"] = f"room:{room}" if room else "private"

    def _add(records):
        ids = {r.get("id") for r in records}
        rec["id"] = f"cm-{secrets.token_hex(4)}"
        while rec["id"] in ids:
            rec["id"] = f"cm-{secrets.token_hex(4)}"
        records.append(rec)
        return dict(rec)
    return mutate(workspace, _add)


def close(workspace: Path, cid: str, status: str, reason: Optional[str] = None) -> dict:
    """`done` or `dropped`; a closed record stays as it was. StoreError for an unknown id."""
    def _close(records):
        for r in records:
            if r.get("id") == cid:
                if r.get("status") in OPEN:
                    touch(r, status=status, done_at=now_iso(), **({"reason": reason} if reason else {}))
                return dict(r)
        raise StoreError(f"no commitment {cid}")
    return mutate(workspace, _close)


def _parse_iso(value: str, what: str) -> datetime:
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{what} is not an ISO time: {value!r}") from None
    if t.tzinfo is None:
        raise ValueError(f"{what} needs a UTC offset: {value!r}")
    return t


def overdue(rec: dict, now: datetime) -> bool:
    if rec.get("status") not in OPEN or not rec.get("deadline"):
        return False
    try:
        return _parse_iso(rec["deadline"], "deadline") <= now
    except ValueError:
        return False


# ---- the room mirror -------------------------------------------------------------------

def row_id(cid: str) -> str:
    return "c-" + cid


SHAREABLE = ("holder", "trigger_kind", "status", "deadline")


def shared_in(rec: dict, room: Optional[str]) -> bool:
    """True when the row came from `room` itself, so the room may hold all of it."""
    return bool(room) and rec.get("source_audience") == f"room:{room}"


def cells(rec: dict, host: str, room: Optional[str] = None) -> Optional[dict]:
    """The row's cells for `room`; None when it may not be filed there (private, no summary)."""
    if shared_in(rec, room):
        out = {k: rec.get(k) for k in FIELDS if k not in ("id", "action")}
        out["name"] = rec.get("action")
    elif rec.get("summary"):
        out = {k: rec.get(k) for k in SHAREABLE}
        out["name"] = rec["summary"]
    else:
        return None
    out.update({"commitment_id": rec.get("id"), "host": host})
    return out


def body(rec: dict, room: Optional[str] = None) -> str:
    if not shared_in(rec, room):
        return f"# Commitment\n\n{rec.get('summary')}\n\nThe ask's own words stay where it was made.\n"
    quote = "\n".join("> " + ln for ln in (rec.get("quote") or "").splitlines())
    return (f"# Asked\n\n{quote}\n\n{rec.get('link') or ''}\n\n# Action\n\n{rec.get('action')}\n\n"
            f"# Trigger\n\n`{rec.get('trigger')}`\n")


def room_client(workspace: Path, adapter: Optional[Path] = None) -> Tuple[object, str]:
    """(DbClient, room) through the installed pending-questions store, or (None, why not)."""
    from skill_roots import declared  # noqa: PLC0415
    found = declared("pending_questions_store", workspace, override=adapter)
    if found.script is None:
        return None, found.reason or "no pending-questions store installed"
    try:
        spec = importlib.util.spec_from_file_location("commitments_pq_adapter", found.script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        store, room = mod.room_store(Path(workspace))
    except Exception as exc:  # noqa: BLE001 — the rows stay held
        return None, f"{type(exc).__name__}: {exc}"
    if store is None:
        return None, room
    return store.client, room


def sync(workspace: Path, client, host: str, room: Optional[str] = None) -> Tuple[List[str], List[str]]:
    """(filed ids, errors): each held record pushed to the room, then marked at the rev it pushed;
    a record the room may not hold (`cells` None) is marked without being sent."""
    filed, errors = [], []
    for rec in [r for r in read(workspace) if int(r.get("rev") or 0) > int(r.get("synced_rev") or 0)]:
        rid, rev = row_id(rec["id"]), int(rec.get("rev") or 0)
        row = cells(rec, host, room)
        try:
            if row is not None:
                res = client.add_row(SCHEMA, rid, row, body(rec, room)) or {}
                if not res.get("created"):
                    client.set_cells(SCHEMA, rid, row)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{rec['id']}: {type(exc).__name__}: {exc}")
            continue

        def _mark(records, cid=rec["id"], rev=rev):
            for r in records:
                if r.get("id") == cid:
                    r["synced_rev"] = max(int(r.get("synced_rev") or 0), rev)
        mutate(workspace, _mark)
        if row is not None:
            filed.append(rec["id"])
    return filed, errors
