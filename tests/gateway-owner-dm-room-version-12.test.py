#!/usr/bin/env python3
"""The owner's DM works the same whether its room id names a server (`!local:server`) or, as in Matrix
room version 12, is `!` and 43 characters with no server. The gateway refused the second kind, so the
owner's cards and unaddressed notes were held for good while ordinary chat went on.

For each kind of id:
  a) an unaddressed note and a card each reach the owner's DM, once
  b) after a restart the DM is read back from disk; a note waits until the gateway can be asked who is in
     it, then goes there
  c) a third member, or a member list that cannot be read, holds both
  d) a private review goes to the DM; a new review room of that kind is taken and remembered
  e) a record saved for another agent or another gateway names no DM
  f) a saved DM without its private mark is not used
An id without a server is never believed for its shape: a remembered review room of that kind also needs
its private mark, its owner and its binding to this agent and gateway. It is refused when it is cut, too
long, or is or holds a known credential, wherever it comes from.

Run: python3 tests/gateway-owner-dm-room-version-12.test.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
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


class Gateway(base.Gateway):
    def __init__(self, room, created=base.CREATED):
        super().__init__(room)
        self.members[room] = [AGENT, OWNER]
        self.created, self.creates, self.down = created, 0, False

    def req(self, method, path, payload=None, timeout=None, **kw):
        if self.down:
            raise OSError("gateway unreachable")
        if (payload or {}).get("op") == "create":
            self.creates += 1
            return {"ok": True, "room_id": self.created}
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


if __name__ == "__main__":
    unittest.main()
