#!/usr/bin/env python3
"""A self-run Claude core's saved sign-ins, kept in this computer's Keychain, and the switch between them.

Claude Code keeps a config dir's sign-in in the Keychain item `Claude Code-credentials-<8 hex of
sha256(dir)>` (src/claude_account.keychain_service). While `<dir>/.credentials.json` is absent, every
running session re-reads that item within about 30 s and adopts a changed sign-in, so a switch here
needs no restart. Each saved sign-in (the item's `claudeAiOauth` object only) is a generic-password
item of its own, service SAVED_SERVICE, account its key: account_digest of the non-secret
`oauthAccount` identity (src/claude_account.py), 16 hex that name no account. The index
`<workspace>/state/claude-signins.json` (0600) holds per key the label ("email · organisation") and that
identity, never a token, and a 16-hex fingerprint of each refresh token it has saved.

Whose token is in the folder is told by its fingerprint, never by `.claude.json` or by time: a token
whose fingerprint is saved under K is K's (the folder is on K, and `.claude.json` is put back to K). An unknown
token is saved as a new entry, for an account `.claude.json` names and nothing is saved for yet. Over a
saved copy it is saved only once Anthropic's profile answer for its access token (`_proven`, the request
Claude Code itself makes) names the very account `.claude.json` names: a late refresh write-back of the
previous account, a refresh that rotated the token and a sign-in made elsewhere look the same on this
computer. No answer, or another account's, saves nothing; the owner may still replace the saved copy by an
explicit tap ("Replace", bound to the fingerprint the card showed), and may always switch away from it;
the card says it was not kept.

A worker's own folder (`<core folder>-workers/<worker id>`) is told by its path. A switch of one may be its
first sign-in; an account it leaves is added to the saved list only on the owner's word (`unsaved`); and an
account in use in one of these folders is neither put in another nor forgotten (`held_by`).

An account added from the card (claude_add.py) is signed in in a folder of its own; `adopt` saves that
folder's sign-in as its account's saved one (replacing a saved copy: it is known to be the owner's new
sign-in) and `drop_staging` deletes that folder's item and the folder. Neither reads the core's folder.

Secrets: the live item is read only by `_live_blob` (to save, switch, and word a refusal: `no_room`, `on_card`), with
`security find-generic-password -w`, whose stdout is a pipe to this process. Writes go through
`security -i`, the command and the secret on its stdin, never on any argv: a printable-ASCII secret (every
Claude Code sign-in, compact JSON) quoted after `-w`, anything else as hex (`-X`), which takes twice the room.
One such line holds about 4 KB. Nothing else writes that item: a replacement by another program, through the
Security framework too, makes macOS reset the item's partition list to that program's, and then
`/usr/bin/security`, with which Claude Code reads it, is no longer let in. So a record that does not fit is
refused before anything is written, and the words say what to do on the computer. A secret is never
written to a file, a log or an output; nothing here prints. `.credentials.json` is never read or touched.
The access token travels only as the bearer of the profile request, to Anthropic's own API over HTTPS.

A saved sign-in is switched to only once it is known to work (`_healthy`): unexpired, or refreshed at
Claude Code's token endpoint (the refresh token travels only in that HTTPS request's body; the answer's
tokens go only into the Keychain). Refused, unanswered or unreadable leaves the folder as it was.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [] if str(_REPO / "src") in sys.path else [str(_REPO / "src")]

from claude_account import account_digest, account_identity, keychain_service, oauth_account  # noqa: E402
from claude_account import LABEL_SEPARATOR as SEP, _identity_text as one_line  # noqa: E402
from claude_account import api_key_helper, core_folder_of, worker_folders  # noqa: E402

sys.path[:0] = [] if str(Path(__file__).resolve().parent) in sys.path else [str(Path(__file__).resolve().parent)]
import forgotten_signins  # noqa: E402
import signin_labels  # noqa: E402
import signin_moves  # noqa: E402

SAVED_SERVICE = "Sutando saved Claude sign-in"
INDEX = ("state", "claude-signins.json")
LOCK = ("state", "claude-signins.lock")
CREDENTIALS_FILE = ".credentials.json"
KEY_RE = re.compile(r"[0-9a-f]{16}")
NOT_FOUND = 44  # security's exit code for errSecItemNotFound
TIMEOUT_S = 20
# `security -i` reads its stdin into 4096 bytes, one of them the end mark; a longer line would run as two commands.
LINE_MAX = 4095
# What `security -i` takes inside quotes as itself, with `\` and the quote escaped: printable ASCII.
# Anything else (a tab, a non-ASCII letter) goes as hex.
_QUOTABLE = re.compile(r"[\x20-\x7e]*")
_SAFE_ATTR = re.compile(r"[^\"\\\n\r]{1,255}")
ADOPT = "Sessions follow on their next request."
FP_KEPT = 8
_PLAIN_FILE = ("This {whose} folder keeps its sign-in in a plain file, which stops its sessions from picking "
               "up a switch, so I can't switch it here. Switch the account in Settings instead.")
WORKER_LINK = ("This worker's settings file or folder is a link to another one, so I left it alone. Restart the worker to "
               "give it its own, then try again. Nothing changed.")
WORKER_UNREADABLE = "This worker's settings file can't be read, so I left it signed in."
WORKER_UNWRITABLE = "This worker's settings file can't be changed, so I left it signed in."
CREDENTIALS_BLOCK, WORKER_CREDENTIALS_BLOCK = (_PLAIN_FILE.format(whose=w) for w in ("core's", "worker's"))
# Claude Code's own token endpoint and client id (as skills/quota-tracker/scripts/credential-proxy.ts).
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
REFRESH_TIMEOUT_S = 15
# The endpoint's edge refuses urllib's default user agent (403, Cloudflare 1010) before the token is read.
USER_AGENT = "sutando-account-switch/1"
FRESH_FOR_MS = 5 * 60 * 1000
KEPT, NOT_SWITCHED = "so I kept the account in use", "so I didn't switch"
EXPIRED = ("{label}'s saved sign-in has expired, " + KEPT + ". Tap \"Add account\" to sign "
           "{label} in again.")
IN_USE_UNSAVED = ("You're already on {label}. The sign-in in use isn't saved yet: tap \"Replace saved sign-in\" "
                  "to keep it as {label}'s.")
MOVED = ("The sign-in in use changed while I was checking, so I didn't switch to {label}. Nothing changed. "
         "Tap it again.")
REWORDED = "What I know about these accounts changed since I asked, so I didn't switch to {label}. Nothing changed."
HELD = ("{label} is in use by {who}, and two copies of one sign-in can end each other, so I didn't switch. "
        "Nothing changed.")
LEAVES_ONE = "Worker {who} is on {label} too. If I leave it, I can't go back while that worker is on it."
LEAVES_MORE = "{n} workers are on {label} too. If I leave it, I can't go back while any of them is on it."
STAYS_ONE = "Worker {who} is still on {label}, so I can't go back to it until that worker leaves it."
STAYS_MORE = "{n} workers are still on {label}, so I can't go back to it until they all leave it."
LEFT_UNSAVED = "The sign-in you left wasn't saved, so going back to {label} may need a new sign-in."
ASK_FIRST = ("I didn't switch: the sign-in in use for {label} isn't saved, so going back to it may need a new sign-in. Tap "
             "\"Replace saved sign-in\" to keep it, or pick the account again to switch without it. Nothing changed.")
LEAVES_UNREAD = "I couldn't check every worker's account, so I can't confirm that I can go back to {label} after I leave it."
STAYS_UNREAD = "I couldn't check every worker's account, so I can't confirm that I can go back to {label}."
UNSAVED = ("The account in use here, {label}, isn't saved. Save it before switching, or switch without saving it "
           "and sign in again to go back to it. Nothing changed.")
OUT_UNSAVED = ("The account in use here, {label}, isn't saved, and this is its only copy on this computer. Save it, or "
               "sign this worker out without saving it and sign in again to use it later. Nothing changed.")
UNKEPT = ("I couldn't save the sign-in in use here as {label}'s, and the copy saved earlier may no longer work. Save it as "
          "{label}'s, or go on without saving it; then {label} may need a new sign-in later. Nothing changed.")
STILL_UNKEPT = ("I couldn't save the sign-in in use here as {label}'s, so I left it in use. Try again, or go on without saving it; "
                "then {label} may need a new sign-in later. Nothing changed.")
UNNAMED = ("I can't save the sign-in in use here: it names no account, or it is one that can't be renewed. "
           "Nothing changed.")
UNKNOWN_FOLDER = "I can't tell which accounts are in use here, so I kept it. It is still saved."
LEFT_ANOTHER = " Another sign-in is there now, so I left that one in place; ask me for the account card to check."
MAY_BE_LOCKED = ("The Mac's Keychain didn't answer and may be locked. Look for a password window on that Mac, "
                 "then try again.")
SIGN_IN_THERE = ("sign in to {label} on the computer itself: type /login in the terminal this agent runs in. In any other "
                 "Claude Code, it changes nothing here.")
_APPS_AT = "the sign-in of a tool you no longer use"
CLEAR_APPS = f" Or use /mcp in that terminal to clear {_APPS_AT}, then pick {{label}} here again."
# A record's key for a connected app: its name as set up in Claude Code (a plugin's ends with it), then 16 hex.
_APP_KEY = re.compile(r"(?:plugin:[^|]*:)?([A-Za-z][A-Za-z0-9 _-]{0,23})\|[0-9a-f]{16}")
# A name that may be an id: five digits, or a run of eight hex ones with a digit in it.
_ID_LIKE = re.compile(r"(?:\d.*){5}|(?=[a-f]*\d)[0-9a-f]{8}", re.I)
APPS_NAMED = 3
IF_AGAIN = " Try again. If it fails again, " + SIGN_IN_THERE
ADD_AGAIN = " Tap \"Add account\" to sign {label} in again."
NOT_NOW = "Couldn't switch: {why}. Nothing changed. Try again in a moment."
AS_WAS = "The switch was not made."
RENEWAL_LOST = (" But {label}'s saved sign-in was renewed just now and I couldn't save the new one, so the saved copy may no "
                "longer work." + ADD_AGAIN)
RENEWAL_UNSURE = (" But {label}'s saved sign-in was renewed just now and I couldn't confirm that the new one was saved. If "
                  "switching to it fails again," + ADD_AGAIN.replace(" Tap", " tap"))
KEY_IN_USE = " This folder is set to use an API key, so its sessions keep using that until the key is taken out."
UNCHECKED = ("I couldn't check that {label}'s saved sign-in still works ({why}), " + KEPT + ". "
             "Try again in a moment, or tap \"Add account\" to sign {label} in again.")


class KeychainError(Exception):
    """`security` could not answer, or refused; the words name no secret."""


class Unanswered(KeychainError):
    """`security` was still waiting when its time ran out, as it does while the Keychain is locked."""


class Unwritable(KeychainError):
    """Refused before `security` was asked: nothing was written."""

    def way(self, label: str) -> str:
        """What the person can do instead, for the end of a refusal."""
        return " To use it, " + SIGN_IN_THERE.format(label=label)


class TooLarge(Unwritable):
    """The record does not fit one `security -i` line; sizes only, never content."""

    def __init__(self, size: int, fits: int, apps: int = 0):
        of = f", {_kb(apps)} of it sign-ins made with /mcp" if apps else ""
        if _kb(size) == _kb(fits):      # in bytes, or the two would read the same
            super().__init__(f"slightly too large to write safely (it is {size:,} bytes{of}; about {fits:,} fit)")
        else:
            super().__init__(f"too large to write safely (it is {_kb(size)}{of}; about {_kb(fits)} fits)")
        self.apps = apps

    def way(self, label: str) -> str:
        return (" Trying again won't help." + super().way(label)
                + (CLEAR_APPS.format(label=label) if self.apps else ""))


# ── the Keychain, through the `security` command ──────────────────────────────────────────────────

def _security(args: list, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["security", *args], input=stdin, capture_output=True, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise Unanswered("no answer in time") from None
    except (OSError, subprocess.SubprocessError) as e:
        raise KeychainError(type(e).__name__) from None


def _locked_hint(e: Optional[BaseException]) -> str:
    """What to add to a failure's words when the Keychain gave no answer in time."""
    return f" {MAY_BE_LOCKED}" if isinstance(e, Unanswered) else ""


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


