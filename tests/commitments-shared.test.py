#!/usr/bin/env python3
"""Shared-room pilot regressions using the real local claim lock and fake room actions."""
import importlib
import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

import copy  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "commitments" / "scripts"
sys.path.insert(0, str(SCRIPTS))
cli, shared, store, triggers = (
    importlib.import_module(n)
    for n in ("commitments", "commitments_shared", "commitments_store", "commitments_triggers"))

ROOM = "!example:example.invalid"
HOLDER = "@holder:example.invalid"
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
WHEN = "time:2026-12-12T00:00:00Z"


class Table:
    def __init__(self):
        self.data = {}
        self.before_guard = None

    def add(self, key, **cells):
        value = {"name": "public summary", "holder": HOLDER, "trigger_kind": "time",
                 "trigger_spec": WHEN, "status": "open", **cells}
        self.data[key] = {"id": key, "created": "2026-12-10T00:00:00Z", "cells": value}

    def rows(self, schema):
        return copy.deepcopy(list(self.data.values()))

    def row(self, schema, rid):
        return copy.deepcopy(self.data.get(rid))

    def guarded(self, schema, rid, cells, expect):
        if self.before_guard:
            self.before_guard()
        row = self.data.get(rid)
        if not row or any(row["cells"].get(k) not in v for k, v in expect.items()):
            return {"written": False}
        row["cells"].update(cells)
        return {"written": True}

    def add_row(self, schema, rid, cells, body):
        if rid in self.data:
            return {"created": False}
        self.add(rid, **cells)
        return {"created": True}


class _Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        p = mock.patch.object(store, "store_path", lambda ws: ws / "state" / "commitments.json")
        p.start()
        self.addCleanup(p.stop)
        for target, value in (("agent_display_name.profile_name", "Pro Dev"),
                              ("agent_display_name.connection_name", ""),
                              ("connections.is_owner_dm", False),
                              ("connections.owner_dm", "!owner:hs"),
                              ("local_task_protocol.host_zone_name", "Europe/Berlin")):
            p = mock.patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.table = Table()
        self.notices = []
        self.overdue = []
        self.pilot = shared.Pilot(ROOM, "core", frozenset({HOLDER}), frozenset({"org/public"}))
        self.h = cli.Hooks(
            env=triggers.Env(now=lambda: NOW, read_room=mock.Mock(), run=mock.Mock()),
            room=lambda ws: (self.table, ROOM), host=lambda: "core", shared=lambda: self.pilot,
            notify_holder=lambda rec, room: self.notices.append((rec["room_row"], room)) or cli.SENT,
            surface_owner=lambda rec, room: self.overdue.append(rec["room_row"]) or cli.SENT,
            wall=lambda: 1000.0, pilot_room=lambda ws, target: (None, "not routed"),
        )

    def due(self):
        return cli.due(self.ws, self.h)

    def propose(self, row="late", option="drop"):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.main(["propose", "--room-row", row, "--option", option, "--because", "It is done."], self.ws, self.h)

