#!/usr/bin/env python3
"""An owner message written before the current owner took over is kept, not sent to that owner.

A file never queued binds to whoever owns the connection when it is first sent. The install keeps, under
state/auth/, each owner in turn with the time its turn began; an older message stays in undelivered/.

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
A, B = base.OWNER, base.NEXT_OWNER
REAL_REFRESH = gw.refresh_routing


class OwnerChange(unittest.TestCase):
    setUp, restart, post_dm, room_seen, drain = (
        base.OutageTest.__dict__[n] for n in ("setUp", "restart", "post_dm", "room_seen", "drain"))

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

    def trace(self, owner, at):
        """An outbox item that was made for `owner`, last written at `at`."""
        items = gw._proactive_outbox_root() / gw.ITEMS_DIR
        items.mkdir(parents=True, exist_ok=True)
        path = items / f"trace-{len(list(items.iterdir()))}.json"
        path.write_text(json.dumps({"made_for": {"owner": owner}}))
        os.utime(path, (at, at))

    def record(self):
        return json.loads(gw._owners_file().read_text())

    def sent(self):
        return [b.split("\n\n", 1)[1] if b.startswith("(written") else b for _r, b in self.server.dms]

    def kept(self):
        return sorted(p.name for p in (self.results / "undelivered").glob("proactive-*"))

    def test_files_never_queued_under_one_owner_are_kept_when_the_next_one_takes_over(self):
        self.prime()
        self.become(A)
        for n in range(6):
            self.write(n, 20 * DAY)
        self.now += 60
        self.become(B)
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 6))
        self.assertEqual(list(self.results.glob("proactive-*.txt")), [])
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

    def test_what_is_written_after_the_change_is_sent_as_it_was(self):
        self.become(A)
        self.now += 60
        self.become(B)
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

    def test_the_first_owner_seen_is_unknown_unless_another_is_known(self):
        gw._note_owner(A)
        self.assertEqual(self.record(), [{"owner": A, "at": None}])
        gw._owners_file().unlink()
        gw._note_owner(A, A)
        self.assertEqual(self.record(), [{"owner": A, "at": None}], "the owner the routing record held is no other")
        gw._owners_file().unlink()
        gw._note_owner(B, A)
        self.assertEqual(self.record(), [{"owner": B, "at": START}], "another owner was held before it")

    def test_an_install_whose_every_trace_names_the_current_owner_holds_nothing(self):
        self.prime()
        self.trace(B, START - 50 * DAY)
        self.write(1, 30 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_trace_of_another_owner_holds_what_is_older_than_the_first_trace_of_this_one(self):
        self.prime()
        self.trace(A, START - 60 * DAY)
        self.trace(B, START - 10 * DAY)
        self.write(1, 30 * DAY)
        self.write(2, 5 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START - 10 * DAY}])
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 1))

    def test_a_trace_of_another_owner_and_none_of_the_current_holds_everything_older_than_now(self):
        self.trace(A, START - 60 * DAY)
        self.write(1, 30 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START}])
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

    def test_the_record_outlives_a_reset_of_the_state_and_an_unreset_owner_stays_held(self):
        self.become(A)
        self.write(1, 20 * DAY)
        self.now += 60
        self.become(B)
        for p in self.state.glob("*.json"):
            p.unlink()
        self.assertTrue(gw._owners_file().exists())
        self.assertEqual(gw._owners_file().parent.name, "auth")
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), ([], 1))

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

    def test_an_owner_notice_is_made_anew_at_each_send_and_never_held(self):
        self.become(A)
        self.now += 60
        self.become(B)
        self.write(1, 20 * DAY, name="proactive-9.txt")
        with patch.object(gw, "is_owner_notice", lambda n: n.startswith("proactive-9")), \
                patch.object(gw, "_owner_private_binding", lambda *_a: {"agent": base.AGENT, "owner": B}):
            self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_restored_file_with_a_new_time_is_told_by_the_time_in_its_name(self):
        self.become(A)
        self.now += 3600
        self.become(B)
        old = int((self.now - 20 * DAY) * 1000)
        self.write(1, 0, name=f"proactive-{old}.txt")
        self.write(2, 0, name=f"proactive-{int((self.now + 5) * 1000)}.txt")
        self.write(3, 0, name=f"proactive-{int(self.now - 20 * DAY)}.txt")
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 2"], 2))

    def test_a_restored_file_with_no_time_in_its_name_looks_as_new_as_its_copy(self):
        self.become(A)
        self.now += 3600
        self.become(B)
        self.write(1, 0)
        self.drain()
        self.assertEqual(self.sent(), ["message 1"])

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

    def test_a_clock_set_back_after_the_change_holds_nothing(self):
        self.become(A)
        self.now += 60
        self.become(B)
        self.now -= 10 * DAY
        self.write(1, 20 * DAY)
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
        self.assertEqual([p.name for p in self.results.glob("proactive-*.txt")], ["proactive-1.txt"])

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

    def test_a_record_that_cannot_be_read_holds_nothing(self):
        self.assertFalse(gw._before_this_owner(A, 1.0))
        gw._owners_file().parent.mkdir(parents=True)
        gw._owners_file().write_text("{broken")
        self.assertFalse(gw._before_this_owner(A, 1.0))
        with patch.object(Path, "read_text", side_effect=PermissionError("no")):
            gw._note_owner("@z:example.org")
            self.assertFalse(gw._before_this_owner(A, 1.0))
        self.assertEqual(gw._owners_file().read_text(), "{broken", "not touched while it cannot be read")
        self.assertFalse(gw._before_this_owner(A, None))

    def test_a_damaged_record_is_kept_under_another_name_and_rebuilt_from_the_traces(self):
        self.task(A, START - 40 * DAY)
        self.task(B, START - 10 * DAY)
        gw._owners_file().parent.mkdir(parents=True)
        for n, damaged in enumerate(("{broken", "{}", '["x", {"owner": "@o:x", "at": 5}]', '[{"at": 1}]')):
            with self.subTest(damaged=damaged):
                gw._owners_file().write_text(damaged)
                gw._note_owner(B)
                kept = sorted(gw._owners_file().parent.glob("owners-seen.json.damaged-*"))
                self.assertEqual((len(kept), kept[-1].read_text()), (n + 1, damaged))
                self.assertEqual(self.record(), [{"owner": B, "at": START - 10 * DAY}])
                self.assertEqual(len([m for m in self.logs if "owners record was damaged" in m]), n + 1)
                gw._owners_file().unlink()
                self.now += 1

    def test_a_damaged_record_that_cannot_be_set_aside_is_left_alone(self):
        gw._owners_file().parent.mkdir(parents=True)
        gw._owners_file().write_text("{broken")
        with patch.object(gw.undelivered_quarantine, "place_as", side_effect=PermissionError("no")):
            gw._note_owner(A)
        self.assertEqual(gw._owners_file().read_text(), "{broken")
        self.assertEqual(len([m for m in self.logs if "could not be set aside" in m]), 1)

    def task(self, owner, at, where="archive", tier="owner", source="ag2space", mid=True, text=None):
        """A task file as the bridge writes one, last written at `at`."""
        folder = {"live": self.tasks, "archive": self.tasks / "archive", "month": self.tasks / "archive" / "2026-12"}[where]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"task-{len(list(self.tasks.rglob('*.txt')))}-{int(at)}.txt"
        head = f"id: {path.stem}\nsource: {source}\n"
        who = f"user_id: {owner}\naccess_tier: {tier}\n"
        path.write_text(text if text is not None else
                        head + f"channel_id: {base.ROOM}\ntask_layout: mid\ntask: hi\n" + who if mid else head + who + "task: hi\n")
        os.utime(path, (at, at))

    def test_the_story_owner_a_used_it_a_reset_owner_b_signed_in_then_the_update(self):
        """Nothing owner-directed ever reached the outbox; ordinary replies worked, so task files name the owners."""
        self.prime()
        self.task(B, START - 70 * DAY)
        for at in (60, 50, 40):
            self.task(A, START - at * DAY)
        self.task(B, START - 20 * DAY, where="month")
        self.task(B, START - 2 * DAY, where="live")
        self.write(1, 45 * DAY)
        self.write(2, 30 * DAY)
        self.write(3, 21 * DAY)
        self.write(4, 10 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START - 20 * DAY}], "B's first task after A's last")
        self.drain()
        self.assertEqual((self.sent(), len(self.kept())), (["message 4"], 3))

    def test_a_task_still_in_the_live_folder_is_a_trace_too(self):
        self.task(A, START - 30 * DAY, where="live")
        self.task(B, START - 3 * DAY, where="live")
        gw._note_owner(B)
        self.assertEqual(self.record(), [{"owner": B, "at": START - 3 * DAY}])

    def test_a_task_archive_naming_only_the_current_owner_sends_everything(self):
        self.prime()
        for at in (60, 30, 2):
            self.task(B, START - at * DAY)
        self.write(1, 45 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_task_files_that_do_not_name_an_owner_are_no_trace(self):
        self.prime()
        self.task(A, START - 60 * DAY, tier="team")
        self.task(A, START - 59 * DAY, source="discord")
        self.task(A, START - 58 * DAY, text="id: x\ntask: hi\nuser_id: @a:x\naccess_tier: owner\nsource: ag2space\n")
        self.task(A, START - 57 * DAY, text="\u0000\xff garbage")
        self.task(A, START - 56 * DAY, mid=False, text="id: y\nsource: ag2space\ntask: hi\n")
        (self.tasks / "archive" / "task-dir.txt").mkdir()
        self.write(1, 45 * DAY)
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}])
        self.drain()
        self.assertEqual((self.sent(), self.kept()), (["message 1"], []))

    def test_a_task_body_cannot_name_an_owner(self):
        self.prime()
        self.task(B, START - 60 * DAY, mid=False)
        self.task(A, START - 30 * DAY, mid=False,
                  text=f"id: z\nsource: ag2space\nuser_id: {B}\naccess_tier: owner\ntask: hi\nuser_id: {A}\naccess_tier: owner\n")
        self.become(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}], "what follows task: is the body, not a header")

    def test_only_the_oldest_and_newest_task_files_are_read(self):
        self.task(A, START - 60 * DAY)
        for at in (50, 40, 30, 20, 10):
            self.task(B, START - at * DAY)
        with patch.object(gw, "TRACE_TASKS_OLDEST", 1), patch.object(gw, "TRACE_TASKS_NEWEST", 2):
            self.assertEqual([o for _t, o in gw._owner_events()], [A, B, B])
        with patch.object(gw, "TRACE_TASKS_OLDEST", 0), patch.object(gw, "TRACE_TASKS_NEWEST", 2):
            gw._note_owner(B)
        self.assertEqual(self.record(), [{"owner": B, "at": None}], "A is missed when it is in neither end")

    def test_an_outbox_item_of_an_ordinary_reply_is_a_trace_and_one_that_cannot_be_read_is_not(self):
        items = gw._proactive_outbox_root() / gw.ITEMS_DIR
        items.mkdir(parents=True)
        (items / "x.json").write_text("{broken")
        (items / "y.json").write_text("[]")
        (items / "z.json").write_text(json.dumps({"payload": json.dumps({gw._OWNER_PRIVATE_KEY: {"owner": A}})}))
        replies = gw._delivery_core().backend.root / gw.ITEMS_DIR
        replies.mkdir(parents=True, exist_ok=True)
        (replies / "r.json").write_text(json.dumps({"made_for": {"owner": B}}))
        self.assertEqual(sorted(o for _t, o in gw._owner_events()), sorted([A, B]))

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
