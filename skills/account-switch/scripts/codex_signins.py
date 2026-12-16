#!/usr/bin/env python3
"""A Codex core's saved ChatGPT sign-ins, kept in this computer's Keychain: the one store on every install.

Each saved sign-in is the whole `auth.json` Codex wrote, kept as generic-password items of service
SAVED_SERVICE. A Codex `auth.json` is larger than one `security -i` line can carry, so it is kept in parts:
account `<key>.<gen>.<n>` for each part (base64) of one write (`gen`, 8 hex, new per write). The index
`<workspace>/state/codex-signins.json` (0600) holds per key the label (the email), which write is current
(`gen`, `parts`), a domain-separated 16-hex fingerprint of the whole sign-in to tell a read whole, and the earlier keys
an account was known by (`aliases`); never a token. A new write is read back whole before the index points at
it, and only then is the previous write's parts removed, so a failed save never loses the copy it replaced.

The key is the desktop's rule (16 hex of sha256 of "<ChatGPT workspace id>|<person>"), so a key on an
earlier card still names the same account. The desktop app kept these sign-ins as files under its data
folder (`accounts/codex/<key>.json`, and `accounts/codex-external/<hash>/` for a self-run core);
`import_desktop` copies them in once, and the desktop then reads this store through the CLI below.

    python3 codex_signins.py --workspace WS list [--auth-file PATH]
    python3 codex_signins.py --workspace WS save-current --auth-file PATH
    python3 codex_signins.py --workspace WS forget KEY [--auth-file PATH]
    python3 codex_signins.py --workspace WS use KEY --codex-home DIR
    python3 codex_signins.py --workspace WS import-desktop DIR [DIR ...] [--retire]
    python3 codex_signins.py version

Every verb prints one JSON object and never a secret; no verb prints a saved sign-in: `use` reads it in this
process and writes it only to the given Codex home's `auth.json`.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets as _random
import sys
import time
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
sys.path[:0] = [p for p in (str(_REPO / "src"), str(_HERE)) if p not in sys.path]

import claude_signins as kc  # noqa: E402 - the Keychain through `security`, as the Claude store uses it
import desktop_source  # noqa: E402
import forgotten_signins  # noqa: E402
import signin_labels  # noqa: E402

API = 1
SAVED_SERVICE = "Sutando saved Codex sign-in"
INDEX = ("state", "codex-signins.json")
LOCK = ("state", "codex-signins.lock")
KEY_RE = re.compile(r"[0-9a-f]{16}")
GEN_RE = re.compile(r"[0-9a-f]{8}")
# Characters per part: its hex stays under claude_signins.LINE_MAX on one `security -i` line.
PART = 1800
PARTS_MAX = 64
MIGRATED_DIR = "migrated"


class NotSaved(Exception):
    """The sign-in could not be kept; the words name no secret."""


# ── the account a Codex auth.json is ───────────────────────────────────────────────────────────────

def _claims(jwt: str) -> dict:
    import codex_account
    return codex_account._claims(jwt)


def _id_claims(auth_text: str) -> tuple:
    """(tokens, id-token claims, OpenAI auth claims) of an `auth.json`; empty dicts when unreadable."""
    try:
        auth = json.loads(auth_text)
    except (TypeError, ValueError):
        return {}, {}, {}
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict):
        return {}, {}, {}
    raw = tokens.get("id_token")
    raw = raw.get("raw_jwt") if isinstance(raw, dict) else raw
    claims = _claims(raw) if isinstance(raw, str) else {}
    claims = claims if isinstance(claims, dict) else {}
    auth_claims = claims.get("https://api.openai.com/auth")
    return tokens, claims, auth_claims if isinstance(auth_claims, dict) else {}


def identity(auth_text: Optional[str]) -> Optional[tuple]:
    """(store key, label) of a ChatGPT sign-in in a Codex `auth.json`, the desktop's rule: the id is
    "<workspace>|<person>", the workspace Codex's `tokens.account_id` (else the token's account id
    claim) and the person its email (else `sub`), either alone when the other is missing; the label
    is the email. None for an API key or anything unreadable. No token is returned."""
    tokens, claims, auth_claims = _id_claims(auth_text) if auth_text else ({}, {}, {})
    if not tokens:
        return None
    workspace = next((v for v in (tokens.get("account_id"), auth_claims.get("chatgpt_account_id"))
                      if isinstance(v, str) and v), "")
    person = next((v for v in (claims.get("email"), claims.get("sub")) if isinstance(v, str) and v), "")
    # One ChatGPT workspace id is shared by everyone in it, so the person is part of the key.
    ident = f"{workspace}|{person}" if workspace and person else (workspace or person)
    if not ident:
        return None
    email = claims.get("email") if isinstance(claims.get("email"), str) else ""
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16], email or "ChatGPT account"


def legacy_key(auth_text: str) -> Optional[str]:
    """The key an earlier engine filed a sign-in under: the workspace id alone (else `sub`)."""
    tokens, claims, auth_claims = _id_claims(auth_text)
    ident = next((v for v in (tokens.get("account_id"), auth_claims.get("chatgpt_account_id"), claims.get("sub"))
                  if isinstance(v, str) and v), "")
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16] if ident else None


def _fp(auth_text: str) -> str:
    return hashlib.sha256(b"sutando-codex-signin|" + auth_text.encode("utf-8")).hexdigest()[:16]


# ── the index and the Keychain parts ──────────────────────────────────────────────────────────────

def _index(ws: Path) -> dict:
    try:
        data = json.loads(ws.joinpath(*INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, dict):
        return {}
    return {k: v for k, v in accounts.items()
            if KEY_RE.fullmatch(str(k)) and isinstance(v, dict) and isinstance(v.get("label"), str)
            and GEN_RE.fullmatch(str(v.get("gen") or "")) and isinstance(v.get("parts"), int)
            and 0 < v["parts"] <= PARTS_MAX and isinstance(v.get("fp"), str)}


def _write_index(ws: Path, accounts: dict) -> None:
    from local_record import write_whole
    write_whole(ws.joinpath(*INDEX), {"v": 1, "accounts": accounts})


def _locked(ws: Path):
    from file_lock import locked_file
    path = ws.joinpath(*LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    return locked_file(path, create_mode=0o600)


def _split(text: str) -> list:
    # Base64 first: a part ending in a newline would not read back (`security -w` ends its answer with one).
    data = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return [data[i:i + PART] for i in range(0, len(data), PART)] or [""]


def _part(key: str, gen: str, n: int) -> str:
    return f"{key}.{gen}.{n}"


def _read_parts(key: str, entry: dict) -> Optional[str]:
    """The saved sign-in of `entry`, None when a part is missing or the whole does not match its fingerprint."""
    parts = []
    for n in range(entry["parts"]):
        got = kc._read(SAVED_SERVICE, _part(key, entry["gen"], n))
        if got is None:
            return None
        parts.append(got)
    try:
        text = base64.b64decode("".join(parts), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return text if _fp(text) == entry["fp"] else None


def _drop_parts(key: str, gen: str, parts: int) -> None:
    for n in range(parts):
        try:
            kc._delete(SAVED_SERVICE, _part(key, gen, n))
        except kc.KeychainError:
            pass  # a leftover part names no account and holds no whole sign-in


def _put(ws: Path, accounts: dict, key: str, label: str, auth_text: str, aliases=()) -> None:
    """Write `auth_text` as `key`'s saved sign-in, the index pointed at it only once it reads back whole."""
    pieces = _split(auth_text)
    if len(pieces) > PARTS_MAX:
        raise NotSaved("the sign-in is too large to keep")
    gen = _random.token_hex(4)
    try:
        for n, piece in enumerate(pieces):
            kc._write(SAVED_SERVICE, _part(key, gen, n), piece)
    except kc.KeychainError as e:
        _drop_parts(key, gen, len(pieces))
        raise NotSaved(f"the Keychain refused it ({e})") from None
    old = accounts.get(key)
    kept = sorted({*(old.get("aliases") or [] if old else []), *aliases} - {key})
    accounts[key] = {"label": label, "gen": gen, "parts": len(pieces), "fp": _fp(auth_text),
                     "aliases": kept, "at": int(time.time())}
    try:
        _write_index(ws, accounts)
    except OSError as e:
        _drop_parts(key, gen, len(pieces))
        if old is not None:
            accounts[key] = old
        else:
            accounts.pop(key, None)
        raise NotSaved(f"the list of saved accounts could not be written ({type(e).__name__})") from None
    forgotten_signins.clear(forgotten_signins.path_of(ws, "codex"), key)
    if old is not None:
        _drop_parts(key, old["gen"], old["parts"])


