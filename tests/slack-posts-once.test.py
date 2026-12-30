#!/usr/bin/env python3
"""Slack's own client posts a message once: after a cut connection it does not post it again by itself, and it still
asks again where nothing is posted. The real slack_sdk against a stand-in for Slack on this computer.

Run: python3 tests/slack-posts-once.test.py     (the part with the real client is skipped without slack_sdk)
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import socket
import struct
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
import slack_result_delivery as srd  # noqa: E402
from unsent_message import Fate  # noqa: E402


@unittest.skipUnless(importlib.util.find_spec("slack_sdk"), "needs slack_sdk")
class PostsOnce(unittest.TestCase):
    def setUp(self):
        asked = self.asked = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                method = self.path.split("?")[0].rsplit("/", 1)[-1]
                asked.append(method)
                if asked.count(method) == 1 and method not in ("files.getUploadURLExternal", "bytes"):
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.close_connection = True
                    return self.connection.close()
                raw = json.dumps({"ok": True, "ts": "1.2", "channel": {"id": "D1"}, "file_id": "F1", "files": [{"id": "F1"}],
                                  "upload_url": f"http://127.0.0.1:{server.server_port}/up/bytes"}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        from slack_sdk import WebClient
        self.client = WebClient(token="made-up", base_url=f"http://127.0.0.1:{server.server_port}/api/")

    def test_a_cut_connection(self):
        self.assertTrue(srd.ask_slack_once(self.client), "this slack_sdk has no handler the bridge knows: it may post twice")
        with self.assertRaises(Exception) as cut:
            self.client.chat_postMessage(channel="C1", text="hi")
        self.assertEqual(self.asked, ["chat.postMessage"])
        self.assertIs(srd.fate(srd.receipt_for_error(cut.exception)), Fate.UNCONFIRMED)
        self.client.conversations_open(users="U1")
        self.assertEqual(self.asked.count("conversations.open"), 2, "nothing is posted by it")
        with tempfile.NamedTemporaryFile(suffix=".txt") as f:
            f.write(b"x")
            f.flush()
            with self.assertRaises(Exception):
                self.client.files_upload_v2(channel="C1", file=f.name, filename="x.txt")
        self.assertEqual(self.asked.count("files.completeUploadExternal"), 1)

    def test_without_the_change_it_posts_twice(self):
        self.client.chat_postMessage(channel="C1", text="hi")
        self.assertEqual(self.asked, ["chat.postMessage"] * 2)


class Wiring(unittest.TestCase):
    def test_the_bridge_asks_for_it_when_it_builds_its_client(self):
        self.assertIn('_srd.note_repeats(STATE_DIR, _srd.ask_slack_once(getattr(built, "client", None)))', (REPO / "src" / "slack-bridge.py").read_text())
        self.assertFalse(srd.ask_slack_once(None))

    def test_a_client_that_may_post_twice_is_said_loudly(self):
        with tempfile.TemporaryDirectory() as d:
            for once in (False, False, True, True):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    srd.note_repeats(Path(d), once)
                self.assertEqual(("WARNING" in out.getvalue(), (Path(d) / srd.MAY_REPEAT).exists()), (not once, not once))
            with contextlib.redirect_stdout(io.StringIO()):
                srd.note_repeats(Path(d) / "nowhere", False)
        self.assertIn(f'"{srd.MAY_REPEAT}"', (REPO / "src" / "health-check.py").read_text())

    def test_only_the_calls_that_post_lose_the_second_try(self):
        """With a stand-in for the library's handler, so it also runs where slack_sdk is missing."""
        class Again:
            def _can_retry(self, *, state, request, response=None, error=None):
                return True
        other = object()
        client = types.SimpleNamespace(retry_handlers=[other, Again()])
        modules = {"slack_sdk": types.ModuleType("slack_sdk"), "slack_sdk.http_retry": types.ModuleType("slack_sdk.http_retry"),
                   "slack_sdk.http_retry.builtin_handlers": types.SimpleNamespace(ConnectionErrorRetryHandler=Again)}
        with mock.patch.dict(sys.modules, modules):
            self.assertTrue(srd.ask_slack_once(client))
            for unknown in (types.SimpleNamespace(), types.SimpleNamespace(retry_handlers=[object()])):
                self.assertFalse(srd.ask_slack_once(unknown))
        self.assertEqual((client.retry_handlers[0], len(client.retry_handlers)), (other, 2))
        for call, again in (("chat.postMessage", False), ("files.completeUploadExternal", False), ("conversations.open", True)):
            request = types.SimpleNamespace(url=f"https://slack.example/api/{call}?x=1")
            self.assertIs(client.retry_handlers[1]._can_retry(state=None, request=request), again, call)
        with mock.patch.dict(sys.modules, {**modules, "slack_sdk.http_retry.builtin_handlers": None}):
            self.assertFalse(srd.ask_slack_once(client))


if __name__ == "__main__":
    unittest.main()
