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
    def send(text: str, signed_out: bool = False, stop: str = "", follow: bool = False) -> bool:
        """`stop`: this limit's (or sign-out's) own id. `follow`: a further card of a stop already told."""
        cmd = [*argv, "--workspace", str(workspace), "post", "--owner-dm",
               "--signed-out" if signed_out else "--retry", "--lead", text,
               *(["--stop", stop] if stop else []), *(["--follow"] if follow else []), *([] if item else ["--no-item"])]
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


# Cards posted before stops had ids (or by a caller that names none): the ledger holds them without one.
OLD_CARD_ID, OLD_KEEP_S = "core-account-switch", 8 * 86400    # a weekly limit, and a day
OLD_SIGNED_OUT, OLD_RETRY = "account-card:signed-out:", "retry now"
CARD_TIMES = ("state", "account-card-keys.json")    # event -> when that card was posted (account_card.ISSUED)


def old_cards(workspace, now: float) -> list:
    """[{event, signed_out, sent}] for the limit and signed-out cards of the core that name no stop and were
    never closed. A limit card offers Retry; a signed-out card offers Sign in again, or its own send was named
    so. A card that cannot be told from the menu the owner asks for is left out: that menu is never closed."""
    import issued_cards
    doc = issued_cards._load(issued_cards.ledger_path(workspace))
    try:
        times = json.loads(Path(workspace).joinpath(*CARD_TIMES).read_text(encoding="utf-8"))["cards"]
    except (OSError, ValueError, KeyError, TypeError):
        times = {}
    sends = sorted((float(at), op) for op, at in (doc.get("intents") or {}).items() if op.startswith("account-card:"))
    out = []
    for event, card in [*(doc.get("retired") or {}).items(), *(doc.get("cards") or {}).items()]:
        if not isinstance(card, dict) or card.get("card_id") != OLD_CARD_ID or card.get("stop") or card.get("why") == "settled":
            continue
        kept = times.get(event) if isinstance(times, dict) else None
        # A replaced card keeps no time of its own: it was sent before it was replaced.
        sent = float(card.get("issued_at") or (kept or {}).get("ts") or float(card.get("expires_at") or 0) - issued_cards.TTL_S)
        # Its send by the very time it was meant at; a replaced card's, when every send it could be was named so.
        ops = [op for at, op in sends if (at == sent if card.get("issued_at") else kept and 0 <= sent - at <= SEND_TIMEOUT_S)]
        offers = card.get("offers") if isinstance(card.get("offers"), dict) else {}
        signed_out = "Sign in again" in offers or bool(ops) and all(op.startswith(OLD_SIGNED_OUT) for op in ops)
        if now - sent <= OLD_KEEP_S and (signed_out or OLD_RETRY in offers):
            out.append({"event": event, "signed_out": signed_out, "sent": sent})
    return out


def new_stop_id() -> str:
    """A new id for one limit or sign-out. Drawn at random, not from the clock or the cause: two stops may
    share both, in one core or across an owner's agents. The record keeps it from before the first send."""
    import secrets
    return "stop_" + secrets.token_hex(8)


class StopUnread(Exception):
    """The notice's record exists but cannot be read, so whether a stop is open is not known."""


def open_stop(workspace) -> Optional[str]:
    """The id of the stop whose card is still open, else None (`open_card`)."""
    return open_card(workspace)[0]


def open_card(workspace) -> tuple:
    """(the id of the stop whose card is still open, that stop's first card's event), each None when not
    known. They stay while a recovery is seen but not yet confirmed (kept under `last`), and go when the
    record is emptied."""
    path = Path(workspace).joinpath(*FILE)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        raise StopUnread(type(e).__name__) from e
    if not isinstance(rec, dict):
        raise StopUnread("not an object")
    if not rec.get("since") and isinstance(rec.get("last"), dict):
        rec = rec["last"]
    carded = rec.get("since") and rec.get("told") and rec.get("via") != "notice"
    if not (carded and isinstance(rec.get("stop"), str)):
        return None, None
    events = rec.get("events") if isinstance(rec.get("events"), list) else []
    # Only the newest EVENTS_KEEP are kept, so a full list may have lost the first.
    first = events[0] if events and len(events) < EVENTS_KEEP and isinstance(events[0], str) else None
    return rec["stop"], first


