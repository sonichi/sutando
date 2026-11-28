"""A line for a message that arrives while the connector is still on another turn (owner 11-28: three times in
one day an agent ten minutes into a turn looked dead, because a message waiting behind it got no word at all).

A connector serves one task at a time and leaves the rest in its inbox. While a turn runs, `Watch` looks at the
inbox every few seconds and posts, once per waiting message, a small card in that message's room:

    the owner, in their DM:   Still working on "<how the message in hand begins>". Yours is next.
    anyone else, or a room:   Still working on an earlier message. 2 messages are ahead of yours.

Only the owner in their own DM is told which message is in hand: its words are theirs, and a room or another
sender never reads them. The count is of messages waiting ahead of this one, the one in hand among them.
A message is told once (`busy-told.json` in the connector's state keeps the last ids), never for a card tap,
a slash command or an event that is not a message, and never when the turn in hand ends before the first look.
Stdlib only.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from . import card_desk, connector_cards

CARD = "busy-notice"
STATE_NAME = "busy-told.json"
TOLD_KEEP = 200
LOOK_S = 3.0
FIRST_LOOK_S = 2.0      # a turn that ends sooner is answered soon enough without a notice
QUOTE_MAX = 60


def quote(words: str) -> str:
    """How a message begins, on one line: what the owner knows it by."""
    line = " ".join(str(words or "").split())
    return line if len(line) <= QUOTE_MAX else line[:QUOTE_MAX - 1].rstrip() + "…"


def words(ahead: int, in_hand: str = "") -> str:
    """The notice for a message with `ahead` messages before it (the one in hand counts as one)."""
    doing = 'Still working on "%s".' % in_hand if in_hand else "Still working on an earlier message."
    if ahead <= 1:
        return doing + " Yours is next."
    return "%s %d messages are ahead of yours." % (doing, ahead)


def tellable(headers: dict, said: str) -> bool:
    """Whether a waiting task is words someone typed: not a card tap, a slash command or an empty message."""
    if str(headers.get("card_click") or "").strip() or str(said or "").lstrip().startswith("/"):
        return False
    return bool(str(said or "").strip())


class BusyNotice:
    """`read(path)` gives (headers, the sender's words) of a task file as the card rules read it;
    `is_message(headers)` says whether a task is a message (an event of another kind is never told)."""

    def __init__(self, state_dir, bridge_state, name, read, log, is_message=None, clock=time.time):
        self.state_dir, self.bridge_state, self.name = state_dir, bridge_state, name
        self.read, self.log, self.clock = read, log, clock
        self.is_message = is_message or (lambda headers: True)

    def told(self) -> list:
        try:
            with open(os.path.join(self.state_dir, STATE_NAME), encoding="utf-8") as f:
                kept = json.load(f)
        except (OSError, ValueError):
            return []
        return [t for t in kept if isinstance(t, str)] if isinstance(kept, list) else []

    def keep(self, told: list) -> None:
        path = os.path.join(self.state_dir, STATE_NAME)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(told[-TOLD_KEEP:], f)
        os.replace(path + ".tmp", path)

    def card(self, text: str):
        agent_card, _ = connector_cards._core()
        return agent_card.build(CARD, "info", title="Busy", body="%s is busy" % self.name, text=text)

    def look(self, inbox, waiting: list, in_hand: str = "") -> int:
        """Tell each waiting message not told yet; how many were. `waiting`: task file names, oldest first;
        `in_hand`: the words of the message being answered."""
        if not card_desk.usable(self.bridge_state):
            return 0
        told, new = self.told(), 0
        for ahead, name in enumerate(waiting, 1):
            task = name[:-4] if name.endswith(".txt") else name
            if task in told:
                continue
            try:
                headers, said = self.read(os.path.join(inbox, name))
            except Exception as e:  # noqa: BLE001 - a task that cannot be read is not told; its turn will say
                self.log("busy notice: task not read:", type(e).__name__)
                continue
            if not self.is_message(headers) or not tellable(headers, said):
                continue
            agent_card, _ = connector_cards._core()
            # Only the owner, in their own DM, reads which of their messages is in hand.
            mine = agent_card.owner_may_act(headers) is None and not card_desk.in_room(headers)
            built = self.card(words(ahead, quote(in_hand) if mine else ""))
            if not card_desk.post(self.bridge_state, headers.get("channel_id"), built, self.log,
                                  key="busy:" + task, at_ns=int(self.clock() * 1e9)):
                continue
            told.append(task)
            new += 1
        if new:
            try:
                self.keep(told)
            except OSError as e:
                self.log("busy notice: told list not kept:", type(e).__name__)
        return new


class Watch:
    """While a turn runs (`with Watch(...)`), a thread looks at the inbox and tells the messages waiting."""

    def __init__(self, notice: BusyNotice, inbox, pending, in_hand: str = "", look_s: float = LOOK_S,
                 first_s: float = FIRST_LOOK_S):
        self.notice, self.inbox, self.pending, self.in_hand = notice, inbox, pending, in_hand
        self.look_s, self.first_s = look_s, first_s
        self.done = threading.Event()
        self.thread = None

    def run(self) -> None:
        wait = self.first_s
        while not self.done.wait(wait):
            wait = self.look_s
            try:
                self.notice.look(self.inbox, self.pending(), self.in_hand)
            except Exception as e:  # noqa: BLE001 - a notice never stops the turn it stands beside
                self.notice.log("busy notice: look failed:", type(e).__name__)

    def __enter__(self):
        self.thread = threading.Thread(target=self.run, name="busy-notice", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        return False


def reader(path) -> tuple:
    """(headers, the sender's words) of a task file, by the card rules' own trusted parse."""
    agent_card, _ = connector_cards._core()
    return agent_card.reply_words(Path(path).read_text(encoding="utf-8"))