# ── what the account card and the desktop use ────────────────────────────────────────────────────

def save_current(ws: Path, auth_text: Optional[str]) -> bool:
    """Save a ChatGPT sign-in when its copy is missing or different; True when it wrote. An API key or an
    unreadable file is not saved (False)."""
    ident = identity(auth_text) if auth_text else None
    if ident is None:
        return False
    key, label = ident
    with _locked(ws):
        accounts = _index(ws)
        entry = accounts.get(key)
        if entry is not None and entry["fp"] == _fp(auth_text) and _read_parts(key, entry) == auth_text:
            return False
        _put(ws, accounts, key, label, auth_text)
    return True


def names(accounts: dict) -> dict:
    """{key: name} of the saved sign-ins as a person reads them: the label kept, told apart when two are alike."""
    return signin_labels.unique({k: v["label"] for k, v in accounts.items()})


def saved(ws: Path, current_key: str = "") -> list:
    """[{key, label, current}] of the saved sign-ins, by label (no two alike); no Keychain read."""
    shown = names(_index(ws))
    return sorted(({"key": k, "label": v, "current": k == current_key} for k, v in shown.items()),
                  key=lambda s: s["label"])


def auth_of(ws: Path, key: str) -> Optional[str]:
    """The saved sign-in of `key` (read into this process only), None when it is not saved whole."""
    entry = _index(ws).get(key) if KEY_RE.fullmatch(key or "") else None
    if entry is None:
        return None
    try:
        return _read_parts(key, entry)
    except kc.KeychainError:
        return None


