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
import unittest.mock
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


SCRIPTED = textwrap.dedent('''
    import json, sys, time
    mode = sys.argv[1]
    if mode == "exit":
        sys.exit(0)
    line = sys.stdin.readline()
    if mode == "silent-exit":
        sys.exit(0)
    if mode == "hang":
        time.sleep(30)
    print(json.dumps({"ok": False, "error": "RuntimeError: " + sys.argv[2]}), flush=True)
    sys.stdin.read()
''')


class SessionFaults(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-fault-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.script = self.tmp / "s.py"
        self.script.write_text(SCRIPTED)

    def client(self, mode, text="x", timeout=30, **kw):
        argv = [sys.executable, str(self.script), mode, text]
        return store_mod.ScriptDbClient(argv, timeout, session_argv=argv, **kw)

    def rows(self, client):
        with client.operation():
            return client.rows({"id": "d"})

    def test_a_session_that_exits_at_once_is_a_store_error(self):
        with self.assertRaisesRegex(store_mod.StoreError, "session lost|ended without a reply"):
            self.rows(self.client("exit"))

    def test_a_session_that_exits_without_a_reply_is_a_store_error(self):
        with self.assertRaisesRegex(store_mod.StoreError, "ended without a reply"):
            self.rows(self.client("silent-exit"))

    def test_a_session_that_never_replies_times_out_and_is_killed(self):
        c = self.client("hang", timeout=0.5)
        with self.assertRaisesRegex(store_mod.StoreError, "no reply within"):
            self.rows(c)
        self.assertIsNone(c._proc)

    def test_a_session_that_cannot_start_falls_back_to_one_process_per_request(self):
        c = store_mod.ScriptDbClient([sys.executable, "-c", "import json;print(json.dumps({'ok':True,'result':[]}))"], 30,
                                     session_argv=[str(self.tmp / "no-such-binary")])
        self.assertEqual(self.rows(c), [])

    def test_ending_a_session_that_will_not_close_kills_it(self):
        class Proc:
            killed = waited = False
            class stdin:
                @staticmethod
                def close():
                    raise OSError("closed")
            def kill(self):
                self.killed = True
            def wait(self, *a):
                self.waited = True
        c = self.client("exit")
        c._proc = Proc()
        proc = c._proc
        c._end_session()
        self.assertTrue(proc.killed and proc.waited)
        self.assertIsNone(c._proc)
        c._end_session()

    def test_a_refusal_without_a_backoff_file_still_stops_with_a_rate_limit(self):
        with self.assertRaises(store_mod.RateLimited):
            self.rows(self.client("reply", "HTTP 429 Too Many Requests"))

    def test_an_unwritable_backoff_record_does_not_hide_the_refusal(self):
        (self.tmp / "file").write_text("x")
        c = self.client("reply", "HTTP 429 Too Many Requests", backoff_path=self.tmp / "file" / "b.json")
        with self.assertRaises(store_mod.RateLimited):
            self.rows(c)

    def test_a_row_text_naming_429_is_not_a_refusal(self):
        for text in ("LookupError: no row 'ask-429'", "GuardFailed: task-429-x: left as is", "no row 'ask-1429'",
                     "ValueError: 4290 rows"):
            with self.subTest(text=text):
                backoff = self.tmp / "b.json"
                c = self.client("reply", text, backoff_path=backoff)
                with self.assertRaises(store_mod.StoreError) as ctx:
                    self.rows(c)
                self.assertNotIsInstance(ctx.exception, store_mod.RateLimited)
                self.assertFalse(backoff.exists())

    def test_every_form_of_refusal_is_one(self):
        for text in ("HTTP 429 Too Many Requests", "status 429", "status code: 429", "429 Too Many Requests",
                     "too many requests"):
            with self.subTest(text=text), self.assertRaises(store_mod.RateLimited):
                self.rows(self.client("reply", text, backoff_path=self.tmp / "b.json"))

    def test_a_success_after_the_wait_clears_the_record(self):
        c = store_mod.ScriptDbClient([sys.executable, "-c", "import json;print(json.dumps({'ok':True,'result':[]}))"], 30,
                                     backoff_path=self.tmp / "b.json")
        (self.tmp / "b.json").write_text(json.dumps({"until": time.time() - 5, "n": 2}))
        self.assertEqual(c.rows({"id": "d"}), [])
        self.assertFalse((self.tmp / "b.json").exists())


FAKE_DOC_CLIENT = textwrap.dedent('''
    import copy, json, os
    from contextlib import asynccontextmanager

    STATE = os.environ["FAKE_STATE"]
    ACCEPT = int(os.environ.get("FAKE_ACCEPT_PUTS", "1000000"))

    class Doc:
        """`database` is this connection's own copy; only the first ACCEPT writes reach the server."""
        def __init__(self):
            d = json.load(open(STATE)) if os.path.exists(STATE) else {"database": {}, "bodies": {}, "settles": 0}
            self.server, self.settles = d, d["settles"]
            self.database, self.bodies = copy.deepcopy(d["database"]), dict(d["bodies"])
            self.accepted = 0

        def row_body(self, db, row):
            return self.bodies.get(db + "|" + row, "")

        async def put_database(self, writes):
            for m, w in writes.items():
                self.database.setdefault(m, {}).update(w)
                if self.accepted < ACCEPT:
                    self.server["database"].setdefault(m, {}).update(w)
            self.accepted += 1

        async def put_row_body(self, db, row, body):
            self.bodies[db + "|" + row] = body
            if self.accepted < ACCEPT:
                self.server["bodies"][db + "|" + row] = body
            self.accepted += 1

        async def settle(self, sec):
            self.settles += 1
            self.server["settles"] = self.settles
            json.dump(self.server, open(STATE, "w"))
            if self.settles == int(os.environ.get("FAKE_DIE_AT", "0")):
                os._exit(3)

    @asynccontextmanager
    async def open_room_collab(url, room, token, kind="doc"):
        n = int(open(STATE + ".opens").read()) if os.path.exists(STATE + ".opens") else 0
        open(STATE + ".opens", "w").write(str(n + 1))
        if n + 1 == int(os.environ.get("FAKE_REFUSE_OPEN", "0")):
            raise RuntimeError("HTTP 429 Too Many Requests Retry-After: 90")
        yield Doc()
''')


class FakeRoom(unittest.TestCase):
    """A room database kept in a file, served by the real adapter; one fake open per process."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-room-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.scripts = self.tmp / "scripts"
        self.scripts.mkdir()
        (self.scripts / "room_collab.py").write_text(CAP)
        (self.scripts / "room_collab_client.py").write_text(FAKE_DOC_CLIENT)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.state = self.tmp / "state.json"
        self.env = {"FAKE_STATE": str(self.state)}
        patch = unittest.mock.patch.dict("os.environ", self.env)
        patch.start()
        self.addCleanup(patch.stop)
        argv = [sys.executable, str(ADAPTER), "serve", "--room", "!r:test.invalid", "--user-id", "@a:test.invalid",
                "--skill-scripts", str(self.scripts), "--collab-url", "http://127.0.0.1:1/"]
        self.backoff = self.tmp / "backoff.json"
        self.client = store_mod.ScriptDbClient(argv, 60, session_argv=argv + ["--session"], backoff_path=self.backoff)
        self.store = store_mod.RoomDbStore(self.client, host="h", lock=self.tmp / "db.lock")

    def question(self, n):
        return {"ask_id": f"ask-{n}", "question": f"q {n}", "context": None, "asked_at": 1.0, "default_action": None,
                "reason": None, "options": [], "priority": "Medium", "asked_by": None}

    def test_a_session_that_dies_halfway_through_the_closes_loses_none(self):
        ids = [f"ask-{n}" for n in range(10)]
        with self.store.operation():
            for i in ids:
                self.store.insert_raw(i, "q", "body")
        held = outbox_mod.Outbox(self.ws)
        for i in ids:
            held.close(i, "Answered")
        settles = json.loads(self.state.read_text())["settles"]
        unittest.mock.patch.dict("os.environ", {"FAKE_DIE_AT": str(settles + 9)}).start()
        with self.store.operation():
            closed, errors = store_mod.Outbox(self.ws).replay_closes(self.store)
        left = set(held.closes())
        self.assertTrue(errors, "the death is reported")
        self.assertEqual(set(closed) | left, set(ids))
        self.assertTrue(left, "the close that was in flight keeps its record")
        unittest.mock.patch.dict("os.environ", {"FAKE_DIE_AT": "0"}).start()
        with self.store.operation():
            again, errors = store_mod.Outbox(self.ws).replay_closes(self.store)
        self.assertEqual((set(again) | set(closed), held.closes(), errors), (set(ids), {}, []))
        self.assertEqual(self.server_closed(), sorted(ids))

    def seed(self, n=4):
        ids = [f"ask-{i}" for i in range(n)]
        with self.store.operation():
            for i in ids:
                self.store.insert_raw(i, "q", "body")
        held = outbox_mod.Outbox(self.ws)
        for i in ids:
            held.close(i, "Answered")
        return ids, held

    def server_closed(self):
        cells = json.loads(self.state.read_text())["database"].get("cells", {})
        return sorted(cells[k.rsplit("|", 1)[0] + "|ask_id"]["v"] for k, v in cells.items() if k.endswith("|closed") and v)

    def run_with_a_simulated_second_per_write(self, steps, per_write=1.0):
        """`steps` runs of one operation each; a guarded write or a filed row costs `per_write` seconds."""
        clock = [1000.0]
        real_call = store_mod.ScriptDbClient._call

        def call(client, req):
            if req["op"] in ("guarded", "add_row"):
                clock[0] += per_write
            return real_call(client, req)
        out = []
        with unittest.mock.patch.object(store_mod.time, "monotonic", lambda: clock[0]), \
                unittest.mock.patch.object(store_mod.ScriptDbClient, "_call", call):
            for step in steps:
                with self.store.operation():
                    out.append(step())
        return out

    def test_a_hundred_closes_at_a_second_each_all_finish_over_a_few_runs(self):
        ids, held = self.seed(100)
        runs = []
        for _ in range(4):
            (closed, errors), = self.run_with_a_simulated_second_per_write(
                [lambda: store_mod.Outbox(self.ws).replay_closes(self.store)])
            runs.append((len(closed), len(held.closes())))
            if not held.closes():
                break
        self.assertTrue(all(c > 0 for c, _ in runs), runs)
        self.assertLessEqual(len(runs), 3, runs)
        self.assertEqual(held.closes(), {})
        self.assertEqual(self.server_closed(), sorted(ids))

    def test_a_run_never_spends_more_than_two_thirds_of_its_time_writing(self):
        ids, held = self.seed(100)
        (closed, errors), = self.run_with_a_simulated_second_per_write(
            [lambda: store_mod.Outbox(self.ws).replay_closes(self.store)])
        self.assertTrue(30 <= len(closed) <= 61, len(closed))
        self.assertEqual(len(closed) + len(held.closes()), 100)
        self.assertTrue(any("wait for the next run" in e for e in errors))

    def test_new_questions_at_a_second_each_all_get_filed_over_a_few_runs(self):
        held = store_mod.Outbox(self.ws)
        for n in range(100):
            held.save(store_mod.Question.from_dict(self.question(n)), "sent")
        runs = 0
        while held.entries() and runs < 4:
            runs += 1
            (flushed, errors), = self.run_with_a_simulated_second_per_write([lambda: held.flush(self.store)])
            self.assertTrue(flushed, "every run makes progress")
        self.assertEqual((held.entries(), runs <= 3), ([], True))

    def test_a_server_that_ignores_the_writes_gets_no_record_deleted(self):
        ids, held = self.seed()
        unittest.mock.patch.dict("os.environ", {"FAKE_ACCEPT_PUTS": "0"}).start()
        with self.store.operation():
            closed, errors = store_mod.Outbox(self.ws).replay_closes(self.store)
        self.assertEqual((closed, self.server_closed(), set(held.closes())), ([], [], set(ids)))
        self.assertEqual(len(errors), 4)

    def test_a_server_that_takes_one_of_four_writes_gets_one_record_deleted(self):
        ids, held = self.seed()
        unittest.mock.patch.dict("os.environ", {"FAKE_ACCEPT_PUTS": "1"}).start()
        with self.store.operation():
            closed, errors = store_mod.Outbox(self.ws).replay_closes(self.store)
        self.assertEqual(closed, ["ask-0"])
        self.assertEqual(self.server_closed(), ["ask-0"])
        self.assertEqual(set(held.closes()), {"ask-1", "ask-2", "ask-3"})

    def test_a_refused_confirming_connection_keeps_every_record(self):
        ids, held = self.seed()
        opens = int((self.state.parent / "state.json.opens").read_text())
        unittest.mock.patch.dict("os.environ", {"FAKE_REFUSE_OPEN": str(opens + 2)}).start()
        with self.store.operation():
            closed, errors = store_mod.Outbox(self.ws).replay_closes(self.store)
        self.assertEqual((closed, set(held.closes())), ([], set(ids)))
        self.assertEqual(self.server_closed(), ids, "the writes themselves landed")
        self.assertTrue(self.backoff.exists())
        self.assertTrue(all("429" in e for e in errors))

    def test_a_new_question_the_server_ignores_stays_held(self):
        held = store_mod.Outbox(self.ws)
        held.save(store_mod.Question.from_dict(self.question(1)), "sent")
        unittest.mock.patch.dict("os.environ", {"FAKE_ACCEPT_PUTS": "0"}).start()
        with self.store.operation():
            flushed, errors = held.flush(self.store)
        self.assertEqual((flushed, [e["ask_id"] for e in held.entries()]), ([], ["ask-1"]))
        self.assertTrue(errors)

    def test_a_new_question_whose_confirming_connection_is_refused_stays_held(self):
        held = store_mod.Outbox(self.ws)
        held.save(store_mod.Question.from_dict(self.question(1)), "sent")
        unittest.mock.patch.dict("os.environ", {"FAKE_REFUSE_OPEN": "2"}).start()
        with self.store.operation():
            flushed, errors = held.flush(self.store)
        self.assertEqual((flushed, [e["ask_id"] for e in held.entries()]), ([], ["ask-1"]))
        self.assertTrue(self.backoff.exists())

    def test_a_question_whose_write_is_refused_stops_the_flush(self):
        held = store_mod.Outbox(self.ws)
        for n in (1, 2, 3):
            held.save(store_mod.Question.from_dict(self.question(n)), "sent")
        unittest.mock.patch.dict("os.environ", {"FAKE_REFUSE_OPEN": "1"}).start()
        with self.store.operation():
            flushed, errors = held.flush(self.store)
        self.assertEqual((flushed, len(held.entries()), len(errors)), ([], 3, 1))

    def test_a_question_asked_during_the_wait_is_filed_after_it(self):
        self.backoff.write_text(json.dumps({"until": time.time() + 600, "n": 1}))
        held = store_mod.Outbox(self.ws)
        held.save(store_mod.Question.from_dict(self.question(1)), "sent")
        with self.store.operation():
            out = store_mod.reconcile_pending(self.store, self.ws, "h")
        self.assertEqual(out["flushed"], [])
        self.assertTrue(out["errors"])
        self.assertEqual([e["ask_id"] for e in held.entries()], ["ask-1"], "still held, not lost")
        self.assertFalse(self.state.exists(), "no connection was made during the wait")
        self.backoff.write_text(json.dumps({"until": time.time() - 1, "n": 1}))
        with self.store.operation():
            out = store_mod.reconcile_pending(self.store, self.ws, "h")
        self.assertEqual(out["flushed"], ["ask-1"])
        self.assertEqual(held.entries(), [])
        self.assertFalse(self.backoff.exists())

    def test_the_session_serves_bad_lines_and_a_failed_open_in_process(self):
        import io
        import contextlib
        adapter = importlib.import_module("pending_questions_room_db")
        rows = json.dumps({"op": "rows", "schema": {"id": "pendingq", "name": "P", "props": [], "views": []}})
        for k in [m for m in sys.modules if m in ("room_collab", "room_collab_client")]:
            del sys.modules[k]
        self.addCleanup(lambda: [sys.modules.pop(k, None) for k in ("room_collab", "room_collab_client")])
        out = io.StringIO()
        argv = ["serve", "--session", "--room", "!r:test.invalid", "--user-id", "@a:test.invalid",
                "--skill-scripts", str(self.scripts), "--collab-url", "http://127.0.0.1:1/"]
        with unittest.mock.patch("sys.stdin", io.StringIO(rows + "\nnot json\n")), contextlib.redirect_stdout(out):
            self.assertEqual(adapter.main(argv), 0)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(replies[0], {"ok": True, "result": []})
        self.assertFalse(replies[1]["ok"])
        (self.scripts / "room_collab_client.py").write_text(CLIENT)
        for k in ("room_collab", "room_collab_client"):
            sys.modules.pop(k, None)
        out = io.StringIO()
        with unittest.mock.patch("sys.stdin", io.StringIO(rows + "\n" + rows + "\n")), contextlib.redirect_stdout(out):
            adapter.main(argv)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertTrue(all(not r["ok"] for r in replies))
        self.assertEqual(replies[0], replies[1])


if __name__ == "__main__":
    unittest.main()
