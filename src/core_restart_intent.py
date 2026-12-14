#!/usr/bin/env python3
"""core_restart_intent.py — the owner's easy-restart intent file (sonichi#2401).

The single hand-off between "the owner asked for a core restart/stop from
chat" and "the GUI-session executor performs it". A bridge (which survives
core death) writes the intent; Sutando.app's poller consumes it and runs the
action in the GUI login session — so the relaunch comes up authenticated with
no SSH, no Terminal, no keychain wall (the 2026-07-29 outage class).

Human-triggered ONLY, by owner decision on #2401: nothing in this module (or
anywhere else) writes an intent on its own. Stop means stop — a consumed
"stop" has no corresponding auto-restart anywhere.

File: <workspace>/state/core-restart-requested.json
Schema: {"action": "restart"|"stop", "requested_at": <epoch>, "source": "..."}

Consume semantics: read-and-delete BEFORE acting (a crash mid-action must not
replay the intent on the next poll), and the delete must SUCCEED before any
action — an undeletable file means the next poll would replay it, so the
consumer fails closed and does nothing. Intents older than STALE_SEC are
consumed and dropped — an ancient file left by a dead executor must not fire a surprise
restart when the app next boots.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

# Canonical workspace resolution (state-paths adoption lint): callers may pass
# an explicit workspace (bridges already hold one; tests pass temp dirs), and
# omitting it falls back to the resolver — never a hand-rolled path.
from workspace_default import resolve_workspace
from atomic_replace import replace_snapshot
from file_lock import locked_file

INTENT_BASENAME = "core-restart-requested.json"
STALE_SEC = 600
_ACTIONS = ("restart", "stop")

# Owner chat commands → action. Exact-match after lowercase/strip so ordinary
# prose mentioning a restart ("we should restart core tomorrow") never triggers.
_COMMANDS = {
    "restart core": "restart",
    "restart the core": "restart",
    "core restart": "restart",
    "stop core": "stop",
    "stop the core": "stop",
    "core stop": "stop",
}


def parse_restart_command(text) -> str | None:
    """Return "restart"/"stop" when ``text`` IS an owner restart command
    (exact match modulo case/whitespace/trailing punctuation), else None."""
    if not text:
        return None
    t = " ".join(text.lower().split()).rstrip(".!")
    return _COMMANDS.get(t)


# A command sent longer ago than this is not acted on: a message a bridge only receives late
# (after its own outage) must not restart a core the owner has since moved on from.
COMMAND_MAX_AGE_SEC = 300
_CLOCK_SKEW_SEC = 60

_ACKS = {
    "restart": ("Restart requested — the app will relaunch the core in a few "
                "seconds (authenticated, GUI session). I'll be back once it's up."),
    "stop": ("Stop requested — the app will stop the core in a few seconds. "
             "It stays stopped until you say `restart core`."),
}


# A claim outlives every message that could still pass the age limit, so dropping it reopens nothing.
CLAIM_KEEP_SEC = COMMAND_MAX_AGE_SEC + _CLOCK_SKEW_SEC + 240
_CLAIMS_DIRNAME = "core-restart-claims"
_CLAIMED, _WRITTEN, _FAILED, _ANSWERED = "claimed", "written", "failed", "answered"
_ENDS = {"restart": "restarted", "stop": "stopped"}


def _interrupted(action: str) -> str:
    return (f"Your {action} request was interrupted before I could confirm it. If the core has not "
            f"{_ENDS[action]} in a few seconds, send the command again as a new message.")


def _not_queued(action: str, why: str) -> str:
    return f"Couldn't write the {action} request ({why}) — not queued."


def claims_dir(workspace: str | None = None) -> str:
    return os.path.join(os.path.dirname(intent_path(workspace)), _CLAIMS_DIRNAME)


def claim_path(workspace: str | None, source: str, message_id: str) -> str:
    """Where the claim of one chat message lives: named by a digest, so no message id is on disk."""
    key = hashlib.sha256(f"{source}\n{message_id}".encode("utf-8")).hexdigest()
    return os.path.join(claims_dir(workspace), key + ".json")


def _read_claim(path: str) -> dict | None:
    """The claim at ``path``; None when there is none. An unreadable one reads as claimed, never as free."""
    try:
        with open(path) as f:
            raw = f.read()
    except FileNotFoundError:
        return None
    except OSError:
        return {"stage": _CLAIMED}
    try:
        d = json.loads(raw)
    except ValueError:
        return {"stage": _CLAIMED}
    return d if isinstance(d, dict) else {"stage": _CLAIMED}


def _write_claim(path: str, action: str, stage: str, claimed_at: float, why: str = "") -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    record = {"action": action, "stage": stage, "claimed_at": claimed_at}
    if why:
        record["why"] = why
    with open(tmp, "w") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    replace_snapshot(Path(tmp), Path(path))


def _prune_claims(directory: str, now: float) -> None:
    """Drop claims older than CLAIM_KEEP_SEC, by the file's own time: an unreadable one ages out too."""
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not name.endswith((".json", ".tmp")):
            continue
        path = os.path.join(directory, name)
        try:
            if now - os.stat(path).st_mtime > CLAIM_KEEP_SEC:
                os.unlink(path)
        except OSError:
            continue


