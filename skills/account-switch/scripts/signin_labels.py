#!/usr/bin/env python3
"""The name a person reads for a saved sign-in: the one rule every list, menu and sentence uses.

A saved sign-in's id is its store key (a Claude sign-in's is claude_account.account_digest: account,
organisation and email), never its name, so two sign-ins under one email are two ids. Its name is:

- the email alone, or "email · organisation" when the organisation is not the personal one Anthropic
  names after the email (`one`);
- "email · organisation" for every sign-in of an email that more than one saved sign-in has, the
  personal organisation included (`claude`);
- with " #1", " #2"… by id order when names are still alike (no organisation name, or the same one):
  an organisation's id is never shown (`unique`).

No two ids of one list share a name. A number tells sign-ins apart within one list as it is now: it follows
id order, so saving or removing one can change another's number. Number once over the whole list and show
that one map everywhere; numbering a part of the list gives the same sign-in another name.

A name is never parsed: a mark such as "(current)" is added by the view, and nothing is cut off a name,
since an organisation's own name may end in brackets. Stdlib and src/claude_account.py only; nothing here reads a store.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Mapping, Optional

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [] if str(_REPO / "src") in sys.path else [str(_REPO / "src")]

from claude_account import LABEL_SEPARATOR as SEP, account_identity  # noqa: E402

UNNAMED = "Claude account"
_NUMBER = re.compile(r" #\d+$")


def one(acct: Optional[dict], whole: bool = False) -> str:
    """A Claude sign-in's name by itself: "email · organisation", the personal organisation left out
    unless `whole`; UNNAMED when it names neither."""
    ident = account_identity(acct) or {}
    email, org = ident.get("email", ""), ident.get("organization", "")
    parts = [email, "" if org == f"{email}'s Organization" and not whole else org]
    return SEP.join(p for p in parts if p) or UNNAMED


def email_of(acct: Optional[dict]) -> str:
    return str((account_identity(acct) or {}).get("email") or "").lower()


def claude(accounts: Mapping[str, dict]) -> dict:
    """{id: name} of Claude sign-ins saved together ({id: oauthAccount}); no two ids share a name."""
    emails = [email_of(a) for a in accounts.values()]
    return unique({k: one(a, whole=emails.count(email_of(a)) > 1) for k, a in accounts.items()})


def unique(names: Mapping[str, str]) -> dict:
    """{id: name}, names that are alike numbered " #1", " #2"… by id order so each names one id."""
    groups: dict = {}
    for key in sorted(names):
        groups.setdefault(names[key], []).append(key)
    taken = {name for name, keys in groups.items() if len(keys) == 1}
    out = {}
    for name, keys in groups.items():
        n = 0
        for key in keys:
            if len(keys) == 1:
                out[key] = name
                continue
            n += 1
            while f"{name} #{n}" in taken:
                n += 1
            out[key] = f"{name} #{n}"
            taken.add(out[key])
    return out


def number_of(name: str) -> str:
    """The " #N" that ends `name` ("" without one): a cut keeps it whole, or two names would read alike."""
    found = _NUMBER.search(name)
    return found.group(0) if found else ""
