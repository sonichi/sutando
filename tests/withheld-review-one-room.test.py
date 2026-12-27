#!/usr/bin/env python3
"""A withheld result's private review goes to one room. The gateway's plain 403 "not in this room" proves nothing:
the review may stand there. Only an answer that says so (`posted: false`) lets the same review go to a new room;
else it is kept, and the owner is told once and can still see it and decide."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.cheap_passes import cheap_passes  # noqa: E402
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gw, _READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})

AGENT, OWNER = "@agent:example.org", "@owner:example.org"
OLD, NEW, OWNER_DM = "!old:example.org", "!new:example.org", "!dm:example.org"
# The gateway's answers to a room message, as its own code writes them.
SAID = "send failed: sender is not in this room (HTTP 403)"
PLAIN = (403, {"error": SAID})
PROVED = (403, {"error": SAID, "posted": False, "reason": "not_in_room"})
MAY_NOT = (403, {"error": "send failed: sender is not in this room or may not write in it (HTTP 403)",
                 "posted": False, "reason": "send_not_allowed"})
UPGRADED = (400, {"error": "not allowed: room upgraded", "reason": "room_upgraded",
                  "replacement_room": "!next:example.org", "sender_joined_replacement": False})
BODY = "[channel: !elsewhere:example.org]\nrouted output\n"


_DEAD = subprocess.Popen([sys.executable, "-c", "pass"])
_DEAD.wait()
DEAD = _DEAD.pid


class Stopped(BaseException):
    """The process dies here."""


class OneRoom(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state, self.tasks = root / "state", root / "tasks"
        self.state.mkdir()
        self.tasks.mkdir()
        (root / "results").mkdir()
        self.now, self.answers, self.sent, self.there, self.created = 1_800_000_000.0, [], [], [], []
        self.keys, self.says = {}, {}
        for name, value in {
                "RESULTS_DIR": root / "results", "_WITHHELD_OUTBOX": None, "TASKS_DIR": self.tasks, "_STATE": self.state, "_LOG_DIR": root / "logs",
                "_WITHHELD_DM_CACHE": self.state / "withheld-review-dm.json",
                "_WITHHELD_CONTROL_DIR": self.state / "control", "_GATEWAY_OWNER_DM_HINT": "",
                "LOST_REPLIES_FILE": self.state / "lost.json", "_LOST_UNSAVED": {}, "_LOST_UNSAVED_READ": False,
                "_WITHHELD_TASK_OUTPUT": {}, "_REVIEW_ROOM_REFUSALS": {}, "_REVIEW_ROOM_CREATE_BACKOFF": {},
                "_reenroll_identity": lambda: AGENT, "_gateway_owner": lambda timeout=None: OWNER,
                "resolve_destination": lambda *_a, **_k: OWNER_DM, "_log": lambda *_a: None,
                "_req": self.gateway}.items():
            p = mock.patch.object(gw, name, value)
            p.start()
            self.addCleanup(p.stop)
        cheap = cheap_passes(gw)
        cheap.__enter__()
        self.addCleanup(cheap.__exit__, None, None, None)
        self.set = 0        # by how much the wall clock was set; the other one goes on
        for name, clock in (("time", lambda: self.now), ("monotonic", lambda: self.now - self.set)):
            p = mock.patch.object(gw.time, name, clock)
            p.start()
            self.addCleanup(p.stop)
        self.cache(OLD)

    def cache(self, room):
        gw._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": room, "private": True}))

    def gateway(self, _method, _path, payload=None, timeout=35, **_kw):
        """Each send takes the next answer: (status, body) refuses; ("posted", answer) posts first."""
        if payload["op"] == "create":
            self.created.append(NEW)
            return {"ok": True, "room_id": NEW}
        self.assertEqual(payload["op"], "message")
        self.sent.append(payload["room_id"])
        answer = self.answers.pop(0) if self.answers else self.says.get(payload["room_id"], "ok")
        if isinstance(answer, tuple) and answer[0] == "posted":
            self.post(payload)
            answer = answer[1]
        if isinstance(answer, tuple):
            raise urllib.error.HTTPError("https://gw.invalid/v1/room", answer[0], "x", {},
                                         io.BytesIO(json.dumps(answer[1]).encode()))
        if isinstance(answer, BaseException):
            raise answer
        if answer == "no id":
            return answer
        self.post(payload)
        return {"ok": True, "event_id": f"$e{len(self.sent)}"}

    def post(self, payload):
        """The homeserver knows a repeat for half an hour. `there` lists every copy it really posted."""
        copy = (payload["room_id"], payload["dedupe_key"])
        if not 0 <= self.now - self.keys.get(copy, -10**9) <= 1800:
            self.there.append(copy)
        self.keys[copy] = self.now

    def scan(self, tid="task-1", seconds=60):
        """One pass a second, as the result drain does."""
        (self.tasks / f"{tid}.txt").write_text(f"id: {tid}\nsource: ag2space\nchannel_id: !shared:example.org\n"
                                               "task: hello\naccess_tier: team\n")
        got = None
        for _ in range(seconds):
            got = gw._guarded_result_body(tid, BODY)
            self.now += 1
        return got

    def restart(self):
        gw._WITHHELD_TASK_OUTPUT.clear()
        gw._REVIEW_ROOM_REFUSALS.clear()

    def record(self, tid="task-1"):
        return json.loads(gw.team_result_guard.withheld_review_artifact(self.state, tid, BODY).read_text())

    def notices(self):
        return [e for e in (gw._load_lost_replies() or {}).values()]

    def copies(self):
        """How many rooms hold a part of the review; no room holds one twice."""
        self.assertEqual(len(self.there), len(set(self.there)), self.there)
        return len({room for room, _key in self.there})

    def kept(self, got):
        record = self.record()
        self.assertEqual(got[0], "[no-send]")
        self.assertIn("not confirmed", got[1])
        self.assertEqual((record["status"], record["dm_unconfirmed"], record["dm_room_id"]), ("awaiting_owner", True, OLD))
        self.assertNotIn(NEW, self.sent)
        (told,) = self.notices()
        text = gw._lost_notice_text([told], self.now, lambda _r: False, OWNER_DM)
        self.assertEqual(text, "I couldn't confirm that a private review of a result I held back from a shared room "
                               f"(`{record['review_id']}`) arrived.\n\nIf you don't see it, ask me for it again.")
        self.assertNotIn("routed output", text + gw.LOST_REPLIES_FILE.read_text())

    def test_a_refusal_that_proves_nothing_opens_no_second_room(self):
        self.answers = [("posted", PLAIN)] + [PLAIN] * 4        # a new room would take it
        got = self.scan()
        self.assertEqual((self.copies(), len(self.sent)), (1, 5))
        self.kept(got)
        self.restart()
        self.scan(seconds=600)
        self.assertEqual((len(self.sent), len(self.notices())), (5, 1))

    def test_a_proved_refusal_opens_one(self):
        for answers, tries in (([PROVED] * 5, 5), ([MAY_NOT], 1), ([UPGRADED], 1),
                               ([urllib.error.URLError(ConnectionRefusedError(61, "refused"))] * 3 + [PROVED] * 5, 8)):
            with self.subTest(answers=answers[0]):
                self.setUp()
                self.answers = answers
                got = self.scan()
                self.assertEqual((got[0], self.sent), ("[no-send]", [OLD] * tries + [NEW] * 2))
                self.assertEqual((self.record()["dm_room_id"], self.copies(), self.notices()), (NEW, 1, []))

    def test_whatever_else_may_have_left_the_review_there_opens_no_second_room(self):
        lost = TimeoutError("timed out")
        for name, answers in (("plain, then proved", [("posted", PLAIN)] + [PROVED] * 9),
                              ("a timeout, then proved", [("posted", lost)] + [PROVED] * 9),
                              ("a server error, then an upgrade", [("posted", (502, {"error": "send failed"})), UPGRADED]),
                              ("the first part is there", ["ok"] + [PROVED, "ok"] * 9),
                              ("other words", [("posted", (403, {"error": "sender is not in this room"}))] + [PROVED] * 9)):
            with self.subTest(name):
                self.setUp()
                self.answers = answers
                got = self.scan()
                self.assertEqual(self.copies(), 1)
                self.kept(got)

    def test_a_stop_in_the_middle_of_the_send(self):
        self.answers = [("posted", Stopped())] + [PROVED] * 9
        with self.assertRaises(Stopped):
            self.scan()
        self.restart()
        self.kept(self.scan())
        self.assertEqual(self.copies(), 1)

    def test_a_refusal_hours_ago_is_not_followed_by_another_send(self):
        self.answers = [("posted", PLAIN)]
        self.scan(seconds=1)
        self.now += 3 * 3600
        self.restart()
        self.kept(self.scan())
        self.assertEqual(self.sent, [OLD])

    def test_another_review_room_meanwhile(self):
        self.answers = [("posted", TimeoutError("timed out"))]
        self.scan(seconds=1)
        self.cache(NEW)
        self.kept(self.scan())
        self.assertEqual(self.sent, [OLD])

    def test_a_review_of_the_older_version_may_have_been_tried(self):
        real = gw.team_result_guard.update_record
        with mock.patch.object(gw.team_result_guard, "update_record", lambda *_a, **_k: False):
            self.scan(seconds=1)
        path = gw.team_result_guard.withheld_review_artifact(self.state, "task-1", BODY)
        record = self.record()
        version = gw.team_result_guard.record_version(record)
        del record["names_its_room"]
        self.assertTrue(real(path, record, expect=version))
        self.answers = [PROVED] * 9
        self.kept(self.scan())
        self.assertEqual(self.sent, [])

    def test_a_sleep_right_before_the_request(self):
        self.answers = [("posted", PLAIN)]
        self.scan(seconds=1)
        self.now += 2
        real = gw._review_messages

        def lid_closed(record):
            self.now += 3 * 3600
            return real(record)
        with mock.patch.object(gw, "_review_messages", lid_closed):
            self.kept(self.scan())
        self.assertEqual(self.sent, [OLD])

    def test_a_review_that_got_no_answer_hours_ago_is_not_sent_again(self):
        for name, first in (("no answer", TimeoutError("timed out")), ("a server error", (502, {"error": "send failed"})),
                            ("a stop in the middle", Stopped())):
            with self.subTest(name):
                self.setUp()
                self.answers = [("posted", first)]
                try:
                    self.scan(seconds=1)
                except Stopped:
                    pass
                self.now += 3 * 3600                # the server has forgotten the key
                self.restart()
                self.kept(self.scan())
                self.assertEqual(self.there.count(self.there[0]), 1, "a second copy in the same room")

    def test_a_release_decided_without_a_card_that_does_not_arrive_is_told(self):
        for name, error in (("no answer", TimeoutError("timed out")),
                            ("refused for good", urllib.error.HTTPError("https://gw.invalid", 403, "x", {}, io.BytesIO(
                                json.dumps(MAY_NOT[1]).encode())))):
            with self.subTest(name):
                self.setUp()
                self.answers = [PLAIN] * 5
                self.scan()
                rid, said = self.record()["review_id"], []

                def gateway(_method, where, payload=None, error=error, said=said, **_kw):
                    if where == "/v1/results":
                        said.append(payload["body"])
                    elif payload["op"] == "message":
                        raise error
                    return {"ok": True}
                with mock.patch.object(gw, "_tier_for", lambda *_a: "owner"), mock.patch.object(gw, "_req", gateway), \
                        mock.patch.object(gw, "_WITHHELD_OUTBOX", None):
                    self.assertTrue(gw._handle_review_decision({
                        "task": f"No {rid}", "channel_id": OWNER_DM, "user_id": OWNER, "access_tier": "owner", "id": "reply-1"}))
                    for _ in range(5):
                        gw._retry_withheld_reviews()
                        self.now += 60
                told = any("could not be confirmed" in words or "publication failed" in words for words in said)
                self.assertTrue(told or len(self.notices()) > 1, said)

    def test_the_next_review_goes_to_a_new_room(self):
        self.answers = [PLAIN] * 5
        self.scan()
        self.scan("task-2")
        self.assertEqual((self.sent, self.record("task-2")["dm_room_id"]), ([OLD] * 5 + [NEW] * 2, NEW))

    def test_the_new_room_refuses_too(self):
        self.answers = [PROVED] * 5 + [PLAIN]
        got = self.scan()
        self.assertIn("not confirmed", got[1])
        self.assertEqual((self.record()["dm_room_id"], len(self.notices())), (NEW, 1))

    def test_the_owner_can_still_decide(self):
        self.answers = [PLAIN] * 5
        self.scan()
        rid = self.record()["review_id"]

        def decided(words, room, user=OWNER):
            with mock.patch.object(gw, "_tier_for", lambda *_a: "owner"):
                return gw._match_review_decision({"task": words, "channel_id": room, "user_id": user}) is not None
        self.assertEqual([decided(f"No {rid}", room) for room in (OLD, OWNER_DM, "!shared:example.org")],
                         [True, True, False])
        self.assertFalse(decided("No", OWNER_DM) or decided(f"No {rid}", OWNER_DM, "@other:example.org"))

    def test_a_decision_in_the_owner_s_dm_is_answered_and_leaves_nothing_open(self):
        self.answers = [PLAIN] * 5
        self.scan()
        rid, posted = self.record()["review_id"], []
        path = gw.team_result_guard.withheld_review_artifact(self.state, "task-1", BODY)

        def gateway(method, where, payload=None, **kw):
            posted.append((where, payload))
            return {"ok": True}
        with mock.patch.object(gw, "_tier_for", lambda *_a: "owner"), mock.patch.object(gw, "_req", gateway):
            reply = {"task": f"Yes {rid}", "channel_id": OWNER_DM, "user_id": OWNER, "access_tier": "owner"}
            self.assertTrue(gw._handle_review_decision({**reply, "id": "reply-1"}))
            gw._retry_withheld_reviews()
            self.assertTrue(gw._handle_review_decision({**reply, "id": "reply-2"}))
            gw._retry_withheld_reviews()
        said = [p["body"] for where, p in posted if where == "/v1/results"]
        self.assertEqual((len(said), len(posted)), (2, 2), posted)
        self.assertTrue(all("Kept private" in words and "write again" not in words for words in said), said)
        self.assertFalse(path.exists(), "still open")
        self.assertTrue((path.parent / "archive" / path.name).exists())

    def test_nothing_is_sent_that_could_not_be_noted_first_and_a_note_that_fails_is_tried_again(self):
        real = gw.team_result_guard.update_record
        with mock.patch.object(gw.team_result_guard, "update_record", lambda *_a, **_k: False):
            self.assertIsNone(self.scan(seconds=5)[0])
        self.assertEqual(self.sent, [])
        self.answers = [PLAIN] * 5
        with mock.patch.object(gw.team_result_guard, "update_record",
                               lambda path, record, **k: "dm_unconfirmed" not in record and real(path, record, **k)):
            self.assertIsNone(self.scan()[0])
        self.kept(self.scan())
        self.assertEqual(self.sent, [OLD] * 5)


    # What may have happened to a review before the next thing does, and how many of its two parts are in the old room.
    LOST, OFFLINE = TimeoutError("timed out"), urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    STATES = {
        "never tried": ([], 0), "no connection so far": ([OFFLINE] * 2, 0), "surely not in the room": ([PROVED] * 2, 0),
        "refused, may be there": ([("posted", PLAIN)], 1), "no answer, may be there": ([("posted", LOST)], 1),
        "stopped in the middle": ([("posted", Stopped())], 1), "its first part is there": (["ok", OFFLINE], 1),
        "tried by the older version": ([("posted", LOST)], 1)}
    # D: in the old room, once. M: in a new room, and none of it in the old one. Kept, and the owner is told once:
    # U: not confirmed, N: not delivered.
    NEXT = {
        "it is taken": ([], "DDDDDDDU"), "sign-in refused": ([(401, {"error": "unauthorized"})], "DDDDDDDU"),
        "not in the room": ([PLAIN], "DDDDDDDU"), "surely not in the room": ([PROVED], "DDDDDDDU"),
        "no answer": ([LOST], "DDDDDDDU"), "no answer, but it is there": ([("posted", LOST)], "DDDDDDDU"),
        "a server error": ([(502, {"error": "send failed"})], "DDDDDDDU"), "no connection": ([OFFLINE], "DDDDDDDU"),
        "stopped in the middle": ([("posted", Stopped())], "DDDDDDDU"), "a restart": ("restart", "DDDDDDDU"),
        "not in the room, for good": ({OLD: PLAIN}, "UUUUUUUU"), "surely not in the room, for good": ({OLD: PROVED}, "MMMUUUUU"),
        "surely in no room": ({OLD: PROVED, NEW: PROVED}, "NNNUUUUU"),
        "may not write there": ([MAY_NOT], "MMMUUUUU"), "the room was upgraded": ([UPGRADED], "MMMUUUUU"),
        "server errors for hours": ([(502, {"error": "send failed"})] * 9999, "UUUUUUUU"),
        "no connection for hours": ("offline", "DDDUUUUU"), "asleep for hours": ("sleep", "DDDUUUUU"),
        "the bridge off for hours": ("off", "DDDUUUUU"), "the clock set back": ("back", "DDDUUUUU"),
        "the clock set forward": ("forward", "DDDUUUUU"), "another review room": ("moved", "MMMUUUUU")}

    def test_every_state_of_a_review_meets_whatever_comes_next(self):
        """No part twice in one room, no part in two rooms, never silence."""
        for column, (state, (before, there)) in enumerate(self.STATES.items()):
            for name, (event, ends) in self.NEXT.items():
                with self.subTest(state=state, next=name):
                    self.setUp()
                    self.review_meets(state, before, there, event, ends[column])

    def passes(self, seconds, step=1):
        got = None
        for _ in range(int(seconds / step)):
            try:
                got = self.scan(seconds=1)
            except Stopped:
                self.restart()
            self.now += step - 1
        return got

    def review_meets(self, state, before, there, event, end):
        self.answers = list(before)
        while self.answers:
            self.passes(1)
        self.assertEqual(len(self.there), there)
        if state == "tried by the older version":
            path = gw.team_result_guard.withheld_review_artifact(self.state, "task-1", BODY)
            record = self.record()
            version = gw.team_result_guard.record_version(record)
            for new in ("names_its_room", "maybe_in_room"):
                del record[new]
            self.assertTrue(gw.team_result_guard.update_record(path, record, expect=version))
        if isinstance(event, list):
            self.answers = list(event)
        elif isinstance(event, dict):
            self.says = event
        elif event in ("restart", "off"):
            self.restart()
        elif event == "moved":
            self.cache(NEW)
        if event == "offline":
            self.answers = [self.OFFLINE] * 9999
            self.passes(3 * 3600, 60)
            self.answers = []
        if event in ("back", "forward"):
            self.set = 2 * 3600 * (1 if event == "forward" else -1)
        self.now += {"sleep": 3 * 3600, "off": 3 * 3600, "forward": 2 * 3600, "back": -2 * 3600}.get(
            event if isinstance(event, str) else "", 0)
        got = self.passes(120) or (None, "")
        if got[0] is None:
            got = self.passes(1200, 10)
        record, rooms = self.record(), {room for room, _part in self.there}
        self.assertEqual(got[0], "[no-send]")
        notices = self.notices()
        self.assertEqual(("N" if notices[0]["sure"] else "U") if record.get("dm_unconfirmed")
                         else {OLD: "D", NEW: "M"}[record["dm_room_id"]], end, record)
        self.assertEqual((len(self.there), len(rooms) <= 1), (len({p for _r, p in self.there}), True), self.there)
        self.assertEqual(len(notices), int(end in "UN"))
        if end == "N":
            self.assertEqual(self.there, [])
        if end in "DM":
            self.assertEqual(self.known(), {(OLD if end == "D" else NEW, part) for _room, part in self.there})
            self.assertEqual(len(self.known()), 2)

    def known(self):
        return set(self.there)


    # The same for a result the owner released with "No", with a card of its review and without one.
    RELEASES = {
        "never tried": ([], 0), "no connection so far": ([OFFLINE] * 2, 0), "sign-in refused": ([(401, {"error": "unauthorized"})] * 2, 0),
        "surely not in the room": ([PROVED] * 2, 0), "refused, may be there": ([("posted", PLAIN)], 1),
        "stopped in the middle": ([("posted", Stopped())], 1)}
    # P: published. The owner is told in the card, else by one line: U: not confirmed, F: failed.
    NEXT_RELEASE = {
        "it is taken": ([], "PPPPPU"), "sign-in refused": ([(401, {"error": "unauthorized"})], "PPPPPU"),
        "not in the room": ([PLAIN], "PPPPPU"), "surely not in the room": ([PROVED], "PPPPPU"),
        "no connection": ([OFFLINE], "PPPPPU"), "a restart": ("restart", "PPPPPU"),
        "no answer": ([LOST], "UUUUUU"), "no answer, but it is there": ([("posted", LOST)], "UUUUUU"),
        "a server error": ([(502, {"error": "send failed"})], "UUUUUU"), "taken without an id": (["no id"], "UUUUUU"),
        "stopped in the middle": ([("posted", Stopped())], "UUUUUU"), "the room was upgraded": ([UPGRADED], "UUUUUU"),
        "not in the room, for good": ([PLAIN] * 99, "UUUUUU"), "surely not in the room, for good": ([PROVED] * 99, "FFFFUU"),
        "may not write there": ([MAY_NOT], "FFFFUU"), "no connection for hours": ("offline", "PPPPUU"),
        "no connection for days": ("days", "FFFFUU"), "no answer, and 200 newer entries": ("full", "UUUUUU"),
        "no answer, sent again by hand, no answer": ("again", "UUUUUU"),
        "asleep for hours": ("sleep", "PPPPUU"), "the bridge off for hours": ("off", "PPPPUU"),
        "the clock set back": ("back", "PPPPUU"), "the clock set forward": ("forward", "PPPPUU")}

    def test_every_state_of_a_release_with_a_card_meets_whatever_comes_next(self):
        self.every_release(card=True)

    def test_every_state_of_a_release_without_a_card_meets_whatever_comes_next(self):
        self.every_release(card=False)

    def every_release(self, card):
        """At most one copy in the room, and the owner always learns how it ended."""
        for column, (state, (before, there)) in enumerate(self.RELEASES.items()):
            for name, (event, ends) in self.NEXT_RELEASE.items():
                with self.subTest(card=card, state=state, next=name):
                    self.setUp()
                    self.release_meets(card, before, there, event, ends[column])

    def release_told(self):
        """A release without a card that got no answer, and whose owner has read the line about it."""
        self.answers = [PLAIN] * 5
        self.scan()

        def gateway(_method, _where, payload=None, **_kw):
            if payload.get("op") == "message":
                raise TimeoutError("timed out")
            return {"ok": True}
        for p in (mock.patch.object(gw, "_tier_for", lambda *_a: "owner"), mock.patch.object(gw, "_req", gateway)):
            p.start()
            self.addCleanup(p.stop)
        self.assertTrue(gw._handle_review_decision({
            "task": f"No {self.record()['review_id']}", "channel_id": OWNER_DM, "user_id": OWNER,
            "access_tier": "owner", "id": "reply-1"}))
        self.beats(60, 10)
        (key, entry), = [(k, e) for k, e in gw._load_lost_replies().items() if e.get("release")]
        self.assertTrue(gw._change_lost_replies({key: {
            "gave_up_at": entry["gave_up_at"], "run": entry["run"], "state": gw._NOTICE_TOLD}}))
        self.now += 1000

    def test_the_first_answer_says_when_there_will_be_another(self):
        for card in (True, False):
            with self.subTest(card=card):
                self.setUp()
                self.answers = [] if card else [PLAIN] * 5
                self.scan()
                said = []
                with mock.patch.object(gw, "_tier_for", lambda *_a: "owner"), mock.patch.object(gw, "_publish_review", lambda *_a: False), \
                        mock.patch.object(gw, "_req", lambda _m, where, payload=None, **_k: said.append((where, payload["body"])) or {"ok": True}):
                    gw._handle_review_decision({"task": f"No {self.record()['review_id']}", "channel_id": OLD if card else OWNER_DM,
                                                "user_id": OWNER, "access_tier": "owner", "id": "reply-1"})
                    gw._retry_withheld_reviews()
                (answer,) = [body for where, body in said if where == "/v1/results"]
                self.assertEqual(answer.endswith("room is pending. I'll write again only if it doesn't arrive."), not card, answer)

    def releases_owed(self):
        return [e for e in self.notices() if e.get("release")]

    def test_a_release_that_was_told_is_not_told_again_once_the_list_is_full(self):
        self.release_told()
        self.beats(60, 10)
        self.assertEqual(self.releases_owed(), [], "told once")
        self.assertTrue(gw._change_lost_replies({
            f"task-{n}": {"gave_up_at": self.now, "state": gw._NOTICE_TOLD} for n in range(gw.LOST_REPLIES_KEPT)}))
        self.beats(60, 10)
        self.assertEqual(self.releases_owed(), [], "and only once")

    def test_a_release_sent_again_by_hand_that_is_lost_again_is_told_again(self):
        self.release_told()
        root = gw._withheld_outbox().backend.root
        (item,) = gw.list_items(root)
        self.assertEqual(item["status"], "PARKED")
        gw.requeue_item_with_epoch(root, item["item_id"])
        self.beats(60, 10)
        self.assertEqual(len(self.releases_owed()), 1)

    def beats(self, seconds, step=1):
        for _ in range(int(seconds / step)):
            try:
                gw._retry_withheld_reviews()
            except Stopped:
                self.release_restart()
            self.now += step

    def release_restart(self):
        gw._WITHHELD_OUTBOX = None
        for claim in gw.RESULTS_DIR.glob(".outbox-withheld-review/**/*.claim"):
            claim.write_text(json.dumps({**json.loads(claim.read_text()), "pid": DEAD, "start_usec": None}))

    def release_meets(self, card, before, there, event, end):
        self.answers = [] if card else [PLAIN] * 5
        self.scan()
        self.assertEqual(self.record().get("dm_unconfirmed"), None if card else True)
        self.there, self.answers, shown = [], [], []
        path, real = gw.team_result_guard.withheld_review_artifact(self.state, "task-1", BODY), gw._publish_review

        def gateway(method, where, payload=None, **kw):
            if where == "/v1/results" or payload["op"] == "edit":
                shown.extend([payload["body"]] if where != "/v1/results" else [])
                return {"ok": True}
            answer = self.gateway(method, where, payload, **kw)
            return {"ok": True} if answer == "no id" else answer
        with mock.patch.object(gw, "_tier_for", lambda *_a: "owner"), mock.patch.object(gw, "_req", gateway):
            with mock.patch.object(gw, "_publish_review", lambda *_a: False):
                self.assertTrue(gw._handle_review_decision({
                    "task": f"No {self.record()['review_id']}", "channel_id": OLD if card else OWNER_DM, "user_id": OWNER,
                    "access_tier": "owner", "id": "reply-1"}))
            self.assertIs(gw._publish_review, real)
            self.answers = list(before)
            while self.answers:
                self.beats(1)
            self.assertEqual(len(self.there), there)
            if isinstance(event, list):
                self.answers = list(event)
            elif event in ("restart", "off"):
                self.release_restart()
            if event == "offline":
                self.answers = [self.OFFLINE] * 9999
                self.beats(3 * 3600, 300)
                self.answers = []
            if event == "days":
                self.answers = [self.OFFLINE] * 9999
                self.beats(30 * 3600, 900)
                self.answers = []
            if event in ("full", "again"):
                self.answers = [self.LOST] * 2
                self.beats(400, 10)             # also over the claim of a stopped process
                first = [(k, e) for k, e in gw._load_lost_replies().items() if e.get("release")]
                self.assertEqual(len(first), 0 if card else 1)
                gw._change_lost_replies({k: {"gave_up_at": e["gave_up_at"], "run": e["run"], "state": gw._NOTICE_TOLD}
                                         for k, e in first})
                if event == "full":
                    self.now += 10
                    gw._change_lost_replies({f"task-{n}": {"gave_up_at": self.now, "state": gw._NOTICE_TOLD}
                                             for n in range(gw.LOST_REPLIES_KEPT)})
                else:
                    root = gw._withheld_outbox().backend.root
                    (item,) = gw.list_items(root)
                    self.assertTrue(gw.requeue_item_with_epoch(root, item["item_id"], reset_attempts=True)[1])
                    self.answers = [self.LOST]
            if event in ("back", "forward"):
                self.set = 2 * 3600 * (1 if event == "forward" else -1)
            self.now += {"sleep": 3 * 3600, "off": 3 * 3600, "forward": 2 * 3600, "back": -2 * 3600}.get(
                event if isinstance(event, str) else "", 0)
            self.beats(60, 2)
            self.beats(1200, 60)
            if event == "back":
                self.beats(3 * 3600, 600)           # a claim of the stopped process counts as fresh until then
        live = path if path.exists() else path.parent / "archive" / path.name
        record = json.loads(live.read_text())
        ended = {"published": "P", "publish_failed": "F"}.get(record["status"], "U" if record.get("publish_parked") else "?")
        self.assertEqual(ended, end, record)
        self.assertLessEqual(len(self.there), 1, self.there)
        if end != "U":
            self.assertEqual(len(self.there), int(end == "P"))
        about = [e for e in self.notices() if e.get("release")]
        if card:
            self.assertEqual(about, [])
            self.assertIn({"P": "Published to", "U": "could not be confirmed", "F": "publication failed"}[end], shown[-1])
        else:
            self.assertEqual([e["sure"] for e in about], [] if event == "full" else {"P": [], "U": [False], "F": [True]}[end])
            for entry in about:
                self.assertTrue(gw._lost_notice_text([entry], self.now, lambda _r: False, OWNER_DM).startswith(
                    f"I couldn't {'get' if end == 'F' else 'confirm that'} the result you released from review `wr_"))


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
