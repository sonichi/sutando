#!/usr/bin/env python3
"""A card in the owner's DM that says which account the core is signed in to and switches it.

    python3 account_card.py [--workspace WS] post [--room ROOM | --owner-dm] [--reply-to EVENT] [--print]
                                              [--signed-out] [--lead TEXT]
    python3 account_card.py [--workspace WS] reply --task-file PATH
    python3 account_card.py [--workspace WS] switch --room ROOM --key KEY --attempt ID
    python3 account_card.py [--workspace WS] await-core --room ROOM --key KEY --nonce NONCE
    python3 account_card.py [--workspace WS] add-watch --room ROOM --nonce NONCE --event EVENT
    python3 account_card.py [--workspace WS] status

`post` sends the card to the owner's checked DM and records it (src/issued_cards.py), so only the
owner's tap on it acts (agent_card.click_verdict); without `--room` it goes to that DM. `--signed-out`
(the Codex seat, when the core's login is refused even after a restart) leads with "Codex isn't signed
in anymore." instead of the account in use. It names the account in use: on a Codex core
(TUI or app-server seat) from src/codex_account.py, on a Claude core from `claude auth status --json`
under the core's config dir. Addresses are shown masked (first letter and domain). `--owner-dm`
names that same DM explicitly (the core's quota notice, src/core_quota_notice.py, uses it), and
`--lead` puts a line before the card's words, saying why it was sent unasked; with `--signed-out` it
replaces the "isn't signed in anymore" line.

Saved accounts are the desktop's store for the Sutando core on Codex
(`<app support>/accounts/codex/<key>.json`, {label, auth}, folder 0700, files 0600; desktop
ag2space-cinny-desktop#1264). The key is 16 hex of the SHA-256 of "<Codex account id>|<email>", so a
key on a button names no account. `post` first saves the signed-in account there, as the desktop does, so a
later sign-in never loses it. The card's choices are two rows any client draws (a phone, a browser, the
desktop): "Account", a menu of the account in use (marked), each other saved account ("Use" it) and
"Add account…"; and "Runs on", Claude Code or Codex, whose pick is the core runtime card's own command
(card:runtime:core:<rt>), which `reply` hands to skills/runtime-switch/scripts/runtime_card.py. A Claude
core's saved sign-ins are the desktop's Keychain copies, which only the desktop switches. When the desktop
says it reads requests in the core's Claude folder (its marker `.ag2-switch-consumer.json` there is
{"v":2,"runtimes":["claude"],"at":<unix s>,"target":"core"}, its `at` at most 300 s old and at most 30 s
ahead; ag2space-cinny-desktop#1348, #1351), the menu lists the desktop's
saved Claude accounts (`<app support>/accounts/claude/index.json`, key → label) and a "Use" pick leaves
the request `.ag2-switch-request.json` ({"v":2,"key","nonce","at","target":"core"}, 0600, created
exclusively) there; a detached `await-core` tells the desktop's answer (`.ag2-switch-result-<nonce>.json`)
after the core's restart, and withdraws a request the desktop has not claimed within 90 s.

Without that marker (a self-run core) the core keeps its own sign-ins in this computer's Keychain
(claude_signins.py beside this file): `post` saves the folder's current sign-in, the menu lists the saved
ones ("Use", the account in use marked), a "Saved" row's "Forget" menu (never the account in use) and, for a
sign-in new to this computer on an account already saved, "Replace saved sign-in" (the owner's choice), and a
"Use" pick is made at once, no restart: the current sign-in is saved first when it can be, the saved one into
the folder's Claude Code Keychain item and verified, and `.claude.json` `oauthAccount` takes its identity.
Running sessions pick it up on their next request; the outcome opens a fresh card naming the account now in
use, which replaces the tapped one. While the worker pool's account move would restart
idle workers (no `adopts` in it), "Use" is held; otherwise its move is started as after a desktop switch.
A folder with a `.credentials.json`, or with no Claude Code Keychain item, is refused, untouched.
"Add API key…" saves an Anthropic key pasted into a sealed box (claude_api_keys.py beside this file), and "Use" on
it points the folder's `apiKeyHelper` at that key's Keychain item, no restart; "Use" on an account takes it out.
On a Codex core "Add API key…" saves an OpenAI key through the same box (codex_api_keys.py), and "Use" on it is a
switch like any other Codex account: `codex login --with-api-key` (the key on its stdin) into the core's home, then
the restart. A "Saved" row forgets a key that is not in use.

"Add account" never signs in from chat. On a self-run Claude core it starts Claude Code's
sign-in in a new folder of its own (claude_add.py): a card shows its page and a code box sealed to a key
made for that one sign-in, the gateway keeps only ciphertext, and the new account is saved beside the
others, never put in use (`add-watch`, detached, tells the owner when the sign-in ends unfinished).
Anywhere else it points the owner to Settings → Connections → the Sutando core's row → "Switch
account", where the sign-in terminal takes the code in the app's own box. A sign-in code or token
never goes in a message, a card or a log.

A "Use" pick answers "switching" at once and starts `switch` detached, because the core restarts.
It comes from any client the owner uses (the desktop app, the web, a phone): it carries only the
choice, and the saved sign-in it names never leaves this computer. A tap message acts once (a resent
one is answered, never switched again), and each tap's outcome is one line in the owner-action audit
(`state/recovery/audit.jsonl`, src/hitl/recovery.py): ids only, never an address.
`switch` refuses a saved account another Codex here holds a login of its own for (held_elsewhere: two
copies of one login end each other on refresh). Otherwise it keeps the current `auth.json` in memory and
saves it to the store, puts the saved one in
place (0600), and runs src/agent/graceful-restart.sh, which waits for the core to finish its turn.
A sign-in that cannot be read or saved to switch back to is never replaced. One attempt runs at a
time: admission and the switch each hold a lock, and only that attempt's record is cleared. After
the restart request it waits for a fresh heartbeat from the core session and asks Codex
(`account/read`) which account the home's saved sign-in is, then posts the outcome in the same DM:
the restart was requested, whether a fresh heartbeat came, that the saved sign-in is verified as X,
and that the running core's own account isn't confirmed; or why not. It never says the core
restarted: a heartbeat shows the session alive, not which process or account answers in it. When the restart definitely did not happen (graceful-restart exit 3/4/5), the
previous state, absence included, is put back; after any other failure the new sign-in stays.

Every command prints one JSON object. Exit 0 done, 1 a negative answer, 2 refused. Stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _p in (str(_REPO / "src"), str(_REPO / "skills" / "worker-pool" / "scripts"), str(_REPO / "packages" / "ag2-sparrow"),
           str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agent_card as ac  # noqa: E402
import claude_add  # noqa: E402
import claude_api_keys as api_keys  # noqa: E402
import claude_setup_token  # noqa: E402
import claude_signins as signins  # noqa: E402
import codex_api_keys as codex_keys  # noqa: E402
import issued_cards  # noqa: E402
from ag2_sparrow.account_request import consumer_live  # noqa: E402 - the marker's one freshness rule
from ag2_sparrow.desktop_accounts import DataDirUnsettled, move_lock, settled_app_data_dir  # noqa: E402 - the desktop's folder rule

CARD_ID, KIND, TARGET = "core-account-switch", "account", "core"
# The boxes' own kind: a client that runs "account" taps itself must send these to the core.
INPUT_KIND = "account-input"
# The "switching" answer and the outcome have an id of their own: under the menu's id they would
# retire the menu (one live card per id and room) while its buttons are still on screen.
NOTE_ID = "core-account-switch-status"
HANDLER = "skills/account-switch/scripts/account_card.py reply"
ADD = "add"
RESTART = _REPO / "src" / "agent" / "graceful-restart.sh"
KEY_RE = re.compile(r"[0-9a-f]{16}")
STORE_SUB = ("accounts", "codex")
ISSUED = ("state", "account-card-keys.json")
ISSUED_KEPT = 20
# The owner's taps that started a switch: a tap delivered again (a client resending on reconnect)
# never starts a second one.
TAPS = ("state", "account-card-taps.json")
TAPS_KEPT = 50
RUNNING = ("state", "account-card-switch.json")
RUNNING_LOCK = ("state", "account-card-switch.lock")
EXEC_LOCK = ("state", "account-card-switch.exec.lock")
RESTART_TIMEOUT_S = 1500
READY_TIMEOUT_S, READY_POLL_S = 300, 5
RUNNING_STALE_S = RESTART_TIMEOUT_S + READY_TIMEOUT_S + 600
# graceful-restart.sh exits 3/4/5 before it stops the core; any other failure may have restarted it.
NOT_RESTARTED = (3, 4, 5)
SETTLE_TRIES, SETTLE_PAUSE_S = 4, 15
# The card's choices are two row menus of `reply` items, so a phone or a browser gets them too (listed()).
MENU_ITEMS = ac.LIMITS["menu_items"]
ADD_ITEM, ADD_WORDS = "Add account…", "Add account"
# A self-run Claude core signed out: a new sign-in through the encrypted box, put in the core's folder.
SIGNIN, SIGNIN_WORDS = "signin", "Sign in again"
# A self-run Claude core's API keys (claude_api_keys.py): saved entries are keyed PREFIX + id.
KEY_ADD, KEY_ITEM, KEY_WORDS = "apikey-add", "Add API key…", "Add API key"
KEY_SHOWN = "an API key"
UNKNOWN_CREDENTIAL = ("I can't tell which credential the core is using: its Claude settings can't be read. Ask me for "
                      "this card again once they can.")
UNKNOWN_CODEX_CREDENTIAL = ("I can't tell which credential the core is using: its Codex sign-in file can't be read. "
                            "Ask me for this card again once it can.")
KEY_VERB_RE = re.compile(r"apikey-(save|cancel)\.([0-9a-f]{16})")
ENTRY_RE = re.compile(r"(?:%s)?[0-9a-f]{16}" % re.escape(api_keys.PREFIX))
CURRENT_TAG = " (current)"
DEAD_TAG = " (sign in again)"
DEAD_NOTE = ("{names} can't be switched to: {its} saved sign-in no longer works. Pick it in the menu to add an "
             "account, and sign in to that same account and organisation: the sign-in is saved for whichever one "
             "you choose on the sign-in page.")
UNSAVED_CONFIRM = ("The sign-in in use isn't saved, so going back to it may need a new sign-in. To keep it, cancel "
                   "and tap \"Replace saved sign-in\" first. Switch anyway?")
IN_USE_WORDS = "In use: "
ACCOUNT_ROW, RUNTIME_ROW, MENU_LABEL = "Account", "Runs on", "Change"
# The core runtime card's own commands and words (skills/runtime-switch/scripts/runtime_card.py), so a pick
# in the "Runs on" row is that card's tap: `reply` hands it to that card's handler.
RUNTIME_KIND, RUNTIMES = "runtime", (("claude", "Claude Code"), ("codex", "Codex"))
RUNTIME_SCRIPT = _REPO / "skills" / "runtime-switch" / "scripts" / "runtime_card.py"
# The pool's move of the workers that share the core's Claude folder (skills/worker-pool), when installed.
MOVE_SCRIPT = _REPO / "skills" / "worker-pool" / "scripts" / "pool_account_move.py"
WORKERS_FOLLOW = " Workers on this sign-in follow too."
SETTINGS = ("Settings → Connections → the Sutando (on this computer) row → \"Switch account\". "
            "A sign-in opens there; paste the code only into that box in the app, never in this chat.")
NO_CODE = "Never send sign-in codes or tokens here."
SIGNED_OUT = "Codex isn't signed in anymore."
CONTROLS = "account_controls"  # the desktop draws the core's account controls in a card carrying it
RETRY_WORDS = "retry now"  # core_limit_hold's bare owner reply
GONE = "That account is no longer on my list. Ask me for the account card again."
STALE_LEAD = "That card was out of date, so I didn't act on that tap. This is the current one."
NO_FRESH_CARD = "Nothing changed. Open the account card again to see what you can do with its sign-in."


def already_on(label: str) -> str:
    """The answer to a "Use" tap on the account the core is on: nothing changes."""
    return f"You're already on {label}."
UNSETTLED = ("The desktop app is moving its data folder, so I can't tell which saved accounts it uses. "
             "Nothing changed; open the desktop app, then ask me for the account card again.")
# A button keyed by the workspace id alone: that file may since hold another person of the workspace.
OLD_CARD = "That card is from before an update, so nothing changed. Ask me for the account card again."
BUSY = "An account switch is already under way. I'll confirm here when it has finished."
ACTED = "I already acted on that tap. Ask me for the account card again to switch."
# admit()'s answer when the attempt on record had lost its worker: that record is replaced.
RECOVERED = "recovered"
STOPPED = "The previous switch stopped before it finished."
FORGET, FORGET_ROW, REPLACE = "forget-", "Saved", "replace-"
REPLACE_WORDS = "Replace saved sign-in"
POOL_RESTARTS = ("I can't switch this core here yet: on this version the worker pool would restart idle workers "
                 "after the account changes, and this switch restarts nothing. Switch in Settings, or update "
                 "Sutando first.")
LOCAL_PICK = ""
LOCAL_NONE = (" No other account is saved on this computer yet. The account in use is saved each time you ask "
              "for this card.")
# A Claude core switched by the desktop (ag2space-cinny-desktop#1348): its files in the core's Claude folder.
CONSUMER, REQUEST = ".ag2-switch-consumer.json", ".ag2-switch-request.json"
CLAIMED, RESULT = ".ag2-switch-claimed-%s.json", ".ag2-switch-result-%s.json"
CLAUDE_SUB = ("accounts", "claude", "index.json")
NONCE_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
UNCLAIMED_S, CLAIMED_GIVE_UP_S, WATCH_POLL_S = 90.0, 900.0, 1.0
# After "not known": the watch goes on this long, slower, so an answer the app gives late is still told.
LATE_WATCH_S, LATE_POLL_S = 3600.0, 5.0
WAITING = "A switch is already waiting for the app on the computer. I'll confirm here when it has finished."
UNCLAIMED = "The app on the computer didn't pick this up. Nothing changed."
UNTOLD = "The app on the computer hasn't said how the switch ended. Ask me for the account card to check."
# The watcher did not start and the request could not be taken back: the app may have it, so nothing is promised.
WATCH_UNKNOWN = ("I couldn't keep watch on the switch, and the app on the computer may already be making it. "
                 "Ask me for the account card in a few minutes to see which account the core is on.")
# graceful-restart.sh's exit codes, as one short reason the owner reads.
RESTART_REASONS = {3: "the core could not get ready to restart",
                   4: "the core was busy, so the restart was put off",
                   5: "the restart was only rehearsed"}


def _emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return code


def masked(email: str) -> str:
    """An address as the owner reads it in their own DM: in full (one way to show an
    account everywhere: the full email, no plan); "" when it is not an address."""
    name, at, domain = (email or "").strip().partition("@")
    return f"{name}@{domain}" if name and at and domain and " " not in name + domain else ""


def masked_label(label: str) -> str:
    """A desktop store label ("me@example.com (plus)") as the owner reads it: the address alone, no plan."""
    label = (label or "").strip()
    return re.sub(r"\s*\([^()]*\)$", "", label) if "@" in label else label


# ── the core and its sign-in ──────────────────────────────────────────────────────────────────────

def runtime() -> str:
    """"codex" or "claude": the core's runtime as its launcher resolves it; "claude" when unreadable."""
    try:
        from sutando_config import resolve_core_runtime
        return "codex" if resolve_core_runtime() == "codex" else "claude"
    except Exception:  # noqa: BLE001 - an unreadable config is the default runtime
        return "claude"


def codex_home() -> Path:
    """The Codex core's home as its launcher resolves it; raises codex_account.NoHome when refused."""
    import codex_account
    return codex_account.home()


class Unreadable(Exception):
    """The live sign-in exists but cannot be read, so it must not be replaced."""


def hosted_app() -> Optional[Path]:
    """The desktop's data folder when it hosts this engine: $SUTANDO_APP_SUPPORT, which its launcher
    exports. Not the inferred `<engine>/../runtime.json`: `codex-app-server-select` writes that file too."""
    app = os.environ.get("SUTANDO_APP_SUPPORT", "").strip()
    return Path(app) if app else None


