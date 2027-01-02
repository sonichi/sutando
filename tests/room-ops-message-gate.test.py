#!/usr/bin/env python3
"""skills/agent-room-ops: an installed skill's `message_gate` may ask once before a message to the owner's DM.

Run: python3 tests/room-ops-message-gate.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "agent-room-ops")]

import room_ops

ASKS_ONCE = """
def check_message(room_id, thread_root, text, workspace):
    asked = workspace / "asked"
    if asked.exists():
        return ""
    asked.write_text(text)
    return "Are you sure?"
"""


class MessageGate(unittest.TestCase):
    """`say` and `mention` against a gateway on this computer that only records what it gets."""
    DM, ROOM, PEER = "!dm:hs", "!r:hs", "@peer:hs"

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name).resolve()
        (self.ws / "state").mkdir()
        (self.ws / "state" / "owner-routing.json").write_text(json.dumps({"owner_dm": self.DM, "private": True}))
        posts = self.posts = []

        class Gateway(BaseHTTPRequestHandler):
            def do_POST(self):
                posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"event_id": "$e"}')

            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = mock.patch.dict(os.environ, {
            "GATEWAY_URL": f"http://127.0.0.1:{server.server_port}", "GATEWAY_TOKEN": "t",
            "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)})
        env.start()
        self.addCleanup(env.stop)
        self.skill(ASKS_ONCE)

    def skill(self, script):
        folder = self.ws / "skills" / "another"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(json.dumps({"name": "another", "message_gate": "gate.py"}))
        (folder / "gate.py").unlink(missing_ok=True)
        if script is not None:
            (folder / "gate.py").write_text(script)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = room_ops._main(list(args))
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_say_and_mention_are_held_once_then_sent_once(self):
        for args in (("say", self.DM, "hello"), ("mention", self.PEER, "hello", self.DM)):
            (self.ws / "asked").unlink(missing_ok=True)
            self.posts.clear()
            code, said, _ = self.run_cli(*args)
            self.assertEqual((code, said["ok"], said["state"], said["reason"], self.posts),
                             (4, False, "not_sent", "Are you sure?", []))
            self.assertEqual((self.run_cli(*args)[0], len(self.posts)), (0, 1))

    def test_another_room_and_a_machine_notice_are_sent_at_once(self):
        for n, args in enumerate(((self.ROOM,), (self.DM, "--machine-notice")), 1):
            code, _, err = self.run_cli("say", args[0], "hello", *args[1:])
            self.assertEqual((code, len(self.posts), err), (0, n, ""))

    def test_a_missing_or_broken_gate_holds_nothing_and_says_so(self):
        for n, script in enumerate((None, "def broken(", "raise SystemExit(3)",
                                    "def check_message(*a):\n    raise OSError\n"), 1):
            with self.subTest(script=script):
                self.skill(script)
                code, _, err = self.run_cli("say", self.DM, "hello")
                self.assertEqual((code, len(self.posts), err.count("\n")), (0, n, 1), err)
                self.assertIn("message gate of another not run", err)

    def test_gates_that_cannot_be_looked_up_hold_nothing(self):
        with mock.patch("skill_roots.declared_scripts", side_effect=OSError):
            code, _, err = self.run_cli("say", self.DM, "hello")
        self.assertEqual((code, len(self.posts), err), (0, 1, "message gates not run (OSError)\n"))
        with mock.patch.object(room_ops._gateway, "_core_src_on_path", return_value=False):
            self.assertEqual(room_ops._message_question(self.DM, None, "hello"), "")

    def test_scripts_that_send_this_way_skip_the_question(self):
        for script in ("collaboration-intelligence/scripts/notify_reviewers.py",
                       "collaboration-intelligence/scripts/pr_opener.py", "image-generation/scripts/room_agent.py"):
            self.assertIn('"--machine-notice"', (REPO / "skills" / script).read_text())


if __name__ == "__main__":
    unittest.main()
