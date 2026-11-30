#!/usr/bin/env python3
"""A self-run Claude core's saved sign-ins, kept in this computer's Keychain, and the switch between them.

Claude Code keeps a config dir's sign-in in the Keychain item `Claude Code-credentials-<8 hex of
sha256(dir)>` (src/claude_account.keychain_service). While `<dir>/.credentials.json` is absent, every
running session re-reads that item within about 30 s and adopts a changed sign-in, so a switch here
needs no restart. Each saved sign-in (the item's `claudeAiOauth` object only) is a generic-password
item of its own, service SAVED_SERVICE, account its key: account_digest of the non-secret
`oauthAccount` identity (src/claude_account.py), 16 hex that name no account. The index
`<workspace>/state/claude-signins.json` (0600) holds per key the label ("email · organisation") and that
identity, never a token.

Secrets: the live item is read only by `_live_blob` (from `save_current` and `switch`), with
`security find-generic-password -w`, whose stdout is a pipe to this process. Writes go through
`security -i`, the command and the secret (hex, `-X`) on its stdin, never on any argv. A secret is never
written to a file, a log or an output; nothing here prints. `.credentials.json` is never read or touched.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO / "src") not in sys.path:
    sys.path.insert(0, str(_REPO / "src"))

from claude_account import account_digest, account_identity, keychain_service, oauth_account  # noqa: E402

SAVED_SERVICE = "Sutando saved Claude sign-in"
INDEX = ("state", "claude-signins.json")
LOCK = ("state", "claude-signins.lock")
CREDENTIALS_FILE = ".credentials.json"
KEY_RE = re.compile(r"[0-9a-f]{16}")
NOT_FOUND = 44  # security's exit code for errSecItemNotFound
TIMEOUT_S = 20
# `security -i` reads its stdin in 4096-byte lines; a longer line would run as two commands.
LINE_MAX = 4000
_SAFE_ATTR = re.compile(r"[^\"\\\n\r]{1,255}")
ADOPT = "Sessions move on their next request, within about a minute."
CREDENTIALS_BLOCK = ("This core's folder keeps its sign-in in a plain file, which stops its sessions from picking "
                     "up a switch, so I can't switch it here. Switch the account in Settings instead.")


class KeychainError(Exception):
    """`security` could not answer, or refused; the words name no secret."""


class Unwritable(KeychainError):
    """Refused before `security` was asked: nothing was written."""


# ── the Keychain, through the `security` command ──────────────────────────────────────────────────

def _security(args: list, stdin: Optional[str] = None, run=subprocess.run) -> subprocess.CompletedProcess:
    try:
        return run(["security", *args], input=stdin, capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise KeychainError(type(e).__name__) from None


def _read(service: str, account: str = "") -> Optional[str]:
    """The item's secret, None when there is no such item; KeychainError when it cannot be read."""
    r = _security(["find-generic-password", "-s", service, *(["-a", account] if account else []), "-w"])
    if r.returncode == NOT_FOUND:
        return None
    if r.returncode != 0:
        raise KeychainError(f"security exited {r.returncode}")
    return (r.stdout or "").rstrip("\n")


def _account_attr(service: str) -> str:
    """The item's account attribute (no secret read), so an update hits that item; the user's name when absent."""
    r = _security(["find-generic-password", "-s", service])
    m = re.search(r'"acct"<blob>="([^"]*)"', r.stdout or "") if r.returncode == 0 else None
    return m.group(1) if m else getpass.getuser()


def _write(service: str, account: str, secret: str) -> None:
    """Create or replace the item, then read it back; KeychainError unless it reads back as `secret`."""
    if not (_SAFE_ATTR.fullmatch(service) and _SAFE_ATTR.fullmatch(account)):
        raise Unwritable("an item name it cannot quote")
    line = f'add-generic-password -U -a "{account}" -s "{service}" -X {secret.encode("utf-8").hex()}\n'
    if len(line.encode("utf-8")) > LINE_MAX:
        raise Unwritable("too large to write safely")
    _security(["-i"], stdin=line)
    if _read(service, account) != secret:
        raise KeychainError("it did not read back")


