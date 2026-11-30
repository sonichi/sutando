"""The desktop app's switch-request files in an agent's own login dir (CLAUDE_CONFIG_DIR or CODEX_HOME), v2.

  request  `.ag2-switch-request.json` {"v": 2, "key", "nonce", "at"}, 0600, created exclusively (a temp file linked in).
  claimed  the app renames the request to `.ag2-switch-claimed-<nonce>.json` while it switches.
  consumer `.ag2-switch-consumer.json` {"v": 2, "runtimes": [...], "at": <unix s>}: the app writes it once it
           watches this dir and rewrites it at least every 60 s; a pick is offered only for a runtime it lists,
           and only while `at` is live (consumer_live; desktop ag2space-cinny-desktop#1351).
  result   then writes `.ag2-switch-result-<nonce>.json` {"v": 2, "nonce", "ok", "label" | "error", "verified",
           "unknown"} and removes the claimed file.

Shared by every adapter whose agent the app switches from the owner's phone (claude_code's account_remote, codex).
Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .bounded_file_read import read_regular

REQUEST = ".ag2-switch-request.json"
CLAIMED = ".ag2-switch-claimed-%s.json"
RESULT = ".ag2-switch-result-%s.json"
FILE_MAX = 16 << 10
VERSION = 2
CONSUMER = ".ag2-switch-consumer.json"
# A marker a crashed or older app left behind is absent: `at` at most this old, at most this far ahead.
CONSUMER_LIVE_S, CONSUMER_AHEAD_S = 300, 30
NONCE_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def request_nonce(config_dir):
    """The nonce the request file holds; '' for one that cannot be read; None for no request file."""
    text, why = read_regular(str(Path(config_dir) / REQUEST), FILE_MAX, follow=False)
    if text is None:
        return "" if why else None
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    return str(data.get("nonce") or "") if isinstance(data, dict) else ""


def claimed(config_dir, nonce: str) -> bool:
    return os.path.lexists(str(Path(config_dir) / (CLAIMED % nonce)))


def claim_age(config_dir, nonce: str, now=None):
    """Seconds since the claim of `nonce` last changed; None when there is none."""
    try:
        at = os.lstat(str(Path(config_dir) / (CLAIMED % nonce))).st_mtime
    except OSError:
        return None
    return (time.time() if now is None else now) - at


def claims(config_dir) -> list:
    """The nonces of the claims the app holds (each stays until the app itself answers it)."""
    try:
        names = os.listdir(str(config_dir))
    except OSError:
        return []
    return [n[len(".ag2-switch-claimed-"):-len(".json")] for n in names
            if n.startswith(".ag2-switch-claimed-") and n.endswith(".json")]


def claimed_any(config_dir) -> bool:
    return bool(claims(config_dir))


def _parsed(text, nonce: str) -> dict:
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("nonce") != nonce or not usable(data):
        return {"nonce": nonce, "unreadable": True}      # not an answer: how the switch ended is not known
    return {k: data.get(k) for k in ("nonce", "ok", "label", "error", "unknown", "verified") if k in data}


def usable(data: dict) -> bool:
    """Whether a receipt's answer has the contract's shape: `unknown`, when there, a bool, and true is an answer
    by itself; else `ok` a bool, a success naming its account (`label`, a string), `verified` when there a bool.
    A success without `verified` (an older app) is usable, and shown as not yet tried."""
    if "unknown" in data and not isinstance(data["unknown"], bool):
        return False
    if data.get("unknown") is True:
        return True
    if not isinstance(data.get("ok"), bool):
        return False
    if "verified" in data and not isinstance(data["verified"], bool):
        return False
    return not data["ok"] or (isinstance(data.get("label"), str) and bool(data["label"].strip()))


REMOVE_VERSION = 3      # {"v": 3, "op": "remove", "key", "then"}: an app that reads only v2 refuses it unread


def write_removal(config_dir, key: str, then, nonce: str, now: float, signs_out: bool = False) -> None:
    """The request to remove saved account `key`, saying what its card said: `then` is the saved account to move
    to first (the card said `key` is in use), `signs_out` that the agent is signed out instead (in use, no other
    saved). With neither the card said `key` is not in use, and the app signs nothing out."""
    more = {"v": REMOVE_VERSION, "op": "remove", "then": then or None}
    write_request(config_dir, key, nonce, now, dict(more, signs_out=True) if signs_out and not then else more)


KEEP_VERSION = 3        # {"v": 3, "op": "keep"}: an app that reads only v2 refuses it unread
NO_KEY = "0" * 16       # a request that names no saved account still carries a well-formed key


def write_keep(config_dir, nonce: str, now: float) -> None:
    """Ask the app to keep the account the runtime is signed in with (its name, and a copy of its sign-in), so
    it can be switched back to after a sign-in the connector runs replaces it."""
    write_request(config_dir, NO_KEY, nonce, now, {"v": KEEP_VERSION, "op": "keep"})


def consumer_keeps(config_dir, runtime: str, now=None) -> bool:
    """Whether the app says it keeps `runtime`'s sign-in in use on request (the live marker's `keep`)."""
    text, _ = read_regular(str(Path(config_dir) / CONSUMER), FILE_MAX, follow=False)
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return False
    keeps = data.get("keep") if isinstance(data, dict) else None
    return consumer_live(data, runtime, now) and isinstance(keeps, list) and runtime in keeps


def write_request(config_dir, key: str, nonce: str, now: float, more=None) -> None:
    """The request, whole and owner-only, linked in only where there is none (two writers cannot both win)."""
    path = Path(config_dir) / REQUEST
    tmp = path.with_name("%s.%s.tmp" % (REQUEST, nonce))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(dict({"v": VERSION, "key": key, "nonce": nonce, "at": int(now)}, **(more or {}))))
            f.flush()
            os.fsync(f.fileno())
        os.link(str(tmp), str(path))
    finally:
        tmp.unlink(missing_ok=True)


def withdraw(config_dir, nonce: str) -> bool:
    """Take back the request while it is still this nonce's and unclaimed: True when it was taken back."""
    path = Path(config_dir) / REQUEST
    aside = path.with_name("%s.withdrawn-%s" % (REQUEST, nonce))
    try:
        os.rename(str(path), str(aside))
    except OSError:
        return False        # the app claimed it meanwhile
    try:
        text, _ = read_regular(str(aside), FILE_MAX, follow=False)
        try:
            mine = isinstance(json.loads(text or ""), dict) and json.loads(text).get("nonce") == nonce
        except ValueError:
            mine = False
        if not mine:
            try:
                os.link(str(aside), str(path))      # not ours: put back, unless a newer one is there
            except OSError:
                pass
        return mine
    finally:
        aside.unlink(missing_ok=True)


