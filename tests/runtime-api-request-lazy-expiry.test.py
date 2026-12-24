#!/usr/bin/env python3
"""Lazy-expiry reads return the durable winner of independent SQLite writers."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()
ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "runtime-api"
sys.path.insert(0, str(SOURCE))
from request_store import RequestStore, TERMINAL

WRITER = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from request_store import RequestStore
store = RequestStore(sys.argv[2])
try:
    rid, status = sys.argv[3:5]
    won = store.transition(rid, status, result={"winner": status, "value": [0, None]},
                           resolved_by="fixture-writer")
    if status == "approved":
        assert store.consume(rid)
    print(json.dumps({"pid": os.getpid(), "won": won, "record": store.get(rid)}))
finally:
    store.close()
"""


class LazyExpiryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="request-lazy-expiry-")
        self.addCleanup(temporary.cleanup)
        self.path = str(Path(temporary.name) / "requests.sqlite")
        self.store = RequestStore(self.path)
        self.addCleanup(self.store.close)

    def create(self, key, ttl=10):
        with mock.patch("request_store.time.time", return_value=1000.0):
            return self.store.create("capability", "fixture.action", "fixture-actor",
                                     {"key": key}, task_id="fixture-task",
                                     execution_id="fixture-execution", expires_in_s=ttl,
                                     idempotency_key=key, fingerprint="fingerprint-" + key)

    def reopened(self, rid):
        reader = RequestStore(self.path)
        try:
            return reader.get(rid)
        finally:
            reader.close()

    def test_successful_lazy_expiry_returns_saved_resolution_metadata(self):
        original = self.create("expire")
        with mock.patch("request_store.time.time", return_value=1011.0):
            first = self.store.get(original["requestId"])
        expected = dict(original, status="expired", resolvedAt=1011.0)
        self.assertEqual(first, expected)
        self.assertEqual(self.reopened(original["requestId"]), expected)
        self.assertEqual(self.store.by_idempotency_key("expire"),
                         dict(expected, fingerprint="fingerprint-expire"))
        self.assertFalse(self.store.transition(original["requestId"], "resolved",
                                                result={"late": True}))
        self.assertEqual(self.store.get(original["requestId"]), expected)

    def test_a_terminal_process_winner_is_returned_by_the_first_expiring_read(self):
        for status in sorted(TERMINAL):
            with self.subTest(status=status):
                original = self.create(status)
                neighbor = self.create(status + "-neighbor", ttl=None)
                committed = []
                transition = self.store.transition

                def compete(rid, new_status):
                    self.assertEqual((rid, new_status), (original["requestId"], "expired"))
                    child = subprocess.run(
                        [sys.executable, "-c", WRITER, str(SOURCE), self.path, rid, status],
                        env=isolated_child_env(), capture_output=True, text=True, timeout=10)
                    self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
                    result = json.loads(child.stdout)
                    self.assertNotEqual(result["pid"], os.getpid())
                    self.assertIs(result["won"], True)
                    committed.append(result["record"])
                    self.assertIs(transition(rid, new_status), False)
                    return False

                with mock.patch("request_store.time.time", return_value=1011.0), \
                        mock.patch.object(self.store, "transition", side_effect=compete) as attempt:
                    first = self.store.get(original["requestId"])
                attempt.assert_called_once_with(original["requestId"], "expired")
                expected, = committed
                self.assertEqual(first, expected)
                self.assertEqual(first["status"], status)
                self.assertEqual(first["result"], {"winner": status, "value": [0, None]})
                self.assertEqual(first["resolvedBy"], "fixture-writer")
                self.assertIsInstance(first["resolvedAt"], float)
                self.assertEqual(first["consumedAt"] is not None, status == "approved")
                self.assertEqual(self.reopened(original["requestId"]), expected)
                self.assertEqual(self.store.by_idempotency_key(status),
                                 dict(expected, fingerprint="fingerprint-" + status))
                self.assertEqual(self.store.get(neighbor["requestId"]), neighbor)

    def test_only_pending_requests_strictly_past_the_deadline_attempt_expiry(self):
        dated = self.create("dated")
        indefinite = self.create("indefinite", ttl=None)
        with mock.patch("request_store.time.time", return_value=1009.0), \
                mock.patch.object(self.store, "transition", wraps=self.store.transition) as attempt:
            self.assertEqual(self.store.get(dated["requestId"]), dated)
            self.assertIsNone(self.store.get("unknown-fixture"))
            attempt.assert_not_called()
        with mock.patch("request_store.time.time", return_value=1010.0):
            self.assertEqual(self.store.get(dated["requestId"]), dated)
        with mock.patch("request_store.time.time", return_value=1011.0), \
                mock.patch.object(self.store, "transition", wraps=self.store.transition) as attempt:
            self.assertEqual(self.store.get(indefinite["requestId"]), indefinite)
            attempt.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
