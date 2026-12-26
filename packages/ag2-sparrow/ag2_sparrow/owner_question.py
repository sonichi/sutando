"""A question card to the agent's owner about one task: sent once, checked at S.space, never trusted from words.

`ensure` sends one `room.question.ask` card in the agent's DM with its owner and keeps, beside the hold
marker, the exact proposal and the question's id. The record is written before the call, so a repeat sends the
same words under the same operation id and the server answers with the same card. `check` reads that question
back: only the owner's own `approve` on it releases the item. A no, or a card that lapsed, ends the item with one
line to the asker. An id already used for other words is looked up and adopted only when it is this very card.

What differs between adapters is behind `Host`: where their files are and how they speak to the asker."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import _dirs, agent_actions, diagnostics, gateway_instance, proactive_routing, task_hold, watched_tasks
from .agent_identity import valid_mxid
from .task_io import attested_headers

ASK_TEXT_MAX = 1200
MESSAGE_MAX = 400
EXPIRES_S = 7 * 24 * 3600
EXPIRES_GRACE_S = 3600
TRIES, RETRY_S = 3, 2.0
# `sweep` leaves a send not confirmed alone this long: its own hold may still be running.
RETRY_AFTER_S = 60.0
UNCONFIRMED = ("sending", "unknown")
# A record's `card` until it is open: whether one stands on the server. NO_ROOM: none, the limit refused it.
# MAY_STAND: a try's outcome is not known, or an older version wrote the record without the word.
NEVER_SENT, NO_ROOM, MAY_STAND = "never_sent", "no_room", "may_stand"
# The server refused a new question before storing anything: the owner has as many open cards from this agent as it allows.
NO_PLACE = "open_question_limit"
# The same for a card that is word for word one of this agent's that still waits for the owner.
SAME_OPEN = "open_question_exists"
# The server says when the next place opens; an answer may open one sooner, so a try waits no longer than this.
NO_PLACE_WAIT_S = 15 * 60.0
# The same for a question that doesn't show its owner's asking guide was read; NOT_SHOWN is what one sends instead that
# somebody else asked for: the guide is the owner's own, so that turn never sees it, and the server says so on the card.
GUIDE_UNREAD, NOT_SHOWN = "ask_guide_unread", "not_shown"
TURNED_DOWN = "the question wasn't accepted"
# What else the server may answer to a new question: whether it proves that no card stands under this operation id (it
# comes after the server looked that up), whether the same question may pass later, and why, for the asker.
REFUSED = {
    GUIDE_UNREAD: (True, False, "they have written how they want to be asked, and I couldn't read it"),
    "owner_dm_required": (True, False, "they only want to be asked in their direct chat with me, and I couldn't find that one"),
    "owner_lookup_unavailable": (True, True, "the server couldn't look up who my owner is"),
    "owner_ask_settings_unavailable": (True, True, "the server couldn't look up how they want to be asked"),
    "publication_not_sent": (True, True, "the server couldn't post the question in our direct chat"),
    "publication_retired": (True, False, "a later copy of the same question is with them already"),
    "agent_chain_stopped": (True, False, "agents have written back and forth too often with no person in between"),
    "supersedes_invalid": (True, False, TURNED_DOWN),
    "replacement_in_progress": (True, False, TURNED_DOWN),
    "target_cannot_answer": (False, False, "the server says that they can't answer question cards"),
    "task_already_terminal": (False, False, "the server has this request as closed already"),
    "stale_execution_generation": (False, False, TURNED_DOWN),
    "operation_binding_mismatch": (False, False, TURNED_DOWN),
    "RATE_LIMITED": (False, True, "the server takes no more questions from me right now"),
}
# The refusal of a question sent as NOT_SHOWN; a server that doesn't know that word says INVALID_INPUT.
NOT_SHOWN_REFUSED = "ask_guide_mode_refused"
ONE_OPEN = "another question about this is already waiting for them"
NOT_FOR_OTHERS = "they have written how they want to be asked, and I can't read that for somebody else's request"
NOT_BY_LISTENER = "they have written how they want to be asked, and I can't follow that on this kind of question yet"
_GUIDE_HASH = re.compile(r"sha256:[0-9a-f]{64}")
SWEEP_BUDGET_S = 45.0
# This long refused, and the asker and the owner are told; a slip or a new token being set ends sooner. Time counts
# between two refusals in a row, at most REFUSED_GAP_S of it, and the last must be at most REFUSED_FRESH_S old.
REFUSED_TOLD_S, REFUSED_GAP_S, REFUSED_FRESH_S = 3600.0, 30 * 60.0, 10 * 60.0
_REFUSED = ("refused_from", "refused_s", "refused_at", "refused_last", "owner_told")
OWNER_REFUSED = ("The server doesn't accept my sign-in for question cards. I can't confirm that my cards reach you, or read "
                 "your answers to them. Please give me a new sign-in. Your answers count once it works.")
OPTIONS = [{"id": "approve", "label": "Approve"}, {"id": "decline", "label": "Decline"}]
ANSWERED_BY = {"answerable_by": "targets", "allow_free_text": False, "response_mode": "first"}
NOT_WRITTEN = "(not written yet)"
NO_PROPOSAL = "I was asked for something that needs your OK, and I have no recommendation."
_ANSWER_BLOCK = "[AG2 Space answer to your room question"
_QUESTION_ID = re.compile(r'"question_id":\s?"([A-Za-z0-9_-]{1,128})"')
ENDED = {"declined": "My owner said no to this.",
         "expired": "My owner didn't answer within 7 days, so I haven't done this. Ask again if you still need it.",
         "cancelled": "The question to my owner was closed without an answer, so I haven't done this.",
         "changed": "The question I put to my owner no longer stands, so I haven't done this.",
         "unused": "My owner said yes, but it wasn't done within 7 days, so that yes no longer counts. Ask again if you still "
                   "need it."}
NEVER_CONFIRMED = ("I couldn't confirm within 7 days that my question ever reached my owner, so I haven't done this. Please ask "
                   "them directly.")
NEVER_ASKED = "I wasn't able to ask my owner within 7 days, so I haven't done this. Ask again if you still need it."
ALREADY_ASKED = "I'm already asking my owner exactly this for another message of yours. The answer to that one will say how it went."


class Host:
    """The adapter one question belongs to. `cfg`: the install's own keys (AGENT_MXID, STATE_DIR, GATEWAY_INSTANCE). One
    process serves one install. The task must stay open until the owner answers: where a turn's final message answers
    its task, the adapter holds that message back, or nothing is left for the yes to free."""

    def __init__(self, cfg: dict, result_dir: Path, task_dir: Path, instance: str = ""):
        self.cfg, self.result_dir, self.task_dir, self.instance = cfg, result_dir, task_dir, instance

    def device_env(self) -> Path:
        """The file that holds this agent's relay token."""
        raise NotImplementedError

    def fields(self, tid: str) -> "dict | None":
        """The task's attested headers, as `prompt_for` names them."""
        raise NotImplementedError

    def answer(self, tid: str, body: str) -> None:
        """Close the task with `body` as its one answer. A task that has one gets no second: refuse it here too, since
        an answer may land after `settled` was asked."""
        raise NotImplementedError

    def settled(self, tid: str) -> bool:
        """Whether the task has its answer."""
        raise NotImplementedError

    def hold_again(self, tid: str) -> None:
        """Hold a task whose worker stopped before the asker heard anything."""
        raise NotImplementedError

    def connected(self) -> bool:
        """Whether a line queued now would be sent."""
        raise NotImplementedError

    def say_once(self, name: str, body: str) -> None:
        """Queue a line under a name that a restart finds again, unless it was queued before."""
        raise NotImplementedError

    def tell_still_open(self, tid: str, record: dict) -> None:
        """Tell the asker, once, that the task is not done yet."""
        raise NotImplementedError

    def tell(self, tid: str, key: str, body: str) -> None:
        """Tell the asker something while the task stays open. Told again under the same `key`, it says nothing. Only an
        adapter that puts the three acts of owner_request on cards needs it."""
        raise NotImplementedError