def store_dir() -> Optional[Path]:
    """The desktop's saved-account store for the core on Codex; None when no desktop keeps one for it,
    or when which data folder the desktop uses cannot be told (`store_unsettled`)."""
    app = hosted_app()
    if app:
        return app.joinpath(*STORE_SUB)
    try:
        return external_store_dir()
    except DataDirUnsettled:
        return None


def store_unsettled() -> bool:
    """Whether a self-run core's store is withheld because the desktop is moving its data folder."""
    if hosted_app():
        return False
    try:
        settled_app_data_dir()
    except DataDirUnsettled:
        return True
    return False


@contextlib.contextmanager
def store_write(store: Path):
    """Held around a write into a self-run core's store: the desktop's move lock, then the store still the
    one it uses. Raises DataDirUnsettled otherwise. A hosted engine's folder is fixed by its launcher."""
    if hosted_app():
        yield
        return
    with move_lock():
        if store_dir() != store:
            raise DataDirUnsettled("the desktop's data folder changed")
        yield


def external_store_dir(root: Optional[Path] = None, data: Optional[Path] = None) -> Optional[Path]:
    """A self-run core's store, which the desktop keeps apart from the bundled core's: accounts/
    codex-external/<first 16 hex of the SHA-256 of this checkout's real path> under its data folder
    (`data`, else the one the desktop uses; raises DataDirUnsettled while it is moving it)."""
    try:
        from sutando_config import _find_repo_root
        root = root or _find_repo_root()
    except Exception:  # noqa: BLE001 - no config: no checkout to key it by
        root = None
    if root is None:
        return None
    data = data or settled_app_data_dir()
    if data is None:
        return None
    key = hashlib.sha256(os.path.realpath(str(root)).encode()).hexdigest()[:16]
    store = Path(data) / STORE_SUB[0] / (STORE_SUB[1] + "-external") / key
    return store if store.is_dir() else None


def _claims(jwt: str) -> dict:
    import codex_account
    return codex_account._claims(jwt)


def identity(auth_text: str) -> Optional[tuple]:
    """(store key, label) of a ChatGPT sign-in in a Codex `auth.json`, the desktop's rule: the id is
    "<workspace>|<person>", the workspace Codex's `tokens.account_id` (else the token's account id
    claim) and the person its email (else `sub`), either alone when the other is missing; the label
    is the email. None for an API key or anything unreadable. No token is returned."""
    try:
        auth = json.loads(auth_text)
    except (TypeError, ValueError):
        return None
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    if not isinstance(tokens, dict):
        return None
    raw = tokens.get("id_token")
    raw = raw.get("raw_jwt") if isinstance(raw, dict) else raw
    claims = _claims(raw) if isinstance(raw, str) else {}
    auth_claims = claims.get("https://api.openai.com/auth") if isinstance(claims.get("https://api.openai.com/auth"), dict) else {}
    workspace = next((v for v in (tokens.get("account_id"), auth_claims.get("chatgpt_account_id"))
                      if isinstance(v, str) and v), "")
    person = next((v for v in (claims.get("email"), claims.get("sub")) if isinstance(v, str) and v), "")
    # One ChatGPT workspace id is shared by everyone in it, so the person is part of the key (desktop codex_identity).
    ident = f"{workspace}|{person}" if workspace and person else (workspace or person)
    if not ident:
        return None
    email = claims.get("email") if isinstance(claims.get("email"), str) else ""
    plan = auth_claims.get("chatgpt_plan_type") if isinstance(auth_claims.get("chatgpt_plan_type"), str) else ""
    label = email or "ChatGPT account"  # the email only: no plan name
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16], label


def _live_auth(home: Path) -> Optional[str]:
    try:
        return (home / "auth.json").read_text(encoding="utf-8")
    except OSError:
        return None


def _previous_auth(home: Path) -> Optional[str]:
    """The live `auth.json`, None when absent; raises Unreadable when it exists but cannot be read."""
    try:
        return (home / "auth.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise Unreadable(type(e).__name__) from None


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def save_current(store: Path, auth_text: Optional[str]) -> bool:
    """Save a ChatGPT sign-in in the store when its copy is missing or different; True when it wrote."""
    from local_record import write_text_whole
    ident = identity(auth_text) if auth_text else None
    if ident is None:
        return False
    key, label = ident
    path = store / f"{key}.json"
    body = json.dumps({"label": label, "auth": auth_text}, separators=(",", ":"))
    try:
        if path.read_text(encoding="utf-8") == body:
            return False
    except OSError:
        pass
    _private_dir(store)
    write_text_whole(path, body)
    return True


def _entries(store: Optional[Path]) -> list:
    """[(file key, auth text, label)] of every readable store file, by file name."""
    out = []
    try:
        files = sorted(store.iterdir()) if store else []
    except OSError:
        files = []
    for entry in files:
        key = entry.name[:-5] if entry.name.endswith(".json") else ""
        if not KEY_RE.fullmatch(key):
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        auth, label = (data.get("auth"), data.get("label")) if isinstance(data, dict) else (None, None)
        if isinstance(auth, str) and isinstance(label, str) and label:
            out.append((key, auth, label))
    return out


def _legacy_key(auth_text: str) -> Optional[str]:
    """The key an earlier engine filed a sign-in under: the workspace id alone (else `sub`)."""
    try:
        tokens = json.loads(auth_text).get("tokens") or {}
        raw = tokens.get("id_token")
        raw = raw.get("raw_jwt") if isinstance(raw, dict) else raw
        claims = _claims(raw) if isinstance(raw, str) else {}
    except (AttributeError, TypeError, ValueError):
        return None
    auth_claims = claims.get("https://api.openai.com/auth") if isinstance(claims.get("https://api.openai.com/auth"), dict) else {}
    ident = next((v for v in (tokens.get("account_id"), auth_claims.get("chatgpt_account_id"), claims.get("sub"))
                  if isinstance(v, str) and v), "")
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16] if ident else None


def _canonical(file_key: str, auth: str) -> Optional[str]:
    """The account's key now, for a file filed under it or under its earlier (workspace-only) key."""
    ident = identity(auth)
    if ident is None:
        return None
    return ident[0] if file_key in (ident[0], _legacy_key(auth)) else None


def saved(store: Optional[Path], current_key: str = "") -> list:
    """[{key, label, current}] of the store, one per account by its current key (a file an earlier
    engine filed under the workspace-only key included), by label; labels as kept (unmasked)."""
    seen = {}
    for file_key, auth, label in _entries(store):
        key = _canonical(file_key, auth)
        if key and (key not in seen or file_key == key):
            seen[key] = label
    return sorted(({"key": k, "label": v, "current": k == current_key} for k, v in seen.items()),
                  key=lambda s: s["label"])


def shown_names(entries: list) -> dict:
    """{key: masked label}; labels that mask alike get " #1", " #2"… by saved-key order, so each names one key."""
    groups = {}
    for s in sorted(entries, key=lambda s: s["key"]):
        groups.setdefault(masked_label(s["label"]), []).append(s["key"])
    return {k: name + (f" #{i}" if len(keys) > 1 else "")
            for name, keys in groups.items() for i, k in enumerate(keys, 1)}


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
        ident = identity(_live_auth(Path(home)) or "")
        if ident and ident[0] == key:
            return True
    return False


def _saved_auth(store: Path, key: str) -> Optional[str]:
    """The saved sign-in of the account whose current key is `key`, from its own file or from one an
    earlier engine filed under the workspace id alone; the file under the current key is preferred.
    An earlier key is never resolved: that file was shared by everyone in the workspace."""
    for file_key, auth, _ in sorted(_entries(store), key=lambda e: e[0] != key):
        if _canonical(file_key, auth) == key:
            return auth
    return None


def _old_card_key(store: Path, key: str) -> bool:
    """Whether `key` is the workspace-only key of a file an earlier engine filed (a card made then)."""
    return any(file_key == key and _legacy_key(auth) == key and identity(auth) and identity(auth)[0] != key
               for file_key, auth, _ in _entries(store))


def claude_status(run=subprocess.run) -> dict:
    """{signed_in, email, plan, org_id} of the Claude core's config dir, by `claude auth status --json`;
    signed_in None when it could not be read."""
    env = claude_setup_token.strip_client_secret(dict(os.environ))
    try:
        from sutando_config import resolve_claude_sutando_config_dir
        env["CLAUDE_CONFIG_DIR"] = str(resolve_claude_sutando_config_dir())
    except Exception:  # noqa: BLE001 - the core's own environment names it then
        pass
    try:
        r = run(["claude", "auth", "status", "--json"], capture_output=True, text=True, timeout=30, env=env,
                stdin=subprocess.DEVNULL)
        data = json.loads(r.stdout or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"signed_in": None, "email": "", "plan": "", "org_id": ""}
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        return {"signed_in": None, "email": "", "plan": "", "org_id": ""}
    return {"signed_in": data["loggedIn"], "email": str(data.get("email") or ""),
            "plan": str(data.get("subscriptionType") or ""), "org_id": str(data.get("orgId") or "")}


def current(rt: str, *, run=subprocess.run, codex_read=None) -> dict:
    """{runtime, signed_in, shown, key}: the core's sign-in as the owner may read it (masked)."""
    if rt == "codex":
        import codex_account
        try:
            home = codex_home()
        except codex_account.NoHome:
            home = _seat_home()
            if home is None:
                return {"runtime": rt, "signed_in": None, "shown": "", "key": ""}
        ident = identity(_live_auth(home) or "")
        if codex_read is None:
            import codex_account
            codex_read = codex_account.read
        acct = codex_read(home) or {}
        # A sign-in counts only once Codex itself confirms it (`verified`); auth.json alone may hold a dead one.
        signed = True if acct.get("verified") is True else (None if acct.get("kind") else False)
        if acct.get("kind") == "apiKey":
            return {"runtime": rt, "signed_in": signed, "shown": "an OpenAI API key", "key": ""}
        if not acct.get("kind") and ident is None:
            return {"runtime": rt, "signed_in": False, "shown": "", "key": ""}
        email = masked(str(acct.get("email") or "")) or (masked_label(ident[1]) if ident else "")
        org = signins.one_line(acct.get("workspace")) if email else ""
        return {"runtime": rt, "signed_in": signed, "shown": signins.SEP.join(p for p in (email, org) if p)
                or "a ChatGPT account", "email": email, "key": ident[0] if ident else ""}
    st = claude_status(run)
    email = masked(st["email"]) if st["signed_in"] else ""
    shown = with_org(email, st.get("org_id", "")) or "an Anthropic account"  # no plan name: the owner reads none
    out = {"runtime": rt, "signed_in": st["signed_in"], "shown": shown if st["signed_in"] else "", "email": email,
           "key": ""}
    return dict(out, credential="setup_token" if st["signed_in"] and core_setup_token() else "sign_in")


def with_org(email: str, org_id: str = "") -> str:
    """`email` as "email · organisation" when the core folder's `.claude.json` names that address, the
    CLI's `org_id` (when given) and an organisation name; else `email` alone (an id is never shown)."""
    cdir = claude_core_dir() if email else None
    acct = signins.oauth_account(str(cdir)) if cdir else None
    ident = signins.account_identity(acct) or {}
    same_org = not org_id or str((acct or {}).get("organizationUuid") or "").lower() == org_id.lower()
    return signins.label_of(acct) if same_org and str(ident.get("email") or "").lower() == email.lower() else email


def core_setup_token() -> bool:
    """The account the core's folder is on has a setup token, which the credential proxy uses in place
    of its sign-in (src/claude_setup_token.py); a switch away from it uses the other account's own."""
    import claude_account
    try:
        return claude_setup_token.has_token(claude_account.core_account())
    except Exception:  # noqa: BLE001 - unknown reads as no token: the card then says only the account
        return False


# ── a Claude core the desktop switches ────────────────────────────────────────────────────────────

def claude_core_dir() -> Optional[Path]:
    """The core's Claude config dir (its CLAUDE_CONFIG_DIR), as `claude_status` resolves it; None when unknown."""
    try:
        from sutando_config import resolve_claude_sutando_config_dir
        return Path(resolve_claude_sutando_config_dir())
    except Exception:  # noqa: BLE001 - no config: no folder the desktop could be watching
        return None


def core_consumer(cdir: Optional[Path]) -> bool:
    """Whether the desktop says it switches the core from `cdir`: its marker there is live
    (ag2_sparrow.account_request.consumer_live) for Claude, and for the core."""
    data = _read_json(cdir / CONSUMER) if cdir else {}
    return consumer_live(data, "claude") and data.get("target") == "core"


def claude_index() -> Optional[Path]:
    """The desktop's saved-account index of the core on Claude Code, beside the Codex store."""
    app = hosted_app()
    # A self-run core has no Claude index of its own in the desktop's data folder.
    return app.joinpath(*CLAUDE_SUB) if app else None


def claude_saved(email: str = "") -> list:
    """[{key, label, current}] of the core's saved Claude accounts (labels as kept), by label; `current`
    is the one signed in as `email`, by the desktop's key (16 hex of its SHA-256) or its label."""
    index = claude_index()
    data = _read_json(index) if index else {}
    mine = hashlib.sha256(email.encode("utf-8")).hexdigest()[:16] if email else ""
    out = [{"key": k, "label": v, "current": bool(email) and (k == mine or masked_label(v).lower() == email.lower())}
           for k, v in data.items() if KEY_RE.fullmatch(k) and isinstance(v, str) and v.strip()]
    return sorted(out, key=lambda s: s["label"])


def write_core_request(cdir: Path, key: str, nonce: str, now: float) -> None:
    """The core's switch request, whole and 0600, linked in only where there is none (FileExistsError
    then), as ag2_sparrow's account_remote.write_request writes it, with `"target":"core"`."""
    path = cdir / REQUEST
    tmp = cdir / f"{REQUEST}.{nonce}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"v": 2, "key": key, "nonce": nonce, "at": int(now), "target": "core"}))
            f.flush()
            os.fsync(f.fileno())
        os.link(str(tmp), str(path))
    finally:
        tmp.unlink(missing_ok=True)


def withdraw_core_request(cdir: Path, nonce: str) -> bool:
    """Take the request back while it is still this nonce's and unclaimed; True when it was taken back."""
    path = cdir / REQUEST
    aside = cdir / f"{REQUEST}.withdrawn-{nonce}"
    try:
        os.rename(str(path), str(aside))
    except OSError:
        return False  # the desktop claimed it meanwhile
    try:
        mine = _read_json(aside).get("nonce") == nonce
        if not mine:
            try:
                os.link(str(aside), str(path))  # not ours: put back, unless a newer one is there
            except OSError:
                pass
        return mine
    finally:
        aside.unlink(missing_ok=True)


def core_claims(cdir: Path) -> bool:
    """Whether the desktop holds a claim in `cdir` (a switch of the core still under way there)."""
    try:
        return any(n.startswith(".ag2-switch-claimed-") for n in os.listdir(cdir))
    except OSError:
        return False


def _seat_home() -> Optional[Path]:
    """The Codex home the running seat was started with (its own CODEX_HOME), when the launcher's
    resolution is refused from here: an absolute directory holding a sign-in file, else None. Read only."""
    raw = os.environ.get("CODEX_HOME", "").strip()
    if not raw or not os.path.isabs(raw):
        return None
    path = Path(raw)
    return path if (path / "auth.json").is_file() else None


def key_mode(cur: dict, every: list, kid: Optional[str]) -> dict:
    """`cur` on the API key the folder's helper names: its saved label, the generic one when the list lacks it.
    `kid` None (settings unreadable): the credential is unknown, and no account is named as in use."""
    if kid is None:
        return dict(cur, key="", shown="", credential="unknown")
    on = next((e for e in every if e["key"] == api_keys.PREFIX + kid), None)
    return dict(cur, key=api_keys.PREFIX + kid, signed_in=True, shown=on["label"] if on else KEY_SHOWN,
                credential="api_key")


