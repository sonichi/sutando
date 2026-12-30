"""What the owner approved on a card of owner_request, done by the listener itself: once, on the thing as the card showed it.

`sweep` runs one pass for each such record. A pass looks at everything anew before the one call: who this agent is,
whether the yes still stands, and the thing itself. `doing` is written before the call, with `first`: its operation id,
its arguments and its time, never changed again. A pass that finds `doing` can't know whether the call was carried out:
it looks before it repeats, and from then on never tells the asker "I haven't done it"."""
from __future__ import annotations

import sys
import time

from . import agent_actions, diagnostics, owner_question, owner_request, owner_target, task_hold
from .agent_identity import valid_mxid
from .owner_target import Gone, Out, Seen, Unfit, Unreadable

ACTIONS = {"remove": "room.commons.pages.remove", "rename": "room.commons.pages.rename", "send": "room.message.send"}
# The Actions layer knows an operation id for 24 hours (the homeserver behind it a transaction for about 30 minutes);
# after that the same call acts a second time.
REPEAT_S = 20 * 3600.0
SETTLE_S = 120.0        # a call whose answer was lost may still be running
LOOK_BACK_S = 120.0
HELD_S, HELD_GRACE_S = 24 * 3600.0, 24 * 3600.0
MESSAGES, MESSAGE_PAGES_MAX = 100, 20
SWEEP_BUDGET_S = 45.0
RUNNING = ("approved", "doing", "held")
ENDS = ("done", "not_done", "unconfirmed", "changed_since")
CONFLICT = ("CONFLICT", "conflict", "http_409")
# A message's send may meet another version of the server, or its own first call still running. So often it is let go.
CONFLICTS_MAX = 3

YES = "My owner said yes"
GONE = f"{YES}, but it is no longer there, so I haven't done anything."
OUT = f"{YES}, but I'm no longer in that room, so I haven't sent it."
LEFT = f"{YES}, but they are no longer in our chat, so I haven't sent it."
NAMED = f"{YES}, but the page already has that name, so there was nothing to do."
CHANGED = "It changed after my owner said yes, so I haven't done it. I'm asking them again."
CHANGED_UNSURE = f"{YES}. I can't confirm whether it was done, and it has changed since. I'm asking them again."
CHANGED_END = "It changed after I asked my owner, so I haven't done it. Please ask them directly."
CHANGED_END_UNSURE = f"{YES}. I can't confirm whether it was done, and it has changed since. Please ask them directly."
OTHER_ACT = "What I would do has changed since my owner said yes, so I haven't done it. I'm asking them again."
OTHER_WORDS = f"{YES}, but I can't match that to what the card showed, so I haven't done it. Ask again if you still need it."
NOT_AS_WRITTEN = f"{YES}, but {owner_request.FORMATS}, so I haven't sent it. Please ask them directly."
HELD = f"{YES}. It now waits for the platform's approval."
REFUSED = f"{YES}, but the server didn't allow it, so it isn't done."
NOT_HELD = {"declined": "The platform's approval was declined, so it isn't done.",
            "denied": "The platform's approval was declined, so it isn't done.",
            "revoked": "The platform's approval was withdrawn, so it isn't done.",
            "expired": "The platform's approval ran out, so it isn't done."}
UNSURE = f"{YES}, but something went wrong on the way, and I can't confirm whether it was done. Please check."


def sweep(host: owner_question.Host, clock=time.monotonic) -> int:
    """One pass for every record of an act that is approved, under way or still owes its asker a line. How many ended.
    Switched off, nothing is called any more: a yes waits, and a call that went out before still gets its end."""
    done, until = 0, clock() + SWEEP_BUDGET_S
    for tid, record in sorted(task_hold.asks(host.result_dir).items(), key=lambda kv: kv[1]["at"]):
        if clock() >= until:
            break
        if not (_owes(record) and (host.task_dir / f"{tid}.txt").exists()):
            continue
        try:
            done += step(host, tid)["state"] in ENDS
        except (agent_actions.ActionError, owner_question.NotAsked, Unreadable, OSError, ValueError) as e:
            print(f"NOTE act: {tid} waits for the next pass ({diagnostics.describe(e)})", file=sys.stderr)
    return done