class NotAsked(Exception):
    """No card stands for the item. `why` is one plain clause for the asker's room, `line` a whole one in its place."""

    def __init__(self, why: str, detail: str = "", line: str = ""):
        super().__init__(detail or why)
        self.why, self.line = why, line


def read_only(host: Host, tid: str) -> "bool | None":
    """Whether `tid` is of a message that was only read; None when that cannot be told."""
    return watched_tasks.only_read(Path(host.cfg.get("STATE_DIR") or _dirs.state_dir()),
                                   host.task_dir, tid)


def only_read(host: Host, tid: str) -> bool:
    """Whether nobody may be asked or told about `tid`: its message was only read, or that cannot be told."""
    return read_only(host, tid) is not False


class OtherInstall(NotAsked):
    """The bridge module of this process is another install's."""

    def __init__(self, detail: str):
        super().__init__("I couldn't look up our direct chat just now", detail)


class AlreadyAsked(NotAsked):
    """The very same question waits for the owner as another task's, which tells its outcome."""

    def __init__(self, tid: str = "another task"):
        super().__init__("the same question is already with them", f"{tid} asks the same", ALREADY_ASKED)


class GuideUnread(NotAsked):
    """The owner has written how they want to be asked, and this question of their own was not worded by it."""

    def __init__(self, text: str, digest: str, rest: str = ""):
        super().__init__("the question wasn't accepted", "the owner's asking guide was not read")
        self.text, self.digest, self.rest = text, digest, rest

    def framed(self) -> str:
        """The text for the agent's terminal, each line marked, so that none can pass for the tool's own words."""
        return "\n".join(f"> {line}".rstrip() for line in self.text.split("\n"))


def _guide(e: agent_actions.ActionError) -> "GuideUnread | None":
    """The owner's asking guide, when that is what refused the question and it came fit to use."""
    text, digest = e.details.get("text"), e.details.get("guide_hash")
    if e.code != GUIDE_UNREAD or not (isinstance(text, str) and text.strip() and isinstance(digest, str)
                                      and _GUIDE_HASH.fullmatch(digest)):
        return None
    shown = "".join(c for c in text if c in "\n\t" or c.isprintable())
    return GuideUnread(shown, digest, _rest(e.details) if e.details.get("truncated") is True else "")


def _rest(details: dict) -> str:
    """How the agent reads the whole of a guide that came cut."""
    at = details.get("guide") if isinstance(details.get("guide"), dict) else {}
    room, page = at.get("room_id"), at.get("page")
    if not (isinstance(room, str) and re.fullmatch(r"![\w.:-]{1,255}", room) and isinstance(page, str) and re.fullmatch(r"[\w.:-]{1,255}", page)):
        return "account.ask_guide.get names its page; read that with room.commons.pages.read"
    return f"room.commons.pages.read, room_id {room}, kind {page}"


class NoSignIn(NotAsked):
    """There is no token to call the server with."""


def client(host: Host) -> agent_actions.Client:
    got = agent_actions.for_environ(dict(os.environ, AG2_DEVICE_ENV=str(host.device_env())))
    if got is None:
        raise NoSignIn("I'm not signed in here", "no relay token to call the server with")
    return got


def _seen(record: dict, e: "Exception | None" = None) -> dict:
    """`record` with how long the server has refused this agent's sign-in (`refused_s`) and when it last did
    (`refused_at`). An answer (no `e`) ends that; another failure says nothing about the sign-in, so the time around
    it does not count (`refused_last`: whether the last try was a refusal)."""
    if e is None:
        return {k: v for k, v in record.items() if k not in _REFUSED}
    if not (isinstance(e, NoSignIn) or getattr(e, "code", "") in agent_actions.SIGN_IN_REFUSED):
        return {**record, "refused_last": False} if "refused_at" in record else record
    now, gap = time.time(), 0.0
    if record.get("refused_last"):
        gap = min(max(now - record["refused_at"], 0.0), REFUSED_GAP_S)
    return {"refused_from": now, **record, "refused_s": record.get("refused_s", 0.0) + gap, "refused_at": now,
            "refused_last": True}