def codex_mode(ws: Path, cur: dict, store: Optional[Path]) -> tuple:
    """(cur, every) of a Codex core: the saved accounts and the saved API keys, and `cur` on the key the home's
    `auth.json` holds when it is one of them; the credential is unknown when that file can't be read."""
    import codex_account
    try:
        home = codex_home()
    except codex_account.NoHome:
        home = _seat_home()
    kid = codex_keys.active(home)
    every = [dict(s, current=s["current"] and not kid) for s in saved(store, cur["key"])]
    every += codex_keys.saved(ws, kid or "")
    if kid is None:
        return dict(cur, key="", shown="", credential="unknown"), every
    entry = codex_keys.entry(ws, kid) if kid else None
    if entry is not None:
        # Read in place, as Codex itself would: it checks a key only on the first request.
        cur = dict(cur, key=api_keys.PREFIX + kid, shown=api_keys.label_of(entry), credential="api_key",
                   signed_in=True)
    return cur, every


def keys_here(cur: dict) -> bool:
    """Whether the card offers "Add API key…": a self-run Claude core, or a Codex core."""
    return bool(cur.get("local") or (cur["runtime"] == "codex" and not cur.get("remote")))


def in_use_words(cur: dict) -> str:
    """The sentence naming the core's account; empty when it cannot be read, so the card's own
    account controls (which the desktop fills) are never contradicted."""
    cli = "Codex" if cur["runtime"] == "codex" else "Claude Code"
    if cur.get("credential") == "unknown":
        return UNKNOWN_CODEX_CREDENTIAL if cur["runtime"] == "codex" else UNKNOWN_CREDENTIAL
    if cur["signed_in"] is None:
        return ""
    if not cur["signed_in"]:
        return f"The core ({cli}) is not signed in."
    if cur.get("credential") == "setup_token":
        return f"I'm using {ac.md_escape(cur['shown'])}, on its setup token rather than its sign-in."
    return f"I'm using {ac.md_escape(cur['shown'])}."


# ── the card ──────────────────────────────────────────────────────────────────────────────────────

def _fit(name: str, tag: str, suffix: str = "") -> str:
    """`name` + `suffix` within a label's limit; `tag` (the " #N" at the end of `name`) kept whole."""
    room = ac.LIMITS["label"] - len(tag) - len(suffix)
    return _cut(name[: len(name) - len(tag)], room) + tag + suffix


def _cut(name: str, room: int) -> str:
    """`name` within `room`: an "email · organisation" cuts the organisation, marked "…", so the email stays whole."""
    head, sep, org = name.partition(signins.SEP)
    if len(name) <= room or not sep or len(head) + len(sep) + 2 > room:
        return name[:room]
    return head + sep + org[: room - len(head) - len(sep) - 1] + "…"


def listed(cur: dict, others: list, signed_out: bool = False) -> tuple:
    """(the account in use is an item, the other saved accounts that are items, how many are left out).
    The menu holds MENU_ITEMS: "Add account…", the account in use when its saved key is known and its
    login was not refused, then the others by label as many as fit."""
    if cur.get("remote") or cur.get("local"):
        in_use = bool(cur["signed_in"] and cur.get("shown") and not signed_out and (cur.get("remote") or cur["key"]))
    else:
        in_use = bool(cur["runtime"] == "codex" and cur.get("key") and not signed_out)
    room = MENU_ITEMS - (2 if keys_here(cur) else 1) - int(in_use)
    return in_use, others[:room], max(len(others) - room, 0)


def account_items(cur: dict, others: list, names: dict, signed_out: bool = False) -> list:
    """The "Account" menu: the account in use (marked, not tappable: a tap would change nothing), each
    other saved account (a tap is the "Use" command `reply` acts on), then "Add account…"."""
    in_use, shown, _ = listed(cur, others, signed_out)
    items = []
    entries = ([{"key": cur["key"], "label": cur["shown"]}] if in_use else []) + shown
    for i, s in enumerate(entries):
        name = names.get(s["key"]) or masked_label(s["label"])
        tag = name[len(masked_label(s["label"])):]   # the " #N" kept whole when the label is cut
        mine = in_use and i == 0
        if s.get("dead") and not mine:
            # A sign-in known not to refresh is not offered as a switch: its item is "Add account", so named.
            items.append(ac.button(_fit(name, tag, DEAD_TAG), "reply",
                                   reply=f"{ADD_WORDS}, to sign in to {name} again"[: ac.LIMITS["reply"]],
                                   command=ac.reply(KIND, TARGET, ADD)))
            continue
        # The account in use is information: no command, and words no "Use …" pick can share, so a pick whose
        # cut words would match it never loses its command to it (issued_cards.offered keeps one per text).
        items.append(ac.button(_fit(name, tag, CURRENT_TAG if mine else ""), "reply",
                               reply=((IN_USE_WORDS if mine else "Use ") + name)[: ac.LIMITS["reply"]],
                               command="" if mine else ac.reply(KIND, TARGET, s["key"]),
                               **({"confirm": UNSAVED_CONFIRM} if cur.get("replace") and not mine
                                  and not s["key"].startswith(api_keys.PREFIX) else {}),
                               **({"disabled": True} if mine else {})))
    items.append(ac.button(ADD_ITEM, "reply", reply=ADD_WORDS, command=ac.reply(KIND, TARGET, ADD)))
    if keys_here(cur):
        items.append(ac.button(KEY_ITEM, "reply", reply=KEY_WORDS, command=ac.reply(KIND, TARGET, KEY_ADD)))
    return items


def runtime_items(rt: str) -> list:
    """The "Runs on" menu: the core runtime card's own choices, the one in use marked and not tappable."""
    return [ac.button(name + (CURRENT_TAG if key == rt else ""), "reply", reply=f"Switch the core to {name}",
                      command=ac.reply(RUNTIME_KIND, TARGET, key), **({"disabled": True} if key == rt else {}))
            for key, name in RUNTIMES]


def choice_rows(cur: dict, others: list, names: dict, signed_out: bool = False, retry: bool = False) -> list:
    """The card's one group: the "Account" row (the account in use as its value) and the "Runs on" row.
    `retry` (the quota card): a probe at the limit may read a signed-in core as signed out, so the row
    says "Not signed in" only for a refused login (`signed_out`), never from that probe."""
    unsigned = signed_out or (cur["signed_in"] is False and not retry)
    who = "Not signed in" if unsigned else (cur["shown"] or "Unknown")
    on = dict(RUNTIMES)[cur["runtime"]]
    rows = [
        ac.row(ACCOUNT_ROW, subtitle=who, actions=[ac.button(MENU_LABEL, "menu",
                                                             items=account_items(cur, others, names, signed_out))]),
        ac.row(RUNTIME_ROW, subtitle=on, actions=[ac.button(MENU_LABEL, "menu", items=runtime_items(cur["runtime"]))]),
    ]
    if cur.get("local") and others:
        rows.append(ac.row(FORGET_ROW, subtitle=f"{len(others) + 1} on this computer",
                           actions=[ac.button("Forget", "menu", items=forget_items(listed(cur, others, signed_out)[1],
                                                                                  names))]))
    elif cur["runtime"] == "codex" and not cur.get("remote"):
        # A Codex core forgets only its API keys here: the desktop keeps its saved accounts.
        keys = [s for s in listed(cur, others, signed_out)[1] if s["key"].startswith(api_keys.PREFIX)]
        if keys:
            rows.append(ac.row(FORGET_ROW, subtitle=f"{len(keys)} API key{'s' if len(keys) > 1 else ''} not in use",
                               actions=[ac.button("Forget", "menu", items=forget_items(keys, names))]))
    return [{"rows": rows}]


def forget_items(others: list, names: dict) -> list:
    """A self-run Claude core's "Forget" menu: each saved account but the one in use, asked to confirm first."""
    items = []
    for s in others:
        name = names.get(s["key"]) or masked_label(s["label"])
        items.append(ac.button(_fit("Forget " + name, ""), "reply", reply=("Forget " + name)[: ac.LIMITS["reply"]],
                               command=ac.reply(KIND, TARGET, FORGET + s["key"]),
                               confirm=(f"Forget {name}? " + ("Using it again needs the key pasted again."
                                                              if s["key"].startswith(api_keys.PREFIX) else
                                                              "Using it again needs a new sign-in."))[: ac.LIMITS["confirm"]]))
    return items


def signin_here(cur: dict, signed_out: bool) -> bool:
    """Whether a signed-out card offers Sign in again: a self-run Claude core's own sign-in, in its Keychain."""
    return bool(signed_out and cur.get("local") and not cur.get("blocked") and cur.get("runtime") != "codex"
                and not cur.get("helper"))


def menu_card(cur: dict, others: list, signed_out: bool = False, lead: str = "", retry: bool = False,
              names: Optional[dict] = None) -> tuple:
    """(body, card): the "Account" and "Runs on" rows (choice_rows), each a menu any client draws.
    `lead`, when given, opens the card's words and its fallback line. `signed_out`: the core's login was
    refused, so the card drops the account in use and, with no `lead`, opens with SIGNED_OUT. `retry`
    (the quota card) adds a Retry button whose words are the owner's own "retry now", which the Claude
    core's limit hold acts on; a Codex core has no such hold, so its card carries none. Saved accounts
    are menu items only; "Add account" is also a button, for a client that draws no row menus. A `lead`
    stands in for the line naming the account in use: the "Account" row names it too."""
    names = names if names is not None else shown_names(others)
    buttons = []
    if retry and cur["runtime"] != "codex":
        buttons.append(ac.button("Retry", "reply", style="secondary", reply=RETRY_WORDS))
    renew = signin_here(cur, signed_out)
    if renew:
        buttons.append(ac.button(SIGNIN_WORDS, "reply", style="primary", reply=SIGNIN_WORDS,
                                 command=ac.reply(KIND, TARGET, SIGNIN)))
    buttons.append(ac.button(ADD_WORDS, "reply", style="secondary" if renew else "primary", reply=ADD_WORDS,
                             command=ac.reply(KIND, TARGET, ADD)))
    if keys_here(cur):
        buttons.append(ac.button(KEY_WORDS, "reply", style="secondary", reply=KEY_WORDS,
                                 command=ac.reply(KIND, TARGET, KEY_ADD)))
    if cur.get("local") and cur.get("replace"):
        name = (names or {}).get(cur["replace"]) or "that account"
        buttons.append(ac.button(REPLACE_WORDS, "reply", style="secondary", reply=REPLACE_WORDS,
                                 command=ac.reply(KIND, TARGET, REPLACE + cur["replace"]),
                                 confirm=(f"Keep this as the saved sign-in for {name}? I can't tell whose it is: choose "
                                          f"this only if you signed in to {name} again or it was refreshed, not if you "
                                          "just switched away from another account.")[: ac.LIMITS["confirm"]]))
    if signed_out:
        lead = lead or SIGNED_OUT
    if cur.get("local"):
        _, _, left = listed(cur, others, signed_out)
        more = (" " + signins.CREDENTIALS_BLOCK) if cur.get("blocked") else (LOCAL_PICK if others else LOCAL_NONE)
        more += f" {cur['note']}" if cur.get("note") else ""
        dead = [names.get(s["key"]) or masked_label(s["label"]) for s in listed(cur, others, signed_out)[1]
                if s.get("dead")]
        if dead:
            more += " " + DEAD_NOTE.format(names=ac.md_escape(", ".join(dead)), its="its" if len(dead) == 1 else "their")
        if left:
            more += f" {left} more saved account{'s are' if left > 1 else ' is'} not listed here."
    elif cur["runtime"] == "codex" or cur.get("remote"):
        _, _, left = listed(cur, others, signed_out)
        more = (" Pick an account to switch to; the core restarts on it." if others else
                " No other account is saved on this computer yet.")
        if left:
            more += (f" {left} more saved account{'s are' if left > 1 else ' is'} not listed here; "
                     "switch in Settings on the computer that runs the core.")
        more += f" {cur['note']}" if cur.get("note") else ""
    else:
        more = ""
    note = NO_CODE
    lead = ac.md_escape(lead)[:1000]
    # The quota card says the limit and its reset alone: a probe at the limit may read the account as signed out.
    using = "" if signed_out or retry or lead else in_use_words(cur)
    words = " ".join(w for w in (lead, using, more.strip()) if w)
    words = words or "Pick an account below."
    # Out of usage or signed out, the core waits on the owner: `pending`, as the app's needs-you bar lists it.
    stuck = signed_out or retry
    body, card = ac.build(CARD_ID, "pending" if stuck else "info", title="Account", avatar_=ac.avatar(initial="A"),
                          text=words, groups=choice_rows(cur, others, names, signed_out, retry), buttons=buttons,
                          note=note, note_tone="dim",
                          body=" ".join(w for w in (lead, using, 'Reply "switch account" for options.') if w))
    # The marker by which the desktop app on the core's computer draws the core's own account controls;
    # `signed_out` makes it lead with "Sign in again" for this account, above the account dropdown.
    marker = {"runtime": cur["runtime"], "core": True, **({"signed_out": True} if signed_out else {}),
              **({"limit": True} if retry and not signed_out else {})}
    return body, dict(card, **{CONTROLS: marker})


def notice_card(state: str, status: str, words: str) -> tuple:
    return ac.build(NOTE_ID, state, title="Account", avatar_=ac.avatar(initial="A"), status=status,
                    text=words, body=words)


# The pool worker whose own card this run posts or answers, in the owner's DM with it; "" for the core's.
WORKER = ""
WORKER_CARD_ID = "worker-account-switch"
WORKER_SHARED = ("I use the same sign-in as the core. Switching it here changes the account for the core and every "
                 "worker that shares it.")
WORKER_OWN = "I sign in from a folder of my own, so my account is not changed from this card."
WORKER_ELSEWHERE = "I use the core's sign-in. Ask the core for its account card to change it."
WORKER_ADD = "To add an account or an API key, ask the core for its account card."
# A "Use" on a worker's card only asks: the switch needs a tap on the card this posts, with the nonce kept for it.
# Its verb is one no client acts on itself, so the tap always reaches the worker.
WORKER_CONFIRM_ID = "worker-account-switch-confirm"
WORKER_VERB_RE = re.compile(r"switch-(ask|confirm|cancel)\.([0-9a-f]{16})")
CONFIRM_TTL_S = 300
CONFIRM_WORDS, KEEP_WORDS = "Switch the core and every worker", "Keep the account in use"
WORKER_ASK = ("This switches the core and every worker that shares its sign-in to {label}. Nothing has changed yet. "
              "Tap \"Switch the core and every worker\" within 5 minutes to switch, or keep the account in use.")
WORKER_ASK_FALLBACK = "Switching the core and every worker to {label} needs your confirmation on the card. Nothing has changed."
WORKER_ASKED = "I already asked you to confirm that tap. Nothing changed."
WORKER_KEPT = "Cancelled. Nothing changed: the core and its workers stay on the account in use."
WORKER_NOT_OPEN = ("That confirmation is no longer open: it was used, cancelled, replaced by a newer card or older "
                   "than 5 minutes. I didn't switch. Nothing changed.")
WORKER_NOT_ASKED = "I couldn't show the confirmation, so I didn't switch. Nothing changed."
WORKER_UNKNOWN = "I can't tell which worker that card belongs to, so I didn't act on that tap. Nothing changed."
WORKER_UNREAD = "I can't read my record of this card's confirmations, so I didn't act on that tap. Nothing changed."


def worker_of_room(ws: Path, room: str) -> Optional[str]:
    """The pool worker whose checked owner DM `room` is; "" for none (the core's card). None when that
    cannot be told (the lookup failed, or two workers claim the room): then nothing is posted or acted on."""
    try:
        import connections
        found = {str(r["worker"]) for r in connections.read_rows(ws)
                 if r.get("worker") and room and connections.owner_dm(r, ws) == room}
    except Exception:  # noqa: BLE001 - unread is not "no worker": the caller refuses
        return None
    return None if len(found) > 1 else found.pop() if found else ""


def workers_tap(headers: dict, command) -> bool:
    """Whether a tap is on a worker's card: by the card its click names, or by a verb only a worker's card carries."""
    card = (ac.card_click(headers) or {}).get("card_id")
    return card in (WORKER_CARD_ID, WORKER_CONFIRM_ID) or (
        command is not None and command.kind == KIND and bool(WORKER_VERB_RE.fullmatch(command.verb)))