def one_line(text, limit: int = 300) -> str:
    return " ".join(str(text or "").split())[:limit]


def consumer_live(data, runtime: str, now=None) -> bool:
    """Whether a parsed consumer marker says the app watches for `runtime` now: v 2, `runtime` among its
    `runtimes`, and an integer `at` at most CONSUMER_LIVE_S old and at most CONSUMER_AHEAD_S ahead of `now`.
    A marker without `at` (desktop #1344's) is absent."""
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != VERSION:
        return False
    runtimes, at = data.get("runtimes"), data.get("at")
    if not isinstance(runtimes, list) or runtime not in runtimes or type(at) is not int:
        return False
    now = time.time() if now is None else now
    return now - at <= CONSUMER_LIVE_S and at <= now + CONSUMER_AHEAD_S


def consumer_takes(config_dir, runtime: str, now=None) -> bool:
    """Whether the app says it watches `config_dir` for requests of `runtime` (its live consumer marker)."""
    text, _ = read_regular(str(Path(config_dir) / CONSUMER), FILE_MAX, follow=False)
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return False
    return consumer_live(data, runtime, now)


def consumer_removes(config_dir, runtime: str) -> bool:
    """Whether the app says it also removes a saved account of `runtime` on request (the marker's `remove`)."""
    text, _ = read_regular(str(Path(config_dir) / CONSUMER), FILE_MAX, follow=False)
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return False
    removes = data.get("remove") if isinstance(data, dict) and data.get("v") == VERSION else None
    return consumer_takes(config_dir, runtime) and isinstance(removes, list) and runtime in removes


def retire_claims(config_dir, older_than: float, now=None) -> int:
    """Remove the claims the app left unanswered for `older_than` seconds (a switch it never finished), so they no
    longer hold every later request back; how many. A deliberate exception to "only the app releases a claim": an
    app still working past `older_than` may then see a second request start, which beats one lost claim blocking
    every later pick."""
    gone = 0
    for nonce in claims(config_dir):
        age = claim_age(config_dir, nonce, now)
        if age is not None and age >= older_than:
            try:
                os.unlink(str(Path(config_dir) / (CLAIMED % nonce)))
                gone += 1
            except OSError:
                pass
    return gone
