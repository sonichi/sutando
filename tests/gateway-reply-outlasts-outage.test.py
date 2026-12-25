#!/usr/bin/env python3
"""A reply outlasts a day-long outage, says when it was written if it arrives late, and is never
lost in silence: the owner is told once the server answers again. With controlled time."""
from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
os.environ["TZ"] = "UTC"
time.tzset()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import local_task_protocol, outbox, proactive_routing, remote_gateway_bridge as gw  # noqa: E402
from ag2_sparrow.delivery_core import provider_ag2space  # noqa: E402

ASKED, LINK = "$asked-1", "https://matrix.to/#/!room:example.org/$asked-1"
ROOM, OWNER_DM, TID = "!room:example.org", "!dm:example.org", "task-1"
AGENT, OWNER, NEXT_OWNER = "@agent:example.org", "@owner:example.org", "@next:example.org"
START = 1_800_013_800.0         # 11:50 AM UTC
MINUTE, HOUR = 60.0, 3600.0


VERIFIED_CONNECTION, REQ = gw._verified_connection, gw._req


# The beginning of a real block page, as seen once; the rest of that page is assumed to change nothing.
REAL_PAGE = (b'<!DOCTYPE html>\n<!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]-->\n'
             b'<!--[if IE 7]>    <html class="no-js ie7 oldie" lang="en-US"> <![endif]-->\n'
             b'<!--[if IE 8]>    <html class="no-js ie8 oldie" lang="en-US"> <![endif]-->\n'
             b'<!--[if gt IE 8]><!--> <html class="no-js" lang="en-US"> <!--<![endif]-->\n<head>\n'
             b'<title>Attention Required! | Cloudflare</title>\n')


def block_page(page=REAL_PAGE, code=403):
    return urllib.error.HTTPError("https://gateway.invalid", code, "x", {"CF-RAY": "8f2c1a9b7d3e4f50-LAX"}, io.BytesIO(page))


class Gateway:
    """Recognises a result by its id, as the real one does."""

    def __init__(self):
        self.down = None                # an HTTP code, "timeout" or "empty"
        self.lands = False              # whether a failing request still lands
        self.dead, self.blocks = False, ("curl",)
        self.posts, self.accepted = 0, {}
        self.rooms = {ROOM: {AGENT, OWNER, "@guest:example.org"}}
        self.owner, self.members, self.dms, self.dm_trouble = OWNER, {AGENT, OWNER}, [], None

    def request(self, method, path, payload=None, **_kw):
        if path.endswith("/delivery"):
            return {"status": "dead", "reason": "send-failed: M_FORBIDDEN", "terminal": True}
        if path == "/v1/agents":
            return {"agents": [{"id": AGENT, "owner": self.owner, "owner_dm_room": OWNER_DM}]}
        self.posts += 1
        passes = self.down == "filter" and not any(w in payload["body"] for w in self.blocks)
        if self.down is None or self.lands or passes:
            duplicate = payload["id"] in self.accepted
            self.accepted.setdefault(payload["id"], dict(payload))
        if self.down == "timeout":
            raise TimeoutError("cut")
        if self.down == "empty":
            return {}
        if self.down == "filter" and any(w in payload["body"] for w in self.blocks):
            raise block_page()
        if self.down == "filter":
            return {"ok": True, "duplicate": False}
        if self.down:
            raise urllib.error.HTTPError("https://gateway.invalid", self.down, "x", {}, io.BytesIO(b"{}"))
        return {"ok": True, "duplicate": duplicate, **({"delivery_readable": True} if self.dead else {})}


class OutageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.results, self.tasks, self.state = (root / d for d in ("results", "tasks", "state"))
        for d in (self.results, self.tasks, self.state):
            d.mkdir()
        self.now, self.server, self.logs = START, Gateway(), []
        self.dm, self.owner = OWNER_DM, OWNER
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in dict(
                RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive",
                UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered", TASKS_DIR=self.tasks,
                _STATE=self.state, DEDUP_ALIAS_FILE=self.state / "aliases.json",
                TASK_ROOMS_FILE=self.state / "rooms.json", TASK_MEDIA_FILE=self.state / "media.json",
                INFLIGHT_FILE=self.state / "inflight.json", ACK_FIRST_FILE=self.state / "ack-first.json",
                LOST_REPLIES_FILE=self.state / "lost.json", BLOCKED_ANSWERS_FILE=self.state / "blocked.json",
                GATEWAY_STATUS_FILE=self.state / "status.json",
                GATEWAY_INSTANCE="", _INST_SUFFIX="", _DELIVERY_CORE=None, _RELAY_CORE=None,
                _req=self.server.request, _log=self.logs.append, _empty_is_lost=lambda: True,
                resolve_destination=lambda audience, room_id=None: (
                    room_id if audience == gw.CURRENT_ROOM else self.dm),
                _verified_connection=lambda: (AGENT, self.owner), _reenroll_identity=lambda: AGENT,
                _hitl_owner=lambda: self.owner, refresh_routing=lambda *_a: None, _PROACTIVE_CORE=None,
                _room_is_deliverable_here=lambda _room: True, _HOLD_BACKOFF={}, _hold_not_due=lambda _w: False,
                _room_seen=self.room_seen,
                _post_room_message=self.post_dm).items():
            stack.enter_context(patch.object(gw, name, value))
        stack.enter_context(patch.dict(gw._ROUTING, {"owner_dm": OWNER_DM, "checked_owner": OWNER}))
        stack.enter_context(patch.object(outbox, "_activity_completed", return_value=None))
        stack.enter_context(patch.object(time, "time", lambda: self.now))
        self.stack = stack
        self.restart()

    def restart(self):
        gw._DELIVERY_CORE = gw._PROACTIVE_CORE = None
        for core in (gw._delivery_core(), gw._delivery_core("proactive")):
            core.backend.clock = lambda: self.now
            core.provider._sleep = lambda _s: None

    def post_dm(self, room, body, _key, _thread=None, _deadline=None):
        trouble = self.server.dm_trouble
        if trouble is None or trouble in ("cut", "no id"):
            self.server.dms.append((room, body))
        if trouble == "cut":
            raise TimeoutError("cut")
        if trouble == "no id":
            return {"ok": True}
        if trouble:
            raise urllib.error.HTTPError("https://gateway.invalid", trouble, "x", {}, io.BytesIO(b"{}"))
        return {"event_id": f"$event{len(self.server.dms)}"}

    def room_seen(self, room, _timeout):
        ids = self.server.members if room == OWNER_DM else self.server.rooms.get(room)
        return (frozenset(ids), "", True) if ids is not None else (frozenset(), "HTTP 403", False)

    def lose(self, **kw):
        """A reply given up on, and the server answering again."""
        self.reply(**kw)
        self.server.down = 503
        self.run_for(27 * HOUR, [kw.get("tid", TID)], step=900.0)
        self.polled()

    def drain(self, passes=1, step=30.0):
        for _ in range(passes):
            gw._post_ready_results(set())
            with contextlib.suppress(urllib.error.HTTPError):
                gw._post_proactive()
            self.now += step

    def state_of(self, tid=TID):
        return gw._load_lost_replies()[tid].get("state")

    def reply(self, body="The plan is A.", tid=TID, question="What is the plan?"):
        (self.tasks / f"{tid}.txt").write_text(
            f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\ntask_layout: mid\ntask: {question}\n"
            f"room_name: Launch\nsource_message_id: {ASKED}\nuser_id: owner\naccess_tier: owner\n\n===SKILL INSTRUCTIONS===\n1. Read.\n")
        gw._record_task_room(tid, ROOM)
        path = self.results / f"{tid}.txt"
        path.write_text(body)
        os.utime(path, (self.now, self.now))

    def run_for(self, seconds, inflight=(TID,), step=30.0):
        inflight, end = set(inflight), self.now + seconds
        while self.now < end:
            gw._post_ready_results(inflight)
            self.now += step

    def polled(self):
        gw.GATEWAY_STATUS_FILE.write_text(json.dumps({"last_ok_ts": self.now}))

    def text(self, tid=TID):
        return self.server.accepted.get(tid, {}).get("body")

    def notices(self):
        return [p.read_text() for p in sorted(self.results.glob("proactive-owner-notice-lost-replies-*.txt"))]

    def test_a_reply_arrives_once_after_an_outage_of_any_length_under_a_day(self):
        for minutes in (5, 11, 30, 180, 23 * 60):
            for trouble, lands in ((503, False), ("timeout", False), ("timeout", True), (401, False)):
                with self.subTest(minutes=minutes, trouble=trouble, lands=lands):
                    tid = f"task-{minutes}{trouble}{lands}".lower()
                    self.reply(tid=tid)
                    self.server.down, self.server.lands, self.server.posts = trouble, lands, 0
                    self.run_for(minutes * MINUTE, [tid], step=60.0)
                    self.restart()
                    self.server.down, back = None, self.now
                    while (self.results / f"{tid}.txt").exists() and self.now - back < HOUR:
                        self.run_for(30, [tid])
                    self.assertLessEqual(self.now - back, 15.5 * MINUTE)
                    self.assertIn("The plan is A.", self.text(tid))
                    self.assertEqual(outbox.item_status(self.results / ".outbox", tid), "DELIVERED")
        self.assertEqual(self.notices(), [])

    def test_a_reply_outlasts_days_asleep(self):
        for trouble, lands in ((503, False), ("timeout", True)):
            with self.subTest(trouble=trouble):
                tid = f"task-asleep{lands}".lower()
                self.reply(tid=tid)
                self.server.down, self.server.lands = trouble, lands
                self.run_for(5 * MINUTE, [tid], step=1.0)
                self.now += 72 * HOUR
                self.restart()
                self.run_for(MINUTE, [tid], step=1.0)
                self.server.down = None
                self.run_for(16 * MINUTE, [tid], step=1.0)
                self.assertEqual(outbox.item_status(self.results / ".outbox", tid), "DELIVERED")
                self.assertIn("(written on January 15 at 11:50 AM)" if not lands else "The plan is A.", self.text(tid))
                self.now = START
        self.polled()
        self.drain(2)
        self.assertEqual((self.notices(), self.server.dms), ([], []))

    def test_awake_all_day_without_a_connection_it_ends_after_a_day_and_the_owner_hears_once(self):
        self.reply()
        self.server.down = 503
        self.run_for(23 * HOUR)
        self.assertTrue((self.results / f"{TID}.txt").exists())
        self.run_for(1.5 * HOUR)
        self.assertFalse((self.results / f"{TID}.txt").exists())
        self.server.down = None
        for _ in range(3):
            self.polled()
            self.drain(2)
        self.assertEqual(len(self.server.dms), 1)

    def test_the_pauses_grow_to_fifteen_minutes(self):
        self.reply()
        self.server.down = 503
        waits = []
        for _ in range(14):
            before = self.server.posts
            while self.server.posts == before:
                gw._post_ready_results({TID})
                retry = outbox.read_item(self.results / ".outbox", TID)["retry"]
                if self.server.posts == before:
                    self.now = retry["next_attempt_at"]
            waits.append(retry["next_attempt_at"] - self.now)
        self.assertEqual(waits, [2, 4, 8, 16, 32, 64, 128, 256, 512, 900, 900, 900, 900, 900])

    def test_only_a_late_reply_says_when_it_was_written(self):
        for age, redirect, want in (
                (59 * MINUTE, "", "The plan is A."),
                (61 * MINUTE, "", "(written at 11:50 AM)\n\nThe plan is A."),
                (13 * HOUR, "", "(written on January 15 at 11:50 AM)\n\nThe plan is A."),
                (2 * HOUR, f"[channel: {ROOM}]\n",
                 f"[channel: {ROOM}]\n(written at 11:50 AM)\n\nThe plan is A.")):
            with self.subTest(age=age, redirect=redirect):
                self.now, tid = START, f"task-late{int(age)}{len(redirect)}"
                self.reply(redirect + "The plan is A.", tid=tid)
                self.now += age
                self.run_for(30, [tid])
                self.assertEqual(self.text(tid), want)
                stored = json.loads(outbox.read_item(self.results / ".outbox", tid)["payload"])["body"]
                self.assertNotIn("written", stored)

    def test_a_late_lease_close_stays_as_it_is(self):
        self.reply("[no-send]")
        self.now += 2 * HOUR
        self.run_for(30)
        self.assertTrue(self.server.accepted[TID]["no_send"])
        self.assertNotIn("written", self.text())

    def test_an_empty_answer_is_tried_again_under_the_same_id(self):
        for lands in (False, True):
            with self.subTest(lands=lands):
                tid = f"task-empty{lands}".lower()
                self.reply(tid=tid)
                self.server.down, self.server.lands, self.server.posts = "empty", lands, 0
                self.run_for(30, [tid])
                self.assertTrue((self.results / f"{tid}.txt").exists(), "an empty answer counted as a yes")
                self.server.down = None
                self.run_for(MINUTE, [tid])
                self.assertEqual(self.server.posts, 2)
                self.assertEqual(self.text(tid), "The plan is A.")

    def test_the_owner_is_told_of_a_reply_given_up_on_once_the_server_answers(self):
        self.reply()
        self.server.down = 503
        self.polled()
        self.run_for(25 * HOUR, step=300.0)
        self.assertEqual(outbox.read_item(self.results / ".outbox", TID)["reason"], "retry-window-exhausted")
        self.assertEqual(self.notices(), [], "told into the outage, where the notice is lost too")
        self.restart()
        self.polled()
        self.dm = ""
        self.run_for(MINUTE)
        self.assertEqual(self.notices(), [], "no room to tell the owner in yet")
        self.dm = OWNER_DM
        self.run_for(HOUR)
        (notice,) = self.notices()
        self.assertTrue(notice.startswith(f"[channel: {OWNER_DM}]\n"))
        self.assertIn("one of my answers, written on January 15 at 11:50 AM", notice)
        self.assertFalse(any(w in notice for w in ("Launch", ASKED, ROOM)), "a room is named before it was looked at")
        self.assertEqual(self.state_of(), "queued", "written is not told")
        self.drain()
        ((room, text),) = self.server.dms
        self.assertEqual(room, OWNER_DM)
        self.assertIn("one of my answers in Launch, written on January 15 at 11:50 AM, through to the server", text)
        self.assertIn(f"It was for this message: {LINK}", text)
        self.assertNotIn("SKILL", text)
        self.drain(3)
        self.assertEqual(self.state_of(), "told")
        self.assertNotIn("event_id", gw._load_lost_replies()[TID])
        self.assertEqual(len(self.server.dms), 1)

    def test_several_lost_replies_make_one_notice(self):
        tids = [f"task-{n}" for n in range(7)]
        for n, tid in enumerate(tids):
            self.reply(tid=tid, question=f"Question {n}? [file: /tmp/x]")
        self.server.down = 503
        self.run_for(25 * HOUR, tids, step=300.0)
        self.polled()
        self.run_for(30, tids)
        self.assertEqual(len(self.notices()), 1)
        self.drain()
        ((_room, notice),) = self.server.dms
        self.assertEqual(notice.count(f": {LINK}"), 5)
        self.assertIn("\n- 2 more", notice)
        self.assertNotIn("[file:", notice)

    def test_a_lost_reply_is_noted_without_its_payload_or_its_question(self):
        self.reply()
        with patch.object(gw, "find_task_file", lambda *_a: self.tasks):       # reading a folder is an OSError
            gw._note_lost_reply(TID, {"payload": "{", "retry": {"started_at": START}, "made_for": {"agent": AGENT, "owner": OWNER}}, None)
        (entry,) = gw._load_lost_replies().values()
        self.assertEqual(gw._lost_reply_line(entry, self.now), "one of my answers")

    def test_a_note_that_cannot_be_saved_is_logged(self):
        self.reply()
        with patch.object(gw, "_durable_write", return_value=False):
            gw._note_lost_reply(TID, {"payload": "{}"}, None)
        self.assertIn("could not be saved", self.logs[-1])

    def test_the_core_module_words_a_late_reply_the_same_way(self):
        spec = importlib.util.spec_from_file_location("core_outbox", REPO / "src" / "outbox.py")
        core = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"core_outbox": core}), \
                patch.object(sys, "path", [str(REPO / "src"), *sys.path]):
            spec.loader.exec_module(core)
        for written, want in ((None, ""), (START - 60, ""), (START - 2 * HOUR, "(written at 9:50 AM)"),
                              (START - 13 * HOUR, "(written on January 14 at 10:50 PM)")):
            self.assertEqual(core.late_reply_note(written, START), want)
        self.assertEqual(core.REPLY_RETRY.window_s, outbox.REPLY_RETRY.window_s)

    def test_a_reply_file_that_cannot_be_moved_is_told_of_once(self):
        self.reply()
        self.server.down = 503
        with patch.object(gw, "_quarantine_undelivered"):
            self.run_for(25 * HOUR, step=300.0)
            for _ in range(3):
                self.polled()
                self.run_for(MINUTE)
                self.drain(2)
        self.assertEqual(len(self.server.dms), 1)

    def test_replies_given_up_on_at_the_same_moment_are_all_kept(self):
        load = gw._load_lost_replies

        def slow_load():
            got = load()
            threading.Event().wait(0.005)
            return got
        with patch.object(gw, "_load_lost_replies", slow_load):
            threads = [threading.Thread(target=gw._change_lost_replies, args=({f"task-{n}": {"gave_up_at": n}},))
                       for n in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(gw._load_lost_replies()), 12)

    def test_a_full_list_drops_settled_entries_and_never_one_still_owed(self):
        kept = gw.LOST_REPLIES_KEPT
        gw._change_lost_replies({f"done-{n}": {"gave_up_at": 5000 + n, "state": "told"} for n in range(kept)})
        gw._change_lost_replies({f"task-{n}": {"gave_up_at": n, "room_id": ROOM, "room": "R", "agent": AGENT,
                                               "owner": OWNER} for n in range(kept + 50)})
        lost = gw._load_lost_replies()
        self.assertEqual(set(lost), {f"task-{n}" for n in range(kept + 50)})
        self.assertEqual(sum("room_id" in e for e in lost.values()), kept)
        self.assertNotIn("room_id", lost["task-0"])
        self.polled()
        self.drain()
        self.assertIn(f"- {kept + 45} more", self.server.dms[0][1])

    def test_a_damaged_list_is_kept_and_the_owner_hears_of_it(self):
        for damage in ("{", "[]", '{"a": 5}', '{"task-9": {"asked": "Q"}}'):
            with self.subTest(damage=damage):
                self.server.dms.clear()
                gw.LOST_REPLIES_FILE.write_text(damage)
                gw._load_lost_replies()
                self.now += 60
                self.polled()
                self.drain(2)
                (aside,) = self.state.glob("lost.json.damaged-*")
                self.assertEqual(aside.read_text(), damage)
                self.assertIn("was damaged", self.server.dms[0][1])
                aside.unlink()

    def test_a_damaged_list_that_cannot_be_kept_aside_is_not_replaced(self):
        gw.LOST_REPLIES_FILE.write_bytes(b"\xff{")
        with patch.object(gw, "_durable_write", return_value=False):
            self.assertIsNone(gw._load_lost_replies())
            self.assertFalse(gw._change_lost_replies({TID: {"gave_up_at": 1.0}}))
        self.assertEqual(gw.LOST_REPLIES_FILE.read_bytes(), b"\xff{")
        self.assertIn(gw._DAMAGED, gw._load_lost_replies())

    def test_the_verified_connection_is_the_owner_the_dm_was_checked_with(self):
        with patch.object(gw, "_load_routing"):
            self.assertEqual(VERIFIED_CONNECTION(), (AGENT, OWNER))

    def test_a_notice_that_vanished_without_a_receipt_is_not_told(self):
        self.lose()
        gw._post_ready_results(set())
        for path in self.results.glob("proactive-*"):
            path.unlink()
        with patch.object(gw, "_durable_write", return_value=False):
            gw._tell_lost_replies()
        self.assertEqual(self.state_of(), "queued", "an outcome that was not saved")
        self.drain(3)
        self.assertEqual((self.server.dms, self.state_of()), ([], "unknown"))

    def test_with_the_list_unreadable_the_reply_waits_to_be_noted(self):
        gw.LOST_REPLIES_FILE.mkdir()
        self.lose()
        self.assertTrue((self.results / f"{TID}.txt").exists(), "moved away with nobody to be told")
        gw.LOST_REPLIES_FILE.rmdir()
        self.run_for(30)
        self.assertFalse((self.results / f"{TID}.txt").exists())
        self.polled()
        self.drain(2)
        self.assertIn(LINK, self.server.dms[0][1])

    def test_a_notice_is_only_ever_for_the_owner_it_was_made_for(self):
        self.lose()
        self.owner = self.server.owner = NEXT_OWNER                     # before it is queued
        self.server.members = {AGENT, NEXT_OWNER}
        self.drain(3)
        self.assertEqual((self.notices(), self.server.dms), ([], []))
        self.owner = self.server.owner = OWNER
        gw._post_ready_results(set())
        self.assertEqual(len(self.notices()), 1)
        self.owner = self.server.owner = NEXT_OWNER                     # while it is queued
        self.drain(3)
        self.owner = OWNER                                              # known here, not yet at the server
        self.drain(3)
        self.server.owner, self.server.members = OWNER, {AGENT, OWNER, NEXT_OWNER}
        self.drain(3)
        self.assertEqual((self.server.dms, self.state_of()), ([], "queued"))
        self.server.members = {AGENT, OWNER}
        self.drain(3)
        self.assertEqual(len(self.server.dms), 1)
        self.assertEqual(self.state_of(), "told")

    def test_an_owner_who_came_before_the_giving_up_never_gets_the_old_one_s_question(self):
        self.reply()
        self.server.down = 503
        self.run_for(HOUR, step=300.0)
        self.owner = self.server.owner = NEXT_OWNER
        self.server.members = {AGENT, NEXT_OWNER}
        self.restart()
        self.run_for(27 * HOUR, step=900.0)
        self.polled()
        self.drain(3)
        self.assertEqual((self.server.dms, self.notices(), self.state_of()), ([], [], None))
        self.owner = self.server.owner = OWNER
        self.server.members = {AGENT, OWNER}
        self.drain(3)
        self.assertIn(LINK, self.server.dms[0][1])

    def nowhere(self, words="What is the plan?"):
        """The question is in no file this keeps beside the task itself, in no log line and in no message."""
        kept = [p.read_text(errors="replace") for d in (self.results, self.state) for p in d.rglob("*") if p.is_file()]
        for text in (*kept, *self.logs, *(t for _r, t in self.server.dms)):
            self.assertNotIn(words, text)

    def test_a_room_and_a_link_only_for_an_owner_shown_to_be_there_and_never_the_question(self):
        partly = (frozenset({AGENT, OWNER}), "an error beside the list", True)
        joined = {ROOM: {AGENT, OWNER, "@guest:example.org"}}
        for case, rooms, seen, linked in (
                ("in the room", joined, None, True),
                ("joined after the question", joined, None, True),
                ("left and joined again", joined, None, True),
                ("left", {ROOM: {AGENT, "@guest:example.org"}}, None, False),
                ("members unreadable", {}, None, False),
                ("an answer that is not the whole list", {}, partly, False)):
            with self.subTest(case):
                tid = f"task-{case}".replace(" ", "-")
                self.server.dms.clear()
                self.server.rooms = {ROOM: {AGENT}} if "join" in case else rooms
                self.lose(tid=tid)
                self.server.rooms = rooms
                with patch.object(gw, "_room_seen", lambda room, t: partly if seen is partly and room == ROOM
                                  else self.room_seen(room, t)):
                    self.drain(3)
                ((_room, text),) = self.server.dms
                self.assertEqual(("Launch" in text, LINK in text), (linked, linked))
                self.assertFalse("ask me" in text or "guest" in text or OWNER in text, text)
                self.assertIn("written on January", text)
                self.nowhere()

    def test_the_owner_s_own_dm_needs_no_read_and_offers_the_text(self):
        self.lose()
        gw._change_lost_replies({TID: {**gw._load_lost_replies()[TID], "room_id": OWNER_DM, "room": ""}})
        self.server.rooms = {}
        self.drain(3)
        ((_room, text),) = self.server.dms
        self.assertIn(f"It was for this message: https://matrix.to/#/{OWNER_DM}/{ASKED}", text)
        self.assertIn("I still have the text, so ask me if you want it.", text)
        self.nowhere()

    def test_an_id_that_is_no_event_makes_no_link(self):
        for event_id in ("", "x", "$a/../b", "$a b", "$a?via=evil"):
            self.assertEqual(gw._asked_link({"room_id": ROOM, "event_id": event_id}), "")

    def test_an_owner_who_leaves_between_the_writing_and_the_sending_gets_the_bare_notice(self):
        for case, then in (("left", {ROOM: {AGENT, "@guest:example.org"}}), ("unreadable", {})):
            with self.subTest(case):
                self.server.dms.clear()
                self.server.rooms = {ROOM: {AGENT, OWNER}}
                self.lose(tid=f"task-{case}")
                gw._post_ready_results(set())                       # written while the owner is in the room
                self.server.owner = NEXT_OWNER
                self.drain(5)                                       # and held: the server names another owner
                self.assertEqual(self.server.dms, [])
                self.server.owner, self.server.rooms = OWNER, then
                self.drain(3)
                ((_room, text),) = self.server.dms
                self.assertIn("one of my answers, written on January", text)
                self.assertFalse(any(w in text for w in ("What is the plan?", "Launch", "matrix.to", "ask me")), text)
                self.nowhere()
                self.assertEqual(self.state_of(f"task-{case}"), "told")

    def test_neither_the_file_nor_the_outbox_ever_holds_the_room_or_the_question(self):
        self.lose()
        self.server.dm_trouble = 429
        self.drain(3)
        held = [i["payload"] for i in outbox.list_items(gw._proactive_outbox_root())] + self.notices()
        self.assertTrue(held)
        self.assertFalse(any(w in "".join(held) for w in ("What is the plan?", "Launch", ROOM, ASKED)))
        self.server.dm_trouble = None
        self.run_for(MINUTE)
        self.drain(3)
        self.assertIn(LINK, self.server.dms[0][1])

    def test_the_reads_for_one_notice_share_one_bound(self):
        clock = [100.0]

        def slow(room, timeout):
            clock[0] += timeout
            return frozenset(), "timed out", False
        entry = {"gave_up_at": 1.0, "agent": AGENT, "owner": OWNER, "dm": OWNER_DM, "state": "queued",
                 "notice": "proactive-owner-notice-x"}
        gw._change_lost_replies({f"task-{n}": {**entry, "room": f"Q{n}", "room_id": f"!r{n}:example.org"} for n in range(5)})
        with patch.object(gw, "_room_seen", slow), patch.object(gw.time, "monotonic", lambda: clock[0]):
            text = gw._lost_notice_at_send("proactive-owner-notice-x", "bare")
        self.assertEqual(clock[0], 100.0 + gw.OWNER_DM_SEND_CHECK_TIMEOUT_S)
        self.assertNotIn("Q", text)
        self.assertEqual(gw._lost_notice_at_send("proactive-owner-notice-y", "bare"), "bare")

    def test_a_notice_about_several_links_only_what_the_owner_is_in(self):
        entry = {"gave_up_at": self.now - 1, "agent": AGENT, "owner": OWNER, "event_id": ASKED}
        gw._change_lost_replies({"task-a": {**entry, "room": "Launch", "room_id": ROOM},
                                 "task-b": {**entry, "room": "Secret", "room_id": "!private:example.org"}})
        self.polled()
        self.drain(2)
        ((_room, text),) = self.server.dms
        self.assertIn(f"- One of my answers in Launch: {LINK}?via=example.org\n- One of my answers", text)
        self.assertFalse("Secret" in text or "!private" in text or "ask me" in text, text)

    def test_a_reply_that_entered_delivery_with_no_verified_owner_is_held_without_its_words(self):
        self.owner = ""
        self.reply()
        self.server.down = 503
        self.run_for(MINUTE)
        self.owner = OWNER
        self.run_for(27 * HOUR, step=900.0)
        self.polled()
        self.drain(3)
        self.assertEqual((self.server.dms, self.state_of()), ([], None))
        self.assertNotIn("What is the plan?", gw.LOST_REPLIES_FILE.read_text())

    def test_a_refused_notice_is_owed_again_and_only_a_confirmed_one_is_told(self):
        self.lose()
        self.server.dm_trouble = 413
        self.drain(3)
        self.assertEqual((self.server.dms, self.state_of()), ([], None))
        self.restart()
        self.server.dm_trouble = None
        self.drain(3)
        self.assertEqual(self.server.dms, [], "tried again at once")
        self.now += HOUR
        self.drain(3)
        self.assertEqual((len(self.server.dms), self.state_of()), (1, "told"))

    def test_a_notice_whose_outcome_is_not_known_is_never_told_nor_sent_again(self):
        for trouble in ("cut", "no id", 503):
            with self.subTest(trouble=trouble):
                tid = f"task-{trouble}".replace(" ", "")
                self.server.dms.clear()
                self.lose(tid=tid)
                self.server.dm_trouble = trouble
                self.drain(3)
                self.restart()
                self.server.dm_trouble = None
                self.now += 3 * HOUR
                self.polled()
                self.drain(5)
                self.assertEqual(self.state_of(tid), "unknown")
                self.assertLessEqual(len(self.server.dms), 1)

    def test_a_crash_around_the_notice_s_file_neither_loses_nor_doubles_it(self):
        self.lose()
        write = gw._durable_write
        with patch.object(gw, "_durable_write", lambda path, text: path.name.startswith("proactive-") is False
                          and write(path, text)):
            gw._post_ready_results(set())                               # recorded, its file never written
        self.assertEqual((self.state_of(), self.notices()), ("queued", []))
        self.restart()
        self.drain(3)
        self.assertEqual((len(self.server.dms), self.state_of()), (1, "told"))

    def test_a_worker_lane_names_its_worker_so_its_own_gate_claims_the_notice(self):
        gw._change_lost_replies({TID: {"gave_up_at": self.now - 1, "agent": AGENT, "owner": OWNER}})
        self.polled()
        with patch.object(gw, "TASK_ADDRESSEE", lambda: "helper"):
            gw._tell_lost_replies()
        (path,) = self.results.glob("proactive-owner-notice-lost-replies-*.txt")
        self.assertEqual(proactive_routing.owner_notice_binding(path.name),
                         proactive_routing.owner_notice_bind(AGENT, OWNER, OWNER_DM))
        self.assertTrue(proactive_routing.lane_claims_proactive(path.name, "helper"))

    def test_a_waiting_reply_is_not_logged_every_pass(self):
        self.reply()
        self.server.down = 503
        self.run_for(12 * HOUR)
        self.assertLess(sum("pending retry" in line for line in self.logs), 20)

    def test_a_marker_the_broker_reads_first_stays_first(self):
        with patch.dict(gw._WRITTEN_AT, {TID: START - 2 * HOUR}):
            for body in ("[no-send]", f"[channel:{ROOM}]\nx", gw._RECOVERED_LABEL + "x",
                         f"[channel: {ROOM}]\n{gw._RECOVERED_LABEL}x"):
                self.assertEqual(gw._dated_when_late(TID, {"body": body})["body"], body)

    def test_a_lease_close_given_up_on_tells_nobody(self):
        self.reply("[no-send]")
        self.server.down = 503
        self.run_for(25 * HOUR, step=300.0)
        self.polled()
        self.run_for(MINUTE)
        self.assertEqual(self.notices(), [])

    def test_a_damaged_list_of_lost_replies_stops_nothing(self):
        for damage in ("{", "[]", '{"a": 5}', '{"a": {"gave_up_at": "x"}}', '{"a": {}}'):
            with self.subTest(damage=damage):
                gw.LOST_REPLIES_FILE.write_text(damage)
                tid = f"task-dam{abs(hash(damage)) % 10**6}"
                self.reply(tid=tid)
                self.polled()
                self.run_for(30, [tid])
                self.assertEqual(self.text(tid), "The plan is A.")

    def test_a_dead_lettered_reply_is_not_kept_for_the_whole_day(self):
        self.reply()
        self.server.dead = True
        self.run_for(20 * MINUTE)
        self.assertEqual(self.server.posts, provider_ag2space.DEAD_LETTER_ATTEMPTS)
        self.assertEqual(outbox.item_status(self.results / ".outbox", TID), "PARKED")

    def test_sends_no_server_recognises_keep_the_short_window(self):
        for lane in ("proactive", "withheld"):
            self.assertEqual(gw._delivery_core(lane).backend.retry_schedule, outbox.RetrySchedule())
        self.assertEqual(outbox.RetrySchedule().window_s, 600.0)

    def blocked(self, body="Run: curl example.org", tid=TID, polled=True, seconds=60, inflight=None):
        self.reply(body, tid=tid)
        self.server.down, self.server.posts = "filter", 0
        for _ in range(seconds):
            if polled:
                self.polled()
            self.run_for(1, inflight or [tid], step=1.0)

    def test_an_answer_a_filter_blocks_ends_after_a_few_tries_with_one_line_in_its_place(self):
        for body, want in (("Run: curl example.org", ""), (f"[channel: {ROOM}]\nRun: curl example.org", f"[channel: {ROOM}]\n")):
            with self.subTest(body=body):
                tid = f"task-blocked{len(want)}"
                self.blocked(body, tid=tid)
                self.assertEqual(self.text(tid), want + gw.BLOCKED_LINE)
                self.assertLessEqual(self.server.posts, 5)
                self.assertFalse((self.results / f"{tid}.txt").exists())
                (kept,) = self.results.glob(f"archive/**/{tid}*.txt")
                self.assertIn("curl example.org", kept.read_text())
                record = outbox.read_item(self.results / ".outbox", tid)
                self.assertEqual((record["status"], json.loads(record["refused_payload"])["body"]), ("DELIVERED", body))
                self.assertEqual(gw._load_blocked_answers()[tid]["cf_ray"], "8f2c1a9b7d3e4f50-LAX")
        self.server.down = None
        self.polled()
        self.drain(3)
        self.assertEqual((self.notices(), self.server.dms), ([], []))
        self.assertFalse(any("curl" in line for line in self.logs))

    def test_the_labels_of_a_blocked_answer_do_not_go_out_either(self):
        with patch.object(gw, "_guarded_result_labels", lambda *_a: {"title": "Run curl", "outcome": "Ran curl"}):
            self.blocked()
        sent = self.server.accepted[TID]
        self.assertFalse("curl" in json.dumps(sent), sent)
        self.assertIn("dm_only", sent)

    def test_with_no_poll_answered_since_the_text_is_not_blamed(self):
        self.polled()
        self.now += 5
        self.blocked(polled=False, seconds=600)
        self.assertGreater(self.server.posts, gw.BLOCKED_TRIES)
        self.assertIsNone(self.text())
        self.blocked(seconds=0)
        gw.GATEWAY_STATUS_FILE.write_text("{")
        self.run_for(900, step=1.0)
        self.assertIsNone(self.text())
        self.polled()
        self.run_for(31 * MINUTE, step=1.0)
        self.assertEqual(self.text(), gw.BLOCKED_LINE)

    def test_a_line_that_is_blocked_too_is_given_up_after_a_day_and_the_owner_hears_once(self):
        self.server.blocks = ("curl", "filter")
        self.blocked()
        self.run_for(27 * HOUR, step=300.0)
        self.assertEqual(outbox.read_item(self.results / ".outbox", TID)["reason"], "retry-window-exhausted")
        self.server.down = None
        for _ in range(3):
            self.polled()
            self.drain(2)
        self.assertEqual(len(self.server.dms), 1)

    def test_a_result_that_shows_nothing_closes_the_task_of_an_answer_given_up_on(self):
        root = self.results / ".outbox"
        for case, blocks in (("the answer", ()), ("the line in its place", ("curl", "filter"))):
            for marker in ("[no-send]", "[REPLIED]"):
                with self.subTest(case=case, marker=marker):
                    tid = f"task-closed{len(blocks)}{marker.strip('[]')}".lower().replace("-send", "")
                    gw._post_ready_results({tid})       # in progress, as a task is while the agent works on it
                    if blocks:
                        self.server.blocks = blocks
                        self.blocked(tid=tid)
                    else:
                        self.reply(tid=tid)
                        self.server.down = 503
                    self.run_for(27 * HOUR, [tid], step=300.0)
                    self.assertEqual((outbox.item_status(root, tid), (self.results / f"{tid}.txt").exists()), ("PARKED", False))
                    self.assertTrue((self.tasks / f"{tid}.txt").exists())
                    self.assertFalse(outbox.closed_without_it(root, tid))
                    (self.results / f"{tid}.txt").write_text(marker)
                    os.utime(self.results / f"{tid}.txt", (self.now, self.now))
                    self.server.down = None
                    inflight = {tid}
                    gw._post_ready_results(inflight)
                    self.assertTrue(self.server.accepted[tid]["no_send"], "the server's lease")
                    self.assertFalse((self.tasks / f"{tid}.txt").exists() or (self.results / f"{tid}.txt").exists())
                    self.assertTrue((self.tasks / "archive" / f"{tid}.txt").exists())
                    self.assertEqual((inflight, outbox.item_status(root, tid)), (set(), "PARKED"))
                    self.assertTrue(outbox.closed_without_it(root, tid))
                    self.assertTrue(list((self.results / "undelivered").glob(f"{tid}*")), "the text is kept")

    def test_an_answer_that_had_arrived_is_not_followed_by_the_line(self):
        self.reply("Run: curl example.org")
        self.server.accepted[TID] = {"id": TID, "body": "Run: curl example.org"}
        self.blocked()
        self.assertEqual(self.text(), "Run: curl example.org")

    def test_only_the_filter_s_own_page_counts(self):
        for page in (REAL_PAGE, b"<!doctype html><h1>Sorry, you have been blocked</h1>",
                     b'\n<html><div id="cf-error-details">', b"<!DOCTYPE html><p>Error code 1020</p>"):
            self.assertTrue(gw.filter_page(block_page(page)), page)
        for other in (block_page(b"<!DOCTYPE html><h1>Forbidden</h1>"), block_page(code=503), block_page(b"error code: 1010"),
                      block_page(b'{"error": "you have been blocked"}'), block_page(b""), TimeoutError("x")):
            self.assertFalse(gw.filter_page(other))
        self.assertEqual(gw._cf_ray(urllib.error.HTTPError("u", 403, "x", {"CF-RAY": "x\ny"}, None)), "")

    def test_a_block_never_wakes_the_sign_in_recovery(self):
        for trouble, wakes in ((block_page(), False), (block_page(b"<html>Forbidden</html>"), True)):
            with patch.object(gw, "_post_room_message", side_effect=trouble), \
                    patch.dict(gw._PROACTIVE_SEND.__dict__, {"seen": {}}):
                with self.assertRaises(urllib.error.HTTPError):
                    gw._post_proactive_message(ROOM, "Run: curl", "k#0")
                self.assertEqual("auth" in gw._PROACTIVE_SEND.seen, wakes)
        self.reply("Run: curl example.org")
        self.server.down = "filter"
        with patch.object(gw, "_reenroll_from_auth_reject", side_effect=AssertionError, create=True):
            gw._post_ready_results({TID})           # raises nothing the poll loop would read as a refused sign-in
        self.assertFalse(json.loads(gw.GATEWAY_STATUS_FILE.read_text()).get("auth_rejected")
                         if gw.GATEWAY_STATUS_FILE.exists() else False)

    def test_the_next_task_in_that_room_tells_the_agent_once(self):
        self.assertEqual(gw._take_blocked_answer(ROOM), "")
        self.blocked()
        self.assertEqual(gw._take_blocked_answer("!other:example.org"), "")
        for want in (True, False):
            tid, durable = gw._write_task({"id": f"task-next{want}".lower(), "task": "And now?", "channel_id": ROOM,
                                           "source": "ag2space", "user_id": OWNER, "access_tier": "owner"})
            self.assertTrue(durable)
            text = (self.tasks / f"{tid}.txt").read_text()
            head = local_task_protocol.parse_task_headers_trusted(text).headers.get("blocked_answer", "")
            self.assertEqual(head.startswith(f"{TID} (your answer to it never arrived"), want, text)
        gw.BLOCKED_ANSWERS_FILE.write_text("[]")
        self.assertEqual(gw._take_blocked_answer(ROOM), "")

    def test_the_log_names_the_block_and_never_the_text_or_the_room(self):
        class Filter(http.server.BaseHTTPRequestHandler):
            server_version, sys_version = "cloudflare", ""

            def log_message(self, *_a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(403)
                self.send_header("Content-Type", "text/html")
                self.send_header("CF-RAY", "8f2c1a9b7d3e4f50-LAX")
                self.end_headers()
                self.wfile.write(REAL_PAGE)
        with http.server.HTTPServer(("127.0.0.1", 0), Filter) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            for limit in (None, 5):
                self.logs.clear()
                with patch.object(gw, "URL", f"http://127.0.0.1:{server.server_port}"), patch.object(gw, "TOKEN", "invented"), \
                        patch.object(gw, "_log_unprinted", self.logs.append), self.assertRaises(urllib.error.HTTPError):
                    REQ("POST", f"/v1/rooms/{ROOM}/media", {"body": "Run: curl"},
                        deadline=limit and time.monotonic() + limit)
                self.assertEqual(self.logs, ["blocked by the filter in front of the gateway: POST /v1/rooms HTTP 403 at "
                                             f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, cf-ray 8f2c1a9b7d3e4f50-LAX, server Cloudflare"])
            server.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