class QuotaNotice:
    """`send(text) -> bool` posts the account card led by `text`; `name` is the runtime as the owner reads it."""

    def __init__(self, workspace, name: str, send: Callable[[str], bool], log: Callable[..., None] = print,
                 now: Callable[[], float] = time.time, runtime: str = "",
                 account: Optional[Callable[[], str]] = None, signin: Optional[Callable[[], Optional[str]]] = None):
        self.path = Path(workspace).joinpath(*FILE)
        self.owed_path = Path(workspace).joinpath(*OWED_FILE)
        self.workspace = Path(workspace)
        self.name, self.send, self.log, self.now = name, send, log, now
        # With `runtime` ("codex" | "claude"), the limit is also recorded in core_account_health.
        self.runtime, self.account = runtime, account
        self._ledger = None         # (the card ledger's stamp, the old cards it held)
        self.signin = signin        # a digest of the account in use, to tell its limit from another account's

    def _on(self) -> str:
        try:
            return (self.signin() if self.signin else "") or ""
        except Exception:  # noqa: BLE001 - unread: the limit is taken for the one already told
            return ""

    def _other_account(self, rec: dict) -> bool:
        """Whether the account in use is known to be another than the one `rec` tells of."""
        on = self._on()
        return bool(on and rec.get("on") and on != rec["on"])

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
        but these calls: no clock, no reset time, no reading that is missing or old."""
        rec, at = self.load(), self.now()
        if not rec.get("since"):
            last = rec.get("last")
            if isinstance(last, dict) and (not by_screen or at - float(last.get("back") or at) >= CONFIRM_S):
                if self.retire(last) and self.retire_old(at if not by_screen else float(last["back"])):
                    self.save({})
            elif isinstance(last, dict) and last.get("back") is None:
                self.save({"last": dict(last, back=at)})
            else:
                self.settle_owed()
                if not isinstance(last, dict) and self._old():
                    # Cards of a limit this record no longer tells of: the same proof ends them.
                    back = float(rec.get("old_back") or at)
                    if by_screen and at - back < CONFIRM_S:
                        self.save({"old_back": back})
                    elif self.retire_old(back if by_screen else at):
                        self.save({})
            return ""
        if not by_screen and not (self.retire(rec) and self.retire_old(at)):
            return ""           # its cards could not be noted as owed: the episode ends on a later pass
        self.save({"last": dict(rec, back=at)} if by_screen else {})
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
            write_whole(self.owed_path, {"owed": rows[-OWED_KEEP:]})
            return True
        except OSError as e:
            self.log("quota cards owed not kept:", type(e).__name__)
            return False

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
            rows = [{"stop": stop, "event": first, "signed_out": signed_out,
                     **({"item": items[first]} if isinstance(items.get(first), dict) else {})}]
            rows = [] if any(r.get("stop") == stop for r in owed) else rows
        else:
            known = {r["event"] for r in owed}
            rows = [{"event": e, "signed_out": signed_out, **({"item": items[e]} if isinstance(items.get(e), dict) else {})}
                    for e in events if e not in known]
        if rows and not self._keep_owed(owed + rows):
            return False
        self.settle_owed(now=True)
        return True

    def _old(self) -> list:
        """The old cards (`old_cards`) not yet owed. The ledger is read again only when it changed."""
        if getattr(self.send, "settle", None) is None:
            return []
        import issued_cards
        try:
            at = issued_cards.ledger_path(self.workspace).stat()
            stamp = (at.st_mtime_ns, at.st_size)
            if self._ledger is None or self._ledger[0] != stamp:
                self._ledger = (stamp, old_cards(self.workspace, self.now()))
        except FileNotFoundError:
            return []
        except Exception as e:  # noqa: BLE001 - unread: the old cards stay as they are
            self.log("old quota cards not read:", type(e).__name__)
            return []
        owed = {r["event"] for r in self._owed() or []}
        return [c for c in self._ledger[1] if c["event"] not in owed and self.now() - c["sent"] <= OLD_KEEP_S]

    def retire_old(self, before: float) -> bool:
        """The core is confirmed working since `before`: every old card sent by then is over, and is owed its
        closing words. One sent later, or one that names its stop, is not touched. False: not noted."""
        old = [c for c in self._old() if c["sent"] <= before]
        if not old:
            return True
        owed = self._owed()
        if owed is None:
            return False
        # A few at a time, so the monitor is never held up by many edits; the rest are found again.
        room, at = max(0, OWED_KEEP - len(owed)), self.now()
        rows = [dict(c, next=at + 10 * (i // 3)) for i, c in enumerate(old[:room])]
        if rows and not self._keep_owed(owed + rows):
            return False
        self.settle_owed()
        return True

    def settle_owed(self, now: bool = False) -> None:
        """Ask each owed card to say it is over. One that carries an item, or stands for a stop, is asked
        until that is done, at RETRY_S doubling, and an old card for OLD_KEEP_S; another is dropped once
        refused, or after AGAIN_TRIES."""
        settle = getattr(self.send, "settle", None)
        owed = self._owed() if settle is not None else None
        if not owed:
            return
        at, left, asked = self.now(), [], False
        for row in owed:
            if not now and at < float(row.get("next") or 0):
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
            kept = row.get("item") or row.get("stop") or at - float(row.get("sent") or 0) <= OLD_KEEP_S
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
            named = {"stop": rec["stop"], **({"follow": True} if follow else {})}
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
            credits: bool = False, note: str = "", switched: bool = False) -> str:
        """The runtime said it is out of usage (`why` SIGNED_OUT: it is signed out, told the same way). 'quota-card' (posted to the owner's DM), 'quota-not-posted'
        (tried again later), or '' (told already this episode, or tried too recently). `tasks`: the
        owner's messages now waiting on the limit; each gets the card once ('quota-card-again')."""
        self.settle_owed()
        rec, at = self.load(), self.now()
        over = []                        # earlier episodes this one ends: their cards wait on the owner no longer
        if rec.get("name") and rec.get("name") != self.name:
            over, rec = over + [rec], {}     # another runtime's limit (the core switched): this one is new
        if rec.get("since") and (rec.get("why") or "quota") != why:
            over, rec = over + [rec], {}     # signed out after a limit, or the other way: a new episode
        until = rec.get("reset_at")
        # The reset time is an estimate that moves or goes missing while the core stays stopped: it ends nothing.
        if rec.get("told") and until is not None and at >= float(until) and self._other_account(rec):
            over, rec = over + [rec], {}     # the earlier account's limit reset and this is another's
        last = rec.get("last")
        if isinstance(last, dict) and last.get("since") and last.get("name") == self.name and last.get("why") == why \
                and not self._other_account(last):
            # A turn ran against the limit already told, or it is back before it was known to be over.
            rec = {k: v for k, v in last.items() if k != "back"}
        elif isinstance(last, dict):
            over.append(last)
            rec = {k: v for k, v in rec.items() if k != "last"}
        if not all([self.retire(ended) for ended in over]):
            return "quota-not-posted"    # its close is not on disk: the record stays, and this comes again
        if not rec.get("since"):
            # One id for this limit or sign-out, from its first sight to its end: every card, retry and
            # close of it names this and nothing else, so a later one of the same cause is never touched.
            rec = {"since": at, "stop": new_stop_id()}
            on = self._on()
            if on:
                rec["on"] = on
        elif not rec.get("stop") and not rec.get("events"):
            rec = dict(rec, stop=new_stop_id())     # told before stops had ids and still on: one from now on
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
