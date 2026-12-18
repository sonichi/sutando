#!/usr/bin/env python3
"""Record the owner's deferred asks and keep them until each is done or dropped.

    commitments.py add --asked-by <id> --quote "<his exact words>" --holder <agent id> \
        --trigger <spec> --do "<action>" --from <task id> [--link <permalink>] [--deadline <ISO>] \
        [--summary "<shareable one-liner>"]
    commitments.py list [--holder <agent id>] [--all]
    commitments.py due
    commitments.py done <id>
    commitments.py drop <id> --reason "<why>"

`add` prints the new id. `due` is the per-pass call of every loop: it evaluates each open
trigger (commitments_triggers), marks the fired rows due, messages each due row's holder once
in the commitments room, surfaces each overdue row (past its deadline, not done) to the owner
once through scripts/ask-owner.py, only after its holder has had COMMITMENTS_OVERDUE_GRACE_MIN
since its reminder (since the deadline when no reminder went out), files held rows into the room database, and prints every due
row as `id<TAB>holder<TAB>action`, then the REMINDER line. It never performs an action: its only
sends are the holder mention and the owner notice. Exit 2 on bad input or an unreadable cache.

Each send is claimed first, under the cache lock: one pass wins the claim, and a claim left by a
pass that died mid-send is never sent again (the send may have happened); after LEASE_SEC it is
closed as uncertain and reported, while the row keeps printing as due every pass.
A room or a notice names a row only by its id and `--summary`, never by the ask's own words.
"""
from __future__ import annotations

import argparse
import json
import math
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import commitments_shared as shared  # noqa: E402
import commitments_store as store  # noqa: E402
import commitments_triggers as triggers  # noqa: E402


def _host() -> str:
    from util_paths import host_label  # noqa: PLC0415
    return host_label()


REMINDER = ("This skill only reminds. Before doing a due action, the holder checks whether it has already "
            "happened (the PR comment exists, the message was sent), does it once, and then runs "
            "`done <id>`; a due row may be shown again. A due row is a reminder, not permission to act: "
            "the usual approvals still apply. If an earlier attempt may have succeeded and there is no "
            "receipt, check the actual outcome before repeating the action.")
LEASE_SEC = 900
SENT, NOT_SENT, UNCERTAIN = "sent", "not_sent", "uncertain"
SELF = "self"  # the holder is this agent: nothing is posted, the row is only surfaced here
MANIFEST = HERE.parent / "manifest.json"
DEFAULT_GRACE_MIN = 60


def _grace_sec() -> float:
    import skill_config  # noqa: PLC0415
    raw = skill_config.config_value("COMMITMENTS_OVERDUE_GRACE_MIN", MANIFEST)
    try:
        minutes = float(raw)
    except ValueError:
        minutes = DEFAULT_GRACE_MIN
    if not math.isfinite(minutes) or minutes < 0:
        minutes = DEFAULT_GRACE_MIN
    return minutes * 60


def _span(sec: float) -> str:
    minutes = round(sec / 60)
    if minutes % 60 == 0 and minutes:
        hours = minutes // 60
        return "an hour" if hours == 1 else f"{hours} hours"
    return "a minute" if minutes == 1 else f"{minutes} minutes"


def _waited(rec: dict) -> str:
    holder = rec.get("holder") or "its holder"
    if rec.get("notified_at") and rec.get("notified_at_uncertain"):
        return f"still open {_span(_grace_sec())} after a reminder to {holder} that may not have reached them"
    if rec.get("notified_at"):
        return f"still open {_span(_grace_sec())} after {holder} was reminded"
    if rec.get("status") == "due":
        return f"still open; {holder} could not be reminded"
    return f"still open; its trigger has not fired, so {holder} was not reminded"


def describe(rec: dict) -> str:
    """What a room or a notice may say about the row: its summary, never the ask's own words."""
    return rec.get("summary") or "details are on the recording host (`commitments.py list --all`)"