def _line(service: str, account: str, secret: str, new: bool = False) -> str:
    """The one `security -i` line that writes the item; Unwritable when it cannot be made."""
    if not (_SAFE_ATTR.fullmatch(service) and _SAFE_ATTR.fullmatch(account)):
        raise Unwritable("an item name it cannot quote")
    line = f'add-generic-password {"" if new else "-U "}-a "{account}" -s "{service}" {_secret_arg(secret)}\n'
    over = len(line.encode("utf-8")) - LINE_MAX
    if over > 0:
        # What fits is an estimate: it assumes each byte cut saves one, and a cut escaped one saves two.
        size = len(secret.encode("utf-8"))
        raise TooLarge(size, size - (over if _QUOTABLE.fullmatch(secret) else -(-over // 2)), _apps_size(secret))
    return line


def _apps_size(secret: str) -> int:
    """The bytes of a Claude Code record that are its connected apps' sign-ins (`mcpOAuth`), 0 when none."""
    data = _parsed(secret)
    apps = data.get("mcpOAuth") if isinstance(data, dict) else None
    return len(json.dumps(apps, separators=(",", ":"))) if apps else 0


def _apps_named(blob: Optional[str]) -> str:
    """The connected apps with the largest sign-ins in the record, biggest first, names only and only safe ones; "" when none."""
    data = _parsed(blob)
    apps = data.get("mcpOAuth") if isinstance(data, dict) else None
    names, unnamed = [], False
    for key in sorted(apps, key=lambda k: -len(json.dumps(apps[k]))) if isinstance(apps, dict) else ():
        m = _APP_KEY.fullmatch(key)
        name = m.group(1).strip() if m and not _ID_LIKE.search(m.group(1)) else ""
        unnamed = unnamed or not name
        if name and name not in names:
            names.append(name)
        if len(names) == APPS_NAMED:
            break
    return f"{'among the largest' if unnamed else 'the largest'}: {', '.join(names)}" if names else ""


def on_card(words: str, cdir: Optional[Path]) -> str:
    """A refusal's `words` for the owner's own card: one that says to clear an app also names the largest. Kept apart
    from `words`, which are also printed, so the names are in no output or log."""
    if _APPS_AT not in words or cdir is None:
        return words
    try:
        named = _apps_named(_live_blob(cdir))
    except KeychainError:
        return words
    return words.replace(_APPS_AT, f"{_APPS_AT} ({named})") if named else words


def _write(service: str, account: str, secret: str, new: bool = False) -> None:
    """Create or replace the item, then read it back; KeychainError unless it reads back as `secret`. `new`: there
    was none, so one that is there by now is a sign-in made meanwhile and is not replaced."""
    _security(["-i"], stdin=_line(service, account, secret, new))
    if _read(service, account) != secret:
        raise KeychainError("it did not read back")


def _with(base: dict, oauth: dict) -> str:
    """The folder's record `base` with `oauth` as its Claude sign-in and all else kept, as it is written."""
    return json.dumps({**base, "claudeAiOauth": oauth}, separators=(",", ":"))


def _fit(service: str, account: str, before: Optional[str], after: str) -> None:
    """Unwritable unless `after` can be written and `before` put back over it, asked before either is."""
    _line(service, account, after, new=before is None)
    if before is not None:
        _line(service, account, before)


def _kb(n: int) -> str:
    """A byte count as people read it: "4.6 KB"."""
    return f"{n / 1000:.1f} KB"


def _secret_arg(secret: str) -> str:
    """The secret as `security -i` reads it on one line: printable ASCII (a Claude Code sign-in) as itself, in the
    quotes it holds fewer of, so JSON needs few escapes; else as hex, twice the room. Neither is ever an argv."""
    if _QUOTABLE.fullmatch(secret):
        q = "'" if secret.count('"') > secret.count("'") else '"'
        return "-w " + q + secret.replace("\\", "\\\\").replace(q, "\\" + q) + q
    return f"-X {secret.encode('utf-8').hex()}"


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
    kept = {k: v for k, v in accounts.items()
            if KEY_RE.fullmatch(str(k)) and isinstance(v, dict) and isinstance(v.get("label"), str)
            and isinstance(v.get("account"), dict)} if isinstance(accounts, dict) else {}
    # The label is re-read from the identity kept, so an entry saved before a label change reads as new ones do.
    labels = signin_labels.claude({k: v["account"] for k, v in kept.items()})
    return {k: dict(v, label=labels[k]) for k, v in kept.items()}


def _write_index(ws: Path, accounts: dict) -> None:
    from local_record import write_whole
    write_whole(ws.joinpath(*INDEX), {"v": 1, "accounts": accounts})


def _fp(oauth: dict) -> str:
    """A non-reversible 16-hex fingerprint of a sign-in's refresh token, to recognise it again; never the token."""
    return hashlib.sha256(b"sutando-claude-signin|" + oauth["refreshToken"].encode("utf-8")).hexdigest()[:16]


def _locked(ws: Path):
    from file_lock import locked_file
    path = ws.joinpath(*LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    return locked_file(path, create_mode=0o600)


label_of = signin_labels.one


def label_for(ws: Path, key: Optional[str], acct: Optional[dict]) -> str:
    """`key`'s name as the saved list has it (told from the others there); the sign-in's own before it is listed."""
    return (_index(ws).get(key or "") or {}).get("label") or label_of(acct)


def _identity(acct: Optional[dict]) -> Optional[dict]:
    """The non-secret `oauthAccount` fields kept to put the identity back: scalars only."""
    if not isinstance(acct, dict):
        return None
    return {k: v for k, v in acct.items() if isinstance(k, str) and (v is None or isinstance(v, (str, int, float, bool)))}


def current_key(cdir: Optional[Path]) -> str:
    return account_digest(oauth_account(str(cdir))) or "" if cdir else ""


def saved(ws: Path, cdir: Optional[Path], current: Optional[str] = None) -> list:
    """[{key, label, current, dead}] of the saved sign-ins, by label; no Keychain read. `current` is the key
    the folder is on (save_current's), else the one `.claude.json` names. `dead`: the token endpoint
    refused its refresh token, so only a new sign-in brings it back."""
    mine = current_key(cdir) if current is None else current
    return sorted(({"key": k, "label": v["label"], "current": k == mine, "dead": v.get("dead") is True}
                   for k, v in _index(ws).items()), key=lambda s: s["label"])


def used_at(ws: Path) -> dict:
    """{key: when its sign-in was last saved or switched to (epoch seconds, 0 when not kept)}; no Keychain read."""
    return {k: v["at"] if isinstance(v.get("at"), int) else 0 for k, v in _index(ws).items()}


def blocked(cdir: Path) -> bool:
    """A plain-text sign-in file in the folder: sessions read it, not the Keychain, so a switch would not move them."""
    return os.path.lexists(cdir / CREDENTIALS_FILE)


def _linked(cdir: Path) -> bool:
    """A worker's folder whose `.claude.json` is a link (the core's, in a folder not refreshed yet), or that is itself a
    link to the core's or another worker's folder. Never written through."""
    if core_of(cdir) is None:
        return False
    real = os.path.realpath(cdir)
    return os.path.islink(cdir / ".claude.json") or (
        os.path.islink(cdir) and any(os.path.realpath(d) == real for d in _folders(cdir).values() if d != cdir))


# ── the other folders a sign-in can be in ─────────────────────────────────────────────────────────

CORE = "core"
core_of = core_folder_of


def _folders(cdir: Path) -> dict:
    """{"core" or a worker's id: folder}: the core's and each worker's own. A worker without one shares the core's."""
    core = core_of(cdir) or cdir
    try:
        own = sorted(d for d in worker_folders(core).iterdir() if d.is_dir())
    except FileNotFoundError:
        own = []
    return {CORE: core, **{d.name: d for d in own if d.name != CORE}}


def _key_in(accounts: dict, folder: Path) -> str:
    """The key of the sign-in in `folder`, "" when it holds none: the account its token is saved under, else
    the one its settings name (all there is to go by for an unreadable Keychain, or for a plain-file sign-in,
    which sessions read instead of the Keychain's)."""
    return _key_known(accounts, folder)[0]


def _key_known(accounts: dict, folder: Path) -> tuple:
    """(_key_in's key, whether it is known): not with a Keychain or settings that can't be read, or a sign-in that names no account."""
    plain, read, blob = blocked(folder), True, None
    if not plain:
        try:
            blob = _live_blob(folder)
        except KeychainError:
            read = False
    oauth = _oauth_of(blob)
    owner = _owner(accounts, _fp(oauth)) if oauth else None
    if owner is not None:
        return owner, True
    if read and not plain and not _signed_in(blob):
        return "", True
    key = current_key(folder)
    return key, read and bool(key)


def users(ws: Path, cdir: Path) -> dict:
    """{key: ["core" or a worker's id, ...]} of the accounts in use in the core's and the workers' own folders."""
    accounts, out = _index(ws), {}
    for who, folder in _folders(cdir).items():
        key = _key_in(accounts, folder)
        if key:
            out.setdefault(key, []).append(who)
    return out


def held_by(ws: Path, cdir: Path, key: str) -> str:
    """Who uses account `key` in a folder other than `cdir`: "core", a worker's id, or "" for nobody."""
    accounts = _index(ws)
    return next((who for who, folder in _folders(cdir).items()
                 if folder != cdir and _key_in(accounts, folder) == key), "")


def workers_on(ws: Path, cdir: Optional[Path], key: str) -> tuple:
    """(the workers signed in to account `key` in folders of their own, whether every worker's account is known)."""
    try:
        accounts, folders = _index(ws), _folders(cdir) if cdir and key else {}
        known = {who: _key_known(accounts, d) for who, d in folders.items() if who != CORE}
    except OSError:
        return [], False
    return [who for who, (on, _) in known.items() if on == key], all(sure for _, sure in known.values())


def no_way_back(label: str, found: tuple, left: bool = False) -> str:
    """What the core's leaving `label` means with `found` (workers_on), said before the switch or (`left`) after: "" only
    when every worker is known to be on no account or another one."""
    (workers, whole), said = found, []
    if workers:
        one, more = (STAYS_ONE, STAYS_MORE) if left else (LEAVES_ONE, LEAVES_MORE)
        said.append((one if len(workers) == 1 else more).format(who=workers[0][:8], n=len(workers), label=label))
    if not whole:
        said.append((STAYS_UNREAD if left else LEAVES_UNREAD).format(label=label))
    return " ".join(said)


def _named(who: str) -> str:
    return "the core" if who == CORE else f"worker {who[:8]}"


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


def _signed_in(blob: Optional[str]) -> bool:
    """Whether a folder's item holds any claude.ai sign-in, one that cannot be renewed (or saved) included."""
    data = _parsed(blob)
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    return isinstance(oauth, dict) and bool(oauth.get("accessToken"))


def _live_blob(cdir: Path) -> Optional[str]:
    """The folder's Claude Code Keychain item as it is; the one place it is read."""
    return _read(keychain_service(str(cdir)))


def _owner(accounts: dict, fp: str) -> Optional[str]:
    return next((k for k, v in accounts.items() if fp in (v.get("fps") or [])), None)


def _keep(ws: Path, accounts: dict, key: str, acct: dict, oauth: dict, renewed: bool = False) -> None:
    """Save `oauth` as `key`'s sign-in (the caller has proven it is), its fingerprint recorded. `renewed`: the token
    endpoint just accepted it, so a mark that it was refused goes."""
    secret = json.dumps(oauth, separators=(",", ":"), sort_keys=True)
    if _read(SAVED_SERVICE, key) != secret:
        _write(SAVED_SERVICE, key, secret)
    fp, was = _fp(oauth), accounts.get(key) or {}
    known = was.get("fps") or []
    fps = [f for f in known if f != fp][-(FP_KEPT - 1):] + [fp]
    # The endpoint refused the refresh token: whatever else of the sign-in changed, that one is still refused.
    dead = {"dead": True} if was.get("dead") is True and known[-1:] == [fp] and not renewed else {}
    accounts[key] = {"label": label_of(acct), "account": acct, "fps": fps, "at": int(time.time()), **dead}
    _write_index(ws, accounts)
    forgotten_signins.clear(forgotten_signins.path_of(ws, "claude"), key)


def _settle(ws: Path, cdir: Path, blob: Optional[str], add: Optional[bool] = None) -> dict:
    """{current, kept, label}: the key the folder's token is (its saved owner, else the account
    `.claude.json` names), whether that token is saved now, and that account's label. A known token
    refreshes its owner's copy; an unknown one is saved as a new entry, or over the named account's saved
    copy once the profile proves it is that account's (_proven). `add` False makes no new entry: the default
    for a worker's own folder, whose account joins the list only on the owner's word. `newer`: the account's
    saved copy is a later sign-in than the folder holds, so it is kept and not written over, unless the token endpoint
    refused it: then the folder's may be the one that still works, and is saved over it."""
    add = core_of(cdir) is None if add is None else add
    acct = _identity(oauth_account(str(cdir)))
    named = account_digest(acct) or ""
    oauth = _oauth_of(blob)
    accounts = _index(ws)
    if oauth is None:
        return {"current": named, "kept": False, "label": label_for(ws, named, acct) if acct else "", "fp": ""}
    fp = _fp(oauth)
    owner = _owner(accounts, fp)
    if owner is not None:
        newer = accounts[owner]["fps"][-1] != fp and accounts[owner].get("dead") is not True
        if not newer:
            _keep(ws, accounts, owner, accounts[owner]["account"], oauth)
        if owner != named:
            try:
                _put_identity(cdir, accounts[owner]["account"])  # the token is proven; the settings follow it
            except (OSError, ValueError):
                pass
        return {"current": owner, "kept": True, "label": label_for(ws, owner, accounts[owner]["account"]), "fp": fp,
                "newer": newer}
    if named and named not in accounts and not add:
        return {"current": named, "kept": False, "label": label_for(ws, named, acct), "fp": fp}
    if named and named not in accounts:
        _keep(ws, accounts, named, acct, oauth)
        return {"current": named, "kept": True, "label": label_for(ws, named, acct), "fp": fp}
    if named and _proven(oauth) == named:
        # Claude Code may have refreshed the item during that request: only the token still in place is saved.
        if _holds(keychain_service(str(cdir)), oauth):
            _keep(ws, accounts, named, acct, oauth)
            return {"current": named, "kept": True, "label": label_for(ws, named, acct), "fp": fp}
        return {"current": named, "kept": False, "label": label_for(ws, named, acct), "fp": fp}
    return {"current": named, "kept": False, "label": label_for(ws, named, acct) if acct else "", "fp": fp}


# The request Claude Code itself makes to learn whose sign-in an access token is.
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
PROFILE_TIMEOUT_S = 8
PROFILE_AGENT = "sutando-account-switch/1"


def _profile_get(access: str) -> tuple:
    """(HTTP status, body) of the profile request for an access token; raises on no answer. A redirect
    is an answer (its status), never followed: the token goes to PROFILE_URL's host alone."""
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(PROFILE_URL, method="GET", headers={
        "authorization": f"Bearer {access}", "accept": "application/json", "user-agent": PROFILE_AGENT})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=PROFILE_TIMEOUT_S) as r:
            return r.status, r.read(65536)
    except urllib.error.HTTPError as e:
        return e.code, b""


def _proven(oauth: dict) -> str:
    """The key of the account the profile says `oauth`'s access token is; "" unless a 200 answer names the
    account id, the organisation id and the email (no answer, a refusal and a partial one prove nothing)."""
    try:
        status, text = _profile_get(oauth["accessToken"])
    except Exception:  # noqa: BLE001 — no answer is no proof
        return ""
    data = _parsed(text.decode("utf-8", "replace") if isinstance(text, bytes) else text) if status == 200 else None
    who, org = (data.get(k) if isinstance(data, dict) else None for k in ("account", "organization"))
    if not (isinstance(who, dict) and isinstance(org, dict)):
        return ""
    ident = {"accountUuid": who.get("uuid"), "organizationUuid": org.get("uuid"), "emailAddress": who.get("email")}
    return (account_digest(ident) or "") if all(isinstance(v, str) and v for v in ident.values()) else ""


def unsaved_note() -> str:
    return "This sign-in isn't saved yet. Tap \"Replace saved sign-in\" to keep it; otherwise switching away loses it."


def save_current(ws: Path, cdir: Optional[Path]) -> dict:
    """{current, note, replace, seen}: the key the folder is on, a sentence for the card when its sign-in
    was not saved, the key whose saved copy the owner may replace with it ("" when none), and the
    fingerprint of the sign-in shown, which a Replace must still find in place."""
    out = {"current": current_key(cdir), "note": "", "replace": "", "seen": ""}
    try:
        with _locked(ws):
            listed = reconcile(ws)
        if listed:
            out["note"] = FINISHED.format(labels=", ".join(listed))
    except (KeychainError, OSError):
        pass        # tried again on the next card
    if cdir is None or blocked(cdir):
        return out
    try:
        with _locked(ws):
            got = _settle(ws, cdir, _live_blob(cdir))
    except (KeychainError, OSError) as e:
        return dict(out, note=(out["note"] + _locked_hint(e)).strip())
    out["current"] = got["current"]
    if not got["kept"] and got["current"] in _index(ws):
        out.update(note=" ".join(w for w in (out["note"], unsaved_note()) if w), replace=got["current"],
                   seen=got["fp"])
    return out


def replace(ws: Path, cdir: Optional[Path], key: str, seen: str) -> tuple:
    """(ok, words): the owner's choice to keep the folder's unknown token as `key`'s saved sign-in, only
    while it is the very sign-in the card showed (`seen`, its fingerprint), `.claude.json` names `key`
    and the token is no other saved account's."""
    try:
        with _locked(ws):
            accounts = _index(ws)
            acct = _identity(oauth_account(str(cdir))) if cdir is not None else None
            if key not in accounts or account_digest(acct) != key or blocked(cdir):
                return False, "The sign-in in use is no longer that account's, so I changed nothing."
            oauth = _oauth_of(_live_blob(cdir))
            owner = _owner(accounts, _fp(oauth)) if oauth else None
            if oauth is None or owner not in (None, key):
                return False, "The sign-in in use is not one I can save as that account's, so I changed nothing."
            if not seen or _fp(oauth) != seen:
                return False, ("The sign-in in use changed since that card, so I changed nothing. Ask me for the "
                               "account card again.")
            _keep(ws, accounts, key, acct, oauth)
    except (KeychainError, OSError) as e:
        return False, f"Couldn't save it ({type(e).__name__}). The saved copy is as it was."
    return True, f"Saved the sign-in in use as {accounts[key]['label']}'s."


def _put_identity(cdir: Path, acct: Optional[dict]) -> None:
    """`oauthAccount` in the folder's `.claude.json` (none: taken out), the rest kept, replaced whole in one rename."""
    from local_record import write_text_whole
    if _linked(cdir):
        raise ValueError("a link, not this worker's own file")
    path = Path(os.path.realpath(cdir / ".claude.json"))
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    if acct is None:
        data.pop("oauthAccount", None)
    else:
        data["oauthAccount"] = acct
    write_text_whole(path, json.dumps(data, indent=2, ensure_ascii=False))


def pairs_drawn(ws: Path, cdir: Optional[Path], key: str) -> list:
    """The pairs a switch of `cdir` to the saved sign-in `key` would draw now (signin_moves.move_pairs)."""
    before = _identity(oauth_account(str(cdir))) if cdir else None
    return signin_moves.move_pairs(before, (_index(ws).get(key) or {}).get("account"))


def pairs_approved(ws: Path, cdir: Optional[Path], key: str) -> bool:
    """Whether the owner already approved every pair that switch would draw. Never while an organisation is not
    on record: the pair is then drawn like the personal account's, and an approval of that one is not its own."""
    before = _identity(oauth_account(str(cdir))) if cdir else None
    return (signin_moves.orgs_known(before, (_index(ws).get(key) or {}).get("account"))
            and all(signin_moves.approved(ws, *pair) for pair in pairs_drawn(ws, cdir, key)))


def why_alike(ws: Path, cdir: Optional[Path], key: str) -> tuple:
    """`signin_moves.why_alike` of the account `cdir` is on and the saved sign-in `key`."""
    before = _identity(oauth_account(str(cdir))) if cdir else None
    return signin_moves.why_alike(before, (_index(ws).get(key) or {}).get("account"))


def switch(ws: Path, cdir: Path, key: str, expect: str = "", by: str = signin_moves.TAP, approve=(),
           unsaved: str = "") -> tuple:
    """(ok, words); ok None when the folder is on `key` already. The current sign-in is saved first when
    it can be (_settle); then the saved one goes into the folder's item, verified by reading back, and its
    identity into `.claude.json`. With `expect`, a folder no longer on that account is left alone (MOVED).
    A switch made is kept in signin_moves (`by`: tap or auto). `approve`: the pairs the owner read
    about and confirmed (signin_moves.approve_move); never for an automatic one. A switch that would draw other
    pairs than those is not made (REWORDED). An account in use in another folder is refused (HELD). Leaving an
    account that is not saved, a worker's own folder is switched only with `unsaved` "save" (it joins the saved
    list, also when it was removed from it) or "leave" (it is lost here); without either, UNSAVED, or UNKEPT where the
    account is saved and this sign-in of it is not. The core's folder asks only on "ask" (ASK_FIRST)."""
    try:
        with _locked(ws):
            if expect and current_key(cdir) != expect:
                return False, MOVED.format(label=(_index(ws).get(key) or {}).get("label") or "that account")
            approve = [tuple(p) for p in approve] if by == signin_moves.TAP else []
            if approve and approve != pairs_drawn(ws, cdir, key):
                return False, REWORDED.format(label=(_index(ws).get(key) or {}).get("label") or "that account")
            moved = _switch(ws, cdir, key, by, approve, unsaved)
    except OSError as e:
        return False, NOT_NOW.format(why=type(e).__name__)
    if moved[0] is True and by == signin_moves.TAP:
        _release_hold(ws, key)
    return moved


def _release_hold(ws: Path, key: str) -> None:
    """The owner's own switch to `key` worked: the automatic switch's hold on it is dropped."""
    try:
        import limit_switch
        limit_switch.release(ws, key)
    except Exception:  # noqa: BLE001 - advisory: the hold simply ends by itself
        pass


def _switch(ws: Path, cdir: Path, key: str, by: str = signin_moves.TAP, approve=(), unsaved: str = "") -> tuple:
    entry = _index(ws).get(key)
    if entry is None:
        return False, ("That account is no longer saved here. Nothing changed. Tap \"Add account\" to sign in to it.")
    label = entry["label"]
    own = core_of(cdir) is not None
    if blocked(cdir):
        return False, WORKER_CREDENTIALS_BLOCK if own else CREDENTIALS_BLOCK
    if _linked(cdir):
        return False, WORKER_LINK
    other = held_by(ws, cdir, key)
    if other and _key_in(_index(ws), cdir) != key:
        return False, HELD.format(label=label, who=_named(other))
    service = keychain_service(str(cdir))
    unread = f"Couldn't switch to {label}: its saved sign-in could not be read. Nothing changed."
    try:
        want = _usable(_parsed(_read(SAVED_SERVICE, key)))
    except Unanswered as e:
        return False, unread + _locked_hint(e)       # another read would only wait as long again
    except KeychainError:
        want = None
    if want is None:
        return _in_use(ws, cdir, key, entry) or (False, unread + ADD_AGAIN.format(label=label))
    try:
        before = _live_blob(cdir)
        # A signed-out core names no account. One that does, with no item, may have its sign-in elsewhere.
        if before is None and not own and current_key(cdir):
            return False, (f"Couldn't switch to {label}: this core's folder has no Claude Code sign-in in the "
                           "Keychain for me to replace, so its sessions may not read one there. Nothing changed. "
                           "Sign out in the app, then pick the account.")
        base = {} if before is None else _parsed(before)
        if not isinstance(base, dict):
            return False, (f"Couldn't switch to {label}: the folder's current sign-in record is not one I can "
                           "read, so I left it in place. Nothing changed. To use it, " + SIGN_IN_THERE.format(label=label))
        ask = _unsaved(ws, cdir, before, unsaved, UNSAVED) if own else ""
        if ask:
            return False, ask
        was = _let_go(ws, cdir, before, unsaved) if own else _settle(ws, cdir, before, add=True)
        account = _account_attr(service)
    except KeychainError as e:
        return False, f"Couldn't switch to {label}: the current sign-in could not be kept ({e}). Nothing changed.{_locked_hint(e) or IF_AGAIN.format(label=label)}"
    if was["kept"] and not was.get("newer") and was["current"] == key and current_key(cdir) == key:
        return None, f"Already using {label} — nothing to change."
    # The folder already holds a sign-in for `key` that no saved copy knows: only Replace may save it, and only
    # the owner's "leave" lets a worker's folder take the saved one instead.
    if (was["fp"] and not was["kept"] and was["current"] == key and current_key(cdir) == key
            and not (own and unsaved == "leave")):
        return None, IN_USE_UNSAVED.format(label=label)
    try:
        _fit(service, account, before, _with(base, want))   # before the checks that ask, renew a token or wait
    except Unwritable as e:
        return False, _not_written(label, e)
    if own:
        ask = _unkept(before, was, unsaved)
    else:
        # Only what a card can offer to keep: its fresh copy asks before each pick, so the next one goes through.
        lost = unsaved == "ask" and not was["kept"] and _signed_in(before) and was["current"] in _index(ws)
        ask = ASK_FIRST.format(label=was["label"]) if lost else ""
    if ask:
        return False, ask
    in_use = _signed_in(before) or (not own and bool(current_key(cdir)))
    try:
        fresh = _healthy(want, int(time.time() * 1000))
    except Unchecked as e:
        return False, _kept(UNCHECKED.format(label=label, why=e), in_use)
    if fresh is None:
        _mark_dead(ws, key)
        return False, _kept(EXPIRED.format(label=label), in_use)
    unkept = None
    if fresh is not want:
        try:
            _keep(ws, _index(ws), key, entry["account"], fresh, renewed=True)
        except (KeychainError, OSError):
            unkept = fresh  # the switch still carries it; the next card offers to save it
        want = fresh
    left = "" if was["kept"] or not _signed_in(before) else " " + LEFT_UNSAVED.format(label=_left_label(ws, was, key))
    after = _with(base, want)
    try:
        _fit(service, account, before, after)
    except Unwritable as e:
        return False, _renewal_told(_not_written(label, e), key, label, unkept)
    try:
        still = _live_blob(cdir) == before
    except Unanswered as e:
        return False, _renewal_told(f"Couldn't switch to {label}: the sign-in in use could not be checked again. "
                                    f"Nothing changed.{_locked_hint(e)}", key, label, unkept)
    except KeychainError:
        still = False
    # The checks above may have waited on the network: a sign-in Claude Code refreshed meanwhile is not replaced.
    if not still:
        return False, _renewal_told(MOVED.format(label=label), key, label, unkept)
    # So may a sign-in made in another folder, which takes no lock.
    try:
        other = held_by(ws, cdir, key)
    except OSError as e:
        return False, _renewal_told(NOT_NOW.format(why=type(e).__name__), key, label, unkept)
    if other and _key_in(_index(ws), cdir) != key:
        return False, _renewal_told(HELD.format(label=label, who=_named(other)), key, label, unkept)
    try:
        _write(service, account, after, new=before is None)
    except KeychainError as e:
        words = _undo(service, account, before, f"Couldn't switch to {label}: the sign-in could not be written ({e}).", after)
        again = IF_AGAIN.format(label=label) if words.endswith("Nothing changed.") else ""
        return False, _renewal_told(words + (_locked_hint(e) or again), key, label, unkept)
    was_acct = _identity(oauth_account(str(cdir)))
    try:
        _put_identity(cdir, entry["account"])
    except (OSError, ValueError) as e:
        ok, words = _reconcile(cdir, service, account, before, want, entry["account"], was_acct, label, left,
                               f"Couldn't switch to {label}: the folder's settings could not be updated ({type(e).__name__}).")
        return ok, words if ok else _renewal_told(words, key, label, unkept)
    left_key = account_digest(was_acct) or ""
    if signin_moves.record(ws, cdir, key, by, left={"key": left_key} if left_key else None,
                            confirmed=bool(approve) and by == signin_moves.TAP) and approve:
        signin_moves.approve_move(ws, approve, was_acct, entry["account"])
    try:
        accounts = _index(ws)
        _write_index(ws, {**accounts, key: dict(accounts.get(key, entry), at=int(time.time()))})
    except OSError:
        pass  # only the saved time is missed; the switch is made
    adopt = KEY_IN_USE if own and api_key_helper(str(cdir)) else f" {ADOPT}"
    return True, f"Switched to {label}.{adopt}{left}"


def _not_written(label: str, e: Unwritable) -> str:
    """The refusal of a switch to `label` whose record can't be written, and what the person can do."""
    return f"Couldn't switch to {label}: the sign-in is {e}. Nothing changed.{e.way(label)}"


def _renewal_told(words: str, key: str, label: str, unkept: Optional[dict]) -> str:
    """A refusal's `words`, saying so when a sign-in renewed on the way, whose save failed (`unkept`, else None), is not
    in `key`'s saved copy or can't be looked up there: the token it replaced may be spent."""
    if unkept is None:
        return words
    try:
        saved = _usable(_parsed(_read(SAVED_SERVICE, key)))
    except KeychainError:
        return words.replace("Nothing changed.", AS_WAS) + RENEWAL_UNSURE.format(label=label)
    if saved is not None and _fp(saved) == _fp(unkept):
        return words
    return words.replace("Nothing changed.", AS_WAS).replace(" Tap it again.", "") + RENEWAL_LOST.format(label=label)


def said_renewal(words: str) -> bool:
    """Whether a refusal says that a renewed sign-in was not saved, or may not have been."""
    return "saved sign-in was renewed just now" in str(words)


def no_room(ws: Path, cdir: Optional[Path], key: str) -> str:
    """The refusal a switch of `cdir` to `key` would end in because the record can't be written, so that it is told
    before the owner is asked to confirm; "" when it can, or when only the switch itself can tell. Writes nothing."""
    entry = _index(ws).get(key)
    if entry is None or cdir is None or blocked(cdir) or current_key(cdir) == key:
        return ""
    service = keychain_service(str(cdir))
    try:
        want, before = _usable(_parsed(_read(SAVED_SERVICE, key))), _live_blob(cdir)
        base = _parsed(before)
        if want is not None and isinstance(base, dict):
            _fit(service, _account_attr(service), before, _with(base, want))
    except Unwritable as e:
        return _not_written(entry["label"], e)
    except KeychainError:
        pass
    return ""


def _kept(words: str, in_use: bool) -> str:
    """A refusal's `words` for a folder that had no account in use to keep."""
    return words if in_use else words.replace(KEPT, NOT_SWITCHED) + " Nothing changed."


def _unsaved(ws: Path, cdir: Path, before: Optional[str], answer: str, ask: str) -> str:
    """Why a worker's folder may not let go of the sign-in in `before` yet: `ask` for an account that is not
    saved while the owner's `answer` ("save" or "leave") is not given; "" when it may."""
    leaving = _oauth_of(before)
    acct = _identity(oauth_account(str(cdir)))
    named, accounts = account_digest(acct), _index(ws)
    if not _signed_in(before) or named in accounts or (leaving and _owner(accounts, _fp(leaving)) is not None):
        return ""
    if answer not in ("save", "leave"):
        return ask.format(label=label_of(acct) if named else "one I can't name")
    return UNNAMED if answer == "save" and not (named and leaving) else ""


def _let_go(ws: Path, cdir: Path, before: Optional[str], answer: str) -> dict:
    """_settle for a worker's own folder that is to let go of the sign-in in `before`; one that fails is a sign-in not kept. On the
    `answer` "save", an account not saved yet joins by its name unless the profile says the sign-in is another's. A copy saved
    before is replaced only by a proven one, whatever the answer: a session may have put another account's back under this name."""
    acct = _identity(oauth_account(str(cdir)))
    key, oauth = account_digest(acct) or "", _oauth_of(before)
    try:
        add, accounts = answer == "save", _index(ws)
        if add and key and oauth and key not in accounts and _owner(accounts, _fp(oauth)) is None:
            add = _proven(oauth) in ("", key)
        return _settle(ws, cdir, before, add=add)
    except (KeychainError, OSError):
        return {"current": key, "kept": False, "label": label_for(ws, key, acct) if acct else "", "fp": _fp(oauth) if oauth else ""}


def _unkept(before: Optional[str], was: dict, answer: str) -> str:
    """Why a worker's folder may not let go of the sign-in in `before`: it was not kept (`was`), and the owner's `answer` is
    not to leave it. "" when it may."""
    if was["kept"] or answer == "leave" or not _signed_in(before):
        return ""
    if answer == "save":
        return STILL_UNKEPT.format(label=was["label"]) if _oauth_of(before) and was["label"] else UNNAMED
    return UNKEPT.format(label=was["label"])


def sign_out(ws: Path, cdir: Path, unsaved: str = "") -> tuple:
    """(ok, words): a worker's own folder left without a sign-in, so its account is free for the others. Its
    account's saved copy is renewed first when it can be; one that is not saved is asked about as in `switch`."""
    if core_of(cdir) is None:
        return False, "That is not a worker's own folder. Nothing changed."
    if blocked(cdir):
        return False, "This worker keeps its sign-in in a plain file, so I can't sign it out here. Nothing changed."
    try:
        if _linked(cdir):
            return False, WORKER_LINK
        named = _has_settings(cdir)
    except (OSError, ValueError):
        return False, WORKER_UNREADABLE
    service = keychain_service(str(cdir))
    try:
        with _locked(ws):
            before = _live_blob(cdir)
            ask = _unsaved(ws, cdir, before, unsaved, OUT_UNSAVED)
            if ask:
                return False, ask
            was = _let_go(ws, cdir, before, unsaved)
            if _live_blob(cdir) != before:
                return False, "The sign-in changed while I was saving it, so this worker is still signed in. Try again."
            ask = _unkept(before, was, unsaved)
            if ask:
                return False, ask
            # The name goes first: a file that can't be written then stops this with the sign-in still there.
            was_acct = oauth_account(str(cdir))
            if named:
                try:
                    _put_identity(cdir, None)
                except (OSError, ValueError):
                    return False, WORKER_UNWRITABLE
            try:
                if before is not None:
                    _delete(service, _account_attr(service))
                    if _read(service) is not None:
                        raise KeychainError("it is still there")
            except KeychainError:
                if was_acct is not None:
                    _put_identity(cdir, was_acct)
                raise
    except (KeychainError, OSError, ValueError) as e:
        return False, f"I couldn't confirm that this worker is signed out ({type(e).__name__}). Try again."
    lost = _signed_in(before) and not was["kept"]
    return True, "Signed this worker out." + (" Its latest sign-in wasn't saved, so using that account again may need "
                                              "a new sign-in." if lost else "")


def _has_settings(cdir: Path) -> bool:
    """Whether the folder has a `.claude.json`; OSError or ValueError when it can't be looked up or read."""
    try:
        os.lstat(cdir / ".claude.json")     # exists() reads a permission error as "absent"
    except FileNotFoundError:
        return False
    if not isinstance(json.loads((cdir / ".claude.json").read_text(encoding="utf-8")), dict):
        raise ValueError("not an object")
    return True


def left_unchanged(ok, words: str) -> bool:
    """Whether a `switch` answer says the folder is as it was: already there, or refused in words that
    say nothing changed. A failed switch that could not confirm its own undo is not."""
    return ok is None or (ok is False and ("Nothing changed." in words or AS_WAS in words or "so I kept the account in use" in words))


def said_reworded(words: str) -> bool:
    """Whether a confirmed `switch` was not made because what the owner read no longer holds."""
    return any(words.startswith(w.split("{")[0]) for w in (REWORDED, MOVED))


def said_left_unsaved(words: str) -> str:
    """The sentence of a switch made saying that the sign-in it left was not saved, "" when it was."""
    got = re.search(re.escape(LEFT_UNSAVED).replace(re.escape("{label}"), ".*?"), words)
    return got.group(0) if got else ""


def said_unsaved(words: str) -> bool:
    """Whether a `switch` or `sign_out` answer asks what to do with the unsaved account being left."""
    return any(str(words).startswith(w.split("{")[0]) for w in (UNSAVED, OUT_UNSAVED, UNKEPT))


def said_locked(words: str) -> bool:
    """Whether a `switch` answer says the Keychain gave no answer in time."""
    return MAY_BE_LOCKED in str(words)


def said_moved(words: str) -> bool:
    """Whether a `switch` answer is the one for a sign-in that changed under it (MOVED)."""
    return str(words).startswith(MOVED.split("{")[0])


def _mark_dead(ws: Path, key: str) -> None:
    """Note (no secret) that the endpoint refused `key`'s saved refresh token; a save of another one clears that."""
    try:
        accounts = _index(ws)
        if key in accounts:
            _write_index(ws, {**accounts, key: dict(accounts[key], dead=True)})
    except OSError:
        pass  # the card offers it as before; the next tap is refused again


def _in_use(ws: Path, cdir: Path, key: str, entry: dict) -> Optional[tuple]:
    """The no-change answer when the folder's sign-in is `key`'s own, read without `key`'s saved copy; else
    None. A sign-in the index knows as `key`'s is saved again when it can be."""
    try:
        oauth = _oauth_of(_live_blob(cdir))
    except KeychainError:
        return None
    owner = _owner(_index(ws), _fp(oauth)) if oauth else None
    if oauth is None or current_key(cdir) != key or owner not in (None, key):
        return None
    if owner is None:
        return None, IN_USE_UNSAVED.format(label=entry["label"])
    try:
        _keep(ws, _index(ws), key, entry["account"], oauth)
    except (KeychainError, OSError):
        pass  # still the account in use; the copy is saved again on a later card
    return None, f"Already using {entry['label']} — nothing to change."


class Unchecked(Exception):
    """Whether a saved sign-in works could not be told; the words name no secret."""


def _token_post(body: bytes) -> tuple:
    """(HTTP status, body) from the token endpoint; raises on no answer."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"content-type": "application/json", "accept": "application/json",
                                          "user-agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=REFRESH_TIMEOUT_S) as r:
            return r.status, r.read(65536)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(65536)
        except Exception:  # noqa: BLE001 — an unreadable refusal body reads as no body
            return e.code, b""


def _healthy(oauth: dict, now_ms: int) -> Optional[dict]:
    """`oauth` while it is unexpired, a refreshed copy when its refresh token still works, None when the
    endpoint refuses it; Unchecked when it cannot be told (never taken as working)."""
    exp = oauth.get("expiresAt")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > now_ms + FRESH_FOR_MS:
        return oauth
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": oauth["refreshToken"],
                       "client_id": CLIENT_ID}).encode("utf-8")
    try:
        status, text = _token_post(body)
    except Exception as e:  # noqa: BLE001 — any failure to get an answer is "not known", never "works"
        raise Unchecked(f"no answer: {type(e).__name__}") from None
    if status in (400, 401, 403):
        # Only the endpoint's own verdict on the token is "expired"; a proxy or WAF refusal is not.
        err = _parsed(text.decode("utf-8", "replace") if isinstance(text, bytes) else text)
        if isinstance(err, dict) and err.get("error") == "invalid_grant":
            return None
        raise Unchecked(f"HTTP {status}")
    if status != 200:
        raise Unchecked(f"HTTP {status}")
    data = _parsed(text.decode("utf-8", "replace") if isinstance(text, bytes) else text)
    access = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(access, str) or not access:
        raise Unchecked("an answer I couldn't read")
    secs = data.get("expires_in")
    ok = isinstance(secs, (int, float)) and not isinstance(secs, bool) and math.isfinite(secs)
    expires = now_ms + int(secs * 1000) if ok else 0
    if expires <= now_ms + FRESH_FOR_MS:
        raise Unchecked("an answer with no expiry")
    renewed = data.get("refresh_token")
    return dict(oauth, accessToken=access, refreshToken=renewed if isinstance(renewed, str) and renewed
                else oauth["refreshToken"], expiresAt=expires)


def _left_label(ws: Path, was: dict, key: str) -> str:
    """The account being left: the folder's own when it is not the target, else the one last switched to; "it" where the
    folder names none, as then nothing says whose it is."""
    if not was["current"]:
        return "it"
    if was["current"] and was["current"] != key and was["label"]:
        return (_index(ws).get(was["current"]) or was)["label"]
    others = [v for k, v in _index(ws).items() if k != key]
    last = max(others, key=lambda v: v.get("at") if isinstance(v.get("at"), int) else 0, default=None)
    return last["label"] if last else "it"


def _holds(service: str, oauth: Optional[dict]) -> bool:
    """Whether the folder's item reads back as `oauth`'s sign-in, by fingerprint; never printed."""
    try:
        live = _oauth_of(_read(service))
    except KeychainError:
        return False
    return live is not None and oauth is not None and _fp(live) == _fp(oauth)


def _reconcile(cdir: Path, service: str, account: str, before: Optional[str], token: dict, want: dict, was: Optional[dict],
               label: str, left: str, words: str) -> tuple:
    """After a settings write that failed, possibly after its rename: the outcome both stores show, read back."""
    now = _identity(oauth_account(str(cdir)))
    if now == want:
        if _holds(service, token):
            return True, f"Switched to {label}. {ADOPT}{left}"
        return False, (f"{words} The folder's settings name {label}, but I couldn't confirm its sign-in in the "
                       "Keychain; ask me for the account card to check.")
    words = _undo(service, account, before, words, token)
    if words.endswith(" Nothing changed.") and not _is_back(service, before):
        words = words.replace(" Nothing changed.", "") + (" I couldn't confirm the previous sign-in is back in the "
                                                          "Keychain; ask me for the account card to check.")
    # A sign-in made meanwhile came with its own name in the settings.
    if now != was and (was is not None or before is None) and not words.endswith(LEFT_ANOTHER):
        try:
            _put_identity(cdir, was)
        except (OSError, ValueError):
            pass
        if _identity(oauth_account(str(cdir))) != was:
            return False, (words.replace(" Nothing changed.", "") + " The folder's settings may name another account "
                           "now; ask me for the account card to check.")
    return False, words


def _is_back(service: str, before: Optional[str]) -> bool:
    """Whether the folder's item is as it was: the same sign-in, or none when there was none."""
    if before is not None:
        return _holds(service, _oauth_of(before))
    try:
        return _read(service) is None
    except KeychainError:
        return False


def _undo(service: str, account: str, before: Optional[str], words: str, wrote: object = None) -> str:
    """The folder's item put back to `before`, over nothing but the sign-in just written (`wrote`) or an item that holds
    none: any other sign-in there was made or refreshed meanwhile, and stays."""
    try:
        there = _read(service)
        live, was, mine = _oauth_of(there), _oauth_of(before), wrote if isinstance(wrote, dict) else _oauth_of(wrote)
        if there == before or (live and was and _fp(live) == _fp(was)):
            return words + " Nothing changed."
        ours = there == wrote or bool(live and mine and _fp(live) == _fp(mine))
        if not ours and (live or before is None):
            return words + LEFT_ANOTHER
        if before is None:
            _delete(service, account)
        else:
            _write(service, account, before)
    except KeychainError:
        return words + " The previous sign-in could not be put back; ask me for the account card to check."
    return words + " Nothing changed."


def busy(ws: Path) -> bool:
    """Whether a save, switch or forget holds the saved sign-ins' lock right now."""
    from file_lock import try_lock_fd, unlock_fd
    path = ws.joinpath(*LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if try_lock_fd(fd):
            unlock_fd(fd)
            return False
        return True
    finally:
        os.close(fd)


# ── an account added in a folder of its own ───────────────────────────────────────────────────────

class NotAdded(Exception):
    """The new sign-in could not be saved; the words name no secret."""


class PartialSave(NotAdded):
    """The new sign-in's item may be in the Keychain while the list does not name it; words for the owner."""


PENDING = ("state", "claude-signins.pending.json")
NOT_KEPT = ("I couldn't save the new sign-in in this Mac's Keychain, so the saved sign-ins are as they were. "
            "Nothing changed in the core. Tap Add account… to try again.")
NOT_LISTED = ("I couldn't update my list of saved accounts, so I put the saved sign-ins back as they were. "
              "Nothing changed in the core. Tap Add account… to try again.")
LISTED_LATER = ("The new sign-in for {label} is saved in this Mac's Keychain, but my list of saved accounts couldn't "
                "be updated; I'll add it the next time you ask for the account card. Nothing changed in the core.")
UNCONFIRMED = ("I couldn't confirm the new sign-in for {label} was saved in this Mac's Keychain, nor put the saved "
               "sign-ins back as they were. Nothing changed in the core. The next account card lists it only if it "
               "is there; ask me for the card to check.")
FINISHED = "An add of {labels} was cut off before my list was updated; it's saved and listed now, not in use."


def staging_service(staging: Path, cdir: Optional[Path]) -> str:
    """The staging folder's Keychain service, only when it is not the core folder's (nor the same folder)."""
    service = keychain_service(str(staging))
    if not service or (cdir is not None and (service == keychain_service(str(cdir))
                                             or os.path.realpath(staging) == os.path.realpath(cdir))):
        raise NotAdded("the new sign-in's folder is the core's own")
    return service


def adopt(ws: Path, staging: Path, cdir: Optional[Path] = None) -> dict:
    """{key, label, replaced}: the sign-in Claude Code made in `staging` saved as that account's saved
    sign-in, replacing a saved copy for the same account (its provenance is known: the owner just made
    it). Reads only the staging folder's own item and `.claude.json`; the core's are never touched.

    An intent (key, identity, the new token's fingerprint; no secret) is written before the Keychain is,
    and cleared once both stores agree, so an add cut off between its two writes is finished by `reconcile`."""
    service = staging_service(staging, cdir)
    acct = _identity(oauth_account(str(staging)))
    key = account_digest(acct)
    if not key:
        raise NotAdded("the new sign-in names no account")
    oauth = _oauth_of(_read(service))
    if oauth is None:
        raise NotAdded("the new sign-in is not in the Keychain")
    with _locked(ws):
        accounts = _index(ws)
        if _owner(accounts, _fp(oauth)) not in (None, key):
            raise NotAdded("that sign-in is saved for another account")
        replaced = key in accounts
        previous = _read(SAVED_SERVICE, key)
        try:
            _intend(ws, key, {"account": acct, "fp": _fp(oauth)})
        except OSError:
            raise NotAdded("my list of saved accounts can't be written") from None
        try:
            _keep(ws, accounts, key, acct, oauth)
        except (OSError, KeychainError) as e:
            if not _put_back(key, previous):
                said = LISTED_LATER if _holds_saved(key, _fp(oauth)) else UNCONFIRMED
                raise PartialSave(said.format(label=label_for(ws, key, acct))) from None
            _forget_intent(ws, key)
            raise PartialSave(NOT_KEPT if isinstance(e, KeychainError) else NOT_LISTED) from None
        _forget_intent(ws, key)
    return {"key": key, "label": label_for(ws, key, acct), "replaced": replaced, "fp": _fp(oauth)}


RENEWED = "Signed in again as {label}. " + ADOPT
NOT_IN_USE = ("{label}'s new sign-in is saved, but I couldn't put it in use: {why}. Pick {label} on the account card "
              "to use it.")


def live_mark(cdir: Path) -> str:
    """A non-reversible 16-hex mark of the core folder's Keychain item as it is now, bound to that folder's
    item name (so the same item in another folder marks apart), to tell later whether either changed; never
    the item. KeychainError when it cannot be read."""
    return _mark_of(keychain_service(str(cdir)), _live_blob(cdir))


def _mark_of(service: str, blob: Optional[str]) -> str:
    text = f"sutando-claude-item|{service}|" + ("\0none" if blob is None else blob)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def put_in_use(ws: Path, cdir: Path, key: str, fp: str, start: str = "") -> tuple:
    """(ok, words): the sign-in the owner just made for `key` (saved by `adopt`, fingerprint `fp`) put in the
    core's folder in place of the one there, expired or not, with `key`'s identity. Unlike `switch`, the
    folder's sign-in is never saved over `key`'s copy (it is the one being replaced), and no health check
    is made (it was made a moment ago). Another account's sign-in being left is saved as a switch saves it.
    `start`: the folder item's `live_mark` when the sign-in began; an item that changed since is left alone."""
    try:
        with _locked(ws):
            return _put_in_use(ws, cdir, key, fp, start)
    except OSError as e:
        return False, NOT_IN_USE.format(label="The account", why=type(e).__name__)


def _put_in_use(ws: Path, cdir: Path, key: str, fp: str, start: str) -> tuple:
    entry = _index(ws).get(key)
    if entry is None:
        return False, "That account is no longer saved here, so I put nothing in use. Nothing changed in the core."
    label = entry["label"]
    if blocked(cdir):
        return False, CREDENTIALS_BLOCK
    other = held_by(ws, cdir, key)
    if other and _key_in(_index(ws), cdir) != key:
        return False, NOT_IN_USE.format(label=label, why=f"{_named(other)} is using that account")
    service = keychain_service(str(cdir))
    try:
        want = _usable(_parsed(_read(SAVED_SERVICE, key)))
        before = _live_blob(cdir)
    except KeychainError as e:
        return False, NOT_IN_USE.format(label=label, why=f"the Keychain could not be read ({e})")
    if want is None or _fp(want) != fp:
        return False, NOT_IN_USE.format(label=label, why="its saved copy changed meanwhile")
    if not start or _mark_of(service, before) != start:
        return False, NOT_IN_USE.format(label=label, why="the core's sign-in changed while you were signing in")
    # As in a switch: a signed-out core names no account, and takes one.
    base = {} if before is None and not current_key(cdir) else _parsed(before)
    if not isinstance(base, dict):
        return False, NOT_IN_USE.format(label=label, why="this core's folder has no Claude Code sign-in in the "
                                                          "Keychain I can replace, so sign out in the app first")
    old = _oauth_of(before)
    try:
        if current_key(cdir) != key and not (old and _owner(_index(ws), _fp(old)) == key):
            _settle(ws, cdir, before)
        account = _account_attr(service)
        still = _live_blob(cdir) == before
    except KeychainError as e:
        return False, NOT_IN_USE.format(label=label, why=f"the Keychain could not be read ({e})")
    if not still:
        return False, NOT_IN_USE.format(label=label, why="the sign-in in use changed while I was saving it")
    after = _with(base, want)
    # As in a switch: saving the one being left may have waited on the network.
    other = held_by(ws, cdir, key)
    if other and _key_in(_index(ws), cdir) != key:
        return False, NOT_IN_USE.format(label=label, why=f"{_named(other)} is using that account")
    try:
        _fit(service, account, before, after)
        _write(service, account, after, new=before is None)
    except Unwritable as e:
        return False, f"{label}'s new sign-in is saved, but I couldn't put it in use: the sign-in is {e}.{e.way(label)}"
    except KeychainError as e:
        return False, _undo(service, account, before, NOT_IN_USE.format(label=label, why=f"the write failed ({e})"),
                            want)
    was_acct = _identity(oauth_account(str(cdir)))
    if was_acct != entry["account"]:
        try:
            _put_identity(cdir, entry["account"])
        except (OSError, ValueError) as e:
            ok, words = _reconcile(cdir, service, account, before, want, entry["account"], was_acct, label, "",
                                   NOT_IN_USE.format(label=label, why="the folder's settings could not be updated "
                                                                      f"({type(e).__name__})"))
            return ok, RENEWED.format(label=label) if ok else words
    try:
        accounts = _index(ws)
        _write_index(ws, {**accounts, key: dict(accounts.get(key, entry), at=int(time.time()))})
    except OSError:
        pass  # only the saved time is missed; the sign-in is in use
    return True, RENEWED.format(label=label)


def _holds_saved(key: str, fp: str) -> bool:
    """Whether a fresh read finds `key`'s saved item to be the sign-in with fingerprint `fp`."""
    try:
        oauth = _usable(_parsed(_read(SAVED_SERVICE, key)))
    except KeychainError:
        return False
    return oauth is not None and _fp(oauth) == fp


def _put_back(key: str, previous: Optional[str]) -> bool:
    """The saved item for `key` as it was before an add (gone if there was none); whether it reads back so."""
    try:
        if previous is None:
            _delete(SAVED_SERVICE, key)
        elif _read(SAVED_SERVICE, key) != previous:
            _write(SAVED_SERVICE, key, previous)
        return _read(SAVED_SERVICE, key) == previous
    except KeychainError:
        return False


def _intents(ws: Path) -> dict:
    try:
        data = json.loads(ws.joinpath(*PENDING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _intend(ws: Path, key: str, intent: Optional[dict]) -> None:
    from local_record import write_whole
    intents = _intents(ws)
    if intent is None:
        intents.pop(key, None)
    else:
        intents[key] = intent
    if intents:
        write_whole(ws.joinpath(*PENDING), intents)
    else:
        ws.joinpath(*PENDING).unlink(missing_ok=True)


def _forget_intent(ws: Path, key: str) -> None:
    """Done with an add's intent; one that cannot be cleared is settled by the next `reconcile` all the same."""
    try:
        _intend(ws, key, None)
    except OSError:
        pass


def reconcile(ws: Path) -> list:
    """Finish each add an interruption left between its Keychain write and its index write; call under the
    lock. An intent whose fingerprint the saved item now has is listed (the owner made that sign-in); any
    other (the write never happened, or was put back) is dropped. The labels listed, for the card to say."""
    intents = _intents(ws)
    if not intents:
        return []
    accounts, listed = _index(ws), []
    for key, intent in intents.items():
        acct = intent.get("account") if isinstance(intent, dict) else None
        if not (isinstance(acct, dict) and account_digest(acct) == key and isinstance(intent.get("fp"), str)):
            continue
        oauth = _usable(_parsed(_read(SAVED_SERVICE, key)))
        if oauth is None or _fp(oauth) != intent["fp"]:
            continue
        if intent["fp"] not in (accounts.get(key) or {}).get("fps", []):
            listed.append(key)
        fps = [f for f in (accounts.get(key) or {}).get("fps") or [] if f != intent["fp"]][-(FP_KEPT - 1):]
        accounts[key] = {"label": label_of(acct), "account": acct, "fps": fps + [intent["fp"]], "at": int(time.time())}
    _write_index(ws, accounts)
    ws.joinpath(*PENDING).unlink(missing_ok=True)
    return [label_for(ws, key, accounts[key]["account"]) for key in listed]


def drop_staging(staging: Path, cdir: Optional[Path] = None) -> None:
    """Delete the staging folder's Keychain item(s) and the folder itself; never the core's."""
    import shutil
    service = staging_service(staging, cdir)
    for _ in range(8):
        r = _security(["delete-generic-password", "-s", service])
        if r.returncode == NOT_FOUND:
            break
        if r.returncode != 0:
            raise KeychainError(f"security exited {r.returncode}")
    shutil.rmtree(staging, ignore_errors=True)


def forget(ws: Path, cdir: Optional[Path], key: str) -> tuple:
    """(ok, words): the saved sign-in's item and index entry removed; never an account in use, by a worker
    either, nor one while the folder that would tell (`cdir`) is not known."""
    try:
        with _locked(ws):
            accounts = _index(ws)
            entry = accounts.get(key)
            if entry is None:
                return False, "That account is no longer saved here."
            if cdir is None:
                return False, UNKNOWN_FOLDER
            if key in (current_key(cdir), _key_in(accounts, cdir)):
                return False, f"{entry['label']} is the account in use, so I kept it."
            other = held_by(ws, cdir, key)
            if other:
                return False, f"{entry['label']} is in use by {_named(other)}, so I kept it."
            # Recorded before anything is removed, so a copy the desktop app still keeps does not bring it back.
            noted = forgotten_signins.note_who(forgotten_signins.path_of(ws, "claude"), key, entry.get("account"),
                                               tuple(entry.get("fps") or ()))
            forgotten_signins.add(forgotten_signins.path_of(ws, "claude"), key)
            _delete(SAVED_SERVICE, key)
            accounts.pop(key)
            try:
                _write_index(ws, accounts)
            except OSError as e:
                return False, (f"I removed {entry['label']}'s saved sign-in, but couldn't update my list "
                               f"({type(e).__name__}), so the card may still show it. Tap Forget again to tidy it.")
    except forgotten_signins.Unreadable:
        return False, forgotten_signins.not_removed(forgotten_signins.path_of(ws, "claude"))
    except (KeychainError, OSError) as e:
        return False, f"Couldn't forget that account ({type(e).__name__}). It is still saved."
    return True, f"Forgot {entry['label']}. It is no longer saved on this computer." + \
        ("" if noted else forgotten_signins.who_unread(forgotten_signins.path_of(ws, "claude")))


# ── one-time move of the desktop app's copies ────────────────────────────────────────────────────
# Its store: `<app data>/accounts/claude/index.json` (key → label) and Keychain items DESKTOP_PREFIX + key.

IMPORT_UNCONFIRMED = "whose sign-in it is has not been confirmed yet, so it was left for the next start"
IMPORT_REFUSED = "Anthropic didn't accept it, so whose it is can't be confirmed and it was left as it is"
UNRESOLVED = "it may be an account you removed, and whose sign-in it is could not be confirmed yet"
UNPLACED = "it may be an account you removed, and nothing here can tell, so it was left as it is"


def _part_keys(acct: Optional[dict]) -> tuple:
    """The keys `acct` would have had with only some of its three identity parts kept."""
    parts = ("accountUuid", "organizationUuid", "emailAddress")
    kept = [(a,) for a in parts] + [(a, b) for i, a in enumerate(parts) for b in parts[i + 1:]]
    keys = (account_digest({k: (acct or {}).get(k) for k in some}) for some in kept)
    return tuple(k for k in keys if k)


def _under_kept_email(meta: Optional[dict], proven: Optional[dict], removed: dict) -> str:
    """What the account the profile named is to the removed ones if its address changed since the desktop kept
    `meta`: SAME when its ids with the kept address are a removed key, HELD when a part of them is one."""
    if not (removed and meta and proven):
        return ""
    before = dict(proven, emailAddress=meta.get("emailAddress"))
    if account_digest(before) in removed:
        return forgotten_signins.SAME
    return forgotten_signins.HELD if any(k in removed for k in _part_keys(before)) else ""


DESKTOP_PREFIX = "space.ag2.app.sutando-claude-account."
DESKTOP_INDEX, DESKTOP_RETIRED = "index.json", "index.migrated.json"
# {desktop key: {fp, key}}: the account a desktop copy was found to be, so it is not asked about again while unchanged.
DESKTOP_SEEN = ("state", "claude-signins-desktop-seen.json")
DESKTOP_TOLD = ("state", "claude-signins-desktop-told.json")


def _profile_account(oauth: dict) -> Optional[dict]:
    """The `oauthAccount`-shaped identity Anthropic's profile names for `oauth`'s access token; None
    unless a 200 answer names the account id, the organisation id and the email."""
    return _profile_asked(oauth)[0]


def _profile_asked(oauth: dict) -> tuple:
    """(`_profile_account`'s answer, refused). Refused: the profile answered that it does not take this
    token (401 or 403, as for an expired sign-in), which asking again will not change; no answer may."""
    try:
        status, text = _profile_get(oauth["accessToken"])
    except Exception:  # noqa: BLE001 — no answer is no proof
        return None, False
    return _profile_named(status, text), status in (401, 403)


def _profile_named(status: int, text: object) -> Optional[dict]:
    data = _parsed(text.decode("utf-8", "replace") if isinstance(text, bytes) else text) if status == 200 else None
    who, org = (data.get(k) if isinstance(data, dict) else None for k in ("account", "organization"))
    if not (isinstance(who, dict) and isinstance(org, dict)):
        return None
    acct = {"accountUuid": who.get("uuid"), "emailAddress": who.get("email"), "organizationUuid": org.get("uuid")}
    if not all(isinstance(v, str) and v for v in acct.values()):
        return None
    if isinstance(org.get("name"), str) and org["name"]:
        acct["organizationName"] = org["name"]
    return acct


def _desktop_meta(store: Path, key: str) -> Optional[dict]:
    try:
        meta = json.loads((store / f"{key}.account.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    meta = _identity(meta)
    return meta if account_digest(meta) else None


def _read_seen(ws: Path) -> dict:
    try:
        data = json.loads(ws.joinpath(*DESKTOP_SEEN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _read_told(ws: Path) -> dict:
    """{desktop key: fingerprint} of the held copies the owner was shown a line about."""
    try:
        data = json.loads(ws.joinpath(*DESKTOP_TOLD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    told = data.get("told") if isinstance(data, dict) else None
    return {k: v for k, v in told.items() if isinstance(v, str)} if isinstance(told, dict) else {}


def untold(ws: Path, left: list) -> list:
    """The copies in `left` that were held for good and that the owner was not shown a line about yet."""
    told = _read_told(ws)
    return [x for x in left if x.get("held") and told.get(x["key"]) != x["fp"]]


def mark_told(ws: Path, copies: list) -> None:
    """The owner was shown the line about `copies`. OSError when it cannot be kept: it is then shown again."""
    from local_record import write_whole
    with _locked(ws):
        write_whole(ws.joinpath(*DESKTOP_TOLD), {"v": 1, "told": {**_read_told(ws), **{x["key"]: x["fp"] for x in copies}}})


def _read_desktop_index(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if KEY_RE.fullmatch(str(k)) and isinstance(v, str)} \
        if isinstance(data, dict) else {}


def import_desktop(ws: Path, store: Path, retire: bool = False) -> dict:
    """{imported, duplicates, left, retired, forgotten}: the desktop app kept the core's sign-ins keyed by the email alone,
    so one email in two organisations kept one copy. Every copy in the desktop's store added to this one under the
    account its token is, unless this store already holds that sign-in (same token fingerprint) or a working
    copy of that account (it is the one the core last kept). The account is the one Anthropic's profile names
    for the token; with no answer, the identity the desktop kept beside the copy. A copy that holds no
    sign-in, or whose account cannot be told, is left and reported; `retry` says whether a later run may take
    it (an unreadable item, a failed save, no answer about whose it is). Nothing in the Keychain is deleted.
    A copy of an account the owner removed here (forgotten_signins) is not added again, and counted in
    `forgotten`; while that list cannot be read nothing new is added, each such copy left with `retry`.
    Whose a copy is by the desktop's kept identity alone (the profile gave no answer, or refused the token,
    as it does an expired one) is never remembered: that identity may be another organisation's on the same
    email. Beside an account saved here, working or marked expired, such a copy is left and changes
    nothing: with `retry` after no answer, so the next run asks the profile again; without `retry` after a
    refusal beside a working one (an older, expired copy of a saved account), so the import can settle. Beside
    one marked expired a refusal keeps `retry`: only the copy's access token was refused, and it may be the
    sign-in that still works. It is still not remembered, so each run asks once.
    A copy that cannot be told from a removed account is neither added nor counted. With no answer it is left
    with `retry` until the profile says whose it is. When asking again will not change it (the token refused, or
    the owner named and what was removed on record only in part) it is left without `retry` and with `held`,
    `fp` and `name`, for the one line the owner is shown about it (`untold`, `mark_told`); signing in to that
    account brings it back.

    With `retire`, a desktop entry leaves the desktop's index (for `index.migrated.json`) only once the copy here
    that covers it, imported or already held, is listed and reads back as a usable sign-in now; one that does not
    stays in the desktop's index and is reported as left."""
    store = Path(store)
    listed = _read_desktop_index(store / DESKTOP_INDEX)
    imported, duplicates, left, moved, forgotten = [], 0, [], [], 0
    with _locked(ws):
        accounts = _index(ws)
        seen = _read_seen(ws)
        removed = forgotten_signins.read(forgotten_signins.path_of(ws, "claude"))
        who = forgotten_signins.read_who(forgotten_signins.path_of(ws, "claude"))
        for dkey in sorted(listed):
            try:
                oauth = _oauth_of(_read(DESKTOP_PREFIX + dkey))
            except KeychainError as e:
                left.append({"key": dkey, "why": f"its Keychain copy could not be read ({e})", "retry": True})
                continue
            if oauth is None:
                left.append({"key": dkey, "why": "its Keychain copy holds no sign-in", "retry": False})
                continue
            fp = _fp(oauth)
            # The account resolved before is a lookup shortcut only; retiring reads the copy here back regardless.
            cached = seen.get(dkey) or {}
            owner = _owner(accounts, fp) or (cached.get("key") if cached.get("fp") == fp else None)
            if owner in accounts:
                duplicates += 1
                moved.append((dkey, owner, ""))
                continue
            if removed and (owner in removed and forgotten_signins.removed_whole(who, owner)
                            or forgotten_signins.was_removed(who, removed, fp)):
                forgotten += 1
                continue
            meta, (proven, refused) = _desktop_meta(store, dkey), _profile_asked(oauth)
            # The profile says whose the token is; the desktop's kept identity adds names when it agrees.
            acct = meta if meta and (proven is None or account_digest(meta) == account_digest(proven)) else proven
            key = account_digest(acct) if acct else None
            if not key:
                left.append({"key": dkey, "why": UNPLACED, "retry": False, "held": True, "fp": fp, "name": ""}
                            if refused and removed else
                            {"key": dkey, "why": "whose sign-in it is could not be told", "retry": True})
                continue
            entry = accounts.get(key)
            # Whose it is by the desktop's kept identity alone (no answer, or the token refused) may be wrong,
            # one email in two organisations: beside a saved account it is left for the next run, unremembered.
            if entry is not None and proven is None:
                # Refused beside a working account: settled. Beside an expired one the copy may be what still works.
                left.append({"key": dkey, "why": IMPORT_REFUSED if refused else IMPORT_UNCONFIRMED,
                             "retry": not refused or entry.get("dead") is True})
                continue
            if entry is not None and entry.get("dead") is not True:
                duplicates += 1
                moved.append((dkey, key, ""))
                seen[dkey] = {"fp": fp, "key": key}
                continue
            if entry is None and removed is None:
                left.append({"key": dkey, "why": forgotten_signins.unread(forgotten_signins.path_of(ws, "claude")), "retry": True})
                continue
            # Only the profile's word makes it the removed one: the kept identity may be another organisation's.
            if entry is None and key in removed and proven is not None:
                forgotten += 1
                seen[dkey] = {"fp": fp, "key": key}
                continue
            if entry is None and removed and who is None:
                left.append({"key": dkey, "why": forgotten_signins.unread(forgotten_signins.who_path(
                    forgotten_signins.path_of(ws, "claude"))), "retry": True})
                continue
            # Unconfirmed now, but an earlier run knew it: a removed account with no parts on record, or one held.
            known = proven is None and (owner in (removed or ()) or (cached.get("fp") == fp and cached.get("held")))
            what = "" if entry is not None or not removed else forgotten_signins.HELD if key in removed or known \
                else forgotten_signins.could_be(who, removed, acct, _part_keys(acct), proven is not None)
            moved_from = ""
            if entry is None and removed and not what:
                what = _under_kept_email(meta, proven, removed)
                moved_from = (meta or {}).get("emailAddress") or ""
            # The removed account under another spelling of its email: so only when the profile says so.
            if what and proven is not None:
                seen[dkey] = {"fp": fp, "key": key, "held": True}
            if what == forgotten_signins.SAME and proven is not None:
                forgotten += 1
                continue
            if what:
                left.append({"key": dkey, "why": UNRESOLVED, "retry": True} if proven is None and not refused else
                            {"key": dkey, "why": UNPLACED, "retry": False, "held": True, "fp": fp,
                             "name": acct.get("emailAddress") or "",
                             **({"kept": moved_from} if moved_from else {})})
                continue
            try:
                _keep(ws, accounts, key, acct, oauth)
            except (KeychainError, OSError) as e:
                left.append({"key": dkey, "why": f"it could not be saved here ({type(e).__name__})", "retry": True})
                continue
            imported.append(key)
            moved.append((dkey, key, fp))
        try:
            from local_record import write_whole
            write_whole(ws.joinpath(*DESKTOP_SEEN), seen)
        except OSError:
            pass  # asked about again next time
        retired = _retire_desktop(ws, store, listed, moved, left) if retire else 0
        imported = [label_for(ws, k, accounts[k]["account"]) for k in imported]
    return {"imported": imported, "duplicates": duplicates, "left": left, "retired": retired, "forgotten": forgotten}


def _covered(ws: Path, key: str, fp: str) -> bool:
    """Whether `key` is listed here and its saved copy reads back usable now (as the sign-in `fp`, when given)."""
    if key not in _index(ws):
        return False
    if fp:
        return _holds_saved(key, fp)
    try:
        return _usable(_parsed(_read(SAVED_SERVICE, key))) is not None
    except KeychainError:
        return False


def _retire_desktop(ws: Path, store: Path, listed: dict, moved: list, left: list) -> int:
    """The desktop's index without the copies this store now covers, each read back first; the rest are left."""
    from local_record import write_text_whole
    gone = {}
    for dkey, key, fp in moved:
        if _covered(ws, key, fp):
            gone[dkey] = listed[dkey]
        else:
            left.append({"key": dkey, "why": "its copy here could not be read back", "retry": True})
    if not gone:
        return 0
    before = _read_desktop_index(store / DESKTOP_RETIRED)
    write_text_whole(store / DESKTOP_RETIRED, json.dumps({**before, **gone}))
    write_text_whole(store / DESKTOP_INDEX, json.dumps({k: v for k, v in listed.items() if k not in gone}))
    return len(gone)


# ── the CLI the desktop app calls (usage: SKILL.md) ──────────────────────────────────────────────
# Each verb prints one JSON object, never a secret; --config-dir defaults to the core's Claude folder.

API = 2  # 2: switches a worker's own folder, and `list` gives `email` and `used_by`


def _listed(ws: Path, cdir: Optional[Path], current: Optional[str] = None, used_by: bool = False) -> list:
    """`saved` with each account's `email`; no Keychain read. With `used_by`, also who uses it ("core" and
    worker ids, None when that cannot be told), which reads each folder's Keychain item."""
    accounts = _index(ws)
    rows = [dict(s, email=(accounts.get(s["key"], {}).get("account") or {}).get("emailAddress") or "")
            for s in saved(ws, cdir, current)]
    if not used_by:
        return rows
    try:
        using = users(ws, cdir) if cdir is not None else None
    except OSError:
        using = None
    return [dict(s, used_by=None if using is None else using.get(s["key"], [])) for s in rows]


def main(argv: Optional[list] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="A Claude core's saved sign-ins (one store).")
    p.add_argument("--workspace")
    p.add_argument("--config-dir")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("version")
    ls = sub.add_parser("list")
    ls.add_argument("--used-by", action="store_true")
    sub.add_parser("save-current")
    sw = sub.add_parser("switch")
    sw.add_argument("key")
    sw.add_argument("--expect", default="")
    sw.add_argument("--unsaved", choices=("save", "leave"), default="")
    so = sub.add_parser("sign-out")
    so.add_argument("--unsaved", choices=("save", "leave"), default="")
    fg = sub.add_parser("forget")
    fg.add_argument("key")
    ad = sub.add_parser("adopt")
    ad.add_argument("staging")
    im = sub.add_parser("import-desktop")
    im.add_argument("store")
    im.add_argument("--retire", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "version":
        return _out({"ok": True, "api": API, "store": "claude"})
    if not args.workspace:
        return _out({"ok": False, "why": "--workspace is required"}, 2)
    ws = Path(args.workspace)
    if args.cmd == "import-desktop":
        try:
            return _out({"ok": True, **import_desktop(ws, Path(args.store), retire=args.retire)})
        except (KeychainError, OSError) as e:
            return _out({"ok": False, "why": type(e).__name__}, 1)
    if args.cmd in ("switch", "forget") and not KEY_RE.fullmatch(args.key):
        return _out({"ok": False, "say": "That is not one of the saved accounts."}, 2)
    from claude_account import core_config_dir
    named = args.config_dir or core_config_dir()
    cdir = Path(named) if named else None
    if args.cmd == "list":
        return _out({"ok": True, "current": current_key(cdir), "saved": _listed(ws, cdir, used_by=args.used_by)})
    if args.cmd == "save-current":
        got = save_current(ws, cdir)
        return _out({"ok": True, **{k: got[k] for k in ("current", "note")}, "unsaved": bool(got["replace"]),
                     "saved": _listed(ws, cdir, got["current"])})
    if args.cmd == "forget":
        ok, words = forget(ws, cdir, args.key)
        return _out({"ok": ok, "say": words}, 0 if ok else 1)
    if cdir is None:
        return _out({"ok": False, "say": "The core's Claude folder is not known here."}, 2)
    if args.cmd == "sign-out":
        ok, words = sign_out(ws, cdir, args.unsaved)
        return _out({"ok": ok, "say": words, "unsaved": said_unsaved(words)}, 0 if ok else 1)
    if args.cmd == "switch":
        ok, words = switch(ws, cdir, args.key, args.expect, unsaved=args.unsaved)
        return _out({"ok": ok is not False, "already": ok is None, "say": words, "unsaved": said_unsaved(words),
                     "unchanged": ok is not True and left_unchanged(ok, words)}, 0 if ok is not False else 1)
    try:
        got = adopt(ws, Path(args.staging), cdir)
    except NotAdded as e:
        return _out({"ok": False, "say": str(e)}, 1)
    return _out({"ok": True, "key": got["key"], "label": got["label"], "replaced": got["replaced"]})


def _out(obj: dict, rc: int = 0) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
