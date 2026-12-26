"""Bridge timing is opt-in. No task, error text or credentials enter the counters."""
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow._gateway_timings import GatewayTimings


class TestGatewayTimings(unittest.TestCase):
    def test_disabled_preserves_request_and_owner(self):
        stats = GatewayTimings(False)
        def call(**kw):
            return kw["timeout"]
        self.assertIs(stats.requests(call), call)
        self.assertEqual(stats.owner(call, 10), 10)
        self.assertEqual(stats.snapshot(), {})

    def test_fixed_labels_no_request_details_or_poll_idle_time(self):
        stats = GatewayTimings(True)
        payload = {"body": "private"}
        @stats.requests
        def request(method, path, value, *, timeout):
            self.assertEqual(timeout, 12)
            return value
        cases = (("POST", "/v1/tasks/t123/ack"), ("POST", "/v1/results"),
                 ("GET", "/v1/results/t456/delivery"), ("GET", "/v1/tasks?wait=25"),
                 ("POST", "/v1/room"), ("GET", "/v1/agents"))
        for method, path in cases:
            self.assertIs(request(method, path, payload, timeout=12), payload)
        data = stats.snapshot()
        self.assertEqual(set(data), {"task_ack", "result_post", "delivery_read"})
        for row in data.values():
            self.assertEqual(set(row), {"count", "errors", "last_ms", "total_ms", "max_ms"})
            self.assertEqual((row["count"], row["errors"]), (1, 0))
            self.assertTrue(all(type(v) is int for v in row.values()))

    def test_clock_error_count_and_snapshot_isolation(self):
        stats = GatewayTimings(True)
        failure = TimeoutError("private")
        def lookup(timeout):
            if timeout < 1:
                raise failure
            return "@owner:example.org"
        with patch("ag2_sparrow._gateway_timings.time.monotonic_ns",
                   side_effect=[0, 12500000, 20000000, 24000000]):
            self.assertEqual(stats.owner(lookup, 1), "@owner:example.org")
            first = stats.snapshot()
            with self.assertRaises(TimeoutError) as caught:
                stats.owner(lookup, 0)
        self.assertIs(caught.exception, failure)
        self.assertEqual(first["intake_owner"]["count"], 1)
        self.assertEqual(stats.snapshot(), {"intake_owner": dict(
            count=2, errors=1, total_ms=16, max_ms=12, last_ms=4)})

    def test_parallel_bridge_calls(self):
        stats = GatewayTimings(True)
        request = stats.requests(lambda method, path: True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertTrue(all(pool.map(lambda _: request("POST", "/v1/results"), range(100))))
        self.assertEqual(stats.snapshot()["result_post"]["count"], 100)

    def test_status_and_fresh_owner_for_each_guarded_task(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
                "AGENT_CONNECT_TASK_DIR": d + "/tasks", "AGENT_CONNECT_RESULT_DIR": d + "/results",
                "AGENT_CONNECT_STATE_DIR": d + "/state", "REMOTE_TASK_URL": "https://example.invalid",
                "REMOTE_TASK_TOKEN": "dummy-secret"}):
            from ag2_sparrow import remote_gateway_bridge as bridge
            for enabled in ("1", "0"):
                os.environ["REMOTE_GATEWAY_TIMINGS"] = enabled
                importlib.reload(bridge)
                with patch.object(bridge, "_gateway_owner",
                                  side_effect=["owner-a", "owner-b", TimeoutError("private")]) as lookup:
                    self.assertEqual(bridge._intake_owner("owner"), "")
                    self.assertEqual(bridge._intake_owner("team"), "owner-a")
                    self.assertEqual(bridge._intake_owner("team"), "owner-b")
                    self.assertEqual(bridge._intake_owner("team"), "")
                    self.assertEqual(lookup.call_count, 3)
                    lookup.assert_called_with(timeout=bridge.INTAKE_OWNER_TIMEOUT_S)
                with patch.object(bridge.gateway_instance, "urlopen", side_effect=TimeoutError("private")):
                    with self.assertRaises(TimeoutError):
                        bridge._req("POST", "/v1/results", {"id": "private"})
                with patch.object(bridge.gateway_instance, "urlopen") as send:
                    with self.assertRaises(TimeoutError):
                        bridge._req("POST", "/v1/tasks/private/ack", deadline=-1)
                    send.assert_not_called()
                bridge._emit_gateway_status(False)
                data = json.loads(bridge.GATEWAY_STATUS_FILE.read_text())
                if enabled == "0":
                    self.assertNotIn("gateway_timings", data)
                else:
                    metrics = data["gateway_timings"]
                    self.assertEqual(metrics["intake_owner"]["count"], 3)
                    self.assertEqual(metrics["intake_owner"]["errors"], 1)
                    self.assertEqual(metrics["result_post"]["errors"], 1)
                    self.assertEqual(metrics["task_ack"]["errors"], 1)
                    self.assertNotIn("private", json.dumps(metrics))


if __name__ == "__main__":
    unittest.main()
