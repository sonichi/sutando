#!/usr/bin/env python3
"""A withheld result's private review goes to one room. The gateway's plain 403 "not in this room" proves nothing:
the review may stand there. Only an answer that says so (`posted: false`) lets the same review go to a new room;
else it is kept, and the owner is told once and can still see it and decide."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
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
        self.now, self.answers, self.sent, self.there, self.created = 1_800_000_000.0, [], [], [], []
        for name, value in {
                "TASKS_DIR": self.tasks, "_STATE": self.state, "_LOG_DIR": root / "logs",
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
        for name in ("time", "monotonic"):
            p = mock.patch.object(gw.time, name, lambda: self.now)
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
        answer = self.answers.pop(0) if self.answers else "ok"
        if isinstance(answer, tuple) and answer[0] == "posted":
            self.there.append((payload["room_id"], payload["dedupe_key"]))
            answer = answer[1]
        if isinstance(answer, tuple):
            raise urllib.error.HTTPError("https://gw.invalid/v1/room", answer[0], "x", {},
                                         io.BytesIO(json.dumps(answer[1]).encode()))
        if isinstance(answer, BaseException):
            raise answer
        self.there.append((payload["room_id"], payload["dedupe_key"]))
        return {"ok": True, "event_id": f"$e{len(self.sent)}"}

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
        """How many rooms hold a part of the review."""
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
        self.assertEqual(self.sent, [OLD] * 5)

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
        self.assertTrue(all("Kept private" in words for words in said), said)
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


if __name__ == "__main__":
    unittest.main()