def _worker_row(ws: Path, lane: Optional[str]) -> dict:
    """The worker's own connection row: the one on `lane`, else the one with a checked owner DM."""
    import connections
    rows = connections.worker_identities(WORKER, ws)
    rows = [r for r in rows if r.get("instance") == lane] if lane is not None else \
        [r for r in rows if connections.owner_dm(r, ws)]
    if len(rows) != 1:
        raise LookupError(f"worker {WORKER} has no single connection with a DM to its owner")
    return rows[0]


def worker_shares(ws: Path) -> Optional[bool]:
    """Whether WORKER signs in from the core's folder; None when that cannot be told (nothing is offered)."""
    try:
        import pool_account_move
        import worker_identity
        return bool(pool_account_move.shares_folder(ws, WORKER, worker_identity.tmux_session_name(WORKER)))
    except Exception:  # noqa: BLE001 - no pool, no launch record read: unknown, never "shared"
        return None


def worker_switches(ws: Path) -> bool:
    """A worker's card may switch only a self-run Claude core's sign-in, and only while it shares it."""
    cdir = claude_core_dir() if runtime() != "codex" else None
    return cdir is not None and not core_consumer(cdir) and worker_shares(ws) is True


def worker_card(ws: Path, cur: dict, others: list, lead: str = "") -> tuple:
    """(body, card) of a worker's own account card: which sign-in it uses and, when that is the core's own
    saved-sign-in folder, a "Use" per saved sign-in that only asks. Adding stays on the core's card."""
    shared = worker_shares(ws)
    if shared is False:
        return ac.build(WORKER_CARD_ID, "info", title="Account", avatar_=ac.avatar(initial="A"), text=WORKER_OWN,
                        body=WORKER_OWN)
    picks = [s for s in others if not s.get("dead") and KEY_RE.fullmatch(s["key"])] if worker_switches(ws) else []
    using = in_use_words(cur)
    words = " ".join(w for w in (lead, using, WORKER_SHARED if picks else WORKER_ELSEWHERE, WORKER_ADD if picks else "")
                     if w)
    if not picks:
        return ac.build(WORKER_CARD_ID, "info", title="Account", avatar_=ac.avatar(initial="A"), text=words, body=words)
    cap = ac.LIMITS["label"]
    items = [ac.button(((cur.get("shown") or "In use") + CURRENT_TAG)[-cap:], "reply", reply="In use", disabled=True)]
    items += [ac.button(s["label"][:cap], "reply", reply=f"Use {s['label']}"[:ac.LIMITS["reply"]],
                        command=ac.reply(KIND, TARGET, f"switch-ask.{s['key']}"))
              for s in picks[:ac.LIMITS["menu_items"] - 1]]
    menu = ac.button("Change", "menu", items=items)
    body, card = ac.build(WORKER_CARD_ID, "info", title="Account", avatar_=ac.avatar(initial="A"), text=words,
                          groups=[{"rows": [ac.row("Account", actions=[menu])]}], body=words)
    return body, dict(card, **{CONTROLS: {"runtime": cur["runtime"]}})


def confirm_card(label: str, nonce: str, expires_at: float) -> tuple:
    """(body, card) asking the owner to confirm a switch of the shared sign-in to `label`, as the worker."""
    words = WORKER_ASK.format(label=label)
    return ac.build(WORKER_CONFIRM_ID, "pending", title="Switch account", avatar_=ac.avatar(initial="A"),
                    status="Confirm", text=words, body=WORKER_ASK_FALLBACK.format(label=label),
                    expires_at_ms=int(expires_at * 1000),
                    buttons=[ac.button(CONFIRM_WORDS, "reply", style="primary", reply=CONFIRM_WORDS,
                                       command=ac.reply(KIND, TARGET, f"switch-confirm.{nonce}")),
                             ac.button(KEEP_WORDS, "reply", style="secondary", reply=KEEP_WORDS,
                                       command=ac.reply(KIND, TARGET, f"switch-cancel.{nonce}"))])


def _confirms(ws: Path, change):
    """`change`'s answer, run on the workers' open confirmations ({worker: record}) under the card ledger's lock."""
    from file_lock import locked_file
    from local_record import write_whole
    path = ws.joinpath(*ISSUED)
    with locked_file(path.with_name(path.name + ".lock")):
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("confirms", {}), dict):
            raise OSError("the account card's ledger is unreadable")    # never read as "nothing open"
        asks = data.get("confirms") or {}
        before = json.dumps(asks, sort_keys=True)
        out = change(asks)
        if json.dumps(asks, sort_keys=True) != before:
            write_whole(path, dict(data, confirms=asks))
    return out


def stage_confirm(ws: Path, rec: dict) -> None:
    """Keep `rec` as its worker's one open confirmation; the one it had before is void from here."""
    _confirms(ws, lambda asks: asks.__setitem__(rec["worker"], rec))


def bind_confirm(ws: Path, worker: str, nonce: str, event: str) -> bool:
    """Note the card that carries confirmation `nonce`, while it is still the worker's open one."""
    def change(asks):
        rec = asks.get(worker)
        if not isinstance(rec, dict) or rec.get("nonce") != nonce:
            return False
        rec["event"] = event
        return True
    return _confirms(ws, change)


def void_confirm(ws: Path, worker: str, nonce: str = "") -> None:
    """Close the worker's open confirmation (only the one `nonce` names, when given)."""
    def change(asks):
        if not nonce or (asks.get(worker) or {}).get("nonce") == nonce:
            asks.pop(worker, None)
    _confirms(ws, change)


def take_confirm(ws: Path, want: dict, now: float) -> str:
    """The saved sign-in confirmation `want["nonce"]` was issued for, "" unless it is its worker's open one,
    in time, and issued for this very room, owner and card. A nonce that is presented is closed either way."""
    def change(asks):
        rec = asks.get(want["worker"])
        if not isinstance(rec, dict) or not want["nonce"] or rec.get("nonce") != want["nonce"]:
            return ""
        del asks[want["worker"]]
        at = rec.get("ts")
        fits = all(v and rec.get(k) == v for k, v in want.items()) and isinstance(at, (int, float)) \
            and 0 <= now - at < CONFIRM_TTL_S
        return str(rec.get("key") or "") if fits else ""
    return _confirms(ws, change)


def worker_tap(ws: Path, headers: dict, command, *, core=None, execute=None, now=time.time) -> tuple:
    """(exit code, "") for a tap on a worker's card answered here, or (None, key) for the owner's taken
    confirmation of a switch to the saved sign-in `key`. A "Use" only asks: it never switches."""
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    tap, sender, t = str(headers.get("source_message_id") or ""), str(headers.get("user_id") or ""), now()
    answer = WORKER_VERB_RE.fullmatch(command.verb)
    if command.kind != KIND or command.target != TARGET or not answer or not worker_switches(ws):
        return _emit({"status": "refused", "say": GONE}, 2), ""
    kind, verb = answer.groups()
    try:
        _confirms(ws, lambda asks: None)
        nonce = verb if kind != "ask" else ""
        key = nonce and take_confirm(ws, {"nonce": nonce, "worker": WORKER, "room": room, "owner": sender,
                                          "event": event}, t)
    except OSError:
        audit(ws, headers, "-", "refused:ledger_unreadable", t)
        return _emit({"status": "refused", "say": WORKER_UNREAD}, 2), ""
    if kind != "ask":
        if not key or offered_keys(ws, event) != [key]:
            audit(ws, headers, "-", "refused:confirmation", t)
            return _emit({"status": "refused", "say": WORKER_NOT_OPEN}, 2), ""
        if kind == "cancel":
            audit(ws, headers, key, "cancelled", t)
            body, card = ac.build(WORKER_CONFIRM_ID, "expired", title="Switch account", avatar_=ac.avatar(initial="A"),
                                  status="Cancelled", text=WORKER_KEPT, body=WORKER_KEPT)
            posted = _post(ws, room, body, card, f"account-card:confirm-outcome:{nonce}", reply_to=event,
                           core=core, execute=execute)
            return _emit({"status": "say", "say": WORKER_KEPT, **_where(posted)}), ""
        return None, key
    names = shown_names(signins.saved(ws, claude_core_dir()))
    if verb not in offered_keys(ws, event) or verb not in names:
        audit(ws, headers, verb, "refused:gone", t)
        return _emit({"status": "refused", "say": GONE}, 2), ""
    nonce = secrets.token_hex(8)
    try:
        if tap and not take_tap(ws, tap, t):
            return _emit({"status": "say", "say": WORKER_ASKED}), ""
        stage_confirm(ws, {"nonce": nonce, "worker": WORKER, "room": room, "owner": sender, "key": verb,
                           "card": event, "ts": t})
        body, card = confirm_card(names[verb][:ac.LIMITS["label"]], nonce, t + CONFIRM_TTL_S)
        posted = _post(ws, room, body, card, f"account-card:confirm:{nonce}", reply_to=event, core=core,
                       execute=execute)
        shown = bool(posted.get("event_id")) and not posted.get("why")
        if shown:
            remember_keys(ws, posted["event_id"], [verb], t)
            shown = bind_confirm(ws, WORKER, nonce, posted["event_id"])
    except (OSError, ac.CardError) as e:
        shown, posted = False, {"why": type(e).__name__}
    if not shown:
        try:
            void_confirm(ws, WORKER, nonce)
        except OSError:
            pass    # unbound, so it can never be taken
        release_tap(ws, tap)
        audit(ws, headers, verb, "failed", t)
        return _emit({"status": "failed", "say": WORKER_NOT_ASKED, "why": posted.get("why", "")}, 1), ""
    audit(ws, headers, verb, "asked", t)
    return _emit({"status": "asked", "say": WORKER_ASK.format(label=names[verb]), "event_id": posted["event_id"]}), ""


def _core(ws: Path) -> dict:
    if WORKER:
        return _worker_row(ws, None)
    import pool_provision
    return pool_provision.core_lane(ws, None)


def _execute(ws: Path, lane: Optional[str]):
    if WORKER:
        import pool_room_handoff
        return pool_room_handoff.worker_actions(_worker_row(ws, lane or "")).execute
    import pool_provision
    return pool_provision.core_actions(ws, lane)[0].execute


def _owner_dm(ws: Path, core: dict) -> str:
    import connections
    return connections.owner_dm(core, ws)


def _post(ws: Path, room: str, body: str, card: dict, operation_id: str, *, reply_to: str = "", core=None,
          execute=None) -> dict:
    """Post `card` in `room`, which must be the owner's checked DM, and record it for its taps."""
    try:
        core = core if core is not None else _core(ws)
        lane = str(core.get("instance") or "")
        dm = _owner_dm(ws, core)
        execute = execute if execute is not None else _execute(ws, lane or None)
        issued = issued_cards.intend(ws, operation_id)  # unwritable ledger: no card, its buttons could not act
        eid = ac.send_card(execute, room, body, card, operation_id=operation_id, reply_to=reply_to, owner_dm=dm)
    except ac.CardError as e:
        return {"status": "failed", "why": str(e)}
    except Exception as e:  # noqa: BLE001 - no core lane or no credential: named, nothing posted
        return {"status": "failed", "why": f"{type(e).__name__}: {e}"}
    try:
        kept = issued_cards.record(ws, eid, card, room=dm, lane=lane, handler=HANDLER, issued_at=issued)
    except OSError as e:
        return {"status": "posted", "event_id": eid, "why": f"its buttons will not act ({type(e).__name__})"}
    if not kept and (issued_cards.offered(card) or issued_cards.has_picker(card)):
        return {"status": "posted", "event_id": eid, "why": "a newer card is the one that acts"}
    return {"status": "posted", "event_id": eid}


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember_keys(ws: Path, event_id: str, keys: list, now: float, seen: str = "") -> None:
    """Keep which saved keys the card posted as `event_id` offered, and the fingerprint of the sign-in its
    Replace was shown for; fixed once kept."""
    from file_lock import locked_file
    from local_record import write_whole
    path = ws.joinpath(*ISSUED)
    with locked_file(path.with_name(path.name + ".lock")):
        cards = _read_json(path).get("cards")
        cards = cards if isinstance(cards, dict) else {}
        if event_id not in cards:
            cards[event_id] = {"keys": list(keys), "ts": now, **({"seen": seen} if seen else {})}
        newest = sorted(cards.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-ISSUED_KEPT:]
        write_whole(path, dict(_read_json(path), cards=dict(newest)))


def offered_seen(ws: Path, event_id: str) -> str:
    """The fingerprint of the sign-in the card posted as `event_id` offered Replace for, "" when none."""
    entry = (_read_json(ws.joinpath(*ISSUED)).get("cards") or {}).get(event_id)
    seen = entry.get("seen") if isinstance(entry, dict) else None
    return seen if isinstance(seen, str) else ""


