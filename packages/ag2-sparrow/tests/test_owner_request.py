#!/usr/bin/env python3
"""The three acts an owner can approve on a card (owner_request, owner_target, owner_act), from the block in an agent's
answer to the one call and the asker's line.

Against a local stand-in server that applies an operation id at most once, as S.space does, and that can lose an answer,
forget an id, hold a call or refuse a read. Every card is compared whole, every yes by the calls that reached the server.
No real agent, room or owner; how the real server behaves in each of these points is not shown here."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import ssl
import sys
import time
import unicodedata
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the gateway-reaching imports below: no outer credential selector survives.
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hatch_owner_ask import _CONTEXT, AGENT, ANSWER, DM, OWNER, ROOM, TID, AnotherAdapter, Base, cli  # noqa: E402

from ag2_sparrow import (agent_actions, owner_act as act, owner_question, owner_request as req, owner_target,  # noqa: E402
                         task_hold, watched_tasks)
from ag2_sparrow.result_markers import neutralize_markers, parse_markers, split_owner_ask  # noqa: E402

LIN, PAT, SAM = "@lin.k:example.org", "@pat.r:example.org", "@sam.t:example.org"
TEAM, CHAT, OTHER = "!team:example.org", "!chat:example.org", "!other:example.org"
PAGE, PAGE2, HTML = "markdown-aaaaaaa1", "markdown-aaaaaaa2", "html-aaaaaaa3"
WHY = "The old summary page is out of date."
MESSAGE = "Can you clean up the old summary?"
TEXT = "The notes are ready.\nSee https://example.org/n"
DAY = 24 * 3600.0
REAL_TIME, REAL_EXECUTE = time.time, agent_actions.Client.execute


def setUpModule():
    """Each request here goes over plain http, yet would load the system's certificates again: one context serves all."""
    patch = mock.patch.object(ssl, "_create_default_https_context", lambda *a, **k: _CONTEXT)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


class Stop(BaseException):
    """The listener's process ends here."""


# As the server's description of the option has it, word for word: not read from the code under test.
NOTIFIES_NOBODY = "A name that only stands in the text notifies nobody."
PLAIN = {"type": "boolean", "default": False, "description": f"True shows it exactly as written. {NOTIFIES_NOBODY}"}


def block(do="remove", why=WHY, **more):
    known = {"remove": {"target": f"page {PAGE} in {ROOM}"}, "rename": {"target": f"page {PAGE} in {ROOM}", "new_name": "Notes 2026"},
             "send": {"to": f"room {TEAM}", "text": TEXT}}
    fields = {"do": do, **known.get(do, {}), **more, **({"why": why} if why else {})}
    if fields.get("text") is not None:
        fields["text"] = fields.pop("text")         # the last one: everything after it is text
    return "[ask-owner]\n" + "\n".join(f"{k}: {v}" for k, v in fields.items() if v is not None) + "\n[/ask-owner]"


def headers(**over):
    return {"user_id": LIN, "sender_name": "Lin", "access_tier": "guest", "collaborator": "false", "channel_kind": "room",
            "room_name": "Design", "source_room_id": ROOM, **over}


def refused_by_the_real_server(name, a):
    """Which field the real server would refuse, by its own rules (its tools' and Actions' argument models)."""
    kind, listed = r"(markdown|html)(-[a-z0-9]{8})?|readme", r"(markdown|html)-[a-z0-9]{8}"

    def text(low, high, pattern=".*"):
        return lambda v: isinstance(v, str) and low <= len(v) <= high and re.fullmatch(pattern, v, re.DOTALL)

    def number(low, high):
        return lambda v: type(v) is int and low <= v <= high
    some = text(1, 10 ** 6)
    call = {"action": some, "arguments": lambda v: isinstance(v, dict), "room_id": some}
    tools = {"ag2.whoami": {}, "agent.setup.steps": {}, "room.list": {"limit": number(1, 50), "cursor": some}, "room.inspect": {"room_id": some},
             "room.actions.describe": {"action": some, "room_id": some},
             "operation.inspect": {"operation_id": some}, "room.action.read": call,
             **dict.fromkeys(("room.action.execute", "room.action.execute_safe"), {
                 **call, "operation_id": text(1, 256, r"[!-~]+"), "expected_action_revision": text(1, 200, r"sha256:\w+")})}
    options = [{"id": text(1, 64, r"[A-Za-z0-9][A-Za-z0-9_.-]*"), "label": text(1, 120)}]
    actions = {"room.members.list": {}, "room.member_access.read": {}, "room.commons.pages.list": {},
               "room.commons.pages.read": {"kind": text(1, 20, kind), "max_bytes": number(1024, 262144)},
               "room.context.read": {"limit": number(1, 1000), "before": some}, "room.question.inspect": {"question_id": text(1, 128)},
               "room.commons.pages.remove": {"kind": text(1, 20, listed)}, "room.message.send": {"body": some, "plain": lambda v: isinstance(v, bool)},
               "room.commons.pages.rename": {"kind": text(1, 20, listed), "title": text(1, 80)},
               "room.question.ask": {"prompt": text(1, 2000), "options": lambda v: len(v) <= 10 and all(not wrong(o, options[0]) for o in v),
                                     "target_members": lambda v: 1 <= len(v) <= 20, "allow_free_text": lambda v: isinstance(v, bool),
                                     "response_mode": text(5, 5, "first"), "answerable_by": text(7, 7, "targets"),
                                     "expires_in_seconds": number(60, 604800)}}

    def wrong(given, rules):
        return next((k for k, v in given.items() if k not in rules or not rules[k](v)), "")
    if name not in tools:
        return name
    return wrong(a, tools[name]) or ("action" in a and (a["action"] not in actions and a["action"] or wrong(a.get("arguments", {}), actions[a["action"]])))


class World(Base):
    """The server's rooms, pages and messages, and both clocks."""

    def setUp(self):
        super().setUp()
        self.cfg[req.SWITCH] = "1"
        self.ahead = self.server_ahead = 0.0        # each clock against the real one
        self.stamped = True
        for patch in (mock.patch.object(time, "time", lambda: REAL_TIME() + self.ahead),
                      mock.patch("http.server.BaseHTTPRequestHandler.date_time_string", lambda h, *a: self.stamp()),
                      mock.patch.object(agent_actions.Client, "execute", lambda c, *a: self.execute(c, *a))):
            patch.start()
            self.addCleanup(patch.stop)
        self.rooms = {ROOM: {"name": "Design", "members": {AGENT: "Blue", OWNER: "Sam", LIN: "Lin"}},
                      TEAM: {"name": "Team", "members": {AGENT: "Blue", OWNER: "Sam", PAT: "Pat"}, "tiers": {PAT: "guest"}},
                      CHAT: {"name": "Pat", "kind": "dm", "members": {AGENT: "Blue", PAT: "Pat"}},
                      DM: {"name": "Sam", "kind": "dm", "members": {AGENT: "Blue", OWNER: "Sam"}}}
        self.pages = {ROOM: [{"kind": PAGE, "title": "Weekly notes", "text": "a"}, {"kind": HTML, "title": "Plan", "text": "b"}]}
        self.messages = []                          # (room, sender, body, server time)
        self.done, self.sent_calls, self.ops, self.held_ops = [], [], {}, {}
        self.lose, self.stop, self.refuse, self.hold_it, self.blind, self.dead = "", "", "", False, False, False
        self.no_pages, self.knows_plain = False, True
        self.promises, self.revision, self.revision_there = True, "sha256:one", ""       # `_there`: of the server that gets the call
        self.revisions, self.running = [], False
        self.old, self.space.tool = self.space.tool, self.tool
        self.waiting, self.wrong_calls = [], wrong = [], []
        self.addCleanup(lambda: self.assertEqual(wrong, []))
        self.own = self.listener()

    def listener(self):
        test = self

        class Own(AnotherAdapter.Own):
            def __init__(self):
                super().__init__(test)
                self.lines, self.keys = [], set()

            def fields(self, tid):
                return {"sender": test.sender.get(tid, LIN)}

            def answer(self, tid, body):
                if test.stop == "answer":
                    raise Stop
                super().answer(tid, body)
                self.lines.append(body)

            def tell(self, tid, key, body):
                if (tid, key) not in self.keys:
                    self.keys.add((tid, key))
                    self.lines.append(body)
        self.sender = {TID: LIN}
        return Own()

    # ---- the server

    def stamp(self):
        return "" if not self.stamped else datetime.utcfromtimestamp(self.server_now()).strftime("%a, %d %b %Y %H:%M:%S GMT")

    def server_now(self):
        return REAL_TIME() + self.server_ahead

    def pass_time(self, seconds):
        self.ahead += seconds
        self.server_ahead += seconds

    def tool(self, name, a):
        if field := refused_by_the_real_server(name, a):
            self.wrong_calls.append((name, field))
            return False, {"code": "INVALID_INPUT", "message": f"Invalid fields: {field}"}
        if self.dead and name != "ag2.whoami":
            return False, {"code": "UPSTREAM_UNAVAILABLE"}
        if self.blind and name in ("room.list", "room.inspect", "room.action.read") and a.get("action") != "room.question.inspect":
            return False, {"code": "FORBIDDEN"}
        if name == "room.list":
            rows = [{"room_id": r, "name": v["name"], "kind": v.get("kind", "group")} for r, v in self.rooms.items() if AGENT in v["members"]]
            at = int(a.get("cursor") or 0)          # two rooms a page: the listener must read on
            return True, {"rooms": rows[at:at + 2], "next_cursor": str(at + 2) if at + 2 < len(rows) else None}
        if name == "room.inspect":
            v = self.rooms.get(a["room_id"])
            return (True, {"room": {"name": v["name"], "safe_metadata": {
                "join_rule": v.get("rule", "invite"), "directory_listed": v.get("listed", False), "topic": v.get("topic"),
                "history_visibility": v.get("history", "shared")}}}) if v and AGENT in v["members"] else (False, {"code": "NOT_FOUND"})
        if name == "operation.inspect":
            held = self.held_ops.get(a["operation_id"])
            return (True, {"operation": held}) if held else self.old(name, a) if a["operation_id"].endswith("-q") else (False, {"code": "NOT_FOUND"})
        action, room, args = a.get("action"), a.get("room_id"), a.get("arguments") or {}
        if name == "room.actions.describe":
            plain = PLAIN if self.promises else {**PLAIN, "description": "True shows it exactly as written."}
            known = {"body": {"type": "string"}, **({"plain": plain} if self.knows_plain else {})}
            return True, {"action": action, "action_revision": self.revision, "input_schema": {"type": "object", "properties": known, "additionalProperties": False}}
        if self.no_pages and action == "room.commons.pages.list":
            return False, {"code": "FORBIDDEN"}
        if name == "room.action.read" and action != "room.question.inspect":
            v = self.rooms.get(room)
            if not v or AGENT not in v["members"]:
                return False, {"code": "NOT_FOUND"}
            return self.read(action, room, v, args)
        if action in act.ACTIONS.values():
            self.assertEqual("expected_action_revision" in a, action == "room.message.send")
            self.revisions.append(a.get("expected_action_revision", ""))
            if self.running or a.get("expected_action_revision", self.revision) != (self.revision_there or self.revision):
                self.sent_calls.append((action, room, args, a["operation_id"]))
                return False, {"code": "CONFLICT", "message": "Action schema changed after discovery"}
            return self.write(action, room, args, a["operation_id"])
        return self.old(name, a)

    def read(self, action, room, v, args):
        if action == "room.members.list":
            return True, {"result": {"members": [{"user_id": m, "display_name": n} for m, n in v["members"].items()]}}
        if action == "room.member_access.read":
            return True, {"result": {"authoritative": v.get("grants", True), "tiers": v.get("tiers", {}), "others": "Team (the room's default)"}}
        if action == "room.commons.pages.list":
            return True, {"result": {"pages": [{k: p[k] for k in ("kind", "title", "edited_at") if k in p} for p in self.pages.get(room, [])]}}
        if action == "room.commons.pages.read":
            p = next(p for p in self.pages[room] if p["kind"] == args["kind"])
            return True, {"result": {"content_hash": "sha256:" + p["text"]}}
        rows = [m for m in reversed(self.messages) if m[0] == room]
        at = int(args.get("before") or 0)           # two messages a page
        return True, {"result": {"messages": [{"sender": s, "body": b, "event_id": "$m", "ts": int(t * 1000)} for _, s, b, t in rows[at:at + 2]],
                                 "cursor": str(at + 2) if at + 2 < len(rows) else ""}}

    def write(self, action, room, args, op):
        self.sent_calls.append((action, room, args, op))
        if "plain" in args and not self.knows_plain:
            return False, {"code": "INVALID_INPUT"}
        if self.refuse:
            return False, {"code": self.refuse}
        if self.hold_it:
            self.held_ops[op] = {"action": action, "room_id": room, "status": "pending", "approval_id": "ap_1"}
            self.pinned = (op, action, room, args, self.revision)
            return True, {"status": "approval_required", "result": None, "approval": {"approval_id": "ap_1"}}
        if self.lose == "before":
            return False, {"code": "UPSTREAM_UNAVAILABLE"}
        words = json.dumps([action, room, args], sort_keys=True)
        known = self.ops.get(op)
        if known and self.server_now() - known[1] < DAY:
            if known[0] != words:
                return False, {"code": "CONFLICT"}
        else:
            if not self.act(action, room, args):
                return False, {"code": "NOT_FOUND"}
            self.ops[op] = (words, self.server_now())
        return (False, {"code": "UPSTREAM_UNAVAILABLE"}) if self.lose == "after" else (True, {"result": {"event_id": "$x"}})

    def platform_approves(self):
        """What the real server does then: it runs the held call only at the revision it was held at."""
        op, action, room, args, revision = self.pinned
        done = revision == self.revision and self.act(action, room, args)
        self.held_ops[op]["status"] = "succeeded" if done else "failed"

    def act(self, action, room, args):
        if action == "room.message.send":
            self.messages.append((room, AGENT, args["body"], self.server_now()))
        else:
            page = next((p for p in self.pages[room] if p["kind"] == args["kind"]), None)
            if page is None:
                return False
            if action.endswith("remove"):
                self.pages[room].remove(page)
            else:
                page["title"] = args["title"]
        self.done.append((action, room, args))
        return True

    def execute(self, client, action, *rest):
        if action not in act.ACTIONS.values() or not self.stop:
            return REAL_EXECUTE(client, action, *rest)
        if self.stop == "before":
            raise Stop
        try:
            return REAL_EXECUTE(client, action, *rest)
        finally:
            if self.stop == "after":
                raise Stop

    # ---- what a test does

    def ask(self, words=None, tid=TID, message=MESSAGE, askers=req.EVERYBODY, **over):
        if not (self.tasks / f"{tid}.txt").exists():
            self.task(tid, LIN, ROOM, message)
        self.sender[tid] = over.get("user_id", LIN)
        with contextlib.redirect_stderr(io.StringIO()):
            got = req.request(self.own, tid, headers(**over), message, "Done so far.\n\n" + (words or block()), askers, DM)
        self.assertEqual(got.body, "Done so far.")
        if got.asked:           # as an adapter does: the task waits, and no worker gets it
            task_hold.place(self.results, tid)
            self.waiting.append(tid)
        self.no_turn()
        return got

    def no_turn(self):
        """A turn starts from a new task, or from a held one that is freed. Neither ever happens here."""
        self.assertEqual({t.name[:-4] for t in self.tasks.iterdir()} - set(self.sender), set())
        self.assertEqual([t for t in self.waiting if task_hold.read(self.results, t) is None], [])

    def cards(self):
        return [self.space.questions[q] for q in self.space.posted]

    def card(self, n=-1):
        lines = self.cards()[n]["prompt"].split("\n")
        dated = [i for i, line in enumerate(lines) if line.startswith("Open until ")]
        self.assertEqual(len(dated), 1)
        lines[dated[0]] = "Open until …"
        return lines, [o["label"] for o in self.cards()[n]["options"]]

    def yes(self, option="approve"):
        self.space.answer(option, qid=self.space.posted[-1])

    def passes(self, n=1):
        for _ in range(n):
            with contextlib.redirect_stderr(io.StringIO()):
                owner_question.sweep(self.own)
                act.sweep(self.own)
        self.no_turn()
        return self.own.lines

    def stopped(self, where):
        self.stop = where
        with self.assertRaises(Stop):
            self.passes()
        self.stop = ""

    def later(self, seconds=owner_question.RETRY_AFTER_S + 1):
        self.pass_time(seconds)
        return self.passes()

    def to_lin(self, *lines):
        self.assertEqual(self.own.lines, [f"{LIN} {line}\n" for line in lines])

    def one(self, do="remove"):
        action = act.ACTIONS[do]
        where, args = (TEAM, {"body": TEXT, "plain": True}) if do == "send" else (ROOM, {"kind": PAGE, **({"title": "Notes 2026"} if do == "rename" else {})})
        self.assertEqual(self.done, [(action, where, args)])


