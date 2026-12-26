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
                            ("_req", self.req), ("UNDELIVERABLE_RESULTS_DIR", self.ws / "undelivered")):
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

    def undelivered(self):
        folder = rgb.UNDELIVERABLE_RESULTS_DIR
        return sorted(folder.glob("control-*.json")) if folder.is_dir() else []

    def test_a_409_naming_no_room_holds_the_record_for_a_second_serve(self):
        self.answer = refusal(409, {"error": "no room is known", "error_code": "result_room_unknown"})
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertEqual(len([line for line in self.logs if "task-C1" in line]), 1, self.logs)
        record = json.loads(self.path.read_text())
        self.assertIn("the owner's words", record["body"])
        self.assertTrue(record["held_at"] > 0)
        self.assertEqual(self.undelivered(), [])
        rgb._retry_review_control_results()
        self.assertEqual(len(self.posts), 1, "the periodic round does not post it again")
        self.answer = None
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertEqual(self.posts[-1]["body"], "the owner's words, to be posted",
                         "the task served again posts the held text, not [no-send]")

    def test_a_held_record_nobody_asks_for_in_a_day_keeps_its_text_aside_and_a_mark(self):
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        rgb._post_control_result(self.path)
        record = json.loads(self.path.read_text())
        record["held_at"] -= rgb.REPLY_RETRY.window_s + 1
        self.path.write_text(json.dumps(record))
        rgb._retry_review_control_results()
        [kept] = self.undelivered()
        self.assertIn("the owner's words", kept.read_text())
        self.assertNotIn("the owner's words", self.path.read_text())
        self.assertEqual(len(self.posts), 1)
        rgb._queue_review_control_result({"id": "task-C1"}, body="a second answer")
        self.assertNotIn("a second answer", self.path.read_text())

    def test_another_409_is_kept_for_the_next_poll(self):
        self.answer = refusal(409, {"error": "conflict", "error_code": "worker_mismatch"})
        self.assertTrue(rgb._post_control_result(self.path))
        self.assertIn("the owner's words", self.path.read_text())
        self.assertEqual(self.undelivered(), [])

    def test_an_old_record_never_tried_is_kept_on_its_first_5xx(self):
        self.answer = refusal(503, {"error": "result storage unavailable"})
        self.age(DAY + 3600)
        self.assertFalse(rgb._post_control_result(self.path), "the round stops after a 5xx")
        self.assertIn("the owner's words", self.path.read_text())
        self.assertEqual(self.undelivered(), [])
        self.assertTrue(json.loads(self.path.read_text())["failing"]["first"] > 0)

    def test_one_5xx_stops_the_round_and_deletes_nothing(self):
        for n in (2, 3):
            rgb._queue_review_control_result({"id": f"task-C{n}"}, body="more words")
        for path in rgb._WITHHELD_CONTROL_DIR.glob("*.json"):
            old = path.stat().st_mtime - DAY * 2
            os.utime(path, (old, old))
        self.answer = refusal(502, {"error": "bad gateway"})
        rgb._retry_review_control_results()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(list(rgb._WITHHELD_CONTROL_DIR.glob("*.json"))), 3)
        self.assertEqual(self.undelivered(), [])

    def test_a_5xx_that_has_been_tried_for_a_day_moves_the_text_aside(self):
        self.answer = refusal(503, {"error": "result storage unavailable"})
        rgb._post_control_result(self.path)
        record = json.loads(self.path.read_text())
        record["failing"]["tried_s"] = rgb.REPLY_RETRY.window_s + 1
        self.path.write_text(json.dumps(record))
        self.assertFalse(rgb._post_control_result(self.path))
        [kept] = self.undelivered()
        self.assertIn("the owner's words", kept.read_text())
        self.assertTrue(self.path.is_file())
        self.assertEqual(len([line for line in self.logs if "task-C1" in line and "a day" in line]), 1, self.logs)


if __name__ == "__main__":
    unittest.main(verbosity=1)
