#!/usr/bin/env python3
"""The owner's DM works the same whether its room id names a server (`!local:server`) or, as in Matrix
room version 12, is `!` and 43 characters with no server. The gateway refused the second kind, so the
owner's cards and unaddressed notes were held for good while ordinary chat went on.

For each kind of id:
  a) an unaddressed note and a card each reach the owner's DM, once
  b) after a restart the DM is read back from disk; a note waits until the gateway can be asked who is in
     it, then goes there
  c) a third member, or a member list that cannot be read, holds both
  d) a private review goes to the DM; a new review room of that kind is taken and remembered. Once anyone else
     is shown in the DM, even in part of a list, it goes to a new room; while nobody can say who is in the DM it
     waits, also when it was tried before
  e) a record saved for another agent or another gateway names no DM
  f) a saved DM without its private mark is not used
An id without a server is never believed for its shape: a remembered review room of that kind also needs
its private mark, its owner and its binding to this agent and gateway. It is refused when it is cut, too
long, or is or holds a known credential, wherever it comes from.

Run: python3 tests/gateway-owner-dm-room-version-12.test.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "owner_dm_private", Path(__file__).resolve().parent / "gateway-owner-dm-must-be-private.test.py")
base = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(base)
AGENT, OWNER, DM = base.AGENT, base.OWNER, base.DM

sys.path.insert(0, str(base.REPO / "src"))
from hitl import manager as hm, schema as hs  # noqa: E402

# Synthetic: the length and characters of a room version 12 id, not a real one.
V12 = "!Synth3tic_v12-RoomId0123456789abcdefABCDEFg"
V12_NEW = "!Synth3tic_v12-Another0123456789abcdefABCDEF"
ELSE = "@else:example.org"


def refused(words, status=403):
    err = urllib.error.HTTPError("https://gw.invalid/v1/room", status, "Forbidden", {}, None)
    err.sparrow_body = io.BytesIO(words if isinstance(words, bytes) else json.dumps({"error": words}).encode())
    return err


def listing(*members):
    return {"members": [{"user_id": m} for m in members]}


class Gateway(base.Gateway):
    def __init__(self, room, created=base.CREATED):
        super().__init__(room)
        self.members[room] = [AGENT, OWNER]
        self.members[created] = [AGENT]
        self.created, self.creates, self.down = created, 0, False
        self.lists, self.reads, self.lose_next_answer = [], 0, False

    def req(self, method, path, payload=None, timeout=None, **kw):
        if self.down:
            raise OSError("gateway unreachable")
        if (payload or {}).get("op") == "create":
            self.creates += 1
            return {"ok": True, "room_id": self.created}
        if (payload or {}).get("op") == "members":
            self.reads += 1
            if self.lists:  # the last one stands for every later read
                answer = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        if (payload or {}).get("op") == "message" and self.lose_next_answer:
            self.lose_next_answer = False
            raise TimeoutError("no answer")
        return super().req(method, path, payload, timeout, **kw)


class OwnerDmNamingItsServer(unittest.TestCase):
    room, created = DM, base.CREATED

    def start(self, room, created=base.CREATED):
        ws, gw = base.workspace(), Gateway(room, created)
        return ws, gw, base.load(ws, gw)

    def card(self, mod, ws):
        hm.HitlManager(hm.HitlStore(hm.default_store(ws))).create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="answer me", guard="g1",
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))
        mod._hitl_backoff_reset()
        return mod._project_hitl(log=lambda *_a: None)

    def test_a_note_and_a_card_arrive_once(self):
        room = self.room
        ws, gw, mod = self.start(room)
        self.assertFalse(base.drain(mod, ws, "proactive-note-1.txt"), "the note is sent, not held")
        self.assertEqual(self.card(mod, ws), 1)
        mod._post_proactive()
        mod._project_hitl(log=lambda *_a: None)
        self.assertEqual([p["room_id"] for p in gw.posts], [room, room])
        self.assertEqual([hs.WIRE_FIELD in (p.get("extra_content") or {}) for p in gw.posts], [False, True])

    def test_a_restart_keeps_the_dm(self):
        room = self.room
        ws, gw, mod = self.start(room)
        mod.refresh_routing(force=True)
        again = base.load(ws, gw)
        gw.down = True
        self.assertEqual(again.proactive_room(), room, "read back from disk with the gateway away")
        self.assertTrue(base.drain(again, ws, "proactive-note-2.txt"), "nothing is sent unchecked")
        gw.down = False
        again._hold_backoff_reset()
        again._HITL_OWNER["bad_at"] = None  # stands in for the wait before the owner is asked for again
        self.assertFalse(base.drain(again, ws, "proactive-note-2.txt"))
        self.assertEqual([p["room_id"] for p in gw.posts], [room])

    def test_a_room_not_shown_to_be_private_gets_nothing(self):
        room = self.room
        for case in ("someone else is in it", "its members cannot be read"):
            with self.subTest(case):
                ws, gw, mod = self.start(room)
                if case == "someone else is in it":
                    gw.members[room].append(ELSE)
                else:
                    gw.unreadable.add(room)
                self.assertTrue(base.drain(mod, ws, "proactive-note-3.txt"))
                self.assertEqual((self.card(mod, ws), gw.posts, mod.proactive_room()), (0, [], ""))

    def test_someone_joining_after_the_dm_was_read_stops_the_next_send(self):
        room = self.room
        ws, gw, mod = self.start(room)
        mod.refresh_routing(force=True)
        gw.members[room].append(ELSE)
        self.assertTrue(base.drain(mod, ws, "proactive-note-4.txt"))
        self.assertEqual((self.card(mod, ws), gw.posts), (0, []))

    def test_private_reviews(self):
        room, created = self.room, self.created
        _ws, gw, mod = self.start(room, created)
        mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
        mod._gateway_owner()
        self.assertEqual(mod._owner_review_dm(OWNER), room, "the DM itself, no second room")
        gw.members[room].append(ELSE)
        mod._gateway_owner()
        self.assertEqual(mod._owner_review_dm(OWNER), created, "a new room once someone else is in the DM")
        self.assertEqual(mod._known_review_dm(OWNER), created, "which is remembered")
        self.assertEqual((mod._owner_review_dm(OWNER), gw.creates), (created, 1), "so no further room is made")

    def review(self, says="routed output"):
        """A DM that is the remembered review room, and one pass over a result that is withheld for its owner."""
        ws, gw, mod = self.start(self.room, self.created)
        (ws / "tasks").mkdir()
        (ws / "tasks" / "task-1.txt").write_text("id: task-1\nsource: ag2space\nchannel_id: !shared:example.org\n"
                                                 "task: hello\naccess_tier: team\n")
        body = f"[channel: !elsewhere:example.org]\n{says}\n"
        mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
        mod._cache_review_room(OWNER, self.room, {})

        def scan():
            gw.reads = 0
            return mod._guarded_result_body("task-1", body)[0]

        def record():
            return json.loads(mod.team_result_guard.withheld_review_artifact(mod._STATE, "task-1", body).read_text())
        return gw, mod, scan, record

    def went_to(self, gw):
        return list(dict.fromkeys(p["room_id"] for p in gw.posts))

    def test_a_review_never_goes_where_anyone_else_is_shown(self):
        whole, third = listing(AGENT, OWNER), listing(AGENT, OWNER, ELSE)
        for name, lists in {
                "a whole list": [third], "a list that says there is more": [{**third, "has_more": True}],
                "a total above its rows": [{**third, "total": 4}],
                "shown once, then no read works": [third, OSError("gateway unreachable")],
                "shown once, then an error answer": [third, {"error": "not supported"}],
                "shown once, then not": [third, whole]}.items():
            with self.subTest(name):
                gw, _mod, scan, _record = self.review()
                gw.lists = lists
                self.assertEqual(scan(), "[no-send]")
                self.assertEqual((self.went_to(gw), gw.creates, gw.reads), ([self.created], 1, 1))

    def test_a_review_waits_while_nobody_can_say_who_is_in_its_room(self):
        whole, third = listing(AGENT, OWNER), listing(AGENT, OWNER, ELSE)
        for name, unclear in {
                "someone may be on the next page": {**whole, "next_batch": "p2"}, "a total above its rows": {**whole, "total": 3},
                "no read works": OSError("gateway unreachable"), "an error answer": {"error": "not supported"},
                "an empty list": listing(), "a list of only the owner": listing(OWNER)}.items():
            for tried in (False, True):
                for then, answer in (("only the two", whole), ("someone else", third)):
                    with self.subTest(name, tried=tried, then=then):
                        gw, mod, scan, record = self.review()
                        if tried:
                            gw.lose_next_answer = True
                            self.assertIsNone(scan(), "premise: a send with no answer is tried again")
                            self.assertIn("maybe_in_room", record())
                        gw.lists = [unclear]
                        for _ in range(3):
                            self.assertIsNone(scan(), "the result is kept")
                            self.assertEqual((gw.posts, gw.creates, gw.reads, record()["status"], mod._load_lost_replies()),
                                             ([], 0, 1, "pending_dm", {}))
                        gw.lists = [answer]
                        self.assertEqual(scan(), "[no-send]")
                        if then == "only the two":
                            self.assertEqual((self.went_to(gw), gw.creates), ([self.room], 0))
                        elif tried:  # it may stand in the old room, so no second one gets it
                            self.assertEqual((gw.posts, gw.creates, record()["dm_unconfirmed"]), ([], 0, True))
                        else:
                            self.assertEqual((self.went_to(gw), gw.creates), ([self.created], 1))

    def test_a_review_leaves_a_room_the_agent_is_no_longer_in(self):
        """The room refuses the members read too: after its tries a new room, never a wait without end."""
        for tried in (False, True):
            with self.subTest(tried=tried):
                gw, mod, scan, record = self.review()
                if tried:
                    gw.lose_next_answer = True
                    self.assertIsNone(scan(), "premise: it may stand in the old room")
                gw.lists = [refused("members read failed (HTTP 403)")]
                clock = [1000.0]
                with mock.patch.object(mod.time, "monotonic", lambda: clock[0]):
                    for _ in range(4):
                        self.assertIsNone(scan())
                        self.assertEqual((gw.posts, gw.creates), ([], 0))
                        clock[0] += 60
                    self.assertEqual(scan(), "[no-send]")
                if tried:
                    self.assertEqual((gw.posts, gw.creates, record()["dm_unconfirmed"]), ([], 0, True))
                else:
                    self.assertEqual((self.went_to(gw), gw.creates), ([self.created], 1))

    def test_another_refusal_of_the_members_read_only_waits(self):
        gw, mod, scan, _record = self.review()
        clock = [1000.0]
        for answer in (refused("Invalid access token"), refused("members read failed (HTTP 502)"),
                       refused("members read failed (HTTP 403)", 502), refused(b"<html>edge</html>")):
            gw.lists = [answer]
            with mock.patch.object(mod.time, "monotonic", lambda: clock[0]):
                for _ in range(8):
                    self.assertIsNone(scan())
                    clock[0] += 60
            self.assertFalse(mod._agent_not_in_room(answer))
        self.assertEqual((gw.posts, gw.creates), ([], 0))

    def test_every_part_of_a_long_review_is_sent_only_while_its_room_is_private(self):
        """Two parts that hold the result, between a heading and the question; each part is checked for itself."""
        whole = listing(AGENT, OWNER)
        long = "a" * 12000 + "SECOND"
        for name, answer, then in (("someone joined", listing(AGENT, OWNER, ELSE), whole),
                                   ("nobody can say", OSError("gateway unreachable"), whole),
                                   ("the agent left", refused("members read failed (HTTP 403)"), whole)):
            with self.subTest(name):
                gw, mod, scan, record = self.review(long)
                gw.lists = [whole, whole, answer]
                got = scan()
                self.assertEqual((len(gw.posts), "SECOND" in str(gw.posts)), (2, False))
                self.assertEqual(self.went_to(gw), [self.room])
                gw.lists = [then]
                if name == "someone joined":
                    self.assertEqual((got, gw.creates, record()["dm_unconfirmed"]), ("[no-send]", 0, True))
                    scan()
                    self.assertEqual(len(gw.posts), 2, "settled: nothing more is sent")
                elif name == "nobody can say":
                    self.assertIsNone(got)
                    self.assertEqual(scan(), "[no-send]")
                    self.assertIn("SECOND", str(gw.posts))
                    self.assertEqual((self.went_to(gw), gw.creates), ([self.room], 0))
                else:
                    gw.lists, clock = [answer], [mod.time.monotonic()]
                    with mock.patch.object(mod.time, "monotonic", lambda: clock[0]):
                        for _ in range(8):
                            clock[0] += 60
                            got = got or scan()
                    self.assertEqual((got, record()["dm_unconfirmed"]), ("[no-send]", True))
                    self.assertEqual((self.went_to(gw), "SECOND" in str(gw.posts)), ([self.room], False))

    def test_a_review_never_waits_for_another_room_while_the_dm_is_private(self):
        """So a wait means that the DM can't be checked either, and a note about it could not be sent."""
        gw, mod, scan, _record = self.review()
        mod._cache_review_room(OWNER, self.created, {})
        read = mod._dm_members
        with mock.patch.object(mod, "_dm_members", lambda room, *a: (
                read(room, *a) if room == self.room else (mod.NOT_READ, "gateway unreachable"))):
            self.assertEqual(scan(), "[no-send]")
        self.assertEqual((self.went_to(gw), gw.creates), ([self.room], 0))

    def test_a_review_room_whose_owner_has_not_joined_yet_is_still_used(self):
        gw, _mod, scan, _record = self.review()
        gw.lists = [listing(AGENT)]
        self.assertEqual(scan(), "[no-send]")
        self.assertEqual((self.went_to(gw), gw.creates), ([self.room], 0))

    def test_a_saved_dm_needs_its_private_mark(self):
        room = self.room
        _ws, _gw, mod = self.start(room)
        for marked in (False, True):
            with self.subTest(marked=marked):
                mod._routing_file().write_text(json.dumps(mod._routing_record(AGENT, mod.URL, room, private=marked)))
                mod._ROUTING.update(owner_dm="", persisted="")
                mod._load_routing()
                self.assertEqual(mod._ROUTING["owner_dm"], room if marked else "")

    def test_a_record_of_another_agent_or_gateway_names_no_dm(self):
        room = self.room
        _ws, _gw, mod = self.start(room)
        for agent, url in (("@other:example.org", mod.URL), (AGENT, "http://127.0.0.1:8")):
            with self.subTest(agent=agent, url=url):
                mod._routing_file().write_text(json.dumps(mod._routing_record(agent, url, room, private=True)))
                mod._ROUTING.update(owner_dm="", persisted="")
                mod._load_routing()
                self.assertEqual(mod._ROUTING["owner_dm"], "")


