#!/usr/bin/env python3
"""Every owner-private message, card and notice that is held unsent, and why.

The gateway records each hold as it makes it (`state/owner-private-holds*.json`), and the
owner-notice ledger keeps its own. This reads both: the health check reports from it, and the
CLI lists them. A hold nothing has renewed within HOLD_EXPIRES_S is no longer being held and
is left out.

CLI: `owner_private_holds.py [--workspace <ws>]` prints one line per held item,
`<what>\t<held for>\t<reason>`, oldest first, then how many more the record had no room
for; exit 0 with none, 3 with any.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from workspace_default import resolve_workspace, status_path

HOLD_EXPIRES_S = 3600
CARD_PREFIX = "hitl:"
LEGACY_CARD_MARK = "no stored owner and room record"
OVERFLOW_KEY = "+overflow"


def omitted(workspace: Path, now: "float | None" = None) -> int:
    """How many items are held now beyond the ones `held` lists: those the gateway's bounded
    record keeps by name only, each counted once and only while something still renews it."""
    now = time.time() if now is None else now
    total = 0
    for path in sorted(status_path("x", Path(workspace)).parent.glob("owner-private-holds*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        over = record.get(OVERFLOW_KEY) if isinstance(record, dict) else None
        total += sum(1 for seen in (over.values() if isinstance(over, dict) else ())
                     if isinstance(seen, (int, float)) and now - seen <= HOLD_EXPIRES_S)
    return total


def held(workspace: Path, now: "float | None" = None) -> "list[tuple[str, int, str]]":
    """(what, seconds held, reason), oldest first. A card that predates its record is named as
    one: it stays held until the card is resolved."""
    import owner_notice  # noqa: PLC0415
    now = time.time() if now is None else now
    out = []
    for path in sorted(status_path("x", Path(workspace)).parent.glob("owner-private-holds*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for what, entry in (record.items() if isinstance(record, dict) else ()):
            if not isinstance(entry, dict) or now - float(entry.get("seen") or entry.get("since") or 0) > HOLD_EXPIRES_S:
                continue
            reason = str(entry.get("reason") or "")
            if str(what).startswith(CARD_PREFIX) and LEGACY_CARD_MARK in reason:
                reason = f"a card posted before owner records existed: held until it is resolved ({reason})"
            out.append((str(what), int(now - float(entry.get("since") or now)), reason))
    try:
        out += [(f"owner notice {key}", int(now - since), why)
                for key, why, since in owner_notice.held_entries(Path(workspace))]
    except owner_notice.LedgerUnreadable as exc:
        out.append(("the owner-notice ledger", 0, f"it cannot be read ({exc}); no notice is queued until it is repaired"))
    return sorted(out, key=lambda item: -item[1])


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workspace", default="", help="default: the resolved workspace")
    a = ap.parse_args(argv)
    workspace = Path(a.workspace) if a.workspace else resolve_workspace()
    items, more = held(workspace), omitted(workspace)
    for what, age, why in items:
        print(f"{what}\t{age // 3600}h{age % 3600 // 60:02d}m\t{why}")
    if more:
        print(f"and {more} more held now, not listed: the hold record keeps reasons for the newest only")
    if not items and not more:
        print("nothing is held")
    return 3 if items or more else 0


if __name__ == "__main__":
    sys.exit(main())
