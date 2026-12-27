#!/usr/bin/env python3
"""A message of the agent's own (a brief, a reminder) is sent again only when it surely never arrived. The server
keeps the keys of messages in memory, so one that may have arrived is sent once and the owner is told once; they are
also told of one that was refused, and of a file below it that did not go out."""
from __future__ import annotations

import io
import contextlib
import errno
import http.client as http_client
import http.server as http_server
import importlib.util
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gb, _READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})
from _helpers import proactive_lane as pl  # noqa: E402
from ag2_sparrow import outbox, result_ready  # noqa: E402

provider = sys.modules["ag2_sparrow.delivery_core.provider_ag2space"]
ssl = importlib.import_module("ssl")
ISO = pl.scratch("gw-own-message-")
NAME, BODY = "proactive-1.txt", "Good morning, here is your brief."


OFFLINE = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
# The gateway's own words, from its room-message handler. A change there makes such an answer unclear, never a copy.
KNOWN = {401: {"error": "unauthorized"}, 403: {"error": "send failed: sender is not in this room (HTTP 403)"}}
PROVED = {**KNOWN[403], "posted": False, "reason": "not_in_room"}
MAY_NOT = {"error": "send failed: sender is not in this room or may not write in it (HTTP 403)", "posted": False,
           "reason": "send_not_allowed"}


def http(code, body=None):
    body = json.dumps(KNOWN.get(code, {"error": "refused"})).encode() if body is None else body
    return urllib.error.HTTPError("https://gw.example/relay/v1/room", code, "err", {}, io.BytesIO(body))


class Stopped(BaseException):
    """The process dies here."""


