"""Which of a connector's cards a task belongs to.

A connector may offer several cards (the model, the account). Each is asked for the same three ways: a
tap on a card this agent posted, a slash command in the owner's DM, or the runtime answering the owner
with the card's mark alone; a card may also claim the owner's own words (`asks`). `Desk` reads the task once, as the core does, and hands it to the card it
names; a tap no card claims gets the fixed line, and never reaches the model.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from . import card_ask, card_words, connector_cards
from .agent_triggers import read_only_message

ANSWERED = "[no-send] the card answers\n"
# A room is no place for a switch; anyone but the owner hears one line (card_words, shared with the core).
IN_ROOM, IN_ROOM_ZH = card_words.IN_ROOM, card_words.IN_ROOM_ZH
MODEL_NAME, MODEL_NAME_ZH = card_words.MODEL_NAME, card_words.MODEL_NAME_ZH
MODEL_UNKNOWN, MODEL_UNKNOWN_ZH = card_words.MODEL_UNKNOWN, card_words.MODEL_UNKNOWN_ZH
ACCOUNT_OWNER_ONLY, ACCOUNT_OWNER_ONLY_ZH = card_words.ACCOUNT_OWNER_ONLY, card_words.ACCOUNT_OWNER_ONLY_ZH
SWITCH_OWNER_ONLY, SWITCH_OWNER_ONLY_ZH = card_words.SWITCH_OWNER_ONLY, card_words.SWITCH_OWNER_ONLY_ZH
ASK_OWNER, ASK_OWNER_ZH = card_words.ASK_OWNER, card_words.ASK_OWNER_ZH
SAY_TRIES = 3


class Undelivered(OSError):
    """A recognised ask from someone other than the owner whose one line could not be written: not done, and
    never the model's; the connector serves the task again later."""


class TapPending(Undelivered):
    """The owner tapped a card that is posted but not recorded yet (connector_cards.in_flight) and its
    record did not come within PENDING_TAP_S: not done, never refused, served again later."""


PENDING_TAP_S, PENDING_POLL_S = 25.0, 0.5     # past the bridge's post timeout (20 s) and its next sweep


