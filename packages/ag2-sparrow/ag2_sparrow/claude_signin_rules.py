#!/usr/bin/env python3
"""The rules for what a Claude sign-in may show on a runtime profile: the account digest and its `acct_`
label, one line of identity text, the plan name, and the email and organisation.

One copy for every reader. The core (src/claude_account.py, src/runtime_profile.py,
src/quota_availability.py) imports it from here, and tools/sync_from_src.py ships it verbatim to the
ag2-sparrow package, whose claude-local reader (claude_local_profile.py) imports it there. So it is pure,
stdlib only, and imports no other src/ module. It reads only the non-secret identity fields of an
`oauthAccount` object; it opens no file.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

IDENTITY_TEXT_MAX = 120
EMAIL_MAX = 254
ORGANIZATION_MAX = 120
ORG_PLANS = {"claude_team": "Team", "claude_enterprise": "Enterprise"}

_UNPRINTABLE = re.compile(r"[\x00-\x20\x7f]+")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")
_PLAN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9+]*(?: [A-Za-z0-9+]+){0,3}$")
_ID_RUN = re.compile(r"[0-9A-Fa-f]{8,}|\d{5,}")
_DIGEST = re.compile(r"^[0-9a-f]{6,64}$")


def account_digest(acct: Optional[dict]) -> Optional[str]:
    """The digest of an `oauthAccount` object; only its non-secret identity fields are read."""
    if not isinstance(acct, dict):
        return None
    ident = [str(acct.get(k) or "") for k in ("accountUuid", "organizationUuid", "emailAddress")]
    if not any(ident):
        return None
    return hashlib.sha256("\0".join(ident).encode("utf-8")).hexdigest()[:16]


def account_label(digest: Any) -> Optional[str]:
    """The `acct_` label of an account digest, as the proxy stamps a reading's account; else None."""
    return f"acct_{digest[:6]}" if isinstance(digest, str) and _DIGEST.fullmatch(digest) else None


def identity_text(value: object) -> str:
    """One line of display text: control characters and runs of spaces collapsed, capped."""
    if not isinstance(value, str):
        return ""
    return _UNPRINTABLE.sub(" ", value).strip(" ")[:IDENTITY_TEXT_MAX].strip(" ")


def plan_name(acct: Optional[dict]) -> Optional[str]:
    """The plan a sign-in is on; a Team or Enterprise seat has no planDisplayName, only its org type."""
    if not isinstance(acct, dict):
        return None
    return acct.get("planDisplayName") or ORG_PLANS.get(acct.get("organizationType"))


def plan_label(value: Any) -> Optional[str]:
    """A plan name a client may show: a few plain words, no id-like run of digits or hex."""
    if isinstance(value, str) and len(value) <= 32 and _PLAN_NAME.fullmatch(value) and not _ID_RUN.search(value):
        return value
    return None


def limit_label(value: Any) -> Optional[str]:
    """A limit's name a client may show (a model's name included): one printable line, no address, no id-like run."""
    if isinstance(value, str) and 1 <= len(value) <= 32 and value == value.strip() and value.isprintable() \
            and "@" not in value and not _ID_RUN.search(value):
        return value
    return None


def plan(name: Any, digest: Any) -> Optional[dict]:
    """The profile's plan block, {"account", "name"}; no `account` without a label; None without a name."""
    label, account = plan_label(name), account_label(digest)
    if not label:
        return None
    return {"account": account, "name": label} if account else {"name": label}


def email(value: Any) -> Optional[str]:
    if isinstance(value, str) and len(value) <= EMAIL_MAX and value.isprintable() and _EMAIL.fullmatch(value):
        return value
    return None


def organization(value: Any) -> Optional[str]:
    if isinstance(value, str) and 1 <= len(value) <= ORGANIZATION_MAX and value == value.strip() \
            and value.isprintable():
        return value
    return None


def identity(email_value: Any, organization_value: Any) -> Optional[dict]:
    """The signed-in account's email and organisation, each dropped on its own when unusable;
    None when neither is left, so the block then carries no `identity`."""
    out = {k: v for k, v in (("email", email(email_value)), ("organization", organization(organization_value))) if v}
    return out or None


def signed_in(acct: Optional[dict]) -> Optional[dict]:
    """The profile `identity` of an `oauthAccount` object: its email and organisation as one-line text, then
    checked as `identity` checks them; None for an object that names no account."""
    if account_digest(acct) is None:
        return None
    return identity(identity_text(acct.get("emailAddress")), identity_text(acct.get("organizationName")))
