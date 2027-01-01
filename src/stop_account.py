#!/usr/bin/env python3
"""The id by which a stop names its account to a client (`stop_account`, `account_now`): an HMAC of the
account's local digest under a secret made on this host, so it says nothing of whose account it is."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Optional

import core_account_health
import runtime_models

KEY = "account-key"
HEX = 12


def label(workspace, runtime: str, digest: Optional[str]) -> str:
    """`sacc_` + 12 hex for the account `digest` names on `runtime`; "" when there is no digest or no secret."""
    if not digest:
        return ""
    try:
        secret = runtime_models.host_key(Path(workspace), KEY)
    except OSError:
        return ""
    said = "\n".join(("stop-account", runtime, digest)).encode()
    return "sacc_" + hmac.new(secret, said, hashlib.sha256).hexdigest()[:HEX]


def codex_login() -> str:
    """The login file of the Codex home in use (CODEX_HOME, else ~/.codex)."""
    home = os.environ.get("CODEX_HOME") or os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".codex")
    return os.path.join(home, "auth.json")


def codex_digest(login=None) -> str:
    """A local digest of the ChatGPT account a Codex login file names, by its account id and email, never its
    tokens; "" for an API key or a file that cannot be read."""
    login = login or codex_login()
    try:
        held = (json.loads(Path(login).read_text(encoding="utf-8")).get("tokens") or {}).get("account_id")
    except (OSError, ValueError, AttributeError):
        return ""
    ident = [held if isinstance(held, str) else "", core_account_health.codex_email(login)]
    return hashlib.sha256("\0".join(ident).encode()).hexdigest()[:16] if any(ident) else ""