class Desk:
    """`cards` each carry KIND (the tap's kind), CARD_ID (the id of the card with its buttons), ASK (the
    slash command), MARK, HINT and IN_DM, and answer `tapped(verb, sent, result_file)`,
    `asked_for(words, sent, result_file)`, `offer(sent, result_file)`, `expired(sent, result_file)`
    and `usable()`."""

    def __init__(self, root, publish, quoted, cards, limit=None, room_limit=None, bridge_state=None,
                 clock=time.monotonic, pause=time.sleep):
        self.root, self.publish, self.quoted, self.cards = root, publish, quoted, list(cards)
        # Where this agent's bridge keeps the cards it posts: a tap on one not recorded yet waits for it.
        self.bridge_state, self.clock, self.pause = bridge_state, clock, pause
        # `room_limit()`: the limit in force as said in a shared room, '' for none; it answers before IN_ROOM.
        self.room_limit = room_limit
        # `limit(sent, result_file)`: out of usage, the owner's ask for any card is answered by the limit's
        # card first; it returns what it did, '' when no limit is in force. A tap still acts.
        self.limit = limit

    def limited(self, sent, result_file) -> str:
        try:
            return (self.limit(sent, result_file) if self.limit else "") or ""
        except Exception:  # noqa: BLE001 - the card asked for is shown as before
            return ""

    def task(self, path, result_file) -> str:
        """What a task that was a card matter came to (a tap, or the owner's slash command in their DM, or
        anyone else's ask about the account or model, answered in one line), else ''."""
        agent_card, issued_cards = connector_cards._core()
        # The card rules read the task as the core does (the trusted header parse), not the connector's.
        with open(path, encoding="utf-8") as f:
            sent, said = agent_card.reply_words(f.read())
        verdict = self.judged(sent, said)
        if verdict.verdict == agent_card.COMMAND:
            for card in self.cards:
                if card.KIND == verdict.command.kind:
                    return self.drawn(card, result_file, lambda: card.tapped(verdict.command.verb, sent, result_file))
        refused = (agent_card.FORGED, getattr(agent_card, "STALE", agent_card.FORGED))
        if verdict.verdict in refused and agent_card.owner_may_act(sent) is None:
            # The owner tapped a card this agent no longer keeps (a newer one replaced it, it is past its
            # time, or an earlier install posted it): its kind says so and shows the current one.
            tapped = (agent_card.card_click(sent) or {}).get("card_id")
            if not issued_cards.issued(Path(self.root), tapped_event(sent), str(sent.get("channel_id") or "")):
                # Not a card this agent is known to have posted: the fresh card is a new message, never an edit.
                sent = dict(sent, reply_to_event="")
            for card in self.cards:
                if tapped == card.CARD_ID:
                    return self.drawn(card, result_file, lambda: card.expired(sent, result_file))
        if verdict.verdict == agent_card.COMMAND or verdict.verdict in refused:
            self.publish(result_file, self.quoted(verdict.say) + "\n")
            return "card-refused"
        ask, _, words = said.strip().partition(" ")
        if read_only_message(sent):
            return ""       # a message that is only read asks this agent nothing
        if agent_card.owner_may_act(sent, dm_only=False) is not None:
            # Anyone else asking which account or model, or to switch, is answered here; other words go on.
            return self.not_owner(sent, said, result_file)
        if in_room(sent):
            return self.in_room(ask, said, result_file)
        if agent_card.owner_may_act(sent) is not None:
            return ""
        slash = [card for card in self.cards if ask.lower() == card.ASK and card.usable()]
        named = [(card, card.named_in(said.strip())) for card in self.cards
                 if getattr(card, "named_in", None) and card.usable()]
        named = [(card, choice) for card, choice in named if choice]
        asking = {}
        for card in self.cards:
            if getattr(card, "asks", None) and card.KIND not in asking and card.asks(said) and card.usable():
                asking[card.KIND] = card
        if slash or named or asking:
            told = self.limited(sent, result_file)
            if told:
                return told
        if slash:
            return self.drawn(slash[0], result_file, lambda: slash[0].asked_for(words.strip(), sent, result_file))
        # The owner's own words naming one choice ("switch to haiku"): picked as a tap would be, no menu.
        if named:
            card, choice = named[0]
            return self.drawn(card, result_file, lambda: card.asked_for(choice, sent, result_file))
        # A card may also name the owner's own words that are its matter (`asks`), read here and never by
        # the model; one message may ask for several ("which account and model"), each shown once.
        if len(asking) == 1:
            card = next(iter(asking.values()))
            return self.drawn(card, result_file, lambda: card.offer(sent, result_file))
        return self.offered_all(list(asking.values()), sent, result_file) if asking else ""

    def judged(self, sent, said):
        """The click's verdict. The owner's tap on a card this agent has queued but not yet recorded is waited
        for (absorbing what the bridge posts meanwhile) and judged once its record is in, never before; still
        unrecorded after PENDING_TAP_S it raises TapPending, so the task is served again instead of refused."""
        agent_card, issued_cards = connector_cards._core()
        verdict = connector_cards.click(sent, said, self.root)
        click = agent_card.card_click(sent)
        if verdict.verdict != agent_card.FORGED or click is None or not self.bridge_state \
                or agent_card.owner_may_act(sent) is not None:
            return verdict
        room, event = str(sent.get("channel_id") or ""), tapped_event(sent)
        deadline = self.clock() + PENDING_TAP_S
        self.absorbed()     # posted since the connector last looked
        while event and not issued_cards.issued(Path(self.root), event, room) \
                and connector_cards.in_flight(self.bridge_state, room, click["card_id"]):
            if self.clock() >= deadline:
                raise TapPending("the tapped card %s is posted but not recorded yet" % event)
            self.pause(PENDING_POLL_S)
            self.absorbed()
        # The queue may have cleared after the last absorb: its record is on disk, maybe not yet in the ledger.
        self.absorbed()
        return connector_cards.click(sent, said, self.root)

    def absorbed(self) -> None:
        try:
            connector_cards.absorb(self.bridge_state, self.root)
        except Exception:  # noqa: BLE001 - a ledger that cannot take it leaves the tap waiting, then refused
            pass

    def in_room(self, ask, said, result_file) -> str:
        """A room is no place for a switch: the owner's slash command, named pick or card question there
        gets the one line saying to ask in the DM, and no card. '' for anything else."""
        said = said.strip()
        for card in self.cards:
            named = getattr(card, "named_in", None)
            asks = getattr(card, "asks", None)
            if ask.lower() == card.ASK or (named and named(said)) or (asks and asks(said)):
                try:
                    out = (self.room_limit() if self.room_limit else "") or ""
                except Exception:  # noqa: BLE001 - the room is told what it was before
                    out = ""
                if out:     # out of usage: the limit is the answer, here too
                    self.publish(result_file, self.quoted(out) + "\n")
                    return "quota-in-room"
                self.publish(result_file, self.quoted(IN_ROOM_ZH if card_words.is_zh(said) else IN_ROOM) + "\n")
                return "card-in-room"
        return ""

    def not_owner(self, sent, said, result_file) -> str:
        """A sender who is not the owner asking which account or model this agent is on, or asking it to switch
        (a slash command, a named pick, or the card words), in a room or a DM: one line, in their language,
        and no card. Team: the model's name for a model question, else that only the owner may switch or hear
        about the account. Guest: to ask the owner. '' for any other sender, and for a message that is more than
        that one ask (card_words.lone_ask): it is the agent's, never answered here."""
        tier = sender_tier(sent)
        said = card_words.lone_ask(said)
        if not tier or not said:
            return ""
        ask, _, rest = said.partition(" ")
        # "/model opus" is a request to switch; "/model is broken" is news for the agent.
        slash = not rest.strip() or card_words.names_a_pick("use " + rest.strip())
        kinds, switch = set(), card_ask.names_a_pick(said)
        for card in self.cards:
            named = getattr(card, "named_in", None)
            asks = getattr(card, "asks", None)
            if (slash and ask.lower() == card.ASK) or (named and named(said)):
                kinds.add(card.KIND)
                switch = True
            elif asks and asks(said) and card_words.only_asks(said, request=True):
                kinds.add(card.KIND)
        kinds |= card_words.owner_only_kinds(said)
        if not kinds and not switch:
            return ""
        switch = switch or (card_ask.switches(said) and card_words.only_asks(said, request=True))
        told = tier == "team" and not switch and "model" in kinds
        line = card_words.not_owner_line(tier, kinds, switch, card_words.is_zh(said), self.model_name() if told else "")
        self.say_to_non_owner(result_file, self.quoted(line) + "\n")
        return "card-not-owner"

    def say_to_non_owner(self, result_file, body) -> None:
        """Write the line, tried SAY_TRIES times; Undelivered when none lands, so the task is not marked done."""
        from . import result_publish
        why = None
        for _ in range(SAY_TRIES):
            try:
                self.publish(result_file, body)
                return
            except result_publish.PublishedUnconfirmed:
                return      # it may well be there: a second line would be a second answer
            except OSError as e:
                why = e
        raise Undelivered("the line to a sender who is not the owner was not written (%s: %s)" % (type(why).__name__, why))

    def model_name(self) -> str:
        """The model in use as the model card names it, '' when it cannot be read."""
        for card in self.cards:
            if card.KIND == "model" and getattr(card, "current_name", None):
                try:
                    return " ".join(str(card.current_name() or "").split())
                except Exception:  # noqa: BLE001 - said as not known, never guessed
                    return ""
        return ""

    def offered_all(self, cards, sent, result_file) -> str:
        """Offer each card in `cards` and publish one answer for them all: the words of any card that could
        not be shown, else the first card's no-send line. A task's result is written once."""
        bodies, outcomes = [], []
        for card in cards:
            got, kept = [], card.__dict__.get("publish")
            card.publish = lambda path, body, got=got: got.append(body)
            try:
                outcomes.append(self.drawn(card, result_file, lambda: card.offer(sent, result_file), card.publish))
            finally:
                if kept is None:
                    del card.publish
                else:
                    card.publish = kept
            bodies.append(got[-1] if got else "")
        words = [b for b in bodies if b and not b.startswith("[no-send]")]
        self.publish(result_file, "".join(words) if words else next((b for b in bodies if b), ANSWERED))
        return "+".join(outcomes)

    def drawn(self, card, result_file, act, publish=None) -> str:
        """`act()`, with a card that cannot be drawn (a name or a link the card rules refuse) answered in
        words once: nothing raises out of a card matter, so the task is never retried over it."""
        try:
            return act()
        except ValueError:
            (publish or self.publish)(result_file, self.quoted(
                "I could not show the %s card. Tell me what you'd like in your own words." % card.KIND) + "\n")
            return "%s-card-failed" % card.KIND

    def marked(self, tier, path, status, text, result_file, task_text=None) -> str:
        """The runtime answered the owner with a card's mark alone: show that card in their DM, or say
        where to ask. '' for any other answer, and for any sender but the owner, whose mark is ordinary text.
        With `task_text` (the task as read before the turn, `read_task`) the file at `path` is not opened:
        by the end of the turn the bridge may have archived it."""
        card = next((c for c in self.cards if (text or "").strip() == c.MARK), None)
        if status != "completed" or tier != "owner" or card is None:
            return ""
        agent_card, _ = connector_cards._core()
        sent, _ = agent_card.reply_words(read_task(path) if task_text is None else task_text)
        if agent_card.owner_may_act(sent) is None:
            return self.drawn(card, result_file, lambda: card.offer(sent, result_file))
        self.publish(result_file, self.quoted(card.IN_DM) + "\n")
        return "%s-card-elsewhere" % card.KIND

    def hint(self) -> str:
        """What an owner turn is told about the cards that can be shown, '' when none can."""
        return "\n\n".join(card.HINT for card in self.cards if card.usable())


