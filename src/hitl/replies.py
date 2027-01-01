"""Inbound half of the client action wire.

An owner's card click arrives on the bridge's event channel as a room message
whose content carries `space.ag2.hitl.action` = {hitl_id, expected_revision,
action_id, guard}. This handler runs it through the Manager's two-layer stale
gate and, when the chosen action is a TUI keystroke, hands the request to the
runtime driver through <workspace>/state/hitl/actions/<hitl_id>.json — the
desktop watchdog re-validates the guard against the live screen before it
types anything. A recovery action (hitl.recovery: retry, switch model, restart)
goes to <workspace>/state/recovery/actions/<hitl_id>.json for the host monitor
instead. Words the owner typed with a tap on a session's card are owed to an agent as his message
(`last_words`): the button is the monitor's, and it never reads them. So an approving tap with words is
held back: nothing is pressed, the card stays open and says so, and the words go to the agent.
EventConsumer handler contract (claims / offer / last_path),
chain-compatible with the bridge's HandlerChain: it claims only what it
recognises, only the configured owner resolves, and a rejected reply changes
nothing. No owner configured => inert, fail-closed.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    from ..local_task_protocol import reply_action_text   # the vendored package layout
except ImportError:
    from local_task_protocol import reply_action_text     # the repo's src/ on sys.path

from . import held as held_taps, recovery
from .manager import HitlManager
from .schema import Action, ActionReply, HumanRequirement, MalformedActionError, StaleRequirementError, STATUS_IN_PROGRESS, STATUS_RESOLVED

REPLY_FIELD = "space.ag2.hitl.action"
EVENT_TYPE = "message.created"
# The one action kind the runtime driver executes; every other kind is
# finished by the requirement's own producer (hook, client, probe).
TUI_ACTION_KIND = "tui_select"
# On a card, {event id: accepted revision} of the taps whose words were taken: a redelivered one is not applied again.
WORDS_FROM = "words_from"
WORDS_KEPT = 8


def actions_dir(workspace: Optional[Path] = None) -> Path:
    if workspace is None:
        from workspace_default import resolve_workspace
        workspace = resolve_workspace()
    return Path(workspace) / "state" / "hitl" / "actions"


def parse_reply(event: Dict[str, Any]) -> Optional[ActionReply]:
    content = event.get("content") or {}
    payload = content.get(REPLY_FIELD)
    if not isinstance(payload, dict):
        return None
    try:
        return ActionReply.from_wire(payload)
    except MalformedActionError:
        return None


def is_room_question_reply(event: Dict[str, Any]) -> bool:
    """True when the action belongs to backend-owned room-question HITL.

    Room questions deliberately reuse ``space.ag2.hitl`` presentation, but
    their answers are accepted by the backend.  They must never enter this
    local owner/runtime authority merely because their Matrix content reached
    the agent event or task relay.
    """
    content = event.get("content") or {}
    payload = content.get(REPLY_FIELD)
    return isinstance(payload, dict) and (
        payload.get("scope") == "room" or "question_id" in payload
    )


def parts_with(req: HumanRequirement, action_id: str, answer: Any) -> List[str]:
    """The words in a tap's answer (a string, or an object's `text` and `note`), each once: the
    button's own id or label is not words."""
    said = (answer.get("text"), answer.get("note")) if isinstance(answer, dict) else (answer,)
    pressed = {t.casefold() for a in req.actions if a.id == action_id for t in (a.id, a.label)}
    words = (s.strip() for s in said if isinstance(s, str))
    return list(dict.fromkeys(w for w in words if w.casefold() not in pressed and w))


def words_with(req: HumanRequirement, action_id: str, answer: Any) -> str:
    return "\n".join(parts_with(req, action_id, answer))


def typed_words(req: HumanRequirement, reply: ActionReply) -> str:
    """What the owner typed with a tap, else ""."""
    return words_with(req, reply.action_id, reply.answer)


