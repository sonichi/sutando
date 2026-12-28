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
import time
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

    def serve(self, task_id="task-C1"):
        """The real entry: the task comes from the gateway again."""
        return rgb._take_served_task({"id": task_id}, set(), [], {})

    def branches(self):
        """The three served-task branches that carry a text: a card click, a review decision, an owner command."""
        texts = {"click": "Your decision could not be saved, please reply again", "review": "How to unlock it",
                 "owner": "The core is restarting"}
        def hitl(task):
            return "click"
        patches = {"click": [("_handle_hitl_action", hitl), ("_hitl_control_body", lambda out: texts["click"])],
                   "review": [("_handle_hitl_action", lambda t: None),
                              ("_handle_review_decision", lambda t: (rgb._queue_review_control_result(t, body=texts["review"]), True)[1])],
                   "owner": [("_handle_hitl_action", lambda t: None), ("_handle_review_decision", lambda t: False),
                             ("_handle_owner_dm_command", lambda t: (texts["owner"], "msg-1")),
                             ("OWNER_DM_COMMAND_ANSWERED", lambda m: True)]}
        return texts, patches

    def test_a_409_holds_the_text_and_the_same_task_served_again_posts_it(self):
        texts, patches = self.branches()
        for branch, items in patches.items():
            self.posts.clear()
            self.path.unlink(missing_ok=True)
            with mock.patch.multiple(rgb, **dict(items)):
                self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
                self.serve()
                record = json.loads(self.path.read_text())
                self.assertEqual(record["body"], texts[branch], branch)
                self.assertTrue(record["held_at"] > 0, branch)
                self.assertEqual(self.undelivered(), [], branch)
                rgb._retry_review_control_results()
                self.assertEqual(len(self.posts), 1, "the periodic round does not post a held record")
                self.answer = None
                self.serve()
                self.assertEqual(self.posts[-1]["body"], texts[branch], f"{branch}: the second serve posts the held text")
                self.assertFalse(self.path.exists(), branch)

    def test_held_for_a_day_asleep_is_still_held_and_a_serve_posts_it_whatever_its_age(self):
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        rgb._post_control_result(self.path)
        record = json.loads(self.path.read_text())
        record["held_at"] -= 25 * 3600           # the wall clock ran on while the machine slept
        self.path.write_text(json.dumps(record))
        rgb._retry_review_control_results()
        self.assertEqual(self.undelivered(), [], "one round after a long sleep gives up nothing")
        self.answer = None
        rgb._post_control_result(self.path, own=True)
        self.assertEqual(self.posts[-1]["body"], "the owner's words, to be posted")
        self.assertFalse(self.path.exists())

    def test_a_held_record_waited_for_a_day_of_rounds_keeps_its_text_aside_and_a_mark(self):
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        rgb._post_control_result(self.path)
        record = json.loads(self.path.read_text())
        record["held_tried_s"] = rgb.REPLY_RETRY.window_s + 1
        record["held_seen"] = time.time()
        self.path.write_text(json.dumps(record))
        rgb._retry_review_control_results()
        [kept] = self.undelivered()
        self.assertIn("the owner's words", kept.read_text())
        self.assertNotIn("the owner's words", self.path.read_text())

    def test_a_settled_mark_closes_its_task_when_it_is_served_again_and_goes_when_taken(self):
        self.answer = refusal(503, {"error": "x"})
        record = json.loads(self.path.read_text())
        record["body"] = "[no-send]"                 # nothing but a close: no text was kept
        record["failing"] = {"first": 1, "last": time.time(), "tried_s": rgb.REPLY_RETRY.window_s + 1}
        self.path.write_text(json.dumps(record))
        rgb._post_control_result(self.path)
        self.assertTrue(json.loads(self.path.read_text())["settled"])
        self.assertEqual(self.undelivered(), [])
        self.posts.clear()
        self.answer = None
        patch = mock.patch.object(rgb, "_handle_hitl_action", lambda t: "click")
        with patch, mock.patch.object(rgb, "_hitl_control_body", lambda out: "ignored"):
            self.serve()
        self.assertEqual([p["body"] for p in self.posts], ["[no-send]"])
        self.assertFalse(self.path.exists())

    def test_the_text_set_aside_after_a_day_goes_out_with_the_second_serve(self):
        self.answer = refusal(503, {"error": "x"})
        record = json.loads(self.path.read_text())
        record["failing"] = {"first": 1, "last": time.time(), "tried_s": rgb.REPLY_RETRY.window_s + 1}
        self.path.write_text(json.dumps(record))
        rgb._post_control_result(self.path)
        [kept] = self.undelivered()
        self.posts.clear()
        self.answer = None
        with mock.patch.object(rgb, "_handle_hitl_action", lambda t: "click"), \
                mock.patch.object(rgb, "_hitl_control_body", lambda out: "ignored"):
            self.serve()
        self.assertEqual([p["body"] for p in self.posts], ["the owner's words, to be posted"])
        self.assertFalse(self.path.exists() or kept.exists(), "the mark and the kept text are settled")

    def test_a_kept_file_that_cannot_be_read_stays_where_it_is(self):
        self.answer = refusal(503, {"error": "x"})
        record = json.loads(self.path.read_text())
        record["failing"] = {"first": 1, "last": time.time(), "tried_s": rgb.REPLY_RETRY.window_s + 1}
        self.path.write_text(json.dumps(record))
        rgb._post_control_result(self.path)
        [kept] = self.undelivered()
        kept.write_text("{ not json")
        self.posts.clear()
        self.answer = None
        with mock.patch.object(rgb, "_handle_hitl_action", lambda t: "click"), \
                mock.patch.object(rgb, "_hitl_control_body", lambda out: "ignored"):
            self.serve()
        self.assertEqual([p["body"] for p in self.posts], ["[no-send]"])
        self.assertEqual(kept.read_text(), "{ not json", "never deleted with its text unseen")

    def test_the_rounds_edges_a_cut_a_junk_file_a_command_not_yet_answered(self):
        folder = rgb._WITHHELD_CONTROL_DIR
        (folder / "a-junk.json").write_text("{ not json")
        for n in range(rgb.CONTROL_ROUND_MAX + 3):
            rgb._queue_review_control_result({"id": f"live-{n:04d}"}, body="words")
        self.answer = None
        self.posts.clear()
        rgb._retry_review_control_results()
        self.assertEqual(len(self.posts), rgb.CONTROL_ROUND_MAX, "the round tries its cut and no more")
        rgb._queue_review_control_result({"id": "task-cmd"}, body="done", extra={rgb._OWNER_DM_COMMAND_KEY: "msg-9"})
        self.posts.clear()
        with mock.patch.object(rgb, "OWNER_DM_COMMAND_ANSWERED", lambda m: False):
            self.assertTrue(rgb._post_control_result(rgb._control_result_path("task-cmd")))
        self.assertEqual(self.posts, [], "a command the host has not marked answered is kept, not posted")

    def test_a_write_that_fails_while_counting_or_holding_is_logged_and_the_record_stays(self):
        self.answer = refusal(503, {"error": "x"})
        with mock.patch.object(rgb, "_atomic_private_json", side_effect=OSError(28, "No space")):
            self.assertFalse(rgb._post_control_result(self.path))
        self.assertTrue(any("failure not noted" in line for line in self.logs), self.logs)
        self.assertIn("the owner's words", self.path.read_text())
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        with mock.patch.object(rgb, "_atomic_private_json", side_effect=OSError(28, "No space")):
            self.assertTrue(rgb._post_control_result(self.path))
        self.assertTrue(any("hold not saved" in line for line in self.logs), self.logs)
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        rgb._post_control_result(self.path)              # held for real this time
        with mock.patch.object(rgb, "_atomic_private_json", side_effect=OSError(28, "No space")):
            rgb._retry_review_control_results()
        self.assertTrue(any("wait not noted" in line for line in self.logs), self.logs)

    def test_a_mark_whose_close_fails_stays_for_the_next_serve(self):
        self.answer = refusal(503, {"error": "x"})
        record = json.loads(self.path.read_text())
        record["body"] = "[no-send]"
        record["failing"] = {"first": 1, "last": time.time(), "tried_s": rgb.REPLY_RETRY.window_s + 1}
        self.path.write_text(json.dumps(record))
        rgb._post_control_result(self.path)
        self.answer = refusal(502, {"error": "bad gateway"})
        with mock.patch.object(rgb, "_handle_hitl_action", lambda t: "click"), \
                mock.patch.object(rgb, "_hitl_control_body", lambda out: "ignored"):
            self.serve()
        self.assertTrue(json.loads(self.path.read_text())["settled"], "the mark stays until the gateway takes it")

    def test_marks_and_held_records_do_not_use_up_the_rounds_cut(self):
        folder = rgb._WITHHELD_CONTROL_DIR
        for n in range(rgb.CONTROL_ROUND_MAX + 5):
            (folder / f"a-{n:04d}.json").write_text(json.dumps(
                {"id": f"old-{n}", "body": "[no-send]", "settled": "x", "settled_at": time.time()}))
        rgb._queue_review_control_result({"id": "zz-new"}, body="the new words")
        self.answer = None
        rgb._retry_review_control_results()
        self.assertIn("zz-new", [p["id"] for p in self.posts])
        old = folder / "a-0000.json"
        old.write_text(json.dumps({"id": "old-0", "body": "[no-send]", "settled": "x",
                                   "settled_at": time.time() - rgb.CONTROL_MARK_KEEP_S - 5}))
        rgb._retry_review_control_results()
        self.assertFalse(old.exists(), "a mark goes after some weeks")

    def test_a_settle_that_cannot_write_keeps_the_record_and_says_so(self):
        self.answer = refusal(409, {"error": "x", "error_code": "result_room_unknown"})
        rgb._post_control_result(self.path)
        before = self.path.read_text()
        with mock.patch.object(rgb, "_atomic_private_json", side_effect=OSError(28, "No space left")):
            rgb._settle_control_result(self.path, json.loads(before), "given up")
        self.assertEqual(self.path.read_text(), before)
        self.assertTrue(any("could not be set aside" in line for line in self.logs), self.logs)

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