def sender_tier(sent) -> str:
    """'team' or 'guest' for a sender who is not the owner, by the trusted headers (card_words.sender_tier)."""
    connector_cards._core()      # the bundled modules, on the path
    return card_words.sender_tier(sent)


def in_room(sent) -> bool:
    """Whether the task came in a room (any channel kind but the DM); a task that names none is not."""
    kind = str((sent or {}).get("channel_kind") or "").strip()
    return bool(kind) and kind != "dm"


def read_task(path) -> str:
    """The task file's text, read before the turn for `Desk.marked`; '' when it is already gone."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def led(publish, pending, quoted):
    """`publish`, with every answer led by `pending()`: what another card settled this turn and could
    only say in words. A card's answer must not swallow them, whichever card answers; an answer that
    was only "[no-send]" gives way to the words."""
    def write(result_file, body):
        words = pending()
        if words:
            body = quoted(words) + "\n" + ("" if body.startswith("[no-send]") else body)
        return publish(result_file, body)
    return write


def tapped_event(sent) -> str:
    """The event id of the card a tap answers ('' for none): its answer is shown in place of that card."""
    event = str((sent or {}).get("reply_to_event") or "")
    return event if event.startswith("$") and not any(c.isspace() for c in event) else ""


def usable(bridge_state) -> bool:
    """Whether a card can reach the room: the agent's own bridge keeps a state dir (made at install).
    Without one (a bridge run elsewhere, a bare connector) nothing would post what is queued."""
    return bool(bridge_state) and os.path.isdir(bridge_state)


def post(bridge_state, room, built, log, key: str = "", at_ns: int = 0, edit: str = "", below: bool = False) -> bool:
    """Queue a built card for the bridge to post in `room`; False when it cannot be. With `key` the
    call may be repeated after a restart without a second card (connector_cards.queue). With `edit` (the
    event id of the card being answered) it is shown in place of that card, not as a second one; with
    `below` (a tap's answer) it is posted under the tap and the tapped card points to it."""
    if not usable(bridge_state):
        return False
    try:
        connector_cards.queue(bridge_state, str(room or ""), *built, key=key, at_ns=at_ns,
                              edit=edit if str(edit or "").startswith("$") else "", below=below)
        return True
    except (OSError, ValueError) as e:
        log("card not queued:", "%s: %s" % (type(e).__name__, e))
        return False
