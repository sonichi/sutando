#!/usr/bin/env python3
"""The turn file names the local run it executes, and that run id finds who holds it, through the real
bridge intake: an ordinary task is routed before its turn exists, and a newer generation is a new run.

Run: python3 tests/gateway-turn-names-its-run.test.py
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gw, _READS = isolate_then_import(env={"REMOTE_TASK_LIFECYCLE_V2": "1", "REMOTE_TASK_TURN_CONTEXT": "1"})
REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "skills" / "worker-pool" / "scripts"), str(REPO / "src")]
import core_hold  # noqa: E402
import pool_attribution  # noqa: E402

W1, W2 = "a" * 32, "b" * 32
WS = gw._STATE.parent


class TurnNamesItsRun(unittest.TestCase):
    def setUp(self):
        self.assertTrue(gw._ATTEMPTS.take_ownership())
        self.gen, self.routed = 1, []
        for name in ("_req", "TASK_PRE_PUBLISH"):
            self.addCleanup(setattr, gw, name, getattr(gw, name))
        gw._req = self.broker

        def route(tid, _staged, _dest):
            self.routed.append((tid, self.turn("tsk-A")))
            pool_attribution.record(WS, tid, W1 if len(self.routed) == 1 else W2)
        gw.TASK_PRE_PUBLISH = route

    def broker(self, _method, path, payload=None, timeout=None, **_k):
        if path.endswith("/ack"):
            return {"ok": True, "task_id": payload["id"], "execution_generation": self.gen, "attempt": 1,
                    "lease_expires_at": 9e9}
        return {}

    def turn(self, wire):
        path = gw.task_attempts.agent_turn.open_turn_for_task(gw._STATE, wire)
        return json.loads(path.read_text()) if path else None

    def serve(self, lease):
        gw._take_served_round([{"id": "tsk-A", "task": "hi", "source": "ag2space", "user_id": "@o:x",
                                "access_tier": "owner", "channel_id": "!r:x", "lease_id": lease}], set(), [], {}, [])

    def test_a_task_routed_before_its_turn_opened_and_its_next_generation(self):
        self.serve("L1")
        first = self.turn("tsk-A")
        self.assertIsNone(self.routed[0][1], "routed first: no turn existed for the router to write to")
        self.assertEqual(first["run"], self.routed[0][0])
        self.assertEqual(core_hold.holder(WS, first["run"]).session, W1)
        self.gen = 2
        self.serve("L2")
        second = self.turn("tsk-A")
        self.assertEqual((second["execution_generation"], second["run"]), (2, first["run"] + "~~2"))
        hold = core_hold.holder(WS, second["run"])
        self.assertIn(hold and hold.session, (None, W2), "never the earlier run's holder")
        self.assertEqual(core_hold.holder(WS, first["run"]).session, W1, "positive control: that record stands")


if __name__ == "__main__":
    unittest.main()
