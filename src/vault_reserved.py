"""Which vault names Sutando's own services write, so a `vault set` typed in a chat may not take one.

A service that starts keeping a secret under a new name or prefix adds it here
(tests/vault-chat-create-only.test.py finds a new prefix that is missing).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# The gateway's own token under each of its names, then the per-server, per-agent and per-account families.
_RESERVED = re.compile(r"(?:GATEWAY|RELAY|REMOTE_TASK|AG2_REMOTE|AG2_CLOUD)_TOKEN"
                       r"|(?:AG2_(?:REMOTE_TOKEN|RELAY_TOKEN|RELAY_URL|PROVISION_CLAIM|CLOUD_TOKEN)|CLAUDE_CODE_OAUTH_TOKEN)_.*",
                       re.IGNORECASE | re.DOTALL)


def is_reserved(name: str) -> bool:
    """True for a name a service writes, in any letter case, or one the connections record points at."""
    return bool(_RESERVED.fullmatch(name)) or name in _recorded_refs()


def _recorded_refs() -> "set[str]":
    """Every `token_ref` in the connections record, read without its lock; none when it cannot be read."""
    try:
        from workspace_default import resolve_workspace
        data = json.loads((Path(resolve_workspace()) / "state" / "connections.json").read_text(encoding="utf-8"))
        return {row["token_ref"] for row in data["rows"] if isinstance(row.get("token_ref"), str)}
    except Exception:  # noqa: BLE001 - an unreadable record names nothing
        return set()