class Shared(_Base):
    def test_room_only_row_is_marked_and_sent_once(self):
        self.table.add("row-a")
        self.assertEqual(self.due()["shared_due"], ["row-a"])
        self.due()
        self.assertEqual(self.notices, [("row-a", ROOM)])
        self.assertEqual(self.table.data["row-a"]["cells"]["reminder_state"], "Due")
        self.assertEqual(self.table.data["row-a"]["cells"]["status"], "open")
        self.assertEqual(store.read(self.ws), [])

    def test_malformed_and_out_of_scope_triggers_never_run(self):
        self.table.add("bad", trigger_spec="secret invalid free text")
        self.table.add("shell", trigger_kind="check", trigger_spec="check:file_exists private")
        self.table.add("reply", trigger_kind="reply",
                       trigger_spec="reply:!other:example.invalid/@owner:example.invalid")
        self.table.add("private-pr", trigger_kind="pr", trigger_spec="pr:org/private#99:merged")
        self.table.add("not-allowed", holder="@stranger:example.invalid")
        errors = self.due()["errors"]
        self.assertEqual(len(errors), 5, errors)
        self.assertNotIn("secret invalid free text", str(errors))
        self.assertEqual(self.notices, [])
        self.h.env.read_room.assert_not_called()
        self.h.env.run.assert_not_called()

    def test_closed_room_rows_do_not_send_or_reopen(self):
        self.table.add("done", status="done")
        self.table.add("dropped", status="dropped")
        self.table.add("race")
        self.table.before_guard = lambda: self.table.data["race"]["cells"].update(status="done")
        self.due()
        self.assertEqual(self.notices, [])
        self.assertEqual(self.table.data["race"]["cells"]["status"], "done")

    def test_room_closure_closes_mirrored_local_record(self):
        rec = store.add(self.ws, asked_by="@owner:example.invalid", quote="private words", holder=HOLDER,
                        trigger=WHEN, action="private action", from_task="t", summary="public summary")
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="dropped", commitment_id=rec["id"], host="core")
        self.due()
        self.assertEqual(store.read(self.ws)[0]["status"], "dropped")
        self.assertEqual(self.notices, [])
        self.assertEqual(self.overdue, [])

    def test_other_hosts_and_other_rooms_do_not_scan(self):
        self.table.add("row-a")
        self.h.host = lambda: "not-core"
        self.due()
        self.h.host = lambda: "core"
        self.h.room = lambda ws: (self.table, "!wrong:example.invalid")
        self.assertIn("not routed", str(self.due()["errors"]))
        self.assertEqual(self.notices, [])

    def test_shared_scan_does_not_move_the_existing_local_mirror(self):
        self.table.add("row-a")
        local = Table()
        self.h.room = lambda ws: (local, "!private:example.invalid")
        self.h.pilot_room = lambda ws, target: (self.table, ROOM)
        self.due()
        self.assertEqual(self.notices, [("row-a", ROOM)])
        self.assertEqual(local.data, {})

    def clocked(self, start=NOW):
        clock = [start]
        self.h.env = triggers.Env(now=lambda: clock[0], read_room=mock.Mock(), run=mock.Mock())
        p = mock.patch.object(store, "now_iso", lambda: clock[0].isoformat())
        p.start()
        self.addCleanup(p.stop)
        return clock

    def test_overdue_before_its_trigger_reminds_the_holder_then_asks_once(self):
        self.table.add("overdue", deadline="2026-12-11T00:00:00Z",
                       trigger_spec="time:2026-12-15T00:00:00Z")
        clock = self.clocked()
        self.due()
        self.assertEqual((self.notices, self.overdue), ([("overdue", ROOM)], []))
        self.assertNotIn("reminder_state", self.table.data["overdue"]["cells"])
        clock[0] = NOW + timedelta(hours=1)
        self.assertEqual([r["room_row"] for r in self.due()["unproposed"]], ["overdue"])
        self.assertEqual((self.overdue, self.propose("overdue")), ([], 0))
        self.due()
        [left] = self.due()["left_open"]
        self.assertIn("STILL OPEN: Commitments table row overdue, held by Pro Dev", cli.left_open_line(left))
        self.assertEqual(self.overdue, ["overdue"])
        self.assertEqual(len(self.notices), 1)

    def test_an_early_reminder_goes_out_once_at_deadline_minus_lead(self):
        self.table.add("soon", deadline="2026-12-13T02:00:00Z", trigger_spec="time:2026-12-13T01:30:00Z")
        clock = self.clocked()
        sent = []
        self.h.notify_holder = lambda rec, room: sent.append(dict(rec)) or cli.SENT
        clock[0] = NOW + timedelta(minutes=59)
        self.assertEqual(self.due()["shared_due"], [])
        self.assertEqual(sent, [])
        clock[0] = NOW + timedelta(minutes=60)
        self.due()
        self.assertEqual([(r["room_row"], r["status"], r["summary"]) for r in sent],
                         [("soon", "open", "public summary")])
        clock[0] = NOW + timedelta(minutes=91)
        self.assertEqual(self.due()["shared_due"], ["soon"])
        self.due()
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.table.data["soon"]["cells"]["reminder_state"], "Due")

    def test_escalate_mentions_the_holder_once_and_asks_the_owner_again_after_the_wait(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        self.propose()
        clock[0] = NOW + timedelta(hours=1)
        self.due()
        self.assertEqual(self.overdue, ["late"])
        self.assertEqual(self.propose(), 2, "the owner has it already")
        calls = []
        self.h.escalate_holder = cli._escalate_holder
        with mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["escalate", "--room-row", "late"], self.ws, self.h), 0)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["escalate", "--room-row", "late"], self.ws, self.h), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2:4], ["mention", HOLDER])
        self.assertIn("Urgent: ", calls[0][4])
        self.assertIn("public summary (due ", calls[0][4])
        asked = []
        self.h.surface_owner = lambda rec, room: asked.append(dict(rec)) or cli.SENT
        clock[0] = NOW + timedelta(hours=1, minutes=29)
        self.due()
        self.assertEqual((asked, self.propose(option="escalate"), self.propose()), ([], 2, 0))
        clock[0] = NOW + timedelta(hours=1, minutes=30)
        self.due()
        self.due()
        self.assertEqual([(r["room_row"], bool(r.get("escalated_at"))) for r in asked], [("late", True)])

    def test_the_lead_is_reminded_ever_later_and_the_owner_asked_once_with_a_proposal(self):
        lead = "@lead:example.invalid"
        self.h.lead_agent = lambda: lead
        told, asked = [], []
        self.h.notify_lead = lambda rec, room, who: told.append((rec["room_row"], room, who)) or cli.SENT
        self.h.surface_owner = lambda rec, room: asked.append(dict(rec)) or cli.SENT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        clock[0] = NOW + timedelta(hours=1)
        out = self.due()
        self.assertEqual((told, asked, out["lead_notified"]), ([("late", ROOM, lead)], [], [f"{ROOM}/late"]))
        for hours, times in ((1.9, 1), (2, 2), (3.9, 2), (4, 3), (100, 4)):
            clock[0] = NOW + timedelta(hours=hours)
            [row] = self.due()["unproposed"]
            self.assertEqual((len(told), asked, row["room_row"]), (times, [], "late"), hours)
        self.assertIn("propose --room-row late --option drop|wait|escalate", cli.unproposed_line(row))
        self.propose()
        self.assertEqual(self.due()["unproposed"], [])
        self.due()
        self.assertEqual([(r["room_row"], r["lead"], r["proposal"]["because"]) for r in asked], [("late", lead, "It is done.")])

    def test_a_row_whose_action_text_is_emptied_after_the_proposal_is_listed_and_not_asked_about(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        self.assertEqual(self.propose(), 0)
        clock[0] = NOW + timedelta(hours=1)
        for name in ("", " ", None):
            self.table.data["late"]["cells"]["name"] = name
            [row] = self.due()["unproposed"]
            self.assertEqual(self.overdue, [])
            self.assertIn("fill in the row's Action text", cli.unproposed_line(row))
            self.assertNotIn("commitments.py summary", cli.unproposed_line(row))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.main(["propose", "--room-row", "late", "--option", "drop", "--because", "x"], self.ws, self.h), 2)
        self.assertIn("fill in the row's Action text", err.getvalue())
        self.table.data["late"]["cells"]["name"] = "public summary"
        self.due()
        self.assertEqual(self.overdue, ["late"], "and with the text back, asked once")

    def test_a_holder_who_is_the_lead_is_the_cores_to_look_into(self):
        self.h.lead_agent = lambda: HOLDER
        self.h.notify_lead = mock.Mock()
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        clock[0] = NOW + timedelta(hours=1)
        self.assertEqual([r["room_row"] for r in self.due()["unproposed"]], ["late"])
        self.assertEqual(self.overdue, [])
        self.h.notify_lead.assert_not_called()

    def test_a_lead_notice_that_was_not_sent_is_tried_again_and_never_handed_to_the_owner(self):
        self.h.lead_agent = lambda: "@lead:example.invalid"
        tries = []
        self.h.notify_lead = lambda rec, room, who: tries.append(rec["room_row"]) or cli.NOT_SENT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        for hours in (1, 3):
            clock[0] = NOW + timedelta(hours=hours)
            self.assertEqual(len(self.due()["unproposed"]), 1)
        self.assertEqual((self.overdue, tries), ([], ["late", "late"]))

    def test_overlapping_scans_tell_the_lead_and_ask_the_owner_once(self):
        self.h.lead_agent = lambda: "@lead:example.invalid"
        tries, asked, inner = [], [], []

        def tell(rec, room, who):
            tries.append(rec["room_row"])
            inner.append(self.due())
            return cli.SENT

        def surface(rec, room):
            inner.append(self.due())
            asked.append(rec["room_row"])
            return cli.SENT
        self.h.notify_lead, self.h.surface_owner = tell, surface
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        clock[0] = NOW + timedelta(hours=1)
        self.due()
        self.propose()
        self.due()
        self.assertEqual((tries, asked), (["late"], ["late"]))
        self.assertEqual([(o["lead_notified"], o["surfaced"]) for o in inner], [([], []), ([], [])])

    def test_a_question_that_was_not_sent_is_asked_again(self):
        self.h.surface_owner = lambda rec, room: cli.NOT_SENT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        self.due()
        self.propose()
        clock[0] = NOW + timedelta(hours=1)
        self.due()
        asked = []
        self.h.surface_owner = lambda rec, room: asked.append(rec["room_row"]) or cli.SENT
        self.due()
        self.due()
        self.assertEqual(asked, ["late"])

    def test_the_lead_of_a_table_in_the_owners_dm_is_not_marked_as_told(self):
        self.h.lead_agent, told = lambda: "@lead:example.invalid", []
        self.h.notify_lead = lambda rec, room, who: told.append(who) or cli.KEPT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        for in_dm, want in ((True, []), (False, ["@lead:example.invalid"])):
            with mock.patch("connections.is_owner_dm", return_value=in_dm):
                for _ in range(2):
                    clock[0] += timedelta(hours=1)
                    out = self.due()
            self.assertEqual(len(out["unproposed"]), 1)
            self.assertEqual(told[:1], want)

    def test_escalate_asks_the_lead_to_find_a_solution_for_a_room_row(self):
        lead = "@lead:example.invalid"
        self.h.lead_agent = lambda: lead
        self.h.notify_lead = lambda rec, room, who: cli.SENT
        asked, calls = [], []
        self.h.surface_owner = lambda rec, room: asked.append(dict(rec)) or cli.SENT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        for hours in (0, 1, 2):
            clock[0] = NOW + timedelta(hours=hours)
            self.due()
            if hours == 1:
                self.propose()
        self.assertEqual(len(asked), 1)
        self.h.escalate_holder = mock.Mock()
        with mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["escalate", "--room-row", "late"], self.ws, self.h), 0)
        self.h.escalate_holder.assert_not_called()
        self.assertEqual(calls[0][2:4], ["mention", lead])
        self.assertIn("URGENT, the owner asked you to find a solution", calls[0][4])
        self.assertIn("change the row's Holder", calls[0][4])
        clock[0] = NOW + timedelta(hours=2, minutes=30)
        self.due()
        self.assertEqual(len(asked), 1, "the escalation answered the earlier proposal")
        self.propose()
        self.due()
        self.due()
        self.assertEqual([(r.get("escalated_to"), r.get("lead")) for r in asked[1:]], [(lead, lead)])
        question = cli.owner_question(asked[1])[0]
        self.assertIn("was asked to find a solution for Pro Dev's commitment in the shared Commitments table",
                      question)

    def test_an_uncertain_room_row_escalation_expires_and_the_owner_is_asked_without_a_new_click(self):
        lead = "@lead:example.invalid"
        self.h.lead_agent = lambda: lead
        self.h.notify_lead = lambda rec, room, who: cli.SENT
        sends, asked = [], []
        self.h.escalate_lead = lambda rec, room, who: sends.append(who) or cli.UNCERTAIN
        self.h.surface_owner = lambda rec, room: asked.append(dict(rec)) or cli.SENT
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = self.clocked()
        for hours in (0, 1, 2):
            clock[0] = NOW + timedelta(hours=hours)
            self.due()
            if hours == 1:
                self.propose()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["escalate", "--room-row", "late"], self.ws, self.h), 1)
        clock[0] = NOW + timedelta(hours=3)
        self.due()
        self.assertEqual(len(asked), 1)
        self.h.wall = lambda: 1000.0 + cli.LEASE_SEC + 1
        out = self.due()
        self.assertTrue(any("an earlier escalation may or may not have gone out" in e for e in out["errors"]))
        clock[0] = NOW + timedelta(hours=3, minutes=29)
        self.due()
        self.assertEqual(len(asked), 1)
        self.propose()
        clock[0] = NOW + timedelta(hours=3, minutes=30)
        self.due()
        self.due()
        self.assertEqual((sends, len(asked)), ([lead], 2))
        self.assertEqual((asked[1]["escalated_to"], asked[1]["escalated_at_uncertain"]), (lead, True))

    def drop_click(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["on-click", "--label", "Drop it", "--context", "Commitments table row late; holder x."],
                          self.ws, self.h)
        return rc, out.getvalue()

    def test_a_shared_drop_click_stays_pending_until_the_row_reads_dropped(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        rc, out = self.drop_click()
        self.assertEqual(rc, 3)
        self.assertIn("pending: late: set the row's Status to Dropped", out)
        self.table.row = mock.Mock(side_effect=OSError("down"))
        rc, out = self.drop_click()
        self.assertEqual(rc, 3)
        self.assertIn("could not read the row back (OSError)", out)
        del self.table.row
        self.table.data["late"]["cells"]["status"] = "dropped"
        self.assertEqual(self.drop_click(), (0, "late: dropped (the row reads dropped)\n"))

    def test_the_lead_notice_reads_plainly(self):
        calls = []
        rec = {"room_row": "r1", "holder": HOLDER, "summary": "public summary", "status": "due",
               "deadline": "2026-12-11T00:00:00Z", "notified_at": "t"}
        with mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            self.assertEqual(cli._notify_lead(rec, ROOM, "@lead:example.invalid"), cli.SENT)
            self.assertEqual(cli._notify_lead(rec, None, "@lead:example.invalid"), cli.NOT_SENT)
        self.assertEqual(calls[0][2:4], ["mention", "@lead:example.invalid"])
        self.assertTrue(calls[0][4].startswith("Pro Dev's commitment in the shared Commitments table is past "
                                               "due: public summary. It was due Fri Dec 11, 1:00 AM CET"))
        self.assertIn("propose --room-row r1 --option drop|wait|escalate", calls[0][4])
        self.assertIn("change the row's Holder", calls[0][4])
        self.assertIn("set the row's Status to Done or Dropped", calls[0][4])
        self.assertIn('reply here with exactly: "row r1: drop, because ', calls[0][4])

    def test_escalate_refuses_a_closed_or_unknown_room_row(self):
        self.table.add("closed", status="done")
        for rid in ("closed", "missing", "../bad"):
            with self.assertRaises(ValueError):
                cli.escalate(self.ws, self.h, room_row=rid)
        self.h.shared = lambda: None
        with self.assertRaises(ValueError):
            cli.escalate(self.ws, self.h, room_row="closed")
        self.h.shared = lambda: self.pilot
        self.h.room = lambda ws: (None, "offline")
        with self.assertRaises(ValueError):
            cli.escalate(self.ws, self.h, room_row="closed")

    def test_an_overdue_row_is_surfaced_only_after_its_holders_grace(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock = [NOW]
        self.h.env = triggers.Env(now=lambda: clock[0], read_room=mock.Mock(), run=mock.Mock())
        with mock.patch.object(store, "now_iso", lambda: clock[0].isoformat()):
            self.due()
            self.propose()
            self.assertEqual((self.notices, self.overdue), ([("late", ROOM)], []))
            clock[0] = NOW + timedelta(minutes=59)
            self.due()
            self.assertEqual(self.overdue, [])
            clock[0] = NOW + timedelta(minutes=60)
            self.due()
            self.due()
        self.assertEqual(self.overdue, ["late"])

    def test_an_overlapping_scan_waits_for_a_reminder_still_in_flight(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        clock, inner = [NOW], []
        self.h.env = triggers.Env(now=lambda: clock[0], read_room=mock.Mock(), run=mock.Mock())

        def notify(rec, room):
            clock[0] = NOW + timedelta(hours=2)
            inner.append(self.due()["surfaced"])
            clock[0] = NOW
            return cli.UNCERTAIN
        self.h.notify_holder = notify
        with mock.patch.object(store, "now_iso", lambda: clock[0].isoformat()):
            self.due()
            clock[0] = NOW + timedelta(hours=3)
            self.due()
            self.assertEqual((inner, self.overdue), ([[]], []))
            self.h.wall = lambda: 1000.0 + cli.LEASE_SEC + 1
            self.due()
            self.propose()
            clock[0] = NOW + timedelta(hours=4)
            asked = []
            self.h.surface_owner = lambda rec, room: asked.append(dict(rec)) or cli.SENT
            self.due()
        self.assertEqual(len(asked), 1)
        self.assertTrue(asked[0]["notified_at_uncertain"])

    def test_a_row_closed_within_the_grace_is_never_surfaced(self):
        self.table.add("late", deadline="2026-12-11T00:00:00Z")
        with mock.patch.object(store, "now_iso", lambda: NOW.isoformat()):
            self.due()
        self.table.data["late"]["cells"]["status"] = "done"
        self.h.env = triggers.Env(now=lambda: NOW + timedelta(hours=2), read_room=mock.Mock(), run=mock.Mock())
        self.due()
        self.assertEqual(self.overdue, [])

    def test_overlapping_passes_send_once(self):
        self.table.add("overlap")
        entered, release = threading.Event(), threading.Event()
        real = self.h.notify_holder

        def blocked(rec, room):
            entered.set()
            self.assertTrue(release.wait(5), "test did not release the first reminder")
            return real(rec, room)

        self.h.notify_holder = blocked
        t = threading.Thread(target=self.due)
        t.start()
        try:
            self.assertTrue(entered.wait(5))
            self.due()
        finally:
            release.set()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.notices, [("overlap", ROOM)])

    def test_unknown_send_not_retried_after_claim_expires(self):
        self.table.add("unknown")
        send = mock.Mock(return_value=cli.UNCERTAIN)
        self.h.notify_holder = send
        self.due()
        self.h.wall = lambda: 1000 + cli.LEASE_SEC + 1
        errors = self.due()["errors"]
        self.assertIn("not repeated", str(errors))
        self.due()
        self.assertEqual(send.call_count, 1)



class PilotConfig(unittest.TestCase):
    KEYS = ("COMMITMENTS_SHARED_ROOM", "COMMITMENTS_SHARED_SCANNER_HOST",
            "COMMITMENTS_SHARED_HOLDERS", "COMMITMENTS_SHARED_PUBLIC_REPOS")

    def read(self, cfg, env=None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        manifest = Path(td.name) / "manifest.json"
        manifest.write_text(json.dumps({"config": cfg}))
        with mock.patch.object(shared, "MANIFEST", manifest), \
                mock.patch("skill_config.dotenv_value", return_value=""), \
                mock.patch.dict("os.environ", env or {}, clear=True):
            err = io.StringIO()
            with redirect_stderr(err):
                return shared.configured(), err.getvalue()

    def test_the_shipped_manifest_declares_every_key_and_is_off(self):
        declared = json.loads((SCRIPTS.parent / "manifest.json").read_text())["config"]
        self.assertEqual({k for k in declared if k.startswith("COMMITMENTS_SHARED_")}, set(self.KEYS))
        self.assertEqual(declared["COMMITMENTS_SHARED_ROOM"], "")

    def test_off_by_default(self):
        cfg = {k: "" for k in self.KEYS}
        self.assertEqual(self.read(cfg), (None, ""))

    def test_a_manifest_value_turns_it_on(self):
        cfg = {"COMMITMENTS_SHARED_ROOM": ROOM, "COMMITMENTS_SHARED_SCANNER_HOST": "core",
               "COMMITMENTS_SHARED_HOLDERS": f"{HOLDER} @b:example.invalid",
               "COMMITMENTS_SHARED_PUBLIC_REPOS": "Org/Public"}
        pilot, _ = self.read(cfg)
        self.assertEqual(pilot, shared.Pilot(ROOM, "core", frozenset({HOLDER, "@b:example.invalid"}),
                                             frozenset({"org/public"})))

    def test_env_overrides_the_manifest(self):
        cfg = {"COMMITMENTS_SHARED_ROOM": ROOM, "COMMITMENTS_SHARED_HOLDERS": HOLDER}
        pilot, _ = self.read(cfg, {"COMMITMENTS_SHARED_ROOM": "!other:example.invalid"})
        self.assertEqual(pilot.room, "!other:example.invalid")

    def test_a_malformed_holder_fails_closed_and_is_reported(self):
        cfg = {"COMMITMENTS_SHARED_ROOM": ROOM, "COMMITMENTS_SHARED_HOLDERS": f"{HOLDER} not-an-mxid"}
        pilot, err = self.read(cfg)
        self.assertIsNone(pilot)
        self.assertIn("COMMITMENTS_SHARED_HOLDERS", err)

class SharedBranches(_Base):
    def record(self):
        return store.add(self.ws, asked_by="@owner:example.invalid", quote="private words", holder=HOLDER,
                         trigger=WHEN, action="private action", from_task="t", summary="public summary")

    def test_local_open_closes_a_row_the_room_closed(self):
        rec = self.record()
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="open", commitment_id=rec["id"])
        self.assertTrue(shared.local_open(self.table, self.ws, rec["id"]))
        self.table.data[rid]["cells"]["status"] = "done"
        self.assertFalse(shared.local_open(self.table, self.ws, rec["id"]))
        self.assertEqual(store.read(self.ws)[0]["status"], "done")
        self.assertTrue(shared.local_open(self.table, self.ws, "cm-missing"))

    def test_invalid_cells_are_skipped_not_run(self):
        self.table.add("long", trigger_spec="time:" + "x" * 600)
        self.table.add("deadline", deadline=5)
        self.table.add("no-created", trigger_kind="reply", trigger_spec=f"reply:{ROOM}/@o:example.invalid")
        del self.table.data["no-created"]["created"]
        self.assertEqual(len(self.due()["errors"]), 3)
        self.assertEqual(self.notices, [])

    def test_a_future_trigger_without_deadline_waits(self):
        self.table.add("later", trigger_spec="time:2099-01-01T00:00:00Z")
        out = self.due()
        self.assertEqual((out["shared_due"], out["errors"], self.notices), ([], [], []))

    def test_an_already_due_row_is_still_notified_once(self):
        self.table.add("again", reminder_state="Due")
        self.due()
        self.due()
        self.assertEqual(self.notices, [("again", ROOM)])

    def test_an_overdue_row_changed_before_the_notice_is_not_surfaced(self):
        self.table.add("moved", trigger_spec="time:2099-01-01T00:00:00Z", deadline="2026-12-01T00:00:00Z")
        real = self.table.row
        self.table.row = lambda schema, rid: {**real(schema, rid), "cells": {**real(schema, rid)["cells"], "holder": "@x:y.z"}}
        self.due()
        self.assertEqual(self.overdue, [])

    def test_a_throwing_send_is_reported_and_not_repeated(self):
        self.table.add("boom")
        self.h.notify_holder = mock.Mock(side_effect=RuntimeError("down"))
        self.assertIn("notice held (RuntimeError)", self.due()["errors"][0])

    def test_an_unreadable_room_is_reported_and_holds_local_notices(self):
        self.record()
        self.table.rows = mock.Mock(side_effect=OSError("down"))
        out = self.due()
        self.assertIn("shared room read failed (OSError)", out["errors"])
        self.assertEqual(self.notices, [])

    def test_a_failed_recheck_sends_no_local_notice(self):
        self.record()
        with mock.patch.object(shared, "local_open", side_effect=OSError("down")):
            out = self.due()
        self.assertTrue(any("could not recheck room status" in e for e in out["errors"]))

    def test_the_cli_prints_a_shared_due_row(self):
        buf = io.StringIO()
        with mock.patch.object(cli, "due", return_value={"due": [], "shared_due": ["row-b"], "errors": []}), \
                redirect_stdout(buf):
            cli.main(["due"], self.ws, self.h)
        self.assertIn("Shared commitment row-b is due", buf.getvalue())

    def test_room_row_notices_name_the_row_and_grant_nothing(self):
        calls, found = [], {"option": "drop", "because": "It is done.", "at": NOW.isoformat()}
        with mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            self.assertEqual(cli._notify_holder({"room_row": "r1", "holder": HOLDER}, ROOM), cli.SENT)
            self.assertEqual(cli._surface_owner({"room_row": "r1", "deadline": "d", "summary": "s", "proposal": found}, ROOM), cli.SENT)
        self.assertNotIn("r1", calls[0][-2])
        said = cli.holder_text({"room_row": "r1", "holder": HOLDER, "status": "due"})
        self.assertIn("row r1 is due", said)
        self.assertIn("not permission to act", said)
        self.assertIn("The holder's commitment in the shared Commitments table is past due", calls[1][2])
        self.assertNotIn("r1", calls[1][2])
        with mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, "")):
            cli._surface_owner({"room_row": "r1", "holder": HOLDER, "deadline": "d", "notified_at": "t",
                                "notified_at_uncertain": True, "summary": "s", "proposal": found}, ROOM)
        self.assertIn("I tried to remind Pro Dev at t, but it may not have reached them",
                      calls[2][2])
        self.assertNotIn(HOLDER, calls[2][2])


