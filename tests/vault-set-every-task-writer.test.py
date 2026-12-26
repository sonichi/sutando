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

# What a source holds when it puts a task together: the `task:` line itself, or the shared serializer.
_WRITES = re.compile(r"""(?:["'`]|\\n|`n)task:(?: ?[$\\{]| [\w\[(%])|^[ \t]*task: ?(?:\{\w|\$)|\b(?:serialize_task_last|write_task_file)\(""", re.MULTILINE)
# Shell, PowerShell and Swift have no `task: Type`, so there a line that opens so is the task's own.
_WRITES_PLAIN = re.compile(_WRITES.pattern + r"|^[ \t]*task: ?[\w\\]", re.MULTILINE)
_NOTE = re.compile(r"^[ \t]*(?:#|//|\*|/\*).*$|\"\"\"(?!\n[ \t]+id: )(?s:.*?)\"\"\"|\bdef \w+\(", re.MULTILINE)
_CLEANS = re.compile(r"\b(?:confine_user_content|confineUserContent|clean_vault|cleanVaultSet|redact_vault_commands|confine)\(")
NO_ONES_WORDS = {
    "packages/ag2-sparrow/adapters/claude-code/drop-task.sh": "a developer's own test message, typed as an argument",
    "packages/ag2-sparrow/ag2_sparrow/local_task_protocol.py": "the serializer; its callers are found by its name",
    "src/local_task_protocol.py": "the serializer; its callers are found by its name",
    "packages/ag2-sparrow/ag2_sparrow/task_attempts.py": "a fixed sentence with a task id",
    "scripts/sutando_bench.py": "the benchmark's own prompts",
    "scripts/task-watch-mod-witness.sh": "a fixed test sentence",
    "src/Sutando/main.swift": "the menu-bar app's drop: cleaned in the change that follows this one",
    "src/agent/graceful-restart.sh": "a fixed sentence with the reason the restart command was given",
    "src/health-check.py": "the names and details of failed checks",
    "src/inline-tools.ts": "a fixed sentence with a task id",
    "src/task_workstreams.py": "a fixed sentence with a hash",
    "src/web-client.ts": "a fixed sentence",
}


def task_writers(root):
    """The source files under `root` that put a task file together, tests left out."""
    found = set()
    for folder in ("src", "skills", "packages", "scripts", "hooks"):
        for path in (root / folder).rglob("*"):
            name = path.relative_to(root).as_posix()
            if path.suffix not in (".py", ".ts", ".mjs", ".js", ".sh", ".ps1", ".swift") or not path.is_file():
                continue
            if re.search(r"(?:^|/)(?:tests?|node_modules|dist|build)/|\.test\.|(?:^|/)test_", name):
                continue
            writes = _WRITES if path.suffix in (".py", ".ts", ".mjs", ".js") else _WRITES_PLAIN
            if writes.search(_NOTE.sub("", path.read_text(encoding="utf-8", errors="replace"))):
                found.add(name)
    return found


def cleans(source):
    return bool(_CLEANS.search(_NOTE.sub("", source)))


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
        """A file that writes a task is found by its source: it cleans the words, or is named above with a reason."""
        found = task_writers(REPO)
        for path in found - set(NO_ONES_WORDS):
            self.assertTrue(cleans((REPO / path).read_text(encoding="utf-8")),
                            f"{path} writes a task: pass the words through confine_user_content, or name it in NO_ONES_WORDS")
        self.assertEqual(set(NO_ONES_WORDS) - found, set(), "named, but writes no task any more")
        for path in ("src/runtime-api/tasks_view.py", "src/agent-api.py", "src/task-bridge.ts", "src/cron-runner.py",
                     "packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py"):
            self.assertIn(path, found - set(NO_ONES_WORDS))
        for path in ("src/task-bridge.ts", "skills/phone-conversation/scripts/conversation-server.ts"):
            source = (REPO / path).read_text()
            body = source[source.index("function confineUserContent("):]
            self.assertIn("cleanVaultSet(", body[:body.index("\n}")], path)

    def test_a_new_writer_that_does_not_clean_is_found(self):
        writers = {
            "src/new.py": 'path.write_text(f"id: {tid}\\ntask: {words}\\n")\n',
            "src/new.ts": "writeFileSync(path, `id: ${id}\\ntask: ${words}\\n`);\n",
            "src/block.py": 'BODY = f"""\\nid: {tid}\ntask: {words}\n"""\n',
            "src/new.sh": 'cat > "$TASKS/$id.txt" <<EOF\nid: $id\ntask: $words\nEOF\n',
            "src/New.swift": 'let body = """\n        id: task-1\n        task: \\(words)\n        """\n',
            "skills/new/scripts/new.py": 'ltp.write_task_file(tasks, tid, headers, words)\n',
            "packages/new/new.py": 'body = serialize_task_last(headers, words)\n',
            "scripts/new.ps1": 'Set-Content $path "id: $id`ntask: $words"\n',
        }
        with tempfile.TemporaryDirectory() as box:
            for path, source in {**writers, "src/reader.py": 'if line.startswith("task:"):\n    pass  # a `task: x` line\n'
                                 "def f(task: dict):\n    task: dict = {}\n",
                                 "tests/new.test.py": writers["src/new.py"]}.items():
                (Path(box) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(box) / path).write_text(source)
            self.assertEqual(task_writers(Path(box)), set(writers))
        self.assertFalse(any(map(cleans, writers.values())))

    def test_no_second_pattern_reads_a_value(self):
        for path in (REPO / "src").glob("*.ts"):
            self.assertIsNone(re.search(r"vault\S*set\S*\(\\S", path.read_text(encoding="utf-8")), path.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
