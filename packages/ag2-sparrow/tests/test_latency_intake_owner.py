"""Per-delivery owner verification through the bridge's real request and task boundaries."""
from contextlib import ExitStack
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import _intake_owner as poll_owner


AGENT = "@bot:example.org"
OWNER = "@alice:example.org"
CURRENT = "@bob:example.org"
LEASE = "lease-aabbcc112233"


class TestIntakeOwner(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {
            "AGENT_CONNECT_TASK_DIR": str(self.root / "tasks"),
            "AGENT_CONNECT_RESULT_DIR": str(self.root / "results"),
            "AGENT_CONNECT_STATE_DIR": str(self.root / "state"),
            "REMOTE_TASK_URL": "https://relay.example.org",
            "REMOTE_TASK_TOKEN": "fixture-bearer",
            "REMOTE_TASK_LIFECYCLE_V2": "0", "AGENT_MXID": AGENT,
            "REMOTE_INTAKE_OWNER": "auto",
        }))
        from ag2_sparrow import remote_gateway_bridge as bridge
        self.gw = importlib.reload(bridge)
        self.now = poll_owner._now_ms()
        self.queries, self.acks, self.nonces = [], [], []
        self.status, self.redirect = 200, False
        self.delay = 0
        self.task = {"id": "work", "task": "hello", "channel_id": "!shared:example.org",
                     "lease_id": LEASE, "access_tier": "team", "source": "ag2space"}
        self.response = lambda item, proof: {"tasks": [item], poll_owner.FIELD: proof}
        stack.enter_context(patch.object(poll_owner, "_now_ms", side_effect=lambda: self.now))
        stack.enter_context(patch.object(bridge.urllib.request, "build_opener", return_value=self))
        stack.enter_context(patch.object(bridge.gateway_instance, "urlopen", self.open))
        stack.enter_context(patch.object(bridge, "_log"))

    def open(self, request, timeout):
        nonce = request.get_header(poll_owner.HEADER.capitalize())
        if request.selector.startswith("/v1/tasks?wait="):
            self.nonces.append(nonce)
            self.now += self.delay
            proof = {"nonce": nonce, "agent_mxid": AGENT, "owner_mxid": OWNER,
                     "task_id": self.task["id"], "lease_id": self.task["lease_id"],
                     "issued_at_ms": self.now}
            reply = self.response(dict(self.task), proof)
        else:
            self.assertIsNone(nonce)
            if request.selector == "/v1/agents":
                self.queries.append(timeout)
                reply = {"agents": [{"id": AGENT, "owner": CURRENT}]}
            else:
                self.assertTrue(request.selector.endswith("/ack"))
                self.acks.append(json.loads(request.data))
                reply = {"ok": True}
        stream = io.BytesIO(json.dumps(reply).encode())
        stream.url = request.full_url + ("/other" if self.redirect else "")
        stream.status = self.status
        return stream

    def poll(self):
        return self.gw._req("GET", "/v1/tasks?wait=25", deadline=time.monotonic() + 35)

    def tasks(self, reply):
        return poll_owner.tasks(reply, self.gw._poll_task_list(reply))

    def owner(self, task):
        return self.gw._intake_owner("team", poll_owner.take_task(task))

    def test_held_long_poll_and_once_use_current_lease_only(self):
        gw = self.gw
        self.delay = 25_000
        with patch.object(gw, "_lane_identity"), patch.object(gw, "_pass_heartbeat"), \
                patch.object(gw, "_outbound_once"), patch.object(gw.atexit, "register"):
            self.assertEqual(gw._serve_once(60), 0)
        self.assertRegex(self.nonces[0], r"^[a-f0-9]{32}$")
        self.assertEqual(self.queries, [])
        self.assertEqual(gw._ACCEPTED_TASKS, {"work": OWNER})
        self.assertEqual([ack["lease_id"] for ack in self.acks], [LEASE])
        self.assertTrue((gw.TASKS_DIR / "work.txt").exists())
        for path in self.root.rglob("*"):
            if path.is_file():
                for value in (self.nonces[0], poll_owner.FIELD, OWNER):
                    self.assertNotIn(value.encode(), path.read_bytes())
        body = "[channel: !elsewhere:example.org]\nrouted output\n"
        gw.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (gw.RESULTS_DIR / "work.txt").write_text(body)
        with patch.object(gw, "_route_withheld_review") as route:
            output, why = gw._guarded_result_body("work", body, queued=True)
        route.assert_not_called()
        self.assertEqual(output, "[no-send]")
        self.assertIn("held", why)
        self.assertEqual(len(self.queries), 1)
        self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)

    def test_old_broker_and_untrusted_fields_use_registry(self):
        self.response = lambda task, proof: {"tasks": [dict(task, intake_owner_v1=proof,
                                                            reserve_intake_owner=OWNER)]}
        gw = self.gw
        task, = self.tasks(self.poll())
        self.assertEqual(gw._write_task(task), ("work", True))
        self.assertEqual(gw._ACCEPTED_TASKS["work"], CURRENT)
        self.assertEqual(self.queries, [gw.INTAKE_OWNER_TIMEOUT_S])
        self.assertNotIn(OWNER, (gw.TASKS_DIR / "work.txt").read_text())
        self.assertEqual(self.owner(self.tasks(self.response(self.task, {}))[0]), CURRENT)

    def test_disable_and_plain_http_do_not_advertise(self):
        with patch.dict(os.environ, REMOTE_INTAKE_OWNER="off"):
            importlib.reload(self.gw)
            self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        importlib.reload(self.gw)
        with patch.object(self.gw, "URL", "http://localhost"):
            self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.assertEqual(self.nonces, [None, None])

    def test_one_use_across_tasks_and_polls(self):
        reply = self.poll()
        self.assertNotIn(poll_owner.FIELD, reply)
        task, = self.tasks(reply)
        self.assertEqual(json.loads(json.dumps(task)), self.task)
        proof = poll_owner.take_task(task)
        self.assertEqual(self.gw._intake_owner("guest", proof), OWNER)
        self.assertEqual(self.gw._intake_owner("team", proof), CURRENT)
        self.assertEqual(self.owner(task), CURRENT)
        self.assertEqual(self.owner(self.tasks(reply)[0]), CURRENT)
        self.response = lambda t, p: {"tasks": [t], poll_owner.FIELD: dict(p, nonce=self.nonces[0])}
        self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.assertNotEqual(*self.nonces)
        self.assertEqual(len(self.queries), 4)

    def test_invalid_envelope_and_server_fall_back(self):
        for change in ({"agent_mxid": "@other:example.org"}, {"owner_mxid": "@alice:elsewhere"},
                       {"owner_mxid": 5}, {"owner_mxid": ""}, {"lease_id": "lease-0123456789ab"},
                       {"task_id": "other"}, {"issued_at_ms": self.now - 1},
                       {"issued_at_ms": self.now + 1}, {"issued_at_ms": True},
                       {"issued_at_ms": float(self.now)}, {"extra": 1}):
            with self.subTest(change=change):
                self.response = lambda t, p: {"tasks": [t], poll_owner.FIELD: dict(p, **change)}
                self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.response = lambda t, p: {"tasks": [t], poll_owner.FIELD: p, "error": "stale"}
        self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.status = 202
        self.response = lambda t, p: {"tasks": [t], poll_owner.FIELD: p}
        self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.status, self.redirect = 200, True
        self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        self.response = lambda t, p: []
        with self.assertRaises(self.gw._PollAnomaly):
            self.tasks(self.poll())

    def test_rejects_batches_bad_ids_and_mutation_after_poll(self):
        self.response = lambda t, p: {"tasks": [t, dict(t, id="other")], poll_owner.FIELD: p}
        self.assertEqual([self.owner(t) for t in self.tasks(self.poll())], [CURRENT, CURRENT])
        self.response = lambda t, p: {"tasks": [t], poll_owner.FIELD: p}
        for change in ({"id": ".."}, {"lease_id": ""}, {"lease_id": "unrecognized"},
                       {"ack_first": True}, {"wake": {}}, {"execution_generation": 2}):
            with self.subTest(change=change), patch.dict(self.task, change):
                self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT)
        for change in ({"id": "substituted"}, {"lease_id": "lease-0123456789ab"}):
            task, = self.tasks(self.poll())
            task.update(change)
            self.assertEqual(self.owner(task), CURRENT)

    def test_overdue_rotated_credential_and_replayed_attempt(self):
        task, = self.tasks(self.poll())
        self.now += 10_001
        self.assertEqual(self.owner(task), CURRENT)
        task, = self.tasks(self.poll())
        with patch.object(self.gw, "TOKEN", "rotated"):
            self.assertEqual(self.owner(task), CURRENT)
        for result in ({"run": "previous"}, self.gw.task_attempts.UNKNOWN, None):
            with patch.object(self.gw, "_ATTEMPTS", Mock(**{"entry.return_value": result})):
                self.assertEqual(self.owner(self.tasks(self.poll())[0]), CURRENT if result is not None else OWNER)
        with patch.object(self.gw, "_reenroll_identity", return_value=""):
            self.assertEqual(self.owner(self.tasks(self.poll())[0]), "")
        with patch.object(self.gw, "_gateway_owner", side_effect=TimeoutError):
            self.response = lambda t, p: {"tasks": [t]}
            self.assertEqual(self.owner(self.tasks(self.poll())[0]), "")

    def test_rotation_back_to_original_still_requires_registry(self):
        gw = self.gw
        task, = self.tasks(self.poll())
        with patch.object(gw, "TOKEN_FILE", "fixture"), patch.object(gw, "_read_token_file_url", return_value=""), \
                patch.object(gw, "_read_token_file", side_effect=["second-bearer", gw.TOKEN]):
            self.assertTrue(gw._reload_rotated_token())
            self.assertTrue(gw._reload_rotated_token())
        self.assertEqual(self.owner(task), CURRENT)

    def test_saved_generation_keeps_its_original_owner(self):
        gw = self.gw
        task, = self.tasks(self.poll())
        self.assertEqual(gw._write_task(task, run="saved", intake_owner=CURRENT), ("saved", True))
        self.assertEqual(gw._ACCEPTED_TASKS["saved"], CURRENT)
        self.assertEqual(self.queries, [])

    def test_owner_tier_and_deferred_retry(self):
        gw = self.gw
        with patch.dict(self.task, id="first", access_tier="owner"):
            self.assertEqual(gw._write_task(self.tasks(self.poll())[0]), ("first", True))
        self.assertEqual(gw._ACCEPTED_TASKS["first"], "")
        self.assertEqual(self.queries, [])
        tasks, fates = gw._receive_round(self.tasks(self.poll()))
        with patch.object(gw, "TASK_INTAKE_GATE", side_effect=[gw.INTAKE_DEFER, None]) as gate:
            self.assertTrue(gw._take_served_round(tasks, set(), [], fates, []))
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(gw._ACCEPTED_TASKS["work"], CURRENT)
        self.assertEqual(self.queries, [gw.INTAKE_OWNER_TIMEOUT_S])
        self.assertEqual(len(self.acks), 1)
