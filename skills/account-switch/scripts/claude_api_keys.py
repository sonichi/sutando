#!/usr/bin/env python3
"""A self-run Claude core's Anthropic API keys: added from the owner's phone through a sealed card box, kept
in this computer's Keychain, and put in use with no restart.

Claude Code (checked on 2.1.333) signs requests with the key its `apiKeyHelper` setting prints whenever one
is set, and turns its claude.ai sign-in off meanwhile. It watches its folder's `settings.json`; a change
clears the helper's cached key, so sessions sharing the folder (the core and its workers) move on their next
request. "Use" on a key therefore writes HELPER (the key's id only) as `<folder>/settings.json`
`apiKeyHelper`; "Use" on a subscription account takes it out again, and the folder's claude.ai sign-in,
never touched while a key is in use, applies again. No other setting is changed.

Each key is a generic-password item, service SERVICE, account its id (16 hex of a hash of the key; it names
nothing). `<workspace>/state/claude-api-keys.json` (0600) keeps per id only the key's last four characters
and the owner's optional name. The key itself is written with `security -i` (command and hex secret on
stdin) and read only by `security find-generic-password -w`, run by Claude Code with its stdout a pipe to
Claude Code. It is never on an argv, in a file, a log, an output or a card. Stdlib only, apart from
`cryptography` for the sealed box.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [p for p in (str(_REPO / "src"), str(_REPO / "packages" / "ag2-sparrow"),
                            str(Path(__file__).resolve().parent)) if p not in sys.path]

import claude_signins as signins  # noqa: E402
from claude_account import api_key_helper  # noqa: E402

SERVICE = "Sutando saved Anthropic API key"
INDEX = ("state", "claude-api-keys.json")
ADDS = ("state", "claude-api-key-add")
PREFIX = "apikey-"
ID_RE = re.compile(r"[0-9a-f]{16}")
NONCE_RE = re.compile(r"[0-9a-f]{16}")
SETTINGS = "settings.json"
# What Claude Code runs (through a shell) for each request's key: the item's secret, printed to its pipe.
HELPER = "/usr/bin/security find-generic-password -s '" + SERVICE + "' -a %s -w"
HELPER_RE = re.compile(re.escape(HELPER).replace("%s", "([0-9a-f]{16})"))
KEY_INPUT = "key"
KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,300}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._'-]{0,31}")
# The box's whole value: the key, then optionally a space and a name for it.
VALUE_WORDS = r"sk-ant-[A-Za-z0-9_-]{20,300}(?: +[A-Za-z0-9][A-Za-z0-9 ._'-]{0,31})?"
ADD_TTL_S = 600.0

NOTHING = "Nothing changed in the core."
NO_SEAL = ("I can't encrypt a key on this computer (update Sutando), and I never take one unencrypted. "
           "Nothing changed.")
UNSEALED = ("That key didn't come encrypted for this box, so I dropped it unread and saved nothing. It may have "
            "travelled unencrypted: delete it in the Anthropic Console and make a new one, then tap Add API key… again.")
NO_VALUE = "This app didn't send the key encrypted, so I took nothing. Update the app and tap Add API key… again."
BAD = ("That isn't an Anthropic API key (it starts with sk-ant-), so I saved nothing. Tap Add API key… to try "
       "again.")
STALE = "That box is no longer open, so I took nothing. Tap Add API key… to start again."
CANCELLED = "Cancelled. No key was saved."
NOT_KEPT = "I couldn't save the key in this Mac's Keychain, so nothing was saved. Tap Add API key… to try again."
FOREIGN = ("The core's settings already name an API key helper I didn't set up, so I left them as they are. "
           "Remove apiKeyHelper from the core's Claude settings to switch here.")
UNREADABLE = "I can't read the core's Claude settings file, so I changed nothing."
# A write failed and the file could not be read back: whether the core switched is not known.
UNCONFIRMED = "I can't tell whether the core switched"
UNKNOWN_USE = ("I can't read the core's Claude settings file, so I can't tell whether that key is in use. "
               "I kept it.")
ADOPT = "Sessions use it from their next request, the workers that share the core's folder too; nothing restarts."
NO_LIMIT = "An API key has no 5-hour or 7-day limit; its use is billed to that key's account."


class Refused(Exception):
    """Nothing was changed; the message is the owner's one line."""


