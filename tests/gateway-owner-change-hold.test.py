#!/usr/bin/env python3
"""An owner message written before the current owner was recorded is kept, not sent to that owner.

A file never queued binds to whoever owns the connection when it is first sent. The install keeps, under
state/auth/, each owner in turn with when it was first recorded, and whether another person owned the install
before. A never-queued message older than that record stays in undelivered/; the record failing means waiting.

Run: python3 tests/gateway-owner-change-hold.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("outage_harness", HERE / "gateway-reply-outlasts-outage.test.py")
base = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(HERE))
spec.loader.exec_module(base)
sys.path.insert(0, str(HERE.parent / "src"))
import connections  # noqa: E402

gw, DAY, START = base.gw, 86400.0, base.START
A, B, Z = base.OWNER, base.NEXT_OWNER, "@third:example.org"
REAL_REFRESH, REAL_WRITE, REAL_READ, REAL_MKDIR = gw.refresh_routing, gw._durable_write, Path.read_text, Path.mkdir
REAL_NOT_DUE = gw._hold_not_due


class OwnerChange(unittest.TestCase):
    restart, post_dm, room_seen, drain = (
        base.OutageTest.__dict__[n] for n in ("restart", "post_dm", "room_seen", "drain"))

    def setUp(self):
        base.OutageTest.setUp(self)
        gw._OWNER_SCAN.clear()
        gw._OWNER_NOTICED.clear()
        gw._RECORD_SINCE.clear()
        gw._OWNER_TURN.clear()
        self.broken = ""
        self.addCleanup(gw._OWNER_SCAN.clear)
        self.addCleanup(gw._OWNER_NOTICED.clear)
        self.addCleanup(gw._RECORD_SINCE.clear)
        self.addCleanup(gw._OWNER_TURN.clear)

    def prime(self):
        """An unnamed primary read under its launch-key alias, as the connections record names it."""
        ws = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ws, True)
        row = dict(server="alpha.example", gateway_url="https://x", added_by="env", added_at="2026-11-01T00:00:00Z",
                   verified=True, server_source="identity", primary=True, instance="",
                   launch_keys=["AG2_REMOTE_TOKEN_S_DSPACE"], token_ref=connections.PRIMARY_TOKEN_REF)
        connections.record_path(ws).parent.mkdir(parents=True, exist_ok=True)
        connections.record_path(ws).write_text(json.dumps({"schema_version": connections.SCHEMA_VERSION,
                                                           "connections": [row]}))
        for name, value in dict(OWNS_UNADDRESSED=lambda: connections.owns_unaddressed("s_dspace", ws),
                                GATEWAY_INSTANCE="s_dspace").items():
            patcher = patch.object(gw, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, n, age, body=None, name=None):
        path = self.results / (name or f"proactive-{n}.txt")
        path.write_text(body or f"message {n}\n")
        os.utime(path, (self.now - age, self.now - age))
        return path

    def become(self, owner, noted=True):
        self.owner = self.server.owner = gw._ROUTING["checked_owner"] = owner
        self.server.members = {base.AGENT, owner}
        if noted:
            gw._note_owner(owner)

    def trace(self, owner, at=None):
        """An outbox item that was made for `owner`."""
        items = gw._proactive_outbox_root() / gw.ITEMS_DIR
        items.mkdir(parents=True, exist_ok=True)
        path = items / f"trace-{len(list(items.iterdir()))}.json"
        path.write_text(json.dumps({"made_for": {"owner": owner}}))

    def task(self, owner, at=None, where="archive", tier="owner", source="ag2space", mid=True, text=None):
        """A task file as the bridge writes one."""
        folder = {"live": self.tasks, "archive": self.tasks / "archive", "month": self.tasks / "archive" / "2026-12"}[where]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"task-{len(list(self.tasks.rglob('*.txt')))}.txt"
        head = f"id: {path.stem}\nsource: {source}\n"
        who = f"user_id: {owner}\naccess_tier: {tier}\n"
        path.write_text(text if text is not None else
                        head + f"channel_id: {base.ROOM}\ntask_layout: mid\ntask: hi\n" + who if mid else head + who + "task: hi\n")

    def record(self):
        return json.loads(gw._owners_file().read_text())

    def sent(self):
        return [b.split("\n\n", 1)[1] if b.startswith("(written") else b for _r, b in self.server.dms]

    def kept(self):
        return sorted(p.name for p in (self.results / "undelivered").glob("proactive-*"))

    def live(self):
        return sorted(p.name for p in self.results.glob("proactive-*.txt"))

    def claims(self):
        return list(self.results.glob("*.sending.*"))

    def waiting(self):
        return [m for m in self.logs if "waits:" in m]

    def after_a_change(self, **kw):
        """The record names A; B is the owner now but not yet noted."""
        self.become(A)
        self.now += 60
        self.become(B, noted=False)

    def breaking(self, what):
        """The owners record cannot be written, read, or its folder made, while `self.broken` says so."""
        def write(path, text):
            return False if self.broken == "write" and path == gw._owners_file() else REAL_WRITE(path, text)

        def read(path, *a, **k):
            if self.broken == "read" and path == gw._owners_file():
                raise PermissionError("no")
            return REAL_READ(path, *a, **k)

        def mkdir(path, *a, **k):
            if self.broken == "mkdir" and path == gw._owners_file().parent:
                raise PermissionError("no")
            return REAL_MKDIR(path, *a, **k)
        for target, name, fn in ((gw, "_durable_write", write), (Path, "read_text", read), (Path, "mkdir", mkdir)):
            patcher = patch.object(target, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.broken = what

    # -- the guard -----------------------------------------------------------------------------------------

    def test_files_never_queued_under_one_owner_are_kept_when_the_next_one_takes_over(self):
        self.prime()
        self.become(A)
        for n in range(6):
            self.write(n, 20 * DAY)
        self.now += 60
        self.become(B)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 6))
        self.assertEqual(self.live(), [])
        self.assertTrue(all(".before-owner." in n for n in self.kept()), "labelled for the health line")
        said = [m for m in self.logs if "kept in undelivered/" in m]
        self.assertEqual(len(said), 6, "one line each")
        self.assertFalse([m for m in said if "message " in m], "the line names the file, never its words")
        self.drain(3)
        self.assertEqual(len([m for m in self.logs if "kept in undelivered/" in m]), 6)

    def test_an_owner_the_routing_refresh_has_not_yet_noted_is_noted_by_the_send_itself(self):
        self.become(A)
        self.write(1, 20 * DAY)
        self.now += 60
        self.become(B, noted=False)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept()), self.record()[-1]["owner"]), ([], 1, B))

    def test_the_send_passes_the_owner_the_routing_record_last_held(self):
        gw._ROUTING["persisted_owner"] = A
        self.become(B, noted=False)
        self.write(1, 20 * DAY)
        self.write(2, 0)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept()), self.record()), (["message 2"], 1, [{"owner": B, "at": START}]))

    def test_what_is_written_after_the_change_is_sent_as_it_was(self):
        self.after_a_change()
        self.write(1, 0, "[dm-only]\nfresh\n")
        self.write(2, 0, "plain\n")
        self.drain()
        self.assertEqual(self.sent(), ["fresh", "plain"], "the same text, one send each, the marker still read")
        self.assertEqual(self.kept(), [])

    def test_an_old_message_with_its_own_room_is_not_held(self):
        self.become(A)
        self.now += 60
        self.become(B)
        self.write(1, 20 * DAY, f"[channel: {base.ROOM}]\nfor the room\n")
        self.drain()
        self.assertEqual((self.kept(), [r for r, _b in self.server.dms]), ([], [base.ROOM]))

    def test_the_same_owner_for_ever_holds_nothing_with_or_without_a_record(self):
        for n, recorded in enumerate((True, False), 1):
            with self.subTest(recorded=recorded):
                self.server.dms.clear()
                if recorded:
                    self.become(A)
                self.write(n, 90 * DAY)
                self.drain()
                self.assertEqual((self.sent(), self.kept()), ([f"message {n}"], []))

    def test_the_same_person_signing_out_and_in_again_keeps_their_waiting_messages(self):
        self.become(A)
        self.write(1, 20 * DAY)
        gw._note_owner("")
        gw._note_owner(A, B)
        self.assertEqual(self.record(), [{"owner": A, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_an_owner_who_returns_does_not_get_what_waited_for_the_one_between(self):
        self.become(A)
        self.now += 60
        self.become(B)
        self.write(1, 0)
        self.now += 60
        self.become(A)
        self.assertEqual([e["owner"] for e in self.record()], [A, B, A])
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    def test_a_person_who_moved_addresses_has_their_waiting_messages_kept(self):
        old, new = "@name:ag2.space", "@name:s.space"
        self.become(old)
        self.write(1, 20 * DAY)
        self.now += 60
        self.become(new)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    def test_an_owner_notice_is_made_anew_at_each_send_and_never_held(self):
        self.after_a_change()
        self.write(1, 20 * DAY, name="proactive-9.txt")
        with patch.object(gw, "is_owner_notice", lambda n: n.startswith("proactive-9")), \
                patch.object(gw, "_owner_private_binding", lambda *_a: {"agent": base.AGENT, "owner": B}):
            self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_message_queued_before_the_change_is_never_moved_by_it(self):
        self.become(A)
        self.write(1, 3600)
        self.server.dm_trouble = "offline"
        self.drain()
        self.server.dm_trouble = None
        self.now += 60
        self.become(B)
        self.drain()
        self.assertEqual((self.sent(), self.kept()), ([], []), "queued for A: the stored binding holds it, as before")
        self.assertEqual(self.live(), ["proactive-1.txt"])

    def test_a_message_first_tried_fresh_and_refused_then_old_is_sent_once_with_the_same_text(self):
        self.become(A)
        self.write(1, 0)
        self.server.dm_trouble = "offline"
        self.drain()
        self.assertEqual(self.sent(), [])
        self.server.dm_trouble = None
        self.now += 30 * DAY
        self.drain(40, step=900.0)
        self.assertEqual(len([b for b in self.sent() if "message 1" in b]), 1)
        self.assertEqual(self.kept(), [])

    def test_a_clock_set_back_after_the_change_holds_nothing(self):
        self.become(A)
        self.now += 60
        self.become(B)
        self.now -= 10 * DAY
        self.write(1, 20 * DAY)
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_the_record_outlives_a_reset_of_the_state_and_an_unreset_owner_stays_held(self):
        self.become(A)
        self.write(1, 20 * DAY)
        self.now += 60
        self.become(B)
        for p in self.state.glob("*.json"):
            p.unlink()
        self.assertEqual(gw._owners_file().parent.name, "auth")
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    # -- the record: first entry and later ones -------------------------------------------------------------

    def test_the_first_owner_is_unknown_unless_another_person_owned_the_install_before(self):
        self.assertEqual(gw._note_owner(A), ("set", None))
        self.assertEqual(self.record(), [{"owner": A, "at": None}])
        gw._owners_file().unlink()
        self.assertEqual(gw._note_owner(A, A), ("set", None), "the owner the routing record held is no other")
        gw._owners_file().unlink()
        self.assertEqual(gw._note_owner(B, A), ("set", START), "another person owned it before: recorded now")
        self.assertEqual(self.record(), [{"owner": B, "at": START}])

    def test_a_task_naming_another_person_marks_the_first_record_and_keeps_everything_older(self):
        self.prime()
        for _ in range(3):
            self.task(A)
        self.task(B, where="month")
        self.task(B, where="live")
        self.write(1, 45 * DAY)
        self.write(2, 3 * DAY)
        self.write(3, 0)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START}], "no estimate of when B began")
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 3"], 2))

    def test_an_archive_naming_only_the_current_owner_sends_everything(self):
        self.prime()
        for _ in range(3):
            self.task(B)
        self.write(1, 45 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_every_place_a_trace_can_be_found_counts(self):
        for where in ("live", "archive", "month"):
            with self.subTest(where=where):
                gw._OWNER_SCAN.clear()
                shutil.rmtree(self.tasks, ignore_errors=True)
                self.tasks.mkdir()
                self.task(A, where=where)
                self.assertTrue(gw._other_owner(B))
        gw._OWNER_SCAN.clear()
        shutil.rmtree(self.tasks, ignore_errors=True)
        self.tasks.mkdir()
        self.trace(A)
        self.assertTrue(gw._other_owner(B), "an outbox item of the proactive lane")
        shutil.rmtree(gw._proactive_outbox_root() / gw.ITEMS_DIR)
        reply = gw._delivery_core().backend.root / gw.ITEMS_DIR
        reply.mkdir(parents=True, exist_ok=True)
        (reply / "r.json").write_text(json.dumps({"made_for": {"owner": A}}))
        gw._OWNER_SCAN.clear()
        self.assertTrue(gw._other_owner(B), "an outbox item of an ordinary reply")

    def test_task_files_that_do_not_name_an_owner_are_no_trace(self):
        self.prime()
        self.task(A, tier="team")
        self.task(A, source="discord")
        self.task(A, text="id: x\ntask: hi\nuser_id: @a:x\naccess_tier: owner\nsource: ag2space\n")
        self.task("owner")
        self.task("@no-server")
        self.task("", mid=False)
        self.task(A, text="\u0000\xff garbage")
        self.task(A, mid=False, text="id: y\nsource: ag2space\ntask: hi\n")
        (self.tasks / "archive" / "task-dir.txt").mkdir()
        self.write(1, 45 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_task_body_cannot_name_an_owner(self):
        self.task(B, mid=False)
        self.task(A, mid=False,
                  text=f"id: z\nsource: ag2space\nuser_id: {B}\naccess_tier: owner\ntask: hi\nuser_id: {A}\naccess_tier: owner\n")
        self.assertFalse(gw._other_owner(B))

    def test_an_unreadable_outbox_item_is_no_trace(self):
        items = gw._proactive_outbox_root() / gw.ITEMS_DIR
        items.mkdir(parents=True)
        (items / "x.json").write_text("{broken")
        (items / "y.json").write_text("[]")
        (items / "z.json").write_text(json.dumps({"payload": json.dumps({gw._OWNER_PRIVATE_KEY: {"owner": A}})}))
        self.assertTrue(gw._other_owner(B))
        self.assertFalse(gw._other_owner(A), "an item made for the current owner is no other person")

    def test_the_owner_of_another_connection_is_no_earlier_owner_only_under_the_same_name(self):
        too = B.split(":")[0] + ":other.example"
        self.task(too)
        (self.state / "owner-routing.lane2.json").write_text(json.dumps({"owner": too}))
        (self.state / "owner-routing.broken.json").write_text("{broken")
        (self.state / "owner-routing.list.json").write_text("[]")
        self.assertFalse(gw._other_owner(B), "one person on two servers")
        (self.state / "owner-routing.lane2.json").write_text(json.dumps({"owner": Z}))
        gw._OWNER_SCAN.clear()
        self.assertTrue(gw._other_owner(B))
        self.task(Z, where="live")
        (self.state / "owner-routing.lane2.json").write_text(json.dumps({"owner": B}))
        self.assertTrue(gw._other_owner(A), "a person who is both is still a person")
        (self.state / "owner-routing.lane2.json").unlink()
        gw._OWNER_SCAN.clear()
        self.assertTrue(gw._other_owner(B), "no connection names them: an earlier owner")

    def test_one_person_with_two_connections_in_use_is_one_owner_and_everything_arrives(self):
        self.task("@owner:other.example")
        self.write(1, 45 * DAY)
        with patch.object(gw, "OTHER_OWNERS", lambda: ({"@owner:other.example"}, set())):
            self.become(A)
        self.assertEqual(self.record(), [{"owner": A, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_different_persons_disconnected_connection_is_an_earlier_owner_and_old_messages_stay_back(self):
        self.write(1, 45 * DAY)
        self.write(2, 0)
        with patch.object(gw, "OTHER_OWNERS", lambda: (set(), {Z})):
            self.become(A)
        self.assertEqual(self.record(), [{"owner": A, "at": START}])
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))

    def test_another_persons_connection_that_is_still_on_is_an_earlier_owner_at_the_first_record(self):
        self.write(1, 60)
        with patch.object(gw, "OTHER_OWNERS", lambda: ({Z}, set())):
            self.become(A)
        self.write(2, 0)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))

    def test_a_disconnected_row_that_is_the_same_person_is_no_earlier_owner(self):
        with patch.object(gw, "OTHER_OWNERS", lambda: (set(), {A, "owner"})):
            self.assertFalse(gw._other_owner(A))

    def test_a_connection_in_use_whose_person_also_has_tasks_here_is_left_out_of_the_traces(self):
        self.task(Z)
        self.task("@owner:other.example")
        with patch.object(gw, "OTHER_OWNERS", lambda: ({"@owner:other.example"}, set())):
            self.assertTrue(gw._other_owner(A), "the tasks of a third person still count")
        gw._OWNER_SCAN.clear()
        for p in self.tasks.rglob("*.txt"):
            p.unlink()
        self.task("@owner:other.example")
        with patch.object(gw, "OTHER_OWNERS", lambda: ({"@owner:other.example"}, set())):
            self.assertFalse(gw._other_owner(A))
        with patch.object(gw, "OTHER_OWNERS", lambda: (set(), set())):
            gw._OWNER_SCAN.clear()
            self.assertTrue(gw._other_owner(A))

    def test_a_host_that_cannot_say_whose_the_other_connections_are_leaves_nobody_out(self):
        self.task(Z)
        with patch.object(gw, "OTHER_OWNERS", side_effect=RuntimeError("no")):
            self.assertTrue(gw._other_owner(A))
        self.assertTrue([m for m in self.logs if "other connections' owners unknown" in m])

    def routing_file(self, owner, mtime, private=True, identity=None):
        """The owner routing record on disk, written at `mtime`, then read as the bridge reads it at its start."""
        with patch.object(gw, "URL", "https://gw.example"), patch.object(gw.gateway_instance, "binding_digest",
                                                                         lambda *_a, **_k: "digest"):
            record = gw._routing_record(base.AGENT, gw.URL, base.OWNER_DM, private=private, owner=owner)
            self.assertTrue(gw._durable_write(gw._routing_file(), json.dumps(record)))
            os.utime(gw._routing_file(), (mtime, mtime))
            gw._ROUTING.update(identity=identity or base.AGENT, gateway=gw.URL)
            with patch.object(gw, "_reenroll_identity", lambda: identity or base.AGENT):
                gw._load_routing()

    def test_a_person_the_engine_already_recorded_as_owner_has_what_was_written_since_then_sent(self):
        self.task(Z)
        self.routing_file(B, START - 3 * DAY)
        self.write(1, DAY)
        self.write(2, 60)
        self.write(3, 30 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START - 3 * DAY}])
        self.drain()
        self.assertEqual((sorted(self.sent()), len(self.kept())), (["message 1", "message 2"], 1))

    def test_after_a_reset_a_new_owners_record_dates_from_their_own_sign_in(self):
        self.task(Z)
        self.routing_file(B, START - 3600)
        self.write(1, 7200)
        self.write(2, 1800)
        self.become(B)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))

    def test_a_routing_record_the_first_refresh_rewrites_still_gives_its_old_time(self):
        self.task(Z)
        self.routing_file(B, START - 3 * DAY)
        self.routing_file(B, START)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START - 3 * DAY}])

    def test_a_routing_record_that_does_not_count_gives_no_time_and_the_first_record_is_now(self):
        self.task(Z)
        for n, (owner, mtime, private, identity) in enumerate(((None, 0, 0, 0), (A, START - 3 * DAY, True, None),
                                                               (B, START + 10 * DAY, True, None),
                                                               (B, START - 3 * DAY, False, None),
                                                               (B, START - 3 * DAY, True, "@other-agent:example.org"))):
            with self.subTest(n=n):
                gw._RECORD_SINCE.clear()
                gw._owners_file().unlink(missing_ok=True)
                if owner:
                    self.routing_file(owner, mtime, private, identity)
                gw._note_owner(B)
                self.assertEqual(self.record(), [{"owner": B, "at": START}])

    def test_with_no_other_person_a_routing_record_changes_nothing(self):
        self.routing_file(B, START - 3 * DAY)
        gw._note_owner(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])

    def test_each_connection_keeps_its_own_record(self):
        self.become(A)
        primary = gw._owners_file()
        with patch.object(gw, "_INST_SUFFIX", ".lane2"), patch.object(gw, "OWNS_UNADDRESSED", lambda: False):
            self.assertNotEqual(gw._owners_file(), primary)
            gw._note_owner(B, A)
            self.assertEqual(self.record(), [{"owner": B, "at": START}])
        self.assertEqual(json.loads(primary.read_text()), [{"owner": A, "at": None}])

    def on(self, lane, owner):
        """The connection `lane`, whose owner is `owner`, is the one that delivers unaddressed messages now."""
        for state in (gw._OWNER_SCAN, gw._OWNER_NOTICED, gw._RECORD_SINCE, gw._OWNER_TURN):
            state.clear()  # each connection has its own bridge process
        for name, value in dict(_INST_SUFFIX=lane, OWNS_UNADDRESSED=lambda: True,
                                OTHER_OWNERS=lambda: ({A, B} - {owner}, set())).items():
            patcher = patch.object(gw, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now += 60
        self.become(owner)

    def test_when_another_connection_becomes_the_primary_one_its_owner_does_not_get_what_waited(self):
        self.on(".two", B)
        self.write(1, 0)
        self.on("", A)
        self.write(2, 0)
        self.drain(2)
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))
        self.assertEqual([e["owner"] for e in self.record()], [B, A])

    def test_an_owner_who_returns_on_the_first_connection_does_not_get_what_waited_for_the_one_on_the_second(self):
        self.on("", A)
        self.on(".two", B)
        self.write(1, 0)
        self.on("", A)
        self.drain(2)
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))
        self.assertEqual([e["owner"] for e in self.record()], [A, B, A])

    def test_a_connection_that_is_not_the_primary_one_never_writes_the_installs_record(self):
        with patch.object(gw, "OWNS_UNADDRESSED", lambda: False):
            names = {gw._owners_file().name}
            with patch.object(gw, "_INST_SUFFIX", ".two"):
                names.add(gw._owners_file().name)
        self.assertEqual((len(names), gw._owners_file().name in names), (2, False))

    # -- fail closed ---------------------------------------------------------------------------------------

    def test_a_record_that_cannot_be_written_or_read_or_its_folder_made_waits_then_sends_once(self):
        for how in ("write", "read", "mkdir"):
            with self.subTest(how=how):
                self.server.dms.clear()
                self.logs.clear()
                for p in self.results.glob("*"):
                    p.unlink() if p.is_file() else shutil.rmtree(p)
                shutil.rmtree(gw._owners_file().parent, ignore_errors=True)
                self.after_a_change()
                if how != "mkdir":
                    gw._owners_file().parent.mkdir(parents=True, exist_ok=True)
                    REAL_WRITE(gw._owners_file(), json.dumps([{"owner": A, "at": None}]))
                self.breaking(how)
                self.write(1, 20 * DAY)
                self.write(2, 0)
                self.drain(3)
                self.assertEqual((self.sent(), self.kept(), self.claims()), ([], [], []), "nothing sent, nothing left claimed")
                self.assertEqual(self.live(), ["proactive-1.txt", "proactive-2.txt"])
                self.assertTrue(self.waiting())
                self.broken = ""
                self.drain(2)
                self.assertEqual((self.sent(), len(self.kept()), self.live()), (["message 2"], 1, []),
                                 "the new one once, the older kept")
                self.assertEqual(self.record()[-1]["owner"], B)

    def test_a_waiting_message_is_not_picked_up_again_at_once(self):
        self.after_a_change()
        REAL_MKDIR(gw._owners_file().parent, parents=True, exist_ok=True)
        REAL_WRITE(gw._owners_file(), json.dumps([{"owner": A, "at": None}]))
        self.breaking("read")
        self.write(1, 0)
        back, clock = [], [100.0]
        with patch.object(gw, "_hand_back", lambda *a, _real=gw._hand_back: (back.append(1), _real(*a))), \
                patch.object(gw, "_hold_clock", lambda: clock[0]), patch.object(gw, "_hold_not_due", REAL_NOT_DUE):
            for _ in range(50):
                gw._post_proactive()
            self.assertEqual((len(back), self.live()), (1, ["proactive-1.txt"]))
            clock[0] += gw.HOLD_RECHECK_FIRST_S
            gw._post_proactive()
            self.assertEqual(len(back), 2)
            self.broken = ""
            clock[0] += gw.HOLD_RECHECK_MAX_S
            self.drain()
        self.assertEqual(self.sent(), ["message 1"])

    def test_an_owner_who_returns_after_one_who_could_not_be_recorded_does_not_get_what_waited_for_them(self):
        for n, how in ((1, "write"), (3, "read")):
            with self.subTest(how=how):
                self.server.dms.clear()
                gw._OWNER_TURN.clear()
                shutil.rmtree(gw._owners_file().parent, ignore_errors=True)
                self.become(A)
                self.breaking(how)
                self.now += 60
                self.become(B)
                self.write(n, 0)
                self.drain()
                self.assertEqual((self.sent(), self.live()), ([], [f"proactive-{n}.txt"]))
                self.broken = ""
                self.now += 60
                back = self.now
                self.become(A)
                self.write(n + 1, 0)
                self.drain(2)
                self.assertEqual((self.sent(), self.live()), ([f"message {n + 1}"], []))
                self.assertEqual(self.record(), [{"owner": A, "at": None}, {"owner": A, "at": back}])
                self.become(A)
                self.assertEqual(len(self.record()), 2, "entered once")

    def test_a_record_damaged_when_an_owner_returns_is_dated_from_their_return(self):
        self.routing_file(A, START - 3 * DAY)
        self.become(A)
        self.now += 60
        self.become(B)
        self.write(1, 0)
        self.now += 60
        gw._owners_file().write_text("{")
        self.become(A)
        self.assertEqual(self.record(), [{"owner": A, "at": self.now}])
        self.drain(2)
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    def test_a_message_that_cannot_be_set_aside_waits_and_is_not_sent(self):
        self.after_a_change()
        self.write(1, 20 * DAY)
        with patch.object(gw.undelivered_quarantine, "place_as", side_effect=PermissionError("no")):
            self.drain(2)
        self.assertEqual((self.sent(), self.kept(), self.claims(), self.live()), ([], [], [], ["proactive-1.txt"]))
        self.assertTrue([m for m in self.logs if "could not be set aside" in m])
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    def test_a_refresh_with_an_unmakeable_folder_does_not_raise(self):
        self.breaking("mkdir")
        self.assertEqual(gw._note_owner(A), ("wait", float("inf")))

    def test_a_damaged_record_is_kept_under_another_name_and_rebuilt_from_what_the_install_kept(self):
        self.task(A)
        gw._owners_file().parent.mkdir(parents=True)
        for n, damaged in enumerate(("{broken", "{}", '["x", {"owner": "@o:x", "at": 5}]', '[{"at": 1}]')):
            with self.subTest(damaged=damaged):
                gw._owners_file().write_text(damaged)
                self.assertEqual(gw._note_owner(B), ("set", START))
                kept = sorted(gw._owners_file().parent.glob("owners-seen.json.damaged-*"))
                self.assertEqual((len(kept), kept[-1].read_text()), (n + 1, damaged))
                self.assertEqual(self.record(), [{"owner": B, "at": START}])
                self.assertEqual(len([m for m in self.logs if "owners record was damaged" in m]), n + 1)
                gw._owners_file().unlink()

    def test_a_damaged_record_that_cannot_be_set_aside_waits_and_never_sends(self):
        self.after_a_change()
        gw._owners_file().write_text("{broken")
        self.write(1, 0)
        with patch.object(gw.undelivered_quarantine, "place_as", side_effect=PermissionError("no")):
            self.drain(2)
        self.assertEqual((self.sent(), self.claims(), self.live()), ([], [], ["proactive-1.txt"]))
        self.assertEqual(gw._owners_file().read_text(), "{broken")
        self.assertTrue([m for m in self.logs if "could not be set aside" in m])
        self.drain()
        self.assertEqual(self.sent(), ["message 1"], "set aside at last: sent once")

    def test_a_damaged_record_with_only_the_current_owner_left_in_what_the_install_kept_sends_what_waits(self):
        self.after_a_change()
        gw._OWNER_TURN.clear()  # a restart: this process has seen nobody but B
        gw._owners_file().write_text("{broken")
        self.task(B)
        self.write(1, 20 * DAY)
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []), "the limit: nothing names the earlier owner")

    def test_a_record_that_cannot_be_read_holds_nothing_back_by_itself(self):
        gw._owners_file().parent.mkdir(parents=True)
        gw._owners_file().write_text("{broken")
        with patch.object(Path, "read_text", side_effect=PermissionError("no")):
            self.assertEqual(gw._note_owner("@z:example.org"), ("wait", float("inf")))
        self.assertEqual(gw._owners_file().read_text(), "{broken", "not touched while it cannot be read")
        self.assertEqual(gw._note_owner(""), ("wait", float("inf")))

    # -- the scan ------------------------------------------------------------------------------------------

    def test_until_the_scan_is_done_old_messages_wait_and_fresh_ones_go(self):
        for _ in range(5):
            self.task(B)
        self.become(B, noted=False)
        self.write(1, 20 * DAY)
        self.write(2, 0)
        with patch.object(gw, "OWNER_SCAN_SLICE_S", 0), patch.object(gw, "OWNER_SCAN_GAP_S", 0):
            self.drain()
            self.assertEqual((self.sent(), self.live()), (["message 2"], ["proactive-1.txt"]))
            self.assertFalse(gw._owners_file().exists(), "none found is said only when every file was read")
            self.drain(12)
        self.assertEqual((self.sent(), self.kept(), self.live()), (["message 2", "message 1"], [], []))
        self.assertEqual(self.record(), [{"owner": B, "at": None}])

    def test_a_scan_that_finds_another_person_keeps_the_old_ones_when_done(self):
        for _ in range(3):
            self.task(B)
        self.task(A)
        self.become(B, noted=False)
        self.write(1, 20 * DAY)
        with patch.object(gw, "OWNER_SCAN_SLICE_S", 0), patch.object(gw, "OWNER_SCAN_GAP_S", 0):
            self.drain(12)
        self.assertEqual((self.sent(), len(self.kept()), self.live()), ([], 1, []))

    def test_the_scan_reads_one_slice_then_waits_for_its_gap_and_stops_at_the_first_other_person(self):
        for _ in range(4):
            self.task(B)
        self.task(A)
        reads = []
        real = gw._traced_owner
        with patch.object(gw, "_traced_owner", lambda *a: reads.append(a[0]) or real(*a)), \
                patch.object(gw, "OWNER_SCAN_SLICE_S", 0), patch.object(gw, "OWNER_SCAN_GAP_S", 1000):
            self.assertIsNone(gw._other_owner(B))
            self.assertEqual(len(reads), 1, "a slice reads at least one file")
            self.assertIsNone(gw._other_owner(B))
            self.assertEqual(len(reads), 1, "inside the gap nothing is read")
        reads.clear()
        gw._OWNER_SCAN.clear()
        with patch.object(gw, "_traced_owner", lambda *a: reads.append(a[0]) or real(*a)), \
                patch.object(gw, "OWNER_SCAN_GAP_S", 0):
            self.assertTrue(gw._other_owner(B))
            self.assertLessEqual(len(reads), 5)
            before = len(reads)
            self.assertTrue(gw._other_owner(B))
            self.assertEqual(len(reads), before, "found: nothing more is read")

    def test_a_scan_of_many_files_is_cut_into_slices(self):
        for _ in range(30):
            self.task(B)
        with patch.object(gw, "OWNER_SCAN_SLICE_S", 0), patch.object(gw, "OWNER_SCAN_GAP_S", 0):
            calls = 0
            while gw._other_owner(B) is None:
                calls += 1
            self.assertEqual(calls, 29, "one file per slice here; None until the last one is read")

    def test_a_new_owner_restarts_an_unfinished_scan(self):
        for _ in range(3):
            self.task(A)
        with patch.object(gw, "OWNER_SCAN_SLICE_S", 0), patch.object(gw, "OWNER_SCAN_GAP_S", 0):
            self.assertIsNone(gw._other_owner(A))
            self.assertTrue(gw._other_owner(B))

    # -- names ---------------------------------------------------------------------------------------------

    def test_a_time_in_a_name_counts_only_as_the_id_part_and_when_plausible(self):
        ok = int(START - 10 * DAY)
        for name, want in ((f"proactive-{ok}.txt", ok), (f"proactive-{ok * 1000}.txt", ok),
                           (f"proactive-{ok}.by-worker.txt", ok), (f"proactive-{ok}.to-ag2space.txt", ok),
                           (f"proactive-about-task-x--{ok * 1000}.txt", ok),
                           ("proactive-1415555012.txt", None), ("proactive-1735689599.txt", None),
                           ("proactive-1735689600.txt", 1735689600), (f"proactive-{int(START + 2 * DAY)}.txt", None),
                           (f"proactive-{int(START + DAY / 2)}.txt", int(START + DAY / 2)),
                           (f"proactive-refusal-{ok}.txt", ok), (f"proactive-x9-{ok}.txt", None), (f"proactive-{ok}0.txt", None), (f"proactive-{ok // 10}.txt", None),
                           (f"proactive-{ok * 10000}.txt", None), (f"proactive-result-task-1-{ok}.txt", None),
                           (f"proactive-{ok}", None), ("proactive-1.txt", None), ("task-1.txt", None)):
            with self.subTest(name=name):
                self.assertEqual(gw._named_time(name), want)

    def test_a_restored_file_with_a_new_time_is_told_by_the_time_in_its_name(self):
        self.become(A)
        self.now += 3600
        self.become(B)
        old = int((self.now - 20 * DAY) * 1000)
        self.write(1, 0, name=f"proactive-{old}.txt")
        self.write(2, 0, name=f"proactive-{int((self.now + 5) * 1000)}.txt")
        self.write(3, 0, name=f"proactive-{int(self.now - 20 * DAY)}.txt")
        self.write(4, 0, name="proactive-1415555012.txt")
        self.drain()
        self.assertEqual((sorted(self.sent()), len(self.kept())), (["message 2", "message 4"], 2))

    def test_a_restored_file_with_no_time_in_its_name_looks_as_new_as_its_copy(self):
        self.become(A)
        self.now += 3600
        self.become(B)
        self.write(1, 0)
        self.drain()
        self.assertEqual(self.sent(), ["message 1"])

    # -- the routing refresh -------------------------------------------------------------------------------

    def test_a_re_registered_agent_of_the_same_owner_changes_nothing(self):
        self.become(A)
        self.now += 60
        self.become(B)
        before = gw._owners_file().read_text()
        with patch.object(gw, "_reenroll_identity", lambda: "@other-agent:example.org"):
            gw._note_owner(B, A)
        self.assertEqual(gw._owners_file().read_text(), before)
        self.write(1, 20 * DAY)
        self.write(2, 0)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))

    def test_the_routing_refresh_records_the_change_it_sees(self):
        self.prime()
        self.become(A, noted=False)
        self.write(1, 20 * DAY)
        with patch.object(gw, "URL", "https://gw.example"), patch.object(gw.gateway_instance, "binding_digest",
                                                                         lambda *_a, **_k: "digest"):
            record = gw._routing_record(base.AGENT, gw.URL, base.OWNER_DM, private=True, owner=A)
            self.assertTrue(gw._durable_write(gw._routing_file(), json.dumps(record)))
        gw._ROUTING.update(identity=base.AGENT, gateway="https://gw.example")
        with patch.object(gw, "refresh_routing", REAL_REFRESH), patch.object(gw, "_gateway_owner", lambda *_a: B), \
                patch.object(gw, "_owner_dm_is_private", lambda *_a, **_k: True), patch.object(gw, "URL", "https://gw.example"), \
                patch.object(gw.gateway_instance, "binding_digest", lambda *_a, **_k: "digest"):
            gw._GATEWAY_OWNER_DM_HINT = base.OWNER_DM
            gw.refresh_routing(True)
        self.assertEqual((gw._ROUTING["checked_owner"], self.record()), (B, [{"owner": B, "at": START}]))
        self.become(B, noted=False)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))


if __name__ == "__main__":
    unittest.main()