def known_alias(ws: Path, key: str) -> bool:
    """Whether `key` is an earlier key of a saved account (a card made before it was re-keyed)."""
    return any(key in (v.get("aliases") or []) for v in _index(ws).values())


def forget(ws: Path, key: str, current_key: str = "") -> tuple:
    """(ok, words): the saved sign-in's parts and index entry removed; never the account in use."""
    with _locked(ws):
        accounts = _index(ws)
        entry = accounts.get(key)
        if entry is None:
            return False, "That account is no longer saved here."
        name = names(accounts)[key]
        if key == current_key:
            return False, f"{name} is the account in use, so I kept it."
        accounts.pop(key)
        try:
            # Recorded before anything is removed, so a file the desktop app still keeps does not bring it back.
            forgotten_signins.add(forgotten_signins.path_of(ws, "codex"), key)
            _write_index(ws, accounts)
        except forgotten_signins.Unreadable:
            return False, forgotten_signins.not_removed(forgotten_signins.path_of(ws, "codex"))
        except OSError as e:
            return False, f"Couldn't forget that account ({type(e).__name__}). It is still saved."
        _drop_parts(key, entry["gen"], entry["parts"])
    return True, f"Forgot {name}. It is no longer saved on this computer."


def use_saved(ws: Path, key: str, home: Path, homes=None) -> tuple:
    """(ok, words): the saved sign-in `key` written as `home`'s `auth.json` (0600, whole), the sign-in there
    saved first. Refused, changing nothing, when that one cannot be saved to switch back to (an API key or an
    unreadable file), when another Codex home on this computer holds `key` (two copies of one login end each
    other at the next refresh), or when the write does not read back. Restarting Codex is the caller's."""
    from local_record import write_text_whole
    want = auth_of(ws, key)
    if want is None:
        return False, "That account is no longer saved here. Nothing changed."
    label = names(_index(ws)).get(key) or identity(want)[1]
    path = Path(home) / "auth.json"
    try:
        before = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        before = None
    except (OSError, UnicodeDecodeError) as e:
        return False, f"The current sign-in could not be read ({type(e).__name__}), so I left it in place. Nothing changed."
    if before is not None and identity(before) is None:
        return False, ("The current sign-in is not one I can save to switch back to, so I left it in place. "
                       "Nothing changed.")
    if before is not None and identity(before)[0] == key:
        return True, f"Already using {label}."
    if held_elsewhere(Path(home), key, homes):
        return False, (f"Another Codex on this computer is signed in with {label}, and two copies of one sign-in end "
                       "each other when either refreshes. Sign in to it there instead. Nothing changed.")
    try:
        if before is not None:
            save_current(ws, before)
            if auth_of(ws, identity(before)[0]) != before:
                return False, "The current sign-in could not be saved to switch back to. Nothing changed."
        write_text_whole(path, want)
    except (NotSaved, kc.KeychainError, OSError) as e:
        try:
            if before is None:
                path.unlink(missing_ok=True)
            else:
                write_text_whole(path, before)
        except OSError:
            return False, f"Couldn't switch to {label}, and the previous sign-in could not be put back."
        return False, f"Couldn't switch to {label} ({e if isinstance(e, NotSaved) else type(e).__name__}). Nothing changed."
    return True, f"Switched to {label}."


