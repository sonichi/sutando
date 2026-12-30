#!/usr/bin/env python3
"""A message to a room whose id names no server (`!` + 43 characters) is posted, once, by the one lane that serves it.

The production loader (`src/remote-gateway-bridge.py`) drains a scratch results folder against a fake gateway:

- the only connection posts it; with several, the primary does and a secondary leaves it, but for a secondary's
  own checked owner DM, which only that secondary posts to;
- a room that refuses the agent ends as any refused post does: parked, with a log line;
- a file older than a day that was never tried is set aside with a log line, one already tried is not;
- a voice result still needs the agent and its owner in the room;
- an address of another bridge, or one that only looks like such a room, is never taken as one;
- a task that came from such a room is queued with it, and its reply goes back with that task.

Run: python3 tests/gateway-bare-room-post.test.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "remote-gateway-bridge.py"
sys.path.insert(0, str(REPO / "src"))
import connections as C  # noqa: E402
import proactive_routing as routing  # noqa: E402

AGENT, OWNER = "@agent:alpha-fixture.net", "@owner:alpha-fixture.net"
BARE = "!" + "Ab3_-" * 8 + "xyz"
NAMED = "!room:alpha-fixture.net"
DAY = 24 * 3600


def row(name, primary=False, **extra):
    return {"server": f"{name}-fixture.net", "instance": name, "gateway_url": f"https://{name}-fixture.net/relay",
            "token_ref": C.token_ref_for(name), "primary": primary, "added_by": "env", "verified": True,
            "added_at": "2026-10-01T00:00:00Z", "server_source": "identity",
            "agent_mxid": f"@agent:{name}-fixture.net", **extra}


class Drain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        for d in ("results", "state", "logs", "cfg"):
            (self.ws / d).mkdir()
        self.posts, self.logs, self.members, self.refuse = [], [], [AGENT, OWNER], False

    def lane(self, instance="", rows=None):
        if rows is not None:
            C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))
        env = hermetic_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), CLAUDE_CONFIG_DIR=str(self.ws / "cfg"),
                           REMOTE_TASK_URL="http://127.0.0.1:9", REMOTE_TASK_TOKEN="fake-token-0000",
                           REMOTE_PROACTIVE_ROOM="", AGENT_MXID=AGENT, GATEWAY_INSTANCE=instance)
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        name = f"rgb_bare_{time.monotonic_ns()}"
        spec = importlib.util.spec_from_file_location(name, SRC)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        self.addCleanup(sys.modules.pop, name, None)
        spec.loader.exec_module(mod)
        mod._req, mod._log = self.req, self.logs.append
        return mod

    def req(self, method, path, payload=None, **_kw):
        op = (payload or {}).get("op")
        if path == "/v1/agents":
            return {"agents": [{"id": AGENT, "owner": OWNER}]}
        if op == "members":
            return {"members": [{"user_id": m} for m in self.members]}
        if op == "message":
            self.posts.append((payload["room_id"], payload["body"]))
            if self.refuse:
                raise urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(
                    b'{"error": "send failed: sender is not in this room (HTTP 403)", "posted": false, "reason": "not_in_room"}'))
        return {"ok": True, "event_id": "$sent:alpha-fixture.net"}

    def queue(self, target=BARE, name="proactive-1800000001.txt", age=0.0):
        f = self.ws / "results" / name
        f.write_text(f"[channel: {target}]\nhello")
        os.utime(f, (time.time() - age,) * 2)
        return f

    def clock(self, mod):
        """The time the outbox schedules retries by, for a caller to move."""
        now = [time.time()]
        mod._delivery_core("proactive").backend.clock = lambda: now[0]
        return now

    def said(self, text):
        return [line for line in self.logs if text in line]

    def test_the_only_connection_posts_it(self):
        for instance, rows in (("", None), ("alpha", [row("alpha")]), ("alpha", [row("alpha", primary=True)])):
            with self.subTest(instance=instance, rows=rows):
                self.posts.clear()
                f, mod = self.queue(), self.lane(instance, rows)
                f.write_text(f"[channel: {BARE}]\nhello {instance} {len(rows or [])} {bool(rows and rows[0]['primary'])}")
                mod._post_proactive()
                mod._post_proactive()
                self.assertEqual([room for room, _ in self.posts], [BARE])
                self.assertFalse(f.exists())

    def test_with_several_connections_only_the_primary_posts_it(self):
        rows = [row("alpha", primary=True), row("beta")]
        f = self.queue()
        self.lane("beta", rows)._post_proactive()
        self.assertEqual(self.posts, [])
        self.assertTrue(f.exists())
        self.assertTrue(self.said("which another connection serves"))
        self.lane("alpha")._post_proactive()
        self.assertEqual(self.posts, [(BARE, "hello")])

    def test_a_secondarys_own_owner_dm_is_posted_to_by_that_secondary_alone(self):
        rows = [row("beta", primary=True), row("alpha")]
        second = self.lane("alpha", rows)
        for name in ("proactive-1800000001.txt", "proactive-owner-mention-task-1.ag2space.txt"):
            with self.subTest(name):
                second._routing_file().write_text(json.dumps(second._routing_record(AGENT, second.URL, BARE, private=True)))
                self.posts.clear()
                f = self.queue(name=name)
                primary = self.lane("beta", rows)
                primary._post_proactive()
                self.assertEqual((self.posts, f.exists()), ([], True), "the primary is another agent")
                second = self.lane("alpha", rows)
                second._post_proactive()
                second._post_proactive()
                self.assertEqual(([room for room, _ in self.posts], f.exists()), ([BARE], False))

    def test_a_pool_workers_note_goes_from_its_own_lane_not_the_primary(self):
        worker = "a" * 32
        rows = [row("alpha", primary=True, owner_mxid=OWNER), row("beta", worker=worker, owner_mxid=OWNER)]
        f = self.queue(name=f"proactive-1800000001.by-{worker}.txt")
        self.lane("alpha", rows)._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], True))
        self.lane("beta")._post_proactive()
        self.assertEqual(self.posts, [(BARE, "hello")])

    def test_only_the_lane_that_serves_it_may_post_and_a_producer_cannot_tell_which(self):
        destination, body = self.lane()._delivery_destination, f"[channel: {BARE}]\nhi"
        self.assertEqual(destination.route(body), ("send", BARE, "hi"))
        self.assertEqual(destination.route(f"[channel: {BARE}x]\nhi"), ("foreign", None, ""))
        for own in ("alpha-fixture.net", ""):
            self.assertIsNone(destination.drain_room(body, own))
            for serves in (True, False):
                self.assertIs(destination.deliverable_here(BARE, own, lambda room: serves), serves)

    def test_a_host_that_cannot_say_which_connection_serves_it_leaves_it(self):
        f, mod = self.queue(), self.lane()

        def broken(room):
            raise OSError("record unreadable")
        mod.SERVES_BARE_ROOM = broken
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], True))
        self.assertTrue(self.said("could not tell which connection serves"))
        mod.SERVES_BARE_ROOM = None  # the package alone: the bridge that owns unaddressed nudges
        mod.OWNS_UNADDRESSED = None
        mod._post_proactive()
        self.assertEqual(self.posts, [(BARE, "hello")])

    def test_a_room_that_refuses_the_agent_parks_the_message_with_a_log_line(self):
        self.refuse = True
        f, mod = self.queue(), self.lane()
        now = self.clock(mod)
        with mock.patch("time.time", lambda: now[0]):
            for _ in range(12):
                mod._post_proactive()
                now[0] += 60
        self.assertEqual(len(self.posts), 5, "the room-refusal budget")
        self.assertFalse(f.exists())
        self.assertEqual(len(list((self.ws / "results" / "undelivered").glob("proactive-1800000001*"))), 1)
        self.assertEqual(len(self.said("PARKED to undelivered/ (permanent-refusal")), 1)

    def test_an_old_file_never_tried_is_set_aside_not_posted(self):
        old, fresh = self.queue(age=DAY + 60), self.queue(name="proactive-1800000002.txt", age=DAY - 3600)
        named = self.queue(NAMED, name="proactive-1800000003.txt", age=20 * DAY)
        self.lane()._post_proactive()
        self.assertEqual(sorted(room for room, _ in self.posts), sorted([BARE, NAMED]))
        self.assertFalse(old.exists() or fresh.exists() or named.exists())
        self.assertEqual(len(list((self.ws / "results" / "undelivered").glob("proactive-1800000001*"))), 1)
        self.assertEqual(len(self.said("proactive-1800000001.txt NOT sent")), 1)

    def test_a_file_already_tried_keeps_its_retries_past_a_day(self):
        self.refuse = True
        self.queue(age=DAY - 60)
        mod = self.lane()
        now = self.clock(mod)
        with mock.patch("time.time", lambda: now[0]):
            mod._post_proactive()
            self.refuse = False
            now[0] += 300
            mod._post_proactive()
        self.assertEqual(len(self.posts), 2)
        self.assertFalse(self.said("NOT sent"))

    def expired(self, body="hello"):
        """A file two days old, its lane, and the outbox item that lane would send it as."""
        f, mod = self.queue(), self.lane()
        f.write_text(f"[channel: {BARE}]\n{body}")
        os.utime(f, (time.time() - 2 * DAY,) * 2)
        payload = json.dumps({"room_id": BARE, "body": body}, sort_keys=True).encode()
        return f, mod, mod._delivery_core("proactive").backend, mod._proactive_item_id(f.stem, body), payload

    def parked(self, backend, item):
        got = self.read(backend, item)
        return got.get("status"), got.get("reason")

    def read(self, backend, item):
        from ag2_sparrow.outbox import read_item
        return read_item(backend.root, item) or {}

    def test_a_queued_record_with_no_attempt_is_not_a_try(self):
        """A bridge that stopped after writing the item and before sending it."""
        f, mod, backend, item, payload = self.expired()
        backend.publish(item, payload)
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], False))
        self.assertEqual(self.parked(backend, item), ("PARKED", "too-old"))
        self.assertEqual(len(self.said("NOT sent")), 1)

    def test_another_bodys_send_under_the_same_name_is_not_this_ones_try(self):
        f, mod, backend, item, _ = self.expired()
        other = mod._proactive_item_id(f.stem, "an earlier body")
        backend.publish(other, b'{"room_id": "x", "body": "an earlier body"}')
        backend.complete(backend.claim(other, "w"), mod.CoreDeliveryOutcome.NOT_DELIVERED)
        self.assertEqual(self.read(backend, other)["attempts"], 1)
        mod._post_proactive()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.parked(backend, item), ("PARKED", "too-old"))

    def test_a_send_that_was_interrupted_is_settled_as_uncertain_not_as_old(self):
        f, mod, backend, item, payload = self.expired()
        backend.publish(item, payload)
        token = backend.claim(item, "w")
        backend.mark_dispatching(token)
        backend.release(token)
        mod._post_proactive()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.parked(backend, item), ("PARKED", "outcome-unknown"))

    def test_an_item_a_claim_still_holds_waits_and_is_set_aside_later(self):
        f, mod, backend, item, payload = self.expired()
        backend.publish(item, payload)
        token = backend.claim(item, "w")
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], True))
        self.assertTrue(self.said("still claimed"))
        backend.release(token)
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], False))

    def test_the_logged_command_sends_one_that_was_set_aside_and_copying_it_back_does_not(self):
        f, mod, *_ = self.expired()
        mod._post_proactive()
        (kept,) = (self.ws / "results" / "undelivered").glob("proactive-1800000001*")
        f.write_text(kept.read_text())  # a copy, with today's date
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], False))
        (line,) = self.said("NOT sent")[-1:]
        self.assertIn("moving or copying the file back does not", line)
        root = f"--root {shlex.quote(str(mod._proactive_outbox_root()))}"
        argv = re.sub(r'--root (?:"[^"]*"\S*|\S+)', lambda _m: root, line.split("does not): python3 ")[1])
        done = subprocess.run([sys.executable, *shlex.split(argv)], cwd=REPO, capture_output=True, text=True,
                              env=hermetic_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), HOME=str(self.ws)))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(f.exists(), "the command puts the file back")
        mod._post_proactive()
        self.assertEqual(self.posts, [(BARE, "hello")])

    def test_a_file_that_vanished_is_not_judged_by_age(self):
        mod = self.lane()
        self.assertFalse(mod._bare_room_expired(self.ws / "gone", {"status": "READY"}))

    def test_a_voice_result_waits_until_the_agent_and_its_owner_are_in_the_room(self):
        name = "proactive-result-task-1800000001000-1800000001.to-ag2space.txt"
        self.members = [AGENT]
        f, mod = self.queue(name=name), self.lane()
        mod._post_proactive()
        self.assertEqual((self.posts, f.exists()), ([], True))
        self.members = [AGENT, OWNER]
        mod.VOICE_ROOM_VERIFIER._cache.clear()
        mod._post_proactive()
        self.assertEqual(self.posts, [(BARE, "hello")])

    def test_another_bridges_address_is_never_taken_as_a_room(self):
        activity = self.ws / "state" / "last-owner-activity.json"
        activity.write_text(json.dumps({"ts": int(time.time()), "channel": "ag2space", "summary": "t"}))
        mod = self.lane()
        others = {"1530802402603700415": "discord", "C0123ABCD": "slack", "D01ABCDEF": "slack",
                  "-1001234567890": None, "123456789": None, "@somebody": None, BARE[1:]: None, "#" + BARE[1:]: None,
                  BARE + "x": None, BARE[:-1]: None, "!" + "A" * 42 + "=": None, "!" + "A" * 42 + ".": None}
        for n, (target, kind) in enumerate(others.items()):
            with self.subTest(target=target):
                self.assertEqual(routing.target_channel_kind(target), kind)
                f = self.queue(target, name=f"proactive-18000001{n:02d}.txt")
                mod._post_proactive()
                self.assertTrue(f.exists(), "left where it is, for its own bridge")
        self.assertEqual(self.posts, [])

    def test_the_other_bridges_leave_such_a_room_to_the_gateway(self):
        activity, body = self.ws / "state" / "a.json", f"[channel: {BARE}]\nhello"
        for channel in ("discord", "slack", "telegram"):
            activity.write_text(json.dumps({"ts": int(time.time()), "channel": channel, "summary": "t"}))
            self.assertFalse(routing.should_claim_proactive_peeked("proactive-1.txt", body, activity, channel), channel)
            self.assertFalse(routing.body_claimable_by(body, channel), channel)


class TaskFromSuchARoom(unittest.TestCase):
    """The real bridge process: the gateway serves one task from the room; the core answers it."""

    def test_the_task_names_its_room_and_the_reply_goes_back_with_the_task(self):
        served, answers, room_posts = [], [], []
        task = {"id": "task-1800000001000", "task": "hello from the room", "channel_id": BARE, "source_room_id": BARE,
                "source_message_id": "$ask:alpha-fixture.net", "user_id": OWNER, "source": "ag2space",
                "access_tier": "owner", "room_name": "a room"}

        class Gateway(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, obj):
                body = json.dumps(obj).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self):
                if self.path.startswith("/v1/agents"):
                    return self.answer({"agents": [{"id": AGENT, "owner": OWNER}]})
                if self.path.startswith("/v1/tasks"):
                    first, _ = not served, served.append(1)
                    time.sleep(0.2)
                    return self.answer({"tasks": [task] if first else []})
                return self.answer({"ok": True})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if "result" in self.path:
                    answers.append((self.path, payload))
                if payload.get("op") == "message":
                    room_posts.append(payload)
                return self.answer({"ok": True, "event_id": "$sent:alpha-fixture.net"})

            do_PUT = do_POST

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            (ws / "results").mkdir(parents=True)
            env = hermetic_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws), HOME=tmp, AGENT_MXID=AGENT,
                               CLAUDE_CONFIG_DIR=str(Path(tmp) / "cfg"), REMOTE_TASK_TOKEN="fake-token-0000",
                               REMOTE_TASK_URL=f"http://127.0.0.1:{srv.server_address[1]}", REMOTE_TASK_TIER="owner",
                               REMOTE_TASK_POLL_WAIT="1", REMOTE_OUTBOUND_SCAN_S="1")
            log = Path(tmp) / "log"
            with log.open("w") as out:
                proc = subprocess.Popen([sys.executable, str(SRC)], cwd=str(REPO), env=env, stdout=out,
                                        stderr=subprocess.STDOUT)
            try:
                def until(what, cond):
                    end = time.monotonic() + 40
                    while not cond():
                        if time.monotonic() > end or proc.poll() is not None:
                            self.fail(f"{what}\n{log.read_text()[-3000:]}")
                        time.sleep(0.05)
                queued = lambda: list((ws / "tasks").glob("task-*.txt"))  # noqa: E731
                until("the task is queued", queued)
                text = queued()[0].read_text()
                self.assertIn(f"channel_id: {BARE}\n", text)
                self.assertIn(f"source_room_id: {BARE}\n", text)
                (ws / "results" / queued()[0].name).write_text("the answer")
                until("the reply reaches the gateway", lambda: answers)
            finally:
                proc.kill()
                proc.wait(15)
        path, payload = answers[0]
        self.assertIn("task-1800000001000", path + json.dumps(payload))
        self.assertIn("the answer", payload.get("body") or json.dumps(payload))
        self.assertEqual(room_posts, [])


if __name__ == "__main__":
    unittest.main()
