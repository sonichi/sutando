#!/usr/bin/env python3
"""A reply outlasts a day-long outage, says when it was written if it arrives late, and is never
lost in silence: the owner is told once the server answers again. With controlled time."""
from __future__ import annotations

import contextlib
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
from _helpers.cheap_passes import cheap_passes  # noqa: E402
os.environ["TZ"] = "UTC"
time.tzset()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import outbox, proactive_routing, remote_gateway_bridge as gw  # noqa: E402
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
                _LOST_UNSAVED={}, _LOST_UNSAVED_READ=False, _BLOCKED_FOR_GOOD={}, _FILE_CORE=None,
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
        stack.enter_context(cheap_passes(gw))
        self.restart()

    def restart(self):
        gw._DELIVERY_CORE = gw._PROACTIVE_CORE = gw._FILE_CORE = None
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
        if trouble == "offline":
            raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        if trouble:
            raise urllib.error.HTTPError("https://gateway.invalid", trouble, "x", {}, io.BytesIO(
                b'{"error": "unauthorized"}'))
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

    def run_for(self, seconds, inflight=(TID,), step=30.0, every_pass=False):
        inflight, end = set(inflight), self.now + seconds
        while self.now < end:
            gw._post_ready_results(inflight)
            self.now += step
            # A longer pause is crossed only when every watched reply that is not finished (delivered, given up or gone
            # from the outbox) has a time for its next try, all of them later: to the first, fifteen minutes at most.
            due = [] if every_pass else [self.next_try(tid) for tid in inflight if not self.finished(tid)]
            if due and min(due) > self.now:
                self.now = max(self.now, min(min(due), end, self.now - step + 15 * MINUTE))

    def finished(self, tid):
        item = outbox.read_item(self.results / ".outbox", tid)
        if item:
            return item.get("status") in ("DELIVERED", "PARKED")
        return not (self.results / f"{tid}.txt").exists()      # not one that is written and not yet taken up

    def next_try(self, tid):
        item = outbox.read_item(self.results / ".outbox", tid) or {}
        return item.get("retry", {}).get("next_attempt_at", 0)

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
                    self.run_for(minutes * MINUTE, [tid], step=60.0 if minutes < 600 else 300.0)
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
                self.run_for(16 * MINUTE, [tid], step=15.0)
                self.assertEqual(outbox.item_status(self.results / ".outbox", tid), "DELIVERED")
                self.assertIn("(written on January 15 at 11:50 AM)" if not lands else "The plan is A.", self.text(tid))
                self.now = START
        self.polled()
        self.drain(2)
        self.assertEqual((self.notices(), self.server.dms), ([], []))

    def test_awake_all_day_without_a_connection_it_ends_after_a_day_and_the_owner_hears_once(self):
        self.reply()
        self.server.down = 503
        self.run_for(23 * HOUR, step=120.0)
        self.assertTrue((self.results / f"{TID}.txt").exists())
        self.run_for(1.5 * HOUR, step=120.0)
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

    def test_a_reply_written_during_another_one_s_pause_is_tried_at_once(self):
        self.reply()
        self.server.down = 503
        self.run_for(HOUR)                      # the first one now waits out pauses of fifteen minutes
        later, written, sent, one_pass = "task-2", [], [], gw._post_ready_results
        self.reply("", tid=later)               # its file is there, its text not yet

        def writing(inflight):
            one_pass(inflight)
            if not written:
                self.reply("The plan is B.", tid=later)
                written.append(self.now)
                self.server.down = None
            elif not sent and later in self.server.accepted:
                sent.append(self.now)
        with patch.object(gw, "_post_ready_results", writing):
            self.run_for(HOUR, [TID, later])
        self.assertEqual(sent[0] - written[0], 30.0)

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

    def test_a_note_that_cannot_be_kept_anywhere_is_logged_and_still_told_without_a_restart(self):
        self.reply()
        with patch.object(gw, "_durable_write", return_value=False):
            gw._note_lost_reply(TID, {"payload": "{}"}, None)
            gw._note_lost_reply(TID, {"payload": "{}"}, None)
        (line,) = [m for m in self.logs if "could not take it" in m]
        self.assertIn("unless the bridge restarts first", line)
        gw._save_unsaved_lost()
        self.assertIn(TID, gw._load_lost_replies())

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
        self.assertEqual((self.server.dms, self.state_of()), ([], None), "told again before the server answered")
        self.polled()
        self.drain(3)
        ((_room, text),) = self.server.dms
        self.assertTrue(text.startswith("You may have read this already, I couldn't confirm"), text)

    def test_with_the_list_unusable_the_reply_is_kept_aside_at_once_and_told_once_the_list_works(self):
        write = gw._durable_write
        for case in ("unreadable", "unwritable"):
            for restart in (False, True):
                with self.subTest(case=case, restart=restart):
                    tid = f"task-{case}{restart}".lower()
                    self.server.dms.clear()
                    broken = case == "unwritable"
                    if not broken:
                        gw.LOST_REPLIES_FILE.unlink(missing_ok=True)
                        gw.LOST_REPLIES_FILE.mkdir()
                    with patch.object(gw, "_durable_write", lambda path, text, broken=broken: (
                            not (broken and path == gw.LOST_REPLIES_FILE) and write(path, text))):
                        self.lose(tid=tid)
                        self.run_for(MINUTE, [tid])
                        self.assertFalse((self.results / f"{tid}.txt").exists())
                        self.assertEqual(len(list((self.results / "undelivered").glob(f"{tid}-*"))), 1)
                        self.assertEqual(len([m for m in self.logs if tid in m and "could not take it" in m]), 1)
                    if not broken:
                        gw.LOST_REPLIES_FILE.rmdir()
                    if restart:
                        gw._LOST_UNSAVED.clear()
                        gw._LOST_UNSAVED_READ = False
                    self.polled()
                    self.drain(3)
                    self.assertEqual((len(self.server.dms), self.state_of(tid)), (1, "told"))
                    self.assertEqual(gw._unsaved_lost_file().read_text(), "{}")
        gw._LOST_UNSAVED_READ = False
        for text in ("{", "[]", '{"task-x": {}}', '{"task-x": 1}'):
            gw._unsaved_lost_file().write_text(text)
            gw._save_unsaved_lost()
            gw._LOST_UNSAVED_READ = False
        self.assertNotIn("task-x", gw._load_lost_replies())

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
            self.assertEqual(gw._about_link({"room_id": ROOM, "event_id": event_id}), "")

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
        self.server.dm_trouble = "offline"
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

    def test_a_notice_refused_for_a_day_is_written_once_and_then_ended(self):
        self.lose()
        self.server.dm_trouble = 401
        self.drain(30)
        self.assertEqual((self.server.dms, self.state_of()), ([], "queued"))
        self.restart()
        self.drain(320, step=300.0)
        self.assertEqual((self.server.dms, self.state_of()), ([], "refused"))
        kept = gw._load_lost_replies()[TID]
        self.assertEqual((kept["room"], kept["event_id"], kept["written"]), ("Launch", ASKED, START))
        self.assertEqual(len(outbox.list_items(gw._proactive_outbox_root())), 1)
        self.assertEqual(len(list((self.results / "undelivered").glob("proactive-owner-notice-*"))), 1)
        self.assertEqual(self.notices(), [])
        self.server.dm_trouble = None
        self.lose(tid="task-2")
        self.drain(3)
        self.assertEqual((len(self.server.dms), self.state_of("task-2"), self.state_of()), (1, "told", "refused"))

    def test_a_notice_whose_dm_moved_before_the_send_is_written_for_the_new_one(self):
        entry = {"state": "queued", "notice": "proactive-owner-notice-x", "dm": "!old:example.org", "published": True}
        item = {"item_id": "proactive-owner-notice-x~1", "status": "PARKED", "reason": gw._DESTINATION_CHANGED}
        with patch.object(gw, "list_items", lambda _root: [item]):
            self.assertEqual(gw._notice_outcome(entry), "")
            self.assertEqual(gw._notice_outcome({**entry, "dm": OWNER_DM}), "refused")

    def test_a_notice_whose_outcome_is_not_known_is_sent_once_more_and_says_so(self):
        for again in (False, True):
            for trouble in ("cut", "no id", 503):
                with self.subTest(trouble=trouble, again=again):
                    tid = f"task-{trouble}{again}".replace(" ", "").lower()
                    self.server.dms.clear()
                    self.server.dm_trouble = None
                    self.lose(tid=tid)
                    self.server.dm_trouble = trouble
                    self.drain(3)
                    self.restart()
                    if not again:
                        self.server.dm_trouble = None
                    seen = len(self.server.dms)
                    for _ in range(4):
                        self.now += HOUR
                        self.polled()
                        self.drain(3)
                    self.assertEqual(self.state_of(tid), "unknown" if again else "told")
                    self.assertLessEqual(len(self.server.dms), 2)
                    if not again:
                        self.assertTrue(self.server.dms[seen][1].startswith("You may have read this already"))
                        self.assertIn("one of my answers in Launch", self.server.dms[seen][1])

    def test_an_entry_nobody_can_be_told_about_asks_the_server_nothing(self):
        with patch.object(gw, "_verified_connection", lambda: ("", "")):
            self.lose()
        with patch.object(gw, "resolve_destination", side_effect=AssertionError):
            self.polled()
            gw._tell_lost_replies()
            gw._change_lost_replies({TID: {"gave_up_at": 1.0, "agent": AGENT, "owner": NEXT_OWNER}})
            gw._tell_lost_replies()
        self.assertEqual(self.server.dms, [])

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
        self.run_for(12 * HOUR, every_pass=True)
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
        self.polled()
        self.drain(3)
        ((_room, text),) = self.server.dms
        self.assertIn("I couldn't get one of my answers", text)

    def test_room_messages_outlast_an_outage_too_and_other_senders_keep_the_short_window(self):
        for lane in ("withheld", "proactive"):
            self.assertEqual(gw._delivery_core(lane).backend.retry_schedule, outbox.REPLY_RETRY)
        self.assertEqual(outbox.RetrySchedule().window_s, 600.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
