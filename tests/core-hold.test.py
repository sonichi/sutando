#!/usr/bin/env python3
"""Which session holds a task run: the core's record (src/core_hold.py) and how it trades places with a
worker's (state/attribution). Records come from their real producers: the watcher, the pool's router and
its delivery module.

Run: python3 tests/core-hold.test.py
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "tests"), str(REPO / "tests" / "fixtures"),
                str(REPO / "skills" / "worker-pool" / "scripts"), str(REPO / "src")]
from clean_watcher_env import clean_env  # noqa: E402
from _helpers.process_group import kill_group, popen_bound  # noqa: E402

import core_hold as ch  # noqa: E402
import pool_attribution as pa  # noqa: E402

import pool_delivery as pd  # noqa: E402
import pool_roster as pr  # noqa: E402

import pool_route_handler as prh  # noqa: E402
import pool_router as rt  # noqa: E402

A, B = "a" * 32, "b" * 32
SRC = "room:!abc:example.org"
DEADLINE_S = 60.0


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="core-hold-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = self.tmp / "ws"
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir(parents=True)

    def task(self, tid="task-1"):
        (self.ws / "tasks" / f"{tid}.txt").write_text(f"id: {tid}\naccess_tier: owner\ntask: hi\n")
        return tid

    def who(self, tid):
        hold = ch.holder(self.ws, tid)
        self.assertEqual(hold and hold.run_id, hold and tid)
        return hold and hold.session

    def route(self, tid, worker):
        roster = pr.compile_roster(self.ws, {A: {"state": "live"}, B: {"state": "live"}}, {SRC: worker})
        got = rt.route(self.ws, {"id": tid, "channel_id": SRC}, roster)
        self.assertEqual(got["delivered"], [worker])


class Record(Base):
    def test_absent_unreadable_and_malformed_records_are_unknown(self):
        tid = self.task()
        self.assertIsNone(ch.holder(self.ws, tid), "absence is not proof that the core holds it")
        ch.grant(self.ws, tid)
        self.assertEqual(self.who(tid), "core")
        path = ch.hold_path(self.ws, tid)
        path.unlink()
        path.mkdir()
        self.assertIsNone(ch.holder(self.ws, tid), "not a regular file")
        path.rmdir()
        for text in ("someone " + "0" * 32, "core", "core ", "core nonce", "", A + " " + "0" * 32):
            path.write_text(text)
            self.assertIsNone(ch.holder(self.ws, tid), text)
        for bad in ("", "../x", "a/b", ".hidden"):
            self.assertIsNone(ch.holder(self.ws, bad))
            with self.assertRaises(ValueError):
                ch.grant(self.ws, bad)

    def test_a_core_record_beside_a_worker_record_is_unknown(self):
        tid = self.task()
        pa.record(self.ws, tid, A)
        self.assertEqual(self.who(tid), A)
        ch.grant(self.ws, tid)
        self.assertTrue(ch.hold_path(self.ws, tid).exists() and pa.attribution_path(self.ws, tid).exists())
        self.assertIsNone(ch.holder(self.ws, tid), "neither side is inferred")

    def test_a_record_of_an_earlier_run_is_not_one_of_a_later_run(self):
        first, second = self.task("task-1"), "task-1~~2"
        ch.grant(self.ws, first)
        self.assertIsNone(ch.holder(self.ws, second))
        (self.ws / "tasks" / "task-1.txt").unlink()
        self.task(second)
        ch.grant(self.ws, second)
        self.assertEqual((self.who(first), self.who(second)), (None, "core"))

    def test_a_finished_tasks_record_goes_at_the_next_grant_and_a_claimed_ones_stays(self):
        for t in ("task-done", "task-claimed", "task-live"):
            ch.grant(self.ws, self.task(t))
        (self.ws / "tasks" / "task-done.txt").unlink()
        (self.ws / "tasks" / "task-claimed.txt").rename(self.ws / "tasks" / "task-claimed.claimed-core-1.txt")
        leftover = ch.hold_path(self.ws, "task-live").parent / ".task-x.1.tmp"
        leftover.write_text("core")
        os.utime(leftover, (1, 1))
        ch.grant(self.ws, self.task("task-next"))
        self.assertEqual(sorted(p.name for p in leftover.parent.iterdir()), ["task-claimed", "task-live", "task-next"])

    def test_every_grant_has_its_own_nonce_and_a_repeated_one_keeps_it(self):
        tid = self.task()
        core = (lambda: ch.grant(self.ws, tid), lambda: ch.withdraw(self.ws, tid))
        a, b = ((lambda w=w: pa.record(self.ws, tid, w), lambda w=w: pa.revoke(self.ws, tid, w)) for w in (A, B))
        for kind, (grant, revoke) in (("core", core), ("worker", a)):
            with self.subTest(kind=kind):
                self.assertTrue(grant())
                first = ch.holder(self.ws, tid)
                self.assertFalse(grant(), "it stands already")
                self.assertEqual(ch.holder(self.ws, tid), first, "a repeated grant is the same hold")
                revoke(), b[0]()
                other = ch.holder(self.ws, tid)
                b[1](), grant()
                again = ch.holder(self.ws, tid)
                self.assertEqual((first.session, first.run_id), (again.session, again.run_id))
                self.assertEqual(len({first.nonce, other.nonce, again.nonce}), 3, "held again is a new hold")
                revoke()
                self.assertFalse(ch.worker_nonce_path(self.ws, tid).exists(), "a nonce goes with its grant")

    def test_a_worker_record_without_a_readable_nonce_is_unknown(self):
        tid = self.task()
        self.route(tid, A)
        nonce = ch.worker_nonce_path(self.ws, tid)
        self.assertEqual(self.who(tid), A)
        nonce.write_text("half")
        self.assertIsNone(ch.holder(self.ws, tid))
        nonce.unlink()
        self.assertIsNone(ch.holder(self.ws, tid), "as for every record written before nonces")
        self.assertEqual(rt.deliver_one(self.ws, A, tid), "already")
        self.assertFalse(nonce.exists(), "a standing grant is never given one later")


class Failures(Base):
    def test_the_command_says_whether_it_recorded(self):
        tid, err = self.task(), io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ch.main(["grant", str(self.ws), tid]), 0)
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(ch.main(["grant", str(self.ws), "../x"]), 1)
            self.assertIn("core_hold: ../x: not recorded", err.getvalue())
            self.assertEqual(ch.main(["grant"]), 2)
        self.assertEqual(self.who(tid), "core")

    def test_what_cannot_be_removed_is_reported_or_left_and_never_raises(self):
        tid = self.task()
        for path in (ch.hold_path(self.ws, tid), ch.worker_nonce_path(self.ws, tid),
                     ch.hold_path(self.ws, "task-gone")):
            path.mkdir(parents=True)
        self.assertFalse(ch.withdraw(self.ws, tid))
        ch.drop_worker_nonce(self.ws, tid)
        self.assertTrue(ch.worker_nonce_path(self.ws, tid).is_dir())
        self.assertTrue(ch.grant(self.ws, self.task("task-2")), "an unremovable leftover stops no grant")
        with mock.patch.object(ch.Path, "unlink", side_effect=PermissionError("no")):
            self.assertTrue(ch.grant(self.ws, self.task("task-3")), "nor does its own temp file")
        self.assertEqual(self.who("task-3"), "core")

    def test_a_workspace_with_no_task_folder_forgets_nothing(self):
        ch.grant(self.ws, self.task())
        shutil.rmtree(self.ws / "tasks")
        self.assertTrue(ch.grant(self.ws, "task-2"))
        self.assertEqual(self.who("task-1"), "core")


class Transfers(Base):
    def test_giving_a_task_to_a_worker_removes_the_cores_record_first(self):
        tid = self.task()
        ch.grant(self.ws, tid)
        with mock.patch.object(pa.os, "link", side_effect=RuntimeError("killed between the two writes")):
            with self.assertRaises(RuntimeError):
                pa.record(self.ws, tid, A)
        self.assertIsNone(ch.holder(self.ws, tid), "a crash in between reads as nobody's")
        ch.grant(self.ws, tid)
        self.route(tid, A)
        self.assertFalse(ch.hold_path(self.ws, tid).exists())
        self.assertEqual(self.who(tid), A)

    def test_a_worker_with_its_own_folders_takes_it_from_the_core_too(self):
        tid = self.task()
        ch.grant(self.ws, tid)
        self.assertEqual(prh.attribute_only(self.ws, tid, A), 0)
        self.assertFalse(ch.hold_path(self.ws, tid).exists())
        self.assertEqual(self.who(tid), A)

    def test_a_core_record_that_cannot_be_removed_leaves_it_unknown_and_still_delivers(self):
        tid = self.task()
        ch.grant(self.ws, tid)
        with mock.patch.object(ch, "withdraw", return_value=False):
            self.route(tid, A)
        self.assertIsNotNone(pd.find(self.ws, A, tid))
        self.assertIsNone(ch.holder(self.ws, tid))

    def test_a_nonce_that_cannot_be_written_still_delivers_and_proves_nothing(self):
        tid = self.task()
        nonces = ch.worker_nonce_path(self.ws, tid).parent
        nonces.write_text("in the way")
        self.route(tid, A)
        self.assertIsNotNone(pd.find(self.ws, A, tid))
        self.assertEqual(pa.worker_for_task(self.ws, tid), A)
        self.assertIsNone(ch.holder(self.ws, tid))

    def test_a_failed_nonce_never_leaves_an_earlier_grants_in_place(self):
        tid = self.task()
        pa.record(self.ws, tid, A)
        with mock.patch.object(ch, "drop_worker_nonce"):
            pa.revoke(self.ws, tid, A)
        self.assertTrue(ch.worker_nonce_path(self.ws, tid).exists(), "a crash between the two removals")
        self.assertIsNone(ch.holder(self.ws, tid))
        with mock.patch.object(ch.secrets, "token_hex", side_effect=OSError("disk full")):
            pa.record(self.ws, tid, A)
        self.assertIsNone(ch.holder(self.ws, tid))

    def test_a_worker_that_gives_a_task_back_holds_nothing(self):
        tid = self.task()
        self.route(tid, A)
        pd.mark_done(self.ws, A, tid, published=False)
        with mock.patch.object(pd, "_withdraw_locked", side_effect=RuntimeError("killed mid-way")):
            with self.assertRaises(RuntimeError):
                pd.clear_pending(self.ws, A, tid)
        self.assertIsNone(ch.holder(self.ws, tid), "a crash in between reads as nobody's")
        pd.clear_pending(self.ws, A, tid)
        self.assertIsNone(pd.find(self.ws, A, tid))
        ch.grant(self.ws, tid)
        self.assertEqual(self.who(tid), "core")

    def test_a_late_give_back_never_erases_a_newer_workers_record(self):
        tid = self.task()
        self.route(tid, A)
        pd.clear_pending(self.ws, A, tid)
        self.route(tid, B)
        pd.clear_pending(self.ws, A, tid)
        self.assertEqual(self.who(tid), B)

    def test_a_finished_task_stays_its_workers(self):
        tid = self.task()
        self.route(tid, A)
        pd.mark_done(self.ws, A, tid, published=True)
        pd.clear_pending(self.ws, A, tid)
        self.assertEqual(self.who(tid), A)

    def test_a_finish_that_lands_while_the_give_back_waits_for_the_lock_stays_the_workers(self):
        tid = self.task()
        self.route(tid, A)
        real = pd.arbitration

        def finish_first(ws, recipient, **kw):
            pd.mark_done(self.ws, A, tid, published=True)
            return real(ws, recipient, **kw)
        with mock.patch.object(pd, "arbitration", finish_first):
            pd.clear_pending(self.ws, A, tid)
        self.assertEqual(self.who(tid), A)


class Watcher(Base):
    def setUp(self):
        super().setUp()
        (self.tmp / "bin").mkdir()
        shutil.copy(REPO / "tests" / "fixtures" / "fswatch-poll-stub.sh", self.tmp / "bin" / "fswatch")
        (self.tmp / "bin" / "fswatch").chmod(0o755)
        self.handler = self.tmp / "handler.sh"

    def announce(self, tid, handler=None, role="session", inbox=None, **env):
        """Run the real watcher until it announces `tid`, and return what it logged."""
        e = clean_env()
        e.update(PATH=f"{self.tmp / 'bin'}:{e['PATH']}", TMPDIR=str(self.tmp), SUTANDO_WORKSPACE_DIR=str(self.ws),
                 SUTANDO_RESULTS_DIR=str(self.ws / "results"), SUTANDO_CORE_SESSION="1")
        if handler is not None:
            self.handler.write_text(f"#!/bin/sh\n{handler}\n")
            self.handler.chmod(0o755)
            e["SUTANDO_TASK_EVENT_HANDLER"] = str(self.handler)
        e.update(env)
        inbox = str(inbox or self.ws / "tasks")
        log = self.tmp / "watcher.log"
        with open(log, "w") as fh:
            p = popen_bound(["bash", str(REPO / "src" / "watch-tasks-stream.sh"), inbox, "--role", role,
                             "--inbox", inbox], cwd=str(REPO), env=e, stdout=fh, stderr=subprocess.STDOUT)
        try:
            end = time.time() + DEADLINE_S
            while time.time() < end and p.poll() is None and "TASK_FILE:" not in log.read_text():
                time.sleep(0.05)
        finally:
            kill_group(p.pid, wait_s=10.0)
            p.wait(timeout=10)
        out = log.read_text()
        self.assertIn("TASK_FILE:", out)
        self.assertIn(f"{tid}.txt", out)
        return out

    def test_the_cores_watcher_records_what_it_announces(self):
        for case, handler in (("no handler", None), ("declined", "exit 3"), ("probe failed", "exit 9"),
                              ("handler run failed", 'case "$*" in *--probe*) exit 0;; esac; exit 1')):
            with self.subTest(case=case):
                tid = self.task("task-" + case.replace(" ", "-"))
                self.announce(tid, handler)
                self.assertEqual(self.who(tid), "core")
                (self.ws / "tasks" / f"{tid}.txt").unlink()

    def test_no_other_watcher_speaks_for_the_core(self):
        tid = self.task()
        self.announce(tid, role="standby")
        self.assertFalse(ch.hold_path(self.ws, tid).exists(), "a standby")
        self.announce(tid, SUTANDO_CORE_SESSION="")
        self.assertFalse(ch.hold_path(self.ws, tid).exists(), "a session that is not the live core's")
        self.route(tid, A)
        self.announce(tid, inbox=self.ws / "deliveries" / A, SUTANDO_INSTANCE_ID=A, SUTANDO_INBOX_RESOLVER=str(
            REPO / "skills" / "worker-pool" / "scripts" / "resolve_inbox_entry.py"))
        self.assertFalse(ch.hold_path(self.ws, tid).exists(), "a worker's own")
        self.assertEqual(self.who(tid), A)

    def test_a_restarted_watcher_announces_again_without_a_new_grant(self):
        tid = self.task()
        self.announce(tid)
        first = ch.holder(self.ws, tid)
        self.assertEqual(first.session, "core")
        self.announce(tid)
        self.assertEqual(ch.holder(self.ws, tid), first)

    def test_a_task_a_worker_gave_back_becomes_the_cores_when_it_is_announced(self):
        tid = self.task()
        self.route(tid, A)
        pd.clear_pending(self.ws, A, tid)
        self.announce(tid)
        self.assertEqual(self.who(tid), "core")

    def test_a_record_that_cannot_be_written_never_stops_the_announcement(self):
        tid = self.task()
        (self.ws / "state" / "core-holds").write_text("in the way")
        out = self.announce(tid)
        self.assertIn(f"core_hold: {tid}: not recorded", out)
        self.assertIsNone(ch.holder(self.ws, tid))


if __name__ == "__main__":
    unittest.main()
