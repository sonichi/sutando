#!/usr/bin/env python3
"""A voice client's room question is answered for the core's agent, by its bridge for the room's server.

The real entry points on one scratch workspace, against one mock relay that knows each bearer's agent:
the worker's declared bridge (`sparrow_agent_bridge.main`) and the core's (`remote-gateway-bridge.py`).
The room holds the core's agent and its owner, not the worker's agent.

- The worker's bridge runs alone: the request stays on disk, unanswered.
- The core's bridge joins it: the verdict says the core's agent and the owner are joined.
- With the core connected to two servers, the bridge of the other server leaves the question alone.

Run: python3 tests/voice-room-check-worker-lane.test.py
"""
from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
_spec = importlib.util.spec_from_file_location("connections_contract_vrc", ROOT / "tests" / "connections.test.py")
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)
C = H.C

import worker_lane
from ag2_sparrow import agent_identity
from voice_room_membership import CHECK_DIR_NAME, REQUEST_SUFFIX, VERDICT_SUFFIX

W = "7c700e11" + "0" * 24
CORE_AGENT, WORKER_AGENT = "@core:alpha-fixture.net", "@worker:alpha-fixture.net"
OWNER, ROOM = "@owner:alpha-fixture.net", "!docked:alpha-fixture.net"
CORE_SECRET, WORKER_SECRET = "core-secret", "worker-secret"
BETA_AGENT, BETA_OWNER, BETA_ROOM = "@core:beta-fixture.net", "@owner:beta-fixture.net", "!docked:beta-fixture.net"
BETA_SECRET = "beta-secret"

# The declared bridge as sparrowd runs it, with the vault handed in.
WORKER_CHILD = """
import json, sys, types
sys.path.insert(0, sys.argv[1])
import sparrow_agent_bridge as b
token = sys.argv[3]
vault = types.SimpleNamespace(get=lambda key: token)
sys.exit(b.main([sys.argv[2]], vault=vault))
"""


class Relay(BaseHTTPRequestHandler):
    polled = set()

    def log_message(self, *a):
        pass

    def _agent(self):
        bearer = self.headers.get("Authorization") or ""
        return next((a for s, a in ((WORKER_SECRET, WORKER_AGENT), (BETA_SECRET, BETA_AGENT)) if s in bearer), CORE_AGENT)

    def _json(self, obj):
        body = json.dumps(obj).encode()
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/whoami"):
            return self._json({"agent_mxid": self._agent()})
        if self.path.startswith("/v1/agents"):
            return self._json({"agents": [{"id": a, "owner": o} for a, o in (
                (CORE_AGENT, OWNER), (WORKER_AGENT, OWNER), (BETA_AGENT, BETA_OWNER))]})
        if self.path.startswith("/v1/tasks"):
            Relay.polled.add(self._agent())
            time.sleep(0.5)
            return self._json({"tasks": []})
        return self._json({"ok": True})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"
        if self.path == "/v1/room" and json.loads(raw).get("op") == "members":
            beta = self._agent() == BETA_AGENT
            if json.loads(raw).get("room_id") != (BETA_ROOM if beta else ROOM):
                return self._json({"error": "members read failed (HTTP 403)"})
            return self._json({"members": [{"user_id": u} for u in (
                (BETA_AGENT, BETA_OWNER) if beta else (CORE_AGENT, OWNER))]})
        return self._json({"ok": True})

    do_PUT = do_POST


