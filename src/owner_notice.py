#!/usr/bin/env python3
"""A notice for the owner alone goes to the owner's DM through the proactive outbox, or nowhere.

Speech in a room names that room and asks `owner_channel.py --channel <id>`. A notice for
the owner names no room and is never placed from recent activity: it is queued `[dm-only]`
under an owner-notice name, the gateway sends it only to the owner DM it reads at the send,
and it counts as sent only when the outbox receipt names the DM this connection's routing
record marks private.

CLI: `owner_notice.py --key <dedup key> --message <text> [--workspace <ws>]` prints
`sent|pending|held <key> <reason>`; exit 0 only on `sent`. Run it again with the same key
on a later pass; record the key as surfaced only after `sent`.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Optional

from outbox import list_items
from owner_room_access import owner_dm, owner_routing
from proactive_routing import PROACTIVE_OUTBOX_DIRNAME, owner_notice_filename
from result_markers import neutralize_markers
from result_publish import publish_text
from workspace_default import resolve_workspace, status_path, write_status

LEDGER = "owner-notices.json"
LEDGER_KEPT = 32
SENT, PENDING, HELD = "sent", "pending", "held"


def verified_owner_dm(workspace: Path) -> str:
    """The owner DM of this connection's routing record, only when its members were checked."""
    routing = owner_routing(Path(workspace))
    return owner_dm(routing) if routing.get("private") is True else ""


def _results(workspace: Path) -> Path:
    return Path(workspace) / "results"


def _read_ledger(workspace: Path) -> dict:
    try:
        d = json.loads(status_path(LEDGER, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, str)} if isinstance(d, dict) else {}


def _write_ledger(workspace: Path, ledger: dict) -> None:
    write_status(LEDGER, dict(list(ledger.items())[-LEDGER_KEPT:]), Path(workspace))


def _receipt(workspace: Path, stem: str) -> Optional[dict]:
    """The outbox item of the notice queued as `stem`: delivered first, else set aside, else None."""
    items = [r for r in list_items(_results(workspace) / PROACTIVE_OUTBOX_DIRNAME)
             if str(r.get("item_id") or "").rsplit("~", 1)[0] == stem]
    for status in ("DELIVERED", "PARKED"):
        found = next((r for r in items if r.get("status") == status), None)
        if found is not None:
            return found
    return None


def _queue(workspace: Path, key: str, message: str, ledger: dict) -> None:
    token = f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}-{time.time_ns()}"
    name = owner_notice_filename(token)
    path = _results(workspace) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger.pop(key, None)
    ledger[key] = name[:-len(".txt")]
    # Recorded first: a notice that is queued but unrecorded would be queued again.
    _write_ledger(workspace, ledger)
    publish_text(path, f"[dm-only]\n{neutralize_markers(message).strip()}\n")


def notify(workspace: Path, key: str, message: str) -> "tuple[str, str]":
    """(SENT | PENDING | HELD, why). Queues the notice once per key; SENT only on a receipt
    for the verified owner DM, and then the key is forgotten so a later episode sends anew."""
    workspace = Path(workspace)
    ledger = _read_ledger(workspace)
    stem = ledger.get(key)
    if stem is None:
        if not message.strip():
            return HELD, "no message to queue"
        _queue(workspace, key, message, ledger)
        return PENDING, "queued for the owner DM"
    receipt = _receipt(workspace, stem)
    if receipt is None:
        if any(_results(workspace).glob(f"{stem}.*")):
            return PENDING, "queued for the owner DM, not delivered yet"
        return HELD, "it left the queue without a delivery receipt; not counted as sent"
    if receipt.get("status") == "PARKED":
        ledger.pop(key, None)
        _write_ledger(workspace, ledger)
        return HELD, f"the outbox set it aside ({receipt.get('reason') or 'no reason'}); the next run queues it again"
    dm = verified_owner_dm(workspace)
    if not dm or receipt.get("destination") != dm:
        return HELD, "its receipt does not name an owner DM this connection has verified; not counted as sent"
    ledger.pop(key, None)
    _write_ledger(workspace, ledger)
    return SENT, "delivered to the owner DM"


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workspace", default="", help="default: the resolved workspace")
    ap.add_argument("--key", required=True, help="what this notice is deduplicated by")
    ap.add_argument("--message", default="", help="the notice text; needed the first time a key is seen")
    a = ap.parse_args(argv)
    workspace = Path(a.workspace) if a.workspace else resolve_workspace()
    state, why = notify(workspace, a.key, a.message)
    print(f"{state} {a.key} {why}")
    if state == HELD:
        print(f"owner_notice: {a.key} held: {why}", file=sys.stderr)
    return 0 if state == SENT else 3


if __name__ == "__main__":
    sys.exit(main())
