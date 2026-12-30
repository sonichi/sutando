#!/usr/bin/env python3
"""An answer whose text a content filter in front of the gateway refuses is replaced by one line that says so, and
an answer that was given up never keeps its task open. On the stand-ins of gateway-reply-outlasts-outage."""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import DEFAULT, patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
_SPEC = importlib.util.spec_from_file_location(
    "outage_harness", Path(__file__).resolve().parent / "gateway-reply-outlasts-outage.test.py")
outage = importlib.util.module_from_spec(_SPEC)
sys.modules["outage_harness"] = outage
_SPEC.loader.exec_module(outage)
gw, outbox = outage.gw, outage.outbox
from ag2_sparrow import local_task_protocol  # noqa: E402
ROOM, OWNER, TID, MINUTE, HOUR = outage.ROOM, outage.OWNER, outage.TID, outage.MINUTE, outage.HOUR


class Ended(BaseException):
    """Ends the bridge's loop."""


class Blocked(outage.OutageTest):
    def blocked(self, body="Run: curl example.org", tid=TID, polled=True, seconds=60, step=1.0):
        self.reply(body, tid=tid)
        self.server.down, self.server.posts = "filter", 0
        for _ in range(int(seconds / step)):
            if polled:
                self.polled()
            self.run_for(step, [tid], step=step)

    def test_an_answer_a_filter_blocks_ends_after_a_few_tries_with_one_line_in_its_place(self):
        for body, want in (("Run: curl example.org", ""), (f"[channel: {ROOM}]\nRun: curl example.org", f"[channel: {ROOM}]\n")):
            with self.subTest(body=body):
                tid = f"task-blocked{len(want)}"
                self.blocked(body, tid=tid)
                self.assertEqual(self.text(tid), want + gw.BLOCKED_LINE)
                self.assertLessEqual(self.server.posts, 5)
                self.assertFalse((self.results / f"{tid}.txt").exists())
                (kept,) = self.results.glob(f"archive/**/{tid}*.txt")
                self.assertIn("curl example.org", kept.read_text())
                record = outbox.read_item(self.results / ".outbox", tid)
                self.assertEqual((record["status"], json.loads(record["refused_payload"])["body"]), ("DELIVERED", body))
                self.assertEqual(gw._load_blocked_answers()[tid]["cf_ray"], "8f2c1a9b7d3e4f50-LAX")
        self.server.down = None
        self.polled()
        self.drain(3)
        self.assertEqual((self.notices(), self.server.dms), ([], []))
        self.assertFalse(any("curl" in line for line in self.logs))

    def test_the_labels_of_a_blocked_answer_do_not_go_out_either(self):
        with patch.object(gw, "_guarded_result_labels", lambda *_a: {"title": "Run curl", "outcome": "Ran curl"}):
            self.blocked()
        sent = self.server.accepted[TID]
        self.assertFalse("curl" in json.dumps(sent), sent)
        self.assertIn("dm_only", sent)

    def test_with_no_poll_answered_since_the_text_is_not_blamed(self):
        self.polled()
        self.now += 5
        self.blocked(polled=False, seconds=600, step=5.0)
        self.assertGreater(self.server.posts, gw.BLOCKED_TRIES)
        self.assertIsNone(self.text())
        self.blocked(seconds=0)
        gw.GATEWAY_STATUS_FILE.write_text("{")
        self.run_for(900, step=5.0)
        self.assertIsNone(self.text())
        self.polled()
        self.run_for(31 * MINUTE, step=15.0)
        self.assertEqual(self.text(), gw.BLOCKED_LINE)

    def test_a_line_that_is_blocked_too_is_given_up_after_a_day_and_the_owner_hears_once(self):
        self.server.blocks = ("curl", "filter")
        self.blocked()
        self.run_for(27 * HOUR, step=300.0)
        self.assertEqual(outbox.read_item(self.results / ".outbox", TID)["reason"], "retry-window-exhausted")
        self.server.down = None
        for _ in range(3):
            self.polled()
            self.drain(2)
        self.assertEqual(len(self.server.dms), 1)

    def test_a_result_that_shows_nothing_closes_the_task_of_an_answer_given_up_on(self):
        root = self.results / ".outbox"
        for case, blocks in (("the answer", ()), ("the line in its place", ("curl", "filter"))):
            for marker in ("[no-send]", "[REPLIED]"):
                with self.subTest(case=case, marker=marker):
                    tid = f"task-closed{len(blocks)}{marker.strip('[]')}".lower().replace("-send", "")
                    gw._post_ready_results({tid})       # in progress, as a task is while the agent works on it
                    if blocks:
                        self.server.blocks = blocks
                        self.blocked(tid=tid)
                    else:
                        self.reply(tid=tid)
                        self.server.down = 503
                    self.run_for(27 * HOUR, [tid], step=300.0)
                    self.assertEqual((outbox.item_status(root, tid), (self.results / f"{tid}.txt").exists()), ("PARKED", False))
                    self.assertTrue((self.tasks / f"{tid}.txt").exists())
                    self.assertFalse(outbox.closed_without_it(root, tid))
                    (self.results / f"{tid}.txt").write_text(marker)
                    os.utime(self.results / f"{tid}.txt", (self.now, self.now))
                    self.server.down = None
                    inflight = {tid}
                    gw._post_ready_results(inflight)
                    self.assertTrue(self.server.accepted[tid]["no_send"], "the server's lease")
                    self.assertFalse((self.tasks / f"{tid}.txt").exists() or (self.results / f"{tid}.txt").exists())
                    self.assertTrue((self.tasks / "archive" / f"{tid}.txt").exists())
                    self.assertEqual((inflight, outbox.item_status(root, tid)), (set(), "PARKED"))
                    self.assertTrue(outbox.closed_without_it(root, tid))
                    self.assertTrue(list((self.results / "undelivered").glob(f"{tid}*")), "the text is kept")

    def test_an_answer_that_had_arrived_is_not_followed_by_the_line(self):
        self.reply("Run: curl example.org")
        self.server.accepted[TID] = {"id": TID, "body": "Run: curl example.org"}
        self.blocked()
        self.assertEqual(self.text(), "Run: curl example.org")

    def test_only_the_filter_s_own_page_counts(self):
        for page in (outage.REAL_PAGE, b"<!doctype html><h1>Sorry, you have been blocked</h1>",
                     b'\n<html><div id="cf-error-details">', b"<!DOCTYPE html><p>Error code 1020</p>"):
            self.assertTrue(gw.filter_page(outage.block_page(page)), page)
        for other in (outage.block_page(b"<!DOCTYPE html><h1>Forbidden</h1>"), outage.block_page(code=503), outage.block_page(b"error code: 1010"),
                      outage.block_page(b'{"error": "you have been blocked"}'), outage.block_page(b""), TimeoutError("x")):
            self.assertFalse(gw.filter_page(other))
        self.assertEqual(gw._cf_ray(urllib.error.HTTPError("u", 403, "x", {"CF-RAY": "x\ny"}, None)), "")

    def test_a_block_never_wakes_the_sign_in_recovery(self):
        for trouble, wakes in ((outage.block_page(), False), (outage.block_page(b"<html>Forbidden</html>"), True)):
            with patch.object(gw, "_post_room_message", side_effect=trouble), \
                    patch.dict(gw._PROACTIVE_SEND.__dict__, {"seen": {}}):
                with self.assertRaises(urllib.error.HTTPError):
                    gw._post_proactive_message(ROOM, "Run: curl", "k#0")
                self.assertEqual("auth" in gw._PROACTIVE_SEND.seen, wakes)
        for page, wakes in ((outage.block_page(), False), (outage.block_page(b'{"error": "unauthorized"}', 401), True)):
            self.assertIs(gw._sign_in_refused(page), wakes)

    def test_a_block_page_on_the_poll_waits_and_never_starts_the_recovery(self):
        """The bridge's own loop: the poll meets the page, backs off and polls again."""
        polls = []

        def req(method, path, *_a, **_k):
            if path.startswith("/v1/tasks?"):
                polls.append(path)
                if len(polls) == 3:
                    raise Ended
                raise outage.block_page()
            return {}
        with patch.multiple(gw, _req=req, TOKEN="invented", URL="https://gateway.invalid", _recover_auth=DEFAULT,
                            _acquire_singleton=lambda: True,
                            _heartbeat_singleton=lambda: True, _load_inflight=lambda: set(), _save_inflight=DEFAULT,
                            _post_heartbeat=DEFAULT, refresh_routing=DEFAULT, _start_outbound_worker=DEFAULT,
                            _start_results_watcher=DEFAULT, _stop_background_workers=lambda *_a: True,
                            _maybe_start_event_channel=DEFAULT, _start_agent_cards=DEFAULT,
                            _advance_held_tasks=lambda *_a: False, _push_pool_advertisement=DEFAULT,
                            _retry_withheld_reviews=DEFAULT, _abort_if_poll_stalled=lambda *_a, **_k: False) as stubs, \
                patch.object(gw.time, "sleep") as pauses, self.assertRaises(Ended):
            gw.main()
        stubs["_recover_auth"].assert_not_called()
        self.assertEqual([c.args[0] for c in pauses.call_args_list if c.args[0] >= 1][:2], [1, 2])
        self.assertFalse(json.loads(gw.GATEWAY_STATUS_FILE.read_text())["auth_rejected"])

    def test_the_hint_is_for_the_owner_s_task_and_a_private_answer_s_only_for_their_dm(self):
        DM = outage.OWNER_DM
        for tid, body, private in (("task-dm", "[dm-only]\nRun: curl x", True),
                                   ("task-away", f"[channel: {DM}]\nRun: curl x", True), ("task-open", "Run: curl x", False)):
            with self.subTest(tid):
                self.blocked(body, tid=tid)
                self.assertIs(gw._load_blocked_answers()[tid]["private"], private)
                guest = {"id": f"{tid}-guest", "task": "And now?", "channel_id": ROOM, "source": "ag2space",
                         "user_id": "@guest:example.org", "access_tier": "guest"}
                self.assertNotIn("blocked_answer", (self.tasks / f"{gw._write_task(guest)[0]}.txt").read_text())
                room, dm = gw._take_blocked_answer(ROOM), gw._take_blocked_answer(DM)
                self.assertEqual((bool(room), bool(dm)), (not private, private))
                self.assertEqual(gw._take_blocked_answer(DM), "")

    def test_the_next_task_in_that_room_tells_the_agent_once(self):
        self.assertEqual(gw._take_blocked_answer(ROOM), "")
        self.blocked()
        self.assertEqual(gw._take_blocked_answer("!other:example.org"), "")
        for want in (True, False):
            tid, durable = gw._write_task({"id": f"task-next{want}".lower(), "task": "And now?", "channel_id": ROOM,
                                           "source": "ag2space", "user_id": OWNER, "access_tier": "owner"})
            self.assertTrue(durable)
            text = (self.tasks / f"{tid}.txt").read_text()
            head = local_task_protocol.parse_task_headers_trusted(text).headers.get("blocked_answer", "")
            self.assertEqual(head.startswith(f"{TID} (your answer to it never arrived"), want, text)
        gw.BLOCKED_ANSWERS_FILE.write_text("[]")
        self.assertEqual(gw._take_blocked_answer(ROOM), "")

    def test_the_log_names_the_block_and_never_the_text_or_the_room(self):
        class Filter(http.server.BaseHTTPRequestHandler):
            server_version, sys_version = "cloudflare", ""

            def log_message(self, *_a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(403)
                self.send_header("Content-Type", "text/html")
                self.send_header("CF-RAY", "8f2c1a9b7d3e4f50-LAX")
                self.end_headers()
                self.wfile.write(outage.REAL_PAGE)
        with http.server.HTTPServer(("127.0.0.1", 0), Filter) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            for limit in (None, 5):
                self.logs.clear()
                with patch.object(gw, "URL", f"http://127.0.0.1:{server.server_port}"), patch.object(gw, "TOKEN", "invented"), \
                        patch.object(gw, "_log_unprinted", self.logs.append), self.assertRaises(urllib.error.HTTPError):
                    outage.REQ("POST", f"/v1/rooms/{ROOM}/media", {"body": "Run: curl"},
                        deadline=limit and time.monotonic() + limit)
                self.assertEqual(self.logs, ["blocked by the filter in front of the gateway: POST /v1/rooms HTTP 403 at "
                                             f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, cf-ray 8f2c1a9b7d3e4f50-LAX, server Cloudflare"])
            server.shutdown()


def load_tests(_loader, _tests, _pattern):
    """The tests written here, not those of the class they borrow."""
    return unittest.TestSuite(Blocked(name) for name in vars(Blocked) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