class WhoAnswersARoomQuestion(H.Base):
    def setUp(self):
        super().setUp()
        Relay.polled = set()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_address[1]}"
        self.checks = self.ws / "state" / CHECK_DIR_NAME
        self.logs, self.procs = {}, []

    def tearDown(self):  # the bridges stop writing before the workspace is removed
        for proc in self.procs:
            proc.kill()
            proc.wait(15)
        super().tearDown()

    def run_bridge(self, name, argv, **env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        full = hermetic_env()
        full.update({"SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws), "HOME": tmp.name,
                     "REMOTE_TASK_POLL_WAIT": "1", **env})
        self.logs[name] = log = Path(tmp.name) / "bridge.log"
        with log.open("w") as out:
            proc = subprocess.Popen([sys.executable, *argv], cwd=str(ROOT), env=full, stdout=out,
                                    stderr=subprocess.STDOUT)
        self.procs.append(proc)
        return proc

    def wait(self, what, cond, proc, secs=30):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if cond():
                return
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        self.fail(f"{what}\n" + "\n".join(f"--- {n}\n{p.read_text()[-2500:]}" for n, p in self.logs.items()))

    def declare_worker(self):
        self.add(H.TOKEN_A, fetch=H.agents(CORE_AGENT))
        token = f"https://chat.alpha-fixture.net|{WORKER_SECRET}"
        preview = C.preview_connection(token, fetch=H.agents(WORKER_AGENT))
        C.add_worker_identity(W, token, expected_server=preview["server"], preview=preview, workspace=self.ws,
                              vault=self.vault)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = worker_lane.main(["declare", "--worker", W], workspace=self.ws, vault=self.vault)
        self.assertEqual(rc, 0, out.getvalue())
        path = C.record_path(self.ws)  # a stored gateway is a public https host; this one is the mock
        record = json.loads(path.read_text())
        next(r for r in record["connections"] if r.get("worker") == W)["gateway_url"] = self.url
        path.write_text(json.dumps(record))
        return self.ws / "agents" / f"{agent_identity.root_segment(WORKER_AGENT)}.bridge" / "worker.json"

    def test_only_the_cores_bridge_answers(self):
        decl = self.declare_worker()
        self.checks.mkdir(parents=True)
        request, verdict = self.checks / f"k{REQUEST_SUFFIX}", self.checks / f"k{VERDICT_SUFFIX}"
        request.write_text(json.dumps({"room_id": ROOM, "requested_at": time.time()}))

        worker = self.run_bridge("worker", ["-c", WORKER_CHILD, str(ROOT / "src"), str(decl),
                                            f"{self.url}|{WORKER_SECRET}"])
        self.wait("the worker's bridge polls as its own agent", lambda: WORKER_AGENT in Relay.polled, worker)
        time.sleep(1.5)  # six verifier passes
        self.assertIsNone(worker.poll(), self.logs["worker"].read_text()[-2500:])
        self.assertFalse(verdict.exists(), "the worker's bridge answered: "
                         + (verdict.read_text() if verdict.exists() else ""))
        self.assertTrue(request.exists(), "the request waits for the core's bridge")

        core = self.run_bridge("core", [str(ROOT / "src" / "remote-gateway-bridge.py")], AGENT_MXID=CORE_AGENT,
                               REMOTE_TASK_URL=self.url, REMOTE_TASK_TOKEN=CORE_SECRET)
        self.wait("the core's bridge answers", verdict.exists, core)
        got = json.loads(verdict.read_text())
        self.assertEqual((got["verified"], got["reason"]), (True, "agent and owner joined"))

    def run_connection(self, row, secret):
        env = C.launch_env(row, {row["token_ref"]: f"{self.url}|{secret}"}, vault=self.vault)
        return self.run_bridge(row["instance"], [str(ROOT / "src" / "remote-gateway-bridge.py")], **env)

    def test_only_the_connection_to_the_rooms_server_answers(self):
        self.add(H.TOKEN_A, fetch=H.agents(CORE_AGENT))
        self.add(H.TOKEN_B, fetch=H.agents(BETA_AGENT))
        alpha, beta = C.launch_plan({}, workspace=self.ws)
        self.checks.mkdir(parents=True)

        def ask(key, room):
            (self.checks / f"{key}{REQUEST_SUFFIX}").write_text(json.dumps({"room_id": room}))
            return self.checks / f"{key}{VERDICT_SUFFIX}"
        theirs, mine = ask("a-beta", BETA_ROOM), ask("b-alpha", ROOM)

        proc = self.run_connection(alpha, CORE_SECRET)
        self.wait("alpha's connection answers for its own room", mine.exists, proc)  # after passing a-beta by
        self.assertTrue(json.loads(mine.read_text())["verified"])
        self.assertFalse(theirs.exists(), "alpha's connection answered for beta's room: "
                         + (theirs.read_text() if theirs.exists() else ""))

        proc = self.run_connection(beta, BETA_SECRET)
        self.wait("beta's connection answers for its room", theirs.exists, proc)
        got = json.loads(theirs.read_text())
        self.assertEqual((got["verified"], got["reason"]), (True, "agent and owner joined"))


if __name__ == "__main__":
    unittest.main()
