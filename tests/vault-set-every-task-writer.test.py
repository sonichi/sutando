#!/usr/bin/env python3
"""A `vault set` that reaches a task any way but a chat bridge: the local API, an SMS, a voicemail, a dropped
context. Nothing is stored, the command is removed, and the text names the command at the computer.

The API and Twilio cases go through the real HTTP handlers. Every value is made up and carries the mark `zq`.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
BOX = tempfile.TemporaryDirectory(prefix="vault-writers-")
WS = Path(BOX.name) / "ws"
(WS / "tasks").mkdir(parents=True)
os.environ.update({"SUTANDO_WORKSPACE": str(WS), "SUTANDO_TEST_MODE": "1", "SUTANDO_TELEMETRY": "0",
                   "SUTANDO_API_TOKEN": "made-up-token"})

import task_body_guard as guard
from _helpers.vault_shapes import CODE, MARK, SHAPES

spec = importlib.util.spec_from_file_location("agent_api_vault", REPO / "src" / "agent-api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
COMMAND = "python3 skills/secret-vault/secret-vault.py set KEY"


class EveryWriter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = io.StringIO()
        cls.quiet = contextlib.ExitStack()
        cls.quiet.enter_context(contextlib.redirect_stdout(cls.out))
        cls.quiet.enter_context(contextlib.redirect_stderr(cls.out))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), api.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.quiet.close()

    def post(self, path, body, kind):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}{path}", data=body.encode(), headers={
            "Content-Type": kind, "Authorization": "Bearer made-up-token"})
        with patch.object(api, "validate_twilio_signature", lambda *a: True):
            return urllib.request.urlopen(request, timeout=10).read().decode()

    def written(self, send):
        before = set((WS / "tasks").rglob("*.txt"))
        answered = send()
        new = [p for p in (WS / "tasks").rglob("*.txt") if p not in before]
        self.assertEqual(len(new), 1, answered)
        left = "".join(p.read_bytes().decode("utf-8", "replace") for p in WS.rglob("*") if p.is_file())
        for mark in (MARK, CODE):
            self.assertNotIn(mark, left + answered + self.out.getvalue())
        task = new[0].read_text()
        new[0].unlink()  # an id is a millisecond: the next one may be the same
        return task

    def test_each_way_in_removes_it_and_names_the_command_at_the_computer(self):
        form = "application/x-www-form-urlencoded"
        ways = {
            "the local API": lambda t: self.post("/task", json.dumps({"task": t, "from": "someone"}), "application/json"),
            "an SMS": lambda t: self.post("/twilio/sms", urllib.parse.urlencode({"From": "+15550100", "Body": t}), form),
            "a voicemail": lambda t: self.post("/twilio/transcription", urllib.parse.urlencode(
                {"From": "+15550100", "TranscriptionText": t}), form),
        }
        for way, send in ways.items():
            for case, text in SHAPES.items():
                with self.subTest(way=way, case=case):
                    task = self.written(lambda: send(f"keep this\n{text}\nzqlast line"))
                    self.assertIn("keep this", task)
                    self.assertIn(COMMAND, task)
                    self.assertNotIn("STORED-IN-KEYCHAIN", task)


class TheOnePlace(unittest.TestCase):
    def test_what_a_bridge_already_answered_is_left_alone(self):
        for text in ('vault set KEY [STORED-IN-KEYCHAIN]\nand restart', "vault set KEY [vault: non-owner tier — ignored, with everything after it]",
                     "the vault set command works fine, thanks"):
            self.assertEqual(guard.confine_user_content(text), text)

    def test_every_shape_goes_and_a_second_pass_changes_nothing(self):
        for case, text in SHAPES.items():
            once = guard.confine_user_content(text)
            self.assertNotRegex(once, f"{MARK}|{CODE}", case)
            self.assertEqual(guard.confine_user_content(once), once, case)

    def test_as_a_program_it_cleans_its_input_and_refuses_anything_else(self):
        for case, text in SHAPES.items():
            done = subprocess.run([sys.executable, str(REPO / "src" / "task_body_guard.py"), "clean-vault"],
                                  input=text.encode(), capture_output=True)
            self.assertEqual((done.returncode, done.stdout.decode()), (0, guard.clean_vault(text)), case)
        self.assertNotEqual(subprocess.run([sys.executable, str(REPO / "src" / "task_body_guard.py")], input=b"",
                                           capture_output=True).returncode, 0)

    def test_every_writer_of_a_task_goes_through_it(self):
        """A new writer that takes someone's words must confine them, as these do."""
        bridges = [f"src/{name}-bridge.py" for name in ("slack", "discord", "telegram")]
        for path in ("src/agent-api.py", "src/github-webhook.py", *bridges):
            self.assertIn("confine_user_content(", (REPO / path).read_text(), path)
        for path in ("src/task-bridge.ts", "skills/phone-conversation/scripts/conversation-server.ts"):
            source = (REPO / path).read_text()
            body = source[source.index("function confineUserContent("):]
            self.assertIn("cleanVaultSet(", body[:body.index("\n}")], path)

    def test_no_second_pattern_reads_a_value(self):
        for path in (REPO / "src").glob("*.ts"):
            self.assertIsNone(re.search(r"vault\S*set\S*\(\\S", path.read_text(encoding="utf-8")), path.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
