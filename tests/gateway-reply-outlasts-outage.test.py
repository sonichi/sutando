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
os.environ["TZ"] = "UTC"
time.tzset()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import outbox, proactive_routing, remote_gateway_bridge as gw  # noqa: E402
from ag2_sparrow.delivery_core import provider_ag2space  # noqa: E402

ROOM, OWNER_DM, TID = "!room:example.org", "!dm:example.org", "task-1"
START = 1_800_013_800.0         # 11:50 AM UTC
MINUTE, HOUR = 60.0, 3600.0


class Gateway:
    """Recognises a result by its id, as the real one does."""

    def __init__(self):
        self.down = None                # an HTTP code, "timeout" or "empty"
        self.lands = False              # whether a failing request still lands
        self.dead = False
        self.posts, self.accepted = 0, {}

    def request(self, method, path, payload=None, **_kw):
        if path.endswith("/delivery"):
            return {"status": "dead", "reason": "send-failed: M_FORBIDDEN", "terminal": True}
        self.posts += 1
        if self.down is None or self.lands:
            duplicate = payload["id"] in self.accepted
            self.accepted.setdefault(payload["id"], dict(payload))
        if self.down == "timeout":
            raise TimeoutError("cut")
        if self.down == "empty":
            return {}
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
        self.dm = OWNER_DM
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in dict(
                RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive",
                UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered", TASKS_DIR=self.tasks,
                _STATE=self.state, DEDUP_ALIAS_FILE=self.state / "aliases.json",
                TASK_ROOMS_FILE=self.state / "rooms.json", TASK_MEDIA_FILE=self.state / "media.json",
                INFLIGHT_FILE=self.state / "inflight.json", ACK_FIRST_FILE=self.state / "ack-first.json",
                LOST_REPLIES_FILE=self.state / "lost.json",
                GATEWAY_STATUS_FILE=self.state / "status.json",
                GATEWAY_INSTANCE="", _INST_SUFFIX="", _DELIVERY_CORE=None, _RELAY_CORE=None,
                _req=self.server.request, _log=self.logs.append, _empty_is_lost=lambda: True,
                resolve_destination=lambda audience, room_id=None: (
                    room_id if audience == gw.CURRENT_ROOM else self.dm)).items():
            stack.enter_context(patch.object(gw, name, value))
        stack.enter_context(patch.object(outbox, "_activity_completed", return_value=None))
        stack.enter_context(patch.object(time, "time", lambda: self.now))
        self.stack = stack
        self.restart()

    def restart(self):
        gw._DELIVERY_CORE = None
        core = gw._delivery_core()
        core.backend.clock = lambda: self.now
        core.provider._sleep = lambda _s: None

    def reply(self, body="The plan is A.", tid=TID, question="What is the plan?"):
        (self.tasks / f"{tid}.txt").write_text(
            f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\ntask_layout: mid\ntask: {question}\n"
            "room_name: Launch\nuser_id: owner\naccess_tier: owner\n\n===SKILL INSTRUCTIONS===\n1. Read.\n")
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
        return [p.read_text() for p in sorted(self.results.glob("proactive-lost-replies-*.txt"))]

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
        self.assertIn('my answer to "What is the plan?" in Launch, written on January 15 at 11:50 AM', notice)
        self.assertNotIn("SKILL", notice)
        self.assertTrue(gw._load_lost_replies()[TID]["told"])

    def test_several_lost_replies_make_one_notice(self):
        tids = [f"task-{n}" for n in range(7)]
        for n, tid in enumerate(tids):
            self.reply(tid=tid, question=f"Question {n}? [file: /tmp/x]")
        self.server.down = 503
        self.run_for(25 * HOUR, tids, step=300.0)
        self.polled()
        self.run_for(30, tids)
        (notice,) = self.notices()
        self.assertEqual(notice.count("\n- My answer to"), 5)
        self.assertIn("\n- 2 more", notice)
        self.assertNotIn("[file:", notice)

    def test_a_lost_reply_is_noted_without_its_payload_or_its_question(self):
        self.reply()
        with patch.object(gw, "find_task_file", lambda *_a: self.tasks):       # reading a folder is an OSError
            gw._note_lost_reply(TID, {"payload": "{", "retry": {"started_at": START}}, None)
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
                for sent in self.results.glob("proactive-lost-replies-*.txt"):
                    self.seen = getattr(self, "seen", 0) + 1
                    sent.unlink()
        self.assertEqual(self.seen, 1)

    def test_replies_given_up_on_at_the_same_moment_are_all_kept_and_the_list_is_bounded(self):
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
        gw._change_lost_replies({f"task-{n}": {"gave_up_at": n} for n in range(1000)})
        self.assertEqual(set(gw._load_lost_replies()), {f"task-{n}" for n in range(1000 - gw.LOST_REPLIES_KEPT, 1000)})

    def test_the_notice_goes_to_the_owner_dm_read_at_the_send_or_waits(self):
        (self.results / "proactive-lost-replies-task-1.to-ag2space.txt").write_text(f"[channel: {ROOM}]\nlost\n")
        sent = []
        with patch.object(gw, "_send_proactive", lambda claim, f, envelope, *a: sent.append(envelope["room_id"])), \
                patch.object(gw, "_room_is_deliverable_here", return_value=True), \
                patch.object(gw, "_owner_private_binding", return_value={"agent": "a", "owner": "o"}), \
                patch.dict(gw._ROUTING, {"owner_dm": OWNER_DM}):
            self.dm = ""
            gw._post_proactive()
            self.assertEqual(sent, [])
            self.dm = OWNER_DM
            gw._post_proactive()
        self.assertEqual(sent, [OWNER_DM])

    def test_a_worker_lane_names_its_worker_so_its_own_gate_claims_the_notice(self):
        gw._change_lost_replies({TID: {"gave_up_at": self.now - 1}})
        self.polled()
        with patch.object(gw, "TASK_ADDRESSEE", lambda: "helper"):
            gw._tell_lost_replies()
        (path,) = self.results.glob("proactive-lost-replies-*.txt")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