@dataclass(frozen=True)
class Kind:
    """One provider's keys: where they are kept, how a pasted value is read, and the owner's words for it.
    The sealed box, the index and the Keychain code below serve every kind; codex_api_keys.py is the other."""
    service: str
    index: tuple
    salt: bytes
    parse: Callable
    bad: str
    unsealed: str
    unknown_use: str


# ── the index (non-secret) ────────────────────────────────────────────────────────────────────────

def key_id(key: str, kind: Optional[Kind] = None) -> str:
    salt = kind.salt if kind else b"sutando-anthropic-api-key|"
    return hashlib.sha256(salt + key.encode("utf-8")).hexdigest()[:16]


def _index(ws: Path, kind: Optional[Kind] = None) -> dict:
    try:
        data = json.loads(ws.joinpath(*(kind or ANTHROPIC).index).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    keys = data.get("keys") if isinstance(data, dict) else None
    return {k: v for k, v in keys.items() if ID_RE.fullmatch(str(k)) and isinstance(v, dict)
            and re.fullmatch(r"[A-Za-z0-9_-]{4}", str(v.get("last4") or ""))} if isinstance(keys, dict) else {}


def _write_index(ws: Path, keys: dict, kind: Optional[Kind] = None) -> None:
    from local_record import write_whole
    write_whole(ws.joinpath(*(kind or ANTHROPIC).index), {"v": 1, "keys": keys})


def label_of(entry: dict) -> str:
    """"API key · <last 4>", then the owner's name for it when one was given; nothing else."""
    name = entry.get("name") if isinstance(entry.get("name"), str) and NAME_RE.fullmatch(entry["name"]) else ""
    return " · ".join(p for p in ("API key", entry["last4"], name) if p)


def saved(ws: Path, in_use: str = "", kind: Optional[Kind] = None) -> list:
    """[{key, label, current}] of the saved keys (key: PREFIX + id), by label; no Keychain read."""
    return sorted(({"key": PREFIX + k, "label": label_of(v), "current": k == in_use}
                   for k, v in _index(ws, kind).items()), key=lambda s: s["label"])


def entry(ws: Path, kid: str, kind: Optional[Kind] = None) -> Optional[dict]:
    """The saved key `kid`'s index entry, None when it is not saved."""
    return _index(ws, kind).get(kid)


# ── which key the core's folder is on ─────────────────────────────────────────────────────────────

def in_use(cdir: Optional[Path]) -> str:
    """The id of the saved key the folder's `apiKeyHelper` names, "" when it names none of ours."""
    m = HELPER_RE.fullmatch(api_key_helper(str(cdir)) or "") if cdir is not None else None
    return m.group(1) if m else ""


def foreign(cdir: Optional[Path]) -> bool:
    """An `apiKeyHelper` the folder's settings set that is not one of ours: never changed here."""
    cmd = api_key_helper(str(cdir)) if cdir is not None else None
    return cmd is not None and not HELPER_RE.fullmatch(cmd)


def _settings_path(cdir: Path) -> Path:
    return Path(os.path.realpath(cdir / SETTINGS))


def _read_settings(cdir: Path) -> dict:
    path = _settings_path(cdir)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _put_helper(cdir: Path, helper: Optional[str]) -> None:
    """`apiKeyHelper` set to `helper` (removed for None), the rest of settings.json kept; read back."""
    from result_publish import publish_text
    data = _read_settings(cdir)
    if helper is None:
        data.pop("apiKeyHelper", None)
    else:
        data["apiKeyHelper"] = helper
    path = _settings_path(cdir)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    publish_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=mode)
    if _read_settings(cdir).get("apiKeyHelper") != helper:
        raise OSError("settings did not read back")


def _held(kid: str, kind: Optional[Kind] = None) -> bool:
    """Whether the key's Keychain item is there; its attributes only, never its secret."""
    r = signins._security(["find-generic-password", "-s", (kind or ANTHROPIC).service, "-a", kid])
    if r.returncode == signins.NOT_FOUND:
        return False
    if r.returncode != 0:
        raise signins.KeychainError(f"security exited {r.returncode}")
    return True


