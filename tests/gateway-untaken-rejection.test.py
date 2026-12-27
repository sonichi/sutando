#!/usr/bin/env python3
"""A message the bridge keeps failing to store is rejected, in the serve that reached the limit, so its sender hears
of it. One that was stored, or may have been, never is.

Run: python3 tests/gateway-untaken-rejection.test.py
"""
from __future__ import annotations

import errno
import io
import json
import os
import shutil
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
gw, _READS = isolate_then_import()

TID = "task-STUCK1"
FULL = OSError(errno.ENOSPC, "No space left on device")
REAL_STAGE, REAL_CLOCK = gw._stage_text, time.monotonic


class Rejection(unittest.TestCase):
    def setUp(self):
        for folder in (gw.TASKS_DIR, gw.RESULTS_DIR, gw._STATE):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
        self.ahead, self.sent, self.fault, self.answer = 0.0, [], None, None
        self.logs: list = []
        self.inflight: set = set()
        for patch in (mock.patch.object(gw.time, "monotonic", lambda: REAL_CLOCK() + self.ahead),
                      mock.patch.object(gw, "_req", self.req), mock.patch.object(gw, "_log", self.logs.append),
                      mock.patch.object(gw, "_stage_text", self.stage)):
            patch.start()
            self.addCleanup(patch.stop)
        self.restart()

    def restart(self):
        """What a new process starts with: nothing in memory."""
        gw._FAILED_TAKES.update(file=None, tries={})
        gw._TAKE_FAULTS["acks_unread"] = False
        gw._INFLIGHT_DEGRADED = gw._TAKE_FAULTS["no_tasks_dir"] = False
        with mock.patch.object(gw, "_take_locks", return_value=True), mock.patch.object(gw, "ONCE_BUDGET_S", 1), \
                mock.patch.object(gw, "_ownership_problem", return_value=""), \
                mock.patch.object(gw, "_record_hook_pass"), mock.patch.object(gw, "_serve_once", return_value=0):
            gw.main()

    def stage(self, path, text):
        if self.fault and path.name.startswith("task-"):
            raise self.fault
        return REAL_STAGE(path, text)

    def req(self, method, path, body=None, **kw):
        self.sent.append((path, body, kw))
        if self.answer and path == "/v1/results":
            raise self.answer
        return {"ok": True}

    def serve(self, *tasks, after=0.0, took=0.0):
        self.ahead += after
        tasks = tasks or ({"id": TID, "task": "hello"},)
        answered, dropped, fates = gw.time.monotonic() - took, [], {t["id"]: None for t in tasks}
        gw._take_served_round(list(tasks), self.inflight, [], fates, dropped, answered)
        gw._retry_dropped_acks(dropped, answered, fates)
        gw._reject_failed_takes(list(tasks), self.inflight, answered)

    def rejections(self):
        return [body for path, body, _ in self.sent if path == "/v1/results"]

    def failing(self, times, fault=FULL, gap=50.0, **kw):       # four tries in 150 s
        self.fault = fault
        for _ in range(times):
            self.serve(after=gap, **kw)

    def queued(self, tid=TID):
        return (gw.TASKS_DIR / f"{tid}.txt").exists()

    def test_a_fault_that_stays_is_rejected_in_the_fourth_try(self):
        self.failing(3)
        self.assertEqual(self.rejections(), [])
        self.serve(after=50)
        self.assertEqual(self.rejections(), [{"id": TID, "status": "rejected", "error_code": "agent_storage_full"}])
        self.assertFalse(self.queued())
        self.assertFalse(any("/ack" in path for path, *_ in self.sent))
        left = self.sent[-1][2]["deadline"] - gw.time.monotonic()
        self.assertLessEqual(left, gw.REJECT_SEND_S)

    def test_a_fault_that_ends_is_taken_once(self):
        self.failing(2)
        self.fault = None
        self.serve(after=300)
        self.assertTrue(self.queued())
        self.assertEqual(self.rejections(), [])
        self.assertEqual(json.loads(gw.FAILED_TAKES_FILE.read_text()), {})

    def test_a_try_past_the_limit_is_taken_when_it_works(self):
        self.answer = TimeoutError()
        self.failing(5)
        sent = len(self.rejections())
        self.fault = self.answer = None
        self.serve(after=300)
        self.assertTrue(self.queued())
        self.assertEqual(len(self.rejections()), sent)

    def test_four_tries_within_two_minutes_are_not_enough(self):
        self.failing(6, gap=20)
        self.assertEqual(self.rejections(), [])
        self.serve(after=21)
        self.assertEqual(len(self.rejections()), 1)

    def test_three_tries_are_not_enough_however_long_they_take(self):
        self.failing(3, gap=400)
        self.assertEqual(self.rejections(), [])

    def test_a_rejection_that_was_not_sent_waits_for_the_next_serve(self):
        self.answer = urllib.error.URLError("down")
        self.failing(4)
        self.assertEqual(len(self.rejections()), 1)
        self.serve({"id": "task-OTHER1", "task": "hi"}, after=30)
        gw._retry_dropped_acks([], gw.time.monotonic(), {})
        self.assertEqual(len(self.rejections()), 1)
        self.assertEqual(list(gw.RESULTS_DIR.iterdir()), [])
        self.answer = None
        self.serve(after=60)
        self.assertEqual(len(self.rejections()), 2)

    def test_a_try_that_took_too_long_is_not_answered(self):
        self.failing(3)
        self.serve(after=50, took=gw.REJECT_WITHIN_S + 1)
        self.assertEqual(self.rejections(), [])
        self.serve(after=50)
        self.assertEqual(len(self.rejections()), 1)

    def test_a_restart_in_the_middle_keeps_the_count(self):
        self.failing(2)
        self.restart()
        self.failing(2)
        self.assertEqual(len(self.rejections()), 1)

    def test_a_clock_that_went_back_is_a_new_first_try(self):
        self.failing(3)
        self.restart()
        self.serve(after=-500)
        self.assertEqual(self.rejections(), [])
        self.assertEqual(gw._failed_takes()[TID][2], 1)

    def test_an_old_entry_is_dropped(self):
        self.failing(3)
        self.fault = None
        self.serve({"id": "task-OTHER1", "task": "hi"}, after=gw.FAILED_TAKES_KEEP_S + 1)
        self.assertEqual(json.loads(gw.FAILED_TAKES_FILE.read_text()), {})

    def test_a_count_that_cannot_be_saved_goes_on_in_memory(self):
        def refuse(path, text):
            raise FULL
        with mock.patch.object(gw, "_stage_text", refuse):
            self.failing(4)
        self.assertFalse(gw.FAILED_TAKES_FILE.exists())
        self.assertEqual(len(self.rejections()), 1)

    def test_a_damaged_count_starts_again(self):
        for text in ("not json", "[]", *(json.dumps({TID: row}) for row in (
                ["x", 1, 9], [float("-inf"), 1, 9], [1, float("nan"), 9], [1, 10**400, 9], [1, 2, float("inf")],
                [2, 1, 9], [1, 2, 0], [1, 2, 3.5], [1, 2]))):
            gw.FAILED_TAKES_FILE.write_text(text)
            self.restart()
            self.assertEqual(gw._failed_takes(), {})
            self.serve({"id": "task-OTHER1", "task": "hi"})
            self.assertTrue(self.queued("task-OTHER1"))

    def test_a_message_stored_in_folders_that_vanished_is_never_rejected(self):
        """Stored, its ack lost; then the workspace folders are gone, and nothing can be stored."""
        real = type(gw.TASKS_DIR).mkdir

        def ejected(path, *a, **kw):
            if path == gw.TASKS_DIR:
                raise PermissionError(13, "denied")
            return real(path, *a, **kw)

        def unacked(method, path, body=None, **kw):
            if path.endswith("/ack"):
                raise urllib.error.URLError("down")
            return self.req(method, path, body, **kw)

        def cancel():
            self.assertIsNone(gw._queue_cancel_instruction("task-OTHER1", "stopped"))
        forms = {"cannot be made again": (ejected, lambda: None, lambda: None),
                 "made again by the next try": (real, lambda: None, lambda: None),
                 "made again for a cancel": (real, lambda: None, cancel),
                 "made again by another service": (real, lambda: None, lambda: gw.TASKS_DIR.mkdir()),
                 "gone after the start": (real, self.restart, lambda: None),
                 "gone after the start, and nothing makes it": (real, self.restart, lambda: early.start())}
        early = mock.patch.object(gw, "_write_task", side_effect=FULL)
        self.addCleanup(early.stop)
        for name, (mkdir, before, after) in forms.items():
            with self.subTest(name), mock.patch.object(gw, "_req", unacked):
                self.setUp()
                self.serve()
                self.assertTrue(self.queued())
                self.inflight.clear()
                before()
                for folder in (gw.TASKS_DIR, gw.RESULTS_DIR, gw._STATE):
                    shutil.rmtree(folder)
                gw._STATE.mkdir()
                if before != self.restart:
                    self.restart()
                self.fault = FULL
                with mock.patch.object(type(gw.TASKS_DIR), "mkdir", mkdir):
                    after()
                    self.failing(6)
                self.assertEqual(self.rejections(), [])
                self.fault = None
                shutil.rmtree(gw.TASKS_DIR, ignore_errors=True)

    def test_a_stored_message_is_never_told_to_try_again(self):
        """Its ack is lost and it is served again while nothing can be written, wherever its file has gone since."""
        month = gw.ARCHIVE_RESULTS_DIR / "2026-12"
        real = os.scandir

        def no_acks(method, path, body=None, **kw):
            self.sent.append((path, body, kw))
            if path.endswith("/ack"):
                raise urllib.error.URLError("down")
            return {"ok": True}

        def closed(path="."):
            if str(path) == str(month):
                raise PermissionError(13, "denied")
            return real(path)

        def move(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(gw.TASKS_DIR / f"{TID}.txt", target)
        after = {
            "still queued": lambda: None,
            "being worked on": lambda: move(gw.TASKS_DIR / f"{TID}.claimed-core"),
            "answered and archived": lambda: move(month / f"{TID}.txt"),
            "moved to a dated folder by the clean-up": lambda: move(gw.RESULTS_DIR / "archive-2026-12-20" / f"{TID}.txt"),
            "archived where it cannot be read": lambda: (move(month / "other.txt"), gw.PENDING_ACK_FILE.unlink()),
            "only its owed ack is left": lambda: move(gw._STATE / "elsewhere.txt"),
            "and that cannot be read": lambda: (move(gw._STATE / "elsewhere.txt"),
                                                gw.PENDING_ACK_FILE.write_text("{")),
        }
        for name, then in after.items():
            with self.subTest(name):
                self.setUp()
                with mock.patch.object(gw, "_req", no_acks):
                    self.serve()
                    self.assertTrue(self.queued())
                    self.assertIn(TID, gw._load_pending_acks())
                    then()
                    self.inflight.clear()
                    self.restart()
                    with mock.patch.object(gw, "_write_task", side_effect=FULL), \
                            mock.patch.object(gw.os, "scandir", closed if name.startswith("archived") else real):
                        for _ in range(6):
                            self.serve(after=60)
                self.assertEqual(self.rejections(), [])

    def test_the_same_message_twice_in_one_answer_counts_once(self):
        twice = [{"id": TID, "task": "see [File attached: x]", "channel_id": c} for c in ("a", "b")]
        self.fault = FULL
        with mock.patch.object(gw, "_needs_media", return_value=True):
            for n in range(1, 4):
                self.serve(*twice, after=60)
                self.assertEqual(gw._failed_takes()[TID][2], n)
            self.serve(*twice, after=60)
        self.assertEqual(len(self.rejections()), 1)

    def test_one_copy_that_is_taken_outweighs_one_that_failed(self):
        self.failing(3)
        for order in ((FULL, None), (None, FULL)):
            results = iter(order)

            def write(_task):
                fault = next(results)
                if fault:
                    raise fault
                return TID, True
            with self.subTest(order), mock.patch.object(gw, "_write_task", write):
                gw._FAILED_TAKES["tries"][TID] = [gw.time.monotonic() - 200, gw.time.monotonic() - 1, 3]
                self.serve(*[{"id": TID, "task": "x"}] * 2, after=50)
                self.assertEqual((self.rejections(), gw._failed_takes()), ([], {}))
                self.inflight.clear()

    def test_a_copy_of_another_kind_outweighs_one_that_failed(self):
        self.failing(3)
        for other in ({"ack_first": True}, {"execution_generation": 2}):
            with self.subTest(other):
                gw._FAILED_TAKES["tries"][TID] = [gw.time.monotonic() - 200, gw.time.monotonic() - 1, 3]
                self.serve({"id": TID, "task": "x"}, {"id": TID, "task": "x", **other}, after=50)
                self.assertEqual((self.rejections(), gw._failed_takes()), ([], {}))

    def test_an_unreadable_ack_list_a_sibling_writes_over_still_counts(self):
        self.failing(3)
        gw.PENDING_ACK_FILE.write_text("{")
        with mock.patch.object(gw, "_stage_text", lambda p, t: self.stage(p, t) if TID in p.name else REAL_STAGE(p, t)):
            self.serve({"id": "task-OTHER1", "task": "hi"}, {"id": TID, "task": "x"}, after=50)
        self.assertTrue(self.queued("task-OTHER1"))
        self.assertEqual(self.rejections(), [])

    def test_two_minutes_run_between_the_failures_not_the_acks(self):
        self.failing(3, gap=39)
        real = self.req

        def slow(method, path, body=None, **kw):
            self.ahead += 4.0 if path.endswith("/ack") else 0.0
            return real(method, path, body, **kw)
        with mock.patch.object(gw, "_req", slow), \
                mock.patch.object(gw, "_stage_text", lambda p, t: self.stage(p, t) if TID in p.name else REAL_STAGE(p, t)):
            self.serve({"id": TID, "task": "x"}, {"id": "task-OTHER1", "task": "hi"}, after=39)
        self.assertEqual(self.rejections(), [])

    def hook_pass(self, storing_takes=0.0):
        """One whole pass of a host's hook, a process of its own: only what is on disk is there in the next."""
        self.restart()
        real = self.req

        def req(method, path, body=None, **kw):
            return {"tasks": [{"id": TID, "task": "hello"}]} if method == "GET" else real(method, path, body, **kw)

        def write(_task):
            self.ahead += storing_takes
            raise FULL
        with mock.patch.object(gw, "_req", req), mock.patch.object(gw, "_write_task", write), \
                mock.patch.object(gw, "_outbound_once", lambda *a: None), \
                mock.patch.object(gw, "_pass_heartbeat", lambda *a: None), \
                mock.patch.object(gw, "_pass_routing", lambda *a: None):
            self.assertEqual(gw._serve_once(20.0), 0)
        self.ahead += 50

    def test_a_hook_pass_counts_the_wait_from_its_own_poll(self):
        for _ in range(3):
            self.hook_pass()
        self.hook_pass(storing_takes=gw.REJECT_WITHIN_S + 1)
        self.assertEqual(self.rejections(), [])
        self.hook_pass()
        self.assertEqual(len(self.rejections()), 1)

    def test_hook_passes_that_cannot_keep_the_count_never_reject(self):
        with mock.patch.object(gw, "_durable_write", return_value=False):
            for _ in range(6):
                self.hook_pass()
        self.assertEqual(self.rejections(), [])

    def test_every_ack_goes_before_a_rejection(self):
        """A media task, one put off and an ack whose first try was cut, beside a stuck message."""
        self.failing(3)
        self.fault = None               # only the stuck message fails from here
        real, cut, put_off = self.req, ["task-QUICK1"], ["task-LATER1"]
        write = gw._write_task

        def one_cut(method, path, body=None, **kw):
            real(method, path, body, **kw)
            if cut and cut[0] in path:
                cut.pop()
                raise gw.http.client.RemoteDisconnected("cut")
            return {"ok": True}

        def writes(task):
            if task["id"] in put_off:
                put_off.clear()
                raise gw._IntakeDeferred()
            if task["id"] == TID:
                raise FULL
            return write(task)
        self.sent.clear()
        with mock.patch.object(gw, "_req", one_cut), mock.patch.object(gw, "_write_task", writes), \
                mock.patch.object(gw, "_needs_media", lambda t: t["id"] == "task-MEDIA1"), \
                mock.patch.object(gw, "ACK_DROP_RETRY_S", 0.0):
            self.serve(*({"id": i, "task": "x"} for i in (TID, "task-LATER1", "task-QUICK1", "task-MEDIA1")), after=50)
        paths = [path for path, *_ in self.sent]
        self.assertEqual(paths.count("/v1/results"), 1)
        self.assertEqual(paths[-1], "/v1/results")
        self.assertEqual(paths.count("/v1/tasks/task-QUICK1/ack"), 2)
        self.assertEqual({p.split("/")[3] for p in paths[:-1]}, {"task-LATER1", "task-QUICK1", "task-MEDIA1"})

    def test_an_ack_that_fails_after_storing_never_rejects(self):
        real = self.req

        def no_acks(method, path, body=None, **kw):
            real(method, path, body, **kw)
            if path.endswith("/ack"):
                raise urllib.error.URLError("down")
            return {"ok": True}
        with mock.patch.object(gw, "_req", no_acks):
            for _ in range(6):
                self.serve(after=60)
        self.assertTrue(self.queued())
        self.assertEqual(self.rejections(), [])

    def test_a_message_that_is_or_may_be_stored_is_never_rejected(self):
        archive = gw.TASKS_DIR / "archive"
        cases = {
            "queued": lambda: (gw.TASKS_DIR / f"{TID}.claimed-core").write_text("x"),
            "archived": lambda: (archive.mkdir(), (archive / f"{TID}.txt").write_text("x")),
            "answered": lambda: (gw.RESULTS_DIR / f"{TID}.txt").write_text("x"),
            "in flight": lambda: self.inflight.add(TID),
            "in flight, unreadable": lambda: (gw.INFLIGHT_FILE.write_text("not json"), gw._load_inflight()),
            "ack owed": lambda: gw.PENDING_ACK_FILE.write_text(json.dumps({TID: True})),
            "ack owed, unreadable": lambda: gw.PENDING_ACK_FILE.write_text("not json"),
            "ack owed, not a map": lambda: gw.PENDING_ACK_FILE.write_text("[]"),
            "voice asks unreadable": lambda: gw.ACK_FIRST_MANIFEST_FILE.write_text("not json"),
        }
        for name, store in cases.items():
            with self.subTest(name):
                self.setUp()
                self.failing(3)
                store()
                with mock.patch.object(gw, "_write_task", side_effect=FULL):
                    self.serve(after=50)
                self.assertEqual(self.rejections(), [])
        month = gw.ARCHIVE_RESULTS_DIR / "2026-12"
        real = os.scandir
        for closed in (gw.TASKS_DIR, month):
            with self.subTest(closed.name):
                self.setUp()
                month.mkdir(parents=True)

                def scandir(path="."):
                    if str(path) == str(closed):
                        raise PermissionError(13, "denied")
                    return real(path)
                with mock.patch.object(gw.os, "scandir", scandir):
                    self.failing(4)
                self.assertEqual(self.rejections(), [])
                self.assertTrue(any("cannot be read" in line for line in self.logs))

    def test_what_is_not_a_failed_try(self):
        self.fault = FULL
        for task in ({"id": "../evil", "task": "x"}, {"id": TID, "task": "x", "wake": {"blocker_episode_id": "e"}},
                     {"id": TID, "task": "x", "execution_generation": 2}):
            for _ in range(5):
                self.serve(task, after=60)
        denied = urllib.error.HTTPError("https://gw", 401, "no", {}, io.BytesIO())
        with mock.patch.object(gw, "_write_task", side_effect=denied):
            for _ in range(5):
                with self.assertRaises(urllib.error.HTTPError):
                    self.serve(after=60)
        for _ in range(5):              # decided by a rule, before storing
            with mock.patch.object(gw, "_settled_by_watcher", return_value=True):
                self.serve(after=60)
        self.assertEqual((self.rejections(), gw._failed_takes()), ([], {}))

    def test_a_message_put_off_counts_once_and_only_when_it_fails(self):
        calls = []

        def write(_task):
            calls.append(1)
            if len(calls) % 2:
                raise gw._IntakeDeferred()
            raise FULL
        with mock.patch.object(gw, "_write_task", write):
            self.failing(3)
            self.assertEqual(gw._failed_takes()[TID][2], 3)
            self.serve(after=50)
        self.assertEqual(len(self.rejections()), 1)

    def test_one_stuck_message_leaves_the_others_alone(self):
        self.failing(3)
        with mock.patch.object(gw, "_stage_text", lambda p, t: self.stage(p, t) if TID in p.name else REAL_STAGE(p, t)):
            self.serve({"id": TID, "task": "x"}, {"id": "task-OTHER1", "task": "hi"}, after=50)
        self.assertTrue(self.queued("task-OTHER1"))
        self.assertEqual([path for path, *_ in self.sent if "/v1/" in path][-2:],
                         ["/v1/tasks/task-OTHER1/ack", "/v1/results"])

    def test_the_code_names_the_kind_and_nothing_else(self):
        secret = "/home/someone/secret"
        for exc, code in ((FULL, "agent_storage_full"), (PermissionError(13, "no", secret), "agent_access_denied"),
                          (OSError(errno.EIO, "bad", secret), "agent_storage_error"),
                          (UnicodeEncodeError("ascii", secret, 0, 1, "no"), "agent_text_error"),
                          (urllib.error.URLError(secret), "agent_intake_error"),
                          (ValueError(secret), "agent_intake_error")):
            self.assertEqual(gw._take_fault_kind(exc), code)

    def test_with_the_attempt_ledger(self):
        attempts = gw.task_attempts.TaskAttempts(gw._STATE, turn_context=False, log=self.logs.append)
        attempts.take_ownership()
        with mock.patch.object(gw, "_ATTEMPTS", attempts), mock.patch.object(gw, "LIFECYCLE_V2", True):
            self.failing(4)
            self.assertEqual(len(self.rejections()), 1, self.logs)
            self.assertFalse(gw._maybe_stored_here(TID, set()))
            run = attempts.entry(TID)["run"]
            with attempts.transition(TID) as t:
                self.assertTrue(t.mark_published(run))
            self.assertTrue(gw._maybe_stored_here(TID, set()))
            self.sent.clear()
            for n in range(6):              # served again under new leases, whose copies cannot be saved either
                self.serve({"id": TID, "task": "hello", "lease_id": f"L{n}"}, after=60)
            self.assertEqual(self.rejections(), [])
            (gw._STATE / "relay-task-ledger.json").write_text("not json")
            self.assertTrue(gw._maybe_stored_here(TID, set()))

    def test_with_the_attempt_ledger_and_a_new_lease_each_time(self):
        """A full disk refuses the ledger too. Once a serve is saved there, its ack decides and nothing is rejected."""
        attempts = gw.task_attempts.TaskAttempts(gw._STATE, turn_context=False, log=self.logs.append)
        attempts.take_ownership()

        def serves(tid, count):
            for n in range(count):
                self.serve({"id": tid, "task": "hello", "lease_id": f"L{n}"}, after=50)
        self.fault = FULL
        with mock.patch.object(gw, "_ATTEMPTS", attempts), mock.patch.object(gw, "LIFECYCLE_V2", True):
            with mock.patch.object(attempts, "_write", side_effect=FULL):
                serves(TID, 4)
            self.assertEqual([r["error_code"] for r in self.rejections()], ["agent_storage_error"])
            self.sent.clear()
            serves("task-HELD1", 6)
            self.assertEqual(self.rejections(), [])
            self.assertTrue(any(path.endswith("/ack") for path, *_ in self.sent))


class OverTheWire(unittest.TestCase):
    """The real request against a real server: in time, and cut off when the server hangs."""
    def test_sent_in_time_or_dropped(self):
        got, hang = [], threading.Event()

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                if len(got) > 1:
                    hang.wait(10)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(hang.set)
        now = REAL_CLOCK()
        with mock.patch.object(gw, "URL", f"http://127.0.0.1:{server.server_address[1]}"), \
                mock.patch.object(gw, "REJECT_SEND_S", 1.0), \
                mock.patch.object(gw, "_write_task", side_effect=FULL):
            for expected in (1, 2):
                gw._FAILED_TAKES.update(file=gw.FAILED_TAKES_FILE, tries={"task-WIRE1": [now - 130, now - 1, 3]})
                began = REAL_CLOCK()
                served = [{"id": "task-WIRE1", "task": "x"}]
                gw._take_served_round(served, set(), [], {"task-WIRE1": None}, [], began)
                gw._reject_failed_takes(served, set(), began)
                self.assertLess(REAL_CLOCK() - began, 4)
                self.assertEqual(len(got), expected)
        self.assertEqual(got[0], ("/v1/results", {"id": "task-WIRE1", "status": "rejected",
                                                  "error_code": "agent_storage_full"}))


if __name__ == "__main__":
    unittest.main(verbosity=1)
