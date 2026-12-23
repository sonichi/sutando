"""The result worker can finish while an ordinary, post-publication ACK is in flight."""
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TID = "t-late"
LEASE = "lease-123456789abc"
TERMINAL = dict(error_code="task_already_terminal", execution_phase="responded", terminal_reason=None)


def refused(body, status=409):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    error = urllib.error.HTTPError("https://example.invalid", status, "refused", {}, None)
    error.sparrow_body = io.BytesIO(raw)
    return error


class TerminalAck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.result = root / "results" / (TID + ".txt")
        self.result.parent.mkdir()
        self.result.write_text("pending delivery")
        env = patch.dict(os.environ, {
            "AGENT_CONNECT_TASK_DIR": str(root / "tasks"), "AGENT_CONNECT_RESULT_DIR": str(root / "results"),
            "AGENT_CONNECT_STATE_DIR": str(root / "state"), "REMOTE_TASK_URL": "https://example.invalid",
            "REMOTE_TASK_TOKEN": "dummy-secret"})
        env.start()
        self.addCleanup(env.stop)
        from ag2_sparrow import remote_gateway_bridge
        self.b = importlib.reload(remote_gateway_bridge)
        self.assertIsNone(self.b._ATTEMPTS)
        self.assertTrue(self.b._save_inflight({TID}))
        self.record()

    def record(self, lease=LEASE):
        self.assertTrue(self.b._record_pending_acks([(TID, True, lease)]))

    def test_result_won_only_its_ack_is_obsolete(self):
        b = self.b
        for phase in ("responded", "suppressed"):
            with self.subTest(phase=phase):
                self.record()
                with patch.object(b, "_req", side_effect=refused(dict(TERMINAL, execution_phase=phase))) as req:
                    fates = {TID: None}
                    b._post_round_acks([(TID, True, LEASE)], float("inf"), [], fates, [])
                    self.assertEqual(fates[TID], "obsolete")
                    b._retry_pending_acks({TID})
                    self.assertEqual(req.call_count, 1)
                self.assertEqual(b._load_pending_acks(), {})
                self.assertEqual(b._load_pending_leases(), {})
                self.assertEqual(json.loads(b.INFLIGHT_FILE.read_text()), [TID])
                self.assertEqual(self.result.read_text(), "pending delivery")

    def test_an_unreadable_error_keeps_the_pending_ack(self):
        b = self.b
        fates = {TID: None}
        with patch.object(b, "_req", side_effect=refused(TERMINAL)), \
                patch.object(b.task_attempts, "error_code_of", side_effect=RecursionError):
            b._commit_round_acks([(TID, True, LEASE)], {TID}, [], fates)
        self.assertIsNone(fates[TID])
        self.assertEqual(b._load_pending_leases(), {TID: LEASE})

    def test_new_lease_wins_during_post(self):
        newer = "lease-abcdef123456"
        def reissued(*args, **kwargs):
            self.record(newer)
            raise refused(TERMINAL)
        with patch.object(self.b, "_req", side_effect=reissued):
            self.assertFalse(self.b._post_task_ack(TID, True, LEASE))
        self.assertEqual(self.b._load_pending_leases(), {TID: newer})

    def test_cannot_prove_result_won(self):
        for body in (b"{", b"[1]", b"[" * 2000, {}, dict(TERMINAL, execution_phase="dead"),
                     dict(TERMINAL, execution_phase=[]), dict(TERMINAL, terminal_reason="cancelled"),
                     dict(TERMINAL, error_code="task_cancelled"),
                     dict(TERMINAL, error_code="stale_execution_generation"),
                     {k: v for k, v in TERMINAL.items() if k != "terminal_reason"}):
            with patch.object(self.b, "_req", side_effect=refused(body)):
                self.assertFalse(self.b._post_task_ack(TID, True, LEASE))
                self.assertEqual(self.b._load_pending_leases(), {TID: LEASE})
        for error in (refused(TERMINAL, 503), TimeoutError()):
            with patch.object(self.b, "_req", side_effect=error):
                self.assertFalse(self.b._post_task_ack(TID, True, LEASE))
                self.assertEqual(self.b._load_pending_leases(), {TID: LEASE})
        self.record(None)
        with patch.object(self.b, "_req", side_effect=refused(TERMINAL)):
            self.assertFalse(self.b._post_task_ack(TID, True))
        self.assertEqual(self.b._load_pending_acks(), {TID: True})

    def test_attempt_protocol_keeps_its_fence(self):
        b = self.b
        claim = {"op": "one", "serve": LEASE}
        with patch.object(b, "_ATTEMPTS") as attempts, patch.object(b, "_claim_ack", return_value=claim), \
                patch.object(b, "_req", side_effect=refused(TERMINAL)), \
                patch.object(b, "_ack_fenced", return_value=True) as fenced:
            attempts.ack_fields.return_value = {}
            self.assertFalse(b._post_task_ack(TID, True, LEASE))
            fenced.assert_called_once_with(TID, claim, json.dumps(TERMINAL), published=True)
        self.assertEqual(b._load_pending_leases(), {TID: LEASE})


if __name__ == "__main__":
    unittest.main()