def use(ws: Path, cdir: Path, kid: str) -> tuple:
    """(ok, words); ok None when the core is on that key already. Only settings.json's `apiKeyHelper` changes."""
    try:
        with signins._locked(ws):
            entry = _index(ws).get(kid)
            if entry is None:
                return False, "That key is no longer saved here. " + NOTHING
            label = label_of(entry)
            try:
                _read_settings(cdir)
            except (OSError, ValueError):
                return False, UNREADABLE
            if foreign(cdir):
                return False, FOREIGN
            if in_use(cdir) == kid:
                return None, f"Already using {label} — nothing to change."
            if not _held(kid):
                return False, f"Couldn't switch to {label}: its key is no longer in this Mac's Keychain. {NOTHING}"
            try:
                _put_helper(cdir, HELPER % kid)
            except (OSError, ValueError) as e:
                return _settled(cdir, kid, label, type(e).__name__)
    except (signins.KeychainError, OSError) as e:
        return False, f"Couldn't switch: {type(e).__name__}. {NOTHING}"
    return True, f"Switched to {label}. {ADOPT} {NO_LIMIT}"


def _settled(cdir: Path, kid: str, label: str, why: str) -> tuple:
    """(ok, words) after a settings write that failed, possibly after its rename, from a strict readback:
    switched, verified unchanged, or not known when the file cannot be read back."""
    now = active(cdir)
    if now == kid:
        return True, f"Switched to {label}. {ADOPT} {NO_LIMIT}"
    if now is None:
        return False, (f"{UNCONFIRMED} to {label}: the settings write failed ({why}) and the core's settings can't be "
                       "read back. Ask me for the account card to check.")
    return False, f"Couldn't switch to {label}: the core's settings could not be written ({why}). {NOTHING}"


def active(cdir: Optional[Path]) -> Optional[str]:
    """The id of our key the folder's settings name ("" for none), read strictly; None when that is unknown."""
    if cdir is None:
        return None
    try:
        helper = _read_settings(cdir).get("apiKeyHelper")
    except (OSError, ValueError):
        return None
    m = HELPER_RE.fullmatch(helper) if isinstance(helper, str) else None
    return m.group(1) if m else ""


def leave(cdir: Path) -> None:
    """Our `apiKeyHelper` taken out of the folder's settings, so its claude.ai sign-in applies again;
    OSError/ValueError when it could not be (then it may still be in use)."""
    if in_use(cdir):
        _put_helper(cdir, None)


def forget(ws: Path, cdir: Optional[Path], kid: str, kind: Optional[Kind] = None,
           now_on: Optional[Callable] = None) -> tuple:
    """(ok, words): the key's Keychain item and index entry removed; never the key in use. `now_on()` is the
    id of the key in use ("" none, None unknown); by default the one the Claude folder `cdir` names."""
    kind = kind or ANTHROPIC
    try:
        with signins._locked(ws):
            keys = _index(ws, kind)
            entry = keys.get(kid)
            if entry is None:
                return False, "That key is no longer saved here."
            now = now_on() if now_on is not None else active(cdir)
            if now is None:
                return False, kind.unknown_use
            if now == kid:
                return False, f"{label_of(entry)} is in use, so I kept it."
            signins._delete(kind.service, kid)
            keys.pop(kid)
            try:
                _write_index(ws, keys, kind)
            except OSError as e:
                return False, (f"I removed {label_of(entry)} from the Keychain, but couldn't update my list "
                               f"({type(e).__name__}), so the card may still show it. Tap Forget again to tidy it.")
    except (signins.KeychainError, OSError) as e:
        return False, f"Couldn't forget that key ({type(e).__name__}). It is still saved."
    return True, f"Forgot {label_of(entry)}. It is no longer saved on this computer; it still works until you revoke it."


# ── adding one through a sealed box ───────────────────────────────────────────────────────────────

def _adds(ws: Path) -> Path:
    return Path(os.path.realpath(ws.joinpath(*ADDS[:-1]))) / ADDS[-1]


def sweep(ws: Path, now: Optional[float] = None) -> int:
    """Remove each add whose box key is past its time (or broken); how many. Never raises."""
    base, gone = _adds(ws), 0
    cut = (time.time() if now is None else now) - ADD_TTL_S
    try:
        names = os.listdir(base)
    except OSError:
        return 0
    for name in names:
        d = base / name
        try:
            old = not NONCE_RE.fullmatch(name) or d.stat().st_mtime < cut
        except OSError:
            old = True
        if old:
            shutil.rmtree(d, ignore_errors=True)
            gone += 1
    return gone