def _self_mxid() -> str:
    try:
        from agent_display_name import agent_mxid  # noqa: PLC0415
        return agent_mxid()
    except Exception:  # noqa: BLE001 — unknown identity means mention as before
        return ""


def _notify_holder(rec: dict, room: Optional[str]) -> str:
    if rec["holder"] == _self_mxid():
        return SELF
    if not room:
        return NOT_SENT
    if rec.get("room_row"):
        text = (f"Commitments table row {rec['room_row']} is due. Check the row in this room; "
                "this reminder is not authorization to act. Close the row in the table when done.")
    else:
        text = (f"Commitment {rec['id']} is due: {describe(rec)}. "
                f"{REMINDER} Here: python3 skills/commitments/scripts/commitments.py done {rec['id']}")
    rc, out = triggers._run([sys.executable, str(REPO / "skills" / "agent-room-ops" / "room_ops.py"),
                             "mention", rec["holder"], text, room])
    try:
        res = json.loads(out)
    except ValueError:
        return UNCERTAIN
    return SENT if res.get("ok") or res.get("state") == "held" else (NOT_SENT if rc == 0 else UNCERTAIN)


def _surface_owner(rec: dict, room: Optional[str]) -> str:
    holder = rec.get("holder") or "its holder"
    if rec.get("room_row"):
        question = (f"Commitments table row {rec['room_row']} held by {holder} is past its deadline "
                    f"({rec['deadline']}) and {_waited(rec)}. Check it in the room: drop it, or keep waiting?")
    else:
        question = (f"Commitment {rec['id']} held by {holder} is past its deadline ({rec['deadline']}) "
                    f"and {_waited(rec)}: {describe(rec)}. Drop it, or keep waiting?")
    rc, out = triggers._run([sys.executable, str(REPO / "scripts" / "ask-owner.py"), question,
                             "--unless-open"], timeout=120)
    if rc == 127:
        return UNCERTAIN
    return SENT if rc == 0 else NOT_SENT


@dataclass
class Hooks:
    env: triggers.Env = field(default_factory=triggers.Env)
    room: Callable[[Path], tuple] = store.room_client
    notify_holder: Callable[[dict, Optional[str]], str] = _notify_holder
    surface_owner: Callable[[dict, Optional[str]], str] = _surface_owner
    host: Callable[[], str] = _host
    wall: Callable[[], float] = time.time
    grace: Callable[[], float] = _grace_sec
    shared: Callable[[], Optional[shared.Pilot]] = shared.configured
    pilot_room: Callable[[Path, str], tuple] = lambda ws, room: store.room_client(ws, room_override=room)


def _set(ws: Path, cid: str, when: Callable[[dict], bool], **changes) -> bool:
    def _apply(records):
        for r in records:
            if r.get("id") == cid and when(r):
                store.touch(r, **changes)
                return True
        return False
    return store.mutate(ws, _apply)


def _claim(ws: Path, cid: str, done: str, now: float, still: Callable[[dict], bool], mutate=store.mutate) -> Optional[str]:
    """A claim token when this pass may send `done`'s message and the row, as it stands under the
    lock, still `still` holds for; "stale" when an old claim was closed."""
    key, token = done + "_claim", secrets.token_hex(8)

    def _apply(records):
        for r in records:
            if r.get("id") != cid or r.get(done) or not still(r):
                continue
            held = r.get(key)
            if held and now - float(held.get("at") or 0) < LEASE_SEC:
                return None
            if held:
                store.touch(r, **{done: store.now_iso(), key: None, done + "_uncertain": True})
                return "stale"
            store.touch(r, **{key: {"id": token, "at": now}})
            return token
        return None
    return mutate(ws, _apply)


def _settle(ws: Path, cid: str, done: str, token: str, outcome: str, mutate=store.mutate) -> None:
    key = done + "_claim"

    def _apply(records):
        for r in records:
            if r.get("id") == cid and (r.get(key) or {}).get("id") == token:
                if outcome == SELF:
                    store.touch(r, **{done: store.now_iso(), key: None, done + "_local": True})
                elif outcome == SENT:
                    store.touch(r, **{done: store.now_iso(), key: None})
                elif outcome == NOT_SENT:
                    store.touch(r, **{key: None})
    mutate(ws, _apply)