def _delete(service: str, account: str) -> None:
    r = _security(["delete-generic-password", "-s", service, "-a", account])
    if r.returncode not in (0, NOT_FOUND):
        raise KeychainError(f"security exited {r.returncode}")


# ── the index (non-secret) ────────────────────────────────────────────────────────────────────────

def _index(ws: Path) -> dict:
    try:
        data = json.loads(ws.joinpath(*INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    accounts = data.get("accounts") if isinstance(data, dict) else None
    return {k: v for k, v in (accounts or {}).items()
            if KEY_RE.fullmatch(str(k)) and isinstance(v, dict) and isinstance(v.get("label"), str)
            and isinstance(v.get("account"), dict)} if isinstance(accounts, dict) else {}


def _write_index(ws: Path, accounts: dict) -> None:
    from local_record import write_whole
    write_whole(ws.joinpath(*INDEX), {"v": 1, "accounts": accounts})


def _locked(ws: Path):
    from file_lock import locked_file
    path = ws.joinpath(*LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    return locked_file(path, create_mode=0o600)


def label_of(acct: dict) -> str:
    """"email · organisation" as a person reads it; the email alone without an organisation name (never an id)."""
    ident = account_identity(acct) or {}
    parts = [ident.get("email", ""), ident.get("organization", "")]
    return " · ".join(p for p in parts if p) or "Claude account"


def _identity(acct: Optional[dict]) -> Optional[dict]:
    """The non-secret `oauthAccount` fields kept to put the identity back: scalars only."""
    if not isinstance(acct, dict):
        return None
    return {k: v for k, v in acct.items() if isinstance(k, str) and (v is None or isinstance(v, (str, int, float, bool)))}


def current_key(cdir: Optional[Path]) -> str:
    return account_digest(oauth_account(str(cdir))) or "" if cdir else ""


def saved(ws: Path, cdir: Optional[Path]) -> list:
    """[{key, label, current}] of the saved sign-ins, by label; no Keychain read."""
    mine = current_key(cdir)
    return sorted(({"key": k, "label": v["label"], "current": k == mine} for k, v in _index(ws).items()),
                  key=lambda s: s["label"])


def blocked(cdir: Path) -> bool:
    """A plain-text sign-in file in the folder: sessions read it, not the Keychain, so a switch would not move them."""
    return os.path.lexists(cdir / CREDENTIALS_FILE)


# ── save, switch, forget ──────────────────────────────────────────────────────────────────────────

def _usable(oauth: object) -> Optional[dict]:
    ok = isinstance(oauth, dict) and all(isinstance(oauth.get(k), str) and oauth.get(k)
                                         for k in ("accessToken", "refreshToken"))
    return oauth if ok else None


def _parsed(text: Optional[str]) -> object:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _oauth_of(blob: Optional[str]) -> Optional[dict]:
    data = _parsed(blob)
    return _usable(data.get("claudeAiOauth")) if isinstance(data, dict) else None


def _live_blob(cdir: Path) -> Optional[str]:
    """The folder's Claude Code Keychain item as it is; the one place it is read."""
    return _read(keychain_service(str(cdir)))


def _save(ws: Path, cdir: Path, blob: Optional[str]) -> Optional[str]:
    """Save the sign-in in `blob` under the folder's identity; its key, None when it is not one to save."""
    acct = _identity(oauth_account(str(cdir)))
    key = account_digest(acct)
    oauth = _oauth_of(blob)
    if not key or oauth is None:
        return None
    secret = json.dumps(oauth, separators=(",", ":"), sort_keys=True)
    if _read(SAVED_SERVICE, key) != secret:
        _write(SAVED_SERVICE, key, secret)
    accounts = _index(ws)
    accounts[key] = {"label": label_of(acct), "account": acct, "at": int(time.time())}
    _write_index(ws, accounts)
    return key


def save_current(ws: Path, cdir: Optional[Path]) -> Optional[str]:
    """Save the folder's current sign-in; its key, None when there is none to save or it could not be."""
    if cdir is None or blocked(cdir) or not current_key(cdir):
        return None
    try:
        with _locked(ws):
            return _save(ws, cdir, _live_blob(cdir))
    except (KeychainError, OSError):
        return None


def _put_identity(cdir: Path, acct: dict) -> None:
    """`oauthAccount` in the folder's `.claude.json`, the rest of it kept, replaced whole in one rename."""
    from local_record import write_text_whole
    path = Path(os.path.realpath(cdir / ".claude.json"))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("not an object")
    data["oauthAccount"] = acct
    write_text_whole(path, json.dumps(data, indent=2, ensure_ascii=False))


def switch(ws: Path, cdir: Path, key: str) -> tuple:
    """(ok, words). The current sign-in is saved first (a switch can always be undone); then the saved
    one goes into the folder's item, verified by reading back, and its identity into `.claude.json`."""
    try:
        with _locked(ws):
            return _switch(ws, cdir, key)
    except OSError as e:
        return False, f"Couldn't switch: {type(e).__name__}. Nothing changed."


def _switch(ws: Path, cdir: Path, key: str) -> tuple:
    entry = _index(ws).get(key)
    if entry is None:
        return False, "That account is no longer saved here. Nothing changed."
    label = entry["label"]
    if blocked(cdir):
        return False, CREDENTIALS_BLOCK
    service = keychain_service(str(cdir))
    try:
        want = _usable(_parsed(_read(SAVED_SERVICE, key)))
    except KeychainError:
        want = None
    if want is None:
        return False, f"Couldn't switch to {label}: its saved sign-in could not be read. Nothing changed."
    try:
        before = _live_blob(cdir)
        if before is not None and _save(ws, cdir, before) is None:
            return False, (f"Couldn't switch to {label}: the current sign-in is not one I can save to switch "
                           "back to, so I left it in place. Nothing changed.")
        base = _parsed(before) or {}
        account = _account_attr(service)
    except KeychainError as e:
        return False, f"Couldn't switch to {label}: the current sign-in could not be kept ({e}). Nothing changed."
    after = json.dumps({**base, "claudeAiOauth": want}, separators=(",", ":"))
    try:
        _write(service, account, after)
    except Unwritable as e:
        return False, f"Couldn't switch to {label}: the sign-in is {e}. Nothing changed."
    except KeychainError as e:
        return False, _undo(service, account, before, f"Couldn't switch to {label}: the sign-in could not be written ({e}).")
    try:
        _put_identity(cdir, entry["account"])
    except (OSError, ValueError) as e:
        return False, _undo(service, account, before, f"Couldn't switch to {label}: the folder's settings could not be "
                                                      f"updated ({type(e).__name__}).")
    try:
        _write_index(ws, {**_index(ws), key: dict(entry, at=int(time.time()))})
    except OSError:
        pass  # only the saved time is missed; the switch is made
    return True, f"Switched to {label}. {ADOPT}"


def _undo(service: str, account: str, before: Optional[str], words: str) -> str:
    try:
        if before is None:
            _delete(service, account)
        else:
            _write(service, account, before)
    except KeychainError:
        return words + " The previous sign-in could not be put back; ask me for the account card to check."
    return words + " Nothing changed."


def forget(ws: Path, cdir: Optional[Path], key: str) -> tuple:
    """(ok, words): the saved sign-in's item and index entry removed; never the account in use."""
    try:
        with _locked(ws):
            accounts = _index(ws)
            entry = accounts.get(key)
            if entry is None:
                return False, "That account is no longer saved here."
            if key == current_key(cdir):
                return False, f"{entry['label']} is the account in use, so I kept it."
            _delete(SAVED_SERVICE, key)
            accounts.pop(key)
            _write_index(ws, accounts)
    except (KeychainError, OSError) as e:
        return False, f"Couldn't forget that account ({type(e).__name__}). It is still saved."
    return True, f"Forgot {entry['label']}. It is no longer saved on this computer."
