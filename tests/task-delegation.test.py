#!/usr/bin/env python3
"""src/task_delegation.py: the background-delegation marker's writer and reader.

Run: python3 tests/task-delegation.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import task_delegation as m  # noqa: E402

TID = "task-cron-deal-sweep-1792841385408"


class Marker(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = Path(self.td.name)
        self.task = self.task_file(TID)

    def task_file(self, tid, ago=3600.0):
        t = self.ws / "tasks" / f"{tid}.txt"
        t.parent.mkdir(exist_ok=True)
        t.write_text(f"id: {tid}\ntask: x\n")
        os.utime(t, (time.time() - ago,) * 2)
        return t

    def tearDown(self):
        self.td.cleanup()

    def test_mark_then_live_and_no_temp_left(self):
        p = m.mark(self.ws, TID, 600)
        self.assertTrue(m.is_delegated(self.ws, TID))
        d = json.loads(p.read_text())
        self.assertEqual((d["task_id"], d["task_file"], d["ttl_s"]), (TID, f"tasks/{TID}.txt", 600.0))
        self.assertEqual([x.name for x in p.parent.iterdir()], [p.name])

    def test_expired_is_not_delegated(self):
        m.mark(self.ws, TID, 60, now=time.time() - 61)
        self.assertFalse(m.is_delegated(self.ws, TID))

    def test_expiry_boundary_age_equal_to_ttl_is_expired(self):
        at = time.time() - 120
        m.mark(self.ws, TID, 60, now=at)
        self.assertTrue(m.is_delegated(self.ws, TID, now=at + 59.999))
        self.assertFalse(m.is_delegated(self.ws, TID, now=at + 60))

    def test_a_wake_turn_rewritten_after_the_marker_is_not_delegated(self):
        m.mark(self.ws, TID, 1800)
        self.assertTrue(m.is_delegated(self.ws, TID))
        later = time.time() + 1
        os.utime(self.task, (later, later))
        self.assertFalse(m.is_delegated(self.ws, TID))
        self.assertIsNone(m.holder(self.ws, TID))

    def test_the_task_file_given_is_the_one_compared(self):
        m.mark(self.ws, TID, 1800)
        other = self.ws / "inbox" / f"{TID}.txt"
        other.parent.mkdir()
        other.write_text("x")
        os.utime(other, (time.time() + 1,) * 2)
        self.assertTrue(m.is_delegated(self.ws, TID))
        self.assertFalse(m.is_delegated(self.ws, TID, task_file=other))

    def test_no_task_file_is_not_delegated(self):
        m.mark(self.ws, TID, 1800)
        self.task.unlink()
        self.assertFalse(m.is_delegated(self.ws, TID))

    def test_huge_integers_fail_closed_without_overflow(self):
        p = m.marker_path(self.ws, TID)
        p.parent.mkdir(parents=True)
        now = time.time()
        for at, ttl in ((now, 10 ** 400), (10 ** 400, 600)):
            p.write_text(json.dumps({"task_id": TID, "delegated_at": at, "ttl_s": ttl}))
            self.assertFalse(m.is_delegated(self.ws, TID))
        with self.assertRaises(ValueError):
            m.mark(self.ws, TID, 10 ** 400)
        self.assertEqual(self._main("mark", TID, "--ttl", "1" + "0" * 400)[0], 2)

    def test_future_dated_is_not_delegated(self):
        m.mark(self.ws, TID, 600, now=time.time() + 3600)
        self.assertFalse(m.is_delegated(self.ws, TID))

    def test_absent_is_not_delegated(self):
        self.assertFalse(m.is_delegated(self.ws, TID))

    def test_malformed_markers_are_not_delegated(self):
        p = m.marker_path(self.ws, TID)
        p.parent.mkdir(parents=True)
        now = time.time()
        for body in ("not json", "[]", "{}",
                     json.dumps({"task_id": "other", "delegated_at": now, "ttl_s": 600}),
                     json.dumps({"task_id": TID, "delegated_at": "now", "ttl_s": 600}),
                     json.dumps({"task_id": TID, "delegated_at": now, "ttl_s": True}),
                     json.dumps({"task_id": TID, "delegated_at": now, "ttl_s": 10 ** 9}),
                     '{"task_id": "%s", "delegated_at": NaN, "ttl_s": 600}' % TID,
                     json.dumps({"task_id": TID, "delegated_at": now, "ttl_s": 600, "pad": "x" * 5000})):
            p.write_text(body)
            self.assertFalse(m.is_delegated(self.ws, TID), body[:80])

    def test_bounds_are_refused_before_any_write(self):
        for ttl in (0, -1, m.MAX_TTL_S + 1, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                m.mark(self.ws, TID, ttl)
        for bad in ("../x", "a/b", "..", ""):
            with self.assertRaises(ValueError):
                m.mark(self.ws, bad, 60)
        self.assertFalse((self.ws / m.SUBDIR).exists())

    def test_holder_worker_then_background_then_none(self):
        self.assertIsNone(m.holder(self.ws, TID, worker_holder=lambda ws, t: None))
        m.mark(self.ws, TID, 600)
        self.assertEqual(m.holder(self.ws, TID), m.BACKGROUND_HOLDER)
        self.assertEqual(m.holder(self.ws, TID, worker_holder=lambda ws, t: "w1"), "w1")
        self.assertIsNone(m.holder(self.ws, TID, include_background=False))

    def test_holder_propagates_an_unreadable_worker_store(self):
        def unreadable(ws, t):
            raise PermissionError("deliveries/")
        with self.assertRaises(PermissionError):
            m.holder(self.ws, TID, worker_holder=unreadable)

    def test_acquire_never_overwrites_a_live_marker_and_release_takes_back_only_its_own(self):
        ws = self.task_file("task-x") and self.ws
        token = m.acquire(ws, "task-x", 60)
        self.assertIsNotNone(token)
        at = json.loads(m.marker_path(ws, "task-x").read_text())["delegated_at"]
        self.assertIsNone(m.acquire(ws, "task-x", 60), "a live marker is someone's hold")
        replacement = m.mark(ws, "task-x", 60, now=at + 1)
        current = json.loads(replacement.read_text())["lease_token"]
        self.assertFalse(m.release(ws, "task-x", token))
        self.assertTrue(m.is_delegated(ws, "task-x", now=at + 2))
        self.assertTrue(m.release(ws, "task-x", current))
        self.assertFalse(m.release(ws, "task-x", current), "nothing left to release")
        m.marker_path(ws, "task-x").write_text("not json")
        self.assertFalse(m.release(ws, "task-x", token))

    def test_reacquiring_at_the_same_time_gives_a_different_release_token(self):
        at = time.time()
        old = m.acquire(self.ws, TID, 60, now=at)
        self.assertTrue(m.release(self.ws, TID, old))
        current = m.acquire(self.ws, TID, 60, now=at)
        before = m.marker_path(self.ws, TID).read_bytes()
        self.assertNotEqual(old, current)
        self.assertFalse(m.release(self.ws, TID, old))
        self.assertEqual(m.marker_path(self.ws, TID).read_bytes(), before)
        self.assertTrue(m.is_delegated(self.ws, TID, now=at + 1))
        self.assertTrue(m.release(self.ws, TID, current))

    def test_mark_at_the_same_time_replaces_ownership_without_changing_expiry(self):
        at = time.time()
        old = m.acquire(self.ws, TID, 60, now=at)
        path = m.mark(self.ws, TID, 60, now=at)
        replacement = json.loads(path.read_text())
        self.assertNotEqual(replacement["lease_token"], old)
        self.assertEqual(replacement["delegated_at"], at)
        self.assertFalse(m.release(self.ws, TID, old))
        self.assertFalse(m.release(self.ws, TID, at))
        self.assertTrue(m.is_delegated(self.ws, TID, now=at + 59))
        self.assertFalse(m.is_delegated(self.ws, TID, now=at + 60))
        self.assertTrue(m.release(self.ws, TID, replacement["lease_token"]))

    def test_expiry_and_task_rewrite_takeover_fence_the_previous_holder(self):
        at = time.time()
        for takeover in ("expiry", "rewrite"):
            with self.subTest(takeover=takeover):
                m.clear(self.ws, TID)
                os.utime(self.task, (at - 1, at - 1))
                old = m.acquire(self.ws, TID, 1 if takeover == "expiry" else 60, now=at)
                if takeover == "rewrite":
                    os.utime(self.task, (at + 0.5, at + 0.5))
                current = m.acquire(self.ws, TID, 60, now=at + 1)
                self.assertIsNotNone(current)
                self.assertNotEqual(old, current)
                before = m.marker_path(self.ws, TID).read_bytes()
                self.assertFalse(m.release(self.ws, TID, old))
                self.assertEqual(m.marker_path(self.ws, TID).read_bytes(), before)
                self.assertTrue(m.release(self.ws, TID, current))

    def test_legacy_marker_keeps_its_holder_and_timestamp_release_contract(self):
        at = time.time()
        path = m.marker_path(self.ws, TID)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"task_id": TID, "delegated_at": at, "ttl_s": 60}))
        self.assertTrue(m.is_delegated(self.ws, TID, now=at + 1))
        self.assertEqual(m.holder(self.ws, TID, now=at + 1), m.BACKGROUND_HOLDER)
        self.assertIsNone(m.acquire(self.ws, TID, 60, now=at + 1))
        self.assertFalse(m.release(self.ws, TID, "0" * 32))
        self.assertFalse(m.release(self.ws, TID, at + 1))
        self.assertTrue(m.release(self.ws, TID, at))

    def test_legacy_timestamp_never_releases_a_new_or_malformed_token_marker(self):
        at = time.time()
        path = m.mark(self.ws, TID, 60, now=at)
        body = json.loads(path.read_text())
        valid = body["lease_token"]
        for token in (valid, None, "", "g" * 32, "A" * 32, "a" * 31, 1, True, [], {}):
            with self.subTest(stored_token=token):
                body["lease_token"] = token
                path.write_text(json.dumps(body))
                before = path.read_bytes()
                self.assertFalse(m.release(self.ws, TID, at))
                if token != valid:
                    self.assertFalse(m.release(self.ws, TID, token))
                self.assertEqual(path.read_bytes(), before)
        body["lease_token"] = valid
        path.write_text(json.dumps(body))
        for token in (None, "", "A" * 32, 1, True, [], {}):
            self.assertFalse(m.release(self.ws, TID, token))
        self.assertTrue(m.release(self.ws, TID, valid))

    def test_legacy_release_refuses_nonfinite_boolean_and_wrong_task_records(self):
        path = m.marker_path(self.ws, TID)
        path.parent.mkdir(parents=True)
        for at in (True, False, float("nan"), float("inf"), float("-inf"), 10 ** 400, "100", None):
            with self.subTest(timestamp=at):
                path.write_text(json.dumps({"task_id": TID, "delegated_at": at, "ttl_s": 60}))
                self.assertFalse(m.release(self.ws, TID, at))
                self.assertTrue(path.exists())
        for body in ([], {}, {"task_id": "task-other", "delegated_at": 100}):
            path.write_text(json.dumps(body))
            self.assertFalse(m.release(self.ws, TID, 100))

    def test_acquire_refuses_a_bad_ttl_and_release_without_a_store_is_false(self):
        with self.assertRaises(ValueError):
            m.acquire(self.ws, "task-x", 0)
        self.assertFalse((self.ws / "state" / "task-delegations").exists())
        self.assertFalse(m.release(self.ws, "task-x", 1.0))
        self.assertFalse(m.clear(self.ws, "task-x"))
        self.assertFalse((self.ws / "state").exists(), "releasing nothing creates no store")

    def test_without_flock_the_writers_still_work(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("task_delegation_noflock", REPO / "src" / "task_delegation.py")
        bare = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            spec.loader.exec_module(bare)
        self.assertIs(bare.lock_fd, m.lock_fd)
        self.task_file("task-x")
        token = bare.acquire(self.ws, "task-x", 60)
        self.assertIsNone(bare.acquire(self.ws, "task-x", 60))
        self.assertTrue(bare.release(self.ws, "task-x", token))

    def test_windows_renewal_waits_for_a_reader_under_the_store_lock(self):
        import file_lock

        lease = m.acquire(self.ws, TID, 60)
        marker = m.marker_path(self.ws, TID)
        replace = os.replace

        def publish(source, target):
            if os.name != "nt" and not reader.closed:
                raise PermissionError
            replace(source, target)

        def wait(seconds):
            self.assertEqual(seconds, 0.02)
            with marker.parent.with_suffix(".lock").open("r+b") as probe:
                self.assertFalse(file_lock.try_lock_fd(probe))
            self.assertEqual(json.load(reader)["lease_token"], lease)
            reader.close()

        with marker.open("rb") as reader, mock.patch.object(m, "_MARKER_RETRIES", 3, create=True), \
                mock.patch.object(os, "replace", publish), mock.patch.object(m.time, "sleep", wait):
            m.mark(self.ws, TID, 120)
            self.assertTrue(reader.closed)
        self.assertFalse(m.release(self.ws, TID, lease))
        self.assertEqual(json.loads(marker.read_text())["ttl_s"], 120)

    def test_windows_release_waits_briefly_for_a_reader(self):
        lease = m.acquire(self.ws, TID, 60)
        marker = m.marker_path(self.ws, TID)
        with mock.patch.object(m, "_MARKER_RETRIES", 3), mock.patch.object(m.time, "sleep") as sleep:
            with mock.patch.object(Path, "unlink", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    m.release(self.ws, TID, lease)
            self.assertEqual(sleep.call_count, 3)
            self.assertTrue(marker.exists())
            unlink = Path.unlink
            busy = [True, False]

            def release_reader(path):
                if busy.pop(0):
                    raise PermissionError
                unlink(path)

            with mock.patch.object(Path, "unlink", release_reader):
                self.assertTrue(m.release(self.ws, TID, lease))
            self.assertFalse(marker.exists())

    def test_two_acquirers_racing_on_one_task_get_one_token(self):
        # A pauses right after its "is anyone holding it" check; B must not get past its own check meanwhile.
        import threading
        from unittest import mock
        self.task_file("task-x")
        real, in_check, go, b_checked = m.is_delegated, threading.Event(), threading.Event(), threading.Event()

        def check(*a, **kw):
            seen = real(*a, **kw)
            if threading.current_thread().name == "A":
                in_check.set()
                go.wait(5)
            else:
                b_checked.set()
            return seen
        tokens = {}
        run = lambda name: tokens.__setitem__(name, m.acquire(self.ws, "task-x", 60))
        with mock.patch.object(m, "is_delegated", side_effect=check):
            a = threading.Thread(target=run, args=("A",), name="A")
            a.start()
            self.assertTrue(in_check.wait(5))
            b = threading.Thread(target=run, args=("B",), name="B")
            b.start()
            b_checked.wait(0.5)         # set at once without the lock; with it, B waits for A
            go.set()
            a.join(5)
            b.join(5)
        self.assertEqual(sorted(k for k, v in tokens.items() if v is not None), ["A"])

    def test_a_mark_landing_while_release_compares_is_never_deleted(self):
        import threading
        from unittest import mock
        self.task_file("task-x")
        token = m.acquire(self.ws, "task-x", 60)
        at = json.loads(m.marker_path(self.ws, "task-x").read_text())["delegated_at"]
        real, done, newer = m._read_marker, threading.Event(), at + 1

        def read(path):
            seen = real(path)
            t = threading.Thread(target=lambda: (m.mark(self.ws, "task-x", 60, now=newer), done.set()))
            t.start()
            done.wait(0.5)              # lands at once without the lock; with it, after release
            return seen
        with mock.patch.object(m, "_read_marker", side_effect=read):
            self.assertTrue(m.release(self.ws, "task-x", token))
        self.assertTrue(done.wait(5))
        self.assertTrue(m.marker_path(self.ws, "task-x").exists(), "the newer holder's mark was deleted")
        self.assertEqual(json.loads(m.marker_path(self.ws, "task-x").read_text())["delegated_at"], newer)

    def test_clear_removes_it(self):
        m.mark(self.ws, TID, 600)
        self.assertTrue(m.clear(self.ws, TID))
        self.assertFalse(m.is_delegated(self.ws, TID))
        self.assertFalse(m.clear(self.ws, TID))

    def test_long_expired_markers_are_pruned_on_write(self):
        old = m.mark(self.ws, "task-old-1", 60)
        t = time.time() - m.MAX_TTL_S - 86400 - 10
        os.utime(old, (t, t))
        m.mark(self.ws, TID, 60)
        self.assertFalse(old.exists())

    def _main(self, *a):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = m.main([*a, "--workspace", str(self.ws)])
        return rc, err.getvalue()

    def test_cli_rcs(self):
        task_file = f"/fixture/tasks/{TID}.txt"
        self.assertEqual(self._main("check", task_file)[0], 1)
        self.assertEqual(self._main("mark", task_file, "--ttl", "1800")[0], 0)
        self.assertEqual(self._main("check", TID)[0], 0)
        self.assertEqual(self._main("mark", TID, "--ttl", "0")[0], 2)
        self.assertEqual(self._main("bogus")[0], 2)
        self.assertEqual(self._main("clear", TID)[0], 0)
        self.assertEqual(self._main("check", TID)[0], 1)

    def test_cli_check_compares_the_given_task_file(self):
        self.assertEqual(self._main("mark", TID)[0], 0)
        self.assertEqual(self._main("check", TID, "--task-file", str(self.task))[0], 0)
        os.utime(self.task, (time.time() + 1,) * 2)
        self.assertEqual(self._main("check", TID, "--task-file", str(self.task))[0], 1)

    def test_cli_resolves_the_workspace_when_not_given(self):
        with mock.patch("workspace_default.resolve_workspace", return_value=self.ws):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(m.main(["mark", TID]), 0)
        self.assertTrue(m.is_delegated(self.ws, TID))

    def _holder(self, *a):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(["holder", TID, *a, "--workspace", str(self.ws)])
        return rc, out.getvalue().strip(), err.getvalue()

    def test_cli_holder_none_background_worker(self):
        deliveries = self.ws / "deliveries"
        self.assertEqual(self._holder()[:2], (1, ""))
        self.assertEqual(self._holder("--deliveries", str(deliveries))[:2], (1, ""))
        m.mark(self.ws, TID, 60)
        self.assertEqual(self._holder("--task-file", str(self.task))[:2], (0, m.BACKGROUND_HOLDER))
        (deliveries / "w1").mkdir(parents=True)
        (deliveries / "w1" / f"{TID}.accepted").write_text("")
        self.assertEqual(self._holder("--deliveries", str(deliveries))[:2], (0, m.WORKER_HOLDER))
        m.clear(self.ws, TID)
        self.assertEqual(self._holder("--deliveries", str(deliveries))[:2], (0, m.WORKER_HOLDER))
        # Without --deliveries no worker lookup is injected: the sentinel is not consulted.
        self.assertEqual(self._holder()[:2], (1, ""))

    def test_cli_holder_marker_follows_the_given_task_file(self):
        m.mark(self.ws, TID, 60)
        os.utime(self.task, (time.time() + 1,) * 2)
        self.assertEqual(self._holder("--task-file", str(self.task))[0], 1)

    def test_cli_holder_unreadable_worker_store_is_rc_3(self):
        deliveries = self.ws / "deliveries"
        deliveries.write_text("a file where the dir goes")
        rc, out, err = self._holder("--deliveries", str(deliveries))
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("treat the task as held", err)

    def test_cli_holder_without_the_dispatcher_has_no_worker(self):
        deliveries = self.ws / "deliveries"
        (deliveries / "w1").mkdir(parents=True)
        (deliveries / "w1" / f"{TID}.txt").write_text("")
        with mock.patch.dict(sys.modules, {"delivery.task_dispatch": None}):
            self.assertEqual(self._holder("--deliveries", str(deliveries))[:2], (1, ""))

    def test_cli_holder_calls_the_shared_predicate(self):
        with mock.patch.object(m, "holder", return_value="w9") as h:
            self.assertEqual(self._holder("--task-file", str(self.task))[:2], (0, "w9"))
        h.assert_called_once()
        self.assertEqual(h.call_args.kwargs["task_file"], str(self.task))

    def test_cli_help_exits_0(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.main(["--help"]), 0)

    def test_unwritable_store_fails_with_rc_1(self):
        (self.ws / "state").mkdir()
        (self.ws / "state" / "task-delegations").write_text("a file where the dir goes")
        rc, err = self._main("mark", TID)
        self.assertEqual(rc, 1, err)
        self.assertIn("keeps blocking", err)

    def test_a_failed_replace_leaves_no_temp_and_no_marker(self):
        with mock.patch.object(m.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                m.mark(self.ws, TID, 60)
        self.assertEqual(list((self.ws / m.SUBDIR).iterdir()), [])
        self.assertFalse(m.is_delegated(self.ws, TID))

    def test_a_failed_temp_cleanup_still_raises_the_write_error(self):
        with mock.patch.object(m.os, "replace", side_effect=OSError("disk full")), \
                mock.patch.object(m.os, "unlink", side_effect=OSError("gone")):
            with self.assertRaisesRegex(OSError, "disk full"):
                m.mark(self.ws, TID, 60)

    def test_a_marker_that_cannot_be_pruned_does_not_fail_the_write(self):
        old = m.mark(self.ws, "task-old-1", 60)
        t = time.time() - m.MAX_TTL_S - 86400 - 10
        os.utime(old, (t, t))
        with mock.patch.object(Path, "unlink", side_effect=OSError("busy")):
            m.mark(self.ws, TID, 60)
        self.assertTrue(m.is_delegated(self.ws, TID))


class WorkspaceResolversAgree(unittest.TestCase):
    """`mark` without --workspace and the Stop hook (scripts/sutando-config.sh) must name one workspace."""

    def _env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("SUTANDO_WORKSPACE", "SUTANDO_TEST_MODE", "SUTANDO_DEFAULT_WORKSPACE")}
        env.update(extra)
        return env

    def _shell_ws(self, env) -> Path:
        out = subprocess.run(["bash", str(REPO / "scripts" / "sutando-config.sh"), "workspace"],
                             env=env, capture_output=True, text=True, check=True).stdout.strip()
        return Path(out).resolve()

    def _python_ws(self, env) -> Path:
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from workspace_default import resolve_workspace;"
                " print(resolve_workspace(migrate=False))")
        out = subprocess.run([sys.executable, "-c", code, str(REPO / "src")], env=env,
                             capture_output=True, text=True, check=True).stdout.strip()
        return Path(out).resolve()

    def test_default_resolution_agrees(self):
        env = self._env()
        self.assertEqual(self._python_ws(env), self._shell_ws(env))

    def test_an_override_agrees_and_mark_lands_where_the_hook_reads(self):
        with tempfile.TemporaryDirectory() as td:
            cases = {"test-mode": self._env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=f"{td}/a")}
            for label, env in cases.items():
                with self.subTest(label):
                    hook_ws = self._shell_ws(env)
                    self.assertTrue(str(hook_ws).startswith(str(Path(td).resolve())), hook_ws)
                    self.assertEqual(self._python_ws(env), hook_ws)
                    subprocess.run([sys.executable, str(REPO / "src" / "task_delegation.py"), "mark", TID],
                                   env=env, capture_output=True, check=True)
                    self.assertTrue((hook_ws / m.SUBDIR / f"{TID}.json").is_file())



class BeforeATaskGoesOutAgain(unittest.TestCase):
    setUp, tearDown, task_file = Marker.setUp, Marker.tearDown, Marker.task_file

    """agent_may_be_at_work, and what `task_disposition.py --held` says to the session that asks."""

    def asked(self, **k):
        return m.agent_may_be_at_work(self.ws, TID, **k)

    def says(self, *flags):
        # This process stands for the session: the script's parent.
        return subprocess.run([sys.executable, str(REPO / "src" / "task_disposition.py"), *flags, "--workspace", str(self.ws), "--", TID],
                              capture_output=True, text=True, timeout=60).stdout.strip()

    def test_a_live_agent_holds_it_an_expired_marker_and_none_do_not(self):
        self.assertFalse(self.asked())
        m.mark(self.ws, TID, 600)
        self.assertTrue(self.asked())
        self.assertFalse(self.asked(now=time.time() + 601), "an agent that ended without a result: the marker runs out")

    def test_an_agent_of_a_session_that_died_holds_nothing(self):
        path = m.mark(self.ws, TID, 600)
        self.assertTrue(self.asked(since=time.time() - 60))
        os.utime(path, (time.time() - 120,) * 2)
        self.assertFalse(self.asked(since=time.time() - 60))

    def test_a_marker_that_cannot_be_read_holds_for_half_an_hour_and_not_for_ever(self):
        path = m.mark(self.ws, TID, 600)
        for text in ("{", "[]", "{}", json.dumps({"task_id": TID, "delegated_at": "x", "ttl_s": 5})):
            with self.subTest(text):
                path.write_text(text)
                self.assertTrue(self.asked())
                self.assertFalse(self.asked(now=time.time() + m.DEFAULT_TTL_S + 1))

    def test_a_store_that_cannot_be_looked_into_is_an_error_not_a_no(self):
        with mock.patch.object(Path, "stat", side_effect=PermissionError("no")), self.assertRaises(PermissionError):
            self.asked()

    def test_held_goes_by_when_the_sessions_process_began(self):
        import task_disposition as td
        path = m.mark(self.ws, TID, 600)
        self.assertTrue(td.held(self.ws, TID, os.getpid()))
        os.utime(path, (1_000_000_000,) * 2)
        self.assertFalse(td.held(self.ws, TID, os.getpid()), "from before the process began: a dead agent's")
        with mock.patch.object(td.holder_lock, "start_time", return_value=None):
            self.assertTrue(td.held(self.ws, TID, os.getpid()), "a process that can't be looked up: rather wait")

    def test_the_word_for_the_session_that_asks(self):
        self.assertEqual(self.says("--held"), "pending")
        path = m.mark(self.ws, TID, 600)
        self.assertEqual((self.says("--held"), self.says()), ("held", "pending"), "only for one who asks")
        os.utime(path, (1_000_000_000,) * 2)
        self.assertEqual(self.says("--held"), "pending", "from before this session's process began")
        m.mark(self.ws, TID, 600)
        (self.ws / "results").mkdir(exist_ok=True)
        (self.ws / "results" / f"{TID}.txt").write_text("done")
        self.assertEqual(self.says("--held"), "answered")


if __name__ == "__main__":
    unittest.main()