def _send_once(ws: Path, rec: dict, done: str, send: Callable[[], str], hooks: Hooks, out: dict, ok: str,
               what: str, still: Callable[[dict], bool], mutate=store.mutate) -> None:
    token = _claim(ws, rec["id"], done, hooks.wall(), still, mutate)
    if token is None:
        return
    if token == "stale":
        out["errors"].append(f"{rec['id']}: an earlier {what} may or may not have gone out; not repeated")
        return
    outcome = send()
    _settle(ws, rec["id"], done, token, outcome, mutate)
    if outcome == SELF:
        out["self_due"].append(rec["id"])
    elif outcome == SENT:
        out[ok].append(rec["id"])
    else:
        out["errors"].append(f"{rec['id']}: {what} {outcome}"
                             + ("; retried next pass" if outcome == NOT_SENT else "; held, not repeated"))


def due(ws: Path, hooks: Hooks) -> dict:
    """{"due": [records], "fired", "notified", "surfaced", "filed": [ids], "errors": [str]}."""
    out = {"fired": [], "notified": [], "surfaced": [], "filed": [], "errors": [], "shared_due": [],
           "self_due": []}
    pilot = hooks.shared()
    client, room, pilot_client, rows = None, None, None, None
    local_shared = False
    if pilot:
        client, room = hooks.room(ws)
        local_shared = client is not None and room == pilot.room
        scan_here = bool(pilot.scanner and hooks.host() == pilot.scanner)
        if local_shared or scan_here:
            pilot_client, target = (client, room) if local_shared else hooks.pilot_room(ws, pilot.room)
            if pilot_client is not None and target == pilot.room:
                try:
                    rows = pilot_client.rows(store.SCHEMA)
                    if local_shared:
                        shared.reconcile_local(ws, rows)
                except Exception as exc:  # noqa: BLE001
                    rows = None
                    out["errors"].append(f"shared room read failed ({type(exc).__name__})")
            else:
                out["errors"].append("shared pilot is not routed to its configured room")

    def can_notice(rec):
        if not local_shared or not rec.get("summary"):
            return True
        if rows is None:
            return False
        try:
            return shared.local_open(client, ws, rec["id"])
        except Exception:  # noqa: BLE001 — no stale sends when room state is unknown
            out["errors"].append(f"{rec['id']}: could not recheck room status; no notice sent")
            return False

    for rec in [r for r in store.read(ws) if r.get("status") == "open"]:
        try:
            hit = triggers.fired(triggers.parse(rec["trigger"]), rec["created_at"], hooks.env)
        except Exception as exc:  # noqa: BLE001 — one unreadable trigger leaves its row open
            out["errors"].append(f"{rec['id']}: trigger {rec['trigger']}: {type(exc).__name__}: {exc}")
            continue
        if hit and _set(ws, rec["id"], lambda r: r.get("status") == "open", status="due",
                        fired_at=store.now_iso()):
            out["fired"].append(rec["id"])
    pending = [r for r in store.read(ws) if r.get("status") == "due" and not r.get("notified_at")]
    now, grace = hooks.env.now(), hooks.grace()

    def escalate(r):
        return store.overdue(r, now) and store.escalation_due(r, now, grace)
    if not pilot and (pending or any(int(r.get("rev") or 0) > int(r.get("synced_rev") or 0)
                                     for r in store.read(ws))):
        client, room = hooks.room(ws)
        if client is None:
            out["errors"].append(f"room: not reached ({room}); rows held locally")
            room = None
    for rec in pending:
        _send_once(ws, rec, "notified_at", lambda rec=rec: hooks.notify_holder(rec, room) if can_notice(rec) else NOT_SENT,
                   hooks, out,
                   "notified", f"message to holder {rec['holder']}", lambda r: r.get("status") == "due")
    reminded_now = set(out["notified"]) | set(out["self_due"])
    for rec in [r for r in store.read(ws) if escalate(r) and not r.get("surfaced_at") and r["id"] not in reminded_now]:
        _send_once(ws, rec, "surfaced_at", lambda rec=rec: hooks.surface_owner(rec, room) if can_notice(rec) else NOT_SENT,
                   hooks, out,
                   "surfaced", "overdue notice to the owner", escalate)
    if pilot and rows is not None and scan_here:
        def send(rec, marker, attempt, bucket, reason, still=lambda r: True):
            _send_once(ws, rec, marker, attempt, hooks, out, bucket, reason, still, store.mutate_shared)
        shared.scan(ws, pilot_client, pilot, rows, hooks, out, send, NOT_SENT)
    if client is not None and (not local_shared or rows is not None):
        out["filed"], errs = store.sync(ws, client, hooks.host(), shared=local_shared)
        out["errors"] += errs
    out["due"] = [r for r in store.read(ws) if r.get("status") == "due"]
    return out