class OwnersDm(_Base):
    def test_a_table_in_the_owners_dm_posts_nothing_and_hands_the_row_to_this_agent_once(self):
        self.table.add("r1")
        self.h.notify_holder, calls = cli._notify_holder, []
        with mock.patch("connections.is_owner_dm", return_value=True), \
                mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            first, second = self.due(), self.due()
        self.assertEqual([rec["room_row"] for _ok, rec in first["kept"]], ["r1"])
        self.assertNotIn("kept", second)
        self.assertEqual(second["shared_kept"], ["r1"])
        self.assertEqual(calls, [])


class SelfHolder(_Base):
    """A row held by the scanning agent itself is surfaced locally and never mentioned in the room."""

    def run_scan(self, holder, me):
        self.pilot = shared.Pilot(ROOM, "core", frozenset({holder}), frozenset({"org/public"}))
        self.table.add("r1", holder=holder)
        calls = []
        self.h.notify_holder = cli._notify_holder
        with mock.patch.object(cli, "_self_mxid", lambda: me), \
                mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            out = self.due()
        return out, calls

    def test_own_row_posts_nothing_and_is_listed_once(self):
        out, calls = self.run_scan(HOLDER, HOLDER)
        self.assertEqual(calls, [])
        self.assertEqual(out["self_due"], [f"{ROOM}/r1"])
        self.assertEqual(out["notified"], [])
        rec = next(r for r in store.mutate_shared(self.ws, list) if r["id"] == f"{ROOM}/r1")
        self.assertTrue(rec["notified_at"] and rec["notified_at_local"])
        self.assertEqual(self.due()["self_due"], [])

    def test_own_row_line_is_printed_by_the_cli(self):
        buf = io.StringIO()
        with mock.patch.object(cli, "due", return_value={"due": [], "shared_due": [], "errors": [],
                                                           "self_due": ["row-c"]}), redirect_stdout(buf):
            cli.main(["due"], self.ws, self.h)
        self.assertIn("row-c is due and held by this agent itself; no room mention", buf.getvalue())

    def test_another_holders_row_is_mentioned_as_before(self):
        out, calls = self.run_scan(HOLDER, "@scanner:example.invalid")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2:4], ["mention", HOLDER])
        self.assertEqual(out["self_due"], [])
        self.assertEqual(out["notified"], [f"{ROOM}/r1"])

    def test_own_row_needs_no_room_to_surface(self):
        with mock.patch.object(cli, "_self_mxid", lambda: HOLDER):
            self.assertEqual(cli._notify_holder({"id": "cm-1", "holder": HOLDER}, None), cli.SELF)
        with mock.patch.object(cli, "_self_mxid", lambda: "@other:example.invalid"):
            self.assertEqual(cli._notify_holder({"id": "cm-1", "holder": HOLDER}, None), cli.NOT_SENT)

    def test_the_agent_a_second_connection_posts_as_never_mentions_itself(self):
        import channel_credentials
        rec, calls = {"id": "cm-1", "holder": HOLDER, "action": "a", "deadline": "2026-01-01T00:00:00+00:00"}, []
        posts_as = {ROOM: HOLDER}.get
        with mock.patch.object(cli, "_self_mxid", lambda: "@primary:example.invalid"), \
                mock.patch.object(channel_credentials, "room_agent_mxid", posts_as), \
                mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            for ask in (cli._notify_holder(rec, ROOM), cli._escalate_holder(rec, ROOM),
                        cli._notify_lead(rec, ROOM, HOLDER), cli._escalate_lead(rec, ROOM, HOLDER)):
                self.assertEqual(ask, cli.SELF)
            self.assertEqual(calls, [])
            self.assertEqual(cli._notify_holder(rec, "!other:example.invalid"), cli.SENT)
            self.assertEqual(cli._notify_holder({**rec, "holder": "@primary:example.invalid"}, ROOM), cli.SELF)
        with mock.patch.object(channel_credentials, "room_agent_mxid", side_effect=RuntimeError("none")):
            self.assertEqual(cli._sender_mxid(ROOM), "")

    def test_unreadable_own_identity_still_mentions_the_holder(self):
        import agent_display_name
        calls = []
        for failing in (mock.Mock(return_value=""), mock.Mock(side_effect=RuntimeError("no identity"))):
            with mock.patch.object(agent_display_name, "agent_mxid", failing), \
                    mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
                self.assertEqual(cli._notify_holder({"id": "cm-1", "holder": HOLDER, "action": "a"}, ROOM), cli.SENT)
        self.assertEqual(len(calls), 2)

    def test_a_local_row_held_by_this_agent_is_listed_not_mentioned(self):
        self.pilot = None
        rec = store.add(self.ws, asked_by="owner", quote="q", holder=HOLDER, trigger=WHEN,
                        action="do it", from_task="t-1")
        calls = []
        self.h.shared = lambda: None
        self.h.notify_holder = cli._notify_holder
        with mock.patch.object(cli, "_self_mxid", lambda: HOLDER), \
                mock.patch.object(triggers, "_run", lambda argv, **kw: calls.append(argv) or (0, '{"ok": true}')):
            out = self.due()
        self.assertEqual((calls, out["self_due"]), ([], [rec["id"]]))

    def test_a_row_closed_before_the_send_is_not_notified_either_way(self):
        self.table.before_guard = lambda: self.table.data["r1"]["cells"].update(status="done")
        out, calls = self.run_scan(HOLDER, HOLDER)
        self.assertEqual((calls, out["self_due"], out["notified"]), ([], [], []))


