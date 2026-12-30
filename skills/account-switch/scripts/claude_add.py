#!/usr/bin/env python3
"""A self-run Claude core's "Add account…": a new Claude (claude.ai) sign-in made from the owner's phone,
saved beside the others, never put in use.

Claude Code's own `claude auth login --claudeai` runs in a new, empty folder of its own
(`<workspace>/state/claude-add/home`, owner-only) through the shared code handoff
(src/claude_signin_handoff.py): `CLAUDE_CONFIG_DIR` is that folder, no browser opens here, and no
inherited login, token or proxy variable reaches it. Its `/oauth/authorize` link goes on the card with a
code box sealed to a key made for this one sign-in (card_seal); the gateway keeps only the ciphertext
(card_input) and the card opens it once, writing it to the sign-in's stdin through a private pipe. On
success `claude auth status --json` in that folder must name a claude.ai account; then its Keychain item
becomes that account's saved sign-in (claude_signins.adopt, replacing a saved copy of the same account),
and the folder's item and the folder are deleted. Any other end (a refused code, a value not sealed for
this sign-in, Cancel, the 600 s wait, a crash, a newer Add account) ends the sign-in by its recorded pid and start
time, deletes the key, the folder's item and the folder. The core's own folder, its Keychain item, its
`.claude.json` and `.credentials.json` are never read or written here, except by a "Sign in again".

"Sign in again" (`begin(renew=True)`) is the same sign-in for a core whose own sign-in expired: on success the
new sign-in is saved as above, the account the core is on included, and then put in the core's folder
(claude_signins.put_in_use), the one write to the core's folder made here.

One sign-in at a time (`claude-add.lock`, taken before the handoff's own lock): a new Add account
replaces one still waiting, whose card then takes nothing. None while a switch holds the saved
sign-ins' lock. Stdlib only, apart from `cryptography` for the sealed box.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [p for p in (str(_REPO / "src"), str(_REPO / "packages" / "ag2-sparrow"),
                            str(Path(__file__).resolve().parent)) if p not in sys.path]

import claude_signin_handoff as handoff  # noqa: E402
import claude_signins as signins  # noqa: E402

HOME = ("state", "claude-add")
LOCK = ("state", "claude-add.lock")
NONCE_FILE = "card"
MODE_FILE = "mode"          # "renew <core item's live_mark at the start>" for a Sign in again; absent for an add
RENEW = "renew"
CARD_FILE = "card.json"     # {nonce, event} of the code card shown for the sign-in waiting, for its replacement
CODE_INPUT = "code"
STATUS_WAIT_S = 30.0
WATCH_GRACE_S, WATCH_POLL_S = 60.0, 2.0
# Claude Code's sign-in page shows "<code>#<state>"; the box takes only that, whole (handoff.CODE_RE's bound).
CODE_WORDS = r"[A-Za-z0-9_\-.~+/=]{8,700}#[A-Za-z0-9_\-.~+/=]{8,700}"

NOTHING = "Nothing changed in the core."
SWITCHING = "An account switch is under way. Tap Add account… again once it has finished."
NO_SEAL = ("I can't encrypt a sign-in code on this computer (update Sutando), and I never take one unencrypted. "
           "Nothing changed.")
NOT_STARTED = "I couldn't start the sign-in: %s. Nothing changed."
CANCELLED = "Cancelled the sign-in. " + NOTHING
STALE = "That sign-in is no longer the one waiting, so I took nothing. " + NOTHING
UNSEALED = ("That code didn't come encrypted for this sign-in, so I dropped it unread and ended the sign-in. "
            + NOTHING + " Update the app and tap Add account… to start again.")
NO_VALUE = ("This app can't send the sign-in code securely yet, so I took nothing and ended the sign-in. " + NOTHING
            + " Finish on the computer that runs the core.")
BAD = "That isn't the code the sign-in page shows, so I ended the sign-in. " + NOTHING + " Tap Add account… to start again."
FAILED = "The sign-in didn't finish: %s. " + NOTHING + " Tap Add account… to try again."
HELPER = ("{label}'s new sign-in is saved, but the core signs its requests with an API key, so it isn't in use. "
          "Pick {label} on the account card to use it.")
NOT_SUBSCRIPTION = ("That sign-in isn't a Claude subscription (claude.ai) account; only those can be added here. "
                    + NOTHING)
# The core's own sign-in is already saved, and every card refreshes that copy from the core's folder.
IN_USE = "That's the account the core is already on, so there's nothing to add. " + NOTHING
EXPIRED = ("The sign-in wasn't finished within 10 minutes, so I ended it. " + NOTHING
           + " Tap Add account… to start again.")
# Shown before the newer card is posted, so it names no card to use.
REPLACED = "Replaced by a newer Add account, so this card takes no code."
ENDED = "The sign-in ended before a code arrived, so I cleaned it up. " + NOTHING + " Tap Add account… to start again."


# The owner reads one of these, never what the CLI printed (handoff gives only its own fixed reasons).
REASONS = {handoff.REFUSED_CODE: "Claude Code didn't accept that code", handoff.NOT_FINISHED: "it didn't finish in time",
           handoff.ENDED: "Claude Code's sign-in ended before it finished",
           handoff.NOT_WAITING: "no sign-in was waiting for that code"}


class Refused(Exception):
    """Nothing was started; the message is the owner's one line."""


