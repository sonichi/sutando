#!/usr/bin/env python3
"""quota_status.v1: the core's Claude quota on the gateway heartbeat as `health.quota`, for the
s.space agent sidebar. Only the allowed fields leave; another login's numbers never do; the block
changes on a one-point move, a limit flip or after five minutes; a failure never costs the beat.

Run: python3 tests/quota-status.test.py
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
import quota_status as qs  # noqa: E402
from ag2_sparrow import remote_gateway_bridge as rgb  # noqa: E402

CONTRACT = json.loads((REPO / "contracts" / "quota_status.v1" / "heartbeat.json").read_text())
LIMITED = json.loads((REPO / "contracts" / "quota_status.v1" / "heartbeat-limited.json").read_text())
NOW = 1795176000.0
TOP_KEYS = {"v", "five_hour", "seven_day", "limit_state", "resumes_at", "last_checked", "weekly_all"}
WINDOW_KEYS = {"used_pct", "resets_at"}
WEEKLY_ALL_KEYS = WINDOW_KEYS | {"source", "as_of"}


def record(**kw):
    """A full core record, with every field that must stay home."""
    rec = {
        "available": False, "last_checked": "2026-11-20T12:00:00.000Z", "source": "statusline",
        "headers": {"anthropic-ratelimit-unified-status": "rejected",
                    "anthropic-ratelimit-unified-5h-utilization": "1",
                    "anthropic-ratelimit-unified-5h-reset": "1795190400"},
        "recent_rejections": [{"ts": "2026-11-20T12:00:00.000Z", "status": 429, "snippet": "secret text"}],
        "last_request": {"model": "claude-opus-5-5", "at": "2026-11-20T12:00:00.000Z"},
        "credential_state": "ok", "credential_state_detail": "detail", "credential_state_at": "x",
        "utilization_5h": 1.0, "utilization_7d": 0.07,
        "resets_at_5h": "2026-11-20T16:00:00.000Z", "resets_at_7d": "2026-11-25T09:46:40.000Z",
        "limit_state": "rejected", "exhausted_since": "2026-11-20T12:00:00.000Z",
        "rejected_by": "stopfailure", "rejected_until": 1795190400.0,
        "account": "acct-core",
        "accounts": {"acct-core": {}, "acct-other": {"utilization_5h": 0.99, "limit_state": "rejected"}},
    }
    rec.update(kw)
    return rec


class Projection(unittest.TestCase):
    def test_only_the_allowed_fields_leave(self):
        block = qs.project(record(), NOW)
        self.assertLessEqual(set(block), TOP_KEYS)
        for name in ("five_hour", "seven_day"):
            self.assertEqual(set(block[name]), WINDOW_KEYS)
        self.assertEqual(set(block["weekly_all"]), WEEKLY_ALL_KEYS)
        text = json.dumps(block)
        for leak in ("acct", "secret", "claude-opus", "detail", "stopfailure", "headers"):
            self.assertNotIn(leak, text)

    def test_the_contract_fixtures_are_what_the_records_project_to(self):
        allowed = record(limit_state="allowed", utilization_5h=0.42)
        self.assertEqual(qs.project(allowed, NOW), CONTRACT["health"]["quota"])
        self.assertEqual(qs.project(record(resets_at_7d=None), NOW), LIMITED["health"]["quota"])
        self.assertEqual({k: v for k, v in LIMITED.items() if k != "health"},
                         {k: v for k, v in CONTRACT.items() if k != "health"})

    def test_unknown_times_are_null_and_overage_is_not_clamped(self):
        rec = record(limit_state="overage", utilization_5h=1.042, resets_at_5h=None, last_checked=None,
                     rejected_until=None, headers={})
        block = qs.project(rec, NOW)
        self.assertEqual(block["five_hour"], {"used_pct": 104.2, "resets_at": None})
        self.assertIsNone(block["last_checked"])
        self.assertIn("resumes_at", block)

    def test_allowed_has_no_resumes_at(self):
        block = qs.project(record(limit_state="allowed", utilization_5h=0.42), NOW)
        self.assertEqual(block["limit_state"], "allowed")
        self.assertNotIn("resumes_at", block)
        self.assertEqual(block["five_hour"], {"used_pct": 42.0, "resets_at": 1795190400})

    def test_a_proxy_record_without_top_level_numbers_reads_its_headers(self):
        rec = {"headers": {"anthropic-ratelimit-unified-status": "allowed",
                           "anthropic-ratelimit-unified-7d-utilization": "0.25",
                           "anthropic-ratelimit-unified-7d-reset": "1795600000"},
               "last_checked": "2026-11-20T12:00:00.000Z"}
        self.assertEqual(qs.project(rec, NOW), {"v": 1, "seven_day": {"used_pct": 25.0, "resets_at": 1795600000},
                                                "limit_state": "allowed", "last_checked": 1795176000,
                                                "weekly_all": {"used_pct": 25.0, "resets_at": 1795600000,
                                                               "source": "proxy", "as_of": 1795176000}})

    def test_a_limit_with_no_stamp_resumes_at_the_fullest_window_reset(self):
        rec = record(rejected_until=None)
        self.assertEqual(qs.project(rec, NOW)["resumes_at"], 1795190400)

    def test_no_window_no_block(self):
        self.assertIsNone(qs.project({"limit_state": "allowed"}, NOW))
        self.assertIsNone(qs.project(None, NOW))


class AnotherLogin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "state").mkdir()

    def write(self, rec):
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(rec))

    def test_another_logins_record_is_never_published(self):
        self.write(record(account="acct-other"))
        with mock.patch("claude_account.core_account", return_value="acct-core"):
            self.assertIsNone(qs.read(self.ws, now=NOW))

    def test_the_core_logins_record_publishes_its_own_numbers_not_the_accounts_map(self):
        self.write(record(limit_state="allowed", utilization_5h=0.1))
        with mock.patch("claude_account.core_account", return_value="acct-core"):
            block = qs.read(self.ws, now=NOW)
        self.assertEqual(block["five_hour"]["used_pct"], 10.0)
        self.assertNotIn("99", json.dumps(block))

    def test_a_codex_core_has_no_claude_quota(self):
        self.write(record())
        with mock.patch("claude_account.core_account", return_value="acct-core"):
            self.assertIsNone(qs.read(self.ws, runtime="codex", now=NOW))

    def test_a_missing_or_broken_file_is_none(self):
        self.assertIsNone(qs.read(self.ws, now=NOW))
        (self.ws / "state" / "quota-state.json").write_text("{ nope")
        self.assertIsNone(qs.read(self.ws, now=NOW))


DIGEST, PREVIOUS = "3f9a2b" + "0" * 10, "7c41d0" + "0" * 10


def proxy(label=None):
    """The credential proxy's record: no `source`; `account` is the request's `acct_` label, if bound."""
    rej = {"ts": "2026-11-20T11:59:00.000Z", "status": 429, "snippet": "usage limit reached"}
    rec = {k: v for k, v in record().items() if k not in ("source", "account", "accounts")}
    if label:
        rec["account"], rej["account"] = label, label
    return dict(rec, recent_rejections=[rej])


def status_line(digest):
    rej = {"ts": "2026-11-20T11:59:00.000Z", "status": 429, "snippet": "usage limit reached"}
    return record(account=digest, recent_rejections=[rej])


#: record kind -> (accepted with the core's account known, accepted with it unknown)
ACCOUNT_RULE = {
    "status line, the core's login": (status_line(DIGEST), True, False),
    "status line, a previous login": (status_line(PREVIOUS), False, False),
    "proxy, labeled with the core's login": (proxy(qs.qa.account_label(DIGEST)), True, False),
    "proxy, labeled with a previous login": (proxy(qs.qa.account_label(PREVIOUS)), False, False),
    "proxy, unlabeled": (proxy(), False, True),
}


class AccountRule(unittest.TestCase):
    """health.quota speaks for the account recovery and the limit hold speak for, by one rule."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "state").mkdir()

    def signed_in(self, digest):
        import core_limit_hold
        stack = (mock.patch("claude_account.core_account", return_value=digest),
                 mock.patch.object(core_limit_hold, "launch_identity", return_value=("opus", digest)))
        for p in stack:
            p.start()
            self.addCleanup(p.stop)
        return stack

    def published(self, rec, digest):
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(rec))
        stack = self.signed_in(digest)
        try:
            return qs.read(self.ws, now=NOW) is not None
        finally:
            for p in stack:
                p.stop()

    def test_a_proxy_record_labeled_with_a_previous_login_is_never_published(self):
        self.assertFalse(self.published(proxy(qs.qa.account_label(PREVIOUS)), DIGEST))

    def test_a_proxy_record_labeled_with_the_cores_login_is_published(self):
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(proxy(qs.qa.account_label(DIGEST))))
        self.signed_in(DIGEST)
        block = qs.read(self.ws, now=NOW)
        self.assertEqual((block["five_hour"]["used_pct"], block["limit_state"]), (100.0, "rejected"))
        self.assertNotIn("acct_", json.dumps(block))

    def test_each_record_kind_by_account_state(self):
        for name, (rec, known, unknown) in ACCOUNT_RULE.items():
            self.assertEqual(self.published(rec, DIGEST), known, f"{name}, account known")
            self.assertEqual(self.published(rec, None), unknown, f"{name}, account unknown")

    def test_an_unreadable_identity_is_an_unknown_account(self):
        import core_limit_hold
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(proxy()))
        with mock.patch.object(core_limit_hold, "launch_identity", side_effect=OSError("unreadable")):
            self.assertIsNotNone(qs.read(self.ws, now=NOW))

    def test_quota_recovery_and_the_hold_accept_the_same_records(self):
        """The three readers of quota-state.json cannot drift: one fixture table, one answer each."""
        import core_limit_hold
        import core_recovery_state
        for digest in (DIGEST, None):
            for name, (rec, known, unknown) in ACCOUNT_RULE.items():
                want = known if digest else unknown
                (self.ws / "state" / "quota-state.json").write_text(json.dumps(rec))
                stack = self.signed_in(digest)
                try:
                    quota = qs.read(self.ws, now=NOW) is not None
                    with mock.patch.object(core_recovery_state, "derive", return_value={}) as derive:
                        core_recovery_state.gather(self.ws, None, now=NOW, runtime="claude")
                    recovery = derive.call_args.args[3] is not None
                    hold = core_limit_hold.record_evidence(qs.qa.trusted_record(rec), NOW, digest) is not None
                finally:
                    for p in stack:
                        p.stop()
                self.assertEqual((quota, recovery, hold), (want, want, want), f"{name}, account {digest}")


