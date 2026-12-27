#!/usr/bin/env python3
"""The owner's deferred commitments: one local cache, the only writer of it, and its room mirror.

The quote, link, action and trigger never leave the local cache. A room row carries only the id,
holder, trigger kind, status, deadline and the `--summary` the agent wrote to be shared; a row
without a summary stays local-only.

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
from datetime import datetime, timedelta, timezone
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
        {"id": "trigger_kind", "name": "Trigger kind", "type": "text"},
        {"id": "trigger_spec", "name": "Trigger spec", "type": "text"},
        {"id": "reminder_state", "name": "Reminder state", "type": "text"},
        {"id": "deadline", "name": "Deadline", "type": "text"},
        {"id": "commitment_id", "name": "Commitment id", "type": "text"},
        {"id": "host", "name": "Host", "type": "text"},
        {"id": "recovery", "name": "Recovery", "type": "text"},
    ],
    "views": [
        {"id": "board", "name": "Board", "layout": "board", "groupBy": "status",
         "hidden": ["commitment_id", "host", "recovery"],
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


def read(workspace: Path, path: Optional[Path] = None) -> List[dict]:
    path = path or store_path(workspace)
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
def _locked(workspace: Path, shared: bool = False):
    from file_lock import locked_file  # noqa: PLC0415
    path = store_path(workspace)
    if shared:
        path = path.with_name("commitments-room-claims.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".lock")):
        yield path


def mutate(workspace: Path, fn: Callable[[List[dict]], object], *, shared: bool = False):
    """Run `fn` on the records under the lock; whatever it leaves is published whole."""
    with _locked(workspace, shared) as path:
        records = read(workspace, path)
        out = fn(records)
        _write(path, records)
    return out


def mutate_shared(workspace: Path, fn):
    return mutate(workspace, fn, shared=True)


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

    def _add(records):
        ids = {r.get("id") for r in records}
        rec["id"] = f"cm-{secrets.token_hex(4)}"
        while rec["id"] in ids:
            rec["id"] = f"cm-{secrets.token_hex(4)}"
        records.append(rec)
        return dict(rec)
    return mutate(workspace, _add)


def set_summary(workspace: Path, cid: str, summary: str) -> dict:
    """Give a recorded row the one shareable line it lacks. StoreError for an unknown id."""
    text = _clean(summary, "summary")

    def _set(records):
        for r in records:
            if r.get("id") == cid:
                touch(r, summary=text)
                return dict(r)
        raise StoreError(f"no commitment {cid}")
    return mutate(workspace, _set)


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


def close_from_room(workspace: Path, cid: str, status: str) -> None:
    """Honor the terminal table row without filing it back to the room again."""
    def apply(records):
        for r in records:
            if r.get("id") == cid:
                if r.get("status") in OPEN:
                    touch(r, status=status, done_at=now_iso())
                r["synced_rev"] = r["rev"]
                return
    mutate(workspace, apply)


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


def escalation_due(rec: dict, now: datetime, grace_sec: float) -> bool:
    """Past its deadline, and `grace_sec` past the holder's reminder (the deadline when none was sent);
    never while a reminder send is still claimed and unsettled."""
    if rec.get("notified_at_claim"):
        return False
    try:
        deadline = _parse_iso(rec["deadline"], "deadline")
        start = _parse_iso(rec["notified_at"], "notified_at") if rec.get("notified_at") else deadline
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return deadline <= now and start + timedelta(seconds=grace_sec) <= now


def reminder_due(rec: dict, now: datetime, lead_sec: float) -> bool:
    """Open, never reminded, and within `lead_sec` of its deadline (or past it), fired or not."""
    if rec.get("status") not in OPEN or rec.get("notified_at") or not rec.get("deadline"):
        return False
    try:
        deadline = _parse_iso(rec["deadline"], "deadline")
    except (TypeError, ValueError, AttributeError):
        return False
    return deadline - timedelta(seconds=lead_sec) <= now


def lead_unreached(rec: dict) -> bool:
    """The lead notice surely did not go out, and no lead notice is sent or in flight."""
    return bool(rec.get("lead_unreached_at") and not rec.get("lead_notified_at")
                and not rec.get("lead_notified_at_claim"))


def lead_window_over(rec: dict, now: datetime, window_sec: float) -> bool:
    """The holder's lead was told at least `window_sec` ago."""
    try:
        at = _parse_iso(rec["lead_notified_at"], "lead_notified_at")
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return at + timedelta(seconds=window_sec) <= now