class OwnerDmNamingNoServer(OwnerDmNamingItsServer):
    room, created = V12, V12_NEW

    def remember(self, mod, room, **changed):
        """A remembered review room, as the gateway wrote it but for `changed`."""
        mod._cache_review_room(OWNER, room, {})
        mod._WITHHELD_DM_CACHE.write_text(json.dumps({**json.loads(mod._WITHHELD_DM_CACHE.read_text()), **changed}))
        return mod._known_review_dm(OWNER)

    def test_a_remembered_review_room_needs_its_mark_its_owner_and_its_connection(self):
        _ws, _gw, mod = self.start(V12)
        mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.remember(mod, V12), V12)
        for changed in ({"private": False}, {"owner": ELSE}, {"binding": ""}, {"binding": None},
                        {"binding": mod.gateway_instance.binding_digest("@other:example.org", mod.URL)},
                        {"binding": mod.gateway_instance.binding_digest(AGENT, "http://127.0.0.1:8")}):
            with self.subTest(changed):
                self.assertEqual(self.remember(mod, V12, **changed), "")

    def test_an_install_that_never_saved_a_dm_opens_one_review_room(self):
        _ws, gw, mod = self.start("", V12_NEW)
        mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
        key = base.workspace() / "keys" / "binding.key"
        patched = mock.patch.object(mod.gateway_instance, "binding_key_path", lambda: key)
        patched.start()
        self.addCleanup(patched.stop)
        self.assertEqual(mod.gateway_instance.binding_digest(AGENT, mod.URL), "", "premise: no key yet")
        self.assertEqual([mod._owner_review_dm(OWNER) for _ in range(2)], [V12_NEW, V12_NEW])
        self.assertEqual(gw.creates, 1)

    def test_the_shape_alone_never_makes_a_dm(self):
        """The server names no DM: an id of the right shape in an unmarked or unbound record, or a queued
        note's own address, is not taken for the owner's DM."""
        ws, gw, mod = self.start("")
        gw.members[V12] = [AGENT]
        mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
        mod._routing_file().write_text(json.dumps({"identity": AGENT, "owner_dm": V12, "private": True}))
        mod._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": V12, "private": True}))
        self.assertTrue(base.drain(mod, ws, "proactive-note-6.txt"))
        self.assertEqual((self.card(mod, ws), gw.posts, mod.proactive_room()), (0, [], ""))
        self.assertEqual(mod._known_review_dm(OWNER), "")

    def test_no_path_takes_a_known_credential_for_a_room(self):
        secret = "Gk4" * 14 + "x"
        for name, known, room in (("is one", secret, "!" + secret), ("holds one", V12[5:30], V12)):
            with self.subTest(name):
                _ws, _gw, mod = self.start(room, created=room)
                mod._WITHHELD_DM_CACHE.parent.mkdir(parents=True, exist_ok=True)
                self.assertEqual(self.remember(mod, room), room, "premise: taken before it is known as a credential")
                mod._routing_file().write_text(json.dumps(mod._routing_record(AGENT, mod.URL, room, private=True)))
                self.addCleanup(setattr, mod.diagnostics, "REGISTRY", mod.diagnostics.REGISTRY)
                mod.diagnostics.REGISTRY = type(mod.diagnostics.REGISTRY)()
                mod.diagnostics.register_secret(known)
                self.assertEqual(mod._registry_owner(), (OWNER, ""), "named by the server")
                self.assertEqual(mod._routing_record(AGENT, mod.URL, room)["owner_dm"], "", "saved")
                mod._ROUTING.update(owner_dm="", persisted="")
                mod._load_routing()
                self.assertEqual(mod._ROUTING["owner_dm"], "", "read back")
                self.assertEqual(mod._known_review_dm(OWNER), "", "remembered for reviews")
                with self.assertRaises(RuntimeError, msg="made for reviews"):
                    mod._owner_review_dm(OWNER)

    def test_what_is_not_a_whole_room_id_is_refused(self):
        credential = "Gk4" * 14 + "x"  # 43 characters: with "!" it has the shape of a room id
        for name, room, secret in (("cut", V12[:-1], ""), ("too long", V12 + "a", ""), ("no sign", V12[1:], ""),
                                   ("a credential", "!" + credential, credential),
                                   ("a piece of one", "!" + credential, "p" + credential + "q"),
                                   ("holding one", V12, V12[5:30])):
            with self.subTest(name):
                ws, gw, mod = self.start(room)
                registry = type(mod.diagnostics.REGISTRY)()
                self.addCleanup(setattr, mod.diagnostics, "REGISTRY", mod.diagnostics.REGISTRY)
                mod.diagnostics.REGISTRY = registry
                if secret:
                    mod.diagnostics.register_secret(secret)
                self.assertTrue(base.drain(mod, ws, "proactive-note-5.txt"))
                self.assertEqual((self.card(mod, ws), gw.posts, mod.proactive_room()), (0, [], ""))
                self.assertEqual(mod._routing_record(AGENT, mod.URL, room)["owner_dm"], "", "nor is it saved")

    def test_the_replacement_of_an_upgraded_dm_is_named_unless_it_is_cut_or_a_credential(self):
        _ws, _gw, mod = self.start(DM)

        def body(room):
            return json.dumps({"reason": "room_upgraded", "replacement_room": room})
        self.assertEqual(mod._room_upgraded_to(body(V12_NEW)), V12_NEW)
        self.assertEqual(mod._room_upgraded_to(body(V12_NEW[:-1])), "")
        with mock.patch.object(mod.diagnostics, "REGISTRY", type(mod.diagnostics.REGISTRY)()):
            mod.diagnostics.register_secret(V12_NEW[1:])
            self.assertEqual(mod._room_upgraded_to(body(V12_NEW)), "")


if __name__ == "__main__":
    unittest.main()