def offered_keys(ws: Path, event_id: str) -> list:
    entry = (_read_json(ws.joinpath(*ISSUED)).get("cards") or {}).get(event_id)
    keys = entry.get("keys") if isinstance(entry, dict) else None
    return [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []


def cmd_post(ws: Path, args, *, core=None, execute=None, now=time.time, run=subprocess.run, codex_read=None) -> int:
    return _emit(*post_menu(ws, args, core=core, execute=execute, now=now, run=run, codex_read=codex_read))


def menu_state(ws: Path, *, run=subprocess.run, codex_read=None) -> tuple:
    """(the core's account as the card names it, every saved account with `current` marked)."""
    rt = runtime()
    cur = current(rt, run=run, codex_read=codex_read)
    store = store_dir() if rt == "codex" else None
    if rt == "codex" and store is None and store_unsettled():
        cur = dict(cur, note=UNSETTLED)
    if store is not None:
        import codex_account
        try:
            with store_write(store):
                save_current(store, _live_auth(codex_home()))
        except DataDirUnsettled:
            store, cur = None, dict(cur, note=UNSETTLED)
        except (OSError, codex_account.NoHome):
            pass  # the card still names the account; only the copy for switching back is missing
    cdir = claude_core_dir() if rt == "claude" else None
    if rt == "claude" and core_consumer(cdir):
        every = claude_saved(cur["email"])
        cur = dict(cur, remote=True, key=next((s["key"] for s in every if s["current"]), ""))
    elif cdir is not None:
        # No desktop switches this core: its own sign-ins, saved in this computer's Keychain.
        claude_add.sweep(ws, cdir, _log(ws))
        api_keys.sweep(ws)
        got = signins.save_current(ws, cdir)
        kid = api_keys.active(cdir)
        every = [dict(s, current=s["current"] and kid == "") for s in signins.saved(ws, cdir, got["current"])]
        every += api_keys.saved(ws, kid or "")
        note = " ".join(w for w in (got["note"], "" if pool_adopts() else POOL_RESTARTS,
                                    api_keys.FOREIGN if api_keys.foreign(cdir) else "") if w)
        cur = dict(cur, local=True, key=got["current"], blocked=signins.blocked(cdir), note=note,
                   replace=got["replace"], seen=got["seen"], helper=claude_add.helper_in_use(cdir))
        mine = next((s["label"] for s in every if s["current"]), "")
        if cur.get("email") and mine.lower().startswith(cur["email"].lower()):
            cur = dict(cur, shown=mine)  # the saved label names the organisation when two share the email
        if kid != "":
            cur = dict(key_mode(cur, every, kid), replace="", seen="")
    elif rt == "codex":
        api_keys.sweep(ws)
        cur, every = codex_mode(ws, cur, store)
    else:
        every = saved(store, cur["key"])
    return cur, every


def post_menu(ws: Path, args, *, core=None, execute=None, now=time.time, run=subprocess.run, codex_read=None) -> tuple:
    """(what `post` prints, its exit code): the card built, then printed or posted and recorded."""
    global WORKER
    who = WORKER or worker_of_room(ws, args.room or "")
    if who is None:
        return {"status": "failed", "why": "whose DM that room is cannot be told"}, 1
    WORKER = who
    cur, every = menu_state(ws, run=run, codex_read=codex_read)
    others = [s for s in every if not s["current"]]
    try:
        body, card = worker_card(ws, cur, others, args.lead or "") if WORKER else \
            menu_card(cur, others, signed_out=args.signed_out, lead=args.lead or "",
                      retry=args.retry, names=shown_names(every))
    except ac.CardError as e:
        return {"status": "failed", "why": str(e)}, 1
    if args.print:
        return {"body": body, "card": card, "handler": HANDLER}, 0
    room = args.room
    if not room:
        try:
            core = core if core is not None else _core(ws)
            room = _owner_dm(ws, core)
        except Exception as e:  # noqa: BLE001 - no core lane: named, nothing posted
            return {"status": "failed", "why": f"{type(e).__name__}: {e}"}, 1
        if not room:
            return {"status": "failed", "why": "the owner's DM is not known"}, 1
    if WORKER:
        try:
            void_confirm(ws, WORKER)    # a newer card: the confirmation an earlier one asked for is closed
        except OSError as e:
            return {"status": "failed", "why": f"an open confirmation could not be closed ({type(e).__name__})"}, 1
    in_use, listed_others, _ = listed(cur, others, args.signed_out)
    shown = [s["key"] for s in listed_others]
    tag = hashlib.sha256(",".join(shown).encode()).hexdigest()[:12]
    kind = "signed-out" if args.signed_out else "menu"
    reply_to = args.reply_to or ""
    op = getattr(args, "operation_id", "") or f"account-card:{kind}:{ac.send_key(room, reply_to, now)}:{tag}"
    out = _post(ws, room, body, card, op, reply_to=reply_to, core=core, execute=execute)
    if out.get("event_id"):
        try:
            # The account in use is offered too: a tap on it (a client that ignores `disabled`) is told so.
            remember_keys(ws, out["event_id"], ([cur["key"]] if in_use and cur["key"] else []) + shown
                          + ([cur["replace"]] if cur.get("replace") else []), now(), cur.get("seen") or "")
        except OSError as e:
            out["why"] = f"its buttons will not act ({type(e).__name__})"
    return out, 0 if out["status"] == "posted" else 1


def fresh_card(ws: Path, room: str, lead: str, operation_id: str, *, reply_to: str = "", core=None, execute=None,
               now=time.time, run=subprocess.run, codex_read=None) -> dict:
    """Post the account card as it reads now, opening with `lead`. It replaces the earlier card, whose
    taps then act only where this one offers the same."""
    args = argparse.Namespace(room=room, reply_to=reply_to, print=False, signed_out=False, lead=lead, retry=False,
                              operation_id=operation_id)
    return post_menu(ws, args, core=core, execute=execute, now=now, run=run, codex_read=codex_read)[0]


def stale_reply(ws: Path, headers: dict, verdict, *, core=None, execute=None, now=time.time, run=subprocess.run,
                codex_read=None) -> int:
    """The owner's tap on an account card that a newer one replaced, with a pick that card no longer
    offers: never acted on. A "Use" of the account in use is told so; anything else gets the current card."""
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    tap, t = str(headers.get("source_message_id") or ""), now()
    verb = verdict.command.verb if verdict.command and verdict.command.kind == KIND else ""
    try:
        cur, every = menu_state(ws, run=run, codex_read=codex_read)
    except Exception:  # noqa: BLE001 - unreadable: no "already on" claim, the card below says what it can
        cur, every = {}, []
    key = verb if ENTRY_RE.fullmatch(verb) else "-"
    if key != "-" and cur.get("key") == verb and cur.get("signed_in") is not False:
        audit(ws, headers, key, "already_using", t)
        label = shown_names(every).get(verb) or cur.get("shown") or "that account"
        return _emit({"status": "say", "say": already_on(label)})
    audit(ws, headers, key, "refused:stale_card", t)
    posted = fresh_card(ws, room, STALE_LEAD, f"account-card:stale:{ac.send_key(room, tap, now)}", reply_to=event,
                        core=core, execute=execute, now=now, run=run, codex_read=codex_read)
    if posted.get("event_id"):
        return _emit({"status": "say", "say": STALE_LEAD, "event_id": posted["event_id"]})
    return _emit({"status": "say", "say": ac.STALE_CLICK, "card_why": posted.get("why", "")})


# ── a tap ─────────────────────────────────────────────────────────────────────────────────────────

def take_tap(ws: Path, tap: str, now: float) -> bool:
    """Record `tap` (the tap message's id) as acted on; False when it already was. Check and write are
    one transaction under the ledger's lock."""
    from file_lock import locked_file
    from local_record import write_whole
    path = ws.joinpath(*TAPS)
    with locked_file(path.with_name(path.name + ".lock"), create_mode=0o600):
        taps = _read_json(path).get("taps")
        taps = taps if isinstance(taps, dict) else {}
        if tap in taps:
            return False
        taps[tap] = now
        newest = sorted(taps.items(), key=lambda kv: float(kv[1] or 0))[-TAPS_KEPT:]
        write_whole(path, {"taps": dict(newest)})
    return True


def release_tap(ws: Path, tap: str) -> None:
    """Forget `tap` after a start that changed nothing, so the same tap delivered again may act."""
    from file_lock import locked_file
    from local_record import write_whole
    path = ws.joinpath(*TAPS)
    try:
        with locked_file(path.with_name(path.name + ".lock"), create_mode=0o600):
            taps = _read_json(path).get("taps")
            if isinstance(taps, dict) and taps.pop(tap, None) is not None:
                write_whole(path, {"taps": taps})
    except OSError:
        pass


def audit(ws: Path, headers: dict, key: str, outcome: str, now: float, action: str = "switch_account") -> None:
    """One line in the owner-action audit for a "Use" tap: ids and the outcome, never an address or
    message text. A line that cannot be written stops nothing (the cards are the record)."""
    try:
        from hitl import recovery
    except ImportError:
        return
    recovery.audit(ws, {"at": int(now), "card": CARD_ID, "event": str(headers.get("reply_to_event") or ""),
                        "tap": str(headers.get("source_message_id") or ""), "action_id": f"{action}:{key}",
                        "outcome": outcome, "sender": str(headers.get("user_id") or ""),
                        "room": str(headers.get("channel_id") or "")})


def running(ws: Path, now: float) -> dict:
    rec = _read_json(ws.joinpath(*RUNNING))
    return rec if rec.get("attempt") and now - float(rec.get("ts") or 0) < RUNNING_STALE_S else {}


def executing(ws: Path) -> bool:
    """True while a `switch` holds the execution lock."""
    from file_lock import try_lock_fd, unlock_fd
    path = ws.joinpath(*EXEC_LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if try_lock_fd(fd):
            unlock_fd(fd)
            return False
        return True
    finally:
        os.close(fd)


def admit(ws: Path, rec: dict, now: float) -> bool:
    """Record `rec` as the one attempt under way; False when another is running, RECOVERED when the one
    on record had a dead worker. Check and write are one transaction under the record's lock."""
    from file_lock import locked_file
    from local_record import write_whole
    import switch_worker
    with locked_file(ws.joinpath(*RUNNING_LOCK), create_mode=0o600):
        prev, busy = running(ws, now), executing(ws)
        recovered = bool(prev) and not busy and switch_worker.dead(ws.joinpath(*RUNNING), prev["attempt"])
        if (prev or busy) and not recovered:
            return False
        write_whole(ws.joinpath(*RUNNING), rec)
    return RECOVERED if recovered else True


def is_recorded(ws: Path, rec: dict) -> bool:
    from file_lock import locked_file
    with locked_file(ws.joinpath(*RUNNING_LOCK), create_mode=0o600):
        return _read_json(ws.joinpath(*RUNNING)) == rec


def settle(ws: Path, rec: dict) -> None:
    """Clear the record only while it is still exactly this attempt's."""
    from file_lock import locked_file
    with locked_file(ws.joinpath(*RUNNING_LOCK), create_mode=0o600):
        if _read_json(ws.joinpath(*RUNNING)) == rec:
            ws.joinpath(*RUNNING).unlink(missing_ok=True)


def start_switch(ws: Path, room: str, key: str, attempt: str, popen=subprocess.Popen) -> int:
    """Start `switch` in a session of its own, so it outlives the core's restart; its pid."""
    log = ws / "logs" / "account-card.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = ["nohup", sys.executable, str(Path(__file__).resolve()), "--workspace", str(ws), "switch",
            "--room", room, "--key", key, "--attempt", attempt]
    with open(log, "ab") as fh:
        fh.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} account switch ({attempt})\n".encode())
        fh.flush()
        proc = popen(argv, cwd=str(_REPO), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                     start_new_session=True)
    import switch_worker
    switch_worker.note(ws.joinpath(*RUNNING), attempt, int(proc.pid))
    return int(proc.pid)


def runtime_card():
    """The core runtime card's module (skills/runtime-switch), loaded once."""
    mod = sys.modules.get("runtime_card")
    if mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("runtime_card", RUNTIME_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["runtime_card"] = mod
        spec.loader.exec_module(mod)
    return mod


def cmd_reply(ws: Path, args, *, core=None, execute=None, popen=subprocess.Popen, now=time.time,
              run=subprocess.run, codex_read=None) -> int:
    try:
        headers, said = ac.reply_words(Path(args.task_file).read_text(encoding="utf-8"))
    except OSError as e:
        return _emit({"status": "refused", "why": f"the task file is unreadable ({type(e).__name__})"}, 2)
    import card_tap_outcome
    told = card_tap_outcome.owned_elsewhere(ws, Path(args.task_file).stem)
    if told is not None:    # the task watcher already ran this tap: its outcome, never a second run
        return _emit({"status": "say", "say": told})
    global WORKER
    who = WORKER or worker_of_room(ws, str(headers.get("channel_id") or ""))
    if who is None:
        return _emit({"status": "refused", "say": WORKER_UNKNOWN}, 2)
    WORKER = who
    try:
        core = core if core is not None else _core(ws)
    except Exception:  # noqa: BLE001 - a card records its own lane; only one without it needs the core's owner
        core = {}
    verdict = ac.click_verdict(headers, said, ws, ac.lane_owner(ws, str(core.get("owner_mxid") or "")))
    # A worker's card is answered only as that worker, on its own connection: never by the core's path.
    if (not WORKER and workers_tap(headers, verdict.command)) or (WORKER and (
            not core.get("instance") or (verdict.lane and verdict.lane != core["instance"]))):
        return _emit({"status": "refused", "say": WORKER_UNKNOWN}, 2)
    other = ac.click_answer(verdict, said, (KIND, INPUT_KIND, RUNTIME_KIND))
    if other is not None and other.get("stale") and other["card"] in (KIND, INPUT_KIND, RUNTIME_KIND):
        return stale_reply(ws, headers, verdict, core=core or None, execute=execute, now=now, run=run,
                           codex_read=codex_read)
    if other is not None:
        return _emit(other, 1)
    verb = verdict.command.verb
    if WORKER:
        # A worker's card acts only on the taken confirmation of a switch to a saved sign-in of the shared folder.
        done, verb = worker_tap(ws, headers, verdict.command, core=core or None, execute=execute, now=now)
        if done is not None:
            return done
        return local_pick(ws, headers, verb, claude_core_dir(), now(), core=core, execute=execute, now=now,
                          popen=popen, run=run)
    if verdict.command.kind == RUNTIME_KIND:
        # A pick in the "Runs on" row: the core runtime card's own command, acted on by that card's handler.
        return runtime_card().cmd_reply(ws, args, core=core or None, execute=execute, popen=popen, now=now,
                                        run=run, codex_read=codex_read)
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    if verdict.command.target != TARGET:
        return _emit({"status": "refused", "say": GONE}, 2)
    if runtime() != "codex":
        cdir = claude_core_dir()
        if cdir is not None and not core_consumer(cdir):
            claude_add.sweep(ws, cdir, _log(ws))
            if verb in (ADD, SIGNIN) or ADD_VERB_RE.fullmatch(verb):
                return add_reply(ws, headers, verb, cdir, core=core, execute=execute, popen=popen, now=now, run=run)
            if verb == KEY_ADD or KEY_VERB_RE.fullmatch(verb):
                return key_reply(ws, headers, verb, cdir, core=core, execute=execute, now=now, run=run)
    elif verb == KEY_ADD or KEY_VERB_RE.fullmatch(verb):
        return key_reply(ws, headers, verb, None, core=core, execute=execute, now=now, run=run, provider=codex_keys.KIND,
                         codex_read=codex_read)
    if verb in (ADD, SIGNIN):
        words = (f"Adding an account needs the computer that runs the core. There, open {SETTINGS} "
                 "Then ask me for the account card again.")
        body, card = notice_card("info", "In Settings", words)
        op = f"account-card:add:{ac.send_key(room, str(headers.get('source_message_id') or ''), now)}"
        posted = _post(ws, room, body, card, op, reply_to=event, core=core or None,
                       execute=execute)
        return _emit({"status": "say", "say": words, **({"event_id": posted["event_id"]} if posted.get("event_id") else {})})
    t = now()
    key = verb if KEY_RE.fullmatch(verb) else "-"
    if runtime() != "codex":
        cdir = claude_core_dir()
        if not core_consumer(cdir):
            return local_pick(ws, headers, verb, cdir, t, core=core, execute=execute, now=now, popen=popen, run=run)
        return claude_pick(ws, headers, verb, cdir, t, core=core, execute=execute, popen=popen, run=run)
    if verb.startswith(FORGET + api_keys.PREFIX):
        return codex_forget(ws, headers, verb[len(FORGET):], t, core=core, execute=execute, now=now)
    kentry = codex_keys.entry(ws, verb[len(api_keys.PREFIX):]) if verb.startswith(api_keys.PREFIX) else None
    key = verb if ENTRY_RE.fullmatch(verb) else "-"
    store = store_dir()
    if store is None and store_unsettled():
        audit(ws, headers, key, "refused:data_dir_moving", t)
        return _emit({"status": "refused", "say": UNSETTLED}, 2)
    if not ENTRY_RE.fullmatch(verb) or verb not in offered_keys(ws, event) or \
            (store is None if not verb.startswith(api_keys.PREFIX) else kentry is None):
        audit(ws, headers, key, "refused:gone", t)
        return _emit({"status": "refused", "say": GONE}, 2)
    if kentry is None and _saved_auth(store, verb) is None:
        audit(ws, headers, key, "refused:old_card" if _old_card_key(store, verb) else "refused:gone", t)
        return _emit({"status": "refused", "say": OLD_CARD if _old_card_key(store, verb) else GONE}, 2)
    cur, _ = codex_mode(ws, current("codex", run=run, codex_read=codex_read), store)
    if cur.get("credential") == "unknown":
        audit(ws, headers, key, "refused:unknown_credential", t)
        return _emit({"status": "refused", "say": UNKNOWN_CODEX_CREDENTIAL}, 2)
    label = api_keys.label_of(kentry) if kentry else shown_names(saved(store)).get(verb) or "that account"
    if cur["key"] == verb:
        audit(ws, headers, key, "already_using", t)
        return _emit({"status": "say", "say": already_on(label)})
    tap = str(headers.get("source_message_id") or "")
    attempt = f"{int(t)}-{secrets.token_hex(4)}"
    rec = {"attempt": attempt, "key": verb, "room": room, "ts": t}
    try:
        if tap and not take_tap(ws, tap, t):
            audit(ws, headers, key, "refused:tap_acted_on", t)
            return _emit({"status": "say", "say": ACTED})
        admitted = admit(ws, rec, t)
        if not admitted:
            audit(ws, headers, key, "busy", t)
            return _emit({"status": "say", "say": BUSY})
    except OSError as e:
        release_tap(ws, tap)
        audit(ws, headers, key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't start the switch. Nothing changed.",
                      "why": type(e).__name__}, 1)
    say = (f"{STOPPED} {in_use_words(cur)} " if admitted == RECOVERED else "") + (
        f"Switching the core to {label}. It restarts once this turn has finished; I'll confirm here when it is back.")
    body, card = notice_card("pending", "Switching", say)
    posted = _post(ws, room, body, card, f"account-card:{attempt}:switching", reply_to=event, core=core or None,
                   execute=execute)
    try:
        pid = start_switch(ws, room, verb, attempt, popen)
    except OSError as e:
        settle(ws, rec)
        release_tap(ws, tap)
        audit(ws, headers, key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't start the switch. Nothing changed.",
                      "why": f"{type(e).__name__}: {e}"}, 1)
    audit(ws, headers, key, "started", t)
    out = {"status": "started", "attempt": attempt, "pid": pid, "say": say}
    out.update({"event_id": posted["event_id"]} if posted.get("event_id") else {"card_why": posted.get("why", "")})
    return _emit(out)


# ── a self-run Claude core's pick, switched here through the Keychain ──────────────────────────────

