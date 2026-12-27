#!/usr/bin/env python3
"""Core terminal settlement across independent SQLite processes (stdlib only).

Run: python3 tests/runtime-api-request-settlement.test.py

SQL trace handshakes pause the real writer before UPDATE or COMMIT; a separate
writer either commits first or proves contention through lock rejection. These
handshakes rely on RequestStore's single shared SQLite connection.
Process death with the host running is covered,
not power loss, daemon recovery, lazy-expiry reply races or backend execution.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import importlib.util
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import sqlite3
import tempfile
import traceback
import unittest

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "request_store", REPO / "src" / "runtime-api" / "request_store.py")
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

TERMINALS = ("approved", "denied", "resolved", "completed", "declined", "failed",
             "cancelled", "expired")
WAIT_SECONDS = 15
JOIN_SECONDS = 5


def _command(connection, expected):
    if not connection.poll(WAIT_SECONDS):
        raise TimeoutError("parent did not send " + expected)
    actual = connection.recv()
    if actual != expected:
        raise AssertionError("expected %r, got %r" % (expected, actual))


def _settle(store, spec):
    return store.transition(spec["requestId"], spec["status"],
                            result={"decision": spec["status"], "values": [0, None, "fixture"]},
                            resolved_by="fixture-" + spec["status"])


def _boundary(connection, store, spec):
    connection.send({
        "event": "boundary", "phase": spec["phase"],
        "inTransaction": store._db.in_transaction,
        "record": store.get(spec["requestId"]),
    })
    _command(connection, "resume")


def _worker(connection, db_path, spec):
    store = None
    try:
        store = rs.RequestStore(db_path)
        connection.send({"event": "ready", "pid": os.getpid(),
                         "journalMode": store._db.execute("PRAGMA journal_mode").fetchone()[0]})
        _command(connection, "run")
        if spec.get("probe"):
            store._db.execute("PRAGMA busy_timeout = 0")
            try:
                _settle(store, spec)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                store._db.rollback()
                connection.send({"event": "locked"})
            else:
                raise AssertionError("rival did not encounter the held SQLite write lock")
            store._db.execute("PRAGMA busy_timeout = 5000")
            _command(connection, "retry")

        reached = False

        def trace(sql):
            nonlocal reached
            statement = sql.strip().upper()
            before_update = (spec["phase"] == "before_update"
                             and statement.startswith("UPDATE RUNTIME_REQUESTS SET "))
            before_commit = spec["phase"] == "before_commit" and statement == "COMMIT"
            if reached or not (before_update or before_commit):
                return
            reached = True
            try:
                if before_update:
                    # Reading here would open a snapshot inside the deferred transaction.
                    connection.send({"event": "before_update"})
                    _command(connection, "resume")
                else:
                    _boundary(connection, store, spec)
            except BaseException:
                # sqlite3 swallows trace exceptions; exit instead of silently committing.
                connection.send({"event": "error", "error": traceback.format_exc()})
                os._exit(71)

        if spec["phase"] in ("before_update", "before_commit"):
            store._db.set_trace_callback(trace)
        won = _settle(store, spec)
        store._db.set_trace_callback(None)
        if spec["phase"] in ("before_update", "before_commit") and not reached:
            raise AssertionError("writer never reached " + spec["phase"])
        if spec["phase"] == "after_commit":
            _boundary(connection, store, spec)
        connection.send({"event": "result", "won": won,
                         "record": store.get(spec["requestId"])})
    except BaseException:
        connection.send({"event": "error", "error": traceback.format_exc()})
        raise
    finally:
        if store is not None:
            store.close()
        connection.close()


class _Child:
    def __init__(self, db_path, spec):
        context = multiprocessing.get_context("spawn")
        self.connection, child_connection = context.Pipe()
        self.process = context.Process(target=_worker, args=(child_connection, db_path, spec))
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
                case.fail("worker exited before %s (exit=%r)" % (event, self.process.exitcode))
            case.assertEqual(message.get("event"), event, message)
            return message
        if self.process.sentinel in ready:
            self.process.join(JOIN_SECONDS)
            case.fail("worker exited before %s (exit=%r)" % (event, self.process.exitcode))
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


class RequestSettlementTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="runtime-request-settlement-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.children = ExitStack()
        self.addCleanup(self.children.close)

    @contextmanager
    def store(self, path=None):
        store = rs.RequestStore(path or self.db_path)
        try:
            yield store
        finally:
            store.close()

    def create(self, store, key):
        return store.create(
            "capability", "capability.execute", "fixture-actor",
            {"action": "fixture.action", "key": key}, task_id="fixture-task",
            execution_id="fixture-execution", expires_in_s=3600,
            idempotency_key=key, fingerprint="fingerprint-" + key)

    def prepare(self, key):
        self.children.close()
        self.db_path = str(self.root / key / "requests.sqlite")
        self.other_path = str(self.root / key / "other.sqlite")
        with self.store() as store:
            original = self.create(store, key)
            neighbor = self.create(store, key + "-neighbor")
        with self.store(self.other_path) as other:
            isolated = self.create(other, key)
        return original, neighbor, isolated

    def child(self, record, status, phase="none", probe=False):
        child = _Child(self.db_path, dict(requestId=record["requestId"], status=status,
                                         phase=phase, probe=probe))
        self.children.callback(child.close)
        ready = child.expect(self, "ready")
        self.assertEqual(ready["journalMode"], "wal")
        self.assertNotEqual(ready["pid"], os.getpid())
        return child

    def finish(self, child):
        result = child.expect(self, "result")
        child.process.join(JOIN_SECONDS)
        self.assertFalse(child.process.is_alive(), "worker did not exit after its result")
        self.assertEqual(child.process.exitcode, 0)
        return result

    def kill(self, child):
        self.assertTrue(child.process.is_alive(), "worker exited before the requested kill")
        child.process.kill()
        child.process.join(JOIN_SECONDS)
        self.assertFalse(child.process.is_alive(), "worker survived kill")
        self.assertNotEqual(child.process.exitcode, 0)

    def assert_terminal(self, record, original, status):
        self.assertIsInstance(record["resolvedAt"], float)
        self.assertGreaterEqual(record["resolvedAt"], original["createdAt"])
        self.assertEqual(record, dict(
            original, status=status, resolvedAt=record["resolvedAt"],
            resolvedBy="fixture-" + status,
            result={"decision": status, "values": [0, None, "fixture"]}))

    def assert_snapshots(self, expected, neighbor, isolated):
        with self.store() as store:
            self.assertEqual(store.get(expected["requestId"]), expected)
            key = expected["params"]["key"]
            self.assertEqual(store.by_idempotency_key(key),
                             dict(expected, fingerprint="fingerprint-" + key))
            self.assertEqual(store.get(neighbor["requestId"]), neighbor)
            pending = {r["requestId"] for r in store.pending()}
            wanted = {neighbor["requestId"]}
            if expected["status"] == "pending":
                wanted.add(expected["requestId"])
            self.assertEqual(pending, wanted)
        with self.store(self.other_path) as other:
            self.assertEqual(other.get(isolated["requestId"]), isolated)
            self.assertEqual(other.by_idempotency_key(key),
                             dict(isolated, fingerprint="fingerprint-" + key))

    def compete(self, original, status, rival_status):
        writer = self.child(original, status, "before_commit")
        rival = self.child(original, rival_status, probe=True)
        self.assertNotEqual(writer.process.pid, rival.process.pid)
        writer.send("run")
        boundary = writer.expect(self, "boundary")
        self.assertTrue(boundary["inTransaction"])
        self.assertEqual(boundary["phase"], "before_commit")
        self.assert_terminal(boundary["record"], original, status)
        rival.send("run")
        rival.expect(self, "locked")
        return writer, rival, boundary["record"]

    def test_each_terminal_winner_rejects_a_contending_decision(self):
        for index, status in enumerate(TERMINALS):
            with self.subTest(status=status):
                original, neighbor, isolated = self.prepare("contended-" + status)
                writer, rival, expected = self.compete(
                    original, status, TERMINALS[(index + 1) % len(TERMINALS)])
                self.assert_snapshots(original, neighbor, isolated)
                writer.send("resume")
                won = self.finish(writer)
                self.assertIs(won["won"], True)
                self.assertEqual(won["record"], expected)
                rival.send("retry")
                lost = self.finish(rival)
                self.assertIs(lost["won"], False)
                self.assertEqual(lost["record"], expected)
                self.assert_snapshots(expected, neighbor, isolated)

    def test_inflight_decision_cannot_overwrite_a_committed_winner(self):
        for index, status in enumerate(TERMINALS):
            with self.subTest(status=status):
                original, neighbor, isolated = self.prepare("inflight-" + status)
                rival = self.child(original, TERMINALS[(index + 1) % len(TERMINALS)],
                                   "before_update")
                writer = self.child(original, status)
                self.assertNotEqual(writer.process.pid, rival.process.pid)
                rival.send("run")
                rival.expect(self, "before_update")
                self.assert_snapshots(original, neighbor, isolated)
                writer.send("run")
                won = self.finish(writer)
                self.assertIs(won["won"], True)
                expected = won["record"]
                self.assert_terminal(expected, original, status)
                self.assert_snapshots(expected, neighbor, isolated)
                rival.send("resume")
                lost = self.finish(rival)
                self.assertIs(lost["won"], False)
                self.assertEqual(lost["record"], expected)
                self.assert_snapshots(expected, neighbor, isolated)

    def test_killed_uncommitted_decision_rolls_back_and_rival_can_settle(self):
        for status in ("completed", "cancelled", "expired"):
            with self.subTest(status=status):
                original, neighbor, isolated = self.prepare("rollback-" + status)
                writer, rival, _ = self.compete(original, status, "failed")
                self.assert_snapshots(original, neighbor, isolated)
                self.kill(writer)
                self.assert_snapshots(original, neighbor, isolated)
                rival.send("retry")
                won = self.finish(rival)
                self.assertIs(won["won"], True)
                self.assert_terminal(won["record"], original, "failed")
                self.assert_snapshots(won["record"], neighbor, isolated)

    def test_killed_committed_writer_replays_without_changing_terminal_tuple(self):
        for status in ("completed", "cancelled", "expired"):
            with self.subTest(status=status):
                original, neighbor, isolated = self.prepare("committed-" + status)
                writer = self.child(original, status, "after_commit")
                writer.send("run")
                boundary = writer.expect(self, "boundary")
                self.assertFalse(boundary["inTransaction"])
                self.assertEqual(boundary["phase"], "after_commit")
                expected = boundary["record"]
                self.assert_terminal(expected, original, status)
                self.assert_snapshots(expected, neighbor, isolated)
                self.kill(writer)
                for alternative in TERMINALS:
                    with self.store() as reopened:
                        self.assertIs(reopened.transition(
                            original["requestId"], alternative, result={"late": True},
                            resolved_by="late-fixture"), False)
                        self.assertFalse(reopened.transition("unknown-fixture", alternative))
                    self.assert_snapshots(expected, neighbor, isolated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