def begin(ws: Path) -> dict:
    """{nonce, seal}: a box for one key, sealed to a key pair made for it alone (card_seal)."""
    from ag2_sparrow import card_seal
    sweep(ws)
    base = _adds(ws)
    nonce = secrets.token_hex(8)
    try:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(base, 0o700)
        (base / nonce).mkdir(mode=0o700)
        return {"nonce": nonce, "seal": card_seal.new_key(base / nonce / "seal")}
    except (ImportError, OSError, ValueError):
        shutil.rmtree(base / nonce, ignore_errors=True)
        raise Refused(NO_SEAL) from None


def end(ws: Path, nonce: str) -> bool:
    """The box `nonce` names closed (Cancel, a failed post); whether it was open."""
    d = _adds(ws) / nonce
    there = bool(NONCE_RE.fullmatch(nonce or "")) and d.is_dir()
    if there:
        shutil.rmtree(d, ignore_errors=True)
    return there


def parse(value: str, value_words: str = VALUE_WORDS, key_re=KEY_RE) -> Optional[tuple]:
    """(key, name) of the box's opened value, None when it is not a key (optionally then a name)."""
    if not re.fullmatch(value_words, value or ""):
        return None
    key, _, name = value.partition(" ")
    name = " ".join(name.split())
    if not key_re.fullmatch(key) or (name and (not NAME_RE.fullmatch(name) or "sk-" in name.lower())):
        return None
    return key, name


ANTHROPIC = Kind(service=SERVICE, index=INDEX, salt=b"sutando-anthropic-api-key|", parse=parse, bad=BAD,
                 unsealed=UNSEALED, unknown_use=UNKNOWN_USE)


def give(ws: Path, nonce: str, click: dict, card_id: str, kind: Optional[Kind] = None) -> dict:
    """{outcome, words[, key, label]} for "Save key" on box `nonce`. The typed value is taken once from the
    gateway's store for this very click and opened with this box's key; a value that is missing or not
    sealed is dropped unread. The box closes either way."""
    from ag2_sparrow import card_input, card_seal
    kind = kind or ANTHROPIC
    ref = click.get("input_ref")
    value = str(card_input.take(ws / "state", ref, click).get(KEY_INPUT) or "") if ref else ""
    d = _adds(ws) / nonce
    if not NONCE_RE.fullmatch(nonce or "") or not (d / "seal").exists():
        end(ws, nonce)
        return {"outcome": "stale", "words": STALE}
    try:
        if not value.strip():
            return {"outcome": "unsealed" if ref else "no_value", "words": kind.unsealed if ref else NO_VALUE}
        opened = card_seal.open_value(d / "seal", value.strip(), card_seal.binding(card_id, click.get("action", "")))
        if opened is None:
            return {"outcome": "unsealed", "words": kind.unsealed}
        got = kind.parse(opened.strip())
        if got is None:
            return {"outcome": "bad", "words": kind.bad}
        return dict(_save(ws, *got, kind=kind), outcome="added")
    except Refused as e:
        return {"outcome": "failed", "words": str(e)}
    finally:
        end(ws, nonce)


def _save(ws: Path, key: str, name: str, kind: Optional[Kind] = None) -> dict:
    """The key in the Keychain (read back), then its entry; a key saved before keeps its item, takes the name."""
    kind = kind or ANTHROPIC
    kid = key_id(key, kind)
    entry = {"last4": key[-4:], "at": int(time.time()), **({"name": name} if name else {})}
    try:
        with signins._locked(ws):
            keys = _index(ws, kind)
            again = kid in keys
            if signins._read(kind.service, kid) != key:
                signins._write(kind.service, kid, key)
            keys[kid] = dict(keys.get(kid) or {}, **entry)
            try:
                _write_index(ws, keys, kind)
            except OSError:
                if not again:
                    signins._delete(kind.service, kid)
                raise
    except (signins.KeychainError, OSError):
        raise Refused(NOT_KEPT) from None
    label = label_of(keys[kid])
    more = " It was saved already." if again else ""
    return {"key": PREFIX + kid, "label": label, "words": f"Saved {label}. It's not in use yet.{more}"}