def _plain(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def prompt_for(fields: dict, proposal: str) -> str:
    """The card's words: the agent's recommendation and exact proposal first, then who asked, where and what."""
    who = fields.get("sender_name") or fields.get("sender") or "someone"
    where = "a DM" if fields.get("channel_kind") == "dm" else (fields.get("room_name") or "a room")
    lines = [proposal.strip() or NO_PROPOSAL, "",
             f"Asked by {_plain(who, 100)} in {_plain(where, 100)}: “{_plain(fields.get('snippet') or '', MESSAGE_MAX)}”"]
    return "\n".join(lines)


def _who(call: agent_actions.Client, host: Host) -> dict:
    """This agent and its owner, as S.space has them now."""
    who = call.tool("ag2.whoami", {})
    actor, runtime, via = (who.get(k) if isinstance(who.get(k), dict) else {}
                           for k in ("actor", "runtime", "delegation"))
    if not actor.get("id"):
        raise agent_actions.ActionError("ag2.whoami answered without saying who I am", transient=True)
    want = (host.cfg.get("AGENT_MXID") or "").strip().lower()
    if want and str(actor.get("id") or "").lower() != want:
        raise NotAsked("I'm signed in here as another agent", "the relay token is another agent's")
    owner = str(via.get("delegated_by") or runtime.get("owner_id") or "")
    if not valid_mxid(owner):
        raise NotAsked("I can't tell who my owner is", "ag2.whoami names no owner")
    try:
        task_hold.keep_name(Path(host.cfg.get("RESULT_DIR") or _dirs.result_dir()), str(actor["id"]), actor.get("display_name"))
    except (OSError, ValueError) as e:  # only a nicety for reading mentions: never in the way of the question
        print(f"NOTE hold: this agent's name was not kept ({diagnostics.describe(e)})", file=sys.stderr)
    return {"agent": str(actor.get("id") or ""), "owner": owner}


def _who_first(call: agent_actions.Client, host: Host, sleep) -> dict:
    """`_who` before anything is sent, asked twice: one failed answer must not turn the asker away."""
    try:
        return _who(call, host)
    except agent_actions.ActionError:
        sleep(RETRY_S)
        return _who(call, host)


def _turn(host: Host, tid: str) -> dict:
    """The task and its generation as the server names them now: it takes a question for a live turn only."""
    headers = {}
    try:
        headers = attested_headers((host.task_dir / f"{tid}.txt").read_text(encoding="utf-8", errors="replace")).headers
    except OSError:
        pass
    generation = headers.get("execution_generation") or ""
    return {"task_id": headers.get("task_id") or gateway_instance.broker_tid(tid, host.instance),
            **({"execution_generation": int(generation)} if generation.isascii() and generation.isdigit() else {})}


def _arguments(record: dict) -> dict:
    """What the card is asked with, kept from its first try: the server refuses a repeat whose arguments differ in anything."""
    return record.get("arguments") or {"prompt": record["prompt"], "options": record.get("options") or OPTIONS, "target_members": [record["owner"]],
            **ANSWERED_BY, "expires_in_seconds": EXPIRES_S,
            **{k: record[k] for k in ("guide", "guide_hash") if record.get(k)}}


def _question(call: agent_actions.Client, question_id: str, room: str) -> dict:
    got = call.read("room.question.inspect", {"question_id": question_id}, room)
    question = got.get("question")
    return {**question, "room_id": got.get("room_id")} if isinstance(question, dict) else {}


def _same_card(question: dict, record: dict) -> bool:
    asked = _arguments(record)
    options = [{k: o.get(k) for k in ("id", "label")} for o in question.get("options") or [] if isinstance(o, dict)]
    want = {"room_id": record["room"], "question_id": record["question_id"], "created_by": record["agent"],
            **{k: asked[k] for k in ("prompt", "target_members", *ANSWERED_BY)}}
    return options == asked["options"] and all(question.get(k) == v for k, v in want.items())


DM_INCOMPLETE = "I couldn't look up our direct chat: the answer arrived incomplete"


class _DmHeld(agent_actions.ActionError):
    """The owner's DM is not confirmed as this agent's and this owner's alone, so nothing was sent."""


# The bridge module takes its settings from the process's environment only, so one question at a time asks through it.
_BRIDGE_TURN = threading.RLock()


@contextlib.contextmanager
def _bridge(host: Host):
    """The bridge module, reading the relay as this install's own agent while the block runs; the process's environment
    is then as it was. The module reads its instance once, so OtherInstall in a process that serves another one."""
    with _BRIDGE_TURN, _environment_of(host):
        from . import remote_gateway_bridge as bridge
        if host.cfg.get("GATEWAY_INSTANCE") and bridge.GATEWAY_INSTANCE != host.cfg["GATEWAY_INSTANCE"].strip():
            raise OtherInstall("this process serves another install")
        yield bridge


@contextlib.contextmanager
def _environment_of(host: Host):
    ours = {"AG2_DEVICE_ENV": str(host.device_env()), **{name: host.cfg[key] for key, name in (
        ("STATE_DIR", "AGENT_CONNECT_STATE_DIR"), ("GATEWAY_INSTANCE", "GATEWAY_INSTANCE"), ("AGENT_MXID", "AGENT_MXID"))
        if host.cfg.get(key)}}
    before = {name: os.environ.get(name) for name in ours}
    os.environ.update(ours)
    try:
        yield
    finally:
        for name, value in before.items():
            os.environ.pop(name, None) if value is None else os.environ.update({name: value})


def _find_dm(host: Host, call: agent_actions.Client, agent: str, sleep, tries: int) -> str:
    """The agent's DM with its owner as the server names it now, for when Sparrow has read none. Only where to ask:
    `_dm_hold` still proves, before each send, that exactly the two are in it. NotAsked says whether the server
    named no DM or could not be read, and the log says why."""
    with _bridge(host) as bridge:
        return _look_for_dm(bridge, call, agent, sleep, tries)


def _look_for_dm(bridge, call: agent_actions.Client, agent: str, sleep, tries: int) -> str:
    if bridge._reenroll_identity() != agent:
        raise NotAsked("I'm signed in here as another agent", "the relay token is another agent's")
    reads = (("over the relay", lambda: bridge._registry_row(agent, bridge.OWNER_DM_SEND_CHECK_TIMEOUT_S)),
             ("over MCP", lambda: call.tool("agent.setup.steps", {}).get("result")))
    for left in range(tries - 1, -1, -1):
        room, said, unread, broken = "", [], False, False
        for road, read in reads:
            try:
                got, why = read(), "no answer about this agent"
            except Exception as e:  # noqa: BLE001 - a road that fails leaves the other
                got, why = None, f"not read ({diagnostics.describe(e)})"
                broken |= isinstance(e, (json.JSONDecodeError, ConnectionResetError, http.client.IncompleteRead))
            if isinstance(got, dict) and str(got.get("id") or got.get("agent_mxid") or "").lower() == agent.lower():
                named = got.get("owner_dm_room", agent)  # a row without the field says nothing either
                room = gateway_instance.owner_room_candidate(named, agent)
                why = "found" if room else "names none" if named is None or named == "" else "names no usable room"
                unread, broken = unread or why == "names no usable room", broken or why == "names no usable room"
            else:
                unread = True
            said.append(f"{road}: {why}")
            if room:
                break
        bridge._append_log_file("[remote-gateway-bridge] owner DM: Sparrow had read none; "
                                + diagnostics.scrub("; ".join(said)))
        if room:
            return room
        if not unread:
            raise NotAsked("I have no direct chat with them", "the server names no owner DM: " + "; ".join(said))
        if left:
            sleep(RETRY_S)
    raise NotAsked(DM_INCOMPLETE if broken
                   else "I couldn't look up our direct chat just now", "the owner DM was not read: " + "; ".join(said))


def _dm_hold(host: Host, record: dict, call: agent_actions.Client) -> "str | None":
    """Why nothing may go to the owner's DM now, or None. It may only when the record's owner is the registered
    owner and exactly the two are in the room. The relay is asked first, once: another owner or none, someone else, a
    missing member or an unclear list there is final. Only what it could not read is asked over `call`, which must confirm both."""
    try:
        with _bridge(host) as bridge:
            return _not_confirmed(bridge, host, record, call)
    except OtherInstall as e:
        return str(e)


def _not_confirmed(bridge, host: Host, record: dict, call: agent_actions.Client) -> "str | None":
    two, room = {k: record[k] for k in ("agent", "owner")}, record["room"]
    if bridge._reenroll_identity() != two["agent"]:
        return "the card is another agent's"
    facts = bridge._owner_dm_facts(room, two["agent"], two["owner"])
    if (facts.owner, facts.members) == (bridge.OWNER_SAME, bridge.ROOM_EXACT):
        return None
    over_mcp = "not asked"
    if facts.owner in (bridge.OWNER_SAME, bridge.NOT_READ) and facts.members in (bridge.ROOM_EXACT, bridge.NOT_READ):
        try:
            same = _who(call, host) == two  # before the members, so they are read last
            ids, unclear, _says = bridge._members_shown(call.read("room.members.list", {}, room))
            over_mcp = "confirmed" if same and not unclear and ids == set(two.values()) else \
                f"{unclear or f'{len(ids)} members'}, {'the same' if same else 'another'} agent and owner"
        except (agent_actions.ActionError, NotAsked) as e:
            over_mcp = f"not read ({diagnostics.describe(e)})"
    said = (f"over the relay, owner: {facts.owner}, members: {facts.members}"
            + (f" ({facts.detail})" if facts.detail else "") + f"; over MCP: {over_mcp}")
    # Only to the file: this can run in the hook's step, whose stdout is its answer. No id is in it.
    bridge._append_log_file("[remote-gateway-bridge] owner card: " + diagnostics.scrub(
        f"{said}; {'sent' if over_mcp == 'confirmed' else 'held'}"))
    return None if over_mcp == "confirmed" else f"the owner DM is not confirmed: {said}"


def _to_owner(host: Host, call: agent_actions.Client, record: dict, action: str, arguments: dict, suffix="",
              before=lambda: None) -> dict:
    """One call that writes in the owner's DM, checked right before it. `before` runs when nothing but the call is left."""
    if why := _dm_hold(host, record, call):
        raise _DmHeld(why, transient=True)
    before()
    return call.execute(action, arguments, record["room"], record["operation_id"] + suffix,
                        **({"turn": record["turn"]} if "guide" in arguments else {}))


def _earlier(call: agent_actions.Client, record: dict) -> "str | None":
    """The question an earlier call made under this operation id, only when it is this very card."""
    try:
        op = call.tool("operation.inspect", {"operation_id": record["operation_id"]}).get("operation")
        op = op if isinstance(op, dict) else {}
        found = (op.get("result") or {}).get("question_id")
        mine = found and op.get("action") == "room.question.ask" and op.get("room_id") == record["room"]
        return found if mine and _same_card(_question(call, found, record["room"]),
                                            {**record, "question_id": found}) else None
    except agent_actions.ActionError:
        return None


def _found(record: dict, question_id: str) -> str:
    """The card is known to stand now: its seven days count from here, and what was unclear no longer matters."""
    record.update(sent_at=time.time(), repeated=record.pop("card") == MAY_STAND)
    for note in ("not_before", "unclear_from", "unclear_at"):
        record.pop(note, None)
    return question_id


def _unclear(record: dict) -> dict:
    """`record` after a try that may have left a card: when the first of these was, and when the last."""
    now = time.time()
    return {**record, "card": MAY_STAND, "unclear_from": record.get("unclear_from", now), "unclear_at": now}


def _send(host: Host, call: agent_actions.Client, record: dict, sleep, tries: int, first: bool = False,
          before=lambda: None) -> "str | None":
    """`_post`, and what an owner's asking guide asks for: the owner's own question goes back to the agent with the
    guide (GuideUnread), anybody else's is sent again as one written without it."""
    try:
        return _post(host, call, record, sleep, tries, first, before)
    except _WithoutGuide as e:
        record.update(guide=NOT_SHOWN, guide_hash="")
        record["arguments"] = _arguments({**record, "arguments": None})
        return _post(host, call, record, sleep, tries, first, before, e.guide)


class _WithoutGuide(Exception):
    """The question is somebody else's: it goes out as one written without the owner's guide."""

    def __init__(self, guide: "GuideUnread | None"):
        super().__init__("the owner has a guide")
        self.guide = guide


def _guide_says(record: dict, e: agent_actions.ActionError, met: "GuideUnread | None") -> None:
    """What the two refusals about the owner's guide come to, at whichever try. The server looks an earlier card of this id
    up first, so both prove that none stands. `met`: the guide, when this run has just been given it."""
    if e.code not in (GUIDE_UNREAD, NOT_SHOWN_REFUSED):
        return
    _none_stands(record)
    if record.get("act"):       # written by the listener: no agent words it, and the server has no name for that
        raise NotAsked(NOT_BY_LISTENER, str(e)) from None
    if e.code == GUIDE_UNREAD and not record["own"]:
        if record.get("guide") != NOT_SHOWN:
            raise _WithoutGuide(_guide(e)) from None
        raise NotAsked(NOT_FOR_OTHERS, str(e)) from None        # never the guide itself: it is the owner's own
    if e.code == GUIDE_UNREAD:
        if guide := _guide(e):
            raise guide from None
        return
    why = e.details.get("why")
    if why == "owners_own_ask":     # the server knows who asked. Without the guide at hand, the next hold fetches it
        raise (met or GuideUnread("", "")) from None
    raise NotAsked(ONE_OPEN if why == "one_open_per_task" else NOT_FOR_OTHERS, str(e)) from None


def _none_stands(record: dict) -> None:
    record["card"] = NEVER_SENT
    record.pop("unclear_from", None), record.pop("unclear_at", None)


def _post(host: Host, call: agent_actions.Client, record: dict, sleep, tries: int, first: bool = False,
          before=lambda: None, met: "GuideUnread | None" = None) -> "str | None":
    """The card's question id; None when a card may stand under this id that is not known to be this one.
    After any failure the same call is made again: under its operation id the server answers with the card that
    stands and posts no second one. It looks that card up before it counts places, so the limit says that none stands
    (assumed: the server keeps an operation id for the fourteen days an item may be tried; it deletes none today). A flat
    refusal comes before the lookup and says so only when no try was unclear. `first`: nobody waits for it yet."""
    for left in range(tries - 1, -1, -1):
        try:
            got = _to_owner(host, call, record, "room.question.ask", _arguments(record), before=before)
            if isinstance(got.get("question_id"), str) and got["question_id"]:
                return _found(record, got["question_id"])
            raise agent_actions.ActionError("room.question.ask named no question", transient=True)
        except agent_actions.ActionError as e:
            _guide_says(record, e, met)
            if record.get("guide") and e.code == "INVALID_INPUT" and record["card"] != MAY_STAND:
                raise NotAsked(NOT_FOR_OTHERS, str(e)) from None
            if e.code == NO_PLACE:
                _none_stands(record)
                record.update(card=NO_ROOM, not_before=_next_place(e))
                raise
            if e.code == SAME_OPEN:
                record["card"] = NEVER_SENT
                raise
            if refused := REFUSED.get(e.code) or REFUSED.get(e.kind):
                _refuse(record, *refused, e)
                if refused[1] and not left:
                    raise
                if refused[1]:
                    sleep(RETRY_S)
                    continue
                return None  # an earlier try may have landed, and this says nothing about it
            if e.transient and not isinstance(e, _DmHeld) and e.sent:
                record.update(_unclear(record))
            taken = e.code in ("CONFLICT", "conflict", "http_409")  # by other words, or by this send still under way
            if taken and (found := _earlier(call, record)):
                return _found(record, found)
            record.update(_seen(record, e))
            if not left:
                if isinstance(e, _DmHeld) and first and record["card"] == NEVER_SENT:
                    raise NotAsked("I can't confirm that our direct chat is private", str(e)) from None
                if taken or (record["card"] == MAY_STAND and not e.transient):
                    return None  # an earlier try may have landed, so a refusal now proves nothing about it
                raise
        sleep(RETRY_S)
    raise AssertionError("unreachable")  # pragma: no cover


def _refuse(record: dict, none_stands: bool, again: bool, why: str, e: agent_actions.ActionError) -> None:
    """Keep what a refusal says of the card. NotAsked when the question is over with it."""
    if none_stands:
        _none_stands(record)
    if again:
        record["why"] = why
    elif record["card"] != MAY_STAND:
        raise NotAsked(why, str(e)) from None


def ensure(host: Host, tid: str, fields: dict, dm: str, proposal: str = "", sleep=time.sleep, about=None) -> dict:
    """The item's card record, sending the card when none stands. NotAsked when no card could be sent. `about`: given
    this agent and its owner, what the record of a card that owner_request writes holds."""
    with task_hold.ask_lock(host.result_dir, tid):
        return _ensure(host, tid, fields, dm, proposal, sleep, about=about)


def _ensure(host: Host, tid: str, fields: dict, dm: str, proposal: str, sleep, tries: int = 0, about=None) -> dict:
    record, met = task_hold.read_ask(host.result_dir, tid), task_hold.guide_met(host.result_dir, tid)
    if record is not None and record["state"] not in UNCONFIRMED:
        return record
    known = read_only(host, tid)
    if known is None:  # not "not asked": that would close an item that may be addressed to the agent
        raise agent_actions.ActionError("the message's task file cannot be read", code="TASK_UNREADABLE", transient=True)
    if known:
        task_hold.drop_ask(host.result_dir, tid)
        raise NotAsked("the message was only sent to me to read", watched_tasks.REFUSED)
    first = record is None
    try:
        call = client(host)
    except NoSignIn as e:
        if record is None:
            raise
        task_hold.write_ask(host.result_dir, tid, _seen(record, e))  # an earlier card may stand: no "not asked"
        raise agent_actions.ActionError(str(e), code=agent_actions.NO_SIGN_IN, transient=True) from None
    if record is not None and record.get("card") == NO_ROOM and (_waits(record) or _waits_ahead(host, tid, record["at"])):
        raise agent_actions.ActionError("it isn't this question's turn yet", code=NO_PLACE, transient=True)
    try:
        if record is None:
            two = _who_first(call, host, sleep)
            dm = dm or _find_dm(host, call, two["agent"], sleep, tries or TRIES)
            record = {"state": "sending", "operation_id": f"hold-{tid}", "room": dm, **two, "at": time.time(), "card": NEVER_SENT,
                      **({"prompt": NOT_WRITTEN, **about(two)} if about else
                         {"prompt": prompt_for(fields, proposal), "guide_hash": met or ""})}
            if not about:
                record["arguments"] = _arguments(record)
            if ahead := _waits_ahead(host, tid):
                record.update(card=NO_ROOM, not_before=ahead)
                raise agent_actions.ActionError("an older question waits for a place", code=NO_PLACE, transient=True)
        record.setdefault("card", MAY_STAND)
        if not record.get("act"):
            # "Not shown" would no longer be true of an agent that met the guide, nor of one the server knows the owner asked.
            sender = (fields or host.fields(tid) or {}).get("sender") or ""
            record.update(own=met is not None or sender.lower() == record["owner"].lower(), turn=_turn(host, tid))
        elif record["card"] != MAY_STAND:
            from . import owner_request  # it imports this module
            record = owner_request.renewed(call, host, tid, record)
        task_hold.write_ask(host.result_dir, tid, record)
        # Written right before each call as one that may stand: this process may stop before it hears the answer.
        question_id = _send(host, call, record, sleep, tries or TRIES, first,
                            lambda: task_hold.write_ask(host.result_dir, tid, _unclear(record)))
    except GuideUnread as e:
        # The agent words it anew: the item is its again. The hash is kept by `guide_shown`, once it saw the text.
        task_hold.drop_ask(host.result_dir, tid)
        task_hold.meet_guide(host.result_dir, tid)
        task_hold.release(host.result_dir, tid)
        if (notice := task_hold.notice_record(host.result_dir, tid)) and notice["gen"] is not None:
            task_hold.disarm_notice(host.result_dir, tid, notice["token"])  # the next hold says anew how it stands
        raise
    except NotAsked:
        task_hold.drop_ask(host.result_dir, tid)
        raise
    except agent_actions.ActionError as e:
        if e.code == SAME_OPEN:
            task_hold.drop_ask(host.result_dir, tid)
            if first_one := _asks_the_same(host, tid, record, e.details):
                raise AlreadyAsked(first_one) from None
            raise NotAsked("the same question is already with them", str(e)) from None
        if e.transient:  # whether it was sent is unknown: a repeat asks the same
            if record is not None:
                task_hold.write_ask(host.result_dir, tid, record)
            raise
        task_hold.drop_ask(host.result_dir, tid)
        raise NotAsked("the question wasn't accepted", str(e)) from None
    if question_id:
        task_hold.end_refused_stretch(host.result_dir)
    record = {**(_seen(record) if question_id else record), "state": "open" if question_id else "unknown",
              "question_id": question_id or ""}
    task_hold.write_ask(host.result_dir, tid, record)
    return record if question_id or record.get("told") else _tell_owner(host, call, tid, record)


def guide_shown(host: Host, tid: str, guide: GuideUnread) -> None:
    """The agent has the guide's text before it: its next question about this task carries the hash."""
    task_hold.meet_guide(host.result_dir, tid, guide.digest)


def _shown(record: dict) -> list:
    """What makes two cards equal to the server, whatever else is sent beside it."""
    return [_arguments(record)[k] for k in ("prompt", "options", "target_members")]


def _asks_the_same(host: Host, tid: str, record: dict, said: dict) -> str:
    """The earlier task of the same person that waits for the card the server means, "" when none does: only that one's
    answer will tell them how it went. A card whose answer got lost is known by its words, since we have no id of it."""
    named, sender = (said.get("same_question_id"), said.get("operation_id")), (host.fields(tid) or {}).get("sender")
    for other, r in task_hold.asks(host.result_dir).items():
        if other != tid and r["state"] in ("open", *UNCONFIRMED) and not host.settled(other) and (
                r["question_id"] in named if r.get("question_id") else r["operation_id"] in named or (
                    may_stand(r) and r["room"] == record["room"] and _shown(r) == _shown(record))
        ) and sender and (host.fields(other) or {}).get("sender") == sender:
            return other
    return ""


def _waits(record: dict) -> bool:
    """Whether the server said to come back later. A longer wait than it can say means that the clock was set back."""
    return 0 < record.get("not_before", 0) - time.time() <= NO_PLACE_WAIT_S


def _waits_ahead(host: Host, tid: str, at: float = float("inf")) -> float:
    """When the oldest question from before `at` that waits for a place is asked again, 0.0 when none waits: a younger
    one goes behind it."""
    now = time.time()
    return min((r["not_before"] for t, r in task_hold.asks(host.result_dir).items() if t != tid and r["state"] == "sending"
                and r.get("card") == NO_ROOM and r.get("not_before") and r["at"] < at and now - r["at"] < EXPIRES_S
                and (host.task_dir / f"{t}.txt").exists() and not host.settled(t)), default=0.0)


def _still_no_room(host: Host, tid: str) -> bool:
    """Whether the try just made was refused for want of room. One that failed otherwise leaves the queue's head."""
    with task_hold.ask_lock(host.result_dir, tid):
        record = task_hold.read_ask(host.result_dir, tid) or {}
        if record.get("card") != NO_ROOM:
            return False
        if _waits(record):
            return True
        record.pop("not_before", None)
        task_hold.write_ask(host.result_dir, tid, record)
        return False


def _next_place(e: agent_actions.ActionError) -> float:
    """When to ask again after a refusal for no place: when the server says, or as late as that may be."""
    latest = time.time() + NO_PLACE_WAIT_S
    try:
        said = datetime.fromisoformat(str(e.details.get("next_place_at")).replace("Z", "+00:00"))
        said = said.replace(tzinfo=said.tzinfo or timezone.utc).timestamp()
        return min(said, latest) if said > time.time() else latest
    except (ValueError, OverflowError):
        return latest


def _tell_owner(host: Host, call: agent_actions.Client, tid: str, record: dict) -> dict:
    """Say in the owner's DM, once, that a card there is not one this can act on. A failure is left to `sweep`."""
    body = (f"There may be a question card from me for this request, and I can't confirm that it asks exactly "
            f"this. I won't act on it. If you want me to do this, tell me here:\n\n{record['prompt']}")
    try:
        _to_owner(host, call, record, "room.message.send", {"body": body}, "-unmatched")
    except agent_actions.ActionError as e:
        print(f"NOTE hold: your owner was not told about {tid} yet ({e})", file=sys.stderr)
        return record
    record = {**record, "told": True}
    task_hold.write_ask(host.result_dir, tid, record)
    return record


def verdict(question: dict, record: dict) -> str:
    """pending, approved, declined, expired or cancelled, as the owner's own standing answer on this card
    says; changed when the question read is not the card that was sent."""
    if not _same_card(question, record):
        return "changed"
    status = question.get("status")
    for answer in (question.get("accepted_answers") or []) if status == "answered" else []:
        if isinstance(answer, dict) and answer.get("respondent") == record["owner"]:
            chosen = {"approve": "approved", "decline": "declined"}.get(answer.get("option_id"))
            if chosen:
                return chosen
    return status if status in ("expired", "cancelled") else "pending"


def check(host: Host, tid: str, wait_s: float = 0.0) -> dict:
    """`_check` on the record as it stands under its lock, noting the try first so a card that cannot be read
    goes behind the others."""
    with task_hold.ask_lock(host.result_dir, tid, wait_s):
        return _read_again(host, tid)


def _read_again(host: Host, tid: str) -> dict:
    record = task_hold.read_ask(host.result_dir, tid)
    if record is None or record["state"] not in ("open", "approved"):
        return record or {"state": "none"}
    record = {**record, "read_at": time.time()}
    task_hold.write_ask(host.result_dir, tid, record)
    try:
        return _check(host, tid, record)
    except (agent_actions.ActionError, NotAsked) as e:
        task_hold.write_ask(host.result_dir, tid, _seen(record, e))
        raise


def read_repeated(host: Host, tid: str) -> None:
    """Read a card that a repeat found: the owner may have answered it before, and the repeat never says so. One
    that cannot be read stays open for the next run."""
    record = task_hold.read_ask(host.result_dir, tid) or {}
    if not (record.get("repeated") and record["state"] == "open"):
        return
    try:
        check(host, tid)
    except (agent_actions.ActionError, NotAsked, OSError, ValueError) as e:
        print(f"NOTE hold: the card of {tid} could not be read yet ({diagnostics.describe(e)})", file=sys.stderr)


def use(host: Host, tid: str) -> dict:
    """Read the card once more and spend its approval, in one hold of its lock: `state` is "used", with `spent`
    True for the one caller that may act. Any other state gives no go, nor does a task that got its answer meanwhile."""
    with task_hold.ask_lock(host.result_dir, tid):
        if host.settled(tid):
            return {"state": "answered already"}
        if (task_hold.read_ask(host.result_dir, tid) or {}).get("act"):
            return {"state": "for the listener itself to do"}     # owner_act spends that yes
        record = _read_again(host, tid)
        if record["state"] != "approved" or run_out(record):
            return {**record, "state": "run out"} if run_out(record) else record
        record = {**record, "state": "used", "used_at": time.time()}
        task_hold.write_ask(host.result_dir, tid, record)
    return {**record, "spent": True}


def _check(host: Host, tid: str, record: dict) -> dict:
    """Read the item's question once and act on it; the record as it then stands."""
    try:
        call = client(host)
        now = verdict(_question(call, record["question_id"], record["room"]), record)
        task_hold.end_refused_stretch(host.result_dir)
        if "refused_at" in record:
            record = _seen(record)
            task_hold.write_ask(host.result_dir, tid, record)
    except (agent_actions.ActionError, NotAsked):
        if record["state"] != "open" or time.time() - record.get("sent_at", record["at"]) < EXPIRES_S + EXPIRES_GRACE_S:
            raise
        now = "expired"  # never readable, and past its own end: nobody waits on it for good
    if now == "approved" and (two := _who(call, host)) != {k: record[k] for k in ("agent", "owner")}:
        if two["agent"] != record["agent"]:
            raise NotAsked("I'm signed in here as another agent", "the relay token is another agent's")
        now = "changed"  # a yes counts only while the one who gave it owns this agent
    if now == "pending" and record["state"] == "approved":
        now = "cancelled"  # the yes was taken back
    if now == "pending":
        return record
    if now != record["state"]:      # a yes read again is as old as it was
        record = {**record, "state": now, "answered_at": time.time()}
    if now == "approved":
        task_hold.write_ask(host.result_dir, tid, record)  # before the release: an open item always says why
        if not record.get("act"):       # no turn runs on that yes: owner_act does what was approved
            task_hold.release(host.result_dir, tid)
        return record
    return _end(host, tid, record)


def answer_once(host: Host, tid: str, body: str) -> None:
    if not host.settled(tid):
        host.answer(tid, body)


def _end(host: Host, tid: str, record: dict) -> dict:
    """Tell the asker how it ended and close the item."""
    sender = (host.fields(tid) or {}).get("sender") or ""
    line = ENDED[record["state"]]
    if record["state"] == "expired" and record.get("card") == MAY_STAND:
        line = NEVER_CONFIRMED
    elif record["state"] == "expired" and record.get("card") in (NEVER_SENT, NO_ROOM):
        why = record.get("why") if record["card"] == NEVER_SENT else ""
        line = NEVER_ASKED.replace(", so I", f": {why}. So I") if why else NEVER_ASKED
    answer_once(host, tid, (f"{sender} " if valid_mxid(sender) else "") + line + "\n")
    task_hold.write_ask(host.result_dir, tid, record)
    return record


def run_out(record: dict) -> bool:
    """Whether the owner's yes is too old to act on: it was for the time it was given in."""
    return record["state"] == "approved" and time.time() - record.get("answered_at", record["at"]) >= EXPIRES_S


def may_stand(record: dict) -> bool:
    """Whether an unconfirmed send may have left a card with the owner."""
    return record["state"] in UNCONFIRMED and record.get("card", MAY_STAND) == MAY_STAND


def not_asked_line(sender: str, e: NotAsked) -> str:
    return ((f"{sender} " if valid_mxid(sender) else "")
            + (f"{e.line}\n" if e.line else f"This needs my owner's OK, and I couldn't ask them: {e.why}. Please ask them directly.\n"))


def _tell_not_asked(host: Host, tid: str, e: NotAsked) -> None:
    """Close the item of a card that a later try found can't be sent. Nobody hears of a message that was only read, and
    one the guide refused is the agent's again."""
    if isinstance(e, GuideUnread) or only_read(host, tid):
        return
    sender = (host.fields(tid) or {}).get("sender") or ""
    answer_once(host, tid, not_asked_line(sender, e))


def answered_question(task_file: Path) -> str:
    """The question id an open task claims to answer. A claim only: it says which card to read."""
    try:
        text = task_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = _QUESTION_ID.search(text) if _ANSWER_BLOCK in text else None
    return found.group(1) if found else ""


def unclear_open(host: Host, asks: dict) -> list:
    """The unanswered tasks whose card may stand unknown to us."""
    return [t for t, r in asks.items() if may_stand(r) and not host.settled(t)]


def replay(host: Host, asks: dict) -> None:
    """Ask the server once, by its own operation id, which question an unconfirmed send made. Only that names it:
    another card may say the same. A failed try is not made again within RETRY_AFTER_S, so it can't stall the hook."""
    tid = min((asks[t].get("replayed_at", 0), t) for t in unclear_open(host, asks))[1]
    if time.time() - asks[tid].get("replayed_at", 0) < RETRY_AFTER_S:
        return
    with task_hold.ask_lock(host.result_dir, tid, 0.0):
        record = task_hold.read_ask(host.result_dir, tid)
        if record is not None and may_stand(record):
            task_hold.write_ask(host.result_dir, tid, {**record, "replayed_at": time.time()})
            try:
                asks[tid] = _ensure(host, tid, {}, "", "", time.sleep, tries=1)
            except NotAsked as e:
                _tell_not_asked(host, tid, e)
                raise


def _lapsed(record: dict) -> bool:
    """Whether an unconfirmed card's seven days are over: from the last unclear try when one may stand."""
    since = record.get("unclear_at", record["at"]) if may_stand(record) else record["at"]
    return time.time() - since >= EXPIRES_S


def _tried_enough(record: dict) -> bool:
    """After seven unclear days no new try is made, so that the last one's card can run out."""
    return may_stand(record) and time.time() - record.get("unclear_from", record["at"]) >= EXPIRES_S


def _retry(host: Host, tid: str) -> None:
    """Make an unconfirmed send again, or end the item once its card would have lapsed. An item whose worker
    stopped before the room heard anything is held here, which says it; a held one gets no second line."""
    record = task_hold.read_ask(host.result_dir, tid) or {}
    if record.get("state") in UNCONFIRMED and _lapsed(record):
        with task_hold.ask_lock(host.result_dir, tid):
            _end(host, tid, {"card": MAY_STAND, **record, "state": "expired"})
    elif record.get("state") in UNCONFIRMED and _tried_enough(record):
        return
    elif task_hold.read(host.result_dir, tid) is None:
        host.hold_again(tid)
    else:
        try:
            ensure(host, tid, {}, "")
        except NotAsked as e:
            _tell_not_asked(host, tid, e)
            raise


def sweep(host: Host, clock=time.monotonic) -> int:
    """Read the open cards, the longest unread first, so one that lapsed or whose answer never arrived still
    ends. One that cannot be read is skipped, never waited for. A send not confirmed is first made again under
    its own operation id, the oldest first: after the server said "no room" no younger one is tried for a place, while one
    that can't be tried for another reason holds nobody back."""
    task_hold.settle_clock(host.result_dir)
    no_room = False
    done, until = 0, clock() + SWEEP_BUDGET_S
    waiting = sorted((r.get("read_at", 0), r["at"], tid, r["state"]) for tid, r in task_hold.asks(host.result_dir).items()
                     if (r["state"] == "open" or run_out(r) or r["state"] in UNCONFIRMED
                         and time.time() - r["at"] > RETRY_AFTER_S) and (host.task_dir / f"{tid}.txt").exists())
    for _read_at, _at, tid, before in waiting:
        if clock() >= until:
            break
        try:
            if before == "approved":
                with task_hold.ask_lock(host.result_dir, tid):
                    if run_out(record := task_hold.read_ask(host.result_dir, tid) or {"state": "none"}):
                        _end(host, tid, {**record, "state": "unused"})
                        done += 1
                continue
            if before in UNCONFIRMED and host.settled(tid):
                continue        # answered meanwhile: its owner is not asked any more
            if before in UNCONFIRMED:
                record = task_hold.read_ask(host.result_dir, tid) or {}
                if record.get("card") == NO_ROOM:
                    no_room = no_room or _waits(record)
                    if no_room and task_hold.read(host.result_dir, tid) is not None:
                        continue        # one whose room heard nothing yet is held below, unasked
                try:
                    _retry(host, tid)
                finally:
                    no_room = no_room or _still_no_room(host, tid)
            done += check(host, tid)["state"] != before
        except (agent_actions.ActionError, NotAsked, OSError, ValueError) as e:
            print(f"NOTE hold: the card of {tid} could not be read ({diagnostics.describe(e)})", file=sys.stderr)
    _tell_refused(host)
    return done


def _refused_long(record: dict) -> bool:
    return (record.get("refused_s", 0.0) >= REFUSED_TOLD_S and record.get("refused_last") is True
            and 0 <= time.time() - record["refused_at"] <= REFUSED_FRESH_S)


def _tell_refused(host: Host) -> None:
    """Once the sign-in was refused for REFUSED_TOLD_S, and just now again: one still-open line to each asker, and one line to the owner
    for all of it. The items stay open, since a card may stand and its answer counts once the sign-in works."""
    late = {tid: r for tid, r in task_hold.asks(host.result_dir).items()
            if (r["state"] == "open" or r["state"] in UNCONFIRMED) and (host.task_dir / f"{tid}.txt").exists()
            and not host.settled(tid) and _refused_long(r) and not only_read(host, tid)}
    # A listener that is not connected can't send the line; the health check already says why.
    up = late and host.connected()
    if up and not any(r.get("owner_told") for r in late.values()):
        since = int(task_hold.refused_stretch(host.result_dir) * 1000)
        host.say_once(proactive_routing.proactive_filename(f"sign-in-refused-{since}"), OWNER_REFUSED + "\n")
    for tid in late:
        with task_hold.ask_lock(host.result_dir, tid):
            record = task_hold.read_ask(host.result_dir, tid)
            if record is None or not _refused_long(record):
                continue
            if not record.get("asker_told"):
                host.tell_still_open(tid, record)
            task_hold.write_ask(host.result_dir, tid, {**record, "asker_told": True, **({"owner_told": True} if up else {})})
