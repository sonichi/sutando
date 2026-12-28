#!/usr/bin/env python3
"""Core delegation leases across independent processes and writer death.

Run: python3 tests/task-delegation-process.test.py -v

Publication hooks only schedule production operations around os.replace. This
evaluates process death on a running host, not power loss or backend delivery.
"""
from __future__ import annotations

import json
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import sys
import tempfile
import traceback
import unittest

from _helpers.hermetic_env import isolate_os_environ

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import task_delegation as delegation  # noqa: E402

TASK_ID = "task-delegation-process-1"
WAIT_SECONDS = 15
JOIN_SECONDS = 5


def _command(connection, expected):
    if not connection.poll(WAIT_SECONDS):
        raise TimeoutError("parent did not send " + expected)
    actual = connection.recv()
    if actual != expected:
        raise AssertionError("expected %r, got %r" % (expected, actual))


def _worker(connection, workspace, spec):
    try:
        isolate_os_environ(home=Path(workspace) / "home")
        connection.send({"event": "ready", "pid": os.getpid()})
        _command(connection, "run")
        real_replace = delegation.os.replace

        def replace(source, target):
            phase = spec.get("phase")
            if phase == "before_replace":
                connection.send({"event": "boundary", "phase": phase,
                                 "temporary": Path(source).name})
                _command(connection, "resume")
            real_replace(source, target)
            if phase == "after_replace":
                connection.send({"event": "boundary", "phase": phase})
                _command(connection, "resume")

        if spec.get("phase"):
            delegation.os.replace = replace
        if spec.get("probe_lock"):
            import file_lock

            def lock(fd):
                blocked = not file_lock.try_lock_fd(fd)
                if not blocked:
                    file_lock.unlock_fd(fd)
                connection.send({"event": "lock_probe", "blocked": blocked})
                _command(connection, "lock")
                file_lock.lock_fd(fd)

            delegation.lock_fd = lock
        operation = spec["operation"]
        if operation == "mark":
            delegation.mark(workspace, TASK_ID, spec["ttl"], now=spec["now"])
            value = None
        elif operation == "acquire":
            value = delegation.acquire(workspace, TASK_ID, spec["ttl"], now=spec["now"])
        elif operation == "release":
            value = delegation.release(workspace, TASK_ID, spec["token"])
        else:
            raise AssertionError("unknown operation: " + operation)
        connection.send({"event": "result", "value": value})
    except BaseException:
        connection.send({"event": "error", "error": traceback.format_exc()})
        raise
    finally:
        connection.close()


class _Child:
    def __init__(self, workspace, spec):
        context = multiprocessing.get_context("spawn")
        self.connection, child_connection = context.Pipe()
        self.process = context.Process(
            target=_worker, args=(child_connection, str(workspace), spec))
        self.started = False
        try:
            self.process.start()
            self.started = True
        except BaseException:
            self.connection.close()
            raise
        finally:
            child_connection.close()

    def expect(self, case, event):
        ready = wait([self.connection, self.process.sentinel], WAIT_SECONDS)
        if self.connection in ready:
            try:
                message = self.connection.recv()
            except EOFError:
                self.process.join(JOIN_SECONDS)
                case.fail("worker exited before %s (exit=%r)" % (
                    event, self.process.exitcode))
            case.assertEqual(message.get("event"), event, message)
            return message
        if self.process.sentinel in ready:
            self.process.join(JOIN_SECONDS)
            case.fail("worker exited before %s (exit=%r)" % (
                event, self.process.exitcode))
        case.fail("worker did not reach %s within %s seconds" % (event, WAIT_SECONDS))

    def send(self, command):
        self.connection.send(command)

    def close(self):
        try:
            if self.started:
                if self.process.is_alive():
                    self.process.kill()
                self.process.join(JOIN_SECONDS)
                if self.process.is_alive():
                    raise AssertionError("owned worker survived kill and bounded join")
                self.process.close()
        finally:
            self.connection.close()


class DelegationProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="delegation-process-")
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        home = self.workspace / "home"
        home.mkdir()
        isolate_os_environ(home=home)
        task = self.workspace / "tasks" / (TASK_ID + ".txt")
        task.parent.mkdir()
        task.write_text("id: " + TASK_ID + "\ntask: synthetic lease evaluation\n")
        os.utime(task, (90, 90))
        self.marker = delegation.marker_path(self.workspace, TASK_ID)

    def child(self, **spec):
        child = _Child(self.workspace, spec)
        self.addCleanup(child.close)
        ready = child.expect(self, "ready")
        self.assertNotEqual(ready["pid"], os.getpid())
        child.send("run")
        return child

    def finish(self, child):
        result = child.expect(self, "result")
        child.process.join(JOIN_SECONDS)
        self.assertFalse(child.process.is_alive(), "worker did not exit after its result")
        self.assertEqual(child.process.exitcode, 0)
        return result["value"]

    def kill(self, child):
        self.assertTrue(child.process.is_alive(), "worker exited before requested kill")
        child.process.kill()
        child.process.join(JOIN_SECONDS)
        self.assertFalse(child.process.is_alive(), "worker survived kill")
        self.assertIsNotNone(child.process.exitcode)
        self.assertNotEqual(child.process.exitcode, 0)

    def assert_lease(self, now, expires):
        self.assertTrue(delegation.is_delegated(self.workspace, TASK_ID, now=now))
        self.assertEqual(delegation.holder(self.workspace, TASK_ID, now=now),
                         delegation.BACKGROUND_HOLDER)
        self.assertFalse(delegation.is_delegated(self.workspace, TASK_ID, now=expires))
        self.assertIsNone(delegation.holder(self.workspace, TASK_ID, now=expires))

    def crash_at_publication(self, phase, existing):
        original = None
        if existing:
            delegation.mark(self.workspace, TASK_ID, 60, now=100)
            original = self.marker.read_bytes()
        writer = self.child(operation="mark", phase=phase, ttl=120, now=110)
        boundary = writer.expect(self, "boundary")
        self.assertEqual(boundary["phase"], phase)
        if phase == "before_replace":
            pending = self.marker.parent / boundary["temporary"]
            prepared = json.loads(pending.read_text())
            self.assertEqual(prepared["delegated_at"], 110)
            self.assertEqual(prepared["ttl_s"], 120)
            self.assertEqual(self.marker.read_bytes() if self.marker.exists() else None, original)
            if existing:
                self.assert_lease(111, 160)
            else:
                self.assertIsNone(delegation.holder(self.workspace, TASK_ID, now=111))
        else:
            committed = self.marker.read_bytes()
            self.assertEqual(json.loads(committed)["delegated_at"], 110)
            self.assert_lease(111, 230)

        contender = self.child(operation="release", token=100, probe_lock=True)
        self.assertTrue(contender.expect(self, "lock_probe")["blocked"],
                        "writer did not hold the store lock at the publication boundary")
        self.kill(contender)
        self.kill(writer)

        expected = original if phase == "before_replace" else committed
        self.assertEqual(self.marker.read_bytes() if self.marker.exists() else None, expected)
        if expected is None:
            self.assertFalse(delegation.is_delegated(self.workspace, TASK_ID, now=111))
            expiry = 111
        else:
            expiry = 160 if phase == "before_replace" else 230
            self.assert_lease(111, expiry)
            refused = self.child(operation="acquire", ttl=30, now=111)
            self.assertIsNone(self.finish(refused), "a new process stole a live lease")
            self.assertEqual(self.marker.read_bytes(), expected)

        successor = self.child(operation="acquire", ttl=30, now=expiry)
        token = self.finish(successor)
        self.assertIsInstance(token, str)
        self.assertEqual(json.loads(self.marker.read_text())["delegated_at"], expiry)
        self.assert_lease(expiry, expiry + 30)
        renewed = self.marker.read_bytes()
        old = json.loads(expected)["lease_token"] if expected is not None else 100
        stale = self.child(operation="release", token=old)
        self.assertFalse(self.finish(stale), "obsolete holder deleted its successor's lease")
        self.assertEqual(self.marker.read_bytes(), renewed)
        owner = self.child(operation="release", token=token)
        self.assertTrue(self.finish(owner))
        self.assertFalse(self.marker.exists())
        self.assertIsNone(delegation.holder(self.workspace, TASK_ID, now=expiry))

    def test_two_processes_acquiring_one_marker_have_one_winner(self):
        first = self.child(operation="acquire", phase="before_replace", ttl=60, now=100)
        first.expect(self, "boundary")
        second = self.child(operation="acquire", probe_lock=True, ttl=60, now=100)
        self.assertTrue(second.expect(self, "lock_probe")["blocked"])
        second.send("lock")
        first.send("resume")
        winner = self.finish(first)
        self.assertIsNotNone(winner)
        self.assertIsNone(self.finish(second))
        self.assertTrue(delegation.release(self.workspace, TASK_ID, winner))

    def test_kill_before_first_publication_leaves_task_available(self):
        self.crash_at_publication("before_replace", existing=False)

    def test_kill_before_replacement_preserves_original_lease(self):
        self.crash_at_publication("before_replace", existing=True)

    def test_kill_after_first_publication_preserves_committed_lease(self):
        self.crash_at_publication("after_replace", existing=False)

    def test_kill_after_replacement_preserves_committed_lease(self):
        self.crash_at_publication("after_replace", existing=True)

    def test_waiting_old_holder_cannot_release_replacement_after_writer_death(self):
        delegation.mark(self.workspace, TASK_ID, 60, now=100)
        old_token = json.loads(self.marker.read_text())["lease_token"]
        writer = self.child(operation="mark", phase="after_replace", ttl=120, now=100)
        writer.expect(self, "boundary")
        committed = self.marker.read_bytes()
        old_holder = self.child(operation="release", token=old_token, probe_lock=True)
        self.assertTrue(old_holder.expect(self, "lock_probe")["blocked"])
        old_holder.send("lock")
        self.kill(writer)
        self.assertFalse(self.finish(old_holder))
        self.assertEqual(self.marker.read_bytes(), committed)
        self.assert_lease(101, 220)

    def test_same_timestamp_reacquisition_rejects_a_previous_process_token(self):
        first = self.finish(self.child(operation="acquire", ttl=60, now=100))
        self.assertTrue(self.finish(self.child(operation="release", token=first)))
        current = self.finish(self.child(operation="acquire", ttl=60, now=100))
        self.assertNotEqual(first, current, "separate leases need separate release tokens")
        committed = self.marker.read_bytes()
        self.assertFalse(self.finish(self.child(operation="release", token=first)))
        self.assertEqual(self.marker.read_bytes(), committed)
        self.assert_lease(101, 160)
        self.assertTrue(self.finish(self.child(operation="release", token=current)))
        self.assertFalse(self.marker.exists())

    def test_legacy_process_token_cannot_release_a_new_same_timestamp_marker(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text(json.dumps({"task_id": TASK_ID, "delegated_at": 100, "ttl_s": 60}))
        self.assert_lease(101, 160)
        self.finish(self.child(operation="mark", ttl=60, now=100))
        committed = self.marker.read_bytes()
        self.assertFalse(self.finish(self.child(operation="release", token=100)))
        self.assertEqual(self.marker.read_bytes(), committed)
        self.assert_lease(101, 160)
        current = json.loads(committed)["lease_token"]
        self.assertTrue(self.finish(self.child(operation="release", token=current)))


if __name__ == "__main__":
    unittest.main()
