"""Read-only trigger evaluation for a single opted-in Commitments room.

Only the designated core workspace sends room-row reminders. The local cache
deduplicates its overlapping passes, not arbitrary independent installations.
The room adapter only guards its replica, so the scanner never writes Status:
a stale reminder write cannot undo someone else's Done or Dropped.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

MANIFEST = Path(__file__).resolve().parents[1] / "manifest.json"

import commitments_store as store
import commitments_triggers as triggers


@dataclass(frozen=True)
class Pilot:
    room: str
    scanner: str
    holders: frozenset
    repos: frozenset


def _value(key: str) -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))  # lint-workspace-resolution: allow-repo-root
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, MANIFEST)


def configured() -> Optional[Pilot]:
    """Off when the room is empty or any holder id is malformed."""
    room = _value("COMMITMENTS_SHARED_ROOM")
    if not room:
        return None
    holders = _value("COMMITMENTS_SHARED_HOLDERS").split()
    if any(not _MXID.fullmatch(h) for h in holders):
        print("commitments: COMMITMENTS_SHARED_HOLDERS has a malformed id; shared pilot off", file=sys.stderr)
        return None
    return Pilot(room, _value("COMMITMENTS_SHARED_SCANNER_HOST"), frozenset(holders),
                 frozenset(_value("COMMITMENTS_SHARED_PUBLIC_REPOS").lower().split()))


_ROW = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.~-]{0,159}$")
_MXID = re.compile(r"^@[A-Za-z0-9_=./+-]+:[A-Za-z0-9.-]+(?::[0-9]+)?$")
_TERMINAL = ("done", "dropped")
_FIELDS = ("status", "holder", "trigger_kind", "trigger_spec", "deadline", "host", "commitment_id")


def reconcile_local(ws, rows) -> None:
    """Match only a locally mirrored row's id; do not import arbitrary local tasks."""
    known = {store.row_id(r["id"]): r["id"] for r in store.read(ws) if r.get("summary")}
    for row in rows:
        rid, cells = row.get("id"), row.get("cells") or {}
        if rid in known and cells.get("commitment_id") == known[rid] and cells.get("status") in _TERMINAL:
            store.close_from_room(ws, known[rid], cells["status"])


def local_open(client, ws, cid) -> bool:
    row = client.row(store.SCHEMA, store.row_id(cid))
    cells = (row or {}).get("cells") or {}
    if cells.get("commitment_id") == cid and cells.get("status") in _TERMINAL:
        store.close_from_room(ws, cid, cells["status"])
        return False
    return True


def _parse(pilot: Pilot, row: dict):
    cells = row.get("cells") or {}
    holder, text = cells.get("holder"), cells.get("trigger_spec")
    if not isinstance(holder, str) or not _MXID.fullmatch(holder) or holder not in pilot.holders:
        raise ValueError("holder is not enabled for this pilot")
    if not isinstance(text, str) or len(text) > 512:
        raise ValueError("missing or invalid trigger spec")
    spec = triggers.parse(text)
    if spec.kind != cells.get("trigger_kind") or spec.kind not in ("pr", "time", "reply"):
        raise ValueError("trigger kind does not match or is not allowed")
    if spec.kind == "reply" and spec.parts[0] != pilot.room:
        raise ValueError("reply trigger must use this room")
    if spec.kind == "pr" and "/".join(spec.parts[:2]).lower() not in pilot.repos:
        raise ValueError("PR repo is not in the public pilot list")
    created = triggers._ts(row.get("created"))
    if spec.kind == "reply" and created is None:
        raise ValueError("reply trigger has no trusted room creation timestamp")
    deadline = cells.get("deadline")
    if deadline:
        if not isinstance(deadline, str):
            raise ValueError("invalid deadline")
        deadline = store._parse_iso(deadline, "deadline")
    return holder, spec, created, deadline


def _record(ws, ident: str) -> dict:
    def add(records):
        for entry in records:
            if entry.get("id") == ident:
                return dict(entry)
        fresh = {"id": ident, "rev": 1}
        records.append(fresh)
        return dict(fresh)
    return store.mutate_shared(ws, add)


def _rec(pilot: Pilot, rid: str, holder: str, deadline, cells: dict, status: str) -> dict:
    """The notice record for a room row; its summary is the row's own room-visible Action."""
    name = cells.get("name")
    return {"id": f"{pilot.room}/{rid}", "room_row": rid, "holder": holder, "status": status,
            "deadline": deadline.isoformat() if isinstance(deadline, datetime) else None,
            "summary": name if isinstance(name, str) else None}


def open_row(ws, client, pilot: Pilot, rid: str) -> dict:
    """The notice record for an open, in-scope room row (with its claim record); ValueError otherwise."""
    row = client.row(store.SCHEMA, rid) if isinstance(rid, str) and _ROW.fullmatch(rid) else None
    cells = (row or {}).get("cells") or {}
    if cells.get("status") != "open" or cells.get("host") or cells.get("commitment_id"):
        raise ValueError(f"shared row {rid} is not an open room-only row")
    holder, _spec, _created, deadline = _parse(pilot, row)
    rec = _rec(pilot, rid, holder, deadline, cells, "open")
    _record(ws, rec["id"])
    return rec


def claim_record(ws, ident: str) -> dict:
    """The local claim record of a room row (created empty when new)."""
    return _record(ws, ident)


