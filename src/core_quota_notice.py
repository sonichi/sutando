#!/usr/bin/env python3
"""The core's quota notice: the account card, unasked, in the owner's DM once the core is out of usage.

A core at its limit cannot answer, so nobody learns why it went quiet. Each core adapter sees its own
runtime's limit (the Codex seat from the app-server's turn errors, the Claude Code monitor from the
pane's limit banner) and hands it here. One card when the limit hits, then one more for every owner
message that arrives while it lasts (`tasks`), so no message waits silently behind the limit; a
message is carded once. A new episode starts after the limit was known to be over (`cleared`) and came
back, or when another account, runtime or cause stops the core. The reset time is an estimate: one that
moves, passes or goes missing changes what is told, never which episode it is.
The episode lives in `<workspace>/state/core-quota-card.json`, so a restart does not send it again.
Once the episode is over, each card posted for it is changed in place to say so (the sender's `settle`): a card
waits on the owner until its own message changes, and a newer card under it does not end that.

The card is sent by a command the adapter injects (the account card's `post --owner-dm --lead`), which
posts it to the owner's checked DM only. A card that could not be posted is tried again no sooner
than RETRY_S, unless the caller tells the limit with a notice of its own instead (`yield_to_notice`):
the Claude Code monitor's card replaces its paused notice, so the owner gets one message per limit.

Before its card, a monitor may ask the same injected command to switch accounts by itself (`AutoSwitch`,
the command's `auto-switch`): whether and to which account is that command's to decide. While its answer
says the limit is being dealt with, no card is sent, for at most AUTO_SETTLE_S. English only.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

FILE = ("state", "core-quota-card.json")
RETRY_S = 60.0
CONFIRM_S = 60.0    # the core is seen working this long, on live readings, before a limit told is over
CARDED_KEEP = 100   # the owner messages already answered with the card, this episode
ROOMED_KEEP = 200   # the room messages already told the limit, this episode
EVENTS_KEEP = 20    # the cards posted this episode, to change in place once it is over
# The cards of episodes that are over and not yet changed in place: asked again, across restarts, until done.
OWED_FILE = ("state", "core-quota-card-owed.json")
OWED_KEEP = 50
# The stops proven over, kept this long for the heartbeat to repeat: a reader never takes an absent one for over.
RECOVERED_FILE = ("state", "core-quota-recovered.json")
RECOVERED_KEEP = 20
RECOVERED_S = 24 * 3600.0
# Why a reading taken for a stop already told is not proof that it is that one (`doubts`, for whoever looks into it).
NO_ACCOUNT, NO_MODEL = "account not confirmed", "model not read"
FIRST_UNKNOWN, FROM_SCREEN = "first model not known", "may be left over on the screen"
DOUBTS_KEEP = 10
OTHERS_TOLD = 4     # how many other open stops the heartbeat names beside the newest; the record keeps all
SEND_TIMEOUT_S = 90.0
AGAIN_TRIES = 5     # a follow-up card that failed is tried again, RETRY_S doubling this many times, then at that pace

# The runtime's own words for when the limit ends ("try again at 3:05 PM", "resets in 2 hours"); only
# time-like characters of them are kept, so nothing else of the error reaches the DM.
_RESET = re.compile(r"\b(?:resets?(?: after| at| in| on)?|try again (?:at|in|after)|retry (?:at|in|after)"
                    r"|continue automatically at)\s+"
                    r"([\w :,./+-]{1,40})", re.IGNORECASE)
_TIMEISH = re.compile(r"[^\w :,./+-]")


def reset_from_text(text: str) -> str:
    """When the limit resets, as the runtime's words say it ("in 2 days 3 hours", "3:05 PM"); ''."""
    found = _RESET.search(str(text or ""))
    if not found:
        return ""
    said = " ".join(_TIMEISH.sub("", found.group(1)).split()).rstrip(" ,:./+-")
    said = re.split(r"\.\s|\s(?:or|and|to|for|if)\s", said, maxsplit=1)[0]
    return said[:40]


def reset_from_epoch(at, now: Optional[float] = None) -> str:
    """A reset moment (epoch seconds) in local words: "3:05 PM" today, "Nov 24, 3:05 PM" otherwise; ''."""
    try:
        at = float(at)
    except (TypeError, ValueError):
        return ""
    if at <= 0:
        return ""
    when, today = time.localtime(at), time.localtime(time.time() if now is None else now)
    clock = time.strftime("%I:%M %p", when).lstrip("0")
    if (when.tm_year, when.tm_yday) == (today.tm_year, today.tm_yday):
        return clock
    return "%s %d, %s" % (time.strftime("%b", when), when.tm_mday, clock)


SIGNED_OUT = "signed_out"   # `why` of a signed-out core: the same card, every owner message, its own words


# The plan's limit is reached but the account can go on with usage credits, which cost money: said, never
# chosen here (the recovery card keeps purchases behind its step-up).
CREDITS_LINE = ("This account still has usage credits: to use them, choose \"Switch to usage credits\" in the "
                "core's terminal on that computer.")
_CREDITS_MENU = re.compile(r"\bswitch to usage credits\b", re.I)