def escalation_unanswered(rec: dict, now: datetime, wait_sec: float) -> bool:
    """Escalated to its holder at least `wait_sec` ago and not yet raised to the owner again."""
    if rec.get("escalation_surfaced_at") or not rec.get("escalated_at"):
        return False
    try:
        at = _parse_iso(rec["escalated_at"], "escalated_at")
    except (TypeError, ValueError, AttributeError):
        return False
    return at + timedelta(seconds=wait_sec) <= now


# ---- the room mirror -------------------------------------------------------------------

def row_id(cid: str) -> str:
    return "c-" + cid


SHAREABLE = ("holder", "trigger_kind", "status", "deadline")


def cells(rec: dict, host: str) -> Optional[dict]:
    """The row's cells for the room: the shareable fields and the summary; None without a summary."""
    if not rec.get("summary"):
        return None
    out = {k: rec.get(k) for k in SHAREABLE}
    out.update({"name": rec["summary"], "commitment_id": rec.get("id"), "host": host})
    return out


def body(rec: dict) -> str:
    return f"# Commitment\n\n{rec.get('summary')}\n\nThe ask's own words stay with the agent that recorded it.\n"


def room_client(workspace: Path, adapter: Optional[Path] = None, *,
                room_override: Optional[str] = None) -> Tuple[object, str]:
    """(DbClient, room) through the installed pending-questions store, or (None, why not)."""
    from skill_roots import declared  # noqa: PLC0415
    found = declared("pending_questions_store", workspace, override=adapter)
    if found.script is None:
        return None, found.reason or "no pending-questions store installed"
    try:
        spec = importlib.util.spec_from_file_location("commitments_pq_adapter", found.script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if room_override:
            # Scope only this adapter call. Never reroute Pending Questions.
            store, room = mod.room_store(Path(workspace),
                                          environ={**os.environ, "PENDING_QUESTIONS_ROOM": room_override})
        else:
            store, room = mod.room_store(Path(workspace))
    except Exception as exc:  # noqa: BLE001 — the rows stay held
        return None, f"{type(exc).__name__}: {exc}"
    if store is None:
        return None, room
    return store.client, room


def _dirty(r: dict) -> bool:
    return int(r.get("rev") or 0) > int(r.get("synced_rev") or 0)


@contextmanager
def _sync_lock(workspace: Path):
    from file_lock import locked_file  # noqa: PLC0415
    path = store_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".sync.lock")):
        yield


def sync(workspace: Path, client, host: str, *, shared: bool = False) -> Tuple[List[str], List[str]]:
    """(filed ids, errors): one sync at a time per workspace (its own lock, so store writers wait
    only on the store lock). Each held record is re-read just before its room write, and marked
    synced only if its rev is still the one pushed; a record changed meanwhile stays held for the
    next pass. A record the room may not hold (`cells` None) is marked without being sent."""
    filed, errors = [], []
    with _sync_lock(workspace):
        for cid in [r["id"] for r in read(workspace) if _dirty(r)]:
            rec = next(r for r in read(workspace) if r.get("id") == cid)
            rid, rev = row_id(cid), int(rec.get("rev") or 0)
            row = cells(rec, host)
            try:
                if row is not None:
                    res = client.add_row(SCHEMA, rid, row, body(rec)) or {}
                    if not res.get("created"):
                        if shared:
                            other = (client.row(SCHEMA, rid) or {}).get("cells") or {}
                            if other.get("status") in ("done", "dropped"):
                                close_from_room(workspace, rec["id"], other["status"])
                                continue
                            # Shared room: a nonterminal local update must not touch the
                            # editors' Status (the adapter's guarded write checks only its replica).
                            proposed = dict(row)
                            if proposed["status"] in OPEN:
                                proposed["reminder_state"] = "Due" if proposed.pop("status") == "due" else ""
                            result = client.guarded(SCHEMA, rid, proposed, {"status": [other.get("status")]})
                            if not (result or {}).get("written"):
                                continue
                        else:
                            client.set_cells(SCHEMA, rid, row)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{cid}: {type(exc).__name__}: {exc}")
                continue

            def _mark(records, cid=cid, rev=rev):
                for r in records:
                    if r.get("id") == cid and int(r.get("rev") or 0) == rev:
                        r["synced_rev"] = rev
                        return True
                return False
            if mutate(workspace, _mark) and row is not None:
                filed.append(cid)
    return filed, errors