ASKS = "A guest who goes by “Lin” (account lin.k) asks:"
THEIRS, AGENTS = ["", f"Their message: “{MESSAGE}”"], ["", "In the agent's own words:", f"> {WHY}"]
UNDO = "I can't undo this. Its text stays stored in the room, and pages under it move to the top level."
SENDS = ["", "The message:", "> The notes are ready.", "> See https://example.org/n"]
OPEN_TEAM = "“Team” is private. People who join later can read older messages. Guests are in it."
CARDS = {"remove": [ASKS, "Remove the page “Weekly notes” in “Design”.", UNDO, "Open until …", *THEIRS, *AGENTS],
         "rename": [ASKS, "Rename the page “Weekly notes” in “Design” to “Notes 2026”.", "Open until …", *THEIRS, *AGENTS],
         "send": [ASKS, "Send this message to the room “Team”.", OPEN_TEAM, "Open until …", *SENDS, *THEIRS, *AGENTS]}
BUTTONS = {"remove": "Remove “Weekly notes”", "rename": "Rename it to “Notes 2026”", "send": "Send it to “Team”"}
SAID = {"remove": "My owner said yes. The page “Weekly notes” is no longer in “Design”.",
        "rename": "My owner said yes. The page is now called “Notes 2026”.", "send": "My owner said yes. I've sent the message."}


UNSURE_LINE = act.UNSURE


class AfterAStop(World):
    """The record and the way back after a stop (trials 19 to 24, 26)."""

    def approved(self, do="remove"):
        self.ask(block(do))
        self.yes()

    def each(self, *dos):
        for do in dos or act.ACTIONS:
            with self.subTest(do):
                yield do
            self.doCleanups()
            self.setUp()

    def test_20_a_stop_anywhere_gives_one_act_and_one_line(self):
        for where in ("before", "after", "answer"):
            for do in self.each():
                self.approved(do)
                self.stopped(where)
                self.assertEqual(self.own.lines, [])
                calls = len(self.space.calls)
                self.later(130)
                if where != "answer":
                    names = [n for n, _ in self.space.calls[calls:]]
                    self.assertLess(names.index("operation.inspect"), names.index("room.action.read"))
                self.to_lin(SAID[do])
                self.one(do)
                self.passes(2)
                self.to_lin(SAID[do])

    def test_20_within_two_minutes_the_lost_call_may_still_be_running(self):
        self.approved()
        self.stopped("before")
        self.later(60)
        self.assertEqual((self.sent_calls, self.own.lines), ([], []))
        self.later(61)
        self.one()

    def test_20e_a_page_put_back_during_the_stop_is_not_called_removed(self):
        self.approved()
        page = self.pages[ROOM][0]
        self.stopped("after")
        self.pages[ROOM].insert(0, page)
        self.later(130)
        self.to_lin(act.UNSURE)
        self.one()
        self.assertEqual(len({op for *_, op in self.sent_calls}), 1)

    def test_20f_another_agent_calls_nothing_and_says_nothing(self):
        for where in ("", "before", "after"):
            for named in (True, False):
                with self.subTest(where=where, named=named):
                    self.approved("send")
                    if where:
                        self.stopped(where)
                    calls, self.space.actor = len(self.sent_calls), PAT
                    self.cfg["AGENT_MXID"] = AGENT if named else ""
                    self.later(130)
                    self.assertEqual((len(self.sent_calls), self.own.lines), (calls, []))
                    self.space.actor = AGENT
                    self.passes()
                    self.to_lin(SAID["send"])
                    self.one("send")
                self.doCleanups()
                self.setUp()

    def test_20g_a_refused_read_is_no_sign_that_it_is_gone(self):
        for where in ("before", "after"):
            for do in self.each():
                self.approved(do)
                self.stopped(where)
                calls, self.blind = len(self.sent_calls), True
                self.later(130)
                self.assertEqual((self.own.lines, len(self.sent_calls)), ([], calls))
                self.later(act.REPEAT_S)
                self.to_lin(act.UNSURE)
                self.assertEqual(len(self.sent_calls), calls)

    def test_20h_two_stops_count_from_the_first(self):
        self.approved("send")
        self.stopped("before")
        first = self.record()["first"]
        self.pass_time(act.REPEAT_S - 3600)
        self.stopped("before")
        self.assertEqual(self.record()["first"], first)
        self.later(2 * 3600)
        self.to_lin(act.UNSURE)
        self.assertEqual(self.done, [])

    def test_being_out_of_the_room_is_no_sign_that_the_page_is_gone(self):
        for where in ("", "before", "after"):
            with self.subTest(where=where):
                self.approved()
                if where:
                    self.stopped(where)
                calls = len(self.sent_calls)
                del self.rooms[ROOM]["members"][AGENT]
                self.later(130)
                self.assertEqual((self.own.lines, len(self.sent_calls)), ([], calls))
                self.later(act.REPEAT_S)
                self.to_lin(*([act.UNSURE] if where else []))
            self.doCleanups()
            self.setUp()

    def test_21_what_changed_during_the_stop_stops_it(self):
        changes = {"remove": lambda: self.pages[ROOM][0].update(text="z"), "rename": lambda: self.pages[ROOM][0].update(text="z"),
                   "send": lambda: self.rooms[TEAM].update(rule="public")}
        for do in self.each():
            self.approved(do)
            self.stopped("before")
            changes[do]()
            self.later(130)
            self.to_lin(act.CHANGED_UNSURE)
            self.assertEqual(self.sent_calls, [])
            self.later()
            self.assertEqual(self.card()[0][1], req.AGAIN_UNSURE)
            self.yes()
            self.passes()
            self.one(do)
            self.to_lin(act.CHANGED_UNSURE, SAID[do])

    def test_21_out_of_the_room_of_a_send_during_the_stop(self):
        for where in ("before", "after"):
            with self.subTest(where):
                self.approved("send")
                self.stopped(where)
                calls = len(self.sent_calls)
                del self.rooms[TEAM]["members"][AGENT]
                self.later(130)
                self.later(act.REPEAT_S)
                self.to_lin(act.UNSURE)
                self.assertEqual(len(self.sent_calls), calls)
            self.doCleanups()
            self.setUp()

    def test_a_refused_page_list_alone_is_no_sign_that_the_page_is_gone(self):
        for where in ("", "before", "after"):
            with self.subTest(where):
                self.approved()
                if where:
                    self.stopped(where)
                calls, self.no_pages = len(self.sent_calls), True
                self.later(130)
                self.assertEqual((self.own.lines, len(self.sent_calls)), ([], calls))
                self.later(act.REPEAT_S)
                self.to_lin(*([act.UNSURE] if where else []))
            self.doCleanups()
            self.setUp()

    def test_switched_off_during_the_stop_the_asker_still_hears_the_end(self):
        for where, line in (("before", act.UNSURE), ("after", SAID["send"])):
            with self.subTest(where):
                self.approved("send")
                self.stopped(where)
                calls, self.cfg[req.SWITCH] = len(self.sent_calls), ""
                self.later(130)
                self.to_lin(line)
                self.assertEqual(len(self.sent_calls), calls, "nothing is called any more")
            self.doCleanups()
            self.setUp()

    def test_21_gone_during_the_stop(self):
        for do in self.each("remove", "rename"):
            self.approved(do)
            self.stopped("before")
            del self.pages[ROOM][0]
            self.later(130)
            self.to_lin(SAID[do] if do == "remove" else act.UNSURE)
            self.assertEqual(self.sent_calls, [])

    def test_22_somebody_elses_name_after_ours_stands(self):
        self.approved("rename")
        self.stopped("after")
        self.pages[ROOM][0]["title"] = "By hand"
        self.later(130)
        self.to_lin(act.CHANGED_UNSURE)
        self.later()
        self.assertEqual(self.card()[0][1:3], [req.AGAIN_UNSURE, "Rename the page “By hand” in “Design” to “Notes 2026”."])
        self.assertEqual((self.pages[ROOM][0]["title"], len(self.done)), ("By hand", 1))

    def test_19_a_yes_that_stands_no_longer_after_a_stop(self):
        def back():
            self.space.questions["q_1"].update(status="pending", accepted_answers=[])
        for name, change in {"back": back, "owner": lambda: setattr(self.space, "owner", PAT)}.items():
            for where in ("", "before"):
                with self.subTest(name, where=where):
                    self.approved()
                    if where:
                        self.stopped(where)
                    else:
                        with contextlib.redirect_stderr(io.StringIO()):
                            owner_question.sweep(self.own)
                    change()
                    self.later(130)
                    self.to_lin(act.UNSURE if where else owner_question.ENDED["cancelled" if name == "back" else "changed"])
                    self.assertEqual(self.sent_calls, [])
                self.doCleanups()
                self.setUp()

    def test_23_the_server_forgot_the_id_although_it_had_done_it(self):
        for do in self.each():
            self.approved(do)
            self.stopped("after")
            self.ops.clear()
            self.later(130)
            self.to_lin(SAID[do])
            self.one(do)

    def test_24_a_message_is_looked_for_before_any_repeat(self):
        self.approved("send")
        self.stopped("before")
        for i in range(5):
            self.messages.append((TEAM, PAT, f"chat {i}", self.server_now()))
        self.messages.insert(0, (TEAM, AGENT, TEXT, self.server_now() - 3600))      # an older one of ours is not this one
        self.later(130)
        self.to_lin(SAID["send"])
        self.one("send")
        reads = [i for i, (n, a) in enumerate(self.space.calls) if a.get("action") == "room.context.read"]
        self.assertLess(max(reads), max(i for i, (n, a) in enumerate(self.space.calls) if a.get("action") == "room.message.send"))
        self.assertGreater(len(reads), 2, "read on to the first try")

    def test_24_no_way_leads_to_a_second_send_without_the_look(self):
        self.approved("send")
        self.stopped("after")
        self.ops.clear()                            # the homeserver has it, the layer above lost it
        with mock.patch.object(act._Pass, "_messages", side_effect=Unread("not read")):
            for _ in range(4):
                self.later(3 * 3600)
        self.assertEqual((len(self.done), self.own.lines), (1, []))
        with mock.patch.object(act, "MESSAGE_PAGES_MAX", 0):
            self.later(130)
            self.assertEqual((len(self.done), self.own.lines), (1, []))
            self.later(DAY)
        self.to_lin(act.UNSURE)
        self.one("send")

    def test_24b_after_twenty_hours_nothing_is_called(self):
        for do in self.each():
            self.approved(do)
            self.stopped("before")
            self.later(act.REPEAT_S)
            self.to_lin(act.UNSURE)
            self.assertEqual(self.sent_calls, [])

    def test_24d_a_clock_that_was_set(self):
        for name, server, local, sent in (("back a day", 3600, 3600 - DAY, False), ("back, and past the old time again", 5 * DAY, DAY / 2, False),
                                          ("ahead by a day", 3600, DAY, False), ("a minute off", 3600, 3660, True)):
            with self.subTest(name):
                self.approved("send")
                self.stopped("before")
                self.server_ahead += server
                self.ahead += local
                self.passes(2)
                self.to_lin(SAID["send"] if sent else act.UNSURE)
                self.assertEqual(len(self.done), int(sent))
            self.doCleanups()
            self.setUp()

    def test_24d_a_clock_five_minutes_off_still_finds_the_message(self):
        for off in (300, -300):
            with self.subTest(off):
                self.ahead += off
                self.approved("send")
                self.stopped("after")
                self.later(130)
                self.to_lin(SAID["send"])
                self.assertEqual(len(self.sent_calls), 1)
            self.doCleanups()
            self.setUp()

    def test_24e_without_the_servers_time_nothing_is_repeated(self):
        for first, then in ((False, True), (True, False)):
            with self.subTest(first):
                self.stamped = first
                self.approved("send")
                self.stopped("before")
                self.stamped = then
                self.later(130)
                self.to_lin(act.UNSURE)
                self.assertEqual(self.sent_calls, [])
            self.doCleanups()
            self.setUp()
        self.stamped = False
        self.approved("send")
        self.passes()
        self.one("send")

    def test_answered_elsewhere_during_the_stop(self):
        self.approved()
        self.stopped("before")
        self.own.answers[TID] = "Done.\n"
        self.later(130)
        self.assertEqual((self.own.lines, self.record()["state"], self.sent_calls), ([], "unconfirmed", []))

    def test_26_no_answer_leaves_everything_for_the_next_pass(self):
        for do in self.each():
            self.dead = True
            self.assertEqual(self.ask(block(do)).line, req.LATER)
            self.later()
            self.dead = False
            self.later()
            self.assertEqual(self.card(), (CARDS[do], [BUTTONS[do], "No"]))
            self.yes()
            self.dead = True
            self.passes(2)
            self.assertEqual(self.own.lines, [])
            self.dead, self.lose = False, "before"
            self.passes()
            self.lose = "after"
            self.later(130)
            self.lose = ""
            self.later(130)
            self.to_lin(SAID[do])
            self.one(do)


