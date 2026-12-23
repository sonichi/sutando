#!/usr/bin/env python3
"""Held closes against a room database that answers 429: one connection per run, the run stops
at the first refusal, no close record is lost, and the next try waits (Retry-After honored).
The server is a real local HTTP server that counts connection attempts and always refuses."""

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import http.server
import importlib
import json
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ADAPTER = REPO / "skills" / "pending-questions" / "scripts" / "pending_questions_room_db.py"
sys.path[:0] = [str(REPO / "src"), str(ADAPTER.parent)]
store_mod = importlib.import_module("pending_questions_store")
outbox_mod = importlib.import_module("pending_questions_outbox")

CAP = textwrap.dedent('''
    class RoomDocError(Exception):
        pass
    def resolve_url(explicit):
        return explicit
    def resolve_token(explicit):
        return explicit or "t"
''')
CLIENT = textwrap.dedent('''
    import urllib.request, urllib.error
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def open_room_collab(url, room, token, kind="doc"):
        try:
            urllib.request.urlopen(url)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code} {e.reason} Retry-After: {e.headers.get('Retry-After')}")
        yield None
''')


class Refusing(http.server.BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        self.send_response(429, "Too Many Requests")
        if self.server.retry_after:
            self.send_header("Retry-After", str(self.server.retry_after))
        self.end_headers()

    def log_message(self, *a):
        pass


class RateLimit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-429-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        (scripts / "room_collab.py").write_text(CAP)
        (scripts / "room_collab_client.py").write_text(CLIENT)
        Refusing.hits = 0
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Refusing)
        self.server.retry_after = 0
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        argv = [sys.executable, str(ADAPTER), "serve", "--room", "!r:test.invalid", "--user-id", "@a:test.invalid",
                "--skill-scripts", str(scripts), "--collab-url", f"http://127.0.0.1:{self.server.server_port}/"]
        self.backoff = self.tmp / "backoff.json"
        self.client = store_mod.ScriptDbClient(argv, 30, session_argv=argv + ["--session"], backoff_path=self.backoff)
        self.store = store_mod.RoomDbStore(self.client, host="h", lock=self.tmp / "db.lock")
        self.held = outbox_mod.Outbox(self.tmp)
        for n in range(40):
            self.held.close(f"ask{n}", "Answered")

    def replay(self):
        return store_mod.Outbox(self.tmp).replay_closes(self.store)

    def test_one_connection_then_stop_with_nothing_lost(self):
        with self.store.operation():
            closed, errors = self.replay()
        self.assertEqual(Refusing.hits, 1)
        self.assertEqual(closed, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("429", errors[0])
        self.assertEqual(len(self.held.closes()), 40)

    def test_without_a_session_the_stop_still_holds(self):
        closed, errors = self.replay()
        self.assertEqual((Refusing.hits, len(errors), len(self.held.closes())), (1, 1, 40))

    def test_the_next_run_makes_no_connection_until_the_wait_has_passed(self):
        self.server.retry_after = 1200
        with self.store.operation():
            self.replay()
        until = json.loads(self.backoff.read_text())["until"]
        self.assertGreaterEqual(until - time.time(), 1190)
        with self.store.operation():
            _, errors = self.replay()
        self.assertEqual(Refusing.hits, 1)
        self.assertIn("rate limited", errors[0])
        self.assertEqual(len(self.held.closes()), 40)
        self.backoff.write_text(json.dumps({"until": time.time() - 1, "n": 1}))
        with self.store.operation():
            self.replay()
        self.assertEqual(Refusing.hits, 2)
        self.assertGreater(json.loads(self.backoff.read_text())["n"], 1)

    def test_without_retry_after_the_wait_grows_each_refusal(self):
        waits = []
        for _ in range(3):
            self.backoff.write_text(json.dumps({"until": 0, "n": json.loads(self.backoff.read_text())["n"]})) \
                if self.backoff.exists() else None
            self.replay()
            rec = json.loads(self.backoff.read_text())
            waits.append(rec["until"] - time.time())
        self.assertTrue(300 - 5 <= waits[0] <= 300 + 5 and waits[1] > 550 and waits[2] > 1150, waits)


class Session(unittest.TestCase):
    def test_a_session_serves_every_request_from_one_process(self):
        tmp = Path(tempfile.mkdtemp(prefix="pq-sess-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        starts = tmp / "starts"
        script = tmp / "srv.py"
        script.write_text(textwrap.dedent(f'''
            import json, sys
            open({str(starts)!r}, "a").write("x")
            if "--session" in sys.argv:
                for line in sys.stdin:
                    print(json.dumps({{"ok": True, "result": []}}), flush=True)
            else:
                sys.stdin.read()
                print(json.dumps({{"ok": True, "result": []}}))
        '''))
        argv = [sys.executable, str(script)]
        client = store_mod.ScriptDbClient(argv, 30, session_argv=argv + ["--session"])
        schema = {"id": "d"}
        with client.operation():
            with client.operation():
                for _ in range(5):
                    self.assertEqual(client.rows(schema), [])
        self.assertEqual(starts.read_text(), "x")
        for _ in range(3):
            client.rows(schema)
        self.assertEqual(starts.read_text(), "xxxx")


if __name__ == "__main__":
    unittest.main()