class OwnMessage(unittest.TestCase):
    def setUp(self):
        self.now, self.room, self.keys, self.answers = 1_800_000_000.0, [], {}, []
        self.lane = pl.Lane(gb, ISO, self.homeserver)
        lost = Path(tempfile.mkdtemp(dir=ISO)) / "lost.json"
        self.owner, self.rooms = pl.owner_of(pl.AGENT), {}
        self.forgets = True
        for p in (mock.patch.object(gb, "LOST_REPLIES_FILE", lost),
                  mock.patch.object(gb, "_empty_is_lost", lambda: True),
                  mock.patch("time.time", lambda: self.now),
                  mock.patch.object(gb, "_verified_connection", lambda: (pl.AGENT, self.owner)),
                  # Nothing here reads these, and tens of thousands of passes each pay for them.
                  mock.patch.object(gb.agent_identity, "LANE_SUPPORTED", False),
                  mock.patch.object(result_ready, "_sleep", lambda _s: None),
                  mock.patch("os.fsync", lambda _fd: None)):
            p.start()
            self.addCleanup(p.stop)

    def homeserver(self, payload):
        """Posts a key once and answers a repeat with the first event id, until it restarts: the keys are in memory."""
        answer = self.answers.pop(0) if self.answers else "ok"
        if self.forgets:
            self.keys.clear()
        if isinstance(answer, dict):
            raise http(403, json.dumps(answer).encode())
        if answer in (*KNOWN, "lost before", "offline"):
            raise OFFLINE if answer == "offline" else http(502 if answer == "lost before" else answer)
        if payload["dedupe_key"] not in self.keys:
            self.keys[payload["dedupe_key"]] = f"${len(self.room)}"
            self.room.append(payload["body"])
        if answer == "died":
            raise Stopped
        if str(answer).endswith(" after") and answer != "lost after":
            raise http(int(answer.split()[0]), b'{"error": "rate limit exceeded"}')
        if answer == "lost after":
            raise urllib.error.URLError(TimeoutError("timed out"))
        return {"ok": True} if answer == "no id" else {"ok": True, "event_id": self.keys[payload["dedupe_key"]]}

    def write(self, body=BODY):
        path = self.lane.write(NAME, body + "\n")
        gb.os.utime(path, (self.now, self.now))

    def drain(self, seconds, step=5, long=300):
        self.lane.backend().clock = lambda: self.now
        end = self.now + int(seconds / step) * step
        fine = self.now + 600           # past the five minutes a repeat is allowed, a long wait takes long steps
        while self.now < end:
            self.lane.drain()
            self.now += step if self.now < fine else max(step, min(long, end - self.now))

    def restart(self):
        for claim in self.lane.results.glob("proactive-*.sending.*"):
            claim.rename(self.lane.results / (claim.name.split(".sending.")[0] + ".txt"))
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        for claim in (self.lane.results / ".outbox-ag2space-proactive").rglob("*.claim"):
            claim.write_text(json.dumps({**json.loads(claim.read_text()), "pid": dead.pid, "start_usec": None}))
        self.lane.restart()

    def told(self):
        """The notice as the owner reads it, or None."""
        gb.GATEWAY_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        gb.GATEWAY_STATUS_FILE.write_text(json.dumps({"last_ok_ts": self.now + 1}))
        with mock.patch.object(gb, "RESULTS_DIR", self.lane.results), \
                mock.patch.object(gb, "_room_seen", lambda room, _t: (frozenset(self.rooms.get(room, ())), "", True)), \
                mock.patch.object(gb, "resolve_destination", lambda *_a, **_k: pl.OWNER_DM):
            gb._tell_lost_replies()
            for path in self.lane.results.glob("proactive-owner-notice-lost-replies-*.txt"):
                bare = path.read_text().split("\n", 1)[1].strip()
                self.assertNotIn("matrix.to", bare, "a room is linked before it was looked at")
                note = gb._lost_notice_at_send(path.stem, bare)
                for text in (bare, note, gb.LOST_REPLIES_FILE.read_text()):
                    self.assertFalse(BODY in text or "plan.pdf" in text, f"quoted: {text}")
                return note
        return None

    def item(self):
        (item,) = [i for i in self.lane.items() if "owner-notice" not in i["item_id"]]
        return item

    def test_a_message_that_may_have_arrived_is_sent_once_and_told_once(self):
        for answer, copies in (("lost before", 0), ("lost after", 1), ("408 after", 1), ("302 after", 1), ("429 after", 1),
                               ("401 after", 1), ("403 after", 1), ("no id", 1)):
            with self.subTest(answer):
                self.setUp()
                self.answers = [answer]
                self.write()
                self.drain(300)
                self.restart()
                self.drain(3 * 3600, 60)
                self.assertEqual((len(self.room), len(self.lane.posts)), (copies, 1))
                self.assertEqual((self.item()["reason"], self.lane.where("proactive-1")), ("outcome-unknown", "undelivered"))
                self.assertRegex(self.told(), r"\AI couldn't confirm that one of my messages, written .*, arrived\.\n\n"
                                              r"If you don't see it, ask me for it again\.\Z")
                self.drain(600)
                self.assertIsNone(self.told())
                self.assertEqual([e["state"] for e in gb._load_lost_replies().values()], ["told"])
                self.assertEqual(len(self.lane.posts), 2, "something was said about the notice")

    def test_the_notice_itself_is_sent_once_more_when_it_stays_unclear(self):
        self.answers = ["lost after"] * 9
        self.write()
        self.drain(60)
        self.assertTrue(self.told().startswith("I couldn't confirm"))
        self.drain(3 * 3600, 60)
        self.assertTrue(self.told().startswith("You may have read this already"))
        self.drain(3 * 3600, 60)
        self.assertIsNone(self.told())
        self.assertEqual((len(self.lane.posts), len(self.room)), (3, 3))
        self.assertEqual([("made_for" in i) for i in self.lane.items() if "lost-replies" in i["item_id"]], [False, False])
        self.assertEqual([e["state"] for e in gb._load_lost_replies().values()], ["unknown"])

    def test_no_connection_and_each_known_refusal_are_tried_again_and_arrive_once(self):
        for answer in ("offline", *KNOWN):
            with self.subTest(answer):
                self.setUp()
                self.answers = [answer] * 4
                self.write()
                for _ in range(120):
                    with contextlib.suppress(urllib.error.HTTPError):       # a refused sign-in wakes the recovery
                        self.drain(5)
                self.assertEqual((self.room, self.lane.where("proactive-1")), ([BODY], "archived"))
                self.assertIsNone(self.told())

    def test_an_unclear_answer_after_refusals_ends_it(self):
        self.answers = ["offline", "offline", "lost after"]
        self.write()
        self.drain(3600, 30)
        self.assertEqual((len(self.room), len(self.lane.posts), self.item()["reason"]), (1, 3, "outcome-unknown"))
        self.assertIn("I couldn't confirm that", self.told())

    def test_a_room_refusal_without_a_word_on_what_was_posted_is_tried_and_then_told_as_unclear(self):
        self.answers = [403] * 9999
        self.write()
        self.drain(600)
        self.assertEqual((len(self.lane.posts), self.item()["reason"]), (5, "outcome-unknown"))
        self.assertIn("I couldn't confirm that one of my messages", self.told())

    def script(self, *answers):
        """Each send takes the next: a dict is a 403 with that body, ("posted", dict) posts first and then
        refuses, "offline" never connects. After the last one the room accepts."""
        left = list(answers)

        def respond(payload):
            answer = left.pop(0) if left else "ok"
            if isinstance(answer, tuple):
                self.homeserver(payload)
                answer = answer[1]
            if isinstance(answer, dict):
                raise http(403, json.dumps(answer).encode())
            if answer == "offline":
                raise OFFLINE
            return self.homeserver(payload)
        self.lane.respond = respond

    def ends(self, sends, reason):
        words = {"outcome-unknown": "I couldn't confirm that one of my messages",
                 "permanent-refusal": "I couldn't get one of my messages"}[reason]
        self.assertEqual((len(self.lane.posts), self.item()["reason"]), (sends, reason))
        self.assertTrue((self.told() or "").startswith(words))

    def test_refusals_of_different_shapes_after_each_other(self):
        looser = {**PROVED, "posted": "unknown"}
        for answers, sends, reason in (
                ([KNOWN[403], looser], 2, "outcome-unknown"), ([PROVED, looser], 2, "outcome-unknown"),
                ([PROVED, MAY_NOT], 2, "permanent-refusal"), ([PROVED] * 4 + [KNOWN[403]], 5, "outcome-unknown")):
            with self.subTest(answers=answers):
                self.setUp()
                self.script(*answers)
                self.write()
                self.drain(1200)
                self.ends(sends, reason)

    def test_tries_without_a_connection_do_not_use_up_the_five(self):
        for offline, sends in ((3, 8), (5, 10), (40, 45)):
            for said, reason in ((KNOWN[403], "outcome-unknown"), (PROVED, "permanent-refusal")):
                with self.subTest(offline=offline, said=said):
                    self.setUp()
                    self.script(*["offline"] * offline, *[said] * 99)
                    self.write()
                    self.drain(12 * 3600, 20, long=60)      # the 45th send needs short steps
                    self.ends(sends, reason)

    def test_a_restart_between_the_second_and_the_third_send(self):
        for said, reason in ((KNOWN[403], "outcome-unknown"), (PROVED, "permanent-refusal")):
            with self.subTest(said=said):
                self.setUp()
                self.script(*[said] * 99)
                self.write()
                for _ in range(20):
                    if len(self.lane.posts) < 2:
                        self.drain(5)
                self.assertEqual(len(self.lane.posts), 2)
                self.restart()
                self.drain(1200)
                self.ends(5, reason)

    def test_a_first_refusal_that_proves_nothing_is_not_forgotten(self):
        for name, later in (("may not write", [MAY_NOT]), ("not in the room", [PROVED] * 4),
                            ("no connection for a day", ["offline"] * 9999)):
            with self.subTest(name):
                self.setUp()
                self.forgets = False
                self.script(("posted", KNOWN[403]), *later)
                self.write()
                self.drain(26 * 3600, 60)
                self.assertEqual((self.room, self.item()["reason"]), ([BODY], "outcome-unknown"))
                self.assertIn("I couldn't confirm that one of my messages", self.told() or "")

    def test_a_pause_of_hours_after_a_refusal_that_proves_nothing_posts_no_copy(self):
        for name, offline in (("no connection", 14), ("the bridge was off", 0)):
            with self.subTest(name):
                self.setUp()
                self.forgets = False
                self.script(("posted", KNOWN[403]), *["offline"] * offline)
                self.write()
                self.drain(5)
                if not offline:
                    self.now += 3 * 3600
                    self.restart()
                self.keys.clear()                       # the homeserver restarted meanwhile
                self.drain(3 * 3600, 60)
                self.assertEqual(len(self.room), 1, self.room)

    def test_a_clock_that_is_changed_opens_no_time_for_a_repeat(self):
        for name, clock, running in (("set back", -3600, 0), ("set back over a pause", 10, 3 * 3600), ("a new start", 10, -10**9)):
            with self.subTest(name):
                self.setUp()
                self.script(KNOWN[403])
                self.write()
                self.drain(5)
                self.assertEqual(len(self.lane.posts), 1)
                self.now += clock
                late = outbox._running_clock() + running
                with mock.patch.object(outbox, "_running_clock", lambda late=late: late):
                    self.drain(60)
                self.ends(1, "outcome-unknown")

    def test_a_message_that_may_be_there_is_not_taken_back_nor_ended_as_not_delivered(self):
        self.script(KNOWN[403])
        self.write()
        self.drain(5)
        root, item_id = self.lane.backend().root, self.item()["item_id"]
        self.assertFalse(outbox.withdraw_unsent(root, item_id, lambda _p: True))
        self.assertTrue(outbox.park_unclaimed(root, item_id, "withdrawn:the task has been answered"))
        self.assertEqual((self.item()["reason"], self.item()["ended_by"]),
                         ("outcome-unknown", "withdrawn:the task has been answered"))
        self.assertTrue(outbox.requeue_item_with_epoch(root, item_id, reset_attempts=True)[1])
        self.assertFalse({"maybe_posted", "ended_by"} & set(self.item()) or self.item()["refusals"])
        outbox._write_item(root, item_id, {**self.item(), "maybe_posted": "damaged"})
        self.drain(5)
        self.assertEqual((len(self.lane.posts), self.item()["reason"]), (1, "outcome-unknown"))

    def test_the_core_s_outbox_keeps_the_mark_the_same_way(self):
        spec = importlib.util.spec_from_file_location("core_outbox", Path(gb.__file__).parents[3] / "src" / "outbox.py")
        core = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"core_outbox": core}), \
                mock.patch.object(sys, "path", [str(Path(spec.origin).parent), *sys.path]):
            spec.loader.exec_module(core)
        for module in (core, outbox):
            root = Path(tempfile.mkdtemp(dir=ISO))
            module._write_item(root, "i", {"item_id": "i", "status": "READY", "payload": "p", "retry": {"failures": 7}})
            self.assertFalse(module.too_late_to_repeat(module.read_item(root, "i"), 0))
            self.assertEqual([module.note_refusal(root, "i", at, maybe) for at, maybe in ((10, False), (20, True), (90, True))],
                             [1, 2, 3])
            item = module.read_item(root, "i")
            self.assertEqual((item["maybe_posted"]["at"], item["retry"]["failures"]), (20, 0))
            self.assertEqual([module.too_late_to_repeat(item, now) for now in (19, 20, 320, 321)], [True, False, False, True])
            self.assertTrue(module.too_late_to_repeat({"maybe_posted": None}, 20))
            module.park_item(root, "i", "permanent-refusal")
            self.assertEqual([module.read_item(root, "i")[k] for k in ("reason", "ended_by")],
                             ["outcome-unknown", "permanent-refusal"])

    def test_no_connection_then_a_connection_around_the_five_minutes(self):
        for before, back, restart in ((b, s, r) for b in (0, 10 * 3600) for s in (60, 240, 290, 305, 7200) for r in (False, True)):
            with self.subTest(offline_before=before, back_after=back, restart=restart):
                self.setUp()
                self.forgets, mode, sent = False, ["offline"], []

                def respond(payload, mode=mode, sent=sent):
                    if mode[0] == "offline":
                        raise OFFLINE
                    sent.append(self.now)
                    answer = self.homeserver(payload)
                    if mode[0] == "refuses":
                        raise http(403)
                    return answer
                self.lane.respond = respond
                self.write()
                self.drain(before, 60)
                mode[0] = "refuses"
                while not sent and self.now < 1_800_000_000 + before + 3600:
                    self.drain(5)
                mode[0] = "offline"
                while self.now < sent[0] + back:
                    step = 5 if self.now < sent[0] + 600 else 60
                    self.drain(step, step)
                if restart:
                    self.restart()
                if back > 300:
                    self.keys.clear()
                mode[0] = "ok"
                self.drain(3600)
                self.assertEqual(len(self.room), 1, self.room)
                self.assertLessEqual(sent[-1] - sent[0], 300)

    def test_a_sleep_between_the_check_and_the_request(self):
        self.forgets = False
        self.script(("posted", KNOWN[403]))
        self.write()
        self.drain(5)
        real = gb._proactive_dispatch_veto

        def lid_closed(*a):
            veto = real(*a)
            self.now += 3 * 3600
            self.keys.clear()
            return veto
        with mock.patch.object(gb, "_proactive_dispatch_veto", lid_closed):
            self.drain(100)
        self.assertEqual(len(self.room), 1, self.room)
        self.assertEqual(self.item()["reason"], "outcome-unknown")

    def test_a_still_open_line_keeps_to_the_same_rule(self):
        self.forgets = False
        self.answers = ["lost after"]
        with mock.patch.object(gb, "_repeats_dropped", lambda _i: True):
            self.write()
            self.drain(5)
            self.now -= 2 * 3600                    # the wall clock is set back
            self.keys.clear()
            late = outbox._running_clock() + 3 * 3600
            with mock.patch.object(outbox, "_running_clock", lambda: late):
                self.drain(3 * 3600, 60)
        self.assertEqual(len(self.room), 1, self.room)

    def test_a_still_open_line_that_never_left_is_not_dropped_after_twenty_minutes(self):
        item = {"retry": {"failures": 9, "started_at": self.now - 1500}}      # nine tries, no connection
        with mock.patch.object(gb, "_repeats_dropped", lambda _i: True), \
                mock.patch.object(gb, "read_item", lambda *_a: item), \
                mock.patch.object(gb, "_owner_private_send_hold", lambda *_a: None), \
                mock.patch.object(gb, "_delivered_copy_exists", lambda _t: False), \
                mock.patch.object(gb.task_hold, "line_veto", lambda *_a: None):
            self.assertIsNone(gb._proactive_dispatch_veto("i", b'{"task_id": "task-1", "room_id": "!r:x"}'))

    def test_the_running_clock_counts_sleep_on_linux_too(self):
        clocks = {1: 10.0, 7: 10_810.0}
        with mock.patch.object(outbox.time, "clock_gettime", clocks.__getitem__, create=True), \
                mock.patch.object(outbox.time, "CLOCK_MONOTONIC", 1, create=True):
            if hasattr(time, "CLOCK_BOOTTIME"):
                clocks[time.CLOCK_BOOTTIME] = 10_810.0
            else:
                self.assertEqual(outbox._running_clock(), 10.0)
            with mock.patch.object(outbox.time, "CLOCK_BOOTTIME", 7, create=True):
                self.assertEqual(outbox._running_clock(), 10_810.0)

    def test_the_command_after_five_unclear_refusals_gives_five_new_tries(self):
        self.answers = [403] * 5
        self.write()
        self.drain(600)
        self.assertEqual(self.item()["reason"], "outcome-unknown")
        (line,) = [x for x in self.lane.logs if "may have reached" in x]
        self.assertIn("--reset-attempts", line)

    # What may have happened to a message before the next thing does. `there`: a first copy is in the room.
    STATES = {
        "never tried": ([], False), "no connection so far": (["offline"] * 3, False), "sign-in refused": ([401] * 2, False),
        "surely not in the room": ([PROVED] * 2, False), "may be there": ([("posted", KNOWN[403])], True),
        "stopped in the middle": ([("posted", Stopped())], True), "queued by the older version": ([("posted", KNOWN[403])], True)}
    # How it ends then. D: delivered. Told once: N not delivered, U not confirmed. H: ended, and a person chose a
    # second copy. The room accepts again after it; the homeserver forgets its keys whenever minutes pass.
    NEXT = {
        "it is taken": ("ok", "DDDDDUD"), "sign-in refused": (401, "DDDDDUD"), "not in the room": (KNOWN[403], "DDDDDUD"),
        "surely not in the room": (PROVED, "DDDDDUD"), "may not write there": (MAY_NOT, "NNNNUUU"),
        "no answer": ("lost before", "UUUUUUU"), "no answer, but it is there": ("lost after", "UUUUUUU"),
        "too many requests": ("429 after", "UUUUUUU"), "taken without an id": ("no id", "UUUUUUU"),
        "no connection": ("offline", "DDDDDUD"), "stopped in the middle": (("posted", Stopped()), "UUUUUUU"),
        "no connection for hours": (3 * 3600, "DDDDUUU"), "asleep for hours": ("sleep", "DDDDUUU"),
        "a restart": ("restart", "DDDDDUD"), "the bridge off for hours": ("off", "DDDDUUU"),
        "the clock set back": ("back", "DDDDUUU"), "the clock set forward": ("forward", "DDDDUUU"),
        "the first refusal lasts": ("for good", "UUUUUUU"), "sign-in refused for days": ("signed out", "NNNNUUU"),
        "sent again by hand": ("by hand", "DDDDHHH")}

    def test_every_state_meets_whatever_comes_next(self):
        """Never two copies, never silence, never "not delivered" for one that is there."""
        for column, (state, (before, there)) in enumerate(self.STATES.items()):
            for name, (event, ends) in self.NEXT.items():
                with self.subTest(state=state, next=name):
                    self.setUp()
                    self.meets(state, before, there, event, ends[column])

    def meets(self, state, before, there, event, end):
        self.forgets, left, self.hand = False, list(before), False

        def respond(payload):
            answer = left.pop(0) if left else "ok"
            if isinstance(answer, tuple):
                self.homeserver(payload)
                answer = answer[1]
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, dict):
                raise http(403, json.dumps(answer).encode())
            self.answers = [answer]
            return self.homeserver(payload)
        self.lane.respond = respond

        def drain(seconds, step=5):
            for _ in range(int(seconds / step)):
                try:
                    self.drain(step, step)
                except urllib.error.HTTPError:          # a refused sign-in wakes the recovery
                    self.now += step
                except Stopped:
                    self.restart()

        def drain_until_spent():
            while left:
                drain(2, 2)
        self.write()
        drain_until_spent()
        if state == "queued by the older version":
            root, item = self.lane.backend().root, self.item()
            for new in ("refusals", "maybe_posted"):
                item.pop(new)
            outbox._write_item(root, item["item_id"], item)
        self.assertEqual(len(self.room), int(there))
        running = outbox._running_clock
        moved = 0.0
        if event in ("sleep", "off", "back", "forward") or isinstance(event, int) and event > 1000:
            if event in ("sleep", "off") or isinstance(event, int):
                if isinstance(event, int):
                    left[:] = ["offline"] * 9999
                    drain(event, 60)
                    left.clear()
                else:
                    self.now += 3 * 3600
                moved = 3 * 3600.0
                self.keys.clear()
            else:
                self.now += -2 * 3600 if event == "back" else 2 * 3600
            if event == "off":
                self.restart()
        elif event == "restart":
            self.restart()
        elif event == "for good":
            left[:] = [KNOWN[403]] * 9999
        elif event == "signed out":
            left[:] = [401] * 9999
        elif event == "by hand":
            root, item_id = self.lane.backend().root, (self.item_or_none() or {"item_id": "none yet"})["item_id"]
            if there:                       # it ends once the five minutes are over
                self.now += 600
                drain(400)
            asked = outbox.requeue_item_with_epoch(root, item_id, reset_attempts=True)[1]
            self.assertEqual(asked is not None, there, "only what has ended can be sent again")
            if there:
                self.hand, self.first = True, self.told()
                (kept,) = (self.lane.results / "undelivered").glob("proactive-1*")
                kept.rename(self.lane.results / NAME)
        elif event != "ok":
            left[:] = [event]
        with mock.patch.object(outbox, "_running_clock", lambda: running() + moved):
            drain(330, 10)
            drain(900, 60)
            if event == "signed out":
                drain(30 * 3600, 900)
            if event == "back":
                drain(2 * 3600, 60)         # a claim of the stopped process counts as fresh until then
            ended, note = self.item(), None if self.hand else self.told()
        self.assertEqual({"DELIVERED": "H" if self.hand else "D"}.get(ended["status"], {"outcome-unknown": "U"}.get(ended.get("reason"), "N")), end, ended)
        if end == "H":
            self.assertEqual((ended["status"], len([b for b in self.room if b.endswith(BODY)])), ("DELIVERED", 2))
            self.assertTrue(self.first.startswith("I couldn't confirm"))
            return
        self.assertLessEqual(len(self.room), 1, self.room)
        self.assertEqual("" if note is None else note[:18], {"D": "", "N": "I couldn't get one", "U": "I couldn't confirm"}[end])
        if end != "U":
            self.assertEqual(len(self.room), int(end == "D"))

    def test_an_older_item_sent_again_by_hand_goes_out(self):
        self.answers = ["offline", "lost after"]
        self.write()
        self.drain(60)
        root, item = self.lane.backend().root, self.item()
        self.assertEqual((len(self.lane.posts), item["reason"]), (2, "outcome-unknown"))
        item.pop("refusals")                                            # parked by the older version
        outbox._write_item(root, item["item_id"], item)
        self.now += 3 * 3600
        self.assertTrue(outbox.requeue_item_with_epoch(root, item["item_id"])[1])     # as its log line said: no reset
        (kept,) = (self.lane.results / "undelivered").glob("proactive-1*")
        kept.rename(self.lane.results / NAME)
        self.drain(60)
        self.assertEqual((len(self.lane.posts), self.item()["status"]), (3, "DELIVERED"))

    def test_an_item_of_the_older_version_counts_from_its_first_try(self):
        for hours, posts in ((0, 2), (3, 1)):
            with self.subTest(hours=hours):
                self.setUp()
                self.script("offline")
                self.write()
                self.drain(5)
                root, item = self.lane.backend().root, self.item()
                item.pop("refusals")
                outbox._write_item(root, item["item_id"], item)
                self.now += hours * 3600
                self.restart()
                self.drain(600)
                self.assertEqual((len(self.lane.posts), self.item().get("reason")), (posts, "outcome-unknown" if hours else None))

    def test_a_new_item_without_a_connection_for_three_hours_still_goes_out(self):
        self.answers = ["offline"] * 9999
        self.write()
        self.assertIsNone(self.item_or_none())
        self.drain(3 * 3600, 60)
        self.assertEqual((self.item()["refusals"], "maybe_posted" in self.item()), (0, False))
        self.restart()
        self.answers = []
        self.drain(1200)
        self.assertEqual((len(self.room), self.item()["status"]), (1, "DELIVERED"))

    def item_or_none(self):
        return next(iter(self.lane.items()), None)

    def test_a_message_sent_again_by_hand_is_told_again_when_it_is_unclear_again(self):
        self.answers = ["lost after"]
        self.write()
        self.drain(60)
        self.assertIsNotNone(self.told())
        self.drain(60)
        self.assertIsNone(self.told())
        (kept,) = (self.lane.results / "undelivered").glob("proactive-1*")
        self.assertTrue(outbox.requeue_item_with_epoch(self.lane.backend().root, next(
            i["item_id"] for i in self.lane.items() if "notice" not in i["item_id"]), reset_attempts=True))
        kept.rename(self.lane.results / NAME)
        self.answers = ["lost after"]
        self.drain(60)
        self.assertIn("I couldn't confirm that one of my messages", self.told() or "")

    def test_a_message_that_surely_never_arrived_is_said_so(self):
        for answers, sends in (([401] * 9999, None), ([PROVED] * 9999, 5), ([MAY_NOT] * 9999, 1), (["offline"] * 9999, None)):
            with self.subTest(answers=answers[0]):
                self.setUp()
                self.answers = answers
                self.write()
                end = self.now + 26 * 3600
                for _ in range(26 * 60):        # a refused sign-in raises, and that pass takes no time
                    if end - self.now >= 300:
                        with contextlib.suppress(urllib.error.HTTPError):
                            self.drain(end - self.now, 300)
                self.assertEqual(self.lane.where("proactive-1"), "undelivered")
                self.assertIn(len(self.lane.posts), (sends or len(self.lane.posts),))
                self.assertRegex(self.told(), r"I couldn't get one of my messages, .*, through to the server, so it "
                                              r"probably never arrived\.\n\nI still have the text")

    def test_a_room_is_linked_only_for_an_owner_shown_to_be_in_it_and_nothing_is_quoted(self):
        room = "!Elsewhere:ag2.space"
        for members, linked in (((pl.AGENT, pl.owner_of(pl.AGENT)), True), ((pl.AGENT, "@guest:ag2.space"), False), ((), False)):
            with self.subTest(members=members):
                self.setUp()
                self.rooms = {room: members}
                self.answers = ["lost after"] * 999
                with mock.patch.object(gb, "_guard_proactive_for_room", lambda _n, _t, body, _r: (body, False)):
                    self.write(f"[channel: {room}]\n{BODY}")
                    self.drain(1500)
                note = self.told()
                self.assertEqual((f"It was for this room: https://matrix.to/#/{room}?via=" in note, "ask me" in note),
                                 (linked, False))
                self.assertIn("I couldn't confirm that", note)

    def test_a_file_for_a_room_the_owner_is_not_in_is_only_counted(self):
        room = "!Elsewhere:ag2.space"
        self.rooms = {room: (pl.AGENT,)}
        for reason, words in ((gb._MAYBE_SENT, "I couldn't confirm that a file for one of my messages, written "),
                              ("HTTP 413", "I couldn't send a file for one of my messages, written ")):
            with self.subTest(reason), mock.patch.object(gb, "_upload_attachment", lambda *_a: (False, reason)), \
                    mock.patch.object(gb, "_guard_proactive_for_room", lambda _n, _t, body, _r: (body, False)):
                self.setUp()
                self.write(f"[channel: {room}]\n{BODY}\n[file: /tmp/plan.pdf]")
                self.drain(30)
                note = self.told()
                self.assertTrue(note.startswith(words), note)
                self.assertFalse("plan.pdf" in note or "ask me" in note.lower(), note)

    def test_the_notice_is_for_the_owner_the_message_was_queued_for(self):
        self.answers = ["lost after"] * 999
        self.write()
        self.drain(60)
        self.owner = "@next-owner:ag2.space"
        self.drain(1500)
        self.assertIsNone(self.told())
        self.owner = pl.owner_of(pl.AGENT)
        self.assertIn("one of my messages", self.told())

    def test_what_is_lost_and_what_is_unclear_are_told_apart(self):
        entry = {"gave_up_at": self.now, "agent": pl.AGENT, "owner": self.owner, "room_id": pl.OWNER_DM, "written": None}
        own = {**entry, "own": True, "files": 0}
        gb._change_lost_replies({"a": {**entry, "room": ""}, "b": {**own, "sure": True},
                                 "c": {**own, "sure": False}, "d": {**own, "sure": False, "files": 2}})
        lost, unclear = self.told().split("I couldn't confirm that these arrived:")
        self.assertIn("- One of my answers\n- One of my messages\n\nI still have the texts", lost)
        self.assertIn("- One of my messages\n- 2 files for one of my messages", unclear)

    def test_a_list_that_cannot_be_used_holds_no_message_and_the_owner_is_told_later(self):
        """Unreadable or unwritable: the message is set aside at once, and a restart does not forget it."""
        read, write = gb._read_record, gb._durable_write
        def unreadable(path, *a):
            return None if path == gb.LOST_REPLIES_FILE else read(path, *a)
        def unwritable(path, text):
            return False if path == gb.LOST_REPLIES_FILE else write(path, text)
        for broken in (mock.patch.object(gb, "_read_record", unreadable), mock.patch.object(gb, "_durable_write", unwritable)):
            with self.subTest(broken.new.__name__):
                self.setUp()
                self.answers = ["lost after"]
                self.write()
                with broken:
                    self.drain(60)
                    self.assertEqual((self.lane.where("proactive-1"), len(self.lane.posts)), ("undelivered", 1))
                    gb._LOST_UNSAVED.clear()                            # the process ends; its file stays
                    gb._LOST_UNSAVED_READ = False
                    gb._keep_lost("later", {"own": True, "gave_up_at": self.now, "agent": "", "owner": ""}, "later")
                self.assertIn("one of my messages", self.told())
                self.assertEqual(set(gb._load_lost_replies()) - {"later"}, {self.item()["item_id"].replace("~", "-")})
                self.assertIn("later", gb._load_lost_replies())
                self.assertEqual(len(self.lane.posts), 1)

    def test_a_stop_in_the_middle_of_the_send(self):
        for down in (400, 3000):
            with self.subTest(down=down):
                self.setUp()
                self.answers = ["died"]
                self.write()
                with self.assertRaises(Stopped):
                    self.drain(5)
                self.now += down
                self.restart()
                self.drain(120)
                self.assertEqual((self.room, len(self.lane.posts), self.lane.where("proactive-1")), ([BODY], 1, "undelivered"))
                self.assertIn("I couldn't confirm that", self.told())

    def test_a_computer_without_a_network_for_hours(self):
        self.lane.respond = lambda _p: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError(61, "refused")))
        self.write()
        self.drain(3 * 3600, 60)
        self.assertEqual(self.lane.where("proactive-1"), "pending")
        self.lane.respond = self.homeserver
        self.drain(1200, 30)
        self.assertEqual(len(self.room), 1)
        self.assertRegex(self.room[0], r"\A\(written (at|on) .+\)\n\n" + BODY)

    def test_a_file_that_did_not_go_out_is_named(self):
        for reason, words in ((gb._MAYBE_SENT, r"I couldn't confirm that a file for one of my messages, written .*, arrived\."),
                              ("HTTP 413", r"I couldn't send a file for one of my messages, written ")):
            with self.subTest(reason), mock.patch.object(gb, "_upload_attachment", lambda *_a: (False, reason)):
                self.setUp()
                self.write(f"{BODY}\n[file: /tmp/plan.pdf]")
                self.drain(30)
                self.assertEqual(self.room, [BODY])
                note = self.told()
                self.assertRegex(note, words)
                self.assertRegex(note, r"It was for this message: https://matrix\.to/#/!OwnerDmRoomXyZ:ag2\.space/\$0")

    def test_a_stop_between_the_text_and_its_file(self):
        def stop(*_a, **_k):
            raise Stopped
        real = outbox.record_delivered
        with mock.patch.object(outbox, "record_delivered", stop):
            self.write(f"{BODY}\n[file: /tmp/plan.pdf]")
            with self.assertRaises(Stopped):
                self.drain(5)
        self.assertIs(outbox.record_delivered, real)
        self.now += 400
        self.restart()
        self.drain(30)
        self.assertEqual((self.room, self.lane.where("proactive-1")), ([BODY], "archived"))
        self.assertIn("a file for one of my messages", self.told())

    def test_a_claimed_file_whose_age_cannot_be_read_is_sent_without_a_note(self):
        self.write()
        real = Path.stat

        def stat(path, **kw):
            if ".sending." in path.name:
                raise OSError("gone")
            return real(path, **kw)
        self.now += 7200
        with mock.patch.object(gb, "read_ready_result", lambda _p: BODY), mock.patch.object(Path, "stat", stat):
            self.drain(5)
        self.assertEqual(self.room, [BODY])