def paths(ws: Path) -> tuple:
    """(the handoff's state dir, the new sign-in's own Claude folder), both under one owner-only folder."""
    base = Path(os.path.realpath(ws.joinpath(*HOME[:-1]))) / HOME[-1]
    return base / "sign-in", base / "home"


def _lock(ws: Path):
    from file_lock import locked_file
    return locked_file(ws.joinpath(*LOCK), create_mode=0o600)


def _try_lock(ws: Path) -> Optional[int]:
    from file_lock import try_lock_fd
    path = ws.joinpath(*LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    if try_lock_fd(fd):
        return fd
    os.close(fd)
    return None


def _mode(d: Path) -> list:
    try:
        return (d / MODE_FILE).read_text(encoding="utf-8").split()
    except OSError:
        return []


def helper_in_use(cdir: Path) -> bool:
    """Whether the core signs its requests through an `apiKeyHelper` (ours, another, or settings unreadable)."""
    import claude_api_keys
    return claude_api_keys.active(cdir) != "" or claude_api_keys.foreign(cdir)


def renewing(d: Path) -> bool:
    """Whether the sign-in waiting in `d` is a Sign in again."""
    return _mode(d)[:1] == [RENEW]


def started_mark(d: Path) -> str:
    """The core item's mark when the Sign in again waiting in `d` began, "" when unknown."""
    got = _mode(d)
    return got[1] if got[:1] == [RENEW] and len(got) > 1 else ""


def again(words: str, renew: bool) -> str:
    """`words` naming the button that starts this kind of sign-in again."""
    return words.replace("Tap Add account…", "Tap Sign in again") if renew else words


def waiting_nonce(d: Path) -> str:
    try:
        return (d / NONCE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _drop(ws: Path, cdir: Optional[Path], log) -> None:
    """The new folder's Keychain item and the folder, gone; a failure is logged and left to the next sweep."""
    staging = paths(ws)[1]
    if not os.path.lexists(staging):
        return
    try:
        signins.drop_staging(staging, cdir)
    except (signins.KeychainError, signins.NotAdded, OSError) as e:
        log(f"add: the new sign-in's folder was not cleaned ({type(e).__name__})")


def sweep(ws: Path, cdir: Optional[Path], log=lambda *a: None) -> bool:
    """What an ended or crashed add left (its process, key, folder item, folder) removed; never one still
    waiting within its time, and nothing while another add step holds the lock. Whether anything went."""
    fd = _try_lock(ws)
    if fd is None:
        return False
    try:
        d, staging = paths(ws)
        gone = handoff.sweep(d, handoff.LOGIN_WAIT_S)
        if not handoff.waiting(d) and os.path.lexists(staging):
            _drop(ws, cdir, log)
            gone = True
        return gone
    finally:
        os.close(fd)        # closing the descriptor lets the lock go


def begin(ws: Path, cdir: Path, *, popen=subprocess.Popen, environ=None, log=lambda *a: None,
          renew: bool = False) -> dict:
    """{link, nonce, seal}: Claude Code's sign-in waiting in a new folder of its own; one still waiting is
    ended first. Refused (nothing left behind) while a switch runs, or when no sealed box can be made.
    `renew`: a Sign in again, whose sign-in `give` puts in the core's folder."""
    import secrets
    from ag2_sparrow import card_seal
    if not handoff.available():
        raise Refused(NOT_STARTED % handoff.NOT_HERE)
    with _lock(ws):
        d, staging = paths(ws)
        if signins.busy(ws):
            raise Refused(SWITCHING)
        mark = ""
        if renew:
            try:
                mark = signins.live_mark(cdir)   # what the core's item is now: a change by the end is never overwritten
            except signins.KeychainError as e:
                raise Refused(NOT_STARTED % f"the core's sign-in could not be read ({e})")
        # A closed card or an abandoned sign-in page leaves no Cancel tap: the owner's newer ask wins.
        replaced = {}
        if handoff.waiting(d):
            log("add: a sign-in still waiting was ended for a new one")
            shown = handoff.read_json(staging.parent / CARD_FILE)
            if shown.get("event") and shown.get("nonce") == waiting_nonce(d):
                replaced = {"nonce": str(shown["nonce"]), "event": str(shown["event"])}
        _forget_card(ws)
        handoff.end(d)
        _drop(ws, cdir, log)
        made = {}
        try:
            staging.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(staging.parent, 0o700)
            staging.mkdir(mode=0o700)
            signins.staging_service(staging, cdir)
        except (OSError, signins.NotAdded) as e:
            _drop(ws, cdir, log)
            raise Refused(NOT_STARTED % type(e).__name__)

        def ready(link, sd):
            """Under the handoff's lock: this sign-in's nonce and key, or it is ended there."""
            made["nonce"] = secrets.token_hex(8)
            fd = os.open(str(sd / NONCE_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(made["nonce"])
            if renew:
                fd = os.open(str(sd / MODE_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(f"{RENEW} {mark}")
            try:
                made["seal"] = card_seal.new_key(sd / handoff.SEAL_FILE)
            except (ImportError, OSError, ValueError) as e:
                log(f"add: no sign-in key ({type(e).__name__})")
                raise Refused(NO_SEAL)

        env = handoff.isolated_env(os.environ if environ is None else environ, staging)
        try:
            link = handoff.start(env, d, "claude", ["--claudeai"], popen=popen, ready=ready)
        except (Refused, handoff.Refused, OSError) as e:
            _drop(ws, cdir, log)
            raise e if isinstance(e, Refused) else Refused(NOT_STARTED % (str(e) or type(e).__name__))
        return {"link": link, "nonce": made["nonce"], "seal": made["seal"], "replaced": replaced}


def _forget_card(ws: Path) -> None:
    try:
        os.unlink(str(paths(ws)[1].parent / CARD_FILE))
    except OSError:
        pass


def remember_card(ws: Path, nonce: str, event: str) -> bool:
    """Note the event of sign-in `nonce`'s code card, so a newer add can mark that card replaced; only
    while `nonce` is still the one waiting. Whether it was noted."""
    with _lock(ws):
        d, staging = paths(ws)
        if not nonce or waiting_nonce(d) != nonce:
            return False
        try:
            handoff.detached_login.write_private(staging.parent / CARD_FILE, {"nonce": nonce, "event": event})
        except OSError:
            return False
        return True


def end(ws: Path, cdir: Optional[Path], nonce: str, log=lambda *a: None) -> bool:
    """End the add `nonce` names, if it is still the one waiting (a failed post, a Cancel); whether it was."""
    with _lock(ws):
        d = paths(ws)[0]
        mine = []
        handoff.give_checked(d, lambda: (mine.append(1) or handoff.END) if nonce and waiting_nonce(d) == nonce else None)
        if mine:
            _drop(ws, cdir, log)
        return bool(mine)


def subscription(staging: Path, run=subprocess.run) -> bool:
    """Whether Claude Code says the new folder is signed in to a claude.ai (subscription) account."""
    env = handoff.isolated_env(os.environ, staging)
    try:
        r = run(["claude", "auth", "status", "--json"], capture_output=True, text=True, timeout=STATUS_WAIT_S, env=env,
                stdin=subprocess.DEVNULL, cwd=str(staging))
        data = json.loads(r.stdout or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return isinstance(data, dict) and data.get("loggedIn") is True and data.get("authMethod") == "claude.ai"


def give(ws: Path, cdir: Optional[Path], nonce: str, click: dict, *, run=subprocess.run,
         log=lambda *a: None) -> dict:
    """{outcome, words[, key, label, replaced]} for "Submit code" on the card of sign-in `nonce`. The typed value
    is taken once from the gateway's store for this very click and opened with this sign-in's key; a value
    that is missing, not sealed or not a code ends the sign-in unread. Only this sign-in is ever ended."""
    import re
    from ag2_sparrow import card_input, card_seal
    ref = click.get("input_ref")
    value = str(card_input.take(ws / "state", ref, click).get(CODE_INPUT) or "") if ref else ""
    with _lock(ws):
        d, staging = paths(ws)
        why, mode = {}, {"start": ""}

        def check():
            """Under the handoff's lock: this card's sign-in is the one waiting, and its key opens the value."""
            if not nonce or waiting_nonce(d) != nonce:
                why["is"] = "stale"
                return None
            mode["renew"], mode["start"] = renewing(d), started_mark(d)
            if not value.strip():
                why["is"] = "unsealed" if ref else "no_value"
                return handoff.END
            opened = card_seal.open_value(d / handoff.SEAL_FILE, value.strip(),
                                          card_seal.binding(click.get("card_id", ""), click.get("action", "")))
            if opened is None or not re.fullmatch(CODE_WORDS, opened.strip()):
                why["is"] = "unsealed" if opened is None else "bad"
                return handoff.END
            return opened

        ok, failed = handoff.give_checked(d, check)
        if why.get("is") == "stale":
            return {"outcome": "stale", "words": STALE}
        renew = bool(mode.get("renew")) and cdir is not None
        try:
            if why:
                return {"outcome": why["is"], "words": again({"unsealed": UNSEALED, "no_value": NO_VALUE}.get(
                    why["is"], BAD), renew)}
            if not ok:
                return {"outcome": "failed", "words": again(FAILED % REASONS.get(failed, REASONS[handoff.ENDED]), renew)}
            if not subscription(staging, run):
                return {"outcome": "not_subscription", "words": NOT_SUBSCRIPTION}
            if not renew and cdir is not None and signins.current_key(staging) == signins.current_key(cdir):
                return {"outcome": "in_use", "words": IN_USE}
            try:
                got = signins.adopt(ws, staging, cdir)
            except signins.PartialSave as e:
                return {"outcome": "partial", "words": str(e)}
            except (signins.NotAdded, signins.KeychainError, OSError) as e:
                return {"outcome": "failed", "words": again(FAILED % (str(e) if isinstance(e, signins.NotAdded) else
                                                                        "the new sign-in could not be saved"), renew)}
            if renew and helper_in_use(cdir):
                return dict(got, outcome="saved", words=HELPER.format(label=got["label"]))
            if renew:
                done, words = signins.put_in_use(ws, cdir, got["key"], got["fp"], mode["start"])
                return dict(got, outcome="renewed" if done else "saved", words=words)
            return dict(got, outcome="added", words=added_words(got))
        finally:
            _drop(ws, cdir, log)


def added_words(got: dict) -> str:
    more = " It replaces the sign-in saved for it before." if got.get("replaced") else ""
    return f"Added {got['label']}. It's saved and not in use yet.{more}"


def watch(ws: Path, cdir: Optional[Path], nonce: str, *, sleep=time.sleep, clock=time.time,
          log=lambda *a: None) -> dict:
    """Wait for sign-in `nonce` to end by itself (its 600 s, or the CLI quitting); then end and clean what is
    left. {outcome: gone} when a tap or a cancel already handled it, so nothing more is said."""
    d = paths(ws)[0]
    deadline = clock() + handoff.LOGIN_WAIT_S + WATCH_GRACE_S
    while clock() < deadline:
        if waiting_nonce(d) != nonce:
            return {"outcome": "gone"}
        if (d / "result.json").exists() or not handoff.waiting(d):
            break
        sleep(WATCH_POLL_S)
    with _lock(ws):
        if waiting_nonce(d) != nonce:
            return {"outcome": "gone"}
        renew = renewing(d)
        result = handoff.read_json(d / "result.json")
        handoff.cancel(d)
        _drop(ws, cdir, log)
    timed_out = not result or result.get("exit") == "timeout"
    return {"outcome": "expired" if timed_out else "ended", "words": again(EXPIRED if timed_out else ENDED, renew),
            **({"renew": True} if renew else {})}