def local_pick(ws: Path, headers: dict, verb: str, cdir: Optional[Path], t: float, *, core=None, execute=None,
               now=time.time, popen=subprocess.Popen, run=subprocess.run) -> int:
    """A "Use", "Forget" or "Replace saved sign-in" tap on a Claude core no desktop switches: done here
    at once, no restart, and its outcome posted under the card."""
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    act = next((a for a in (FORGET, REPLACE) if verb.startswith(a)), "")
    key = verb[len(act):]
    every = (signins.saved(ws, cdir) + api_keys.saved(ws)) if cdir is not None else []
    names = shown_names(every)
    audit_key = key if ENTRY_RE.fullmatch(key) else "-"
    is_key = key.startswith(api_keys.PREFIX)
    if cdir is None or not ENTRY_RE.fullmatch(key) or key not in offered_keys(ws, event) or key not in names \
            or (is_key and act == REPLACE):
        audit(ws, headers, audit_key, "refused:gone", t)
        return _emit({"status": "refused", "say": GONE}, 2)
    tap = str(headers.get("source_message_id") or "")
    try:
        if tap and not take_tap(ws, tap, t):
            audit(ws, headers, audit_key, "refused:tap_acted_on", t)
            return _emit({"status": "say", "say": ACTED})
    except OSError as e:
        audit(ws, headers, audit_key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't act on that tap. Nothing changed.",
                      "why": type(e).__name__}, 1)
    kid = key[len(api_keys.PREFIX):] if is_key else ""
    leaving = not is_key and bool(api_keys.in_use(cdir))
    if act == FORGET:
        ok, words = api_keys.forget(ws, cdir, kid) if is_key else signins.forget(ws, cdir, key)
        outcome, state, status = ("forgot" if ok else "refused:forget"), ("done" if ok else "error"), \
            ("Forgotten" if ok else "Kept")
    elif act == REPLACE:
        ok, words = signins.replace(ws, cdir, key, offered_seen(ws, event))
        outcome, state, status = ("replaced" if ok else "refused:replace"), ("done" if ok else "error"), \
            ("Saved" if ok else "Not saved")
    elif is_key:
        ok, words = api_keys.use(ws, cdir, kid)
        if ok is None:
            release_tap(ws, tap)
            audit(ws, headers, audit_key, "already_using", t)
            return _emit({"status": "say", "say": already_on(names[key])})
        unknown = not ok and words.startswith(api_keys.UNCONFIRMED)
        outcome, state, status = ("switched" if ok else "unknown" if unknown else "failed"), \
            ("done" if ok else "info" if unknown else "error"), \
            ("Switched" if ok else "Not confirmed" if unknown else "Not switched")
    elif api_keys.foreign(cdir):
        ok, words, outcome, state, status = False, api_keys.FOREIGN, "refused:foreign_helper", "error", "Not switched"
    elif not pool_adopts() and not (leaving and signins.current_key(cdir) == key):
        ok, words, outcome, state, status = False, POOL_RESTARTS, "refused:pool_restarts", "error", "Not switched"
    else:
        ok, words = signins.switch(ws, cdir, key)
        moved = False
        if leaving and ok is not False:
            ok, words, moved = leave_key(cdir, names[key], ok, words)
        if ok is None:
            release_tap(ws, tap)
            audit(ws, headers, audit_key, "already_using", t)
            if words.startswith(signins.IN_USE_UNSAVED.split("{")[0]):
                # A fresh card carries the "Replace saved sign-in" button the words point to.
                posted = fresh_card(ws, room, words, f"account-card:local:{ac.send_key(room, tap, now)}:card",
                                    reply_to=event, core=core or None, execute=execute, now=now, run=run)
                if posted.get("event_id"):
                    return _emit({"status": "say", "say": words, "event_id": posted["event_id"]})
                return _emit({"status": "say", "say": f"{already_on(names[key])} {NO_FRESH_CARD}",
                              "card_why": posted.get("why", "")})
            return _emit({"status": "say", "say": already_on(names[key])})
        moved = moved if leaving else bool(ok)
        if ok and moved:
            words += WORKERS_FOLLOW if start_moves(ws, popen) is not None else ""
        outcome, state, status = ("switched" if ok else "failed"), ("done" if ok else "error"), \
            ("Switched" if ok else "Not switched")
    if not ok:
        release_tap(ws, tap)
    audit(ws, headers, audit_key, outcome, t)
    op = f"account-card:local:{ac.send_key(room, tap, now)}"
    posted = {}
    if ok and not act:
        # A confirmed switch: the outcome opens a fresh card naming the account now in use, which replaces the tapped one.
        posted = fresh_card(ws, room, words, op + ":card", reply_to=event, core=core or None, execute=execute,
                            now=now, run=run)
    if not posted.get("event_id"):
        body, card = notice_card(state, status, words)
        posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
    out = {"status": "done" if ok else "refused", "say": words}
    out.update({"event_id": posted["event_id"]} if posted.get("event_id") else {"card_why": posted.get("why", "")})
    return _emit(out, 0 if ok else 1)


def leave_key(cdir: Path, label: str, ok, words: str) -> tuple:
    """(ok, words, moved) once the folder holds `label`'s sign-in (`ok` True: just switched; None: it was
    already): our API key helper taken out of the core's settings, so that sign-in applies again."""
    try:
        api_keys.leave(cdir)
    except (OSError, ValueError) as e:
        held = f"{label}'s sign-in is in the core's folder" if ok else f"The core's folder is on {label}"
        return False, (f"{held}, but I couldn't take the API key out of the core's settings ({type(e).__name__}), "
                       "so sessions still use the API key. Ask me for the account card to check."), False
    if ok is None:
        return True, f"Switched to {label}. {signins.ADOPT}", False
    return True, words, True


# ── a self-run Claude core's "Add account…" (claude_add.py) ──────────────────────────────────────

ADD_CARD_ID = "core-account-add"
ADD_VERB_RE = re.compile(r"(code|cancel)\.([0-9a-f]{16})")
SUBMIT_WORDS, CANCEL_WORDS = "Submit code", "Cancel"
SIGN_IN_TEXT = ("Open the sign-in page and sign in with the Claude account you want to add. Then paste the code it "
                "shows into the box below and tap Submit code. The box is encrypted: only this core can read the "
                "code, and it never appears in the chat. The code works once. Adding an account doesn't switch the "
                "core.")
RENEW_TEXT = ("Open the sign-in page and sign in with the Claude account the core should use. Then paste the code "
              "it shows into the box below and tap Submit code. The box is encrypted: only this core can read the "
              "code, and it never appears in the chat. The code works once. The core uses the new sign-in from its "
              "next request.")
# What a client that cannot draw the card shows: never an invitation to send the code as text.
SIGN_IN_FALLBACK = "Sign in on the computer that runs the core: this app can't send a sign-in code encrypted."
NOT_SHOWN = "I couldn't show the sign-in card, so I ended the sign-in. Nothing changed."
NOT_SHOWN_AGAIN = ("I couldn't show the new sign-in card, so I ended that sign-in; the earlier one is ended too. "
                   "Nothing changed. Tap Add account… to start again.")
ALREADY_ENDED = "That sign-in already ended. Nothing changed in the core."


def _log(ws: Path):
    """A line-writer to the card's log; it never raises and is never given a code or token."""
    def log(*parts) -> None:
        try:
            path = ws / "logs" / "account-card.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(str(p) for p in parts)}\n")
        except OSError:
            pass
    return log


def _title(renew: bool) -> str:
    return SIGNIN_WORDS if renew else "Add account"


def add_card(state: str, status: str, words: str, renew: bool = False) -> tuple:
    """The add's outcome, under the code card's own id so it takes that card's place."""
    return ac.build(ADD_CARD_ID, state, title=_title(renew), avatar_=ac.avatar(initial="A"), status=status,
                    text=words, body=words)


def code_card(link: str, nonce: str, seal: dict, expires_at: float, renew: bool = False) -> tuple:
    return ac.build(ADD_CARD_ID, "pending", title=_title(renew), avatar_=ac.avatar(initial="A"),
                    body=SIGN_IN_FALLBACK, text=RENEW_TEXT if renew else SIGN_IN_TEXT,
                    expires_at_ms=int(expires_at * 1000),
                    input_={"name": claude_add.CODE_INPUT, "label": "Sign-in code",
                            "hint": "The code the sign-in page shows",
                            "pattern": "^(?:%s)$" % claude_add.CODE_WORDS, "seal": seal},
                    buttons=[ac.button("Open sign-in page", "url", url=link),
                             ac.button(SUBMIT_WORDS, "reply", style="primary", reply=SUBMIT_WORDS, uses_input=True,
                                       command=ac.reply(INPUT_KIND, TARGET, f"code.{nonce}")),
                             ac.button(CANCEL_WORDS, "reply", style="secondary", reply=CANCEL_WORDS,
                                       command=ac.reply(INPUT_KIND, TARGET, f"cancel.{nonce}"))])


def add_reply(ws: Path, headers: dict, verb: str, cdir: Path, *, core=None, execute=None, popen=subprocess.Popen,
              now=time.time, run=subprocess.run) -> int:
    """"Add account…", "Sign in again", "Submit code" or "Cancel" on a self-run Claude core: a new sign-in saved,
    never used; a Sign in again's is also put in the core's folder."""
    room, event, t = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or ""), now()
    log = _log(ws)
    if verb in (ADD, SIGNIN):
        renew = verb == SIGNIN
        action = "sign_in" if renew else "add_account"
        try:
            got = claude_add.begin(ws, cdir, log=log, renew=renew)
        except claude_add.Refused as e:
            audit(ws, headers, "-", "refused", t, action=action)
            body, card = notice_card("error", "Not started", str(e))
            tap = str(headers.get("source_message_id") or "")
            posted = _post(ws, room, body, card, f"account-card:add:{ac.send_key(room, tap, now)}", reply_to=event,
                           core=core or None, execute=execute)
            return _emit({"status": "refused", "say": str(e), **_where(posted)}, 1)
        nonce, old = got["nonce"], got.get("replaced") or {}
        if old.get("event"):
            body, card = add_card("expired", "Replaced", claude_add.REPLACED)
            gone = _post(ws, room, body, card, f"account-card:add-outcome:{old['nonce']}", reply_to=old["event"],
                         core=core or None, execute=execute)
            if gone.get("why"):
                log(f"add: the replaced card was not updated ({gone['why']})")
        try:
            body, card = code_card(got["link"], nonce, got["seal"], t + claude_add.handoff.LOGIN_WAIT_S, renew)
            posted = _post(ws, room, body, card, f"account-card:add:{nonce}", reply_to=event, core=core or None,
                           execute=execute)
        except ac.CardError as e:
            posted = {"status": "failed", "why": str(e)}
        if not posted.get("event_id") or posted.get("why"):
            claude_add.end(ws, cdir, nonce, log)
            audit(ws, headers, "-", "failed", t, action=action)
            return _emit({"status": "failed", "say": NOT_SHOWN_AGAIN if old else NOT_SHOWN,
                          "why": posted.get("why", "")}, 1)
        claude_add.remember_card(ws, nonce, posted["event_id"])
        try:
            start_add_watch(ws, room, nonce, posted["event_id"], popen)
        except OSError as e:
            log(f"add: no watch on the sign-in ({type(e).__name__}); the next card cleans it up")
        audit(ws, headers, "-", "started", t, action=action)
        return _emit({"status": "started", "say": RENEW_TEXT if renew else SIGN_IN_TEXT, "event_id": posted["event_id"]})
    kind, nonce = ADD_VERB_RE.fullmatch(verb).groups()
    op = f"account-card:add-outcome:{nonce}"
    d = claude_add.paths(ws)[0]
    renew = claude_add.waiting_nonce(d) == nonce and claude_add.renewing(d)
    action = "sign_in" if renew else "add_account"
    if kind == "cancel":
        if not claude_add.end(ws, cdir, nonce, log):
            audit(ws, headers, "-", "refused:ended", t, action=action)
            body, card = notice_card("info", "Ended", ALREADY_ENDED)
            posted = _post(ws, room, body, card, op + ":late", reply_to=event, core=core or None, execute=execute)
            return _emit({"status": "say", "say": ALREADY_ENDED, **_where(posted)})
        audit(ws, headers, "-", "cancelled", t, action=action)
        body, card = add_card("expired", "Cancelled", claude_add.CANCELLED, renew)
        posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
        return _emit({"status": "done", "say": claude_add.CANCELLED, **_where(posted)})
    got = claude_add.give(ws, cdir, nonce, ac.card_click(headers) or {}, log=log)
    audit(ws, headers, got.get("key") or "-", got["outcome"], t, action=action)
    if got["outcome"] == "stale":
        body, card = notice_card("error", "Not used", got["words"])
        posted = _post(ws, room, body, card, op + ":late", reply_to=event, core=core or None, execute=execute)
        return _emit({"status": "refused", "say": got["words"], **_where(posted)}, 1)
    if got["outcome"] in ("renewed", "saved"):
        done = got["outcome"] == "renewed"
        body, card = add_card("done" if done else "error", "Signed in" if done else "Not in use", got["words"], True)
        posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
        return _emit({"status": "done" if done else "refused", "say": got["words"], **_where(posted)}, 0 if done else 1)
    added = got["outcome"] == "added"
    body, card = add_card("done" if added else "error", "Added" if added else "Not added", got["words"], renew)
    posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
    out = {"status": "done" if added else "refused", "say": got["words"], **_where(posted)}
    if added:
        menu, _ = post_menu(ws, argparse.Namespace(room=room, reply_to="", print=False, signed_out=False, lead="",
                                                  retry=False), core=core or None, execute=execute, now=now, run=run)
        out["menu"] = {k: menu[k] for k in ("status", "event_id", "why") if k in menu}
    return _emit(out, 0 if added else 1)


# ── a self-run Claude core's "Add API key…" (claude_api_keys.py) ─────────────────────────────────

KEY_CARD_ID = "core-account-add-key"
SAVE_KEY_WORDS = "Save key"
KEY_TEXT = ("Paste an Anthropic API key (it starts with sk-ant-) into the box below and tap Save key. To name it, "
            "add a space and a name after the key. The box is encrypted: only this core can read it, and the key "
            "never appears in the chat. The card shows only its last 4 characters. Saving a key doesn't switch "
            "the core.")
KEY_FALLBACK = "This app can't send a key encrypted, so a key can't be added from here. Never paste a key in the chat."
KEY_NOT_SHOWN = "I couldn't show the key box, so I closed it. Nothing changed."
KEY_ENDED = "That box is already closed. Nothing changed in the core."
# A Codex core's box: its own card id, so a value sealed for one provider's box never opens in the other's.
CODEX_KEY_CARD_ID = "core-account-add-openai-key"
CODEX_KEY_TEXT = ("Paste an OpenAI API key (it starts with sk-) into the box below and tap Save key. To name it, add a "
                  "space and a name after the key. The box is encrypted: only this core can read it, and the key never "
                  "appears in the chat. The card shows only its last 4 characters. Saving a key doesn't switch the "
                  "core; using it restarts the core.")


def _box(provider) -> tuple:
    """(card id, words, input label, hint, value pattern) of `provider`'s key box."""
    if provider is codex_keys.KIND:
        return (CODEX_KEY_CARD_ID, CODEX_KEY_TEXT, "OpenAI API key", "sk-…, then optionally a space and a name",
                codex_keys.VALUE_WORDS)
    return KEY_CARD_ID, KEY_TEXT, "Anthropic API key", "sk-ant-…, then optionally a space and a name", api_keys.VALUE_WORDS


def key_card(nonce: str, seal: dict, expires_at: float, provider=None) -> tuple:
    card_id, text, label, hint, pattern = _box(provider)
    return ac.build(card_id, "pending", title="Add API key", avatar_=ac.avatar(initial="A"),
                    body=KEY_FALLBACK, text=text, expires_at_ms=int(expires_at * 1000),
                    input_={"name": api_keys.KEY_INPUT, "label": label, "hint": hint,
                            "pattern": "^(?:%s)$" % pattern, "seal": seal},
                    buttons=[ac.button(SAVE_KEY_WORDS, "reply", style="primary", reply=SAVE_KEY_WORDS, uses_input=True,
                                       command=ac.reply(INPUT_KIND, TARGET, f"apikey-save.{nonce}")),
                             ac.button(CANCEL_WORDS, "reply", style="secondary", reply=CANCEL_WORDS,
                                       command=ac.reply(INPUT_KIND, TARGET, f"apikey-cancel.{nonce}"))])