# What each answer to a room send proves. `sent`: how often a server that always answers so gets the message.
NEVER_LEFT = "no connection was made, or the gateway's own refusal, word for word: tried again for a day"
UNCLEAR = "may have been posted: sent once, the owner is told"
NETWORK = [
    (urllib.error.URLError(ConnectionRefusedError(61, "refused")), NEVER_LEFT),
    (urllib.error.URLError(socket.gaierror(8, "unknown host")), NEVER_LEFT),
    # urllib does not say whether these came before, during or after the request was written.
    *((error, UNCLEAR) for error in (
        urllib.error.URLError(TimeoutError("connect or send")), TimeoutError("read"), socket.timeout("read"),
        urllib.error.URLError(ConnectionResetError(54, "reset")), ConnectionResetError(54, "reset"),
        urllib.error.URLError(BrokenPipeError(32, "pipe")), ConnectionAbortedError(53, "aborted"),
        urllib.error.URLError(OSError(errno.ENETUNREACH, "unreachable")),
        urllib.error.URLError(OSError(errno.EHOSTUNREACH, "no route")),
        urllib.error.URLError(ssl.SSLError("handshake or later")),
        urllib.error.URLError(OSError("Tunnel connection failed: 502")),
        http_client.RemoteDisconnected("closed"), http_client.IncompleteRead(b"{"), http_client.BadStatusLine("x"),
        json.JSONDecodeError("no JSON", "", 0)))]