def block(pct5=40.0, state="allowed", checked=1):
    return {"v": 1, "five_hour": {"used_pct": pct5, "resets_at": 1}, "limit_state": state, "last_checked": checked}


WORKER_DIGEST = "5e5e5e" + "0" * 10
SEAT = "sutando-worker-w1"
STARTED = "2026-11-20T11:00:00Z"  # the current run's start, NOW - 3600
CORE_DIR, OWN_DIR = "/fixture/claude-core", "/fixture/claude-core-workers/w1"


class WorkerSeat(unittest.TestCase):
    """read(worker=...): a worker on the core's Claude folder speaks for the core's account; one on its
    own folder for the account its current run was launched on, never a previous run's or a guess."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "state").mkdir()
        self.run_record()
        import core_limit_hold
        patcher = mock.patch.object(core_limit_hold, "launch_config_dir", return_value=CORE_DIR)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(core_limit_hold, "launch_identity", return_value=("opus", DIGEST))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("claude_account.core_account", return_value=DIGEST)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_record(self, runtime=None, ended=None, session=SEAT, run_id="i2", started=STARTED):
        base = self.ws / "state" / "workers" / "w1"
        base.mkdir(parents=True, exist_ok=True)
        run = {"incarnation_id": run_id, "started_at": started,
               "tmux": {"socket": "", "session_name": session}, "ended_at": ended}
        if runtime:
            run["runtime"] = runtime
        old = {"incarnation_id": "i1", "started_at": "2026-11-19T00:00:00Z",
               "tmux": {"session_name": "old"}, "ended_at": "x"}
        (base / "incarnations.json").write_text(json.dumps({"incarnations": [old, run]}))
        (base / "current.json").write_text(json.dumps({"session_id": "s", "incarnation_id": run_id}))

    def launched(self, digest, folder=OWN_DIR, at=NOW, run="i2"):
        import core_limit_hold
        core_limit_hold.record_launch_account(self.ws, digest, now=at, seat=SEAT, config_dir=folder, run=run)

    def write(self, rec):
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(rec))

    def core_record(self, **kw):
        return record(**{"account": DIGEST, "limit_state": "allowed", "utilization_5h": 0.3, "accounts": {
            DIGEST: {"source": "statusline", "utilization_5h": 0.3},
            WORKER_DIGEST: {"source": "statusline", "utilization_5h": 0.61, "utilization_7d": 0.2,
                            "limit_state": "allowed", "last_checked": "2026-11-20T11:00:00.000Z"}}, **kw})

    def read(self, own=True, **kw):
        return qs.read(self.ws, now=NOW, worker=kw.pop("worker", "w1"), own_folder=lambda _w: own, **kw)

    # A worker on the core's Claude folder follows the folder's sign-in: the core's block.
    def test_a_shared_folder_worker_reports_the_cores_block(self):
        self.write(self.core_record())
        core = qs.read(self.ws, now=NOW)
        self.launched(DIGEST, folder=CORE_DIR)
        self.assertEqual(self.read(), core)
        self.assertEqual(core["five_hour"]["used_pct"], 30.0)

    def test_a_shared_folder_worker_with_an_old_or_unknown_launch_record_still_reports_the_cores(self):
        self.write(self.core_record())
        core = qs.read(self.ws, now=NOW)
        self.assertEqual(self.read(own=False), core)  # no launch record; the pool gave it no folder
        self.launched(WORKER_DIGEST, folder=OWN_DIR, run="i1")  # the previous run's, on another folder
        self.assertEqual(self.read(own=False), core)
        self.launched(None, folder=CORE_DIR)  # this run's, its account unread
        self.assertEqual(self.read(own=True), core)

    def test_a_shared_folder_worker_of_a_codex_core_sends_no_stale_claude_block(self):
        self.write(self.core_record())
        self.launched(DIGEST, folder=CORE_DIR)
        (self.ws / "state" / "core-runtime.json").write_text(json.dumps({"runtime": "codex"}))
        self.assertIsNone(self.read())
        (self.ws / "state" / "core-runtime.json").write_text(json.dumps({"runtime": "claude"}))
        self.assertEqual(self.read()["five_hour"]["used_pct"], 30.0)

    def test_a_shared_folder_codex_worker_has_no_claude_quota(self):
        self.write(self.core_record())
        self.run_record(runtime="codex")
        self.assertIsNone(self.read(own=False))

    # A worker on its own folder: the account its current run was launched on.
    def test_an_own_folder_worker_on_the_cores_account_gets_that_accounts_numbers(self):
        self.write(self.core_record())
        self.launched(DIGEST)
        self.assertEqual(self.read(), qs.project(self.core_record(), NOW))

    def test_an_own_folder_worker_on_its_own_account_gets_its_own_numbers(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        block = self.read()
        self.assertEqual(block["five_hour"]["used_pct"], 61.0)
        self.assertEqual(block["seven_day"]["used_pct"], 20.0)
        self.assertNotIn("30.0", json.dumps(block))

    def test_a_previous_runs_launch_record_never_speaks_for_the_new_run(self):
        self.write(self.core_record())
        # Written in the same second the new run started: only the run id tells them apart.
        self.launched(WORKER_DIGEST, at=NOW - 3600 + 0.4, run="i1")
        self.assertIsNone(self.read())
        self.assertIsNone(self.read(own=None))  # folder unknown too: still no guess
        self.launched(WORKER_DIGEST, at=NOW - 3600 + 0.4, run=None)  # a record naming no run
        self.assertIsNone(self.read())
        self.launched(WORKER_DIGEST, at=NOW - 7200, run="i2")  # this run's, whatever its time
        self.assertEqual(self.read()["five_hour"]["used_pct"], 61.0)

    def test_an_unknown_account_sends_no_block(self):
        self.write(self.core_record())
        self.assertIsNone(self.read())  # no launch record
        self.launched(None)  # a launch whose account could not be read
        self.assertIsNone(self.read())
        self.launched("9d9d9d" + "0" * 10)  # an account the record holds nothing for
        self.assertIsNone(self.read())

    def test_an_unread_run_sends_no_block(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        for bad in ("../w1", "W1", ""):
            self.assertIsNone(self.read(worker=bad))
        self.assertIsNone(self.read(worker="w2", own=False))  # no records at all
        self.run_record(run_id="")  # a run with no id cannot be matched to its launch record
        self.launched(WORKER_DIGEST, run="")
        self.assertIsNone(self.read(own=False))
        self.run_record(ended="2026-11-20T11:30:00Z")
        self.assertIsNone(self.read(own=False))
        (self.ws / "state" / "workers" / "w1" / "incarnations.json").write_text("{ nope")
        self.assertIsNone(self.read(own=False))

    def test_a_codex_worker_has_no_claude_quota(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        self.run_record(runtime="codex")
        self.assertIsNone(self.read())

    def test_a_stale_entry_projects_as_the_cores_would(self):
        stale = {"source": "statusline", "utilization_5h": 0.61, "limit_state": "allowed",
                 "last_checked": "2026-11-01T00:00:00.000Z"}
        self.write(self.core_record(accounts={WORKER_DIGEST: stale}))
        self.launched(WORKER_DIGEST)
        self.assertEqual(self.read(), qs.project(dict(stale, account=WORKER_DIGEST), NOW))

    def test_a_proxy_record_speaks_for_an_own_folder_worker_only_with_its_label(self):
        self.launched(WORKER_DIGEST)
        self.write(proxy(qs.qa.account_label(WORKER_DIGEST)))
        self.assertIsNotNone(self.read())
        for other in (proxy(qs.qa.account_label(DIGEST)), proxy()):
            self.write(other)
            self.assertIsNone(self.read())

    def test_the_identity_names_run_account_and_folder(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        self.assertEqual(qs.read_worker(self.ws, "w1", lambda _w: True, NOW)[0], ("i2", WORKER_DIGEST, False))
        self.launched(None, folder=CORE_DIR)
        self.assertEqual(qs.read_worker(self.ws, "w1", lambda _w: False, NOW)[0], ("i2", DIGEST, True))
        self.assertEqual(qs.read_worker(self.ws, "w9", None, NOW), (None, None))

    def test_a_change_between_the_identity_and_quota_reads_gives_nothing(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        real = qs._quota_record

        def relaunch_midway(ws):
            raw = real(ws)
            self.run_record(run_id="i3")  # a new run starts while the quota is being read
            self.launched(DIGEST, run="i3")
            return raw
        with mock.patch.object(qs, "_quota_record", side_effect=relaunch_midway):
            self.assertEqual(qs.read_worker(self.ws, "w1", lambda _w: True, NOW), (None, None))
        self.assertEqual(qs.read_worker(self.ws, "w1", lambda _w: True, NOW)[0], ("i3", DIGEST, False))

    def test_the_core_path_is_unchanged(self):
        self.write(self.core_record())
        self.launched(WORKER_DIGEST)
        self.assertEqual(qs.read(self.ws, now=NOW), qs.project(self.core_record(), NOW))


class DebounceKey(unittest.TestCase):
    """A keyed block is held only for the identity it was read with, however close the numbers."""

    def test_a_changed_identity_replaces_the_held_block_at_once(self):
        clock, key = [0.0], ["i1"]
        blocks = [{"v": 1, "five_hour": {"used_pct": 40.0, "resets_at": 1}, "limit_state": "allowed",
                   "last_checked": 1}]
        d = qs.Debounced(lambda: (key[0], blocks[0]), clock=lambda: clock[0], keyed=True)
        self.assertEqual(d()["last_checked"], 1)
        blocks[0] = dict(blocks[0], five_hour={"used_pct": 40.2, "resets_at": 2}, last_checked=2)
        clock[0] = 10.0
        self.assertEqual(d()["last_checked"], 1)  # same identity, under a point: held
        key[0] = "i2"
        self.assertEqual(d()["last_checked"], 2)  # new identity: replaced, not held
        blocks[0] = dict(blocks[0], last_checked=3)
        self.assertEqual(d()["last_checked"], 2)

    def test_an_unknown_identity_or_a_failed_read_holds_nothing(self):
        state = {"got": ("i1", {"v": 1})}

        def reader():
            if isinstance(state["got"], Exception):
                raise state["got"]
            return state["got"]
        d = qs.Debounced(reader, keyed=True)
        self.assertEqual(d(), {"v": 1})
        state["got"] = (None, {"v": 1})
        self.assertIsNone(d())
        state["got"] = ("i1", {"v": 1})
        self.assertEqual(d(), {"v": 1})
        state["got"] = OSError("unread")
        self.assertIsNone(d())

    def test_unkeyed_nothing_changes(self):
        d = qs.Debounced(lambda: {"v": 1})
        self.assertEqual(d(), {"v": 1})


class Debounce(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.value = block()
        self.reads = 0

        def reader():
            self.reads += 1
            if isinstance(self.value, Exception):
                raise self.value
            return self.value
        self.d = qs.Debounced(reader, clock=lambda: self.now)

    def test_under_a_point_holds_the_last_block(self):
        self.assertEqual(self.d(), block())
        self.value = block(40.9, checked=2)
        self.now += 60
        self.assertEqual(self.d(), block())

    def test_a_point_publishes(self):
        self.d()
        self.value = block(41.0)
        self.assertEqual(self.d()["five_hour"]["used_pct"], 41.0)

    def test_a_limit_flip_publishes(self):
        self.d()
        self.value = block(40.2, state="rejected")
        self.assertEqual(self.d()["limit_state"], "rejected")

    def test_five_minutes_refresh_the_held_block(self):
        self.d()
        self.value = block(40.3, checked=9)
        self.now += 299
        self.assertEqual(self.d()["last_checked"], 1)
        self.now += 1
        self.assertEqual(self.d()["last_checked"], 9)

    def test_a_failed_read_keeps_the_last_block(self):
        self.d()
        self.value = OSError("unreadable")
        self.assertEqual(self.d(), block())

    def test_a_record_that_disappears_publishes_none(self):
        self.d()
        self.value = None
        self.assertIsNone(self.d())


def core_row():
    return {"checked_at": 1.0, "agents": [{"id": "core", "role": "core", "alive": True, "motion": "idle",
                                           "condition": "healthy", "reason": None, "since": None}]}


class Heartbeat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.block = CONTRACT["health"]["quota"]
        for name, value in (("_STATE", Path(tmp.name)), ("_heartbeat_retry_at", 0.0),
                            ("_last_heartbeat_at", 0.0), ("_last_core_health", None),
                            ("_core_recovery_refused_until", 0.0), ("_quota_status_refused_until", 0.0),
                            ("_quota_scoped_refused_until", 0.0),
                            ("_HEALTH_COMMAND", None), ("_core_recovery_logged", None),
                            ("_CORE_RECOVERY_READER", None),
                            ("_QUOTA_STATUS_READER", lambda: self.block)):
            p = mock.patch.object(rgb, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, snap=None, force=False, req=None):
        self.sent = []

        def capture(method, path, body, timeout=None):
            self.sent.append(body)
            return req(body) if req else {}
        with mock.patch.object(rgb, "_health_snapshot", return_value=snap), \
                mock.patch.object(rgb, "_req", capture), mock.patch.object(rgb, "_log"):
            ok = rgb._post_heartbeat(set(), force=force)
        return self.sent[-1] if ok and self.sent else None

    def test_the_block_rides_as_the_contract_says(self):
        body = self.beat(core_row(), force=True)
        self.assertEqual(body["health"], CONTRACT["health"])
        self.assertIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])

    def test_a_failing_or_oversized_reader_never_costs_the_beat(self):
        def boom():
            raise OSError("unreadable")
        for reader in (boom, lambda: "nope", lambda: {"pad": "x" * rgb.QUOTA_STATUS_MAX_BYTES}):
            rgb._last_core_health = None
            with mock.patch.object(rgb, "_QUOTA_STATUS_READER", reader):
                body = self.beat(core_row(), force=True)
            self.assertIsNotNone(body)
            self.assertNotIn("quota", body["health"])
            self.assertNotIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])

    def test_a_refused_block_is_resent_without_it_and_held_back(self):
        def refuse(body):
            if "quota" in (body.get("health") or {}):
                raise urllib.error.HTTPError("u", 422, "bad", {}, io.BytesIO(b""))
            return {}
        body = self.beat(core_row(), force=True, req=refuse)
        self.assertEqual(len(self.sent), 3, "with its optional lanes, without them, without the block")
        self.assertNotIn("weekly_all", self.sent[1]["health"]["quota"])
        self.assertNotIn("quota", body["health"])
        self.assertNotIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])
        self.assertGreater(rgb._quota_status_refused_until, time.time())
        self.assertEqual(rgb._core_recovery_refused_until, 0.0)
        nxt = self.beat(core_row(), force=True, req=refuse)
        self.assertEqual((len(self.sent), "quota" in nxt["health"]), (1, False), "held back, one POST")

    def _scoped(self):
        self.block = {**self.block, "weekly_scoped": [{"model": "Opus", "used_pct": 61.0, "resets_at": 1796547600}]}
        return {k: v for k, v in self.block.items() if k not in ("weekly_scoped", "weekly_all")}

    def test_a_broker_refusing_the_weekly_all_lane_gets_the_base_block(self):
        base = self._scoped()
        self.assertIn("weekly_all", self.block)
        body = self.beat(core_row(), force=True, req=self._refuse("weekly_all"))
        self.assertEqual((len(self.sent), body["health"]["quota"]), (2, base))
        self.assertIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])
        self.assertEqual(rgb._quota_status_refused_until, 0.0)

    @staticmethod
    def _refuse(key):
        def req(body):
            quota = (body.get("health") or {}).get("quota")
            if quota is not None and (key is None or key in quota):
                raise urllib.error.HTTPError("u", 422, "bad", {}, io.BytesIO(b""))
            return {}
        return req

    def test_refused_scoped_lanes_fall_back_to_the_base_block(self):
        base = self._scoped()
        body = self.beat(core_row(), force=True, req=self._refuse("weekly_scoped"))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(body["health"]["quota"], base)
        self.assertIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])
        self.assertEqual(rgb._quota_status_refused_until, 0.0)
        nxt = self.beat(core_row(), force=True, req=self._refuse("weekly_scoped"))
        self.assertEqual((len(self.sent), nxt["health"]["quota"]), (1, base), "lanes held back, one POST")

    def test_a_refused_base_block_is_still_omitted_for_the_hour(self):
        self._scoped()
        body = self.beat(core_row(), force=True, req=self._refuse(None))
        self.assertEqual(["quota" in (b.get("health") or {}) for b in self.sent], [True, True, False])
        self.assertNotIn("weekly_scoped", self.sent[1]["health"]["quota"])
        self.assertNotIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])
        self.assertGreater(rgb._quota_status_refused_until, time.time())
        nxt = self.beat(core_row(), force=True, req=self._refuse(None))
        self.assertEqual((len(self.sent), "quota" in nxt["health"]), (1, False), "held back, one POST")

    def test_scoped_lanes_are_tried_again_after_the_bound(self):
        self._scoped()
        self.beat(core_row(), force=True, req=self._refuse("weekly_scoped"))
        later = time.time() + rgb.CORE_RECOVERY_REFUSED_BACKOFF_S + 1
        with mock.patch.object(rgb.time, "time", return_value=later):
            body = self.beat(core_row(), force=True)
        self.assertEqual((len(self.sent), body["health"]["quota"]), (1, self.block))

    def test_an_accepting_broker_gets_the_scoped_block_in_one_post(self):
        self._scoped()
        body = self.beat(core_row(), force=True)
        self.assertEqual((len(self.sent), body["health"]["quota"]), (1, self.block))
        self.assertEqual(rgb._quota_scoped_refused_until, 0.0)

    def test_an_answer_other_than_400_or_422_sets_no_lane_hold(self):
        self._scoped()
        for code in (500, 503, 429, 401):
            def fail(body, code=code):
                raise urllib.error.HTTPError("u", code, "no", {}, io.BytesIO(b""))
            rgb._last_core_health = None
            try:
                self.assertIsNone(self.beat(core_row(), force=True, req=fail))
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 401, "only an auth refusal leaves the beat as an error")
            self.assertEqual(len(self.sent), 1, f"HTTP {code}: no resend")
            self.assertIn("weekly_scoped", self.sent[0]["health"]["quota"])
            self.assertEqual((rgb._quota_scoped_refused_until, rgb._quota_status_refused_until), (0.0, 0.0))
            rgb._heartbeat_retry_at = 0.0
            nxt = self.beat(core_row(), force=True)
            self.assertEqual(nxt["health"]["quota"], self.block, f"HTTP {code}: lanes on the next beat")

    def test_the_largest_block_the_recorder_can_write_fits_the_bound(self):
        import quota_record as qr
        now = 1_800_000_000.0
        rows = [{"kind": "weekly_scoped", "percent": 99.9 - i, "resets_at": qr.iso(now + 86400),
                 "scope": {"model": {"display_name": "M" * 60}}} for i in range(qr.MAX_SCOPED_LANES + 5)]
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})
        self.assertEqual([len(r["model"]) for r in lanes["weekly_scoped"]], [40] * qr.MAX_SCOPED_LANES)
        rec = {"utilization_5h": 9.9999, "resets_at_5h": qr.iso(now + 3600), "utilization_7d": 9.9999,
               "resets_at_7d": qr.iso(now + 86400), "limit_state": "rejected",
               "rejected_until": qr.iso(now + 86400), "last_checked": qr.iso(now),
               "usage_report": {**lanes, "read_at": qr.iso(now), "stale_after_s": 1800}}
        block = qs.project(rec, now=now + 60, scoped=True)
        self.assertEqual(len(block["weekly_scoped"]), qr.MAX_SCOPED_LANES)
        self.assertLessEqual(len(json.dumps(block)), rgb.QUOTA_STATUS_MAX_BYTES)

    def test_a_held_block_does_not_beat_early_and_a_moved_one_does(self):
        clock = [1000.0]
        value = [block()]
        d = qs.Debounced(lambda: value[0], clock=lambda: clock[0])
        with mock.patch.object(rgb, "_QUOTA_STATUS_READER", d):
            self.assertIsNotNone(self.beat(core_row(), force=True))
            value[0] = block(40.5, checked=2)
            self.assertIsNone(self.beat(core_row()), "under a point: the interval stands")
            value[0] = block(42.0)
            self.assertEqual(self.beat(core_row())["health"]["quota"]["five_hour"]["used_pct"], 42.0)

    def test_a_standalone_sparrow_has_no_reader(self):
        with mock.patch.object(rgb, "_QUOTA_STATUS_READER", None):
            body = self.beat(None, force=True)
        self.assertNotIn("health", body)


class EdgeCases(unittest.TestCase):
    def test_an_unreadable_reset_header_leaves_the_reset_unknown(self):
        rec = {"headers": {"anthropic-ratelimit-unified-5h-utilization": "0.5",
                           "anthropic-ratelimit-unified-5h-reset": "soon"}, "limit_state": "allowed"}
        self.assertEqual(qs.project(rec, NOW)["five_hour"], {"used_pct": 50.0, "resets_at": None})
        rec["headers"]["anthropic-ratelimit-unified-5h-reset"] = None
        self.assertIsNone(qs.project(rec, NOW)["five_hour"]["resets_at"])

    def test_a_window_that_appears_or_disappears_publishes(self):
        with_7d = dict(block(), seven_day={"used_pct": 1.0, "resets_at": 2})
        self.assertTrue(qs.moved(block(), with_7d))
        self.assertTrue(qs.moved(with_7d, block()))
        self.assertTrue(qs.moved(None, block()))
        self.assertFalse(qs.moved(None, None))

    def test_a_read_failure_on_the_file_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state").mkdir()
            (Path(tmp) / "state" / "quota-state.json").mkdir()  # a directory: read_text raises OSError
            self.assertIsNone(qs.read(Path(tmp), now=NOW))


class Cli(unittest.TestCase):
    def test_show_prints_the_block_as_it_would_be_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state").mkdir()
            (Path(tmp) / "state" / "quota-state.json").write_text(json.dumps(record(limit_state="allowed")))
            out = io.StringIO()
            with mock.patch.object(qs, "resolve_workspace", return_value=tmp), \
                    mock.patch("claude_account.core_account", return_value="acct-core"), \
                    mock.patch.object(qs.time, "time", return_value=NOW), mock.patch("sys.stdout", out):
                self.assertEqual(qs.main(["show"]), 0)
        shown = json.loads(out.getvalue())
        self.assertEqual(shown["limit_state"], "allowed")
        self.assertNotIn("account", shown)

    def test_anything_else_prints_usage(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(qs.main([]), 2)
            self.assertEqual(qs.main(["show", "extra"]), 2)
        self.assertIn("usage: quota_status.py show", err.getvalue())


class Switch(unittest.TestCase):
    MANIFEST = REPO / "skills" / "quota-tracker" / "manifest.json"

    def test_on_by_default_and_off_by_env(self):
        import skill_config
        self.assertTrue(skill_config.enabled("QUOTA_STATUS_PUBLISH", self.MANIFEST, environ={}))
        self.assertFalse(skill_config.enabled("QUOTA_STATUS_PUBLISH", self.MANIFEST,
                                              environ={"QUOTA_STATUS_PUBLISH": "false"}))

    def test_scoped_weekly_lanes_on_by_default_and_off_by_env(self):
        import skill_config
        self.assertTrue(skill_config.enabled("QUOTA_SCOPED_WEEKLY_PUBLISH", self.MANIFEST, environ={}))
        self.assertFalse(skill_config.enabled("QUOTA_SCOPED_WEEKLY_PUBLISH", self.MANIFEST,
                                              environ={"QUOTA_SCOPED_WEEKLY_PUBLISH": "false"}))


if __name__ == "__main__":
    unittest.main()