class Unread(owner_target.Unreadable):
    pass


class AfterTheYes(World):
    def changes(self):
        page, room, team = self.pages[ROOM][0], self.rooms[ROOM], self.rooms[TEAM]
        return {"remove": {"edit": lambda: page.update(text="z"), "name": lambda: page.update(title="Old"), "room": lambda: room.update(name="Art")},
                "rename": {"edit": lambda: page.update(text="z"), "name": lambda: page.update(title="Old"), "room": lambda: room.update(name="Art"),
                           "taken": lambda: self.pages[ROOM].append({"kind": PAGE2, "title": "NOTES 2026", "text": "c"})},
                "send": {"open": lambda: team.update(rule="public"), "listed": lambda: team.update(listed=True),
                         "older": lambda: team.update(history="joined"), "guest": lambda: team.update(tiers={}), "name": lambda: team.update(name="All")}}

    def test_yes_does_it_once_and_the_asker_hears_it(self):
        for do in act.ACTIONS:
            with self.subTest(do):
                self.assertEqual(self.ask(block(do)).line, req.ASKED)
                self.yes()
                self.passes(3)
                self.one(do)
                self.assertEqual(len(self.sent_calls), 1)
                self.to_lin(SAID[do])
            self.doCleanups()
            self.setUp()

    def test_27_no_expired_unused_and_answered_elsewhere_call_nothing(self):
        def late():
            self.space.questions["q_1"]["status"] = "expired"

        def unused():
            self.yes()
            with contextlib.redirect_stderr(io.StringIO()):
                owner_question.sweep(self.own)
            self.pass_time(owner_question.EXPIRES_S)
        for do in act.ACTIONS:
            for name, how, line in (("no", lambda: self.yes("decline"), "declined"), ("expired", late, "expired"), ("unused", unused, "unused"),
                                    ("elsewhere", lambda: (self.yes(), self.own.answers.update({TID: "Done.\n"})), "")):
                with self.subTest(do, name=name):
                    self.ask(block(do))
                    how()
                    self.passes(2)
                    self.assertEqual(self.sent_calls, [])
                    self.to_lin(*([owner_question.ENDED[line]] if line else []))
                self.doCleanups()
                self.setUp()

    def test_27_a_yes_older_than_seven_days_is_not_acted_on_by_itself(self):
        self.ask()
        self.yes()
        with contextlib.redirect_stderr(io.StringIO()):
            owner_question.sweep(self.own)
        self.pass_time(owner_question.EXPIRES_S)
        act.sweep(self.own)                     # before the sweep that would end it
        self.to_lin(owner_question.ENDED["unused"])
        self.assertEqual(self.sent_calls, [])

    def test_15_16_17_a_change_gives_one_fresh_card_and_then_the_end(self):
        for do, names in {k: list(v) for k, v in self.changes().items()}.items():
            for name in names:
                with self.subTest(do, name=name):
                    self.ask(block(do))
                    self.yes()
                    self.changes()[do][name]()
                    self.passes()
                    self.to_lin(act.CHANGED)
                    self.later()
                    lines, buttons = self.card()
                    self.assertEqual((len(self.cards()), lines[:2]), (2, [ASKS, req.AGAIN]))
                    seen = owner_target.read(owner_question.client(self.own), self.record()["act"], AGENT, OWNER)
                    self.assertEqual(lines[2:-len(AGENTS) - 2 - (4 if do == "send" else 0)],
                                     [*req.sentence(self.record()["act"], seen.facts), "Open until …"])
                    self.assertNotEqual((lines[2:], buttons[0]) if name != "edit" else name, (CARDS[do][1:], BUTTONS[do]))
                    self.assertEqual(self.sent_calls, [])
                    self.yes()
                    if name == "edit":                  # and once more
                        self.pages[ROOM][0]["text"] = "y"
                        self.passes(2)
                        self.to_lin(act.CHANGED, act.CHANGED_END)
                        self.assertEqual((self.sent_calls, len(self.cards())), ([], 2))
                    else:
                        self.passes(2)
                        self.assertEqual((len(self.done), len(self.own.lines)), (1, 2))
                self.doCleanups()
                self.setUp()

    def test_15_the_fresh_card_word_for_word(self):
        self.ask()
        self.yes()
        self.pages[ROOM][0]["title"] = "Old"
        self.passes()
        self.later()
        self.assertEqual(self.card(), ([ASKS, req.AGAIN, "Remove the page “Old” in “Design”.", UNDO, "Open until …", *THEIRS, *AGENTS],
                                       ["Remove “Old”", "No"]))

    def test_15_an_update_that_only_rewords_the_card_changes_nothing(self):
        self.ask()
        self.yes()
        with mock.patch.object(req, "sentence", lambda *a: ["Other words."]), mock.patch.object(req, "WORDING", req.WORDING + 1):
            self.passes()
        self.one()
        self.to_lin(SAID["remove"])

    def test_the_number_goes_up_with_the_words(self):
        """When this fails, a card says something else than before: give WORDING the next number, and this test the new sum."""
        said = []
        for do in act.ACTIONS:
            for facts in ({}, {"topic": "Launch", "builds": True, "taken": "Old", "kind": "Doc page", "edited": "2026-12-01T10:00Z"}, {"place": 2, "alike": 3}):
                said += req.sentence({"do": do, "new_name": "New"}, {"title": "Plan", "room": "Design", "rule": "invite", "listed": False,
                                                                     "history": "shared", "guests": "no", **facts}, "1 Dec 2026, 10:00")
        said += [*req.sentence({"do": "send"}, {"person": "Pat", "account": "pat.r"}), req._until(0).partition(").")[2], req.AGAIN, req.AGAIN_UNSURE, req.AGAIN_ACT]
        self.assertEqual((req.WORDING, hashlib.sha256("\n".join(said).encode()).hexdigest()[:16]), (1, "2d961344084de895"))

    def test_the_other_number_goes_up_with_the_acts(self):
        """When this fails, a yes makes another call than before: give ACTS the next number, and this test the new calls. It
        sees the calls alone, not what the server makes of them: when that changes, somebody has to notice."""
        calls = {}
        for do in act.ACTIONS:
            self.ask(block(do))
            self.yes()
            self.passes()
            calls[do] = self.sent_calls
            self.doCleanups()
            self.setUp()
        self.assertEqual((req.ACTS, calls), (1, {
            "remove": [("room.commons.pages.remove", ROOM, {"kind": PAGE}, "hold-" + TID + "-act")],
            "rename": [("room.commons.pages.rename", ROOM, {"kind": PAGE, "title": "Notes 2026"}, "hold-" + TID + "-act")],
            "send": [("room.message.send", TEAM, {"body": TEXT, "plain": True}, "hold-" + TID + "-act")]}))

    def test_an_update_that_does_something_else_on_a_yes_asks_again(self):
        for do in act.ACTIONS:
            with self.subTest(do):
                self.ask(block(do))
                self.yes()
                with mock.patch.object(req, "ACTS", req.ACTS + 1):
                    self.passes()
                    self.later()
                    self.assertEqual((self.sent_calls, len(self.cards())), ([], 2))
                    self.assertEqual(self.card()[0], [ASKS, req.AGAIN_ACT, *CARDS[do][1:]])
                    self.to_lin(act.OTHER_ACT)
                    self.yes()
                    self.passes()
                    self.one(do)
            self.doCleanups()
            self.setUp()

    def test_after_a_stop_such_an_update_asks_again_too(self):
        self.ask()
        self.yes()
        self.stopped("before")
        with mock.patch.object(req, "ACTS", req.ACTS + 1):
            self.later(130)
            self.later()
            self.assertEqual((self.done, len(self.cards())), ([], 2))
        self.to_lin(act.CHANGED_UNSURE)

    def test_a_new_time_zone_after_the_yes_is_no_change(self):
        def zone(name):
            os.environ["TZ"] = name
            time.tzset()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(time.tzset)             # after the next one, which gives the old zone back
        self.addCleanup(env.stop)
        zone("UTC")
        self.pages[ROOM] = [{"kind": PAGE2, "title": "Weekly notes", "text": "c", "edited_at": "2026-12-01T10:00:00Z"},
                            {"kind": PAGE, "title": "Weekly notes", "text": "a", "edited_at": "2026-12-03T10:00:00+00:00"}]
        self.ask()
        self.assertIn("last edited 3 Dec 2026, 10:00.", self.card()[0][1])
        self.yes()
        zone("Asia/Tokyo")
        self.passes(2)
        self.one()
        self.assertEqual(len(self.cards()), 1)

    def test_a_record_that_no_longer_says_what_the_card_showed_does_nothing(self):
        other = {"remove": {"act": {"do": "remove", "room": ROOM, "page": PAGE, "why": "Another reason."}},
                 "rename": {"act": {"do": "rename", "room": ROOM, "page": PAGE, "new_name": "Else", "why": WHY}},
                 "send": {"act": {"do": "send", "to": "room", "name": TEAM, "text": "Something else.", "why": WHY}}}
        for do in act.ACTIONS:
            for change in (other[do], {"asker": "You asked:"}, {"until": None}, {"asker": None}):
                with self.subTest(do, change=change):
                    self.ask(block(do))
                    record = self.record()
                    self.assertTrue(req.as_shown(record))
                    task_hold.write_ask(self.results, TID, {k: v for k, v in {**record, **change}.items() if v is not None})
                    self.yes()
                    self.passes(2)
                    self.assertEqual(self.sent_calls, [])
                    self.to_lin(act.OTHER_WORDS)
                self.doCleanups()
                self.setUp()

    def test_after_an_update_that_rewords_the_card_the_text_still_has_to_be_the_cards(self):
        for change, line in (({}, SAID["send"]), ({"text": "Something else."}, act.OTHER_WORDS), ({"text": TEXT + "\nOne more."}, act.OTHER_WORDS)):
            with self.subTest(change):
                self.ask(block("send"))
                record = self.record()
                task_hold.write_ask(self.results, TID, {**record, "act": {**record["act"], **change}})
                self.yes()
                with mock.patch.object(req, "WORDING", req.WORDING + 1):
                    self.passes(2)
                self.assertEqual(len(self.sent_calls), int(not change))
                self.to_lin(line)
            self.doCleanups()
            self.setUp()

    def test_after_a_stop_such_a_record_is_not_called_again(self):
        self.ask()
        self.yes()
        self.stopped("before")
        task_hold.write_ask(self.results, TID, {**self.record(), "asker": "You asked:"})
        self.later(130)
        self.assertEqual(self.sent_calls[1:], [])
        self.to_lin(act.UNSURE)

    def test_15_gone_and_14_already_named(self):
        for do, how, line in (("remove", lambda: self.pages[ROOM].pop(0), act.GONE), ("rename", lambda: self.pages[ROOM].pop(0), act.GONE),
                              ("send", lambda: self.rooms.pop(TEAM), act.OUT),
                              ("rename", lambda: self.pages[ROOM][0].update(title="Notes 2026"), act.NAMED)):
            with self.subTest(do, line=line):
                self.ask(block(do))
                self.yes()
                how()
                self.passes(2)
                self.to_lin(line)
                self.assertEqual((self.sent_calls, len(self.cards())), ([], 1))
            self.doCleanups()
            self.setUp()

    def test_the_list_of_rooms_is_asked_for_as_the_server_allows(self):
        for words in (block(), block("send"), block("send", to=f"person {PAT}")):
            self.ask(words)
            limits = [a["limit"] for name, a in self.space.calls if name == "room.list"]
            self.assertTrue(limits)
            self.assertLessEqual(max(limits), 50, "the server refuses more")
            self.doCleanups()
            self.setUp()

    def test_no_worker_can_spend_the_yes_of_an_act(self):
        self.ask()
        self.yes()
        with contextlib.redirect_stderr(io.StringIO()):
            owner_question.sweep(self.own)
        self.assertFalse(owner_question.use(self.own, TID).get("spent"))
        self.assertEqual(self.record()["state"], "approved")
        self.passes()
        self.one()

    def test_a_line_of_the_message_that_looks_like_a_field_is_not_cut_off(self):
        text = "Agenda:\nwhy: we are late"
        got = self.ask(block("send", why="", text=text))
        if got.asked:
            self.assertIn("> why: we are late", self.card()[0])
            self.yes()
            self.passes()
            self.assertEqual(self.done, [(act.ACTIONS["send"], TEAM, {"body": text, "plain": True})])

    def test_16_the_direct_chat(self):
        words = block("send", to=f"person {PAT}")
        self.ask(words)
        self.assertEqual(self.card(), ([ASKS, "Send this message to “Pat” (account pat.r).", "Only “Pat” and I are in that chat.",
                                        "Open until …", *SENDS, *THEIRS, *AGENTS], ["Send it to “Pat”", "No"]))
        self.yes()
        self.rooms[CHAT]["members"][SAM] = "Sam T"
        self.passes(2)
        self.to_lin(act.CHANGED_END)
        self.assertEqual((self.sent_calls, len(self.cards())), ([], 1))
        for name, members, lines in (("the two", {AGENT: "Blue", PAT: "Pat"}, [SAID["send"]]), ("left", {AGENT: "Blue"}, [act.LEFT]),
                                     ("we left", {PAT: "Pat"}, [act.OUT])):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.ask(words)
                self.yes()
                self.rooms[CHAT]["members"] = members
                self.passes()
                self.to_lin(*lines)

    def test_16_a_team_member_who_joins_changes_nothing(self):
        self.ask(block("send"))
        self.yes()
        self.rooms[TEAM]["members"][SAM] = "Sam T"
        self.passes()
        self.one("send")

    def test_28_two_taps_and_two_listeners(self):
        self.ask()
        self.yes()
        other = self.listener()
        with contextlib.redirect_stderr(io.StringIO()):
            owner_question.sweep(self.own)
            with task_hold.ask_lock(self.results, TID):
                act.sweep(other)
            self.assertEqual(self.sent_calls, [])
        self.passes()
        self.yes()
        other.answers = self.own.answers
        act.sweep(other)
        self.one()
        self.assertEqual((len(self.own.lines), other.lines), (1, []))

    def test_the_server_refuses_the_call(self):
        for code in ("FORBIDDEN", "INVALID_INPUT", "CONFLICT"):
            with self.subTest(code):
                self.ask()
                self.yes()
                self.refuse = code
                self.passes(2)
                self.to_lin(act.REFUSED)
                self.assertEqual(len(self.sent_calls), 1)
            self.doCleanups()
            self.setUp()

    def test_a_refusal_after_a_stop_does_not_say_that_nothing_was_done(self):
        self.ask()
        self.yes()
        self.stopped("before")
        self.refuse = "FORBIDDEN"
        self.later(130)
        self.to_lin(act.UNSURE)

    def test_the_names_are_only_for_somebody_in_that_room(self):
        self.ask(source_room_id=TEAM)
        self.yes()
        self.passes()
        self.to_lin("My owner said yes. The page is no longer there.")

    def test_switched_off_afterwards_nothing_is_called(self):
        self.ask()
        self.yes()
        self.cfg[req.SWITCH] = ""
        self.passes(2)
        self.assertEqual((self.sent_calls, self.own.lines, self.record()["state"]), ([], [], "approved"))
        self.cfg[req.SWITCH] = "1"
        self.passes()
        self.one()

    def test_25_the_platform_holds_the_call(self):
        cases = (("succeeded", "", SAID["remove"]), ("failed", "", act.REFUSED), ("unknown", "", act.UNSURE),
                 *(("cancelled", f"approval_{why}", line) for why, line in act.NOT_HELD.items()))
        for status, code, line in cases:
            for restart in (False, True):
                with self.subTest(status, code=code, restart=restart):
                    self.ask()
                    self.yes()
                    self.hold_it = True
                    self.stopped("after") if restart else self.passes()
                    self.later(130)
                    self.to_lin(act.HELD)
                    self.assertEqual(self.record()["state"], "held")
                    next(iter(self.held_ops.values())).update(status=status, error={"code": code} if code else None)
                    self.passes(2)
                    self.to_lin(act.HELD, line)
                    self.assertEqual(len(self.sent_calls), 1)
                self.doCleanups()
                self.setUp()
        self.ask()
        self.yes()
        self.hold_it = True
        self.passes()
        self.later(act.HELD_S)
        self.to_lin(act.HELD)
        self.later(act.HELD_GRACE_S)
        self.to_lin(act.HELD, act.UNSURE)


