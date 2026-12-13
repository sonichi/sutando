#!/usr/bin/env python3
"""Record the owner's deferred asks and keep them until each is done or dropped.

    commitments.py add --asked-by <id> --quote "<his exact words>" --holder <agent id> \
        --trigger <spec> --do "<action>" --from <task id> [--link <permalink>] [--deadline <ISO>]
    commitments.py list [--holder <agent id>] [--all]
    commitments.py due
    commitments.py done <id>
    commitments.py drop <id> --reason "<why>"

`add` prints the new id. `due` is the per-pass call of every loop: it evaluates each open
trigger (commitments_triggers), marks the fired rows due, messages each due row's holder once
in the commitments room, surfaces each overdue row (past its deadline, not done) to the owner
once through scripts/ask-owner.py, files held rows into the room database, and prints every due
row as `id<TAB>holder<TAB>action`. Exit 2 on bad input or an unreadable cache.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import commitments_store as store  # noqa: E402
import commitments_triggers as triggers  # noqa: E402


def _host() -> str:
    from util_paths import host_label  # noqa: PLC0415
    return host_label()


def _notify_holder(rec: dict, room: Optional[str]) -> bool:
    if not room:
        return False
    text = (f"Commitment {rec['id']} is due ({rec['trigger']}): {rec['action']}. "
            f"When done: python3 skills/commitments/scripts/commitments.py done {rec['id']}")
    rc, _ = triggers._run([sys.executable, str(REPO / "skills" / "agent-room-ops" / "room_ops.py"),
                           "mention", rec["holder"], text, room])
    return rc == 0


def _surface_owner(rec: dict) -> bool:
    question = f"Overdue commitment {rec['id']}: {rec['action']} (deadline {rec['deadline']}). Do it now, or drop it?"
    context = f'You asked: "{rec["quote"]}" {rec.get("link") or ""}; holder {rec["holder"]}, trigger {rec["trigger"]}'
    rc, _ = triggers._run([sys.executable, str(REPO / "scripts" / "ask-owner.py"), question,
                           "--context", context, "--unless-open"], timeout=120)
    return rc == 0


@dataclass
class Hooks:
    env: triggers.Env = field(default_factory=triggers.Env)
    room: Callable[[Path], tuple] = store.room_client
    notify_holder: Callable[[dict, Optional[str]], bool] = _notify_holder
    surface_owner: Callable[[dict], bool] = _surface_owner
    host: Callable[[], str] = _host


def _set(ws: Path, cid: str, when: Callable[[dict], bool], **changes) -> bool:
    def _apply(records):
        for r in records:
            if r.get("id") == cid and when(r):
                store.touch(r, **changes)
                return True
        return False
    return store.mutate(ws, _apply)


def due(ws: Path, hooks: Hooks) -> dict:
    """{"due": [records], "fired", "notified", "surfaced", "filed": [ids], "errors": [str]}."""
    out = {"fired": [], "notified": [], "surfaced": [], "filed": [], "errors": []}
    for rec in [r for r in store.read(ws) if r.get("status") == "open"]:
        try:
            hit = triggers.fired(triggers.parse(rec["trigger"]), rec["created_at"], hooks.env)
        except Exception as exc:  # noqa: BLE001 — one unreadable trigger leaves its row open
            out["errors"].append(f"{rec['id']}: trigger {rec['trigger']}: {type(exc).__name__}: {exc}")
            continue
        if hit and _set(ws, rec["id"], lambda r: r.get("status") == "open", status="due",
                        fired_at=store.now_iso()):
            out["fired"].append(rec["id"])
    client, room = None, None
    pending = [r for r in store.read(ws) if r.get("status") == "due" and not r.get("notified_at")]
    now = hooks.env.now()
    overdue = [r for r in store.read(ws) if store.overdue(r, now) and not r.get("surfaced_at")]
    if pending or any(int(r.get("rev") or 0) > int(r.get("synced_rev") or 0) for r in store.read(ws)):
        client, room = hooks.room(ws)
        if client is None:
            out["errors"].append(f"room: not reached ({room}); rows held locally")
            room = None
    for rec in pending:
        if hooks.notify_holder(rec, room) and _set(ws, rec["id"], lambda r: not r.get("notified_at"),
                                                    notified_at=store.now_iso()):
            out["notified"].append(rec["id"])
        elif rec["id"] not in out["notified"]:
            out["errors"].append(f"{rec['id']}: holder {rec['holder']} not reached; retried next pass")
    for rec in overdue:
        if hooks.surface_owner(rec) and _set(ws, rec["id"], lambda r: not r.get("surfaced_at"),
                                             surfaced_at=store.now_iso()):
            out["surfaced"].append(rec["id"])
        elif rec["id"] not in out["surfaced"]:
            out["errors"].append(f"{rec['id']}: overdue, owner not reached; retried next pass")
    if client is not None:
        out["filed"], errs = store.sync(ws, client, hooks.host())
        out["errors"] += errs
    out["due"] = [r for r in store.read(ws) if r.get("status") == "due"]
    return out


def _try_sync(ws: Path, hooks: Hooks) -> None:
    client, why = hooks.room(ws)
    if client is None:
        print(f"commitments: held locally, room not reached ({why}); `due` files it", file=sys.stderr)
        return
    _, errors = store.sync(ws, client, hooks.host())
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
                            action=a.do, from_task=getattr(a, "from"), link=a.link, deadline=a.deadline)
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
