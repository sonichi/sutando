#!/usr/bin/env python3
"""A connection that cuts long answers: one long task must not keep the others from arriving, and the status says it.

The real `_req` and the real hook pass read a small relay over HTTP. It serves what waits in one answer, at most
`max_tasks`, and a cut answer's tasks wait again, as an unacknowledged lease does.
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from _helpers.hermetic_env import isolated_child_env  # noqa: E402
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
gw, _READS = isolate_then_import()

from ag2_sparrow.adapters.hatch import cli  # noqa: E402

LIMIT = 4096


def task(tid, text="hello"):
    return {"id": tid, "source": "ag2space", "channel_id": "!r:x", "user_id": "@u:x", "task": text}


class Relay(BaseHTTPRequestHandler):
    waiting: list = []
    asked: list = []
    speaks = True       # answers a POST with an object, else with an empty 200
    cut = "length"      # length: Content-Length kept; fixed: rewritten; empty: no body at all

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b'{"ok": true}' if self.speaks else b""
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.path.startswith("/v1/tasks?"):
            self.send_error(404)
            return
        query = parse_qs(urlsplit(self.path).query)
        self.asked.append(query.get("max_tasks", [""])[0])
        served = self.waiting[:int(self.asked[-1] or 32)]
        body = json.dumps({"tasks": served}).encode()
        whole = len(body) <= LIMIT
        if whole:
            del self.waiting[:len(served)]
        sent = body if whole else b"" if self.cut == "empty" else body[:LIMIT]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body) if self.cut == "length" else len(sent)))
        self.end_headers()
        self.wfile.write(sent)


class CutAnswers(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        Relay.waiting, Relay.asked, Relay.cut, Relay.speaks = [], [], "length", True
        self.now = 1_000_000.0
        self.logs: list = []
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for target, name, value in (
                (gw, "URL", f"http://127.0.0.1:{self.server.server_port}"), (gw, "TOKEN", "t"),
                (gw, "_log", self.logs.append), (gw, "GATEWAY_STATUS_FILE", root / "gateway-status.json"),
                (gw, "RELAY_ANSWERS_FILE", root / "relay-answers.json"), (gw, "_RELAY", {"key": None, "speaks": False}),
                (gw, "_CUT_POLLS", {"until": 0.0, "count": 0, "since": None, "at": None}),
                (gw.time, "time", lambda: self.now)):
            self.enterContext(mock.patch.object(target, name, value))
        self.root = root

    def poll(self):
        """One poll as the loop makes it: the served ids, or the name of what it raised."""
        try:
            return [t["id"] for t in gw._poll_task_list(gw._req("GET", gw._poll_path(1), timeout=5))]
        except Exception as e:  # noqa: BLE001 - the loop catches it and polls again
            return type(e).__name__

    def test_one_long_task_does_not_keep_the_others_back(self):
        for cut in ("length", "fixed", "empty"):
            with self.subTest(cut):
                Relay.cut, Relay.asked = cut, []
                Relay.waiting = [task("short-1"), task("long", "x" * 9000), task("short-2")]
                gw._CUT_POLLS.update(until=0.0, count=0, since=None, at=None)
                self.assertIsInstance(self.poll(), str)
                self.assertEqual(self.poll(), ["short-1"])
                self.assertIsInstance(self.poll(), str)
                Relay.waiting.pop(0)            # the relay gave the long one up
                self.assertEqual(self.poll(), ["short-2"])
                self.assertEqual(Relay.asked, ["", "1", "1", "1"])
                self.assertEqual(gw._cut_polls_lately()["count"], 2)

    def test_it_asks_for_all_again_once_nothing_was_cut_for_a_while(self):
        Relay.waiting = [task("long", "x" * 9000)]
        self.poll()
        Relay.waiting = []
        for _ in range(3):
            self.assertEqual(self.poll(), [])   # empty answers are short: they prove nothing
        self.now += gw.CUT_POLL_HOLD_S - 1
        self.poll()
        self.now += 1
        self.poll()
        self.assertEqual(Relay.asked, ["", "1", "1", "1", "1", ""])

    def test_a_poll_closed_with_no_answer_is_followed_by_a_smaller_one_and_is_no_cut(self):
        gw._note_cut_poll(cut=False)
        self.poll()
        self.assertEqual((Relay.asked, gw._cut_polls_lately()), (["1"], None))

    def test_the_loop_notes_a_poll_closed_with_no_answer(self):
        asked = []

        def req(method, path, *a, **k):
            asked.append(path)
            raise http.client.RemoteDisconnected("closed")
        stop = mock.Mock(side_effect=[True, True, False])
        with mock.patch.multiple(gw, _req=req, _acquire_singleton=mock.Mock(return_value=True), _heartbeat_singleton=stop,
                                 _load_inflight=lambda: set(), _save_inflight=mock.DEFAULT, _post_heartbeat=mock.DEFAULT,
                                 refresh_routing=mock.DEFAULT, _start_outbound_worker=mock.DEFAULT,
                                 _start_results_watcher=mock.DEFAULT, _stop_background_workers=mock.Mock(return_value=True),
                                 _maybe_start_event_channel=mock.DEFAULT, _start_agent_cards=mock.DEFAULT,
                                 _advance_held_tasks=mock.Mock(return_value=False), _push_pool_advertisement=mock.DEFAULT,
                                 _retry_withheld_reviews=mock.DEFAULT, _abort_if_poll_stalled=mock.Mock(return_value=False)), \
                mock.patch.object(gw.time, "sleep"):
            gw.main()
        polls = [p for p in asked if p.startswith("/v1/tasks?wait=")]
        self.assertEqual([p.endswith("&max_tasks=1") for p in polls], [False, True])

    def test_the_status_keeps_the_cuts_through_empty_answers_and_health_says_it(self):
        Relay.waiting = [task("long", "x" * 9000)]
        self.poll()
        self.poll()
        Relay.waiting = []
        self.assertEqual(self.poll(), [])
        gw._emit_gateway_status(True, poll_ok_ts=self.now)
        status = json.loads(gw.GATEWAY_STATUS_FILE.read_text())
        self.assertEqual(status["cut_polls"], {"count": 2, "since": 1_000_000, "last_at": 1_000_000})
        self.assertIs(status["connected"], True)    # short answers do arrive: cards and replies still work
        code, said = cli.check_sparrow(self.root, now=self.now, instance="")
        self.assertEqual(code, cli.SPARROW_OK)
        self.assertIn("2 task answers did not arrive whole", said)
        self.now += gw.CUT_POLL_HOLD_S
        gw._emit_gateway_status(True, poll_ok_ts=self.now)
        self.assertNotIn("cut_polls", json.loads(gw.GATEWAY_STATUS_FILE.read_text()))
        self.assertIn("running and connected", cli.check_sparrow(self.root, now=self.now, instance="")[1])

    def process(self, code):
        """`code` in a process of its own on this test's state, as a hook that polls once and exits; what it printed."""
        env = {**isolated_child_env(), "AGENT_CONNECT_STATE_DIR": str(self.root / "state"), "AGENT_CONNECT_TASK_DIR": str(self.root / "tasks"),
               "AGENT_CONNECT_RESULT_DIR": str(self.root / "results"), "REMOTE_TASK_TOKEN": "t",
               "REMOTE_TASK_URL": f"http://127.0.0.1:{self.server.server_port}", "PYTHONPATH": os.pathsep.join(sys.path)}
        done = subprocess.run([sys.executable, "-W", "ignore", "-c", "from ag2_sparrow import remote_gateway_bridge as gw\n" + code],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return done.stdout

    def test_a_pass_in_a_new_process_knows_the_last_ones_cut(self):
        one_pass = "gw._serve_once(9)"
        Relay.waiting = [task("short-1"), task("long", "x" * 9000)]
        self.process(one_pass)
        self.assertEqual(list((self.root / "tasks").glob("*.txt")), [])
        self.process(one_pass)
        self.assertEqual([p.name for p in (self.root / "tasks").glob("*.txt")], ["short-1.txt"])
        self.assertEqual(Relay.asked, ["", "1"])
        kept = next((self.root / "state").glob("relay-answers*.json"))
        noted = json.loads(kept.read_text())
        Relay.waiting = []
        for text, asked in ((json.dumps({**noted, "until": noted["until"] - 601}), ""), (json.dumps({**noted, "until": 9e99}), ""),
                            (json.dumps({**noted, "relay": "another"}), ""), ("{cut", ""), (json.dumps(noted), "1")):
            with self.subTest(text[:40]):
                kept.write_text(text)
                self.process(one_pass)
                self.assertEqual(Relay.asked[-1], asked)

    def test_the_first_empty_answer_after_a_restart_is_no_accept_from_a_relay_that_speaks(self):
        first = """
gw._read_attachment = lambda *a: ("a.txt", "eA==", "")
print("UPLOAD", gw._upload_attachment("!r:x", "a.txt")[0], gw._upload_task_attachment("t", 0, "a.txt")[0])
from ag2_sparrow.delivery_core.provider_ag2space import AG2SpaceResultProvider
try:
    print("REPLY", AG2SpaceResultProvider(gw._req, speaks=gw._relay_speaks).deliver("t", b'{"id": "t", "body": "x"}', "t#0").outcome.name)
except Exception as e:
    print("REPLY", type(e).__name__)
"""
        Relay.speaks = False
        self.assertIn("UPLOAD True ok\nREPLY CONFIRMED", self.process(first), "a relay that only ever says 200")
        Relay.speaks = True
        self.process('gw._req("POST", "/v1/heartbeat", {})')
        Relay.speaks = False
        self.assertIn("UPLOAD False note\nREPLY ProviderIndeterminate", self.process(first))


if __name__ == "__main__":
    unittest.main()
