#!/usr/bin/env python3
"""Which Claude account a config dir is signed in to, as a non-reversible digest and as a readable
identity (email and organisation), and the config dir the Sutando core runs under. Only non-secret
identity fields are read; tokens never are.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Optional


KEYCHAIN_SERVICE = "Claude Code-credentials"


def keychain_service(config_dir: Optional[str]) -> Optional[str]:
    """The Keychain service Claude Code keeps `config_dir`'s sign-in under (8 hex of the dir's SHA-256);
    None for no dir, whose sign-in is the unscoped KEYCHAIN_SERVICE."""
    dir_ = (config_dir or "").strip()
    if not dir_:
        return None
    return f"{KEYCHAIN_SERVICE}-{hashlib.sha256(dir_.encode()).hexdigest()[:8]}"


def oauth_account(config_dir: Optional[str]) -> Optional[dict]:
    """The `oauthAccount` object of the CLI's `.claude.json`, else None; tokens are not in it."""
    if not config_dir:
        return None
    try:
        acct = json.loads((Path(config_dir) / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return None
    return acct if isinstance(acct, dict) else None


def account_fingerprint(config_dir: Optional[str]) -> Optional[str]:
    """A non-reversible digest of the account the CLI is signed in to, else None."""
    return account_digest(oauth_account(config_dir))


def account_digest(acct: Optional[dict]) -> Optional[str]:
    """The digest of an `oauthAccount` object; only its non-secret identity fields are read."""
    if not isinstance(acct, dict):
        return None
    ident = [str(acct.get(k) or "") for k in ("accountUuid", "organizationUuid", "emailAddress")]
    if not any(ident):
        return None
    return hashlib.sha256("\0".join(ident).encode("utf-8")).hexdigest()[:16]


IDENTITY_FIELDS = (("email", "emailAddress"), ("organization", "organizationName"),
                   ("organization_type", "organizationType"), ("organization_role", "organizationRole"))
IDENTITY_KEYS = tuple(k for k, _ in IDENTITY_FIELDS) + ("label",)
IDENTITY_TEXT_MAX = 120
LABEL_SEPARATOR = " \u00b7 "
_UNPRINTABLE = re.compile(r"[\x00-\x20\x7f]+")


def _identity_text(value: object) -> str:
    """One line of display text: control characters and runs of spaces collapsed, capped."""
    if not isinstance(value, str):
        return ""
    return _UNPRINTABLE.sub(" ", value).strip(" ")[:IDENTITY_TEXT_MAX].strip(" ")


def account_identity(acct: Optional[dict]) -> Optional[dict]:
    """Who an `oauthAccount` object is, for a person to read: email, organisation, its type and
    role, and a `label` that tells two organisations under one email apart. None when it names neither."""
    if account_digest(acct) is None:
        return None
    out = {key: text for key, text in ((k, _identity_text(acct.get(src))) for k, src in IDENTITY_FIELDS) if text}
    org_id = _identity_text(acct.get("organizationUuid"))
    which = out.get("organization") or (f"org {org_id[:8]}" if org_id else "")
    label = LABEL_SEPARATOR.join(part for part in (out.get("email", ""), which) if part)
    if not label:
        return None
    out["label"] = label
    return out


def stored_identity(record: object) -> Optional[dict]:
    """The identity a quota record carries, reduced to its known text fields; None for a record
    written before identities were stamped, or one whose identity has no label."""
    raw = record.get("identity") if isinstance(record, dict) else None
    if not isinstance(raw, dict):
        return None
    out = {k: text for k, text in ((k, _identity_text(raw.get(k))) for k in IDENTITY_KEYS) if text}
    return out if out.get("label") else None


def identity_for(config_dir: Optional[str], key: Optional[str]) -> Optional[dict]:
    """The identity of the login in `config_dir`, only while that login is still the one `key` names."""
    acct = oauth_account(config_dir)
    return account_identity(acct) if key and account_digest(acct) == key else None


def account_key(config_dir: Optional[str]) -> str:
    """The account's fingerprint; without one, a digest of the config dir itself, so two
    unidentified logins never share a key. No config dir at all is `unscoped`, never the core."""
    fp = account_fingerprint(config_dir)
    if fp:
        return fp
    if not config_dir:
        return "unscoped"
    real = os.path.realpath(config_dir)
    return "dir-" + hashlib.sha256(real.encode("utf-8")).hexdigest()[:16]


def core_config_dir() -> Optional[str]:
    """The config dir the core launcher resolves for the core, whatever this process runs under."""
    try:
        from sutando_config import resolve_claude_sutando_config_dir
        return str(resolve_claude_sutando_config_dir())
    except Exception:  # noqa: BLE001 — unknown, never a guess
        return None


def is_identified(key: Optional[str]) -> bool:
    """A key from `account_key` that names a signed-in account (a fingerprint), not a directory."""
    return bool(key) and key != "unscoped" and not key.startswith("dir-")


def core_account() -> Optional[str]:
    """The fingerprint of the account the core's config dir is signed in to now, else None."""
    return account_fingerprint(core_config_dir())


def api_key_helper(config_dir: Optional[str]) -> Optional[str]:
    """The `apiKeyHelper` command `<config_dir>/settings.json` sets, else None. While one is set, Claude Code
    signs requests with the key it prints and leaves the folder's claude.ai sign-in unused."""
    if not config_dir:
        return None
    try:
        data = json.loads((Path(config_dir) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cmd = data.get("apiKeyHelper") if isinstance(data, dict) else None
    return cmd if isinstance(cmd, str) and cmd.strip() else None


def core_uses_api_key() -> bool:
    """Whether the core's config dir runs on an API key (no 5-hour or 7-day limit applies to it)."""
    return api_key_helper(core_config_dir()) is not None


def same_login(config_dir: Optional[str], other: Optional[str]) -> bool:
    """Both config dirs signed in to the same identified account; a shared directory alone is not."""
    mine = account_fingerprint(config_dir) if config_dir else None
    return mine is not None and other is not None and mine == account_fingerprint(other)