def key_reply(ws: Path, headers: dict, verb: str, cdir: Optional[Path], *, core=None, execute=None, now=time.time,
              run=subprocess.run, provider=None, codex_read=None) -> int:
    """"Add API key…", "Save key" or "Cancel" on a self-run Claude core (`provider` None) or a Codex core
    (codex_api_keys.KIND): a key saved, never put in use."""
    room, event, t = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or ""), now()
    tap = str(headers.get("source_message_id") or "")
    card_id, text = _box(provider)[:2]
    if verb == KEY_ADD:
        try:
            got = api_keys.begin(ws)
        except api_keys.Refused as e:
            audit(ws, headers, "-", "refused", t, action="add_api_key")
            body, card = notice_card("error", "Not started", str(e))
            posted = _post(ws, room, body, card, f"account-card:add-key:{ac.send_key(room, tap, now)}",
                           reply_to=event, core=core or None, execute=execute)
            return _emit({"status": "refused", "say": str(e), **_where(posted)}, 1)
        nonce = got["nonce"]
        try:
            body, card = key_card(nonce, got["seal"], t + api_keys.ADD_TTL_S, provider)
            posted = _post(ws, room, body, card, f"account-card:add-key:{nonce}", reply_to=event,
                           core=core or None, execute=execute)
        except ac.CardError as e:
            posted = {"status": "failed", "why": str(e)}
        if not posted.get("event_id") or posted.get("why"):
            api_keys.end(ws, nonce)
            audit(ws, headers, "-", "failed", t, action="add_api_key")
            return _emit({"status": "failed", "say": KEY_NOT_SHOWN, "why": posted.get("why", "")}, 1)
        audit(ws, headers, "-", "started", t, action="add_api_key")
        return _emit({"status": "started", "say": text, "event_id": posted["event_id"]})
    kind, nonce = KEY_VERB_RE.fullmatch(verb).groups()
    op = f"account-card:add-key-outcome:{nonce}"
    if kind == "cancel":
        if not api_keys.end(ws, nonce):
            audit(ws, headers, "-", "refused:ended", t, action="add_api_key")
            body, card = notice_card("info", "Ended", KEY_ENDED)
            posted = _post(ws, room, body, card, op + ":late", reply_to=event, core=core or None, execute=execute)
            return _emit({"status": "say", "say": KEY_ENDED, **_where(posted)})
        audit(ws, headers, "-", "cancelled", t, action="add_api_key")
        body, card = ac.build(card_id, "expired", title="Add API key", avatar_=ac.avatar(initial="A"),
                              status="Cancelled", text=api_keys.CANCELLED, body=api_keys.CANCELLED)
        posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
        return _emit({"status": "done", "say": api_keys.CANCELLED, **_where(posted)})
    got = api_keys.give(ws, nonce, ac.card_click(headers) or {}, card_id, provider)
    audit(ws, headers, got.get("key") or "-", got["outcome"], t, action="add_api_key")
    if got["outcome"] == "stale":
        body, card = notice_card("error", "Not used", got["words"])
        posted = _post(ws, room, body, card, op + ":late", reply_to=event, core=core or None, execute=execute)
        return _emit({"status": "refused", "say": got["words"], **_where(posted)}, 1)
    added = got["outcome"] == "added"
    body, card = ac.build(card_id, "done" if added else "error", title="Add API key",
                          avatar_=ac.avatar(initial="A"), status="Saved" if added else "Not saved",
                          text=got["words"], body=got["words"])
    posted = _post(ws, room, body, card, op, reply_to=event, core=core or None, execute=execute)
    out = {"status": "done" if added else "refused", "say": got["words"], **_where(posted)}
    if added:
        menu, _ = post_menu(ws, argparse.Namespace(room=room, reply_to="", print=False, signed_out=False, lead="",
                                                  retry=False), core=core or None, execute=execute, now=now, run=run,
                            codex_read=codex_read)
        out["menu"] = {k: menu[k] for k in ("status", "event_id", "why") if k in menu}
    return _emit(out, 0 if added else 1)


def codex_forget(ws: Path, headers: dict, key: str, t: float, *, core=None, execute=None, now=time.time) -> int:
    """"Forget" on a Codex core's saved API key: removed at once, never the one its `auth.json` holds."""
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    audit_key = key if ENTRY_RE.fullmatch(key) else "-"
    kid = key[len(api_keys.PREFIX):]
    if not ENTRY_RE.fullmatch(key) or key not in offered_keys(ws, event) or codex_keys.entry(ws, kid) is None:
        audit(ws, headers, audit_key, "refused:gone", t)
        return _emit({"status": "refused", "say": GONE}, 2)
    tap = str(headers.get("source_message_id") or "")
    try:
        if tap and not take_tap(ws, tap, t):
            audit(ws, headers, audit_key, "refused:tap_acted_on", t)
            return _emit({"status": "say", "say": ACTED})
    except OSError as e:
        audit(ws, headers, audit_key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't act on that tap. Nothing changed.",
                      "why": type(e).__name__}, 1)
    import codex_account
    try:
        home = codex_home()
    except codex_account.NoHome:
        home = _seat_home()
    ok, words = codex_keys.forget(ws, home, kid)
    if not ok:
        release_tap(ws, tap)
    audit(ws, headers, audit_key, "forgot" if ok else "refused:forget", t)
    body, card = notice_card("done" if ok else "error", "Forgotten" if ok else "Kept", words)
    posted = _post(ws, room, body, card, f"account-card:forget:{ac.send_key(room, tap, now)}", reply_to=event,
                   core=core or None, execute=execute)
    return _emit({"status": "done" if ok else "refused", "say": words, **_where(posted)}, 0 if ok else 1)


def _where(posted: dict) -> dict:
    return {"event_id": posted["event_id"]} if posted.get("event_id") else {"card_why": posted.get("why", "")}


def start_add_watch(ws: Path, room: str, nonce: str, event: str, popen=subprocess.Popen) -> int:
    """Start `add-watch` in a session of its own: it tells the owner when the sign-in ends unfinished."""
    log = ws / "logs" / "account-card.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = ["nohup", sys.executable, str(Path(__file__).resolve()), "--workspace", str(ws), "add-watch",
            "--room", room, "--nonce", nonce, "--event", event]
    with open(log, "ab") as fh:
        proc = popen(argv, cwd=str(ws), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                     start_new_session=True)
    return int(proc.pid)


def cmd_add_watch(ws: Path, args, *, core=None, execute=None, sleep=time.sleep, clock=time.time) -> int:
    cdir = claude_core_dir()
    got = claude_add.watch(ws, cdir, args.nonce, sleep=sleep, clock=clock, log=_log(ws))
    if got["outcome"] == "gone":
        return _emit({"status": "gone"})
    body, card = add_card("expired", "Ended", got["words"], bool(got.get("renew")))
    posted = _post(ws, args.room, body, card, f"account-card:add-outcome:{args.nonce}", reply_to=args.event,
                   core=core, execute=execute)
    return _emit({"status": got["outcome"], "say": got["words"], **_where(posted)})


# ── a Claude core's pick, switched by the desktop ─────────────────────────────────────────────────

def claude_pick(ws: Path, headers: dict, verb: str, cdir: Path, t: float, *, core=None, execute=None,
                popen=subprocess.Popen, run=subprocess.run) -> int:
    """A "Use" tap on a Claude core whose folder the desktop watches: the request left there for the
    desktop, "switching" posted, and `await-core` started detached to tell the outcome."""
    room, event = str(headers.get("channel_id") or ""), str(headers.get("reply_to_event") or "")
    key = verb if KEY_RE.fullmatch(verb) else "-"
    cur = current("claude", run=run)
    every = claude_saved(cur["email"])
    names = shown_names(every)
    if not KEY_RE.fullmatch(verb) or verb not in offered_keys(ws, event) or verb not in names:
        audit(ws, headers, key, "refused:gone", t)
        return _emit({"status": "refused", "say": GONE}, 2)
    label = names[verb]
    if any(s["current"] and s["key"] == verb for s in every):
        audit(ws, headers, key, "already_using", t)
        return _emit({"status": "say", "say": already_on(label)})
    tap = str(headers.get("source_message_id") or "")
    nonce = str(uuid.uuid4())
    try:
        if tap and not take_tap(ws, tap, t):
            audit(ws, headers, key, "refused:tap_acted_on", t)
            return _emit({"status": "say", "say": ACTED})
        if core_claims(cdir):
            raise FileExistsError(REQUEST)
        write_core_request(cdir, verb, nonce, t)
    except FileExistsError:
        release_tap(ws, tap)
        audit(ws, headers, key, "busy", t)
        return _emit({"status": "say", "say": WAITING})
    except OSError as e:
        release_tap(ws, tap)
        audit(ws, headers, key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't start the switch. Nothing changed.",
                      "why": type(e).__name__}, 1)
    say = f"Switching the core to {label}… the core restarts once; I'll confirm here."
    body, card = notice_card("pending", "Switching", say)
    posted = _post(ws, room, body, card, f"account-card:{nonce}:switching", reply_to=event, core=core or None,
                   execute=execute)
    try:
        pid = start_watch(ws, room, verb, nonce, popen)
    except OSError as e:
        if not withdraw_core_request(cdir, nonce):
            # Claimed (or answered) already: the request stays for the app and the tap stays taken.
            audit(ws, headers, key, "unknown:watch_failed", t)
            return _emit({"status": "unknown", "say": WATCH_UNKNOWN, "why": f"{type(e).__name__}: {e}"}, 1)
        release_tap(ws, tap)
        audit(ws, headers, key, "failed", t)
        return _emit({"status": "failed", "say": "I couldn't start the switch. Nothing changed.",
                      "why": f"{type(e).__name__}: {e}"}, 1)
    audit(ws, headers, key, "requested", t)
    out = {"status": "started", "nonce": nonce, "pid": pid, "say": say}
    out.update({"event_id": posted["event_id"]} if posted.get("event_id") else {"card_why": posted.get("why", "")})
    return _emit(out)


def start_watch(ws: Path, room: str, key: str, nonce: str, popen=subprocess.Popen) -> int:
    """Start `await-core` in a session of its own, so it outlives the core's restart; its pid."""
    log = ws / "logs" / "account-card.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = ["nohup", sys.executable, str(Path(__file__).resolve()), "--workspace", str(ws), "await-core",
            "--room", room, "--key", key, "--nonce", nonce]
    with open(log, "ab") as fh:
        fh.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} core account request ({nonce})\n".encode())
        fh.flush()
        proc = popen(argv, cwd=str(_REPO), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                     start_new_session=True)
    return int(proc.pid)


def told(result: dict, label: str) -> tuple:
    """(state, words) of the desktop's answer; its own label (an email) named when it gives one."""
    name = masked_label(str(result.get("label") or "")) or label
    if result.get("ok") is True:
        if result.get("verified") is True:
            return "done", f"Now using {name}."
        return "info", f"Switched to {name}; not yet confirmed."
    why = " ".join(str(result.get("error") or "the app did not say why").split())[:300]
    return "error", f"Could not switch: {why}"


def await_core(cdir: Path, nonce: str, label: str, *, sleep=time.sleep, clock=time.time) -> tuple:
    """(state, words): the desktop's answer to request `nonce` in `cdir`, its receipt left in place for the
    caller to remove once that answer is told. A request still unclaimed after UNCLAIMED_S is withdrawn; a
    claim unanswered after CLAIMED_GIVE_UP_S is told as not known."""
    claim = cdir / (CLAIMED % nonce)
    start, seen = clock(), False
    while True:
        answer = receipt(cdir, nonce)
        if answer:
            return told(answer, label)
        seen = seen or claim.exists()
        waited = clock() - start
        if not seen and waited >= UNCLAIMED_S:
            if withdraw_core_request(cdir, nonce):
                return "error", UNCLAIMED
            seen = True  # claimed (or answered) meanwhile: its answer is read on the next look
        if waited >= CLAIMED_GIVE_UP_S:
            return "info", UNTOLD
        sleep(WATCH_POLL_S)


def receipt(cdir: Path, nonce: str) -> dict:
    """The desktop's answer to request `nonce`, {} while there is none of the contract's shape."""
    answer = _read_json(cdir / (RESULT % nonce))
    return answer if answer.get("nonce") == nonce and isinstance(answer.get("ok"), bool) else {}


def _tell(ws: Path, room: str, state: str, words: str, op: str, *, core, execute, sleep) -> dict:
    status = {"done": "Switched", "info": "Switched" if words != UNTOLD else "Not known"}.get(state, "Not switched")
    body, card = notice_card(state, status, words)
    out = {"status": "failed"}
    for i in range(SETTLE_TRIES):
        out = _post(ws, room, body, card, op, core=core, execute=execute)
        if out["status"] == "posted" or i + 1 == SETTLE_TRIES:
            return out
        sleep(SETTLE_PAUSE_S)
    return out


def pool_adopts() -> bool:
    """Whether a sign-in changed in place moves no worker by restart: no pool installed, or one whose
    account move adopts it (its `adopts`); the sweep runs that move after any change, tapped or not."""
    try:
        return "\ndef adopts(" in MOVE_SCRIPT.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError):
        return False


def start_moves(ws: Path, popen=subprocess.Popen) -> Optional[int]:
    """Start the pool's move of the workers on the core's folder, detached; its pid, None without a pool.
    It keeps one card of where each session is (pool_account_move)."""
    if not MOVE_SCRIPT.is_file():
        return None
    log = ws / "logs" / "account-move.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as fh:
            proc = popen([sys.executable, str(MOVE_SCRIPT), "--workspace", str(ws), "--repo", str(_REPO), "follow"],
                         cwd=str(_REPO), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                         start_new_session=True)
    except OSError:
        return None
    return int(proc.pid)


def tap_refusal(ws: Path, cdir: Optional[Path], now: float) -> str:
    """Why a "Use" tap would not switch this core in place now: '' when it would, limit_switch.SWITCH_BUSY
    while a switch is under way, else the reason (a core the desktop switches, an API key in use, a
    stored sign-in file, a pool that restarts workers)."""
    import limit_switch
    if cdir is None or core_consumer(cdir):
        return "not-self-run"
    if api_keys.in_use(cdir) or api_keys.foreign(cdir):
        return "api-key"
    if signins.blocked(cdir) or not pool_adopts():
        return "restarts"
    return limit_switch.SWITCH_BUSY if running(ws, now) or executing(ws) or signins.busy(ws) else ""


def cmd_auto_switch(ws: Path, args, *, popen=subprocess.Popen, clock=time.time) -> int:
    """A session's usage limit, from its monitor: the next saved account through the tap's own switch
    and worker move, when the owner's setting allows (limit_switch.run). One JSON line."""
    import limit_switch
    cdir = claude_core_dir() if runtime() == "claude" else None
    return _emit(limit_switch.run(ws, cdir, seat=args.seat or None, reset_at=args.reset_at, reset=args.reset,
                                  now=clock(), refusal=lambda: tap_refusal(ws, cdir, clock()),
                                  moves=lambda: start_moves(ws, popen)))