def _try_sync(ws: Path, hooks: Hooks) -> None:
    client, why = hooks.room(ws)
    if client is None:
        print(f"commitments: held locally, room not reached ({why}); `due` files it", file=sys.stderr)
        return
    pilot = hooks.shared()
    _, errors = store.sync(ws, client, hooks.host(), shared=bool(pilot and why == pilot.room))
    for e in errors:
        print(f"commitments: held locally, {e}; `due` files it", file=sys.stderr)


def _line(r: dict) -> str:
    return "\t".join(str(r.get(k) or "") for k in ("id", "status", "holder", "trigger", "action"))


def main(argv: Optional[List[str]] = None, workspace: Optional[Path] = None,
         hooks: Optional[Hooks] = None) -> int:
    ap = argparse.ArgumentParser(prog="commitments.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    for flag in ("--asked-by", "--quote", "--holder", "--trigger", "--do", "--from"):
        p.add_argument(flag, required=True)
    p.add_argument("--link")
    p.add_argument("--deadline")
    p.add_argument("--summary", help="what the commitments room may read when the ask was made elsewhere")
    p = sub.add_parser("list")
    p.add_argument("--holder")
    p.add_argument("--all", action="store_true")
    sub.add_parser("due")
    p = sub.add_parser("done")
    p.add_argument("id")
    p = sub.add_parser("drop")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    hooks = hooks or Hooks()
    if workspace is None:
        from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
        workspace = resolve_workspace(migrate=False)
    ws = Path(workspace)
    try:
        if a.cmd == "add":
            rec = store.add(ws, asked_by=a.asked_by, quote=a.quote, holder=a.holder, trigger=a.trigger,
                            action=a.do, from_task=getattr(a, "from"), link=a.link, deadline=a.deadline,
                            summary=a.summary)
            print(rec["id"])
            _try_sync(ws, hooks)
        elif a.cmd == "list":
            for r in store.read(ws):
                if (a.all or r.get("status") in store.OPEN) and (not a.holder or r.get("holder") == a.holder):
                    print(_line(r))
        elif a.cmd == "due":
            out = due(ws, hooks)
            for r in out["due"]:
                print(f"{r['id']}\t{r['holder']}\t{r['action']}")
            for rid in out["shared_due"]:
                print(f"Shared commitment {rid} is due; see the room table.")
            for rid in out.get("self_due", ()):
                print(f"Commitment {rid} is due and held by this agent itself; no room mention was sent.")
            if out["due"]:
                print(REMINDER)
            for e in out["errors"]:
                print(f"commitments: {e}", file=sys.stderr)
        else:
            if not store.ID_RE.match(a.id):
                raise ValueError(f"not a commitment id: {a.id!r}")
            rec = store.close(ws, a.id, "done" if a.cmd == "done" else "dropped",
                              getattr(a, "reason", None))
            print(_line(rec))
            _try_sync(ws, hooks)
    except (ValueError, store.StoreError) as exc:
        print(f"commitments: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