def _claimed_request(workspace: str | None, action: str, source: str, age_sec: float | None,
                     message_id: str) -> tuple[str, str | None] | None:
    """chat_request for a message with an id: the claim is written before the intent, so a message
    handled twice writes at most one intent. A crash in between loses the action, never doubles it."""
    path = claim_path(workspace, source, message_id)
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        with locked_file(Path(directory) / ".lock"):
            return _claim_then_write(workspace, path, action, source, age_sec)
    except OSError as exc:
        return (action, _not_queued(action, type(exc).__name__)) if _fresh(age_sec) else None


def _claim_then_write(workspace, path: str, action: str, source: str,
                      age_sec: float | None) -> tuple[str, str | None] | None:
    now = time.time()
    _prune_claims(os.path.dirname(path), now)
    claim = _read_claim(path)
    if claim is not None:
        was = claim.get("action") if claim.get("action") in _ACTIONS else action
        stage = claim.get("stage")
        if stage == _ANSWERED:
            return was, None
        if stage == _WRITTEN:
            return was, _ACKS[was]
        if stage == _FAILED:
            return was, _not_queued(was, str(claim.get("why") or "OSError"))
        return was, _interrupted(was)
    if not _fresh(age_sec):
        return None
    try:
        _write_claim(path, action, _CLAIMED, now)
    except OSError as exc:
        return action, _not_queued(action, type(exc).__name__)
    try:
        write_intent(workspace, action, source)
    except Exception as exc:
        _mark(path, action, _FAILED, now, type(exc).__name__)
        return action, _not_queued(action, type(exc).__name__)
    _mark(path, action, _WRITTEN, now)
    return action, _ACKS[action]


def _mark(path: str, action: str, stage: str, claimed_at: float, why: str = "") -> None:
    """Advance a claim's stage; a failure leaves the earlier stage, which only ever says less."""
    try:
        _write_claim(path, action, stage, claimed_at, why)
    except OSError:
        pass


def reply_recorded(workspace: str | None, source: str, message_id) -> bool:
    """The adapter's word that the answer to this message is durably recorded or sent: the same
    message seen again is then answered with nothing. False when that could not be written down."""
    if not message_id:
        return True
    path = claim_path(workspace, source, str(message_id))
    if not os.path.isdir(os.path.dirname(path)):
        return True  # no claim was ever written here, so there is none to advance
    try:
        with locked_file(Path(os.path.dirname(path)) / ".lock"):
            claim = _read_claim(path)
            if claim is None or claim.get("stage") == _ANSWERED:
                return True
            action = claim.get("action") if claim.get("action") in _ACTIONS else "restart"
            _write_claim(path, action, _ANSWERED, float(claim.get("claimed_at") or time.time()))
            return True
    except (OSError, ValueError, TypeError):
        return False


def is_claimed(workspace: str | None, source: str, message_id) -> bool:
    """Whether this message was already taken as a command (its claim is still kept)."""
    return bool(message_id) and os.path.exists(claim_path(workspace, source, str(message_id)))


def _fresh(age_sec: float | None) -> bool:
    return age_sec is None or -_CLOCK_SKEW_SEC <= age_sec <= COMMAND_MAX_AGE_SEC


def chat_request(workspace: str | None, text, source: str, age_sec: float | None = None,
                 message_id=None) -> tuple[str, str | None] | None:
    """Act on the owner's chat command: write the intent, return (action, the one line to answer).

    None, with nothing written, when ``text`` is not a command or was sent outside
    COMMAND_MAX_AGE_SEC (``age_sec`` None: the caller received it live). The caller has
    already established that the sender is the owner; ``source`` names the channel kind only.

    With ``message_id`` (the channel's stable id of this message) the request is claimed first:
    seen again, it writes no intent, and its line is the one still owed (None once the caller
    has called reply_recorded). A claim found without its intent confirmed answers that the
    request was interrupted; the owner sends a new message."""
    action = parse_restart_command(text)
    if not action:
        return None
    if message_id:
        return _claimed_request(workspace, action, source, age_sec, str(message_id))
    if not _fresh(age_sec):
        return None
    try:
        write_intent(workspace, action, source)
    except Exception as exc:
        return action, _not_queued(action, type(exc).__name__)
    return action, _ACKS[action]


def intent_path(workspace: str | None = None) -> str:
    ws = workspace if workspace is not None else str(resolve_workspace())
    return os.path.join(ws, "state", INTENT_BASENAME)


def write_intent(workspace: str | None, action: str, source: str) -> str:
    """Atomically write the intent file; returns its path. Raises ValueError
    on an unknown action — callers never write arbitrary strings."""
    if action not in _ACTIONS:
        raise ValueError(f"unknown intent action: {action!r}")
    path = intent_path(workspace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"action": action, "requested_at": time.time(), "source": source}, f)
    os.replace(tmp, path)
    return path


def consume_intent(workspace: str | None, now: float | None = None) -> str | None:
    """Read-and-DELETE the intent; return its action, or None.

    None when: no file, malformed JSON, unknown action, or stale
    (requested_at older than STALE_SEC). All of those consume (delete) the
    file too — a bad or ancient intent must never linger and re-fire.
    """
    path = intent_path(workspace)
    try:
        with open(path) as f:
            raw = f.read()
    except OSError:
        return None
    try:
        os.unlink(path)  # consume FIRST — crash mid-action must not replay
    except OSError:
        # FAIL CLOSED (qingyun review, #2408): if the file can't be removed,
        # the next 5s poll would see it again — acting now would replay the
        # same restart every poll. No positive consume → no action.
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("action") not in _ACTIONS:
        return None
    age = (now if now is not None else time.time()) - float(d.get("requested_at") or 0)
    if age > STALE_SEC:
        return None
    return d["action"]