def _as_text(reply: ActionReply) -> ActionReply:
    """The reply with an answer that is not text (a list, an object) written out, so that a Yes waits for
    it too. An object of `text` and `note` strings is read as it is. An empty one says nothing."""
    plain = isinstance(reply.answer, dict) and set(reply.answer) <= {"text", "note"} and all(
        v is None or isinstance(v, str) for v in reply.answer.values())
    if plain or reply.answer is None or isinstance(reply.answer, str) or reply.answer == []:
        return reply
    return dataclasses.replace(reply, answer=json.dumps(reply.answer, ensure_ascii=False, default=str))


def owed_words(req: Optional[HumanRequirement], reply: ActionReply) -> str:
    """What the owner typed with a tap when nothing else reads it, else "". A card about a session is
    finished by that session's monitor, which reads the button only; a `turn_on_action` card or a
    hook's own card has a reader of its own."""
    if req is None or not (req.subject or {}).get("session") or req.turn_on_action:
        return ""
    return typed_words(req, reply)


def words_message(req: HumanRequirement, action_id: str, words: str, applied: bool, code: str = "",
                  earlier: tuple = ()) -> str:
    """The owner's words as the message an agent reads, naming the card, the button and the session it is about."""
    subject = req.subject or {}
    seat = subject.get("seat") or (subject.get("worker_id") and (req.device or {}).get("name"))
    label = next((a.label for a in req.actions if a.id == action_id), "")
    button = f'the "{label}" button' if label else "a button"
    taken = next((a.label for a in req.actions if a.id == req.chosen_action), "")
    n = len(earlier) + 1
    said = words if n == 1 else f"{n} sets of words from the owner, typed one after the other on one card. " + " ".join(
        f"{i} of {n}: “{w}”" for i, w in enumerate((*earlier, words), 1))
    which = f"set {n} of {n}, the last," if n > 1 else "this"
    whole = f"all {n} sets" if n > 1 else "all of the words"
    ran = ("Because of these words that button was not pressed: nothing went ahead, and the owner decides, not you. "
           f"Check what {whole} ask. Then put what you found on the card, in plain sentences, with "
           f"`python3 scripts/card-finding.py {req.id} <code>` and the sentences on stdin, and answer here in one line. "
           "The code comes after the closing bracket below; if you can't see one, the message was cut off: read the "
           f"rest first. The finding must cover {whole}. If it doesn't fit in {held_taps.FINDING_MAX} characters, put the "
           "main point on the card and the rest here. If you can't cover them, put no finding on the card and ask the "
           "owner here to say it again more briefly. If the command fails, say here what you found." if code else
           "That button's own action is handled apart, and the card shows its result; do not repeat it." if applied else
           f'The owner had already chosen "{taken}" on it, so these words came too late and that '
           "button did nothing." if taken and subject.get("session") else
           "The card had changed by then, so that button did nothing." if subject.get("session") else
           "The card had already been answered, closed or changed, so this tap did nothing more.")
    about = f" about {seat or 'the core'}, tmux session {subject['session']}" if subject.get("session") else ""
    return (f'{said} [The owner typed {which} with {button} on the card "{req.title}" ({req.id}){about}. {ran} '
            "Act on the words above as the owner's message, and answer them.]"
            + (f" Code for the finding: {code}" if code else ""))


def write_driver_action(workspace: Path, req: HumanRequirement, action: Action) -> Path:
    """Atomically drop the driver's action file; the driver replaces it with a receipt."""
    d = actions_dir(workspace)
    d.mkdir(parents=True, exist_ok=True)
    device = req.device or {}
    body = {
        "session": str(device.get("id") or ""),
        "socket": str(device.get("socket") or ""),
        "guard": req.guard,
        "action_id": action.id,
        "hitl_id": req.id,
    }
    fd, tmp = tempfile.mkstemp(prefix=".action-", suffix=".tmp", dir=d)
    with os.fdopen(fd, "w") as f:
        json.dump(body, f)
        f.flush()
        os.fsync(f.fileno())
    final = d / f"{req.id}.json"
    os.replace(tmp, final)
    return final


def asker_of(req: HumanRequirement) -> str:
    """The session that sent the card, when its producer recorded one."""
    asker = (req.subject or {}).get("asker")
    return asker if isinstance(asker, str) else ""


