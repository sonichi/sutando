#!/usr/bin/env python3
"""A saved control result the broker cannot place (409 result_room_unknown) is set aside once; a 503
that lasts a day ends. Any other refusal keeps its retry.

Run: python3 tests/control-result-room-unknown.test.py
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ(SPARROW_HA_OWNER="@owner:example.org")

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import workspace_default  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="rgb-control-room-"))
with mock.patch.object(workspace_default, "resolve_workspace", return_value=TMP / "boot"):
    _spec = importlib.util.spec_from_file_location("rgb_control_room", REPO / "src" / "remote-gateway-bridge.py")
    rgb = importlib.util.module_from_spec(_spec)
    sys.modules["rgb_control_room"] = rgb
    _spec.loader.exec_module(rgb)

DAY = 86400.0


def refusal(status, body):
    return urllib.error.HTTPError("http://gw/v1/results", status, "x", {}, io.BytesIO(json.dumps(body).encode()))


class ControlResultRefusals(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="ws-", dir=TMP))
        self.logs, self.posts = [], []
        self.answer = None
        for name, value in (("_WITHHELD_CONTROL_DIR", self.ws / "control"), ("_log", self.logs.append),
                            ("_req", self.req)):
            patcher = mock.patch.object(rgb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        rgb._queue_review_control_result({"id": "task-C1"}, body="the owner's words, to be posted")
        self.path = rgb._control_result_path("task-C1")
        self.assertTrue(self.path.is_file())

    def req(self, method, path, payload=None, timeout=20):
        self.posts.append(payload)
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"ok": True}

    def age(self, seconds):
        old = self.path.stat().st_mtime - seconds
        os.utime(self.path, (old, old))

    def test_a_409_naming_no_room_sets_the_record_aside_once(self):
        self.answer = refusal(409, {"error": "no room is known", "error_code": "result_room_unknown"})
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertFalse(self.path.exists())
        self.assertEqual(len([line for line in self.logs if "task-C1" in line]), 1, self.logs)
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(rgb._post_control_result(self.path), "nothing left to post")
        self.assertEqual(len(self.posts), 1)

    def test_another_409_is_kept_for_the_next_poll(self):
        self.answer = refusal(409, {"error": "conflict", "error_code": "worker_mismatch"})
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertTrue(self.path.exists())

    def test_a_503_is_kept_until_it_has_lasted_a_day(self):
        self.answer = refusal(503, {"error": "result storage unavailable"})
        self.age(DAY - 60)
        self.assertFalse(rgb._post_control_result(self.path))
        self.assertTrue(self.path.exists())
        self.age(120)
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertFalse(self.path.exists())
        self.assertEqual(len([line for line in self.logs if "task-C1" in line and "a day" in line]), 1, self.logs)


if __name__ == "__main__":
    unittest.main(verbosity=1)