def local_codex_homes(user_home: Optional[Path] = None) -> list:
    """CODEX_HOME of every local Codex agent ag2-sparrow set up for this user (each `codex-local.conf`),
    as the desktop reads them (sparrow_local::recorded_codex_homes)."""
    root = (user_home or Path.home()) / ".config" / "ag2-sparrow"
    try:
        own = sorted(d / "codex-local.conf" for d in (root / "agents").iterdir())
    except OSError:
        own = []
    homes = []
    for conf in [root / "codex-local.conf", *own]:
        try:
            lines = conf.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        raw = next((line[len("CODEX_HOME="):] for line in lines if line.startswith("CODEX_HOME=")), "").strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
            raw = raw[1:-1]
        if raw and os.path.isabs(raw):
            homes.append(Path(raw))
    return homes


def held_elsewhere(core_home: Path, key: str, homes=None) -> bool:
    """Whether another Codex home here keeps a login of its own for account `key`. A ChatGPT login's refresh
    token is replaced on each refresh, so two homes holding one login end each other; a home whose
    `auth.json` links to the core's own file shares it and is not another holder."""
    own = os.path.realpath(core_home / "auth.json")
    for home in (local_codex_homes() if homes is None else homes):
        path = Path(home) / "auth.json"
        if os.path.realpath(path) == own:
            continue
        try:
            ident = identity((Path(home) / "auth.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            ident = None
        if ident and ident[0] == key:
            return True
    return False


# ── one-time move of the desktop app's copies ────────────────────────────────────────────────────

def _desktop_copy(data: object) -> bool:
    return isinstance(data, dict) and isinstance(data.get("auth"), str) and isinstance(data.get("label"), str)


def _desktop_files(store: Path) -> tuple:
    """([(path, file key, auth text, label)], left): the desktop's `<key>.json` files in `store`, by name, and
    an entry for each one (or the folder) that is there and cannot be used (desktop_source)."""
    out, left = [], []
    state, files = desktop_source.listing(store)
    if state not in (desktop_source.OK, desktop_source.ABSENT):
        left.append(desktop_source.left("file", store, state))
    for path in files:
        key = path.name[:-5] if path.name.endswith(".json") else ""
        if not KEY_RE.fullmatch(key):
            continue
        state, data = desktop_source.read_json(path, _desktop_copy)
        if state == desktop_source.OK:
            out.append((path, key, data["auth"], data["label"]))
        elif state != desktop_source.ABSENT:
            left.append(desktop_source.left("file", path, state))
    return out, left


def import_desktop(ws: Path, stores: list, retire: bool = False) -> dict:
    """{imported, duplicates, left, retired, forgotten}: every desktop copy in `stores` added to this store
    unless it already holds that sign-in, or the owner removed that account here (forgotten_signins: counted in
    `forgotten`, its file left where it is; while that list cannot be read nothing new is added). A copy is never dropped: an account this store already keeps under its key keeps
    its own copy (it is the one the core last saved). A copy that names no account (an API key) is left where
    it is and reported; so is a folder or file that is there and cannot be read or is not a saved copy, with
    `retry` and a `reason` (desktop_source), the readable ones still added. With `retire`, each file whose sign-in this store
    now holds, read back whole, is moved to `<store>/migrated/`; nothing else is moved."""
    imported, duplicates, left, done, forgotten = [], 0, [], [], 0
    with _locked(ws):
        accounts = _index(ws)
        removed = forgotten_signins.read(forgotten_signins.path_of(ws, "codex"))
        # The file under the account's own key first, so a copy filed under its earlier key adds only an alias.
        found = []
        for store in stores:
            files, unused = _desktop_files(Path(store))
            left.extend(unused)
            for path, file_key, auth, label in files:
                ident = identity(auth)
                if ident is None:
                    left.append({"file": path.name, "why": "it names no ChatGPT account", "retry": False})
                    continue
                if file_key not in (ident[0], legacy_key(auth)):
                    left.append({"file": path.name, "why": "its name is not that account's", "retry": False})
                    continue
                found.append((file_key != ident[0], path, file_key, auth, ident))
        for _, path, file_key, auth, (key, label) in sorted(found, key=lambda f: f[0]):
            alias = () if file_key == key else (file_key,)
            entry = accounts.get(key)
            if entry is None and removed is None:
                left.append({"file": path.name, "why": forgotten_signins.unread(forgotten_signins.path_of(ws, "codex")), "retry": True})
                continue
            if entry is None and key in removed:
                forgotten += 1
                continue
            try:
                if entry is None:
                    _put(ws, accounts, key, label, auth, alias)
                    imported.append(key)
                else:
                    duplicates += 1
                    if alias and file_key not in (entry.get("aliases") or []):
                        accounts[key] = dict(entry, aliases=sorted({*(entry.get("aliases") or []), file_key}))
                        _write_index(ws, accounts)
            except (NotSaved, OSError) as e:
                left.append({"file": path.name, "why": str(e) if isinstance(e, NotSaved) else type(e).__name__, "retry": True})
                continue
            if retire and auth_of(ws, key) is not None:
                done.append(path)
    for path in done:
        try:
            dest = path.parent / MIGRATED_DIR
            dest.mkdir(mode=0o700, exist_ok=True)
            os.replace(path, dest / path.name)
        except OSError:
            pass  # still read next time, as a duplicate
    shown = names(_index(ws))
    imported = [shown[k] for k in imported if k in shown]
    return {"imported": imported, "duplicates": duplicates, "left": left, "retired": len(done), "forgotten": forgotten}


# ── the CLI the desktop app calls ────────────────────────────────────────────────────────────────

def _auth_file(path: Optional[str]) -> Optional[str]:
    try:
        return Path(path).read_text(encoding="utf-8") if path else None
    except (OSError, UnicodeDecodeError):
        return None


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--workspace")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version")
    ls = sub.add_parser("list")
    ls.add_argument("--auth-file")
    sc = sub.add_parser("save-current")
    sc.add_argument("--auth-file", required=True)
    fg = sub.add_parser("forget")
    fg.add_argument("key")
    fg.add_argument("--auth-file")
    us = sub.add_parser("use")
    us.add_argument("key")
    us.add_argument("--codex-home", required=True)
    im = sub.add_parser("import-desktop")
    im.add_argument("dirs", nargs="+")
    im.add_argument("--retire", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "version":
        return _out({"ok": True, "api": API, "store": "codex"})
    if not args.workspace:
        return _out({"ok": False, "why": "--workspace is required"}, 2)
    ws = Path(args.workspace)
    try:
        if args.cmd == "list":
            ident = identity(_auth_file(args.auth_file))
            return _out({"ok": True, "saved": saved(ws, ident[0] if ident else "")})
        if args.cmd == "save-current":
            return _out({"ok": True, "saved": save_current(ws, _auth_file(args.auth_file))})
        if args.cmd == "forget":
            ident = identity(_auth_file(args.auth_file))
            ok, words = forget(ws, args.key, ident[0] if ident else "")
            return _out({"ok": ok, "say": words}, 0 if ok else 1)
        if args.cmd == "use":
            ok, words = use_saved(ws, args.key, Path(args.codex_home))
            return _out({"ok": ok, "say": words}, 0 if ok else 1)
        return _out({"ok": True, **import_desktop(ws, [Path(d) for d in args.dirs], retire=args.retire)})
    except (NotSaved, kc.KeychainError, OSError) as e:
        return _out({"ok": False, "why": str(e) if not isinstance(e, OSError) else type(e).__name__}, 1)


def _out(obj: dict, rc: int = 0) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