def credits_offered(pane: str = "", workspace=None) -> bool:
    """Whether the account can go on with usage credits: the CLI's limit menu offers "Switch to usage
    credits", or the provider's last answer (state/quota-state.json) lists `overage` among its upgrade
    paths. Read only; never raises."""
    if _CREDITS_MENU.search(pane or ""):
        return True
    if workspace is None:
        return False
    try:
        from workspace_default import status_read_path
        data = json.loads(status_read_path("quota-state.json", Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError, ImportError):
        return False
    headers = data.get("headers") if isinstance(data, dict) and isinstance(data.get("headers"), dict) else {}
    paths = str(headers.get("anthropic-ratelimit-unified-upgrade-paths") or "")
    return "overage" in [p.strip().lower() for p in paths.split(",")]


def words(name: str, reset: str, why: str = "quota", credits: bool = False, note: str = "", switched: bool = False) -> str:
    if why == SIGNED_OUT:
        return "%s is signed out, so I can't answer until it's signed in again. Sign in or pick an account below." % name
    said = "%s has reached its usage limit%s, so I can't answer until then. Switch to another account to go on now." % (
        name, " (resets %s)" % reset if reset else " (it does not say when that resets)")
    if switched:    # nobody knows yet whose limit this is
        said = ("%s still stands at a usage limit after the account switch%s, and answers nothing until it goes on. It may be "
                "the previous account's limit: Retry on this card makes it try again. If it is this account's, switch to "
                "another account." % (name, " (it says: resets %s)" % reset if reset else ""))
    return said + (" " + note if note else "") + (" " + CREDITS_LINE if credits else "")


# How long an automatic switch gets to move the stopped session before its limit is carded after all.
AUTO_SETTLE_S = 180.0
# A switch that could not be tried yet (another is under way) is asked for again this much later.
AUTO_RETRY_S = 20.0
AUTO_TIMEOUT_S = 150.0
AUTO_HANDLED, AUTO_WAIT = ("switched", "already"), "busy"
NOTE_MAX = 240


def auto_asker(argv: Sequence[str], workspace, seat: str = "", log: Callable[..., None] = print,
               run=subprocess.run) -> Callable[..., dict]:
    """ask(reset, reset_at) -> the injected account command's answer to `auto-switch` for the limit of
    the core, or of the worker session `seat`; {} when it gave none."""
    def ask(reset: str = "", reset_at=None) -> dict:
        cmd = [*argv, "--workspace", str(workspace), "auto-switch"]
        cmd += (["--seat", seat] if seat else []) + (["--reset", reset] if reset else [])
        cmd += ["--reset-at", str(float(reset_at))] if reset_at else []
        try:
            r = run(cmd, capture_output=True, text=True, timeout=AUTO_TIMEOUT_S, stdin=subprocess.DEVNULL)
            out = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            log("account auto-switch not asked:", type(e).__name__)
            return {}
        return out if isinstance(out, dict) else {}
    return ask


class AutoSwitch:
    """One limit episode's ask to switch accounts without the owner: asked once (again while the answer
    is AUTO_WAIT), kept until `clear`. `ask(reset, reset_at) -> {"status", "note"}`."""

    def __init__(self, ask: Callable[..., dict], log: Callable[..., None] = print):
        self.ask, self.log, self.memo = ask, log, {}

    def step(self, reset: str = "", reset_at=None, now: Optional[float] = None) -> tuple:
        """(held, note): `held` while the limit is being dealt with and its card must wait; `note` leads
        the card that follows otherwise. Never raises."""
        now = time.time() if now is None else now
        memo = self.memo
        first, status = memo.setdefault("first", now), memo.get("status")
        waiting = status == AUTO_WAIT and now - first < AUTO_SETTLE_S and now - memo.get("at", now) >= AUTO_RETRY_S
        if status is None or waiting:
            try:
                out = self.ask(reset, reset_at) or {}
            except Exception as e:  # noqa: BLE001 - the card follows as before
                self.log("account auto-switch failed:", type(e).__name__)
                out = {}
            memo.update(status=str(out.get("status") or "none"), at=now, note=str(out.get("note") or "")[:NOTE_MAX])
            self.log("account auto-switch:", memo["status"])
        return self.held(now), memo.get("note", "")

    def held(self, now: Optional[float] = None) -> bool:
        """Whether this episode's card waits: a switch was made for it (or one is under way) and has
        had less than AUTO_SETTLE_S."""
        now = time.time() if now is None else now
        status = self.memo.get("status")
        since = self.memo.get("at") if status in AUTO_HANDLED else self.memo.get("first") if status == AUTO_WAIT else None
        return since is not None and now - since < AUTO_SETTLE_S

    def clear(self) -> None:
        """The limit screen is gone: a later limit is a new episode."""
        self.memo = {}


SAME_RESET_S = 60.0
NO_RESET_S = 900.0  # a limit that named no reset time is over this long after it was last seen


def room_words(name: str, reset: str) -> str:
    """The limit as told under a message in a shared room: no account named, nothing that switches one.
    The same words the local agents use (ag2_sparrow.quota_notice.room_words); a test holds them equal."""
    return ("%s has reached its usage limit%s, so I can't answer until then. To switch account, message me in our "
            "direct message." % (name, " (resets %s)" % reset if reset else " (it does not say when that resets)"))


def in_force(rec: dict, now: float) -> bool:
    """Whether the limit `rec` records still stands: not past its reset time, or, when it named none,
    seen within NO_RESET_S (nothing else would ever end it for a caller that runs no turn)."""
    if not isinstance(rec, dict) or not rec.get("since") or (rec.get("why") or "quota") != "quota":
        return False
    until = rec.get("reset_at")
    if until is not None:
        return now < float(until)
    return now - float(rec.get("seen") or rec.get("since") or 0) <= NO_RESET_S


def _room_task(path, workspace) -> bool:
    """Whether the task at `path` was sent in a shared room by someone the core answers there: the owner
    or a collaborator. Read from its attested headers, never from its words."""
    import agent_triggers
    import task_envelope
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    h = task_envelope.attested_task_headers(text, Path(workspace)).headers
    kind = (h.get("channel_kind") or "").strip()
    answered = (h.get("access_tier") or "").strip() == "owner" or (h.get("collaborator") or "").strip().lower() == "true"
    return bool(kind) and kind != "dm" and answered and not agent_triggers.read_only_message(h)


def room_tasks(workspace) -> dict:
    """{task id: its file} for the tasks waiting in the core's queue that were sent in a shared room and
    that the core itself would answer. A room message it would not have replied to, or one routed to a
    worker, is told nothing."""
    out = {}
    try:
        import task_queue
        files = task_queue.pending_files(Path(workspace))
    except Exception:  # noqa: BLE001 - no queue read: nobody to tell
        return out
    from delivery import task_dispatch
    deliveries = Path(workspace) / "deliveries"
    for p in files:
        try:
            # A task a worker holds is that worker's to answer, as the core's own dispatch reads it: the
            # core's limit does not hold it, and one whose owner cannot be told is told nothing.
            if task_dispatch.worker_holds(deliveries, p.name):
                continue
        except task_dispatch.WorkerHoldUnreadable:
            continue
        if _room_task(p, workspace):
            out[p.name[:-4] if p.name.endswith(".txt") else p.name] = p
    return out


def card_sender(argv: Sequence[str], workspace, log: Callable[..., None] = print,
                run=subprocess.run, item: bool = True) -> Callable[[str], bool]:
    """send(text) -> posted: runs the injected account card command with `text` leading the card.
    `signed_out`: the core is signed out, so the card offers sign-in, not Retry. `item` False: the message
    is the card alone, and its stop's id stays in this computer's records."""
    def send(text: str, signed_out: bool = False, stop: str = "", follow: bool = False,
             stop_account: str = "", stop_model: str = "") -> bool:
        """`stop`: this limit's (or sign-out's) own id. `follow`: a further card of a stop already told.
        `stop_account`, `stop_model`: whose stop it is, as its item says it."""
        cmd = [*argv, "--workspace", str(workspace), "post", "--owner-dm",
               "--signed-out" if signed_out else "--retry", "--lead", text,
               *(["--stop", stop] if stop else []),
               *(["--stop-account", stop_account] if stop_account else []), *(["--stop-model", stop_model] if stop_model else []),
               *(["--follow"] if follow else []), *([] if item else ["--no-item"])]
        try:
            r = run(cmd, capture_output=True, text=True, timeout=SEND_TIMEOUT_S, stdin=subprocess.DEVNULL)
            out = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            log("quota card not sent:", type(e).__name__)
            return False
        if not isinstance(out, dict) or out.get("status") != "posted":
            log("quota card not posted:", str((out or {}).get("why") or "no answer")[:200])
            return False
        event = str(out.get("event_id") or "")
        if event and isinstance(out.get("item"), dict):
            return {"event": event, "item": out["item"]}    # the card carries an item: kept to close it by
        return event or True

    def settle(event: str, signed_out: bool = False, item: Optional[dict] = None, stop: str = ""):
        """The limit (or sign-out) the card at `event` told of is over: its message says so in place.
        True: done. False: refused. None: not known (unread, unwritten, no answer), so ask again.
        `item`: what the card carries, as `post` printed it. `stop`: the stop it stands for, which
        alone names what is closed when the card's event never came back."""
        cmd = [*argv, "--workspace", str(workspace), "settle", *(["--event", event] if event else []),
               *(["--stop", stop] if stop else []), *(["--signed-out"] if signed_out else []),
               *(["--item", json.dumps(item, sort_keys=True)] if item else [])]
        try:
            r = run(cmd, capture_output=True, text=True, timeout=SEND_TIMEOUT_S, stdin=subprocess.DEVNULL)
            out = json.loads((r.stdout or "").strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            log("quota card not settled:", type(e).__name__)
            return None
        if not isinstance(out, dict) or out.get("status") != "posted":
            log("quota card not settled:", str((out or {}).get("why") or "no answer")[:200])
            return False if isinstance(out, dict) and out.get("status") in ("failed", "refused") else None
        return True
    send.stops = True       # this sender names stops: one item per limit or sign-out, however many cards
    send.settle = settle
    return send


def new_stop_id() -> str:
    """A new id for one limit or sign-out. Drawn at random, not from the clock or the cause: two stops may
    share both, in one core or across an owner's agents. The record keeps it from before the first send."""
    import secrets
    return "stop_" + secrets.token_hex(8)


class StopUnread(Exception):
    """The notice's record exists but cannot be read, so whether a stop is open is not known."""


def _family(model: Optional[str]) -> str:
    """The family a model's name, alias or id belongs to, "" when it names none."""
    import quota_availability as qa
    return qa._model_family(qa._norm_model((model or "").lower())) or ""


def open_stop(workspace) -> Optional[str]:
    """The id of the stop whose card is still open, else None (`open_marks`)."""
    return open_marks(workspace).get("stop_id")


#: What a record says of the open stop, each only when known; a client reads them under the same names.
STOP_MARKS = ("stop_account", "stop_model")


def recovered_stops(workspace, now: Optional[float] = None) -> list:
    """The stops proven over in the last RECOVERED_S, newest first, as [id, when]. An unreadable list raises OSError."""
    try:
        rows = json.loads(Path(workspace).joinpath(*RECOVERED_FILE).read_text(encoding="utf-8"))["recovered"]
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        return []
    at, kept = time.time() if now is None else now, []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, list) and len(row) == 2 and isinstance(row[0], str) and isinstance(row[1], (int, float)) \
                and at - row[1] < RECOVERED_S:
            kept.append(row)
    return kept[:RECOVERED_KEEP]


def _recovered_told(workspace, now: Optional[float], still: set) -> dict:
    """`recovered_stops` for the heartbeat, without any stop `still` open; {} when there is none to tell."""
    try:
        ids = [stop for stop, _ in recovered_stops(workspace, now) if stop not in still]
    except OSError:
        return {}
    return {"recovered_stops": ids} if ids else {}


def open_marks(workspace, now: Optional[float] = None) -> dict:
    """The newest stop whose card is still open: its `stop_id`, its first card's `original_event_id`, and its
    `stop_account` and `stop_model`, each only when known; {} for none. `other_stops`: the rest, newest
    first, each without its event, and `other_stops_cut` how many more are open than it names.
    A stop stays while a recovery is seen but not yet confirmed (kept under `last`), and goes once it is
    over. `recovered_stops`, with or without an open stop: those proven over lately."""
    path = Path(workspace).joinpath(*FILE)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _recovered_told(workspace, now, set())
    except (OSError, ValueError) as e:
        raise StopUnread(type(e).__name__) from e
    if not isinstance(rec, dict):
        raise StopUnread("not an object")
    newest = rec["last"] if not rec.get("since") and isinstance(rec.get("last"), dict) else rec
    stops = [r for r in (newest, *_others(rec)) if _carded(r) and isinstance(r.get("stop"), str)]
    over = _recovered_told(workspace, now, {r["stop"] for r in stops})
    if not stops:
        return over
    rec, rest = stops[0], [{"stop_id": r["stop"], **_marks_of(r)} for r in stops[1:]]
    events = rec.get("events") if isinstance(rec.get("events"), list) else []
    # Only the newest EVENTS_KEEP are kept, so a full list may have lost the first.
    first = events[0] if events and len(events) < EVENTS_KEEP and isinstance(events[0], str) else None
    return {"stop_id": rec["stop"], **({"original_event_id": first} if first else {}),
            **_marks_of(rec), **({"other_stops": rest[:OTHERS_TOLD]} if rest else {}),
            **({"other_stops_cut": len(rest) - OTHERS_TOLD} if len(rest) > OTHERS_TOLD else {}), **over}


def _marks_of(rec: dict) -> dict:
    return {k: rec[k] for k in STOP_MARKS if rec.get(k)}


def _carded(rec: dict) -> bool:
    """Whether `rec` tells of a stop whose card was posted, or may have been: one sent without an answer (`tried`)
    can be there, also where the caller's own notice told the limit after that."""
    return bool(rec.get("since") and (rec.get("tried") or (rec.get("told") and rec.get("via") != "notice")))


def _others(rec: dict) -> list:
    """The stops of other accounts or models `rec` keeps open beside its own, newest first."""
    kept = rec.get("others")
    return [r for r in kept if isinstance(r, dict) and r.get("since")] if isinstance(kept, list) else []


class QuotaNotice:
    """`send(text) -> bool` posts the account card led by `text`; `name` is the runtime as the owner reads it."""

    def __init__(self, workspace, name: str, send: Callable[[str], bool], log: Callable[..., None] = print,
                 now: Callable[[], float] = time.time, runtime: str = "",
                 account: Optional[Callable[[], str]] = None, signin: Optional[Callable[[], Optional[str]]] = None,
                 kind: str = "claude", model: Optional[Callable[[], Optional[str]]] = None):
        self.path = Path(workspace).joinpath(*FILE)
        self.owed_path = Path(workspace).joinpath(*OWED_FILE)
        self.workspace = Path(workspace)
        self.name, self.send, self.log, self.now = name, send, log, now
        # With `runtime` ("codex" | "claude"), the limit is also recorded in core_account_health.
        self.runtime, self.account = runtime, account
        self.model = model          # the model in use, to tell its limit from another model's
        self.kind = kind            # the runtime whose account `signin` reads ("codex" | "claude")
        self.signin = signin        # a digest of the account in use, to tell its limit from another account's

    def _on(self) -> str:
        try:
            return (self.signin() if self.signin else "") or ""
        except Exception:  # noqa: BLE001 - unread: the limit is taken for the one already told
            return ""

    def _model(self) -> str:
        """The model in use: its family, or its own name where it has none; "" when it is not known."""
        try:
            name = self.model() if self.model else ""
        except Exception:  # noqa: BLE001 - unread: not known
            return ""
        return _family(name) or " ".join(str(name or "").lower().split())[:64]

    @staticmethod
    def _other_account(rec: dict, on: str) -> bool:
        """Whether the account `on` is known to be another than the one `rec` tells of."""
        return bool(on and rec.get("on") and on != rec["on"])

    def _other_limit(self, rec: dict, on: str, of: Optional[str]) -> bool:
        """Whether a limit of account `on` on `of` (a model's family, "" every model, None not known) is known
        to be another than the one `rec` tells of. One that named no model is known by the one it was met on
        (`ran`): another model's own limit is not it, and the whole account's may be."""
        if self._other_account(rec, on) or of is None:
            return self._other_account(rec, on)
        told = rec.get("of")
        return of != told if told is not None else bool(of and rec.get("ran") and of != rec["ran"])

    def _over(self, rec: dict, on: str, model: str) -> bool:
        """Whether a core working on account `on` and `model` proves the stop `rec` tells of is over: the runtime
        and the account that stopped work again, on the model the limit was on (`of`), or, where the limit named
        none, on the one it was met on (`ran`). A stop whose account was not read has no proof, nor has one
        whose record says neither which models it is on nor the one it was met on. Its reset time shows nothing. A stop made by older code is held to the same."""
        if rec.get("name") and rec["name"] != self.name:
            return False
        if not rec.get("on") or rec["on"] != on:
            return False
        if (rec.get("why") or "quota") == SIGNED_OUT or rec.get("of") == "":
            return True
        return bool(model) and model in self._met(rec)

    @staticmethod
    def _met(rec: dict) -> list:
        """The models whose work is the proof that `rec` is over, its own first: each must have worked. More than one
        only where limits that named no model were met on others (`unsure`). Empty: nothing proves it."""
        known = rec.get("of") or rec.get("ran")
        return [known, *(m for m in rec.get("unsure") or [] if m != known)] if known else []

    def _unsure(self, rec: dict, others: list) -> dict:
        """`rec`, told of a limit that named no model, with the model it was met on kept where no open stop of this
        account waits for that one: it may be the limit already told or another, so no second card is sent and
        `rec` stays until that model has worked too. The whole account's limit covers every model."""
        model = self._model()
        if not (model and self._met(rec)) \
                or any(model in self._met(r) for r in (rec, *others) if r.get("on") == rec.get("on")):
            return rec
        return dict(rec, unsure=[*(rec.get("unsure") or []), model])

    def _doubted(self, rec: dict, others: list, on: str, of: Optional[str], fresh: bool) -> dict:
        """`rec`, a stop already told, with what this reading of a limit leaves unproven kept in `doubts`: evidence
        for whoever looks into it. It names no model for the stop and closes nothing; where the reading may be this
        account's, `_unsure` keeps the stop open. `fresh`: a turn was really refused now, so it is no old text."""
        model, met = of or self._model(), self._met(rec)
        rows = [r for r in rec.get("doubts") or [] if not (fresh and on and on == rec.get("on") and r[:2] == [model, FROM_SCREEN])]
        if not on or on != rec.get("on"):
            why = NO_ACCOUNT
        elif rec.get("of") == "" or of == "":
            why = ""                    # the whole account's limit, on this account, covers every model
        elif not model:
            why = NO_MODEL
        elif not met:
            why = FIRST_UNKNOWN
        else:
            known = any(model in self._met(r) for r in (dict(rec, unsure=[]), *others) if r.get("on") == on)
            why = "" if fresh or known or model in (rec.get("unsure") or []) else FROM_SCREEN
        if why and [model, why] not in [r[:2] for r in rows]:
            self.log("limit reading not proven to be stop %s: %s (model %s)" % (rec.get("stop"), why, model or "not read"))
            rows = [*rows, [model, why, self.now()]][-DOUBTS_KEEP:]
        out = {k: v for k, v in rec.items() if k != "doubts"}
        return dict(out, doubts=rows) if rows else out

    def _rest(self, rec: dict, model: str) -> Optional[dict]:
        """What is left of `rec`, still open, now that `model` is proven to work; None when that was all of it.
        Its marks stay as the card was sent."""
        left = [m for m in self._met(rec) if m != model]
        if not (left and _carded(rec)):
            return None
        gone = ("back", "by", "unsure") + (() if rec.get("of") == left[0] else ("of", "ran"))
        out = {k: v for k, v in rec.items() if k not in gone}
        if out.get("doubts"):           # that model works: nothing left over from it is in doubt any more
            out["doubts"] = [r for r in out["doubts"] if r[:2] != [model, FROM_SCREEN]]
        return {**out, **({} if out.get("of") else {"ran": left[0]}), **({"unsure": left[1:]} if left[1:] else {})}

    @staticmethod
    def _confirmed(rec: dict, by_screen: bool, model: str, at: float) -> bool:
        """Whether this reading is the proof `cleared` asks for: with `by_screen`, the second one on that model."""
        return not by_screen or (at - float(rec.get("back") or at) >= CONFIRM_S and rec.get("by", model) == model)

    @staticmethod
    def _seen(rec: dict, model: str, at: float) -> dict:
        """`rec` with its first reading of a recovery, which counts for the model it was made on."""
        same = rec.get("back") and rec.get("by", model) == model
        return dict(rec, back=rec["back"] if same else at, **({"by": model} if rec.get("unsure") else {}))

    def _end(self, rec: dict) -> bool:
        """Close the episode `rec`, which is over (`_over`, `_signed_in`). A stop whose card was posted is first
        noted as recovered, for the heartbeat, so that card and note go together. False when the note could not
        be kept: the caller keeps the episode and comes again."""
        proven = _carded(rec) and isinstance(rec.get("stop"), str) and rec.get("on")
        return (not proven or self._note_recovered(rec["stop"])) and self.retire(rec)

    def _note_recovered(self, stop: str) -> bool:
        from local_record import write_whole
        at = self.now()
        try:
            rows = [r for r in recovered_stops(self.workspace, at) if r[0] != stop]
            write_whole(self.workspace.joinpath(*RECOVERED_FILE), {"recovered": [[stop, at], *rows][:RECOVERED_KEEP]})
            return True
        except OSError as e:
            self.log("recovered stop not kept:", type(e).__name__)
            return False

    def _signed_in(self, rec: dict, on: str, why: str) -> bool:
        """Whether a limit (`why`) hit on account `on` shows the sign-out `rec` tells of is over."""
        return why != SIGNED_OUT and rec.get("why") == SIGNED_OUT and self._over(rec, on, "")

    @staticmethod
    def _put_aside(rec: dict, others: list) -> list:
        """`others` with `rec`, a stop still open, first. None is dropped, however many there are."""
        return [{k: v for k, v in rec.items() if k not in ("back", "by", "last", "others")}, *others]

    def _still_open(self, others: list, by_screen: bool, on: str, model: str, at: float) -> list:
        """`others` without those this recovery ends, by the proof `cleared` asks for."""
        left = []
        for rec in others:
            if not self._over(rec, on, model):
                left.append({k: v for k, v in rec.items() if k != "back"})
            elif not self._confirmed(rec, by_screen, model, at):
                left.append(self._seen(rec, model, at))
            elif (rest := self._rest(rec, model)) is not None:
                left.append(rest)
            elif not self._end(rec):
                left.append(rec)
        return left

    def _marks(self, on: str, of: Optional[str]) -> dict:
        """Whose stop this is, as a client is told it (STOP_MARKS). Made once, when the stop starts."""
        import stop_account
        account = stop_account.label(self.workspace, self.kind, on)
        return {**({"stop_account": account} if account else {}), **({"stop_model": of} if of else {})}

    def health(self, state: str, resets_at=None) -> None:
        if not self.runtime:
            return
        try:
            import core_account_health
            account = ""
            if self.account is not None:
                account = self.account() or ""
            if state == "ok":
                core_account_health.mark_ok(self.workspace, self.runtime, account, now=self.now(), log=self.log)
            else:
                core_account_health.mark(self.workspace, state, self.runtime, account, resets_at,
                                         now=self.now(), log=self.log)
        except Exception as e:  # noqa: BLE001 - advisory: the health record never stops the notice
            self.log("account health not kept:", type(e).__name__)

    def load(self) -> dict:
        try:
            rec = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return rec if isinstance(rec, dict) else {}

    def save(self, rec: dict) -> bool:
        from local_record import write_whole
        try:
            write_whole(self.path, rec)
            return True
        except OSError as e:
            self.log("quota record not kept:", type(e).__name__)
            return False

    def carded(self, why: str = "quota") -> bool:
        """Whether this limit's (or, with `why` SIGNED_OUT, this sign-out's) notice is the account card, posted."""
        rec = self.load()
        return bool(rec.get("since") and rec.get("told") and rec.get("via") != "notice"
                    and (rec.get("why") or "quota") == why)

    def yield_to_notice(self) -> None:
        """The card could not be posted and the caller's own notice tells this limit instead: no
        card is sent for it later, so the owner gets one message per limit."""
        rec = self.load()
        if rec.get("since") and not rec.get("told"):
            self.save(dict(rec, told=True, via="notice"))

    def cleared(self, by_screen: bool = False) -> str:
        """The core is working again: the episode is over and its item closes; a later limit is a new one.
        Called without `by_screen` it is proof by itself (a turn was answered). `by_screen`: one live
        reading of the screen showed the core ready or working, as it also does while a turn runs into
        the same limit again. So the episode is kept under `last`, still open, and ends on a further
        such reading at least CONFIRM_S after the first, with no limit seen between. Nothing ends it
        but these calls: no clock, no reset time, no reading that is missing or old.
        A stop this recovery does not end (`_over`: another account or model works) is put aside, still open."""
        self._reopen_owed()
        rec, at = self.load(), self.now()
        kept, last = _others(rec), rec.get("last")
        if not (kept or rec.get("since") or isinstance(last, dict)):
            return self._cleared(rec, [], by_screen, at)
        on, model = self._on(), self._model()
        others = self._still_open(kept, by_screen, on, model, at)
        now = rec if rec.get("since") else last
        if isinstance(now, dict) and _carded(now) and not self._over(now, on, model):
            self.save({"others": self._put_aside(now, others)})
            if now is last:
                return ""
            self.health("ok")
            return "quota-cleared"
        if others != kept:
            rec = dict(rec, others=others)
            self.save(rec if others else {k: v for k, v in rec.items() if k != "others"})
        return self._cleared(rec, others, by_screen, at, model)

    def _cleared(self, rec: dict, others: list, by_screen: bool, at: float, model: str = "") -> str:
        """`cleared` for the record's own episode; `others` stay as they are."""
        aside = {"others": others} if others else {}
        rec = {k: v for k, v in rec.items() if k != "others"}
        if not rec.get("since"):
            last = rec.get("last")
            if isinstance(last, dict) and self._confirmed(last, by_screen, model, at):
                rest = self._rest(last, model)
                if rest is not None:
                    self.save({"others": self._put_aside(rest, others)})
                elif self._end(last):
                    self.save(aside)
            elif isinstance(last, dict) and self._seen(last, model, at) != last:
                self.save({"last": self._seen(last, model, at), **aside})
            else:
                self.settle_owed()
            return ""
        rest = None if by_screen else self._rest(rec, model)
        if not by_screen and rest is None and not self._end(rec):
            return ""           # its cards could not be noted as owed: the episode ends on a later pass
        self.save({"last": self._seen(rec, model, at), **aside} if by_screen else
                  {"others": self._put_aside(rest, others)} if rest is not None else aside)
        self.health("ok")
        return "quota-cleared"

    def _owed(self) -> Optional[list]:
        """The cards still to be changed in place; None when the list cannot be read now."""
        try:
            raw = json.loads(self.owed_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except ValueError:
            self.log("quota cards owed: unreadable list dropped")
            return []
        except OSError:
            return None
        rows = raw.get("owed") if isinstance(raw, dict) else None
        return [r for r in rows if isinstance(r, dict) and isinstance(r.get("event"), str)] if isinstance(rows, list) else []

    def _keep_owed(self, rows: list) -> bool:
        from local_record import write_whole
        try:
            # Too many: the held ones go first, they are never asked.
            rows = sorted(rows, key=lambda r: bool(r.get("proven")))
            write_whole(self.owed_path, {"owed": rows[-OWED_KEEP:]})
            return True
        except OSError as e:
            self.log("quota cards owed not kept:", type(e).__name__)
            return False

    def _proven(self, rows: list) -> Optional[list]:
        """`rows` owed, each that was noted on proof marked `proven`: an earlier engine noted some without any, and
        what it left of its proof is its list of recovered stops. None when that cannot be read now."""
        if all(r.get("proven") for r in rows):
            return rows
        try:
            over = {stop for stop, _ in recovered_stops(self.workspace, self.now())}
        except OSError:
            return None
        return [dict(r, proven=True) if r.get("stop") in over else r for r in rows]

    def _reopen_owed(self) -> None:
        """A stop an earlier engine noted as over without proof is open again in the record, so the heartbeat names
        it and its card stays. What it was of is not in the note, so nothing closes it."""
        owed = self._owed()
        rows = self._proven(owed) if owed else None
        wrong = [r for r in rows or [] if r.get("stop") and not r.get("proven")]
        if not wrong:
            return
        rec = self.load()
        last = rec.get("last") if isinstance(rec.get("last"), dict) else {}
        named = {r.get("stop") for r in (rec, last, *_others(rec))}
        again = [{"since": self.now(), "stop": r["stop"], "why": SIGNED_OUT if r.get("signed_out") else "quota", "told": True,
                  "via": "card", "events": [r["event"]] if r["event"] else [],
                  **({"items": {r["event"]: r["item"]}} if r.get("item") else {})} for r in wrong if r["stop"] not in named]
        # The record first: a stop is never in neither.
        if self.save(dict(rec, others=[*_others(rec), *again])):
            self._keep_owed([r for r in rows if r not in wrong])

    def retire(self, rec: dict) -> bool:
        """The episode `rec` told of is over: its card says so in place of its buttons, so it waits on the
        owner no longer. What is owed is noted first, on disk, and asked until done (`settle_owed`):
        the episode's one item by its stop, or, from a sender that names no stops, each card posted.
        False when it could not be noted: the caller keeps the episode and comes again."""
        settle = getattr(self.send, "settle", None)
        events = [e for e in rec.get("events") or [] if isinstance(e, str) and e]
        stop = rec.get("stop") if getattr(self.send, "stops", False) and isinstance(rec.get("stop"), str) \
            and rec.get("tried") else ""
        if settle is None or not (stop or (events and rec.get("via") == "card")):
            return True
        owed = self._owed()
        if owed is None:
            return False
        signed_out = (rec.get("why") or "quota") == SIGNED_OUT
        items = rec.get("items") if isinstance(rec.get("items"), dict) else {}
        if stop:
            # A card whose answer never came back has no event here; its stop still names its item.
            first = next((e for e in events if isinstance(items.get(e), dict)), events[0] if events else "")
            rows = [{"stop": stop, "event": first, "signed_out": signed_out, "proven": True,
                     **({"item": items[first]} if isinstance(items.get(first), dict) else {})}]
            rows = [] if any(r.get("stop") == stop for r in owed) else rows
        else:
            known = {r["event"] for r in owed if r.get("proven")}
            rows = [{"event": e, "signed_out": signed_out, "proven": True, **({"item": items[e]} if isinstance(items.get(e), dict) else {})}
                    for e in events if e not in known]
        if rows and not self._keep_owed(owed + rows):
            return False
        self.settle_owed(now=True)
        return True

    def settle_owed(self, now: bool = False) -> None:
        """Ask each owed card to say it is over. One that carries an item, or stands for a stop, is asked
        until that is done, at RETRY_S doubling; another is dropped once refused, or after AGAIN_TRIES. One an
        earlier engine noted without proof (`_proven`) is held: never asked."""
        settle = getattr(self.send, "settle", None)
        owed = self._proven(self._owed() or []) if settle is not None else None
        if not owed:
            return
        at, left, asked = self.now(), [], False
        for row in owed:
            if not row.get("proven") or (not now and at < float(row.get("next") or 0)):
                left.append(row)
                continue
            asked = True
            try:
                done = settle(row["event"], signed_out=bool(row.get("signed_out")), item=row.get("item"),
                              **({"stop": row["stop"]} if row.get("stop") else {}))
            except Exception as e:  # noqa: BLE001 - a card that cannot be changed never stops the core's adapter
                self.log("quota card not settled:", type(e).__name__)
                done = None
            tries = int(row.get("tries") or 0) + 1
            kept = row.get("item") or row.get("stop")
            if done is True or (not kept and (done is False or tries >= AGAIN_TRIES)):
                continue
            left.append(dict(row, tries=tries, next=at + RETRY_S * 2 ** min(tries - 1, AGAIN_TRIES)))
        if asked:
            self._keep_owed(left)

    def _send(self, rec: dict, follow: bool = False):
        """What the sender answered: the posted card's event id where it gives one, else whether it was posted.
        `follow`: a further card of an episode already told; with a sender that names stops it carries no
        item of its own, so the episode stays one item."""
        why = rec.get("why") or "quota"
        text = words(self.name, str(rec.get("reset") or ""), why, bool(rec.get("credits")), str(rec.get("note") or ""),
                     bool(rec.get("switched")))
        named = {}
        if getattr(self.send, "stops", False) and isinstance(rec.get("stop"), str):
            named = {"stop": rec["stop"], **({"follow": True} if follow else {}),
                     **_marks_of(rec)}
        return self.send(text, signed_out=True, **named) if why == SIGNED_OUT else self.send(text, **named)

    @staticmethod
    def _with_event(rec: dict, posted) -> dict:
        """`rec` with the card just posted: its event and, where its message carries one, its item."""
        event = posted.get("event") if isinstance(posted, dict) else posted
        if not (isinstance(event, str) and event):
            return rec
        events = ([e for e in rec.get("events") or [] if isinstance(e, str)] + [event])[-EVENTS_KEEP:]
        out = dict(rec, events=events)
        if isinstance(posted, dict) and isinstance(posted.get("item"), dict):
            kept = rec.get("items") if isinstance(rec.get("items"), dict) else {}
            out["items"] = {**{k: v for k, v in kept.items() if k in events}, event: posted["item"]}
        return out

    def hit(self, reset: str = "", reset_at=None, tasks: Sequence[str] = (), why: str = "quota",
            credits: bool = False, note: str = "", switched: bool = False, model: Optional[str] = None,
            fresh: bool = False) -> str:
        """The runtime said it is out of usage (`why` SIGNED_OUT: it is signed out, told the same way). 'quota-card' (posted to the owner's DM), 'quota-not-posted'
        (tried again later), or '' (told already this episode, or tried too recently). `tasks`: the
        owner's messages now waiting on the limit; each gets the card once ('quota-card-again').
        `model`: the one whose own limit it is, "" for the whole account's, None when that is not known.
        `fresh`: a turn was refused just now; without it the limit is read off a screen or a hold and may be old.
        The limit or sign-out of another account, or another model's limit, is a stop of its own; the one told
        stays open."""
        self._reopen_owed()
        self.settle_owed()
        rec, at = self.load(), self.now()
        # Just after a switch the limit may still be the previous account's: whose it is is not known.
        on = "" if switched else self._on()
        of = _family(model) or (None if model else model)
        others = [{k: v for k, v in r.items() if k != "back"} for r in _others(rec)]
        rec.pop("others", None)
        over = []                        # earlier episodes this one is not part of
        if rec.get("name") and rec.get("name") != self.name:
            over, rec = over + [rec], {}     # another runtime's limit (the core switched): this one is new
        if rec.get("since") and (rec.get("why") or "quota") != why:
            over, rec = over + [rec], {}     # signed out after a limit, or the other way: a new episode
        if _carded(rec) and self._other_limit(rec, on, of):
            over, rec = over + [rec], {}     # another account's, or another model's limit
        last = rec.get("last")
        if isinstance(last, dict) and last.get("since") and last.get("name") == self.name and last.get("why") == why \
                and not self._other_limit(last, on, of):
            # A turn ran against the limit already told, or it is back before it was known to be over.
            rec = {k: v for k, v in last.items() if k != "back"}
        elif isinstance(last, dict):
            over.append(last)
            rec = {k: v for k, v in rec.items() if k != "last"}
        over += [r for r in others if self._signed_in(r, on, why)]
        others = [r for r in others if r not in over]
        # A stop whose card is posted closes on proof alone: until then it is kept beside this one.
        aside = [r for r in over if _carded(r) and not self._signed_in(r, on, why)]
        if not rec.get("since"):
            back = next((r for r in others if r.get("name") == self.name and (r.get("why") or "quota") == why
                         and not self._other_limit(r, on, of)
                         and ((r.get("on") or "") == on or (not on and why != SIGNED_OUT))), None)
            if back is not None:
                others.remove(back)
                rec = back               # that account or model is stopped again: the same stop
        for r in aside:
            others = self._put_aside(r, others)
        if not all([self._end(ended) for ended in over if ended not in aside]):
            return "quota-not-posted"    # its close is not on disk: the record stays, and this comes again
        known = bool(rec.get("since"))
        if not known:
            # One id for this limit or sign-out, from its first sight to its end: every card, retry and
            # close of it names this and nothing else, so a later one of the same cause is never touched.
            rec = {"since": at, "stop": new_stop_id()}
            if on:
                rec["on"] = on
            if of is not None and why != SIGNED_OUT:
                rec["of"] = of
            elif why != SIGNED_OUT and self._model():
                rec["ran"] = self._model()     # the limit names no model: the one it was met on
            rec.update(self._marks(on, rec.get("of")))
        elif not rec.get("stop") and not rec.get("events"):
            rec = dict(rec, stop=new_stop_id())     # told before stops had ids and still on: one from now on
        if known and why != SIGNED_OUT:
            rec = self._doubted(rec, others, on, of, fresh)
        if of is None:
            rec = self._unsure(rec, others)
        if others:
            rec["others"] = others
        rec["name"] = self.name
        rec["why"] = why
        rec["seen"] = at                 # a limit with no reset time is dated from when it was last seen
        told_at, moved = rec.get("reset_at"), False
        if reset_at is not None:
            moved = told_at is None or abs(float(reset_at) - float(told_at)) > SAME_RESET_S
            rec["reset_at"] = float(reset_at)
        elif told_at is not None and at >= float(told_at):
            # Still stopped past the time given, and no other is known: that time is not told on.
            rec = {k: v for k, v in rec.items() if k not in ("reset", "reset_at")}
        if reset and (moved or not rec.get("reset")):
            rec["reset"] = reset[:60]
        if credits:
            rec["credits"] = True        # the account can go on with usage credits: the card says how
        rec["switched"] = bool(switched)    # the account was just switched: the limit may still be the previous one's
        if note and why != SIGNED_OUT:
            rec["note"] = note[:NOTE_MAX]
        self.health(SIGNED_OUT if why == SIGNED_OUT else "quota", rec.get("reset_at"))
        if why != SIGNED_OUT:
            rec = self.tell_rooms(rec)
        if rec.get("told"):
            return self.again(rec, [str(t) for t in tasks if t])
        if at - float(rec.get("tried") or 0) < RETRY_S:
            self.save(rec)
            return ""
        # Tried is kept before the send: a stop mid-send waits RETRY_S rather than posting twice at once.
        rec["tried"] = at
        if not self.save(rec):
            return "quota-not-posted"
        try:
            posted = self._send(rec)
        except Exception as e:  # noqa: BLE001 - a notice that cannot be sent never stops the core's adapter
            self.log("quota card not sent:", type(e).__name__)
            posted = False
        if not posted:
            return "quota-not-posted"
        # The messages waiting now are answered by this card.
        self.save(dict(self._with_event(rec, posted), told=True, via="card",
                       carded=[str(t) for t in tasks if t][-CARDED_KEEP:]))
        return "quota-card"

    def tell_rooms(self, rec: dict) -> dict:
        """Each message waiting from a shared room is told the limit there, once, under itself: the card
        goes to the owner's DM only, and a room used to hear nothing. Returns `rec` with those it told."""
        try:
            import activity_rows
            told = [t for t in rec.get("roomed") or [] if isinstance(t, str)]
            line = room_words(self.name, str(rec.get("reset") or ""))
            for tid, path in room_tasks(self.workspace).items():
                if tid in told:
                    continue
                task, room = activity_rows.task_from_file(path)
                if not room:
                    continue
                activity_rows.append(line, kind="notice", room=room, task=task, audience="room",
                                     projection="TASK_STATUS", pid="quota:%s:%s:on-hold" % (int(rec["since"]), tid),
                                     workspace=self.workspace)
                told.append(tid)
            return dict(rec, roomed=told[-ROOMED_KEEP:]) if told else rec
        except Exception as e:  # noqa: BLE001 - the card in the DM stands without it
            self.log("room not told the limit:", type(e).__name__)
            return rec

    def again(self, rec: dict, tasks: list) -> str:
        """The card once more for each owner message that arrived since: told, never left to wait."""
        carded = [t for t in rec.get("carded") or [] if isinstance(t, str)]
        fresh = [t for t in tasks if t not in carded]
        failed = rec.get("again_failed") if isinstance(rec.get("again_failed"), dict) else {}
        if not fresh or self.now() < float(failed.get("next") or 0):
            self.save(rec)
            return ""
        # Recorded before the send: a stop mid-send never posts it twice for the same message.
        done = dict(rec, carded=(carded + fresh)[-CARDED_KEEP:])
        done.pop("again_failed", None)
        self.save(done)
        try:
            posted = self._send(rec, follow=True)
        except Exception as e:  # noqa: BLE001 - a notice that cannot be sent never stops the core's adapter
            self.log("quota card not sent:", type(e).__name__)
            posted = False
        if posted:
            # A sender that names stops closes the episode by its stop: a further card is not owed anything.
            if not (getattr(self.send, "stops", False) and rec.get("stop")):
                self.save(self._with_event(done, posted))
            return "quota-card-again"
        # A confirmed failure: the messages stay uncarded and are tried again, ever later up to a ceiling.
        tries = min(int(failed.get("n") or 0) + 1, AGAIN_TRIES)
        self.save(dict(rec, again_failed={"n": tries, "next": self.now() + RETRY_S * 2 ** (tries - 1)}))
        return "quota-not-posted"


def owner_waiting(workspace) -> list:
    """Ids of the owner's messages waiting in the core's queue (`access_tier: owner`). A tap on a card
    is not one: it answers that card, and a new card would replace the one tapped before the tap acts."""
    out = []
    try:
        import task_queue
        files = task_queue.pending_files(Path(workspace))
    except Exception:  # noqa: BLE001 - no queue read: nobody to card
        return out
    for p in files:
        if is_owner_task(p) and not is_card_tap(p):
            out.append(p.name[:-4] if p.name.endswith(".txt") else p.name)
    return out


def _header(path, name: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            for _, line in zip(range(80), f):
                if line.startswith(name + ":"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


def is_owner_task(path) -> bool:
    """The task's own header says the owner sent it."""
    return _header(path, "access_tier") == "owner"


def is_card_tap(path) -> bool:
    """The task is a tap on a card's button (it carries a `card_click` header)."""
    return bool(_header(path, "card_click"))