def _owes(record: dict) -> bool:
    return bool(record.get("act")) and (record["state"] in RUNNING or bool(record.get("say")) or bool(record.get("line")))


def step(host: owner_question.Host, tid: str) -> dict:
    """One pass for `tid`; the record as it then stands. An error leaves it for the next pass."""
    with task_hold.ask_lock(host.result_dir, tid, 0.0):
        record = task_hold.read_ask(host.result_dir, tid)
        if record is None or not _owes(record):
            return record or {"state": "none"}
        return _Pass(host, tid, record).run()


class _Pass:
    def __init__(self, host: owner_question.Host, tid: str, record: dict):
        self.host, self.tid, self.record, self.act = host, tid, record, record["act"]
        self.stopped = "first" in record        # an earlier call may have been carried out
        self.call, self.on = owner_question.client(host), owner_request.switched_on(host)

    def run(self) -> dict:
        record = self.record
        who = owner_question._who(self.call, self.host)
        if who["agent"] != record["agent"]:
            raise owner_question.NotAsked("I'm signed in here as another agent", "the relay token is another agent's")
        if record.get("say"):
            self.host.tell(self.tid, record["say"][0], self._to_asker(record["say"][1]))
            self._write(say=None)
        if record["state"] not in RUNNING:
            return self._told()
        if self.host.settled(self.tid):         # answered elsewhere: nobody hears more
            return self._write(state="unconfirmed") if self.stopped else record
        if record["state"] == "approved":
            return self._start() if self.on else record
        return self._held() if record["state"] == "held" else self._after_stop(who)

    # ---- the record and the asker

    def _write(self, **change) -> dict:
        self.record = {k: v for k, v in {**self.record, **change}.items() if v is not None}
        task_hold.write_ask(self.host.result_dir, self.tid, self.record)
        return self.record

    def _to_asker(self, line: str) -> str:
        sender = self.record.get("by") or ""
        return (f"{sender} " if valid_mxid(sender) else "") + line + "\n"

    def _end(self, state: str, line: str) -> dict:
        """The line is in the record before it is queued, so a stop in between loses none."""
        self._write(state=state, line=line)
        return self._told()

    def _told(self) -> dict:
        if self.record.get("line"):
            owner_question.answer_once(self.host, self.tid, self._to_asker(self.record["line"]))
        return self._write(line=None)

    def _done(self) -> dict:
        act, facts = self.act, self.record["facts"]
        # Only somebody in that very room is told its names.
        here = self.record.get("asked_in") == (self.record["bound"]["room"])
        if act["do"] == "send":
            return self._end("done", f"{YES}. I've sent the message" + (f" to “{facts['room']}”." if here and "room" in facts else "."))
        if act["do"] == "remove":
            return self._end("done", f"{YES}. The page " + (f"“{facts['title']}” is no longer in “{facts['room']}”." if here
                                                           else "is no longer there."))
        return self._end("done", f"{YES}. The page " + (f"is now called “{act['new_name']}”." if here else "has its new name."))

    # ---- the pass

    def _start(self) -> dict:
        self.record = record = owner_question._read_again(self.host, self.tid)     # it tells of a no or a yes taken back
        if record["state"] != "approved":
            return record
        if owner_question.run_out(record):
            return owner_question._end(self.host, self.tid, {**record, "state": "unused"})
        if not owner_request.as_shown(record):
            return self._end("not_done", OTHER_WORDS)
        try:
            seen = self._look()
        except Gone as e:
            return self._end("not_done", OUT if isinstance(e, Out) else LEFT if self.act["do"] == "send" else GONE)
        except Unfit:
            return self._changed(None)
        if self._already_named(seen):
            return self._end("not_done", NAMED)
        if not self._same(seen):
            return self._changed(seen)
        return self._do() if self._same_act() else self._changed(seen, owner_request.AGAIN_ACT, OTHER_ACT)

    def _look(self) -> Seen:
        return owner_target.read(self.call, self.act, self.record["agent"], self.record["owner"], self.record["bound"])

    def _same(self, seen: Seen) -> bool:
        return (seen.facts, seen.bound) == (self.record["facts"], self.record["bound"])

    def _same_act(self) -> bool:
        """Whether this version does on a yes what the one that wrote the card did."""
        return self.record.get("acts") == owner_request.ACTS

    def _already_named(self, seen: Seen) -> bool:
        return self.act["do"] == "rename" and seen.bound["title"] == self.act["new_name"]

    def _after_stop(self, who: dict) -> dict:
        first = self.record["first"]
        if 0 <= time.time() - max(first["local"], self.record.get("conflict_at", 0.0)) < SETTLE_S:
            return self.record
        if (known := self._known()) is not None:
            return self._as_known(known)
        too_late = self._too_late()
        try:
            seen = self._carried_out()
        except (agent_actions.ActionError, Unreadable):
            if too_late:
                return self._end("unconfirmed", UNSURE)
            raise
        if seen is True:
            return self._done()
        if too_late or seen is Gone or not self._stands(who) or not owner_request.as_shown(self.record):
            return self._end("unconfirmed", UNSURE)
        if seen is None or not self._same(seen) or not self._same_act():
            return self._changed(seen)
        return self._do()

    def _too_late(self) -> bool:
        """Whether nothing may be called again: the server may have forgotten the operation id, or cards are switched off."""
        first, now, server = self.record["first"], time.time(), self.call.server_time
        return (not self.on or server is None or first["server"] is None or not 0 <= server - first["server"] < REPEAT_S
                or not 0 <= now - first["local"] < REPEAT_S)

    def _carried_out(self):
        """True when the thing shows that the lost call, or somebody, did it. Else what is there now: Seen, None when no
        card can name it, Gone. A `send` is looked for first and in any case: the server may have posted it and lost the id."""
        if self.act["do"] == "send" and self._sent():
            return True
        try:
            seen = self._look()
        except Gone:
            return True if self.act["do"] == "remove" else Gone
        except Unfit:
            return None
        return True if self._already_named(seen) else seen

    def _sent(self) -> bool:
        """Whether this very message of ours stands in the room since the first try. Unreadable unless the room was read
        back to that moment, both by the server's time."""
        since = self.record["first"]["server"]
        if since is None:
            raise Unreadable("the time of the first try is not known")
        before = ""
        for _ in range(MESSAGE_PAGES_MAX):
            got = self._messages(before)
            for m in got.get("messages") or []:
                if m.get("sender") == self.record["agent"] and m.get("body") == self.act["text"] and self._at(m) >= since - LOOK_BACK_S:
                    return True
            before = got.get("cursor") or ""
            if not before or any(self._at(m) < since - LOOK_BACK_S for m in got.get("messages") or []):
                return False
        raise Unreadable("the room was not read back to the first try")

    def _messages(self, before: str) -> dict:
        try:
            got = self.call.read("room.context.read", {"limit": MESSAGES, **({"before": before} if before else {})}, self.record["bound"]["room"])
        except agent_actions.ActionError as e:
            if e.transient:
                raise
            raise Unreadable(str(e)) from None
        if not isinstance(got.get("messages"), list):
            raise Unreadable("the room's messages were not read")
        return got

    @staticmethod
    def _at(message: dict) -> float:
        ts = message.get("ts")
        return ts / 1000 if isinstance(ts, (int, float)) else float("inf")

    def _stands(self, who: dict) -> bool:
        record = self.record
        question = owner_question._question(self.call, record["question_id"], record["room"])
        return (who["owner"] == record["owner"] and owner_question.verdict(question, record) == "approved"
                and time.time() - record["answered_at"] < owner_question.EXPIRES_S)

    def _do(self) -> dict:
        """The one place that calls. After a stop only `_after_stop` leads here, once it saw that nothing was done. The yes
        may be days old: whether a message still goes out as the card showed it is asked right before each call."""
        sends = self.act["do"] == "send"
        revision = owner_target.sends_as_written(self.call, self.record["bound"]["room"]) if sends else ""
        if sends and not revision:
            return self._end("unconfirmed", UNSURE) if self.stopped else self._end("not_done", NOT_AS_WRITTEN)
        if not self.stopped:
            arguments = {"body": self.act["text"], "plain": True} if sends else {
                "kind": self.act["page"], **({"title": self.act["new_name"]} if self.act["do"] == "rename" else {})}
            self._write(state="doing", first={
                "operation_id": f"{self.record['operation_id']}-act", "arguments": arguments, "room": self.record["bound"]["room"],
                "local": time.time(), "server": self.call.server_time})
        first = self.record["first"]
        try:
            self.call.execute(ACTIONS[self.act["do"]], first["arguments"], first["room"], first["operation_id"], revision)
        except agent_actions.ActionError as e:
            if e.code == agent_actions.HELD:
                return self._now_held(e.details)
            if e.code in CONFLICT and revision:
                conflicts = self.record.get("conflicts", 0) + 1
                self._write(conflicts=conflicts, conflict_at=time.time())
                return self.record if conflicts < CONFLICTS_MAX else self._end("unconfirmed", UNSURE)
            if e.transient and (self.stopped or e.code not in CONFLICT):
                raise
            return self._end("unconfirmed", UNSURE) if self.stopped else self._end("not_done", REFUSED)
        if not self.stopped or sends:
            return self._done()
        # The server may repeat its first answer although somebody undid it since.
        return self._done() if self._carried_out() is True else self._end("unconfirmed", UNSURE)

    def _changed(self, seen: "Seen | None", again: str = owner_request.AGAIN, line: str = CHANGED) -> dict:
        """What the card showed, or what a yes does, is no longer so. The next card is ready before the asker is told of one."""
        record, now = self.record, time.time()
        if seen is not None and record.get("cards", 1) < owner_request.CARDS_MAX:
            if owner_request.equal_open(self.host, self.tid, record, seen):
                return self._end("changed_since", owner_question.ALREADY_ASKED)
            fresh = {k: record[k] for k in ("act", "asker", "message", "by", "asked_in", "sender_key", "room", "agent", "owner") if k in record}
            fresh.update(state="sending", card=owner_question.NEVER_SENT, operation_id=f"{record['operation_id']}-2", at=now,
                         cards=record.get("cards", 1) + 1, facts=seen.facts, bound=seen.bound,
                         again=owner_request.AGAIN_UNSURE if self.stopped else again,
                         say=["changed", CHANGED_UNSURE if self.stopped else line])
            try:
                self.record = {**fresh, **owner_request.words(fresh, seen.facts, now)}
            except owner_question.NotAsked:
                self.record = record            # it no longer fits on a card
            else:
                self._write()
                return self.run()
        return self._end("changed_since", CHANGED_END_UNSURE if self.stopped else CHANGED_END)

    # ---- the platform's own approval

    def _known(self) -> "dict | None":
        """What the server says about the first call's operation id. None: it knows nothing, which proves nothing."""
        try:
            got = self.call.tool("operation.inspect", {"operation_id": self.record["first"]["operation_id"]}).get("operation")
        except agent_actions.ActionError as e:
            if e.transient:
                raise
            return None
        mine = isinstance(got, dict) and got.get("action") == ACTIONS[self.act["do"]] and got.get("room_id") == self.record["first"]["room"]
        return got if mine else None

    def _now_held(self, approval: dict) -> dict:
        self._write(state="held", held_at=time.time(), approval_id=str(approval.get("approval_id") or "") or None, say=["held", HELD])
        return self.run()

    def _as_known(self, known: dict) -> dict:
        status = known.get("status")
        if status == "succeeded":
            return self._done()
        if status == "failed":
            return self._end("not_done", REFUSED)
        if status == "cancelled":
            why = str((known.get("error") or {}).get("code") or "").rpartition("approval_")[2].lower()
            return self._end("not_done", NOT_HELD.get(why, NOT_HELD["revoked"]))
        if status == "unknown":
            return self._end("unconfirmed", UNSURE)
        return self.record if self.record["state"] == "held" else self._now_held({"approval_id": known.get("approval_id")})

    def _held(self) -> dict:
        late = time.time() - self.record["held_at"] >= HELD_S + HELD_GRACE_S
        known = self._known()
        if known is not None and known.get("status") not in ("pending", "running"):
            return self._as_known(known)
        return self._end("unconfirmed", UNSURE) if late else self.record
