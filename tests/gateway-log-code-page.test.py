#!/usr/bin/env python3
"""A log line the output can't write never keeps a message from the agent: the real bridge, its output in code page
1252, is served a message with a file."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env  # noqa: E402
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
gw, _READS = isolate_then_import()

PKG = Path(__file__).resolve().parent.parent / "packages" / "ag2-sparrow"
TID = "task-LOGPAGE1"
START = "import sys; sys.argv = ['bridge']; from ag2_sparrow import remote_gateway_bridge as b; b.run()"
# An output that refuses everything, as one on a full disk does.
BROKEN = """import io, sys
class Full(io.StringIO):
    errors = "strict"
    def refuse(self, *a, **k):
        raise OSError(28, "No space left on device")
    write = flush = reconfigure = refuse
sys.stdout = Full()
""" + START


class Relay(BaseHTTPRequestHandler):
    """Serves one message with a file until it is acknowledged, as the broker does."""
    def log_message(self, *a):
        pass

    def answer(self, body: bytes, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        seen = self.server.seen
        if self.path.startswith("/v1/media/"):
            seen["files"] += 1
            return self.answer(b"0123456789")
        if not self.path.startswith("/v1/tasks"):
            return self.answer(b"{}", 404)
        if seen["acks"]:
            seen["polls after ack"] += 1
            time.sleep(0.2)
            return self.answer(b'{"tasks": []}')
        marker = f"[{gw.MEDIA_MARKER_TAG}: {self.server.base}/v1/media/hs/id mime=application/pdf name=report.pdf size=10 kind=m.file]"
        seen["served"] += 1
        time.sleep(0.2)
        self.answer(json.dumps({"tasks": [{
            "id": TID, "timestamp": "2026-12-27T00:00:00Z", "task": marker + " what does it say?", "source": "remote-gateway",
            "channel_id": "!room:relay.example", "user_id": "@owner:relay.example", "access_tier": "owner",
            "priority": "normal"}]}).encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == f"/v1/tasks/{TID}/ack":
            self.server.seen["acks"] += 1
        self.answer(b"{}")


class LogCodePage(unittest.TestCase):
    def test_a_message_with_a_file_reaches_the_agent_once_when_the_log_cannot_write_its_line(self):
        self.assertIn("fetched media \\u2192 ", self.said_after_one_delivery("home"))

    def test_the_bridge_serves_a_user_whose_name_the_code_page_lacks(self):
        self.assertIn("\\u4e2d\\u6587", self.said_after_one_delivery("\u4e2d\u6587"))

    def test_a_bridge_whose_output_refuses_everything_still_takes_the_message(self):
        self.assertNotIn("Traceback", self.said_after_one_delivery("home", BROKEN))

    def said_after_one_delivery(self, user: str, start: str = START) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        server.handle_error = lambda *a: None     # the bridge is ended while it polls
        server.base = f"http://127.0.0.1:{server.server_port}"
        server.seen = seen = {"served": 0, "files": 0, "acks": 0, "polls after ack": 0}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / user
        work = home / "work"
        work.mkdir(parents=True)
        for done in (".notes-migrated", ".build_log-migrated"):
            (work / done).touch()
        env = hermetic_env(home, PYTHONPATH=str(PKG), PYTHONIOENCODING="cp1252", PYTHONUTF8="0",
                           SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(work), SUTANDO_SUPERVISED="1",
                           REMOTE_TASK_URL=server.base, REMOTE_TASK_TOKEN="made-up",
                           REMOTE_TASK_PROVIDER="remote-gateway", REMOTE_TASK_TIER="owner",
                           CLAUDE_CONFIG_DIR=str(home / "claude"), AGENT_CONNECT_TASK_DIR=str(work / "tasks"),
                           AGENT_CONNECT_RESULT_DIR=str(work / "results"), AGENT_CONNECT_STATE_DIR=str(work / "state"))
        out = home / "bridge.log"
        with open(out, "wb") as log:
            child = subprocess.Popen([sys.executable, "-c", start], cwd=work, env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + 40
            while time.monotonic() < end and child.poll() is None and seen["served"] < 4 and seen["polls after ack"] < 3:
                time.sleep(0.05)
        finally:
            child.kill()
            child.wait(10)
        said = out.read_text(encoding="cp1252", errors="replace")
        self.assertEqual((seen["files"], seen["acks"]), (1, 1), said[-3000:])
        tasks = [p for p in work.glob("tasks/**/*.txt") if p.name.startswith(TID)]
        self.assertEqual(len(tasks), 1, said[-3000:])
        self.assertIn("File attached", tasks[0].read_text(encoding="utf-8"))
        return said

    def test_only_an_output_that_would_raise_is_changed(self):
        for errors in ("strict", "surrogateescape", "replace"):
            with self.subTest(errors), mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), "cp1252", errors)):
                gw._escape_unprintable_output()
                self.assertEqual(sys.stdout.errors, "backslashreplace" if errors == "strict" else errors)
        with mock.patch.object(sys, "stdout", io.StringIO()):
            gw._escape_unprintable_output()

    def test_it_is_set_before_the_bridge_can_end_or_log(self):
        with mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO(), "cp1252")), mock.patch.object(gw, "TOKEN", ""), \
                mock.patch.object(gw.gateway_instance, "install_scrubbing_excepthooks"):
            self.assertRaises(SystemExit, gw.main)
            self.assertEqual(sys.stdout.errors, "backslashreplace")

    def test_an_output_that_cannot_be_changed_does_not_end_the_start(self):
        closed = io.TextIOWrapper(io.BytesIO(), "cp1252")
        closed.close()
        full = mock.Mock(errors="strict", reconfigure=mock.Mock(side_effect=OSError(28, "No space left on device")))
        for out in (closed, full):
            with self.subTest(out), mock.patch.object(sys, "stdout", out):
                gw._escape_unprintable_output()

    def test_a_line_that_cannot_be_written_stops_nothing(self):
        for broken in (OSError(28, "No space left on device"), ValueError("I/O operation on closed file")):
            with self.subTest(broken), mock.patch.object(gw, "print", side_effect=broken, create=True), \
                    mock.patch.object(gw, "_append_log_file") as kept:
                gw._log("a line")
                kept.assert_called_once_with("[remote-gateway-bridge] a line")


if __name__ == "__main__":
    unittest.main()
