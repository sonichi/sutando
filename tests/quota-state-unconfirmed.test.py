#!/usr/bin/env python3
"""quota_state.v1: when no quota block is sent because the agent's account changed and the new one is
not confirmed for its session yet, the heartbeat says so as `health.quota_state`, in place of the
block. It carries no number and no account, and a client that knows only the block sees no block.

Run: python3 tests/quota-state-unconfirmed.test.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
_SANDBOX = tempfile.TemporaryDirectory()
os.environ["AGENT_CONNECT_STATE_DIR"] = str(Path(_SANDBOX.name) / "state")
os.environ["AGENT_CONNECT_TASK_DIR"] = str(Path(_SANDBOX.name) / "tasks")
os.environ["AGENT_CONNECT_RESULT_DIR"] = str(Path(_SANDBOX.name) / "results")
os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
os.environ["REMOTE_TASK_PROVIDER"] = "remote-gateway"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
import claude_account as ca  # noqa: E402
import core_limit_hold as clh  # noqa: E402

import quota_record as qr  # noqa: E402
import quota_status as qs  # noqa: E402

from ag2_sparrow import remote_gateway_bridge as rgb  # noqa: E402

CONTRACT = json.loads((REPO / "contracts" / "quota_state.v1" / "heartbeat-unconfirmed.json").read_text())
STATE = CONTRACT["health"]["quota_state"]
BLOCK = json.loads((REPO / "contracts" / "quota_status.v1" / "heartbeat.json").read_text())["health"]["quota"]
T0 = 1_795_176_000
EMAIL = "person@example.com"
FIRST = {"accountUuid": "11111111-0000-0000-0000-000000000001", "emailAddress": EMAIL,
         "organizationUuid": "aaaaaaaa-0000-0000-0000-000000000001", "organizationName": "First Org"}
SECOND = {**FIRST, "organizationUuid": "bbbbbbbb-0000-0000-0000-000000000002", "organizationName": "Second Org"}
RESETS = {"first": (T0 + 2 * 3600, T0 + 6 * 3600), "second": (T0 + 4 * 3600, T0 + 3 * 86400)}
USED = {"first": (72, 99), "second": (5, 43)}
CORE_ENV = {"SUTANDO_CORE_SESSION": "1"}
SEAT = "sutando-w1"


def _reading(of, spent):
    (r5, r7), (u5, u7) = RESETS[of], USED[of]
    return {"model": {"id": "claude-opus-5-5"}, "cost": {"total_api_duration_ms": spent},
            "rate_limits": {"five_hour": {"used_percentage": u5, "resets_at": r5},
                            "seven_day": {"used_percentage": u7, "resets_at": r7}}}


class Served(unittest.TestCase):
    """The core launched on the first account; its folder then signs in to the second."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.sign_in(root / "core", FIRST)
        self.elsewhere = self.sign_in(root / "elsewhere", SECOND)
        for patch in (mock.patch.object(ca, "core_config_dir", return_value=self.folder),
                      mock.patch.dict(os.environ, seat_env(self.folder))):
            patch.start()
            self.addCleanup(patch.stop)
        self.clock = T0
        clh.observe_switch(self.ws, self.folder, None, T0 - 11)       # the folder's sign-in was read before
        clh.record_launch_account(self.ws, ca.account_digest(FIRST), now=T0 - 10)
        self.assertTrue(self.line("first"))

    @staticmethod
    def sign_in(folder, acct):
        Path(folder).mkdir(exist_ok=True)
        (Path(folder) / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        return str(folder)

    def line(self, of):
        """One render, after a request the session started a second before it was answered."""
        from datetime import datetime, timezone
        self.clock += 10
        stamp = lambda at: datetime.fromtimestamp(at, tz=timezone.utc).isoformat()  # noqa: E731
        transcript = Path(self._tmp.name) / "transcript.jsonl"
        with open(transcript, "a") as fh:
            fh.write(json.dumps({"type": "api-request", "id": f"r{self.clock}", "timestamp": stamp(self.clock - 1)}) + "\n")
            fh.write(json.dumps({"type": "assistant", "requestRef": f"r{self.clock}", "timestamp": stamp(self.clock),
                                 "message": {"model": "claude-opus-5-5", "content": []}}) + "\n")
        status = {**_reading(of, self.clock), "transcript_path": str(transcript)}
        with mock.patch.dict(os.environ, CORE_ENV):
            clh.observe_session_use(self.ws, status, now=self.clock)
            return qr.record_statusline(self.ws, status, now=self.clock, config_dir=self.folder,
                                        core_dir=self.folder)

    def between(self):
        """Another session proved the second account and filed its numbers; this one has not."""
        with mock.patch.dict(os.environ, seat_env(self.elsewhere)):
            self.assertTrue(qr.record_statusline(self.ws, _reading("second", 0), now=self.clock,
                                                 config_dir=self.elsewhere, core_dir=self.folder))
        self.sign_in(self.folder, SECOND)
        self.assertFalse(self.line("first"))

    def worker(self, folder, runtime=None):
        base = self.ws / "state" / "workers" / "w1"
        base.mkdir(parents=True, exist_ok=True)
        run = {"incarnation_id": "i1", "tmux": {"session_name": SEAT}, "ended_at": None}
        if runtime:
            run["runtime"] = runtime
        (base / "incarnations.json").write_text(json.dumps({"incarnations": [run]}))
        (base / "current.json").write_text(json.dumps({"incarnation_id": "i1"}))
        clh.record_launch_account(self.ws, ca.account_digest(FIRST), now=T0, seat=SEAT, config_dir=folder, run="i1")

    def test_between_accounts_the_reason_is_served_and_no_block(self):
        self.between()
        self.assertIsNone(qs.read(self.ws, now=self.clock, scoped=True))
        self.assertEqual(qs.unknown(self.ws), STATE)
        self.assertEqual(qs.unknown(self.ws), {"v": 1, "state": "unconfirmed", "reason": "account_changed"})

    def test_the_reason_holds_nothing_of_either_account(self):
        self.between()
        sent = json.dumps(qs.unknown(self.ws))
        record = json.loads((self.ws / "state" / "quota-state.json").read_text())
        self.assertEqual(record["accounts"][ca.account_digest(SECOND)]["utilization_7d"], 0.43, "it is on record")
        for held in ("43", "99", "72", EMAIL, "Org", ca.account_digest(FIRST)[:6], ca.account_digest(SECOND)[:6],
                     str(RESETS["second"][1]), str(RESETS["first"][1])):
            self.assertNotIn(held, sent)

    def test_confirmed_the_block_is_served_as_before_and_no_reason(self):
        self.assertIsNone(qs.unknown(self.ws))
        self.assertEqual(qs.read(self.ws, now=self.clock)["seven_day"]["used_pct"], 99.0)
        self.between()
        self.clock += int(clh.MOVE_SETTLE_S)                 # the folder has read the same for the settle period
        self.assertTrue(self.line("second"), "and a request started after it was answered: confirmed")
        self.assertIsNone(qs.unknown(self.ws))
        block = qs.read(self.ws, now=self.clock)
        self.assertEqual((block["v"], block["seven_day"]["used_pct"], block["limit_state"]), (1, 43.0, "allowed"))
        self.assertNotIn("state", block)

    def test_no_reason_is_given_where_none_is_known(self):
        self.between()
        self.assertIsNone(qs.unknown(self.ws, runtime="codex"))
        self.assertIsNone(qs.unknown(self.ws, worker="nobody"))
        with mock.patch.object(clh, "between_accounts", side_effect=OSError):
            self.assertIsNone(qs.unknown(self.ws))

    def test_a_worker_on_the_cores_folder_gives_the_cores_reason_and_one_on_its_own_none(self):
        self.between()
        self.worker(self.folder)
        self.assertEqual(qs.unknown(self.ws, worker="w1"), STATE)
        self.assertIsNone(qs.read(self.ws, now=self.clock, worker="w1"))
        self.worker(self.folder, runtime="codex")
        self.assertIsNone(qs.unknown(self.ws, worker="w1"))
        self.worker(self.elsewhere)
        self.assertIsNone(qs.unknown(self.ws, worker="w1"))

    def test_a_worker_run_replaced_during_the_read_gets_no_reason(self):
        """Its shared run ends and a Codex run, or one on a folder of its own, takes the lane mid-read."""
        self.between()
        real = clh.between_accounts
        for replace in (lambda: self.worker(self.folder, runtime="codex"), lambda: self.worker(self.elsewhere)):
            self.worker(self.folder)

            def replaced_meanwhile(*a, _replace=replace, **kw):
                _replace()
                return real(*a, **kw)
            with mock.patch.object(clh, "between_accounts", side_effect=replaced_meanwhile):
                self.assertIsNone(qs.unknown(self.ws, worker="w1"), "the old run's reason on the new lane")
        self.worker(self.folder)
        self.assertEqual(qs.unknown(self.ws, worker="w1"), STATE, "an unchanged run still gets it")

    def show(self, runtime=None):
        import core_recovery_state
        out = io.StringIO()
        with mock.patch.object(qs, "resolve_workspace", return_value=str(self.ws)), mock.patch("sys.stdout", out), \
                mock.patch.object(core_recovery_state, "recorded_runtime", return_value=runtime):
            self.assertEqual(qs.main(["show", "--scoped"]), 0)
        return json.loads(out.getvalue())

    def test_show_after_a_switch_to_codex_prints_neither_a_block_nor_a_reason(self):
        self.assertIsNone(self.show(runtime="codex"), "a Claude record says nothing of a Codex core")
        self.between()
        self.assertEqual(self.show(runtime="claude"), STATE)
        self.assertIsNone(self.show(runtime="codex"), "as the heartbeat, which sends neither")

    def test_show_prints_the_reason_when_that_is_why_there_is_no_block(self):
        self.assertEqual(self.show()["seven_day"]["used_pct"], 99.0)
        self.between()
        self.assertEqual(self.show(), STATE)


class Heartbeat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.block, self.state = None, dict(STATE)
        for name, value in (("_STATE", Path(tmp.name)), ("_heartbeat_retry_at", 0.0),
                            ("_last_heartbeat_at", 0.0), ("_last_core_health", None),
                            ("_core_recovery_refused_until", 0.0), ("_quota_status_refused_until", 0.0),
                            ("_quota_scoped_refused_until", 0.0), ("_quota_state_refused_until", 0.0),
                            ("_runtime_profile_refused_until", 0.0),
                            ("_HEALTH_COMMAND", None), ("_core_recovery_logged", None),
                            ("_CORE_RECOVERY_READER", None),
                            ("_RUNTIME_PROFILE_READER", lambda: {"v": 1, "model": "kept"}),
                            ("_QUOTA_STATUS_READER", lambda: self.block),
                            ("_QUOTA_STATE_READER", lambda: self.state)):
            p = mock.patch.object(rgb, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, req=None):
        self.sent = []
        rgb._last_core_health = None

        def capture(method, path, body, timeout=None):
            self.sent.append(body)
            return req(body) if req else {}
        snap = {"checked_at": 1.0, "agents": [{"id": "core", "role": "core", "alive": True, "motion": "idle",
                                               "condition": "healthy", "reason": None, "since": None}]}
        with mock.patch.object(rgb, "_health_snapshot", return_value=snap), \
                mock.patch.object(rgb, "_req", capture), mock.patch.object(rgb, "_log"):
            ok = rgb._post_heartbeat(set(), force=True)
        return self.sent[-1] if ok and self.sent else None

    def test_the_reason_rides_as_the_contract_says(self):
        body = self.beat()
        self.assertEqual(body["health"], CONTRACT["health"])
        self.assertIn(rgb.QUOTA_STATE_CAPABILITY, body["capabilities"])
        self.assertEqual(rgb.QUOTA_STATE_CAPABILITY, qs.STATE_CAPABILITY)

    def test_a_client_that_knows_only_the_block_is_shown_nothing(self):
        body = self.beat()
        self.assertNotIn("quota", body["health"], "what it reads is absent, as before this object existed")
        self.assertNotIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])

    def test_the_reason_is_never_sent_beside_a_block(self):
        self.block = BLOCK
        body = self.beat()
        self.assertEqual(body["health"]["quota"], BLOCK)
        self.assertNotIn("quota_state", body["health"])
        self.assertNotIn(rgb.QUOTA_STATE_CAPABILITY, body["capabilities"])

    def test_only_the_contracts_exact_shape_leaves(self):
        self.state = {**STATE, "seven_day": {"used_pct": 43.0}, "account": "acct_abcdef", "label": EMAIL}
        self.assertEqual(self.beat()["health"]["quota_state"], STATE)
        for bad in (None, "unconfirmed", {"v": 2, **{k: STATE[k] for k in ("state", "reason")}},
                    {**STATE, "state": "other"}, {**STATE, "reason": "because"}, {**STATE, "state": ["x"]}):
            self.state = bad
            body = self.beat()
            self.assertNotIn("quota_state", body["health"])
            self.assertNotIn(rgb.QUOTA_STATE_CAPABILITY, body["capabilities"])

    def test_a_failing_reader_never_costs_the_beat(self):
        def boom():
            raise OSError("unreadable")
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", boom):
            self.assertNotIn("quota_state", self.beat()["health"])
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", None):
            self.assertNotIn("quota_state", self.beat()["health"])

    def test_a_broker_that_refuses_it_gets_the_beat_without_it_and_keeps_every_other_part(self):
        def refuse(body):
            if "quota_state" in (body.get("health") or {}):
                raise urllib.error.HTTPError("u", 422, "bad", {}, io.BytesIO(b""))
            return {}
        body = self.beat(req=refuse)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("quota_state", body["health"])
        self.assertNotIn(rgb.QUOTA_STATE_CAPABILITY, body["capabilities"])
        self.assertEqual(body.get("runtime_profile"), self.sent[0].get("runtime_profile"), "the profile stays")
        self.assertIn("worker_health.v1", body["capabilities"])
        self.assertGreater(rgb._quota_state_refused_until, time.time())
        self.assertEqual((rgb._runtime_profile_refused_until, rgb._quota_status_refused_until), (0.0, 0.0))
        nxt = self.beat(req=refuse)
        self.assertEqual((len(self.sent), "quota_state" in nxt["health"]), (1, False), "held back, one POST")
        later = time.time() + rgb.CORE_RECOVERY_REFUSED_BACKOFF_S + 1
        with mock.patch.object(rgb.time, "time", return_value=later):
            self.assertEqual(self.beat()["health"]["quota_state"], STATE, "tried again after the hour")


if __name__ == "__main__":
    unittest.main()