def _fresh(client, row: dict) -> bool:
    cells = row.get("cells") or {}
    live = client.row(store.SCHEMA, row["id"]) or {}
    current = live.get("cells") or {}
    return (live.get("created") == row.get("created")
            and all(current.get(k) == cells.get(k) for k in _FIELDS))


def _mark_due(client, row: dict) -> bool:
    cells = row.get("cells") or {}
    if cells.get("reminder_state") == "Due":
        return True
    res = client.guarded(store.SCHEMA, row["id"], {"reminder_state": "Due"},
                         {k: [cells.get(k)] for k in _FIELDS}) or {}
    return bool(res.get("written"))


def scan(ws, client, pilot: Pilot, rows, hooks, out: dict, send, not_sent: str) -> None:
    """Evaluate eligible rows; claim, recheck and notify without executing the ask."""
    for row in rows:
        rid, fields = row.get("id"), row.get("cells") or {}
        if (not isinstance(rid, str) or not _ROW.fullmatch(rid)
                or fields.get("status") != "open" or fields.get("host") or fields.get("commitment_id")):
            continue
        try:
            holder, spec, created, deadline = _parse(pilot, row)
            hit = triggers.fired(spec, created.isoformat() if created else "", hooks.env)
        except (ValueError, OSError, OverflowError, RuntimeError, TypeError) as exc:
            # No raw cell text or backend exception can become part of tool output.
            out["errors"].append(f"shared row {rid}: trigger skipped ({type(exc).__name__})")
            continue
        now = hooks.env.now()
        overdue = deadline is not None and deadline <= now
        early = deadline is not None and deadline - timedelta(seconds=hooks.reminder_lead()) <= now
        if not (hit or early):
            continue
        rec = _rec(pilot, rid, holder, deadline, fields, "due" if hit else "open")
        marker = _record(ws, rec["id"])

        def notify():
            if _fresh(client, row) and _mark_due(client, row) and _fresh(client, row):
                return hooks.notify_holder(rec, pilot.room)
            return not_sent

        def remind():
            return hooks.notify_holder(rec, pilot.room) if _fresh(client, row) else not_sent

        def surface():
            if _fresh(client, row):
                return hooks.surface_owner(rec, pilot.room)
            return not_sent

        # A thrown send is uncertain: _send_once deliberately leaves its claim.
        try:
            if hit:
                out["shared_due"].append(rid)
                send(rec, "notified_at", notify, "notified", "shared holder reminder")
                if marker.get("notified_at") and _fresh(client, row):
                    _mark_due(client, row)
            elif early:
                send(rec, "notified_at", remind, "notified", "shared early holder reminder")
            wait = hooks.escalation_wait()

            def unanswered(m):
                return store.escalation_unanswered(m, now, wait)
            if unanswered(marker):
                rec.update(escalated_at=marker["escalated_at"], escalated_to=marker.get("escalated_to"),
                           escalated_at_uncertain=marker.get("escalated_at_uncertain"),
                           lead=hooks.lead_agent())
                send(rec, "escalation_surfaced_at", surface, "surfaced", "shared escalation notice", unanswered)
            elif overdue and rec["id"] not in out["notified"] + out["self_due"]:
                grace = hooks.grace()

                def ready(marker, rec=rec):
                    calm = not marker.get("escalated_at") and not marker.get("escalated_at_claim")
                    return calm and store.escalation_due({**rec, "notified_at": marker.get("notified_at"),
                                                          "notified_at_claim": marker.get("notified_at_claim")},
                                                         now, grace)
                lead, window = hooks.lead_agent(), hooks.lead_window()
                via_lead = bool(lead and lead != holder)

                def owner_ready(m):
                    return ready(m) and (not via_lead or store.lead_window_over(m, now, window))

                def tell_lead():
                    return hooks.notify_lead(rec, pilot.room, lead) if _fresh(client, row) else not_sent
                marker = _record(ws, rec["id"])
                if ready(marker) and not marker.get("escalated_at"):
                    rec.update(notified_at=marker.get("notified_at"),
                               notified_at_uncertain=marker.get("notified_at_uncertain"))
                    if via_lead and not marker.get("lead_notified_at"):
                        # Releasing a refused lead claim stamps lead_unreached_at under the same lock,
                        # so a row is either retried with the lead or handed to the owner, never both.
                        send(rec, "lead_notified_at", tell_lead, "lead_notified", "shared overdue report to the lead",
                             lambda m: ready(m) and not m.get("lead_unreached_at") and not m.get("surfaced_at"),
                             self_bucket="lead_self", refused={"lead_unreached_at": store.now_iso()})
                        rec.update(lead=lead, lead_unreached=True)
                        send(rec, "surfaced_at", surface, "surfaced", "shared overdue reminder",
                             lambda m: ready(m) and not m.get("escalated_at") and store.lead_unreached(m))
                    elif owner_ready(marker):
                        rec.update(lead=lead, lead_notified_at=marker.get("lead_notified_at"),
                                   lead_notified_at_uncertain=marker.get("lead_notified_at_uncertain"))
                        send(rec, "surfaced_at", surface, "surfaced", "shared overdue reminder", owner_ready)
        except Exception as exc:  # noqa: BLE001 — a call may have sent before failing
            out["errors"].append(f"shared row {rid}: notice held ({type(exc).__name__})")