def cmd_await_core(ws: Path, args, *, core=None, execute=None, sleep=time.sleep, clock=time.time,
                   popen=subprocess.Popen) -> int:
    cdir = claude_core_dir()
    if cdir is None:
        return _emit({"status": "refused", "why": "the core's Claude folder is not known"}, 2)
    label = shown_names(claude_saved()).get(args.key) or "that account"
    path = cdir / (RESULT % args.nonce)
    state, words = await_core(cdir, args.nonce, label, sleep=sleep, clock=clock)
    if state in ("done", "info") and words != UNTOLD and start_moves(ws, popen) is not None:
        words += WORKERS_FOLLOW
    told_from = receipt(cdir, args.nonce) if words not in (UNTOLD, UNCLAIMED) else {}
    out = _tell(ws, args.room, state, words, f"account-card:{args.nonce}:outcome", core=core, execute=execute,
                sleep=sleep)
    if out["status"] == "posted" and told_from and receipt(cdir, args.nonce) == told_from:
        # Only the receipt this notice told is let go; one not told yet stays, the record of how the switch ended.
        path.unlink(missing_ok=True)
    result = {**out, "outcome": state, "say": words}
    if words == UNTOLD:
        late = late_answer(cdir, args.nonce, label, sleep=sleep, clock=clock)
        if late:
            state, words = late[0], f"After all: {late[1]}"
            if state in ("done", "info") and start_moves(ws, popen) is not None:
                words += WORKERS_FOLLOW
            lout = _tell(ws, args.room, state, words, f"account-card:{args.nonce}:late", core=core, execute=execute,
                         sleep=sleep)
            if lout["status"] == "posted":
                path.unlink(missing_ok=True)
            result.update(late={**lout, "outcome": state, "say": words})
    return _emit(result, 0 if state == "done" else 1)


def late_answer(cdir: Path, nonce: str, label: str, *, sleep=time.sleep, clock=time.time) -> tuple:
    """(state, words) of an answer the desktop gives within LATE_WATCH_S after "not known"; () for none."""
    start = clock()
    while clock() - start < LATE_WATCH_S:
        answer = receipt(cdir, nonce)
        if answer:
            return told(answer, label)
        sleep(LATE_POLL_S)
    return ()


# ── the detached switch ───────────────────────────────────────────────────────────────────────────

def restart_core(run=subprocess.run) -> int:
    """The graceful restart's exit code; it waits for the core's turn to end. Launched outside the
    core's own session (this process has a session of its own), which the in-session guard allows."""
    env = dict(os.environ, SUTANDO_ALLOW_INSESSION_RESTART="1")
    try:
        return run(["bash", str(RESTART)], cwd=str(_REPO), env=env, stdin=subprocess.DEVNULL,
                   timeout=RESTART_TIMEOUT_S).returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 127


def _alive(ws: Path) -> Optional[Path]:
    try:
        from util_paths import _host_label
        return ws / "state" / "cores" / f"{_host_label()}.alive"
    except Exception:  # noqa: BLE001 - no host label: no heartbeat to read
        return None


def fresh_beat(ws: Path, since: float) -> bool:
    """Whether the core session's heartbeat is newer than `since`: its `last_beat_at`, with the session
    and socket the core is launched with. It shows the core session is alive, not which process or
    account answers in it."""
    alive = _alive(ws)
    try:
        rec = json.loads(alive.read_text(encoding="utf-8")) if alive else None
        from core_heartbeat import _socket_path, core_session
        intended = (core_session(), _socket_path())
    except Exception:  # noqa: BLE001 - unreadable: no fresh beat seen
        return False
    if not isinstance(rec, dict) or (rec.get("session"), rec.get("socket")) != intended:
        return False
    beat = rec.get("last_beat_at")
    return isinstance(beat, (int, float)) and not isinstance(beat, bool) and beat > since


def core_ready(ws: Path, since: float, *, sleep=time.sleep, clock=time.time) -> bool:
    """True once `fresh_beat` holds, within READY_TIMEOUT_S."""
    deadline = clock() + READY_TIMEOUT_S
    while True:
        if fresh_beat(ws, since):
            return True
        if clock() >= deadline:
            return False
        sleep(READY_POLL_S)


def live_account(home: Path) -> dict:
    """Codex's own answer for the sign-in saved in the core's home (never the file alone). It runs a
    separate app-server, so it verifies the saved sign-in, not the identity the running core uses."""
    import codex_account
    return codex_account.from_app_server(home) or {}


def _email(auth_text: str) -> str:
    try:
        tokens = json.loads(auth_text).get("tokens") or {}
        raw = tokens.get("id_token")
        raw = raw.get("raw_jwt") if isinstance(raw, dict) else raw
        return str(_claims(raw).get("email") or "") if isinstance(raw, str) else ""
    except (AttributeError, TypeError, ValueError):
        return ""


def _restore(home: Path, before: Optional[str]) -> None:
    from local_record import write_text_whole
    if before is None:
        (home / "auth.json").unlink(missing_ok=True)
    else:
        write_text_whole(home / "auth.json", before)


# A switch whose failed write could not be undone: what the core's home holds is not known.
UNCONFIRMED = "unconfirmed"
NOT_PUT_BACK = "I can't confirm your previous sign-in is back: putting it back failed"
# How a switch ended, as its card's state and status and the audit's outcome.
ENDINGS = {"done": ("done", "Sign-in switched", "switched"), "info": ("info", "Sign-in switched", "switched"),
           UNCONFIRMED: ("info", "Not confirmed", "unknown"), "error": ("error", "Not switched", "failed")}


def do_switch(ws: Path, key: str, *, restart=restart_core, ready=core_ready, live=live_account,
              clock=time.time, held=held_elsewhere, login=None) -> tuple:
    """(state, words). The previous `auth.json` is kept in memory and saved in the store first; a
    sign-in that cannot be read or saved is never replaced (an API key it holds counts as saved only
    when its id is among the saved keys). `key` is a saved account, or a saved API key (PREFIX + id),
    which Codex's own login puts in place. When the restart definitely did not happen, the previous
    state (absence included) is put back."""
    import codex_account
    from local_record import write_text_whole
    login = login or codex_keys.login
    store = store_dir()
    try:
        home = codex_home()
    except codex_account.NoHome as e:
        return "error", f"Couldn't switch: the core's Codex home is not usable ({e}). Nothing changed."
    if store is None and store_unsettled():
        return "error", UNSETTLED
    kid = key[len(api_keys.PREFIX):] if key.startswith(api_keys.PREFIX) else ""
    if kid:
        kentry = codex_keys.entry(ws, kid)
        if kentry is None:
            return "error", "Couldn't switch: that key is no longer saved here. Nothing changed."
        want, label = None, api_keys.label_of(kentry)
    else:
        want = _saved_auth(store, key) if store else None
        if want is None:
            return "error", "Couldn't switch: that account is no longer saved here. Nothing changed."
        label = masked_label(identity(want)[1])
        if held(home, key):
            return "error", (f"Couldn't switch to {label}: another Codex on this computer is signed in with that "
                             "account, and two copies of one sign-in end each other when either refreshes. Sign in "
                             "to it here with \"Add account\" instead. Nothing changed.")
    try:
        before = _previous_auth(home)
    except Unreadable as e:
        return "error", (f"Couldn't switch to {label}: the core's current sign-in could not be read ({e}), "
                         "so I left it in place. Nothing changed.")
    was_kid = codex_keys.key_in(before)
    was_key = codex_keys.entry(ws, was_kid) if was_kid else None
    if before is not None and identity(before) is None and was_key is None:
        return "error", (f"Couldn't switch to {label}: the core's current sign-in is not one I can save to "
                         "switch back to (an API key I don't keep, or an unreadable file), so I left it in place. "
                         "To keep that key, add it with Add API key… first. Nothing changed.")
    if before is not None and identity(before) is not None and store is None:
        return "error", (f"Couldn't switch to {label}: there is nowhere on this computer to save the current "
                         "sign-in to switch back to, so I left it in place. Nothing changed.")
    was = (api_keys.label_of(was_key) if was_key else masked_label(identity(before)[1])) if before else "no account"
    try:
        with (store_write(store) if store is not None else contextlib.nullcontext()):
            if store is not None:
                save_current(store, before)
            if before is not None and identity(before) and _saved_auth(store, identity(before)[0]) != before:
                raise OSError("the current sign-in was not saved")
            if kid:
                login(home, kid)
            else:
                write_text_whole(home / "auth.json", want)
    except DataDirUnsettled:
        return "error", UNSETTLED
    except (OSError, api_keys.Refused) as e:
        why = str(e) if isinstance(e, api_keys.Refused) else f"the sign-in could not be written ({type(e).__name__})"
        try:
            _restore(home, before)
        except OSError as r:
            return UNCONFIRMED, (f"Couldn't switch to {label}: {why}. {NOT_PUT_BACK} ({type(r).__name__}). "
                                 "Ask me for the account card to check.")
        return "error", f"Couldn't switch to {label}: {why}. I'm still signed in as {was}."
    started = clock()
    rc = restart()
    if rc in NOT_RESTARTED:
        try:
            _restore(home, before)
        except OSError:
            return "error", (f"The core did not restart ({RESTART_REASONS.get(rc, 'the restart failed')}), and the "
                             f"previous sign-in could not be put back: the core uses {label} from its next start.")
        reason = RESTART_REASONS.get(rc, "the restart failed")
        return "error", f"Couldn't switch to {label}: {reason}. I'm still signed in as {was}."
    if rc != 0:
        return "error", (f"The restart did not finish cleanly (exit {rc}), so I can't tell which account the core "
                         f"is on. Its saved sign-in is now {label}. Ask me for the account card to check.")
    beat = ready(ws, started)
    seen = ("its heartbeat came back after the request" if beat else
            "I haven't seen a heartbeat from the core session since")
    asked = f"I asked the core to restart with {label}'s sign-in, and {seen}."
    unconfirmed = "The running core's own account isn't confirmed."
    if kid:
        # Read in place: a lookup through Codex would copy the key to a scratch home (codex_account.snapshot).
        now = codex_keys.active(home)
        if now == kid and (codex_account.from_auth_file(home) or {}).get("kind") == "apiKey":
            return ("done" if beat else "info"), (f"{asked} Saved login verified: the core's Codex sign-in file "
                                                  f"holds {label}. {unconfirmed}")
        if now is None:
            return "error", f"{asked} I can't read its saved login back. Ask me for the account card to check."
        return "error", f"{asked} But its saved login is not {label}. Ask me for the account card to try again."
    acct = live(home)
    now_ident = identity(_live_auth(home) or "")
    want_email = _email(want).lower()
    if now_ident and now_ident[0] == key and acct.get("kind") == "chatgpt" and \
            (not want_email or str(acct.get("email") or "").lower() == want_email):
        # Not "Switched … ✓": only the saved sign-in is verified, never the running core's own account.
        return ("done" if beat else "info"), f"{asked} Saved sign-in verified: Codex confirms it is {label}. {unconfirmed}"
    if not acct:
        return "error", f"{asked} Codex did not confirm the saved sign-in. Ask me for the account card to check."
    shown = masked(str(acct.get("email") or ""))
    shown = shown or ("no ChatGPT account" if not acct.get("kind") else "another account")
    return "error", f"{asked} But its saved sign-in is {shown}, not {label}. Ask me for the account card to try again."


def cmd_switch(ws: Path, args, *, core=None, execute=None, restart=restart_core, sleep=time.sleep,
               ready=core_ready, live=live_account) -> int:
    from file_lock import try_lock_fd, unlock_fd
    rec = _read_json(ws.joinpath(*RUNNING))
    if rec.get("attempt") != args.attempt or rec.get("key") != args.key or rec.get("room") != args.room \
            or not is_recorded(ws, rec):
        return _emit({"status": "refused", "why": "that attempt is not the one under way"}, 2)
    lock = ws.joinpath(*EXEC_LOCK)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not try_lock_fd(fd):
            return _emit({"status": "refused", "why": "another switch is running"}, 2)
        try:
            if not is_recorded(ws, rec):
                return _emit({"status": "refused", "why": "that attempt is not the one under way"}, 2)
            asked = []

            def request_restart():
                asked.append(True)
                return restart()
            state, words = do_switch(ws, args.key, restart=request_restart, ready=ready, live=live)
        finally:
            settle(ws, rec)
            unlock_fd(fd)
    finally:
        os.close(fd)
    card_state, status, outcome = ENDINGS[state]
    audit(ws, {"channel_id": args.room}, args.key, outcome, time.time(), action="switch_account_outcome")
    body, card = notice_card(card_state, status, words)
    out = {"status": "failed"}
    for i in range(SETTLE_TRIES):
        out = _post(ws, args.room, body, card, f"account-card:{args.attempt}:outcome", core=core, execute=execute)
        if out["status"] == "posted":
            break
        if i + 1 < SETTLE_TRIES:
            sleep(SETTLE_PAUSE_S)
    return _emit({**out, "outcome": state, "say": words,
                  "verified": "saved-sign-in" if state in ("done", "info") else None,
                  "restart": "requested" if asked else "not-requested", "core_identity": "unconfirmed"},
                 0 if state == "done" else 1)


def main(argv=None, *, core=None, execute=None, popen=subprocess.Popen, run=subprocess.run, codex_read=None,
         restart=restart_core, sleep=time.sleep, ready=core_ready, live=live_account, clock=time.time) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--workspace", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("post")
    to = s.add_mutually_exclusive_group()
    to.add_argument("--room", default="", help="the owner's DM (default: the core's checked owner DM)")
    to.add_argument("--owner-dm", action="store_true",
                    help="the core lane's checked owner DM (the default when --room is not given)")
    s.add_argument("--reply-to", default="")
    s.add_argument("--lead", default="", help="a line that opens the card's words")
    s.add_argument("--retry", action="store_true", help="add a Retry button (the quota card)")
    s.add_argument("--print", action="store_true")
    s.add_argument("--signed-out", action="store_true", help="the core's login was refused: say so first")
    r = sub.add_parser("reply")
    r.add_argument("--task-file", required=True)
    w = sub.add_parser("switch")
    w.add_argument("--room", required=True)
    w.add_argument("--key", required=True)
    w.add_argument("--attempt", required=True)
    a = sub.add_parser("await-core")
    a.add_argument("--room", required=True)
    a.add_argument("--key", required=True)
    a.add_argument("--nonce", required=True)
    aw = sub.add_parser("add-watch")
    aw.add_argument("--room", required=True)
    aw.add_argument("--nonce", required=True)
    aw.add_argument("--event", required=True)
    sub.add_parser("status")
    au = sub.add_parser("auto-switch", help="a session's usage limit: switch to the next saved account, if set to")
    au.add_argument("--seat", default="", help="the worker session that shows the limit (default: the core)")
    au.add_argument("--reset-at", type=float, default=None)
    au.add_argument("--reset", default="")
    args = p.parse_args(argv)
    if args.workspace:
        ws = Path(args.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    if args.cmd == "post":
        return cmd_post(ws, args, core=core, execute=execute, run=run, codex_read=codex_read)
    if args.cmd == "reply":
        return cmd_reply(ws, args, core=core, execute=execute, popen=popen, run=run, codex_read=codex_read)
    if args.cmd == "switch":
        if not ENTRY_RE.fullmatch(args.key):
            return _emit({"status": "refused", "why": "that is not a saved account's key"}, 2)
        return cmd_switch(ws, args, core=core, execute=execute, restart=restart, sleep=sleep, ready=ready, live=live)
    if args.cmd == "await-core":
        if not KEY_RE.fullmatch(args.key) or not NONCE_RE.fullmatch(args.nonce):
            return _emit({"status": "refused", "why": "that is not a request this card made"}, 2)
        return cmd_await_core(ws, args, core=core, execute=execute, sleep=sleep, clock=clock, popen=popen)
    if args.cmd == "add-watch":
        if not re.fullmatch(r"[0-9a-f]{16}", args.nonce):
            return _emit({"status": "refused", "why": "that is not a sign-in this card started"}, 2)
        return cmd_add_watch(ws, args, core=core, execute=execute, sleep=sleep, clock=clock)
    if args.cmd == "auto-switch":
        return cmd_auto_switch(ws, args, popen=popen, clock=clock)
    rt = runtime()
    cur = current(rt, run=run, codex_read=codex_read)
    store = store_dir() if rt == "codex" else None
    cdir = claude_core_dir() if rt == "claude" else None
    if cdir is not None and not core_consumer(cdir):
        kid = api_keys.active(cdir)
        every = [dict(s, current=s["current"] and kid == "") for s in signins.saved(ws, cdir)]
        every += api_keys.saved(ws, kid or "")
        cur = key_mode(cur, every, kid) if kid != "" else cur
    elif rt == "codex":
        cur, every = codex_mode(ws, cur, store)
    else:
        every = saved(store, cur["key"])
    return _emit({**cur, "words": in_use_words(cur),
                  "saved": [{"key": s["key"], "label": masked_label(s["label"]), "current": s["current"]}
                            for s in every]})


if __name__ == "__main__":
    sys.exit(main())