class HitlReplyHandler:
    """Turns the owner's card clicks into Manager actions. Claims ONLY events
    carrying the reply field; unrelated room traffic flows on untouched."""

    def __init__(self, manager: HitlManager, owner_mxid: Optional[str],
                 workspace: Optional[Path] = None, log=print,
                 authorize: Optional[Callable[[Dict[str, Any]], str]] = None):
        self._manager = manager
        self._owner = owner_mxid
        self._workspace = Path(workspace) if workspace is not None else None
        self._log = log
        self._authorize = authorize
        self.last_path = None  # handler-contract compat (never promotes tasks)
        # What the most recent offer() did: applied | rejected | ignored (+ reason).
        self.last_outcome = None
        self.last_reason = ""
        # Form task_to_event() last recognised: "click" (hitl_action) or
        # "fallback" (typed label) — a non-owner's fallback is a MESSAGE.
        self.last_branch = None
        # True after an applied click whose requirement asks for an agent turn
        # (turn_on_action): the caller keeps the click on the task path.
        self.last_turn = False
        # The session that sent the card, when its producer recorded one (`subject.asker`):
        # whom that turn is for.
        self.last_asker = ""
        # What the owner typed with that click, for `turn_text`.
        self.last_typed = []
        # The message owed to an agent for words typed with a tap (owed_words); the caller keeps
        # the tap on the task path with it, whether or not the button still applied.
        self.last_words = ""

    def claims(self, event: Dict[str, Any]) -> bool:
        content = event.get("content") or {}
        return (
            event.get("type") == EVENT_TYPE
            and isinstance(content.get(REPLY_FIELD), dict)
            and not is_room_question_reply(event)
        )

    def offer(self, event: Dict[str, Any]) -> List[str]:
        eid = str(event.get("event_id") or "")
        claimed = [eid] if eid else []
        if not self.claims(event):
            return claimed
        actor = str(event.get("actor_id") or "")
        self.last_outcome = "ignored"
        self.last_reason = ""
        self.last_turn = False
        self.last_asker = ""
        self.last_typed = []
        self.last_words = ""
        # AUTHORIZATION — the whole point: only the owner resolves.
        if not self._owner or actor != self._owner:
            self._log(f"hitl: action reply from non-owner {actor or '?'} ignored")
            self._audit_not_owner(event, actor)
            return claimed
        reply = parse_reply(event)
        if reply is None:
            self._log("hitl: malformed action reply ignored")
            self.last_outcome = "rejected"
            self.last_reason = "malformed action payload"
            return claimed
        reply = dataclasses.replace(
            reply, room=str(event.get("room_id") or ""), sender=actor, event_id=eid)
        reason = self._authorize(event) if self._authorize is not None else ""
        if reason:
            self.last_outcome = "refused"
            self.last_reason = str(reason)
            self._log(f"hitl: {reply.hitl_id} refused for {actor} — {reason}")
            return claimed
        posted = self._recovery_room(reply.hitl_id)
        if posted is not None and posted != reply.room:
            self.last_outcome = "rejected"
            self.last_reason = "a recovery card is answered only in the room it was posted in"
            self._log(f"hitl: {reply.hitl_id} recovery tap from another room rejected")
            return claimed
        card = self._manager.get(reply.hitl_id)
        shown = self._shown_in(card)
        if shown and reply.room and shown != reply.room:
            # A press that names no room (an older relay) is judged as before: nothing says elsewhere.
            self.last_outcome = "rejected"
            self.last_reason = "the card belongs to another room"
            self._log(f"hitl: {reply.hitl_id} answered from another room than the card's; rejected")
            return claimed
        words = owed_words(card, reply)
        pressed = next((a for a in card.actions if a.id == reply.action_id), None) if card is not None else None
        # A driver's action file carries the button only, so its card holds back whether or not it names a session.
        said = _as_text(reply)
        waits = owed_words(card, said) or (typed_words(card, said) if pressed is not None and pressed.kind == TUI_ACTION_KIND else "")
        if waits and pressed is not None and held_taps.approves(card, pressed):
            if self._hold(card, reply, waits):
                return claimed
        elif pressed is not None and held_taps.approves(card, pressed) and held_taps.checking(card):
            self.last_outcome = "rejected"
            self.last_reason = held_taps.still_checking(card)
            self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} refused, its words are still being checked")
            return claimed
        elif event.get("_unseen") and pressed is not None and held_taps.approves(card, pressed):
            self.last_outcome = "rejected"
            self.last_reason = held_taps.look_again(card, pressed)
            self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} typed before the card showed its newest text; refused")
            return claimed
        elif words and eid and eid in (card.subject.get(WORDS_FROM) or {}):
            self.last_outcome = "applied"
            self.last_words = words_message(card, reply.action_id, words, applied=True)
            self._resume_hand_off(card, dataclasses.replace(reply, expected_revision=card.subject[WORDS_FROM][eid]),
                                  actor, event)
            self._log(f"hitl: {reply.hitl_id} redelivered; its words are still owed")
            return claimed

        def keep_words(req: HumanRequirement) -> None:
            taken = {**(req.subject.get(WORDS_FROM) or {}), eid: req.accepted_revision}
            req.subject = {**req.subject, WORDS_FROM: dict(list(taken.items())[-WORDS_KEPT:])}
        try:
            action = self._manager.apply_action(reply, **({"patch": keep_words} if words and eid else {}))
        except (StaleRequirementError, MalformedActionError) as e:
            redo = self._same_click_redelivered(reply)
            card = self._manager.get(reply.hitl_id) or card     # another tap may have been taken meanwhile
            typed = typed_words(card, reply) if card is not None else ""
            if typed and self._taken_words(card, eid) == typed.strip():
                words = typed = ""              # the words of the tap that was taken: the agent has them already
            if (redo is None and not words and card is not None and not typed
                    and card.chosen_action == reply.action_id
                    and card.status in (STATUS_IN_PROGRESS, STATUS_RESOLVED)
                    and reply.expected_revision == card.accepted_revision and reply.guard == card.guard
                    and card.room in ("", reply.room)):
                # The same button, delivered again or pressed again after the agent acted: it did
                # apply once, so the owner is not told it did not.
                self.last_outcome = "duplicate"
                self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} again; already applied, nothing said")
                return claimed
            if (redo is None and not words and card is not None and card.chosen_action
                    and card.chosen_action != reply.action_id
                    and card.status in (STATUS_IN_PROGRESS, STATUS_RESOLVED)):
                label = next((a.label for a in card.actions if a.id == card.chosen_action), card.chosen_action)
                self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} after {card.chosen_action}; rejected — {e}")
                self.last_outcome = "rejected"
                self.last_reason = f"You already chose {label} on this card."
                return claimed
            if redo is None:
                self._log(f"hitl: reply for {reply.hitl_id} rejected — {e}")
                self.last_outcome = "rejected"
                self.last_reason = str(e)
                if words:
                    self.last_words = words_message(card, reply.action_id, words, applied=False)
                    self._manager.note_words_after(reply.hitl_id)
                elif (card is not None and card.turn_on_action and typed
                      and card.room in ("", reply.room)):
                    # No turn follows a refused tap, so its words go on alone, to the card's sender.
                    self.last_words = words_message(card, reply.action_id, typed, applied=False)
                    self.last_asker = asker_of(card)
                self._stamp_stale(reply.hitl_id)
                return claimed
            # The click was applied but the turn it asked for was never written (a death in
            # between): the redelivery is the same click, so the turn is still owed, not stale.
            self.last_outcome = "applied"
            self._owe_turn(card, reply)
            self._log(f"hitl: {reply.hitl_id} -> {redo.id} redelivered; the turn is still owed")
            return claimed
        self.last_outcome = "applied"
        if words:
            self.last_words = words_message(card, reply.action_id, words, applied=True)
        note = ""
        req = self._manager.get(reply.hitl_id)
        if req is not None and getattr(req, "turn_on_action", False):
            self._owe_turn(req, reply)
            note = "; a turn follows"
        # A recovery id the card maps to a dialog option is a keystroke the monitor drives.
        keyed = ((req.subject or {}).get("option_for_action") or {}) if req is not None else {}
        if action.kind == TUI_ACTION_KIND and self._workspace is not None and req is not None:
            note = f"; driver action {write_driver_action(self._workspace, req, action).name}"
        elif (recovery.is_recovery(action.id) and action.kind == recovery.kind_of(action.id)
              and action.id not in keyed and self._workspace is not None):
            path = recovery.write_action(self._workspace, reply, actor, reply.room,
                                         tapped_at=recovery.event_time(event))
            note = f"; recovery action {path.name}"
        self._log(f"hitl: {reply.hitl_id} -> {action.id} by {actor} (in_progress{note})")
        return claimed

    def _hold(self, card: HumanRequirement, reply: ActionReply, words: str) -> bool:
        """Hold back an approving tap that came with words, since the driver would act before anyone read
        them. False when the tap is stale, which the caller's own gate then says."""
        def keep(req: HumanRequirement) -> None:
            held_taps.take(req, reply.event_id, words, reply.action_id, time.time())
        again = bool(reply.event_id) and reply.event_id in (held_taps.state(card).get("taps") or {})
        if not again:
            try:
                self._manager.hold_action(reply, keep)
            except (StaleRequirementError, MalformedActionError):
                return False
        self.last_outcome = "held"
        if again and held_taps.read(card, reply.event_id):
            self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} redelivered, its words already have a finding")
            return True
        code, earlier = held_taps.asked(self._manager.get(card.id) or card, reply.event_id)
        self.last_words = words_message(card, reply.action_id, words, applied=False, code=code, earlier=tuple(earlier))
        self._log(f"hitl: {reply.hitl_id} -> {reply.action_id} held back, words came with it"
                  + (" (redelivered)" if again else ""))
        return True

    def _owe_turn(self, req: HumanRequirement, reply: ActionReply) -> None:
        self.last_turn = True
        self.last_asker = asker_of(req)
        self.last_typed = parts_with(req, reply.action_id, reply.answer)
        self._turn_card = req

    def turn_text(self, text: str) -> str:
        """The body of the turn a click causes: the task's own text, with the words typed with the tap
        added after it unless it already carries them (a client may send them only as `answer`)."""
        parts, said = self.last_typed, _reply_text(text)
        if not parts or self._carries(said, "\n".join(parts)):
            return text
        words = "\n".join(w for w in parts if not self._carries(said, w))
        if not words:
            return text
        return f"{text}: {words}" if text.strip() else words

    def _carries(self, said: str, words: str) -> bool:
        """Whether the message is these words, alone or after the tapped button's name."""
        flat, tail = " ".join(said.split()), " ".join(words.split())
        if flat == tail or match_action(self._turn_card, said)[1] == words:
            return True
        head = flat[:-len(tail)] if flat.endswith(tail) else ""
        name = head.rstrip(" ,")
        if name == head:
            return False
        action, note = match_action(self._turn_card, name)
        return action is not None and note is None

    def _resume_hand_off(self, card: HumanRequirement, reply: ActionReply, actor: str, event: Dict[str, Any]) -> None:
        """A stop between accepting a tap and handing its button over leaves the card in progress with no
        hand-off: write it again. Only for the tap the card is on now (`reply` names its accepted revision),
        so a late copy of an earlier tap never replaces a newer one's; the monitor runs one tap once."""
        if (self._workspace is None or card.status != STATUS_IN_PROGRESS or card.chosen_action != reply.action_id
                or card.accepted_revision != reply.expected_revision or not recovery.is_recovery(reply.action_id)
                or reply.action_id in (card.subject.get("option_for_action") or {})):
            return
        recovery.write_action(self._workspace, reply, actor, reply.room, tapped_at=recovery.event_time(event) or card.updated_at)

    def _audit_not_owner(self, event: Dict[str, Any], actor: str) -> None:
        """The owner's recovery audit gets the refusal, for a card this store holds tapped in the room
        it was posted in; the card and the room are left alone. A typed label is a message, not a tap."""
        if not self._owner or not actor or self._workspace is None or event.get("_typed"):
            return
        reply = parse_reply(event)
        if reply is None:
            return
        try:
            req = self._manager.get(reply.hitl_id)
            if req is None:
                return
            posted = req.room or str(self._manager.store.projection(req.id).get("room_id") or "")
            room = str(event.get("room_id") or "")
            if not posted or room != posted:
                self._log(f"hitl: non-owner tap on {req.id} outside its card's room not recorded")
                return
            aid = reply.action_id if any(a.id == reply.action_id for a in req.actions) else ""
            done = recovery.audit_not_owner(self._workspace, req.id, aid, actor[:255], room)
        except Exception as e:  # noqa: BLE001 — the refusal stands whether or not it is recorded
            self._log(f"hitl: non-owner audit not written — {e}")
            return
        if done == recovery.NOT_RECORDED:
            self._log(f"hitl: non-owner audit not written for {req.id}")

    def _stamp_stale(self, hitl_id: str) -> None:
        """A rejected tap on a still-open recovery card gets an answer on that card: a fresh revision
        whose receipt says `stale`, so the tapping client shows "not run" instead of waiting. Only a
        pending card: one already running a tap keeps that tap's outcome as its receipt."""
        from .schema import STATUS_PENDING
        try:
            with self._manager.store.locked():
                cur = self._manager.get(hitl_id)
                if cur is None or cur.status != STATUS_PENDING or not (cur.subject or {}).get("recovery"):
                    return
                cur.subject = {**(cur.subject or {}), "receipt": {"outcome": "stale", "at": int(time.time())}}
                cur.revision += 1
                cur.updated_at = time.time()
                self._manager.store.save(cur)
        except Exception as e:  # noqa: BLE001 — the rejection stands whether or not the card is edited
            self._log(f"hitl: {hitl_id} stale receipt not written — {e}")

    def _shown_in(self, card: Optional[HumanRequirement]) -> str:
        """The room a card is answered in: its own, else the one it was posted in; "" when neither is known."""
        if card is None:
            return ""
        return card.room or str(self._manager.store.projection(card.id).get("room_id") or "")

    def _recovery_room(self, hitl_id: str) -> Optional[str]:
        """For a recovery card, the room it was posted in ("" when no post is recorded, which no
        room matches); None for any other card, whose own room rule applies."""
        req = self._manager.get(hitl_id)
        if req is None or not (req.subject or {}).get("recovery"):
            return None
        return req.room or str(self._manager.store.projection(hitl_id).get("room_id") or "")

    @staticmethod
    def _taken_words(card: HumanRequirement, eid: str) -> str:
        """The words typed with the tap this card took, when `eid` is another tap; "" when there were none, or
        when which tap it took was not kept."""
        if not card.accepted_event or card.accepted_event == eid:
            return ""
        return words_with(card, card.chosen_action, card.answer)

    def _same_click_redelivered(self, reply: ActionReply):
        """The Action when `reply` is the very tap already applied to a turn-requesting requirement (in
        progress, same action, same event id), else None: another tap on the same button, on a second copy
        of the card too, wakes nobody. A card that kept no event id goes by the revision, exactly one ahead."""
        req = self._manager.get(reply.hitl_id)
        if req is None or not getattr(req, "turn_on_action", False) or req.status != STATUS_IN_PROGRESS:
            return None
        if req.chosen_action != reply.action_id:
            return None
        if req.accepted_event != reply.event_id if req.accepted_event else req.revision != reply.expected_revision + 1:
            return None
        if reply.guard != req.guard:
            return None
        return next((a for a in req.actions if a.id == reply.action_id), None)

    # -- task-relay path ---------------------------------------------------------

    def offer_task(self, task: Dict[str, Any]) -> Optional[str]:
        """A click delivered as a relay TASK, not an event (an owner DM travels
        only the task relay). Returns "applied" / "rejected" / "ignored" for a
        click (consumed either way), or None for an ordinary message that stays
        on the task path. A rejection is the owner's to hear about."""
        event = self.task_to_event(task)
        if event is None:
            return None
        self.offer(event)
        return self.last_outcome or "ignored"

    def task_to_event(self, task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Exact form: `hitl_action` (the relay forwards the message's action
        field). Fallback: a reply to a card's own event whose text is one of
        that card's action labels — the projection ledger names the card event,
        so no field is needed. Anything else is not a click."""
        base = {
            "type": EVENT_TYPE,
            "event_id": str(task.get("source_message_id") or task.get("id") or ""),
            "room_id": task.get("channel_id"),
            "actor_id": str(task.get("user_id") or ""),
        }
        if "access_tier" in task:
            base["access_tier"] = task.get("access_tier")
        self.last_branch = None
        payload = task.get("hitl_action")
        if isinstance(payload, dict):
            self.last_branch = "click"
            return {**base, "content": {REPLY_FIELD: dict(payload)}}
        target = str(task.get("reply_to_event") or "")
        if not target:
            return None
        req = self.requirement_for_event(target)
        if req is None:
            return None
        action, note = match_action(req, _reply_text(str(task.get("task") or "")))
        if action is None:
            return None  # a reply to the card that is not a click stays a message
        self.last_branch = "fallback"
        base["_typed"] = True
        base["_unseen"] = held_taps.unseen(req, self._manager.store.projection(req.id), _sent_at(task))
        payload = {"hitl_id": req.id, "expected_revision": req.revision,
                   "action_id": action.id, "guard": req.guard}
        if note:
            payload["answer"] = note
        return {**base, "content": {REPLY_FIELD: payload}}

    def requirement_for_event(self, event_id: str) -> Optional[HumanRequirement]:
        """The active requirement whose card is `event_id` (CREATE projection;
        status EDITs keep the same event id, so a reply to any revision maps)."""
        for req in self._manager.active():
            if self._manager.projection_target(req.id) == event_id:
                return req
        return None


def _sent_at(task: Dict[str, Any]) -> Optional[float]:
    """When the task's message was sent, by its `timestamp`; None when that cannot be read."""
    try:
        sent = datetime.datetime.fromisoformat(str(task.get("timestamp") or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return sent.timestamp() if sent.tzinfo is not None else None


# The separator is required: without it a label prefix-matches an unrelated
# sentence that merely starts with it, silently turning prose into a decision.
NOTE_SEPARATORS = ("\u2014", "\u2013", "-", ":")


def match_action(req: HumanRequirement, text: str):
    """(Action, note) for a reply that is a click, else (None, None).

    Exact label or id is a bare click. `<label> <sep> <note>` is the same click
    carrying a free-text qualification, which travels on as ActionReply.answer.
    """
    t = (text or "").strip()
    low = t.lower()
    # Exact match over the WHOLE action set outranks any prefix, or a shorter
    # sibling label claims the click and eats the rest of the longer one.
    for action in req.actions:
        for cand in held_taps.typed_names(req, action):
            c = (cand or "").strip()
            if c and low == c.lower():
                return action, None
    best = None
    for action in req.actions:
        for cand in held_taps.typed_names(req, action):
            c = (cand or "").strip()
            if not c or not low.startswith(c.lower()):
                continue
            tail = t[len(c):]
            rest = tail.lstrip()
            sep = rest[:1]
            if sep not in NOTE_SEPARATORS:
                continue
            # "-" joins words in English, so it separates only where the text
            # breaks around it; the dashes and ":" never join a word.
            if sep == "-" and not (tail[:1].isspace() or rest[1:2].isspace()):
                continue
            # A separator with nothing after it is still the click; the human
            # just left the note empty.
            if best is None or len(c) > len(best[0]):
                best = (c, action, rest[1:].strip() or None)
    if best is not None:
        return best[1], best[2]
    return None, None


def _reply_text(task_text: str) -> str:
    """The unquoted answer; owner, card identity and stale guards are checked separately."""
    return reply_action_text(task_text)