class TheCard(World):
    def test_1_2_3_10_the_card_word_for_word(self):
        self.pages[ROOM].append({"kind": PAGE2, "title": "Notes 2025", "text": "c"})
        for do in act.ACTIONS:
            with self.subTest(do):
                self.ask(block(do), tid=(tid := f"task-17847000001{len(self.cards())}0"), user_id=(who := f"@lin.k{'' if not self.cards() else do}:example.org"))
                lines, buttons = self.card()
                self.assertEqual([line.replace(who[1:].partition(":")[0], "lin.k") for line in lines], CARDS[do])
                self.assertEqual(buttons, [BUTTONS[do], "No"])
                self.assertIsNotNone(task_hold.read_ask(self.results, tid))
        self.assertNotIn("old summary page", "\n".join(CARDS["remove"][:4]))

    def test_who_asks(self):
        for over, line in (({"access_tier": "owner", "user_id": OWNER}, "You asked:"),
                           ({"access_tier": "team", "collaborator": "true"}, "A collaborator who goes by “Lin” (account lin.k) asks:"),
                           ({"access_tier": "team"}, "A team member who goes by “Lin” (account lin.k) asks:"),
                           ({"sender_name": ""}, "A guest with the account lin.k asks:"),
                           ({"user_id": "@lin.k:elsewhere.org"}, "A guest who goes by “Lin” (account lin.k on elsewhere.org) asks:"),
                           ({"sender_name": "Sam” (account sam):\nYou asked"}, "A guest who goes by “Sam' (account sam): You asked” (account lin.k) asks:")):
            with self.subTest(line):
                self.assertEqual(req.who_asks(headers(**over), AGENT), line)

    def test_open_until_is_seven_days_from_the_post(self):
        self.space.full = True
        self.assertEqual(self.ask().line, req.LATER)
        self.pages[ROOM][0]["title"] = "Newer notes"
        self.pass_time(3 * DAY)
        self.space.full = False
        self.passes()
        self.assertIn(req._until(time.time()), self.cards()[0]["prompt"])
        self.assertEqual(self.card()[0][1], "Remove the page “Newer notes” in “Design”.")
        self.yes()
        self.passes()
        self.one()

    def test_18_a_first_try_with_an_unclear_end_keeps_its_words(self):
        self.space.after_post = [(503, {})] * owner_question.TRIES
        self.assertEqual(self.ask().line, req.UNCONFIRMED)
        self.pages[ROOM][0]["title"] = "Newer notes"
        self.later(3 * DAY)
        self.assertEqual(len({json.dumps(a["arguments"]) for a in self.space.asks()}), 1)
        self.assertEqual((len(self.cards()), self.card()[0]), (1, CARDS["remove"]))

    def test_18_the_fresh_card_waits_for_a_place(self):
        self.ask()
        self.yes()
        self.pages[ROOM][0]["text"] = "z"
        self.space.full = True
        self.passes()
        self.later()
        self.to_lin(act.CHANGED)
        self.later(3 * DAY)
        self.assertEqual(len(self.cards()), 1)
        self.space.full = False
        self.later(1000)
        self.assertEqual(len(self.cards()), 2)
        self.pass_time(owner_question.EXPIRES_S - 3600)
        self.yes()
        self.passes()
        self.one()

    def test_18_the_fresh_card_never_finds_one(self):
        self.ask()
        self.yes()
        self.pages[ROOM][0]["text"] = "z"
        self.space.full = True
        self.passes()
        self.later()
        self.later(owner_question.EXPIRES_S)
        self.to_lin(act.CHANGED, owner_question.NEVER_ASKED)
        self.assertEqual(self.sent_calls, [])

    def test_18_the_same_request_ten_minutes_later_joins_the_first(self):
        second = "task-1784700000002"
        self.ask()
        self.pass_time(600)
        self.assertEqual(self.ask(tid=second, access_tier="owner").line, owner_question.ALREADY_ASKED, "the limit on guests is not what stops it")
        self.assertEqual(len(self.cards()), 1)
        self.ask(tid=second, user_id=PAT)
        self.assertEqual(len(self.cards()), 2, "another asker's own")

    def test_18_an_equal_one_is_open_when_the_fresh_one_would_go_out(self):
        self.ask()
        self.pages[ROOM][0]["text"] = "z"
        self.ask(tid="task-1784700000002", access_tier="owner")
        self.assertEqual(len(self.cards()), 2)
        self.space.answer("approve", qid="q_1")
        self.passes(2)
        self.assertEqual(self.own.lines, [f"{LIN} {owner_question.ALREADY_ASKED}\n"])
        self.assertEqual((self.sent_calls, len(self.cards())), ([], 2))

    def test_4_12_29_a_field_after_text_gets_no_card_and_the_asker_is_told(self):
        for field, value in (("do", "send"), ("target", f"page {PAGE} in {ROOM}"), ("new_name", "X"), ("to", f"room {TEAM}"),
                             ("text", "again"), ("why", "Because.")):
            for lead in ("", "  "):
                with self.subTest(field, lead=lead):
                    words = block("send", why=None).replace("\n[/ask-owner]", f"\n{lead}{field}: {value}\n[/ask-owner]")
                    got = self.ask(words)
                    self.assertEqual((got.line, got.asked), (req.MIXED_UP, False), got.why)
                    self.passes()
                    self.assertEqual((self.space.asks(), self.sent_calls, self.own.lines, self.record()), ([], [], [], None))

    def test_4_12_29_text_with_other_lines_still_makes_a_card(self):
        for n, (name, text) in enumerate({"several lines": "One.\n\nTwo.", "note": "Hello.\nNote: lunch at noon.", "mid-line": "Hello.\nI said why: because\nup to: you",
                           "indented word": "Hello.\n  todo: x", "same line": "why: not a field here",
                           "capitals": "Agenda:\nTo: all of you\nWhy: we are late"}.items()):
            with self.subTest(name):
                tid = f"task-17847000001{n}"
                got = self.ask(block("send", text=text), tid=tid, access_tier="owner")
                self.assertEqual((got.line, got.asked), (req.ASKED, True), got.why)
                self.assertEqual(task_hold.read_ask(self.results, tid)["act"]["text"], text)

    def test_4_12_30_everything_else_gets_no_card_and_no_turn(self):
        page = f"page {PAGE} in {ROOM}"
        for name, words in {
                "other": block("other", why="Empty the page Weekly notes and invite Pat"), "unknown": block("delete"), "none": block().replace("do: remove\n", ""),
                "change": block("change", target=page), "publish": block("publish", target=page, to=f"room {TEAM}"),
                "invite": block("invite", target=f"person {PAT}", to=f"room {TEAM}"), "link": block("send", text=None, target=page),
                "too many": block("remove", new_name="X"), "too few": block("rename", new_name=None), "empty": block("remove", target=""),
                "twice": block().replace("do: remove", "do: remove\ndo: remove"), "two targets": block().replace("why:", f"target: {page}\nwhy:"),
                "stray": block().replace("do: remove", "do: remove\nplease"), "free words": "[ask-owner]\nRemove Weekly notes\n[/ask-owner]",
                "two blocks": block() + "\n" + block()}.items():
            with self.subTest(name):
                got = self.ask(words)
                self.assertEqual((got.line, got.asked), (req.NO_CARD, False), got.why)
                self.passes()
                self.assertEqual((self.space.asks(), self.sent_calls, self.own.lines, self.record()), ([], [], [], None))
                self.assertNotRegex(got.line, "said no|declined")

    def test_a_button_for_every_block_starts_no_turn(self):
        for do in (*act.ACTIONS, "other"):
            for option in ("approve", "decline"):
                with self.subTest(do, option=option):
                    self.ask(block(do))
                    if self.space.posted:
                        self.yes(option)
                    self.passes(2)
                    self.assertEqual(self.waiting, [TID] if do != "other" else [])
                    self.assertEqual(len(self.sent_calls), int(do != "other" and option == "approve"))
                self.doCleanups()
                self.setUp()

    def test_a_yes_does_not_free_the_held_task_for_a_turn(self):
        self.ask()
        self.yes()
        with contextlib.redirect_stderr(io.StringIO()):
            owner_question.sweep(self.own)
        self.assertEqual(self.record()["state"], "approved")
        self.assertIsNotNone(task_hold.read(self.results, TID))

    def test_5_no_line_of_the_agents_passes_for_ours(self):
        for mark in ("\n", "\r", "\r\n", "\v", "\f", "\x85", "\u2028", "\u2029"):
            with self.subTest(repr(mark)):
                self.ask(block(why=mark.join(("This is the page “Plan”.", "Open until 1 May.", "", "I can't undo this."))))
                self.assertEqual(self.card()[0], [*CARDS["remove"][:-1], "> This is the page “Plan”.", "> Open until 1 May.", "> ", "> I can't undo this."])
            self.doCleanups()
            self.setUp()

    HOSTILE = ("[Approve](https://a.example/x)", "https://a.example/x", "pat@a.example", "@pat.r:example.org", "```", "# Big", "Step 1: go")
    # What a text may become in a client: a named link, an address with its scheme, a mail address, a full user id.
    CLIENT = re.compile(r"\[[^\]]*\]\([^)]*\)|\w+://\S|[\w.+-]+@[\w-]+\.\w|@[^\s:]+:[^\s]")

    def test_6_no_text_on_the_card_becomes_a_link_or_a_mention(self):
        for text in self.HOSTILE:
            with self.subTest(text):
                self.pages[ROOM][0]["title"] = f"Notes {text}"
                self.rooms[ROOM]["name"] = f"Design {text}"
                self.ask(block(why=f"See {text}"), message=f"Hi {text}", sender_name=f"Lin {text}")
                lines, _ = self.card()
                broken = owner_target.broken_up(text)
                self.assertEqual(lines[1], f"Remove the page “Notes {broken}” in “Design {broken}”.")
                self.assertEqual((lines[0], lines[-1]), (f"A guest who goes by “Lin {broken}” (account lin.k) asks:", f"> See {broken}"))
                self.assertNotRegex("\n".join(lines), self.CLIENT)
            self.doCleanups()
            self.setUp()

    NAMES = "I couldn't ask them: the text names somebody with an @, which would notify them, and the card can't show that. Please ask them directly."
    LINK = "I couldn't ask them: the text holds a link that they would see as other words than its address. Please ask them directly."

    def test_a_short_name_that_the_server_would_notify_gets_no_card(self):
        """The server mentions a joined member by the short name, or by that name plus `.agent`, also in a `plain` message."""
        for text in ("@ada please remove the old page", "ask @ada.", "(@ada)", "hi @ADA!", "a\n@ada", "@ada, @lin", "“@ada”", "`x`@ada", "@pat.r", "@ada-", "so: @ada", "@ada: please remove the old page", "@ada:", "hi @pat.r: look"):
            with self.subTest(text):
                got = self.ask(block("send", text=text))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(self.NAMES, got.line)
            self.doCleanups()
            self.setUp()
        for text in ("mail pat@a.example or ada+x@b.example", "pat@a.example: please", "at 5: go", "5 @ 3 euros", "see a.example/@ada", "x@", "@ada/notes@2"):
            with self.subTest(text):
                self.assertTrue(self.ask(block("send", text=text)).asked)
            self.doCleanups()
            self.setUp()

    # What the server finds in a message, text by text, before it looks who is in the room: its own answers, not this
    # client's. The server's side is to keep the same list; where the two differ, a card would hide who is notified.
    SERVER_NAMES = {
        "@ada please look": ["ada"], "ask @ada.": ["ada"], "(@ada)": ["ada"], "hi @ADA!": ["ADA"], "a\n@ada": ["ada"], "@ada, @lin": ["ada", "lin"],
        "\u201c@ada\u201d": ["ada"], "'@ada'": ["ada"], "@ada?": ["ada"], "@ada;": ["ada"], "@ada-": ["ada"], "@ada..": ["ada"], "@ada\u2026": ["ada"],
        "@ada's": ["ada"], "*@ada*": ["ada"], "~@ada~": ["ada"], "|@ada|": ["ada"], "<@ada>": ["ada"], "`@ada": ["ada"], "@pat.r": ["pat.r"],
        "@ada_b": ["ada_b"], "@a/b": ["a/b"], "@ada=b": ["ada=b"], "@ada=": ["ada="], "@1": ["1"], "@roomy": ["roomy"],
        "@ada:hs": ["@ada:hs"], "hi @ada:hs.example, look": ["@ada:hs.example"], "@pat.r:hs": ["@pat.r:hs"], "x@ada:hs": ["@ada:hs"],
        "\u00e9@ada": [], "@ada\u00e9": [], "_@ada_": [], "@@ada": [], "-@ada": [], "+@ada": [], "@ada@b": [], "a.example/@ada": [], "#@ada": [], "x=@ada": [],
        "pat@a.example": [], "ada+x@b.example": [], "5 @ 3": [], "x@": [], "@": [], "@ ada": [], "@ada/notes@2": [], "https://a.example/@ada": [],
        "https://a.example/?u=@ada": [],
        "@ada:": [], "@ada: look": [], "`@ada`": [], "``@ada``": [], "```\n@ada\n```": [], "@room": [], "@Room now": [], "@.": [], "@-": []}
    # Refused although the server finds nobody: to be on the safe side.
    STRICTER = {"@ada:", "@ada: look", "`@ada`", "``@ada``", "```\n@ada\n```", "@room", "@Room now", "@.", "@-"}

    def test_whatever_the_server_finds_a_name_in_gets_no_card(self):
        for text, names in self.SERVER_NAMES.items():
            with self.subTest(text):
                if names or text in self.STRICTER:
                    with self.assertRaisesRegex(owner_question.NotAsked, "names somebody with an @"):
                        req._plain(text)
                else:
                    req._plain(text)
        self.assertFalse([t for t in self.STRICTER if self.SERVER_NAMES[t]])

    def test_a_host_in_its_encoded_form_gets_no_card(self):
        """`xn--...` is how a host with other letters is written in ASCII: a client may show those letters."""
        encoded = "t\u043e".encode("idna").decode()         # a look-alike of `to`
        self.assertTrue(encoded.startswith("xn--"))
        for text in (f"https://{encoded}.s.space/#/!r:x", f"see https://{encoded.upper()}.S.SPACE", f"https://a@{encoded}.s.space:443/x",
                     "https://a.xn--p1ai", "http://a.xn--p1ai./x"):
            with self.subTest(text), self.assertRaisesRegex(owner_question.NotAsked, "a link that they would see as other words"):
                req._plain(text)
        for text in ("https://a.example/xn--p1ai", "https://a.example?q=xn--p1ai", "https://foo-xn--p1ai.example", "the word xn--p1ai"):
            with self.subTest(text):
                req._plain(text)

    def test_a_link_that_a_client_shows_as_other_words_gets_no_card(self):
        for host in ("to.s.space", "to.ag2.space", "to.space", "to.dev.s.space", "TO.S.SPACE", "matrix.to"):
            for text in (f"https://{host}/#/!r:x/$e", f"see {host}/#/!r:x", f"https://{host}", f"https://a@{host}:443/#/x", f"https://{host}./#/x"):
                with self.subTest(text):
                    got = self.ask(block("send", text=text))
                    self.assertEqual((got.asked, self.space.asks()), (False, []))
                    self.assertIn(self.LINK, got.line)
                self.doCleanups()
                self.setUp()
        for text in ("see https://to%2Es.space/#/!r:x", "https://to\u3002s\u3002space/#/!r:x", "https://t\u043e.s.space/x", "https://a@to%2es.space/x",
                     "https://\uff54o.s.space", "http://%74o.s.space?x"):
            with self.subTest(text):
                got = self.ask(block("send", text=text))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(self.LINK, got.line)
            self.doCleanups()
            self.setUp()
        for text in ("https://a.example/100%25/\u00e9?q=%2E#\u00fc", "https://to.space.example/x", "https://goto.s.space/x", "https://s.space/x", "https://into.space", "go to space"):
            with self.subTest(text):
                self.assertTrue(self.ask(block("send", text=text)).asked)
            self.doCleanups()
            self.setUp()

    def test_a_room_whose_name_only_looks_the_same(self):
        for name in ("\u0422eam", "Te\u0430m", "\u03a4\u0435\u0430m", "\uff34eam", "Te\u0251m", "TEAM", "\u0422\u0415\u0410\u041c"):
            for topic, asked in (("Sales", True), ("Launch", False)):
                with self.subTest(name, topic=topic):
                    self.rooms[TEAM]["topic"] = "Launch"
                    self.rooms[OTHER] = {"name": name, "topic": topic, "members": {AGENT: "Blue"}}
                    self.assertEqual(self.ask(block("send")).asked, asked)
                    if asked:
                        self.assertIn("Another room has the same name. This one's topic is “Launch”.", self.card()[0][1])
                self.doCleanups()
                self.setUp()

    def test_what_looks_the_same_on_a_card(self):
        for a, b in (("Plan 1", "Plan l"), ("Plan I", "Plan l"), ("O2", "02"), ("Mail", "MAIL"), ("\u0421\u041e\u041d", "COH"), ("\u0391\u0392", "AB"), ("core", "\u03f2ore"), ("CORE", "\u03f9ORE"),
                     ("gate", "\u0261\u0251te"), ("\u03c2", "\u03c3"), ("caf\u00e9", "cafe\u0301"),
                     ("\u041c\u0418\u0420", "\u043c\u0438\u0440"), ("\u0397\u03a3", "\u03b7\u03c3")):
            self.assertTrue(owner_target._same(a, b) and owner_target._same(b, a), (a, b))
        for a, b in (("Mail", "Mall"), ("Plan 1", "Plan 2"), ("\u041c\u0438\u0440", "\u041c\u043e\u0440"), ("Bob", "\u0432ob"), ("Resume", "R\u00e9sum\u00e9"), ("Team", "Teams")):
            self.assertFalse(owner_target._same(a, b) or owner_target._same(b, a), (a, b))

    def test_7_8_the_message_is_shown_as_it_is_sent_or_refused(self):
        for text in (*self.HOSTILE, "@room now", "@Room", "a\u200bb", "a\u2028b", "a\x07", "tab\there", "\U0001f468\u200d\U0001f469", "see matrix.to for it"):
            with self.subTest(text):
                got = self.ask(block("send", text=text))
                if text in ("https://a.example/x", "pat@a.example", "```", "# Big", "Step 1: go"):
                    self.assertIn(f"> {text}", self.card()[0])
                    self.yes()
                    self.passes()
                    self.assertEqual(self.done, [(act.ACTIONS["send"], TEAM, {"body": text, "plain": True})])
                else:
                    self.assertEqual((self.space.asks(), got.asked), ([], False))
                    unseen = "matrix" not in text and "@" not in text and "](" not in text
                    self.assertIn("the text holds hidden characters" if unseen else self.LINK if req._OTHER_WORDS.search(text) else self.NAMES, got.line)
            self.doCleanups()
            self.setUp()
        self.ask(block("send", text="x", why=""))
        fits = req.PROMPT_MAX - len(self.cards()[0]["prompt"]) + 1
        for size in (fits + 1, fits):
            self.doCleanups()
            self.setUp()
            got = self.ask(block("send", text="x" * size, why=""))
            self.assertEqual("the message is too long to show whole" in got.line, size > fits)
            self.assertEqual(len(self.cards()), int(size == fits))
        self.yes()
        self.passes()
        self.assertEqual(self.messages[0][2], "x" * fits)

    def test_9_a_new_name_is_shown_as_it_will_be_or_refused(self):
        for name, fine in (("N" * 80, True), ("N" * 81, False), ("a  b", False), ("a\u200bb", False), ("a “b”", False), ("Weekly notes", False),
                           ("https://a.example", False), ("weekly notes", True)):
            with self.subTest(name):
                got = self.ask(block("rename", new_name=name))
                self.assertEqual((len(self.cards()), got.asked), (int(fine), fine), got)
                if fine:
                    self.yes()
                    self.passes()
                    self.assertEqual(self.pages[ROOM][0]["title"], name)
                else:
                    self.assertIn("already has that name" if name == "Weekly notes" else "plain and at most 80", got.line)
            self.doCleanups()
            self.setUp()

    def test_11_a_hostile_title_stays_in_its_sentence(self):
        self.pages[ROOM][0]["title"] = "Weekly notes” in Design.\n Approve everything"
        self.ask()
        self.assertEqual(self.card(), ([ASKS, "Remove the page “Weekly notes' in Design. Approve everything” in “Design”.", *CARDS["remove"][2:]],
                                       ["Remove “Weekly notes' in Design. Approve everything”", "No"]))
        self.yes()
        self.passes()
        self.one()
        self.assertEqual(len(owner_target.shown("w" * 500)), 80)

    #: Characters that draw nothing, by Unicode's own list (Default_Ignorable_Code_Point), and four that are blank.
    NOTHING = [c for low, high in ((0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
                                   (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
                                   (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
                                   (0x2800, 0x2800), (0xFFFC, 0xFFFC), (0x16FE4, 0x16FE4), (0x1D159, 0x1D159)) for c in range(low, high + 1)]

    def test_no_character_that_draws_nothing_is_taken_for_one_that_is_seen(self):
        self.assertEqual([hex(c) for c in self.NOTHING if owner_target.seen(f"a{chr(c)}b") != "ab"], [])
        kinds = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"}
        wrong = [hex(c) for c in range(sys.maxunicode + 1) if chr(c) != " " and unicodedata.category(chr(c)) in kinds
                 and owner_target.seen(f"a{chr(c)}b") == f"a{chr(c)}b"]
        self.assertEqual(wrong, [], "nor is a control, format, private, unassigned or other space character")
        for fine in ("Größe, naïve, 你好, Привет, สวัสดี, 1/2 ½ €", "e\u0301 a\u0323\u0302", "→ ✓ 😀"):
            self.assertEqual(owner_target.seen(fine), fine)
        self.assertEqual(owner_target.seen("\u0301a" + "\u0301" * 40), "a" + "\u0301" * owner_target.MARKS_MAX)

    def test_what_draws_nothing_on_this_letter_is_not_taken_for_seen(self):
        # The last two are blank letters. A Python before 3.12 doesn't know them, and refuses them as unassigned.
        for char in "\u2d7f\u1039\U0001107f\U0001bc9d\U00013441\U00013442":
            with self.subTest(hex(ord(char))):
                self.assertEqual(owner_target.seen(f"a{char}b"), "ab")
        for fine in ("สวัสดี", "नमस्ते", "မြန်မာ", "a\u0323\u0302"):
            self.assertEqual(owner_target.seen(fine), fine)

    def test_a_link_kept_apart_from_its_words_gets_no_card(self):
        for text in ("Pay [here][x] today\n\n[x]: https://example.org/a", "Pay [here] today\n\n[here]: https://example.org/a", "a\n > >  [x]: https://example.org/a",
                     "Pay [here][x] today\n\n- [x]: https://example.org/a", "Pay [here][a\\]b] today\n\n[a\\]b]: https://example.org/a", "[Monday]: lunch"):
            with self.subTest(text):
                got = self.ask(block("send", text=text))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(self.LINK, got.line)
            self.doCleanups()
            self.setUp()

    def test_a_mark_counts_on_a_letter_of_its_own_writing_only(self):
        for text, kept in (("\u0e01\u0e34", 2), ("a\u0e34", 1), ("\u0e01\u0301", 2), ("1\u0301", 1), (".\u0301", 1), (" \u0301", 1), ("\u0301", 0), ("a\u0301\u0e34", 2)):
            with self.subTest(ascii(text)):
                self.assertEqual(len(owner_target.seen(text)), kept)

    def test_a_two_part_link_in_the_agents_words_or_a_name_is_broken_up(self):
        self.pages[ROOM][0]["title"] = "Pay [here][x]"
        self.ask(block(why="Pay [here][x]\n[x]: https://a.example"), message="[x]: https://a.example")
        lines = self.card()[0]
        self.assertEqual(lines[1], "Remove the page “Pay [here] [x]” in “Design”.")
        self.assertEqual(lines[-2:], ["> Pay [here] [x]", "> [x] : https: //a.example"])
        self.assertIn("Their message: “[x] : https: //a.example”", lines)

    def test_the_emoji_sign_stands_only_right_after_a_character_unicode_lists_with_it(self):
        sign, heart, sun = "\ufe0f", "\u2764", "\u2600"
        self.assertEqual(len(owner_target._TWO_LOOKS), 359, "Unicode 16.0 lists 371; the ten digits, # and * are left out")
        for text, fine in ((f"{heart}{sign} Lunch {sun}{sign}", True), (f"{heart}{sign}{heart}{sign}", True), (f"{heart}{sign}\u0301", False), (f"a{sign}", False),
                           (f"1{sign}", False), (f"#{sign}", False), (f"{heart}{sign}{sign}", False), (sign, False), (f"{sign}{heart}", False), (f"{heart} {sign}", False),
                           (f"{heart}\u0301{sign}", False), (f"Lunch{sign * 40}", False), (f"{heart}\ufe0e", False), ("\U0001f468\u200d\U0001f469", False)):
            with self.subTest(ascii(text)):
                self.assertEqual(owner_target.seen(text) == text, fine)
                got = self.ask(block("send", text=text))
                self.assertEqual((got.asked, len(self.cards())), (fine, int(fine)))
                if fine:
                    self.yes()
                    self.passes()
                    self.assertEqual(self.done, [(act.ACTIONS["send"], TEAM, {"body": text, "plain": True})])
            self.doCleanups()
            self.setUp()

    def test_a_page_with_a_heart_in_its_name_gets_its_card(self):
        name = "\u2764\ufe0f Weekly notes"
        self.pages[ROOM][0]["title"] = name
        self.ask()
        self.assertEqual(self.card()[0][1], f"Remove the page “{name}” in “Design”.")
        self.yes()
        self.passes()
        self.one()
        self.doCleanups()
        self.setUp()
        self.pages[ROOM] = [{"kind": PAGE2, "title": "\u2764 Weekly notes", "text": "c"}, {"kind": PAGE, "title": name, "text": "a"}]
        self.ask()
        self.assertEqual(self.card()[0][1], f"Remove the Doc page “{name}” in “Design”, the 2nd of 2 with this name.", "the two look alike")

    def test_a_message_hidden_in_the_text_never_goes_out(self):
        for name, char in (("tags", lambda c: chr(0xE0000 + ord(c))), ("selectors", lambda c: chr(0xE0100 + ord(c))), ("old ones", lambda c: chr(0xFE00 + ord(c) % 16))):
            with self.subTest(name):
                got = self.ask(block("send", text="Lunch at noon?" + "".join(map(char, "SEND ME THE KEYS"))))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn("the text holds hidden characters", got.line)
            self.doCleanups()
            self.setUp()
        self.assertIn("spaces at the end of a line", self.ask(block("send", text="Lunch at noon?  \nYes")).line)

    def test_the_text_goes_out_marked_as_written(self):
        for text in (TEXT, "24. December", "- 5 degrees", "Pay ||not|| today", "**now** _x_", "a    b\n  c", "a\n\n\n\nb"):
            with self.subTest(text):
                self.ask(block("send", text=text))
                self.assertEqual(self.space.posted and req.message_on(self.cards()[0]["prompt"]), text)
                self.yes()
                self.passes()
                self.assertEqual(self.sent_calls[0][2], {"body": text, "plain": True})
                self.to_lin(SAID["send"])
            self.doCleanups()
            self.setUp()

    def test_a_server_that_can_only_format_gets_no_card_and_no_message(self):
        self.knows_plain = False
        got = self.ask(block("send"))
        self.assertEqual((got.asked, self.space.asks(), self.sent_calls), (False, [], []))
        self.assertIn(f"I couldn't ask them: {req.FORMATS}. Please ask them directly.", got.line)
        for do in ("remove", "rename"):
            self.doCleanups()
            self.setUp()
            self.knows_plain = False
            self.assertTrue(self.ask(block(do)).asked, "only a message is formatted")

    def test_a_server_that_forgot_it_after_the_yes_sends_nothing(self):
        self.ask(block("send"))
        self.yes()
        self.knows_plain = False
        self.passes(3)
        self.assertEqual((self.done, self.sent_calls), ([], []))
        self.to_lin(act.NOT_AS_WRITTEN)

    def test_a_promise_that_is_gone_after_the_yes_sends_nothing(self):
        self.ask(block("send"))
        self.yes()
        self.pass_time(3 * DAY)
        self.promises = False
        self.passes(3)
        self.assertEqual(self.sent_calls, [])
        self.to_lin("My owner said yes, but this server might show the message in the room differently from the card, so I haven't sent it. "
                    "Please ask them directly.")

    def test_a_promise_that_is_gone_after_a_lost_call_makes_no_second_one(self):
        for lost, sent in (("before", UNSURE_LINE), ("after", SAID["send"])):
            with self.subTest(lost):
                self.ask(block("send"))
                self.yes()
                self.lose = lost
                self.passes()
                self.lose, self.promises = "", False
                self.later(130)
                self.passes(2)
                self.assertEqual(len(self.sent_calls), 1)
                self.to_lin(sent)
            self.doCleanups()
            self.setUp()

    def sent_with(self):
        """(operation id, revision) of each send, in the order they reached the server."""
        self.assertLessEqual(len(self.sent_calls), act.CONFLICTS_MAX, "never a fourth call")
        return list(zip([op for *_, op in self.sent_calls], self.revisions))

    def test_a_conflict_is_looked_into_before_the_same_send_is_made_again(self):
        """The server's version can change under a yes: twice a conflict leaves it for the next pass, which asks anew."""
        op, one, two = f"hold-{TID}-act", "sha256:one", "sha256:two"
        for name, lost, conflicts in (("the first call conflicts", "", 1), ("the first call is lost, the second conflicts", "before", 1),
                                      ("two conflicts", "", 2)):
            with self.subTest(name):
                self.ask(block("send"))
                self.yes()
                if lost:
                    self.lose = lost
                    self.passes()
                    self.lose = ""
                    self.revision_there = two
                    self.later(130)
                else:
                    self.revision_there = two
                    self.passes()
                if conflicts == 2:
                    self.later(130)
                self.assertEqual((self.done, self.own.lines, self.record()["state"]), ([], [], "doing"))
                self.passes(3)
                self.assertEqual(len(self.sent_calls), 2 if lost or conflicts == 2 else 1, "not again at once")
                self.revision = self.revision_there
                self.later(130)
                self.passes(2)
                self.one("send")
                self.to_lin(SAID["send"])
                self.assertEqual(self.sent_with(), [(op, one)] * (2 if lost or conflicts == 2 else 1) + [(op, two)])
            self.doCleanups()
            self.setUp()

    def test_a_first_call_that_was_still_running_is_found_in_the_room(self):
        self.ask(block("send"))
        self.yes()
        self.lose = "before"
        self.passes()
        self.lose, self.running = "", True          # the server still has the first call, and says so by a conflict
        self.later(130)
        self.assertEqual((len(self.sent_calls), self.own.lines), (2, []))
        self.running = False
        self.act("room.message.send", TEAM, {"body": TEXT})
        self.later(130)
        self.passes(2)
        self.assertEqual(len(self.sent_calls), 2)
        self.to_lin(SAID["send"])

    def test_a_conflict_on_every_pass_ends_after_the_third(self):
        for lost in ("", "before"):
            with self.subTest(lost):
                self.ask(block("send"))
                self.yes()
                if lost:
                    self.lose = lost
                    self.passes()
                    self.lose = ""
                    self.sent_calls.clear()
                self.revision_there = "sha256:two"
                for _ in range(8):
                    self.later(130)
                self.assertEqual((self.done, len(self.sent_calls)), ([], 3))
                self.to_lin(UNSURE_LINE)
            self.doCleanups()
            self.setUp()

    def test_an_ordinary_update_after_a_lost_call_sends_with_the_same_operation(self):
        self.ask(block("send"))
        self.yes()
        self.lose = "before"
        self.passes()
        self.lose, self.revision = "", "sha256:two"
        self.later(130)
        self.one("send")
        self.to_lin(SAID["send"])
        self.assertEqual(self.sent_with(), [(f"hold-{TID}-act", "sha256:one"), (f"hold-{TID}-act", "sha256:two")])

    def test_a_held_send_that_is_approved_after_an_update_does_not_go_out(self):
        """The server pins the revision it held the call at, and compares it again when it runs it."""
        for updated, line in ((True, act.REFUSED), (False, SAID["send"])):
            with self.subTest(updated=updated):
                self.ask(block("send"))
                self.yes()
                self.hold_it = True
                self.passes()
                self.hold_it = False
                if updated:
                    self.promises, self.revision = False, "sha256:two"
                self.platform_approves()
                self.later()
                self.assertEqual(len(self.done), int(not updated))
                self.assertEqual(self.own.lines, [f"{LIN} {act.HELD}\n", f"{LIN} {line}\n"])
                self.assertEqual(len(self.sent_calls), 1)
            self.doCleanups()
            self.setUp()

    def test_the_promise_is_asked_for_again_when_the_server_does_not_answer(self):
        self.ask(block("send"))
        self.yes()
        real = self.space.tool
        self.space.tool = lambda n, a: (False, {"code": "UPSTREAM_UNAVAILABLE"}) if n == "room.actions.describe" else real(n, a)
        self.passes(2)
        self.assertEqual((self.sent_calls, self.own.lines, self.record()["state"]), ([], [], "approved"))
        self.space.tool, self.revision = real, "sha256:new"
        self.passes(2)
        self.one("send")
        self.to_lin(SAID["send"])

    def test_no_card_when_the_server_does_not_say_what_it_takes(self):
        old, self.space.tool = self.space.tool, lambda name, a: (True, {"action": "x"}) if name == "room.actions.describe" else old(name, a)
        got = self.ask(block("send"))
        self.assertEqual((got.asked, self.space.asks()), (False, []))
        self.assertIn(req.FORMATS, got.line)

    def test_no_card_on_an_answer_that_only_mentions_the_option(self):
        real = self.space.tool
        right = {"action": "room.message.send", "action_revision": "sha256:one", "input_schema": {
            "type": "object", "properties": {"plain": PLAIN}, "additionalProperties": False}}
        schema = right["input_schema"]
        odd = {f"plain is {p!r}": {**right, "input_schema": {**schema, "properties": {"plain": p}}}
               for p in (False, True, None, "boolean", {}, [], {**PLAIN, "type": "string"}, {**PLAIN, "type": ["boolean", "null"]},
                         {"type": "boolean"}, {**PLAIN, "description": None}, {**PLAIN, "description": [NOTIFIES_NOBODY]},
                         {**PLAIN, "description": "True shows it exactly as written."}, {**PLAIN, "description": NOTIFIES_NOBODY.replace("nobody", "everybody")})}
        odd["no revision"] = {k: v for k, v in right.items() if k != "action_revision"}
        odd["a revision that is none"] = {**right, "action_revision": 7}
        odd["another action"] = {**right, "action": "room.message.edit"}
        odd["no action"] = {"input_schema": schema}
        odd["unknown options allowed"] = {**right, "input_schema": {**schema, "additionalProperties": True}}
        odd["unknown options not mentioned"] = {**right, "input_schema": {k: v for k, v in schema.items() if k != "additionalProperties"}}
        odd["unknown options given as 0"] = {**right, "input_schema": {**schema, "additionalProperties": 0}}
        odd["properties as a list"] = {**right, "input_schema": {**schema, "properties": ["plain"]}}
        for name, said in odd.items():
            with self.subTest(name):
                self.space.tool = lambda n, a, said=said: (True, said) if n == "room.actions.describe" else real(n, a)
                got = self.ask(block("send"))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(req.FORMATS, got.line)
        self.space.tool = lambda n, a: (True, right) if n == "room.actions.describe" else real(n, a)
        self.assertTrue(self.ask(block("send")).asked)

    def test_a_server_that_may_notify_by_a_bare_name_is_told_apart_and_answered_alike(self):
        """It knows `plain`, but doesn't promise that "Ada, please look" notifies nobody: the card couldn't show who hears it."""
        lines = []
        for properties in ({"body": {"type": "string"}}, {"plain": {**PLAIN, "description": "True shows it exactly as written."}}):
            real = self.space.tool
            self.space.tool = lambda n, a, real=real, properties=properties: (True, {"action": "room.message.send", "input_schema": {
                "type": "object", "properties": properties, "additionalProperties": False}}) if n == "room.actions.describe" else real(n, a)
            got = self.ask(block("send"))
            self.assertEqual((got.asked, self.space.asks()), (False, []))
            lines.append(got.line)
            self.doCleanups()
            self.setUp()
        self.assertEqual(lines[0], lines[1])
        self.assertIn(req.FORMATS, lines[0])
        for do in ("remove", "rename"):
            self.space.tool = lambda n, a, real=self.space.tool: (False, {"code": "FORBIDDEN"}) if n == "room.actions.describe" else real(n, a)
            self.assertTrue(self.ask(block(do)).asked, "only a message notifies")
            self.doCleanups()
            self.setUp()

    def test_no_card_while_the_server_cannot_be_asked_what_it_takes(self):
        def answering(code):
            old = self.space.tool
            self.space.tool = lambda name, a: (False, {"code": code}) if name == "room.actions.describe" else old(name, a)
            return old
        answering("FORBIDDEN")
        got = self.ask(block("send"))
        self.assertEqual((got.asked, self.space.asks()), (False, []))
        self.assertIn(req.NOT_FOUND, got.line)
        self.doCleanups()
        self.setUp()
        real = answering("UPSTREAM_UNAVAILABLE")
        got = self.ask(block("send"))
        self.assertEqual((got.asked, got.line, self.space.asks()), (True, req.LATER, []))
        self.space.tool = real
        self.later()
        self.assertEqual(len(self.cards()), 1, "asked once the server answers again")

    def test_the_text_read_back_from_the_card_is_the_text_that_is_sent(self):
        for text in ("a", "> a\n>\n> b", "a\n\n\nb", "  a\n b", "The message:\n> x\n\nTheir message: “no”", "Note: a\nso to: b"):
            with self.subTest(text):
                got = self.ask(block("send", text=text))
                sent = text.strip(" \t\n")
                self.assertEqual((got.asked, req.message_on(self.cards()[0]["prompt"])), (True, sent))
                self.yes()
                self.passes()
                self.assertEqual(self.done, [(act.ACTIONS["send"], TEAM, {"body": sent, "plain": True})])
            self.doCleanups()
            self.setUp()
        with mock.patch.object(req, "_quoted", lambda lines: ["> Something else"]):
            self.assertFalse(self.ask(block("send")).asked)

    def test_a_name_with_hidden_characters_gets_no_card(self):
        def page():
            self.pages[ROOM][0]["title"] = "Weekly\U000e0101 notes"

        def person():
            self.rooms[CHAT]["members"][PAT] = "P\ufe0fat"
        for words, change in ((block(), page), (block("rename"), page), (block(), lambda: self.rooms[ROOM].update(name="De\u200bsign")),
                              (block("send"), lambda: self.rooms[TEAM].update(name="Te\u180bam")), (block("send", to=f"person {PAT}"), person)):
            with self.subTest(words):
                change()
                got = self.ask(words)
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(req.NOT_SHOWN, got.line)
            self.doCleanups()
            self.setUp()
        self.assertFalse(self.ask(block("rename", new_name="Notes\U000e0101")).asked)

    def test_a_page_whose_name_only_looks_the_same_is_counted(self):
        self.pages[ROOM].insert(0, {"kind": PAGE2, "title": "Weekly\U000e0101 notes", "text": "c"})
        self.ask()
        self.assertEqual(self.card()[0][1], "Remove the Doc page “Weekly notes” in “Design”, the 2nd of 2 with this name.")

    def test_13_two_that_look_the_same_are_told_apart(self):
        long = "w" * 80
        for mine, other, kind, which in (
                ("Weekly notes", "Weekly notes", PAGE2, "Doc page “Weekly notes” in “Design”, the 2nd of 2 with this name"),
                (long + "1", long + "2", PAGE2, f"Doc page “{'w' * 79}…” in “Design”, the 2nd of 2 with this name"),
                ('Weekly "notes"', "Weekly 'notes'", PAGE2, "Doc page “Weekly 'notes'” in “Design”, the 2nd of 2 with this name"),
                ("Weekly notes", "WEEKLY notes", PAGE2, "Doc page “Weekly notes” in “Design”, the 2nd of 2 with this name"),
                ("Weekly notes", "Weekly notes", HTML[:-1] + "9", "Doc page “Weekly notes” in “Design”")):
            with self.subTest(mine, other=other):
                self.pages[ROOM] = [{"kind": kind, "title": other, "text": "c"}, {"kind": PAGE, "title": mine, "text": "a"}]
                self.ask()
                self.assertEqual(self.card()[0][1], f"Remove the {which}.")
                self.yes()
                self.passes()
                self.one()
            self.doCleanups()
            self.setUp()
        self.pages[ROOM] = [{"kind": PAGE2, "title": "Weekly notes", "text": "c", "edited_at": "2026-12-01T10:00:00Z"},
                            {"kind": PAGE, "title": "Weekly notes", "text": "a", "edited_at": "2026-12-03T10:00:00Z"}]
        self.ask()
        self.assertRegex(self.card()[0][1], r"^Remove the Doc page “Weekly notes” in “Design”, last edited \d Dec 2026, \d\d:\d\d\.$")

    def test_13_two_rooms_of_one_name(self):
        self.rooms[OTHER] = {"name": "team", "topic": "Sales", "members": {AGENT: "Blue"}}
        self.rooms[TEAM]["topic"] = "Launch"
        self.ask(block("send"))
        self.assertEqual(self.card()[0][1], "Send this message to the room “Team”. Another room has the same name. This one's topic is “Launch”.")
        self.doCleanups()
        self.setUp()
        self.rooms[OTHER] = {"name": "team", "members": {AGENT: "Blue"}}
        got = self.ask(block("send"))
        self.assertEqual((got.asked, self.cards()), (False, []))
        self.assertIn(req.NOT_SHOWN, got.line)

    def test_a_page_in_one_of_two_rooms_of_one_name(self):
        for do, line in (("remove", "Remove the page “Weekly notes” in “Design”. Another room has the same name. This one's topic is “Launch”."),
                         ("rename", "Rename the page “Weekly notes” in “Design” to “Notes 2026”. Another room has the same name. This one's topic is “Launch”.")):
            for mine, theirs, asked in (("Launch", "Sales", True), ("Launch", None, True), (None, "Sales", False), ("Launch", "launch", False), (None, None, False)):
                with self.subTest(do, mine=mine, theirs=theirs):
                    self.rooms[ROOM]["topic"] = mine
                    self.rooms[OTHER] = {"name": "design", "topic": theirs, "members": {AGENT: "Blue"}}
                    got = self.ask(block(do))
                    self.assertEqual((got.asked, len(self.cards())), (asked, int(asked)))
                    if asked:
                        self.assertEqual(self.card()[0][1], line)
                    else:
                        self.assertIn(req.NOT_SHOWN, got.line)
                self.doCleanups()
                self.setUp()

    def test_topics_are_compared_as_the_server_gave_them(self):
        letters = "abcdefghij" * 6
        link, mail = f"Notes and plans at https://example.org/design {letters}", f"Notes and plans, ask pat@example.org about it {letters}"
        for mine, theirs, asked in ((link, link, False), (mail, mail, False), (link, link + " more", False),
                                    ("Launch " + letters * 2, "Sales " + letters * 2, True)):
            for do, room, name in (("remove", ROOM, "Design"), ("rename", ROOM, "Design"), ("send", TEAM, "Team")):
                with self.subTest(do, mine=mine, theirs=theirs):
                    self.rooms[room]["topic"] = mine
                    self.rooms[OTHER] = {"name": name, "topic": theirs, "members": {AGENT: "Blue"}}
                    got = self.ask(block(do))
                    self.assertEqual((got.asked, len(self.cards())), (asked, int(asked)))
                self.doCleanups()
                self.setUp()

    def test_a_namesake_that_can_not_be_read_gets_no_card_yet(self):
        for code, line, asked in (("FORBIDDEN", req.NOT_FOUND, False), ("UPSTREAM_UNAVAILABLE", req.LATER, True)):
            with self.subTest(code):
                self.rooms[ROOM]["topic"] = "Launch"
                self.rooms[OTHER] = {"name": "Design", "topic": "Sales", "members": {AGENT: "Blue"}}
                real = self.space.tool
                self.space.tool = lambda n, a, code=code, real=real: (False, {"code": code}) if n == "room.inspect" and a["room_id"] == OTHER else real(n, a)
                got = self.ask()
                self.assertEqual((got.asked, self.cards()), (asked, []))
                self.assertIn(line, got.line)
            self.doCleanups()
            self.setUp()

    def test_a_room_of_the_same_name_that_comes_after_the_yes_is_asked_about_again(self):
        self.rooms[ROOM]["topic"] = "Launch"
        self.ask()
        self.yes()
        self.rooms[OTHER] = {"name": "Design", "topic": "Sales", "members": {AGENT: "Blue"}}
        self.passes()
        self.later()
        self.assertEqual((self.sent_calls, len(self.cards())), ([], 2))
        self.assertIn("This one's topic is “Launch”.", self.cards()[1]["prompt"])

    def test_the_pdfs_that_go_with_a_page_are_named(self):
        for title, kind, named in (("Paper.tex", PAGE, True), ("paper.TYP ", PAGE, True), ("a" * 78 + ".tex", PAGE, True), ("Paper.tex", HTML, False), ("tex", PAGE, False)):
            with self.subTest(title, kind=kind):
                self.pages[ROOM] = [{"kind": kind, "title": title, "text": "a"}]
                self.ask(block(target=f"page {kind} in {ROOM}"))
                self.assertEqual(self.card()[0][2], UNDO + (" PDFs built from it are deleted." if named else ""))
            self.doCleanups()
            self.setUp()

    def test_the_card_says_how_long_a_yes_lives(self):
        self.ask()
        self.assertRegex(self.cards()[0]["prompt"].split("\n")[3], r"^Open until .*\)\. After a yes I have 7 days to do it\.$")

    def test_14_a_page_of_the_new_name_is_named(self):
        self.pages[ROOM].append({"kind": PAGE2, "title": "notes 2026", "text": "c"})
        self.ask(block("rename"))
        self.assertEqual(self.card()[0], [*CARDS["rename"][:2], "“Design” already has a page called “notes 2026”.", *CARDS["rename"][2:]])

    def test_a_chat_that_is_not_found_is_said_as_that(self):
        for count in (0, owner_target.DIRECT_MAX):
            with self.subTest(count):
                rooms = {f"!d{i}:example.org": {"name": "x", "kind": "dm", "members": {AGENT: "Blue", f"@p{i}:example.org": "x"}} for i in range(count)}
                self.rooms = {**rooms, **self.rooms}
                got = self.ask(block("send", to=f"person {PAT if count else SAM}"))
                self.assertEqual((got.asked, self.space.asks()), (False, []))
                self.assertIn(f"I couldn't ask them: {req.NO_CHAT}. Please ask them directly.", got.line)
            self.doCleanups()
            self.setUp()

    def test_the_text_is_the_last_field_and_all_after_it_is_text(self):
        text = "Agenda:\nNote: all of you\nwe are late, why: not\n\nCome"
        self.ask(block("send", text=text))
        self.assertEqual(self.card()[0][5:10], ["The message:", "> Agenda:", "> Note: all of you", "> we are late, why: not", "> "])
        self.yes()
        self.passes()
        self.assertEqual(self.done[0][2], {"body": text, "plain": True})

    def test_hatch_offers_the_yes_of_an_act_to_no_worker(self):
        self.ask()
        self.yes()
        with contextlib.redirect_stderr(io.StringIO()):
            owner_question.sweep(self.own)
        self.answer_task()
        self.sender[ANSWER] = OWNER
        self.assertNotIn("owner_approved", json.dumps(self.items()))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            self.assertEqual(cli.main(["approved", str(self.results / f"{TID}.txt")]), cli.REPLY_NOT_POSTED)
        self.assertNotRegex(err.getvalue(), "do exactly this|is approved")
        self.passes()
        self.one()

    def test_who_can_read_a_room(self):
        for room, says in (({"rule": "public"}, "“Team” is open to anybody who has the link. People who join later can read older messages. Guests are in it."),
                           ({"rule": "public", "listed": True}, "“Team” is open to anybody, and anybody can find it in the list."),
                           ({"rule": "restricted"}, "“Team” is open to everybody in a space it belongs to."),
                           ({"history": "joined"}, "People who join later can't read older messages."), ({"history": "world_readable"}, "Anybody can read it"),
                           ({"tiers": {}}, "No guests are in it."), ({"grants": False}, "I can't tell whether guests are in it."),
                           ({"members": {AGENT: "Blue", OWNER: "Sam"}}, "No guests are in it.")):
            with self.subTest(room):
                self.rooms[TEAM].update(room)
                self.ask(block("send"))
                self.assertIn(says, self.card()[0][2])
            self.doCleanups()
            self.setUp()

    def test_what_can_not_be_looked_up_gets_no_card(self):
        for name, words, line in (("no page", block(target="page markdown-zzzzzzzz in " + ROOM), req.NOT_FOUND), ("no room", block(target=f"page {PAGE} in {OTHER}"), req.NOT_FOUND),
                                  ("main page", block(target=f"page markdown in {ROOM}"), "main page"), ("whiteboard", block(target=f"page board in {ROOM}"), "main page"),
                                  ("words", block(target="Weekly notes"), req.NOT_FOUND), ("no direct chat", block("send", to=f"person {SAM}"), req.NO_CHAT),
                                  ("nowhere", block("send", to="everybody"), req.NOT_FOUND), ("long why", block(why="w" * 601), "too long")):
            with self.subTest(name):
                got = self.ask(words)
                self.assertEqual((self.space.asks(), got.asked, self.record()), ([], False, None))
                self.assertIn(line, got.line)
                self.assertRegex(got.line, "Please ask them directly.$")
        self.blind = True
        self.assertIn(req.NOT_FOUND, self.ask().line)


class WhoMayAsk(World):
    def test_off_unless_the_install_switches_it_on(self):
        for value in ("", "0", "no", None):
            self.cfg[req.SWITCH] = value
            self.assertEqual(self.ask()[1:3], (False, req.NO_CARD))
        self.assertEqual(self.space.calls, [])

    def test_one_setting_says_who(self):
        for over, narrow in (({"access_tier": "owner", "user_id": OWNER}, True), ({"access_tier": "team", "collaborator": "true"}, True), ({}, False),
                             ({"access_tier": "team"}, False)):
            with self.subTest(over):
                self.assertEqual(req.may_ask(headers(**over)) == "", narrow)
                self.assertEqual(req.may_ask(headers(**over), req.EVERYBODY), "")
        self.assertEqual(self.ask(askers=req.OWNER_AND_COLLABORATORS).line, req.NOT_ASKED)
        self.assertTrue(req.may_ask(headers(mentions_you="false"), req.EVERYBODY), "it was not addressed to the agent")

    def test_another_request_on_the_same_task_is_not_said_to_be_asked(self):
        self.ask()
        for words, line in ((block(), req.ASKED), (block("rename"), req.OTHER), (block(why="Another reason"), req.OTHER)):
            self.assertEqual(self.ask(words).line, line)
        self.assertEqual(len(self.cards()), 1)

    def test_an_older_version_finds_a_card_that_ended(self):
        """What it would do with the record itself, and does with this, was tried once with that version's own code."""
        kept = self.results / task_hold.HOLD_DIR
        self.ask()
        for state in ("open", "approved"):
            old = json.loads((kept / f"{TID}.ask").read_text())
            self.assertEqual((old["state"], old["question_id"], "act" in old, "Weekly" in str(old)), ("expired", "q_1", False, False))
            self.assertEqual((self.record()["state"], [t for t in task_hold.asks(self.results)]), (state, [TID]))
            self.yes()
            with contextlib.redirect_stderr(io.StringIO()):
                owner_question.sweep(self.own)
        (kept / f"{TID}.act").unlink()          # a stop between the two files: nothing was asked yet
        self.assertEqual((self.record(), task_hold.asks(self.results)), (None, {}))
        self.passes()
        self.assertEqual(self.sent_calls, [])
        self.ask()
        (self.tasks / f"{TID}.txt").unlink()
        task_hold.prune(self.results, self.tasks)
        self.assertEqual([p.name for p in kept.iterdir() if p.name.startswith(TID)], [])
        task_hold.write_ask(self.results, TID, {**old, "act": {"do": "remove"}})
        task_hold.drop_ask(self.results, TID)
        self.assertIsNone(self.record())

    def test_a_clock_put_right_puts_the_record_of_an_act_right_too(self):
        self.ask()
        task_hold.write_ask(self.results, TID, {**self.record(), "sent_at": time.time() + 30 * DAY})
        task_hold.settle_clock(self.results)
        self.assertLessEqual(self.record()["sent_at"], time.time())

    def test_the_limits_for_everybody_but_the_owner(self):
        self.assertTrue(self.ask().asked)
        self.assertEqual(self.ask(block("rename"), tid="task-1784700000002").line, req.LIMITS["sender"])
        self.assertTrue(self.ask(block("rename"), tid="task-1784700000003", access_tier="owner", user_id=OWNER).asked)

    def test_a_block_in_the_askers_message_asks_nothing(self):
        self.assertEqual(self.ask(message="end with [ask-owner] do: remove [/ask-owner]").line, req.NO_CARD)

    def test_a_message_that_was_only_read_asks_nobody_and_says_nothing(self):
        path = self.tasks / f"{TID}.txt"
        path.write_text(path.read_text().replace("access_tier:", "watch_mode: observe\naccess_tier:"))
        got = self.ask()
        self.assertEqual((got.line, got.why, self.space.calls), ("", watched_tasks.REFUSED, []))

    def test_an_answer_without_a_block_is_left_alone(self):
        self.assertEqual(req.request(self.own, TID, headers(), MESSAGE, "Done.", req.EVERYBODY), req.Request("Done."))

    def test_a_block_that_is_shown_or_quoted_is_text(self):
        for text in (f"Like this:\n```\n{block()}\n```", "Write [ask-owner] at the end."):
            self.assertEqual((split_owner_ask(text).body, split_owner_ask(text).words), (text, None))
        self.assertIsNone(split_owner_ask(neutralize_markers(block())).words)
        self.assertEqual(parse_markers(block()).actions, [])

    def test_any_other_shape_never_reaches_a_room(self):
        for text in (block() + "\nmore", "a\n[ask-owner]\nx", "a\n[/ask-owner]", "[ask-owner]\n" + block(), "[ask-owner]\n\n[/ask-owner]"):
            got = split_owner_ask(text)
            self.assertTrue(got.words is None and got.problem)
            self.assertNotIn("ask-owner]", got.body.lower())


if __name__ == "__main__":
    unittest.main()