class SharedSync(_Base):
    def sync(self):
        rec = store.add(self.ws, asked_by="@o:example.invalid", quote="q", holder=HOLDER, trigger=WHEN,
                        action="a", from_task="t", summary="public summary")
        return rec, lambda: store.sync(self.ws, self.table, "core", shared=True)

    def test_a_new_record_is_filed(self):
        rec, run = self.sync()
        self.assertEqual(run()[0], [rec["id"]])
        self.assertIn(store.row_id(rec["id"]), self.table.data)

    def test_a_row_closed_in_the_room_closes_the_record_and_is_not_written(self):
        rec, run = self.sync()
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="dropped")
        run()
        self.assertEqual(store.read(self.ws)[0]["status"], "dropped")
        self.assertEqual(self.table.data[rid]["cells"]["status"], "dropped")

    def test_an_open_row_gets_a_guarded_write_that_leaves_status_alone(self):
        rec, run = self.sync()
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="in progress")
        run()
        cells = self.table.data[rid]["cells"]
        self.assertEqual((cells["status"], cells["reminder_state"]), ("in progress", ""))

    def test_a_due_record_writes_due_as_reminder_state(self):
        rec, run = self.sync()
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="open")
        store.mutate(self.ws, lambda rs: [r.update(status="due", rev=r["rev"] + 1) for r in rs])
        run()
        self.assertEqual(self.table.data[rid]["cells"]["reminder_state"], "Due")

    def test_a_lost_guard_leaves_the_record_held(self):
        rec, run = self.sync()
        rid = store.row_id(rec["id"])
        self.table.add(rid, status="open")
        self.table.before_guard = lambda: self.table.data[rid]["cells"].update(status="done")
        self.assertEqual(run()[0], [])


class RoomOverride(unittest.TestCase):
    def test_the_override_scopes_only_that_adapter_call(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        ws = Path(td.name)
        adapter = ws / "adapter.py"
        adapter.write_text("class S:\n    client = 'C'\n"
                           "def room_store(ws, environ=None):\n"
                           "    return S(), (environ or {}).get('PENDING_QUESTIONS_ROOM', 'default')\n")
        self.assertEqual(store.room_client(ws, adapter, room_override="!x:y.z"), ("C", "!x:y.z"))
        self.assertEqual(store.room_client(ws, adapter), ("C", "default"))


if __name__ == "__main__":
    unittest.main()
