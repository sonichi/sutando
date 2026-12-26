#!/usr/bin/env python3
"""A reply's file reaches its room at most once, whatever fails or restarts, and the reply says what
is known about it by its name alone, never by a path of this machine."""
from __future__ import annotations

import contextlib
import errno
import http.client
import io
import json
import os
import socket
import subprocess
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
import ssl  # noqa: E402

ROOM, TID = "!room:example.org", "task-1"
START = 1_800_013_800.0
UNSURE = "I couldn't confirm that the file for this message arrived. If you don't see it, ask me for it again."
NOT_ATTACHED = "I couldn't attach a file to this message."
_ENDED = subprocess.Popen([sys.executable, "-c", "pass"])
_ENDED.wait()
DEAD = _ENDED.pid
BLOCK_PAGE = b"<!DOCTYPE html><title>Attention Required! | Cloudflare</title>"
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
        self.files, self.tries, self.replies, self.names, self.texts = [], 0, {}, [], 0

    def request(self, method, path, payload=None, **_kw):
        media = path.endswith("/media")
        trouble = self.upload if media else self.result
        if callable(trouble):
            trouble = trouble(payload["filename"])
        self.tries += media
        self.texts += not media
        self.names += [payload["filename"]] if media else []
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
                LOST_REPLIES_FILE=self.state / "lost.json",
                GATEWAY_STATUS_FILE=self.state / "status.json",
                GATEWAY_INSTANCE="", _INST_SUFFIX="", _DELIVERY_CORE=None, _RELAY_CORE=None, _FILE_CORE=None,
                _req=self.server.request, _log=self.logs.append, _empty_is_lost=lambda: True,
                is_path_sendable=lambda _p: True).items():
            stack.enter_context(patch.object(gw, name, value))
        stack.enter_context(patch.object(outbox, "_activity_completed", return_value=None))
        stack.enter_context(patch.object(time, "time", lambda: self.now))
        self.restart()

    def restart(self):
        """A new process: what the old one held is a dead process's."""
        gw._DELIVERY_CORE = gw._FILE_CORE = None
        for claim in self.results.glob(".outbox*/**/*.claim"):
            claim.write_text(json.dumps({**json.loads(claim.read_text()), "pid": DEAD, "start_usec": None}))
        for lane in ("result", "file"):
            gw._delivery_core(lane).backend.clock = lambda: self.now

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
                  urllib.error.URLError(TimeoutError("cut")), ConnectionResetError(),
                  OSError(errno.ENETDOWN, "network is down"), OSError(errno.EHOSTUNREACH, "no route"),
                  ssl.SSLError("bad record"), RuntimeError("anything else"),
                  http.client.IncompleteRead(b""), json.JSONDecodeError("x", "", 0)]
        for n, doubt in enumerate(doubts):
            for lands in (True, False):
                for restart in (True, False):
                    with self.subTest(doubt=repr(doubt), lands=lands, restart=restart):
                        tid = f"task-{n}{lands}{restart}".lower()
                        self.server.files, self.server.tries = [], 0
                        self.reply(tid=tid)
                        self.server.upload, self.server.lands = doubt, lands
                        self.server.result = http_error(503)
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
                self.assertNotIn("attach", self.server.replies[tid])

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
        self.assertIn(f"Here it is\n{NOT_ATTACHED}", self.server.replies[TID])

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
        self.assertNotIn("attach", self.server.replies[TID])

    def test_a_file_the_server_could_not_be_reached_for_all_day_does_not_hold_the_text(self):
        self.reply()
        self.server.upload = urllib.error.URLError(ConnectionRefusedError())
        self.passes(300, step=300.0)
        self.assertIn(NOT_ATTACHED, self.server.replies[TID])

    def test_the_wait_for_a_file_ends_after_a_day_of_trying_however_often_the_bridge_restarts(self):
        for every in (6, 20):
            with self.subTest(restart_every=every):
                tid = f"task-restarts{every}"
                self.reply(tid=tid)
                self.server.upload, start = urllib.error.URLError(ConnectionRefusedError()), self.now
                while tid not in self.server.replies and self.now - start < 10 * 86400:
                    self.passes(every * 12, step=300.0, tid=tid)
                    self.restart()
                self.assertIn(NOT_ATTACHED, self.server.replies[tid])
                self.assertTrue(24 <= (self.now - start) / 3600 <= 24 + 2 * every, (self.now - start) / 3600)

    def two_files(self, tid=TID):
        self.reply(tid=tid)
        other = self.file.with_name("table.csv")
        other.write_text("1")
        path = self.results / f"{tid}.txt"
        path.write_text(path.read_text() + f"\n[file: {other}]")
        os.utime(path, (self.now, self.now))

    def test_several_files_share_one_day(self):
        self.two_files()
        self.server.upload, start = urllib.error.URLError(ConnectionRefusedError()), self.now
        while TID not in self.server.replies and self.now - start < 5 * 86400:
            self.passes(12, step=300.0)
            self.restart()
        self.assertEqual(self.server.replies[TID].count(NOT_ATTACHED), 2)
        self.assertLess(self.now - start, 27 * 3600)

    def test_one_file_that_ended_and_one_still_open_hold_the_text_once_and_only_the_failed_one_is_named(self):
        self.two_files()
        plan, table = http_error(500), urllib.error.URLError(ConnectionRefusedError())
        self.server.upload = lambda name: plan if name == "plan.txt" else table
        self.passes(20)
        self.assertEqual(self.server.replies, {})
        self.restart()
        self.server.upload = None
        self.passes(60)
        self.assertEqual((self.server.files, self.server.replies), (["table.csv"], {TID: f"Here it is\n{UNSURE}"}))
        self.assertEqual(self.server.names.count("plan.txt"), 1)
        self.passes(5, step=300.0)
        self.assertEqual(self.server.texts, 1)

    def file_item(self, tid=TID):
        (item,) = outbox.items_of(gw._delivery_core("file").backend.root, f"file~{tid}~")
        return item

    def test_a_broken_answer_to_the_upload_never_holds_a_text_that_is_stored_later(self):
        for n, broken in enumerate((OSError(errno.ENETDOWN, "network is down"), ssl.SSLError("bad record"))):
            with self.subTest(repr(broken)):
                tid = f"task-later{n}"
                self.server.files, self.server.tries, self.server.lands = [], 0, True
                self.reply(tid=tid)
                self.server.upload = broken
                with patch.object(gw, "_deliver_result_payload", return_value=False):
                    self.passes(3, tid=tid)                     # held: its text is not stored yet
                self.server.upload = None
                self.passes(2, tid=tid)
                self.assertEqual((self.server.tries, self.server.replies[tid]), (1, f"Here it is\n{UNSURE}"))

    def test_an_outcome_that_cannot_be_recorded_is_unclear_and_leaves_no_claim(self):
        self.reply()
        backend = gw._delivery_core("file").backend
        with patch.object(backend, "complete", side_effect=OSError("disk full")):
            self.passes(1)
        self.assertEqual((self.server.files, self.server.replies), (["plan.txt"], {}))
        self.passes(2)
        self.assertEqual((self.server.files, self.server.replies[TID]), (["plan.txt"], f"Here it is\n{UNSURE}"))

    def test_a_freshly_made_file_with_the_same_words_goes_out_once_the_first_answer_is_finished(self):
        self.reply()
        self.passes(1)
        for made, files in (("the plan", 1), ("a newer plan", 2), ("a newer plan", 2)):
            self.server.replies.clear()
            self.now += 60
            self.reply()
            self.file.write_text(made)
            outbox._item_path(gw._delivery_core().backend.root, TID).unlink()       # a woken run has an item of its own
            self.passes(1)
            self.assertEqual((len(self.server.files), self.server.replies), (files, {TID: "Here it is"}))

    def test_a_file_changed_while_its_first_try_is_unclear_is_never_sent_again(self):
        for case in ("same process", "restart", "set aside and requeued"):
            with self.subTest(case):
                tid = f"task-changed-{case.split()[0]}"
                self.server.files, self.server.tries, self.server.lands = [], 0, True
                self.reply(tid=tid)
                self.server.upload = TimeoutError("cut")
                with patch.object(gw, "_deliver_result_payload", return_value=False):
                    self.passes(1, tid=tid)
                self.server.upload = None
                self.file.write_text("another plan")
                if case == "restart":
                    self.restart()
                if case.startswith("set aside"):
                    path = self.results / f"{tid}.txt"
                    words = path.read_text()
                    gw._quarantine_undelivered(path, tid, "given up")
                    path.write_text(words)
                    os.utime(path, (self.now, self.now))
                self.passes(2, tid=tid)
                self.assertEqual((self.server.tries, self.server.replies[tid]), (1, f"Here it is\n{UNSURE}"))

    def test_closing_an_older_answer_leaves_the_files_of_the_newer_one_open(self):
        self.reply(body="Old")
        self.server.upload = urllib.error.URLError(ConnectionRefusedError())
        self.passes(1)
        self.reply(body="New")
        self.passes(1)
        gw._retire_superseded(TID, None)
        items = outbox.items_of(gw._delivery_core("file").backend.root, f"file~{TID}~")
        self.assertEqual(sorted(i["status"] for i in items), ["PARKED", "READY"])
        with patch.object(gw, "read_ready_result_with_identity", return_value=None):
            gw._close_result_files(TID)                     # which answer is live cannot be told: nothing is closed
        self.server.upload = None
        self.passes(3)
        self.assertEqual((self.server.files, self.server.replies), (["plan.txt"], {TID: "New"}))

    def test_closing_the_first_run_s_answer_leaves_the_files_of_a_later_run_open(self):
        self.server.upload = urllib.error.URLError(ConnectionRefusedError())
        for tid in (TID, f"{TID}~~2"):
            self.reply(tid=tid)
            gw._upload_result_file(tid, gw._answer_digest("x"), ROOM, str(self.file))
        (self.results / f"{TID}.txt").unlink()
        gw._close_result_files(TID, finished=True)
        items = {i["item_id"].split("~~2~")[0]: i["status"] for i in outbox.list_items(gw._delivery_core("file").backend.root)}
        self.assertEqual((items.pop(f"file~{TID}"), list(items.values())), ("READY", ["PARKED"]))

    def test_what_became_of_a_file_is_there_after_a_restart_in_every_state(self):
        for n, (state, upload, status, note) in enumerate((
                ("waiting", urllib.error.URLError(ConnectionRefusedError()), "READY", None),
                ("unclear", TimeoutError("cut"), "PARKED", UNSURE),
                ("refused", http_error(429, b"slow down"), "PARKED", NOT_ATTACHED),
                ("too big for a hop", http_error(413, b"<html>"), "PARKED", NOT_ATTACHED),
                ("blocked", http_error(403, BLOCK_PAGE), "PARKED",
                 NOT_ATTACHED),
                ("sent", None, "DELIVERED", ""))):
            with self.subTest(state):
                tid = f"task-state{n}"
                self.server.files, self.server.tries = [], 0
                self.reply(tid=tid)
                self.server.upload = upload
                with patch.object(gw, "_deliver_result_payload", side_effect=Crash()):
                    self.passes(1, tid=tid)
                self.assertEqual(self.file_item(tid)["status"], status)
                self.restart()
                self.server.upload = None
                self.passes(3, tid=tid)
                self.assertEqual(self.server.replies[tid], "Here it is" + (f"\n{note}" if note else ""))
                self.assertEqual(self.server.tries, 2 if note is None else 1)

    def test_a_stop_in_the_middle_of_an_upload_reads_as_may_have_been_sent(self):
        self.reply()
        self.server.upload, self.server.lands = Crash(), True
        self.passes(1)
        self.assertIn("dispatching", self.file_item())
        self.restart()
        self.server.upload = None
        self.passes(5, step=100.0)                       # a dead process's hold lasts five minutes
        self.assertEqual((self.server.tries, self.server.files), (1, ["plan.txt"]))
        self.assertEqual(self.server.replies[TID], f"Here it is\n{UNSURE}")

    def test_a_file_that_never_left_is_closed_with_its_answer_and_never_sent_later(self):
        for case in ("no-send", "set aside"):
            with self.subTest(case):
                tid = f"task-{case.replace(' ', '')}"
                self.server.files = []
                self.reply(tid=tid)
                self.server.upload = urllib.error.URLError(ConnectionRefusedError())
                self.passes(2, tid=tid)
                self.assertEqual(self.file_item(tid)["status"], "READY")
                path = self.results / f"{tid}.txt"
                if case == "no-send":
                    path.write_text("[no-send]")
                    os.utime(path, (self.now, self.now))
                    self.passes(1, tid=tid)
                else:
                    gw._quarantine_undelivered(path, tid, "given up")
                self.assertFalse(path.exists())
                self.assertEqual(self.file_item(tid)["reason"], "answer-closed")
                self.server.upload = None
                self.passes(200, step=300.0, tid=tid, restart=False)
                self.assertEqual(self.server.files, [])
        with patch.object(gw, "items_of", side_effect=OSError("x")):
            gw._close_result_files(TID)
        self.assertIn("could not be closed", self.logs[-1])

    def test_no_note_names_a_local_path(self):
        self.server.upload = http_error(413, b'{"error": "media exceeds 26214400 bytes"}')
        self.reply()
        self.passes(1)
        self.assertEqual(self.server.replies[TID], f"Here it is\n{NOT_ATTACHED}")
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
                self.assertIn(NOT_ATTACHED, self.server.replies[tid])
                self.assertNotIn("/", self.server.replies[tid])
        self.assertEqual(self.server.tries, 1)

    def test_another_reply_under_the_same_id_sends_its_own_file(self):
        self.reply()
        self.server.upload = urllib.error.URLError(ConnectionRefusedError())
        self.passes(1)
        self.reply(body="Better")
        self.server.upload = None
        self.passes(2)
        self.assertEqual((self.server.files, self.server.replies), (["plan.txt"], {TID: "Better"}))

    def test_a_result_given_up_on_and_requeued_does_not_send_its_file_again(self):
        self.reply()
        self.server.result = http_error(503)
        self.passes(300, step=300.0)
        root = gw._delivery_core().backend.root
        self.assertEqual(outbox.item_status(root, TID), "PARKED")
        (kept,) = (self.results / "undelivered").glob(f"{TID}-*.txt")
        kept.rename(self.results / f"{TID}.txt")
        outbox.requeue_item_with_epoch(root, TID, reset_attempts=True, operator="t", reason="asked")
        self.server.result = None
        self.restart()
        self.passes(3)
        self.assertIn("Here it is", self.server.replies[TID])
        self.assertEqual(self.server.files, ["plan.txt"])

    def test_a_record_that_cannot_be_written_or_read_sends_no_file_twice_and_holds_no_text(self):
        self.reply(tid="task-unwritable")
        with patch.object(gw._delivery_core("file").backend, "publish", side_effect=OSError("disk full")):
            self.passes(1, tid="task-unwritable")
        self.assertEqual((self.server.tries, self.server.replies["task-unwritable"]),
                         (0, f"Here it is\n{NOT_ATTACHED}"))
        self.reply()
        with patch.object(gw, "_deliver_result_payload", side_effect=Crash()):
            self.passes(1)                              # the file arrives, its text is not stored
        for path in outbox._items_dir(gw._delivery_core("file").backend.root).glob("*.json"):
            path.write_text("{")
        self.restart()
        self.passes(2)
        self.assertEqual((self.server.files, self.server.replies[TID]), (["plan.txt"], f"Here it is\n{UNSURE}"))
        self.reply(tid="task-other")                    # another answer's file is not held by it
        self.passes(1, tid="task-other")
        self.assertEqual(self.server.replies["task-other"], "Here it is")

    def test_results_with_the_same_file_name_do_not_mix(self):
        self.reply(tid="task-a")
        self.server.result = http_error(503)
        self.passes(1, tid="task-a")
        self.reply(tid="task-b")
        self.passes(1, tid="task-b")
        self.assertEqual(self.server.files, ["plan.txt", "plan.txt"])

    def test_the_owner_reads_the_name_and_a_reason_in_plain_words(self):
        for reason, why in (("read failed: /private/a/other", "it couldn't be read"), ("path not allowlisted", "I'm not allowed to send it"),
                            ("file exceeds 5 bytes", "it is too big"), ("HTTP 413", "it is too big"), ("HTTP 404", "the server refused it"),
                            ("room is encrypted", "this chat is encrypted"),
                            ("it could not be sent in a day of trying", "it could not be sent in a day of trying")):
            self.assertEqual(gw._attachment_note("/a/plan.txt", reason, True), f"I couldn't attach plan.txt: {why}.")
            self.assertEqual(gw._attachment_note("/a/plan.txt", reason), NOT_ATTACHED)
        self.assertEqual(gw._attachment_note("/a/plan.txt", gw._MAYBE_SENT, True),
                         "I couldn't confirm that plan.txt arrived. If you don't see it, ask me for it again.")

    def test_an_agent_is_not_asked_to_ask_again(self):
        for sender, want in (("@ann:x", UNSURE), ("@dot.agent:x", UNSURE.partition(" If you")[0])):
            self.assertEqual(gw._attachment_note("/a/plan.txt", gw._MAYBE_SENT, False, f"user_id: {sender}\n"), want)



if __name__ == "__main__":
    unittest.main(verbosity=2)