REFUSED_429 = b'HTTP/1.1 429 Slow\r\nContent-Length: 17\r\n\r\n{"error": "slow"}'


class WhatAnAnswerProves(unittest.TestCase):
    def verdict(self, error):
        def send(*_a):
            raise error
        try:
            provider.AG2SpaceRoomMessageProvider(send, lambda *_a: None).deliver(
                "i", json.dumps({"room_id": "!r:x", "body": "b"}).encode(), "i#0")
        except provider.ProviderIndeterminate:
            return UNCLEAR
        except provider.ProviderPermanentRefused:
            return "ends"
        except provider.ProviderRefused:
            return NEVER_LEFT
        return "delivered"

    def test_every_status(self):
        for code in range(300, 600):
            self.assertEqual(self.verdict(http(code)), NEVER_LEFT if code in KNOWN else UNCLEAR, code)
            for body in (b"", b"<html>slow down</html>", b"[]", b"{", b'{"status": 429}', b'{"error": ""}',
                         b'{"error": {"code": 1015}}', b"\xff",
                         b'{"error": "rate limit exceeded"}', b'{"error": "forbidden"}', b'{"error": "Unauthorized"}',
                         b'{"error": "unauthorized", "request_id": "1"}', b'{"error": "not a room member (HTTP 403)"}',
                         b'{"error": "send failed: sender is not in this room"}',
                         *(json.dumps(said).encode() for said in (
                             {**PROVED, "posted": "unknown"}, {**PROVED, "posted": True}, {**PROVED, "reason": "other"},
                             {**KNOWN[403], "posted": False}, {**KNOWN[403], "reason": "not_in_room"}, {**MAY_NOT, "posted": 0},
                             {**PROVED, "x": 1}, {**MAY_NOT, "posted": "unknown"}, {**MAY_NOT, "reason": None})), *(json.dumps(said).encode()
                                                                            for at, said in KNOWN.items() if at != code)):
                self.assertEqual(self.verdict(http(code, body)), UNCLEAR, (code, body))
        self.assertEqual((provider.SIGN_IN_REFUSED, provider.NOT_IN_ROOM), ((401, KNOWN[401]), (403, KNOWN[403])))
        for said, proves in ((PROVED, NEVER_LEFT), (MAY_NOT, "ends")):
            self.assertEqual(self.verdict(http(403, json.dumps(said).encode())), proves, said)

    def test_a_refusal_one_character_off_is_unclear(self):
        for said in (KNOWN[403], PROVED, MAY_NOT):
            for field in ("error", "reason"):
                text = said.get(field, "")
                for at in range(len(text)):
                    near = {**said, field: text[:at] + text[at + 1:]}
                    self.assertEqual(self.verdict(http(403, json.dumps(near).encode())), UNCLEAR, near)
            for code in (400, 401, 404, 409):
                self.assertEqual(self.verdict(http(code, json.dumps(said).encode())), UNCLEAR, (code, said))

    def test_a_zero_is_not_the_word_false(self):
        for zero in (0, 0.0):
            for said in (PROVED, MAY_NOT):
                near = {**said, "posted": zero}
                self.assertEqual(self.verdict(http(403, json.dumps(near).encode())), UNCLEAR, near)

    def test_every_network_error(self):
        for error, proves in NETWORK:
            self.assertEqual(self.verdict(error), proves, repr(error))

    def test_the_shared_rule_for_other_senders_is_unchanged(self):
        policy = sys.modules["ag2_sparrow.send_failure_policy"]
        again = {c for c in range(300, 600) if policy.is_retryable_http_status(c)}
        self.assertEqual(again, {408, 425, 429, *range(500, 600)})
        with self.assertRaises(provider.ProviderIndeterminate):     # an answer's id is kept: tried again, never refused
            provider.AG2SpaceResultProvider(mock.Mock(side_effect=http(408))).deliver("i", b'{"id": "i"}', "i#0")

    def test_over_a_real_connection(self):
        """The bridge's own request against a server that posts first and then answers badly."""
        for name, answer, proves in (
                ("408 after the post", b"HTTP/1.1 408 Request Timeout\r\nContent-Length: 0\r\n\r\n", UNCLEAR),
                ("425 after the post", b"HTTP/1.1 425 Too Early\r\nContent-Length: 0\r\n\r\n", UNCLEAR),
                ("closed after the post", b"", UNCLEAR),
                ("half an answer", b'HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n{"ok"', UNCLEAR),
                ("a redirect to a closed port", b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/\r\n"
                                                b"Content-Length: 0\r\n\r\n", UNCLEAR),
                ("429 from a hop", b"HTTP/1.1 429 Slow\r\nContent-Length: 0\r\n\r\n", UNCLEAR),
                ("429 with a reason", REFUSED_429, UNCLEAR),
                ("the gateway's refused sign-in", b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 25\r\n\r\n'
                                                  b'{"error": "unauthorized"}', NEVER_LEFT)):
            with self.subTest(name), socket.create_server(("127.0.0.1", 0)) as server:
                got = []

                def serve():
                    conn, _addr = server.accept()
                    with conn:
                        data = conn.recv(65536)
                        while b"dedupe_key" not in data:
                            data += conn.recv(65536)
                        got.append(data)
                        conn.sendall(answer)
                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                with mock.patch.object(gb, "URL", f"http://127.0.0.1:{server.getsockname()[1]}"), \
                        mock.patch.object(gb, "TOKEN", "invented"), self.assertRaises(Exception) as failed:
                    gb._post_room_message("!r:x", "b", "i#0", None, time.monotonic() + 5)
                thread.join(5)
                self.assertEqual((len(got), self.verdict(failed.exception)), (1, proves))

    def test_a_redirected_post_is_never_judged_by_where_it_leads(self):
        """Accepted, redirected, and the target refuses the sign-in in the gateway's own words: still unclear. With a time
        limit and without one, which is how a message the owner released is sent."""
        for limit in (None, 5):
            asked = []

            class Server(http_server.BaseHTTPRequestHandler):
                def log_message(self, *_a):
                    pass

                def do_POST(self, asked=asked):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    asked.append("POST")
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_GET(self, asked=asked):
                    asked.append("GET")
                    self.wfile.write(b'HTTP/1.1 401 No\r\nContent-Length: 25\r\n\r\n{"error": "unauthorized"}')
            with self.subTest(limit=limit), http_server.HTTPServer(("127.0.0.1", 0), Server) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                with mock.patch.object(gb, "URL", f"http://127.0.0.1:{server.server_port}"), \
                        mock.patch.object(gb, "TOKEN", "invented"), self.assertRaises(Exception) as failed:
                    gb._post_room_message("!r:x", "b", "i#0", None, limit and time.monotonic() + limit)
                server.shutdown()
                self.assertEqual((asked, self.verdict(failed.exception)), (["POST"], UNCLEAR))


if __name__ == "__main__":
    unittest.main()
