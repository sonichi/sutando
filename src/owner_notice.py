#!/usr/bin/env python3
"""A notice for the owner alone goes to the owner's DM through the proactive outbox, or nowhere.

Speech in a room names that room and asks `owner_channel.py --channel <id>`. A notice for
the owner names no room and is never placed from recent activity. It is queued `[dm-only]`
under a name bound to this connection's agent and verified owner DM and destined to the one
bridge that can check them; that bridge sends it only after reading, right before the send,
that the room holds exactly that agent and its owner. It counts as sent only on an outbox
receipt for the room it was bound to. A send whose outcome is unknown is held, never queued
again; only a receipt that says nothing was delivered lets the next run queue it anew.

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

from outbox import dispatch_unsettled, list_items
from owner_room_access import owner_dm, owner_routing
from proactive_routing import PROACTIVE_OUTBOX_DIRNAME, owner_notice_filename
from result_markers import neutralize_markers
from result_publish import publish_text
from workspace_default import resolve_workspace, status_path, write_status

LEDGER = "owner-notices.json"
LEDGER_KEPT = 32
SENT, PENDING, HELD = "sent", "pending", "held"
# Park reasons that state the message never left; any other reason leaves the send in doubt.
NOT_DELIVERED_REASONS = ("permanent-refusal",)
NOT_DELIVERED_PREFIXES = ("withdrawn:",)


def verified_connection(workspace: Path) -> "tuple[str, str, str]":
    """(agent, owner, owner DM) of this connection's routing record, only when the room's members
    were checked against that owner; ("", "", "") otherwise."""
    routing = owner_routing(Path(workspace))
    agent, owner = (str(routing.get(k) or "").strip() for k in ("identity", "owner"))
    room = owner_dm(routing)
    return (agent, owner, room) if routing.get("private") is True and agent and owner and room else ("", "", "")


def _results(workspace: Path) -> Path:
    return Path(workspace) / "results"


def _read_ledger(workspace: Path) -> dict:
    try:
        d = json.loads(status_path(LEDGER, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}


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


def _never_left(receipt: dict) -> bool:
    """Whether a set-aside item states that nothing was delivered and no send is in doubt."""
    reason = str(receipt.get("reason") or "")
    return not dispatch_unsettled(receipt) and (
        reason in NOT_DELIVERED_REASONS or reason.startswith(NOT_DELIVERED_PREFIXES))


def _publish(workspace: Path, key: str, entry: dict, ledger: dict) -> None:
    """Write the entry's file under its own name; the ledger says so only once it is written."""
    path = _results(workspace) / f"{entry['name']}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    publish_text(path, f"[dm-only]\n{entry['text']}\n")
    entry["published"] = True
    _write_ledger(workspace, ledger)


def _queue(workspace: Path, key: str, message: str, ledger: dict) -> "tuple[str, str]":
    agent, owner, room = verified_connection(workspace)
    if not room:
        return HELD, "this connection has no verified owner and owner DM yet; nothing was queued"
    token = f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}-{time.time_ns()}"
    entry = {"name": owner_notice_filename(token, agent, owner, room)[:-len(".txt")], "room": room,
             "text": neutralize_markers(message).strip(), "published": False}
    ledger.pop(key, None)
    ledger[key] = entry
    # Recorded first, with its text: a run that dies before the file is written resumes this name.
    _write_ledger(workspace, ledger)
    _publish(workspace, key, entry, ledger)
    return PENDING, "queued for the owner DM"


def notify(workspace: Path, key: str, message: str) -> "tuple[str, str]":
    """(SENT | PENDING | HELD, why). Queues the notice once per key, bound to the connection
    and owner DM verified now. SENT only on a receipt for that room; then the key is forgotten,
    so a later episode sends anew. An outcome that is not known is HELD and never queued again."""
    workspace = Path(workspace)
    ledger = _read_ledger(workspace)
    entry = ledger.get(key)
    if entry is None:
        if not message.strip():
            return HELD, "no message to queue"
        return _queue(workspace, key, message, ledger)
    stem = str(entry.get("name") or "")
    receipt = _receipt(workspace, stem)
    if receipt is None:
        if any(_results(workspace).glob(f"{stem}.*")):
            if entry.get("published") is not True:
                entry["published"] = True
                _write_ledger(workspace, ledger)
            return PENDING, "queued for the owner DM, not delivered yet"
        if entry.get("published") is not True:
            _publish(workspace, key, entry, ledger)
            return PENDING, "queued for the owner DM (resumed under the same name)"
        return HELD, "it left the queue without a delivery receipt; held, not queued again and not counted as sent"
    if receipt.get("status") == "PARKED":
        if _never_left(receipt):
            ledger.pop(key, None)
            _write_ledger(workspace, ledger)
            return HELD, f"not delivered ({receipt.get('reason')}); the next run queues it again"
        return HELD, (f"its send has no known outcome ({receipt.get('reason') or 'no reason'}); held, not queued "
                      "again. Check the owner DM, then requeue or retire its outbox item")
    if receipt.get("destination") != entry.get("room"):
        return HELD, "its receipt does not name the owner DM it was queued for; not counted as sent"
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
