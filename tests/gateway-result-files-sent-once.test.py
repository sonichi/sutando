#!/usr/bin/env python3
"""A reply's file reaches its room at most once, whatever fails or restarts, and the reply says what
is known about it by its name alone, never by a path of this machine."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import outbox, remote_gateway_bridge as gw  # noqa: E402

ROOM, TID = "!room:example.org", "task-1"
START = 1_800_013_800.0
UNSURE = "[attachment plan.txt: I couldn't confirm that the file arrived. If you don't see it, ask me for it again]"
SIGNED_OUT = b'{"error": "unauthorized"}'


class Crash(BaseException):
    pass


def http_error(code, body=b"{}"):
    return urllib.error.HTTPError("https://gateway.invalid", code, "x", {}, io.BytesIO(body))


class Gateway:
    """Posts every upload it gets, as the real one does; recognises a result by its id."""

    def __init__(self):
        self.upload = self.result = None        # what the call raises, or {} for an empty answer
        self.lands = False
        self.files, self.tries, self.replies = [], 0, {}

    def request(self, method, path, payload=None, **_kw):
        media = path.endswith("/media")
        trouble = self.upload if media else self.result
        self.tries += media
        if trouble is None or self.lands:
            if media:
                self.files.append(payload["filename"])
            else:
                self.replies.setdefault(payload["id"], payload["body"])
        if isinstance(trouble, urllib.error.HTTPError):
            trouble.fp.seek(0)                  # each answer has its body
        if isinstance(trouble, BaseException):
            raise trouble
        return {"ok": True} if trouble is None else trouble


class SentOnce(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.results, self.tasks, self.state = (self.root / d for d in ("results", "tasks", "state"))
        for d in (self.results, self.tasks, self.state):
            d.mkdir()
        self.now, self.server, self.logs = START, Gateway(), []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in dict(
                RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive",
                UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered", TASKS_DIR=self.tasks,
                _STATE=self.state, DEDUP_ALIAS_FILE=self.state / "aliases.json",
                TASK_ROOMS_FILE=self.state / "rooms.json", TASK_MEDIA_FILE=self.state / "media.json",
                INFLIGHT_FILE=self.state / "inflight.json", ACK_FIRST_FILE=self.state / "ack-first.json",
                LOST_REPLIES_FILE=self.state / "lost.json", RESULT_FILES_FILE=self.state / "files.json",
                GATEWAY_STATUS_FILE=self.state / "status.json",
                GATEWAY_INSTANCE="", _INST_SUFFIX="", _DELIVERY_CORE=None, _RELAY_CORE=None,
                _req=self.server.request, _log=self.logs.append, _empty_is_lost=lambda: True,
                is_path_sendable=lambda _p: True, _UPLOAD_WAITS={}).items():
            stack.enter_context(patch.object(gw, name, value))
        stack.enter_context(patch.object(outbox, "_activity_completed", return_value=None))
        stack.enter_context(patch.object(time, "time", lambda: self.now))
        self.restart()

    def restart(self):
        gw._DELIVERY_CORE = None
        gw._UPLOAD_WAITS.clear()
        gw._delivery_core().backend.clock = lambda: self.now

    def reply(self, body="Here it is", tid=TID, name="plan.txt"):
        (self.tasks / f"{tid}.txt").write_text(
            f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\ntask: Send me the plan\naccess_tier: owner\n")
        gw._record_task_room(tid, ROOM)
        self.file = self.root / "secret folder" / name
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text("the plan")
        path = self.results / f"{tid}.txt"
        path.write_text(f"{body}\n[file: {self.file}]")
        os.utime(path, (self.now, self.now))

    def passes(self, n, step=5.0, restart=False, tid=TID):
        for _ in range(n):
            with contextlib.suppress(Crash):
                gw._post_ready_results({tid})
            self.now += step
            if restart:
                self.restart()

    def test_an_upload_in_doubt_is_never_repeated_and_the_reply_says_so(self):
        doubts = [http_error(403), http_error(403, b'{"error": "forbidden"}'), http_error(401, b"<html>x"), http_error(500), http_error(503), http_error(408), TimeoutError("cut"), {},
                  urllib.error.URLError(TimeoutError("cut")), ConnectionResetError(), Crash(),
                  http.client.IncompleteRead(b""), json.JSONDecodeError("x", "", 0)]
        for n, doubt in enumerate(doubts):
            for lands in (True, False):
                for restart in (True, False):
                    with self.subTest(doubt=repr(doubt), lands=lands, restart=restart):
                        tid = f"task-{n}{lands}{restart}".lower()
                        self.server.files, self.server.tries = [], 0
                        self.reply(tid=tid)
                        self.server.upload, self.server.lands = doubt, lands
                        self.server.result = http_error(503) if not isinstance(doubt, Crash) else None
                        self.passes(3, restart=restart, tid=tid)
                        self.server.upload = self.server.result = None
                        self.passes(4, step=60.0, restart=restart, tid=tid)
                        self.assertEqual(self.server.tries, 1)
                        self.assertEqual(len(self.server.files), int(lands))
                        self.assertEqual(self.server.replies[tid], f"Here it is\n{UNSURE}")

    def test_a_sent_file_stays_sent_while_its_text_fails_over_restarts(self):
        self.reply()
        self.server.result = http_error(503)
        self.passes(8, step=30.0, restart=True)
        self.assertEqual(self.server.replies, {})
        self.server.result = None
        self.passes(5, step=300.0, restart=True)
        self.assertEqual(self.server.files, ["plan.txt"])
        self.assertEqual(self.server.replies, {TID: "Here it is"})
        self.assertEqual(json.loads(gw.RESULT_FILES_FILE.read_text()), {}, "the list outlived its reply")

    def test_with_no_connection_the_reply_waits_and_the_file_still_arrives(self):
        for trouble in (urllib.error.URLError(ConnectionRefusedError()), urllib.error.URLError(socket.gaierror())):
            with self.subTest(trouble=repr(trouble)):
                self.server.files, self.server.tries, self.server.replies = [], 0, {}
                gw._DELIVERY_CORE, tid = None, f"task-{type(trouble.reason).__name__}".lower()
                self.restart()
                self.reply(tid=tid)
                self.server.upload = self.server.result = trouble
                self.passes(720, tid=tid)
                self.assertEqual((self.server.files, self.server.replies), ([], {}))
                self.assertLessEqual(self.server.tries, 14, "an hour without a server is tried with growing pauses")
                self.server.upload = self.server.result = None
                self.passes(200, tid=tid)
                self.assertEqual(self.server.files, ["plan.txt"])
                self.assertIn("Here it is", self.server.replies[tid])
                self.assertNotIn("attachment", self.server.replies[tid])

    def test_a_refused_sign_in_after_a_sleep_holds_the_file_no_longer_than_its_text(self):
        self.now += 9 * 3600                            # asleep: the sign-in ran out meanwhile
        self.reply()
        self.server.upload = self.server.result = http_error(401, SIGNED_OUT)
        self.passes(60)
        self.assertEqual((self.server.files, self.server.replies), ([], {}))
        self.assertGreater(self.server.tries, 3)
        self.restart()
        self.server.upload = self.server.result = None
        self.passes(120)
        self.assertEqual((self.server.files, self.server.replies[TID]), (["plan.txt"], "Here it is"))

    def test_a_sign_in_refused_all_day_lets_the_text_go_with_a_note(self):
        self.reply()
        self.server.upload = http_error(401, SIGNED_OUT)
        self.passes(300, step=300.0)
        self.assertIn("Here it is\n[attachment not sent: plan.txt (the sign-in was refused)]", self.server.replies[TID])

    def test_once_the_text_is_stored_the_same_text_is_ruled_on(self):
        self.reply(body="")
        self.server.result = http_error(503)
        self.passes(1)
        ruled = []
        with patch.object(gw, "_deliver_result_payload", lambda _t, _w, body, **_k: ruled.append(body)):
            self.passes(1)
        self.assertEqual(ruled, ["(file attached)"])
        with patch.object(gw, "read_item", lambda *_a: {"status": "READY", "payload": "{", "source_ready_sha256": "x"}), \
                patch.object(gw, "source_digest", lambda _t: "x"):
            self.assertIsNone(gw._reply_waits(TID, TID, None))

    def test_the_reply_waits_for_its_file_through_days_asleep(self):
        self.reply()
        self.server.upload = self.server.result = urllib.error.URLError(ConnectionRefusedError())
        self.passes(300, step=1.0)
        self.now += 3 * 86400
        self.passes(60, step=1.0)
        self.server.upload = self.server.result = None
        self.passes(960, step=1.0)
        self.assertEqual(self.server.files, ["plan.txt"])
        self.assertIn("Here it is", self.server.replies[TID])
        self.assertNotIn("attachment", self.server.replies[TID])

    def test_a_file_the_server_could_not_be_reached_for_all_day_does_not_hold_the_text(self):
        self.reply()
        self.server.upload = urllib.error.URLError(ConnectionRefusedError())
        self.passes(300, step=300.0)
        self.assertIn("[attachment not sent: plan.txt (the server could not be reached)]", self.server.replies[TID])

    def test_the_wait_for_a_file_ends_after_a_day_of_trying_however_often_the_bridge_restarts(self):
        for every in (6, 20):
            for list_works in (True, False):
                with self.subTest(restart_every=every, list_works=list_works):
                    tid = f"task-restarts{every}{list_works}".lower()
                    self.reply(tid=tid)
                    self.server.upload = urllib.error.URLError(ConnectionRefusedError())
                    start, writes = self.now, gw._durable_write
                    kept = (lambda path, text, ok=list_works, writes=writes: (
                        (ok or path != gw.RESULT_FILES_FILE) and writes(path, text)))
                    with patch.object(gw, "_durable_write", kept):
                        while tid not in self.server.replies and self.now - start < 10 * 86400:
                            self.passes(every * 12, step=300.0, tid=tid)
                            self.restart()
                    self.assertIn("[attachment not sent: plan.txt", self.server.replies[tid])
                    self.assertTrue(24 <= (self.now - start) / 3600 <= 24 + 2 * every, (self.now - start) / 3600)

    def test_several_files_share_one_day(self):
        self.reply()
        other = self.file.with_name("table.csv")
        other.write_text("1")
        path = self.results / f"{TID}.txt"
        path.write_text(path.read_text() + f"\n[file: {other}]")
        os.utime(path, (self.now, self.now))
        self.server.upload, start = urllib.error.URLError(ConnectionRefusedError()), self.now
        while TID not in self.server.replies and self.now - start < 5 * 86400:
            self.passes(12, step=300.0)
            self.restart()
        self.assertEqual(self.server.replies[TID].count("attachment not sent"), 2)
        self.assertLess(self.now - start, 27 * 3600)

    def test_a_damaged_wait_starts_again_and_a_new_text_waits_anew(self):
        digest = "d" * 64
        for wait in ("x", [1, 2], [1, 2, "3", 4], None):
            gw.RESULT_FILES_FILE.write_text(json.dumps({TID: {"at": 1, "files": {}, "result": digest, "wait": wait}}))
            self.assertIsNone(gw._upload_wait(TID, digest))
        self.assertTrue(gw._note_result_file(TID, digest, "/x", None, (1, 5.0, 9.0, 4.0)))
        self.assertEqual(gw._upload_wait(TID, digest), (1, 5.0, 9.0, 4.0))
        self.assertIsNone(gw._upload_wait(TID, "e" * 64))

    def test_no_note_names_a_local_path(self):
        self.server.upload = http_error(413, b'{"error": "media exceeds 26214400 bytes"}')
        self.reply()
        self.passes(1)
        self.assertEqual(self.server.replies[TID], "Here it is\n[attachment not sent: plan.txt (HTTP 413)]")
        for n, why in enumerate(("missing", "folder", "refused", "no room")):
            with self.subTest(why=why):
                tid = f"task-local{n}"
                self.reply(tid=tid)
                if why in ("missing", "folder"):
                    self.file.unlink()
                if why == "folder":
                    self.file.mkdir()
                if why == "no room":
                    gw._forget_task_room(tid)
                with patch.object(gw, "is_path_sendable", lambda _p, why=why: why != "refused"):
                    self.passes(1, tid=tid)
                if why == "folder":
                    self.file.rmdir()
                self.assertIn("[attachment not sent: plan.txt (", self.server.replies[tid])
                self.assertNotIn("/", self.server.replies[tid])
        self.assertEqual(self.server.tries, 1)

    def test_another_reply_under_the_same_id_sends_its_own_file(self):
        self.reply()
        self.server.result = http_error(503)
        self.passes(1)
        self.assertEqual(gw._result_files(TID, "another reply", None), {})
        self.assertEqual(self.server.files, ["plan.txt"])

    def test_a_result_given_up_on_and_requeued_does_not_send_its_file_again(self):
        self.reply()
        self.server.result = http_error(503)
        self.passes(300, step=300.0)
        root = gw._delivery_core().backend.root
        self.assertEqual(outbox.item_status(root, TID), "PARKED")
        for n in range(gw._RESULT_FILES_KEPT):          # as many others come and go meanwhile, for 29 days
            self.now += 29 * 86400 / gw._RESULT_FILES_KEPT
            self.assertTrue(gw._note_result_file(f"task-other{n}", "d", "/x", "sent"))
        self.assertIn(TID, gw._load_result_files())
        (kept,) = (self.results / "undelivered").glob(f"{TID}-*.txt")
        kept.rename(self.results / f"{TID}.txt")
        outbox.requeue_item_with_epoch(root, TID, reset_attempts=True, operator="t", reason="asked")
        self.server.result = None
        self.restart()
        self.passes(3)
        self.assertIn("Here it is", self.server.replies[TID])
        self.assertEqual(self.server.files, ["plan.txt"])

    def test_nothing_is_uploaded_while_the_list_cannot_be_read_or_written(self):
        self.reply()
        with patch.object(gw, "_durable_write", lambda path, text: False):
            self.passes(3)
        gw.RESULT_FILES_FILE.mkdir()                    # reading it is an OSError
        self.passes(3)
        self.assertEqual((self.server.tries, self.server.replies), (0, {}))
        gw.RESULT_FILES_FILE.rmdir()
        self.passes(2)
        self.assertEqual((self.server.files, self.server.replies), (["plan.txt"], {TID: "Here it is"}))

    def test_a_list_that_cannot_be_kept_all_day_does_not_hold_the_text(self):
        for name, broken in (("written", {"_note_result_file": lambda *_a: False}),
                             ("read", {"_result_files": lambda *_a: None})):
            with self.subTest(name), patch.multiple(gw, **broken):
                tid = f"task-{name}"
                self.server.tries = 0
                self.reply(tid=tid)
                self.passes(3, tid=tid)
                self.assertNotIn(tid, self.server.replies)
                self.passes(290, step=300.0, tid=tid)
                self.passes(3, tid=tid)
                self.assertIn("plan.txt", self.server.replies[tid])
                self.assertEqual(self.server.tries, 0)

    def test_results_with_the_same_file_name_do_not_mix(self):
        self.reply(tid="task-a")
        self.server.result = http_error(503)
        self.passes(1, tid="task-a")
        self.reply(tid="task-b")
        self.passes(1, tid="task-b")
        self.assertEqual(self.server.files, ["plan.txt", "plan.txt"])

    def test_a_reason_that_still_names_a_folder_is_not_shown(self):
        self.assertEqual(gw._attachment_note("/a/plan.txt", "read failed: /private/a/other"),
                         "[attachment not sent: plan.txt (it could not be read)]")

    def test_a_damaged_list_never_counts_as_an_empty_one(self):
        for n, damage in enumerate(("{", "[]", '{"TID": 5}', '{"TID": {"result": 1, "files": [], "at": 1}}',
                                    '{"TID": {"at": "x"}}')):
            with self.subTest(damage=damage):
                self.server.files, self.server.tries, tid = [], 0, f"task-dam{n}"
                self.reply(tid=tid)
                with patch.object(gw, "_deliver_result_payload", side_effect=Crash()):
                    self.passes(1, tid=tid)                             # the file arrives, its text is not stored
                self.assertEqual(self.server.files, ["plan.txt"])
                gw.RESULT_FILES_FILE.write_text(damage.replace("TID", tid))
                self.restart()
                self.passes(5, step=300.0, restart=True, tid=tid)
                self.assertEqual((self.server.tries, self.server.replies.get(tid)), (1, None))
                (aside,) = self.state.glob("files.json.damaged-*")
                self.assertEqual(aside.read_text(), damage.replace("TID", tid))
                aside.unlink()
                self.reply(tid=f"{tid}-new")                            # one first tried afterwards is not held up
                self.passes(2, tid=f"{tid}-new")
                self.assertEqual(self.server.replies[f"{tid}-new"], "Here it is")
                self.passes(290, step=300.0, tid=tid)
                self.passes(3, tid=tid)
                self.assertEqual(self.server.tries, 2)
                self.assertTrue(self.server.replies[tid].endswith(f"\n\nHere it is\n{UNSURE}"))

    def test_a_stored_text_needs_the_list_no_more(self):
        self.reply()
        self.server.result = http_error(503)
        self.passes(2)
        gw.RESULT_FILES_FILE.write_text("{")
        self.server.result = None
        self.passes(3, restart=True)
        self.assertEqual((self.server.files, self.server.replies), (["plan.txt"], {TID: "Here it is"}))

    def test_a_list_full_of_open_answers_drops_none_and_takes_no_new_file(self):
        self.reply(tid="task-oldest")
        with patch.object(gw, "_deliver_result_payload", side_effect=Crash()):
            self.passes(1, tid="task-oldest")
        doc = gw._load_result_files()
        for n in range(gw._RESULT_FILES_KEPT + 20):
            parked = n % 2                              # one that is parked can still be requeued
            (self.results / "undelivered").mkdir(exist_ok=True)
            (self.results / (f"undelivered/task-open{n}-17.txt" if parked else f"task-open{n}.txt")).write_text("x")
            doc[f"task-open{n}"] = {"result": "d", "at": self.now + n, "files": {"/x": "sent"}}
        gw.RESULT_FILES_FILE.write_text(json.dumps(doc))
        self.now += 40 * 86400
        self.restart()
        self.reply(tid="task-late")
        self.passes(2, tid="task-late")
        self.assertEqual((self.server.tries, self.server.replies), (1, {}))
        self.assertEqual(gw._load_result_files(), doc)
        self.passes(3, tid="task-oldest")
        self.assertEqual((self.server.files, self.server.tries), (["plan.txt"], 1))
        self.passes(290, step=300.0, tid="task-late")
        self.passes(3, tid="task-late")
        self.assertIn("[attachment not sent: plan.txt (", self.server.replies["task-late"])
        self.assertEqual(self.server.tries, 1)

    def test_with_the_parked_answers_unreadable_no_entry_is_dropped(self):
        (self.results / "undelivered").write_text("not a folder")
        doc = {f"task-gone{n}": {"result": "d", "at": self.now, "files": {"/x": "sent"}}
               for n in range(gw._RESULT_FILES_KEPT)}
        gw.RESULT_FILES_FILE.write_text(json.dumps(doc))
        self.assertFalse(gw._note_result_file(TID, "d", "/x", "sent"))
        self.assertEqual(gw._load_result_files(), doc)

    def test_closed_answers_make_room_for_an_open_one(self):
        gw.RESULT_FILES_FILE.write_text(json.dumps({f"task-gone{n}": {
            "result": "d", "at": self.now - n, "files": {"/x": "sent"}} for n in range(gw._RESULT_FILES_KEPT)}))
        self.reply()
        self.server.result = http_error(503)
        self.passes(1)
        kept = gw._load_result_files()
        self.assertEqual((len(kept), TID in kept, f"task-gone{gw._RESULT_FILES_KEPT - 1}" in kept),
                         (gw._RESULT_FILES_KEPT, True, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
