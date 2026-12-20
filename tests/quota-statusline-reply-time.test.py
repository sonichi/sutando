#!/usr/bin/env python3
"""A published 7-day figure fell from 98% to 61% inside one reset window. An idle session re-renders the
last numbers it holds, and its transcript moves with lines that are no API reply (a queued message, a
hook, a title), so a reading hours or days old was dated as new and replaced the current one.

Pinned here, through the production writer:
- a reading is dated by the session's last API reply (its transcript or its subagents'); none found, no write;
- only the core or a pool worker writes; another session's account cannot be told apart from its folder's;
- inside an entry's open window a lower reading, or one with another reset, is refused, never merged;
- every status line decision is one line of a capped history;
- the heartbeat block carries the all-models weekly figure as a labelled `weekly_all` lane, from the newer source.

Run: python3 tests/quota-statusline-reply-time.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import io
import json
import os
from contextlib import redirect_stderr
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_SANDBOX = tempfile.TemporaryDirectory()
for _key in ("STATE", "TASK", "RESULT"):  # the gateway bridge module reads its folders at import
    os.environ[f"AGENT_CONNECT_{_key}_DIR"] = str(Path(_SANDBOX.name) / _key.lower())
os.environ["REMOTE_TASK_PROVIDER"] = "remote-gateway"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "packages" / "ag2-sparrow"))

import claude_account as ca
import core_limit_hold as clh
import quota_record as qr
import quota_status as qs

FX = json.loads((ROOT / "tests" / "fixtures" / "account-identity.parity.json").read_text())
CASES = {c["name"]: c for c in FX["cases"]}
ACC_A, ACC_B = CASES["org A"]["oauth_account"], CASES["org B, same email"]["oauth_account"]
T = 1797700000.0
R7 = T + 8.5 * 3600
R5 = T + 3 * 3600
CORE = {"SUTANDO_CORE_SESSION": "1"}
WORKER = {"SUTANDO_WORKER_ID": "w1", "SUTANDO_TMUX_SESSION": "sutando-worker-w1"}


def status(seven, transcript=None, five=10, r7=R7, r5=R5):
    st = {"model": {"id": "claude-fable-5-2"},
          "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": r5},
                          "seven_day": {"used_percentage": seven, "resets_at": r7}}}
    if transcript is not None:
        st["transcript_path"] = str(transcript)
    return st


def reply(at, model="claude-fable-5-2"):
    return {"type": "assistant", "timestamp": qr.iso(at), "message": {"role": "assistant", "model": model}}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.root / "core"
        self.folder.mkdir()
        off = mock.patch.dict(os.environ, {"QUOTA_USAGE_REPORT_ENABLED": "false", "CLAUDE_CONFIG_DIR": str(self.folder)})
        off.start()
        self.addCleanup(off.stop)
        self.sign_in(ACC_A)
        patch = mock.patch.object(ca, "core_config_dir", return_value=str(self.folder))
        patch.start()
        self.addCleanup(patch.stop)
        self.a, self.b = ca.account_digest(ACC_A), ca.account_digest(ACC_B)
        if self.TRACKED:  # the launcher recorded both seats' launch account
            clh.record_launch_account(self.ws, self.a, now=T - 3600)
            clh.record_launch_account(self.ws, self.a, now=T - 3600, seat=WORKER["SUTANDO_TMUX_SESSION"],
                                      config_dir=str(self.folder))

    TRACKED = True

    def sign_in(self, acct):
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))

    def transcript(self, name, lines, mtime=None):
        path = self.root / f"{name}.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def write(self, st, now, env=CORE):
        with mock.patch.dict(os.environ, env):
            return qr.record_statusline(self.ws, st, now=now, config_dir=str(self.folder),
                                        core_dir=str(self.folder))

    def rec(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())

    def history(self):
        path = qr.history_path(self.ws)
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class ReplyTime(Base):
    def test_an_idle_sessions_old_reading_does_not_replace_a_newer_one(self):
        busy = self.transcript("busy", [reply(T)], mtime=T)
        self.assertTrue(self.write(status(98, busy), now=T + 5))
        idle = self.transcript("idle", [reply(T - 2 * 86400), {"type": "queue-operation", "timestamp": qr.iso(T + 600)}],
                               mtime=T + 600)
        self.assertFalse(self.write(status(61, idle), now=T + 620))
        rec = self.rec()
        self.assertEqual((rec["utilization_7d"], rec["last_checked"]), (0.98, qr.iso(T)))
        self.assertEqual(rec["accounts"][self.a]["utilization_7d"], 0.98)
        self.assertEqual(qs.project(rec, now=T + 620)["seven_day"]["used_pct"], 98.0)

    def test_last_checked_is_the_reply_time_not_the_transcripts_last_change(self):
        t = self.transcript("t", [reply(T), {"type": "attachment", "timestamp": qr.iso(T + 900)}], mtime=T + 900)
        self.assertTrue(self.write(status(50, t), now=T + 960))
        self.assertEqual(self.rec()["last_checked"], qr.iso(T))

    def test_a_reply_in_a_subagent_transcript_dates_the_reading(self):
        t = self.transcript("sess", [reply(T)], mtime=T)
        subs = self.root / "sess" / "subagents"
        subs.mkdir(parents=True)
        (subs / "agent-x.jsonl").write_text(json.dumps(reply(T + 300)) + "\n")
        self.assertEqual(qr.observed_at(status(50, t), now=T + 400), T + 300)

    def test_no_reply_no_write(self):
        cases = {
            "no transcript named": status(50),
            "transcript gone": status(50, self.root / "gone.jsonl"),
            "only non-reply lines": status(50, self.transcript("n", [{"type": "attachment", "timestamp": qr.iso(T)}])),
            "a synthetic turn is not a reply": status(50, self.transcript(
                "s", [{"type": "assistant", "timestamp": qr.iso(T), "message": {"model": "<synthetic>"}}])),
        }
        for name, st in cases.items():
            with self.subTest(name):
                self.assertIsNone(qr.observed_at(st, now=T + 10))
                self.assertFalse(self.write(st, now=T + 10))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_the_read_is_bounded_to_the_transcript_tail(self):
        filler = [{"type": "attachment", "pad": "x" * 1000}] * (qr.TRANSCRIPT_TAIL_BYTES // 1000 + 8)
        t = self.transcript("long", [reply(T)] + filler)
        self.assertIsNone(qr.observed_at(status(50, t), now=T + 10))

    def test_an_unreadable_subagent_folder_leaves_the_main_transcripts_reply(self):
        t = self.transcript("u", [reply(T)])
        with mock.patch.object(Path, "glob", side_effect=OSError):
            self.assertEqual(qr.observed_at(status(50, t), now=T + 10), T)

    def test_a_reply_stamped_in_the_future_is_dated_now(self):
        t = self.transcript("f", [reply(T + 3600)])
        self.assertEqual(qr.observed_at(status(50, t), now=T), T)


class Placement(Base):
    def test_a_session_that_is_neither_core_nor_worker_files_nothing_after_an_in_place_switch(self):
        t = self.transcript("helper", [reply(T)])
        self.sign_in(ACC_B)
        self.assertFalse(self.write(status(61, t, r7=R7 + 3 * 86400), now=T + 61, env={}))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        with mock.patch.dict(os.environ, {}):
            self.assertFalse(qr.record_rate_limit(self.ws, now=T + 62, config_dir=str(self.folder),
                                                  core_dir=str(self.folder)))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_an_unreadable_placement_writes_nothing(self):
        t = self.transcript("x", [reply(T)])
        with mock.patch.object(clh, "session_seat", side_effect=OSError):
            self.assertFalse(self.write(status(40, t), now=T + 5))
        self.assertEqual(self.history()[-1]["reason"], "not the core or a pool worker")

    def test_the_core_and_a_worker_are_placed(self):
        t = self.transcript("w", [reply(T)])
        self.assertTrue(self.write(status(40, t), now=T + 5, env=WORKER))
        self.assertTrue(self.write(status(41, self.transcript("c", [reply(T + 1)])), now=T + 6, env=CORE))
        self.assertEqual(self.rec()["utilization_7d"], 0.41)


class Tracking(Base):
    """Placement says where a session runs; only its launch record says which account it is on. A missing,
    null or corrupt record is untracked, never "unchanged": nothing is filed, so no wrong high latches."""

    TRACKED = False
    LAUNCH = ws_file = None

    def launch_record(self, kind):
        path = self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE
        if kind == "null":
            clh.record_launch_account(self.ws, None, now=T - 3600)
        elif kind == "corrupt":
            path.write_text("{not json")
        return path

    def test_an_untracked_core_files_nothing_across_a_switch(self):
        for kind in ("missing", "null", "corrupt"):
            with self.subTest(kind):
                self.launch_record(kind)
                self.sign_in(ACC_A)
                self.assertFalse(self.write(status(98, self.transcript("a", [reply(T)])), now=T + 5))
                self.sign_in(ACC_B)
                self.assertFalse(self.write(status(98, self.transcript("a2", [reply(T)])), now=T + 65))
                fresh = self.transcript("b", [reply(T + 120)])
                self.assertFalse(self.write(status(61, fresh, r7=R7 + 86400), now=T + 125))
                self.assertFalse((self.ws / "state" / "quota-state.json").exists())
                self.assertEqual(self.history()[-1]["reason"], "account not tracked")

    def test_a_tracked_core_moved_in_place_files_the_new_accounts_reading_and_latches_nothing(self):
        clh.record_launch_account(self.ws, self.a, now=T - 3600)
        a_reply = status(98, self.transcript("a", [reply(T)]))
        clh.observe_session_use(self.ws, a_reply, CORE, now=T + 5)
        self.assertTrue(self.write(a_reply, now=T + 5))
        self.sign_in(ACC_B)
        clh.observe_session_switch(self.ws, None, T + 60)
        cached = status(98, self.transcript("a2", [reply(T + 61)]))
        clh.observe_session_use(self.ws, cached, CORE, now=T + 62)
        self.assertFalse(self.write(cached, now=T + 62), "the cached A reply is filed under neither account")
        fresh = dict(status(61, self.transcript("b", [reply(T + 120)]), r7=R7 + 86400, r5=R5 + 1800),
                     cost={"total_api_duration_ms": 10})
        clh.observe_session_use(self.ws, fresh, CORE, now=T + 121)
        self.assertTrue(self.write(fresh, now=T + 121))
        rec = self.rec()
        self.assertEqual((rec["accounts"][self.b]["utilization_7d"], rec["accounts"][self.a]["utilization_7d"]),
                         (0.61, 0.98))
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.b, 0.61))

    def test_a_launch_record_that_cannot_be_written_leaves_the_seat_untracked(self):
        clh.record_launch_account(self.ws, self.a, now=T - 7200)          # the last run's record
        err = io.StringIO()
        with mock.patch.object(clh, "write_status", side_effect=OSError), redirect_stderr(err):
            self.assertFalse(clh.record_launch_account(self.ws, self.b, now=T - 3600))
        self.assertIn("not tracked", err.getvalue())
        self.assertIsNone(clh.running_account(self.ws), "never the last run's account")
        self.assertFalse(self.write(status(50, self.transcript("x", [reply(T)])), now=T + 5))
        self.assertTrue(clh.record_launch_account(self.ws, self.a, now=T))
        self.assertFalse(clh.record_launch_account(self.ws, None, now=T))


class LaunchRun(Base):
    """A launch record is the session's only when it names the session's own launch: the core's
    SUTANDO_CORE_LAUNCH_ID or a worker's incarnation id, both set before the record is written. A record
    from another launch, one a failed write could not replace or remove, is untracked, and nothing is
    filed. The rule needs no successful write to be safe."""

    TRACKED = False

    def core(self, launch):
        return {**CORE, "SUTANDO_CORE_LAUNCH_ID": launch} if launch else dict(CORE)

    def reading(self, name="r", at=T):
        return status(50, self.transcript(name, [reply(at)]))

    def test_a_failed_write_whose_cleanup_also_fails_files_nothing_under_the_old_account(self):
        clh.record_launch_account(self.ws, self.a, now=T - 7200, run="launch-1")
        with mock.patch.object(clh, "write_status", side_effect=OSError), \
                mock.patch.object(Path, "unlink", side_effect=OSError), redirect_stderr(io.StringIO()):
            self.assertFalse(clh.record_launch_account(self.ws, self.b, now=T - 60, run="launch-2"))
        self.assertTrue((self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).exists(), "the old record survived")
        self.assertFalse(self.write(self.reading(), now=T + 5, env=self.core("launch-2")))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.assertEqual(self.history()[-1]["reason"], "account not tracked")

    def test_a_normal_launch_is_tracked_and_a_relaunch_never_trusts_the_previous_record(self):
        clh.record_launch_account(self.ws, self.a, now=T - 60, run="launch-1")
        self.assertTrue(self.write(self.reading("a"), now=T + 5, env=self.core("launch-1")))
        self.assertFalse(self.write(self.reading("b", T + 60), now=T + 65, env=self.core("launch-2")))
        self.assertFalse(self.write(self.reading("c", T + 70), now=T + 75, env=self.core(None)),
                         "a session without the id never takes a record that names one")

    def test_a_record_and_a_core_that_both_predate_launch_ids_still_match(self):
        clh.record_launch_account(self.ws, self.a, now=T - 60)
        self.assertTrue(self.write(self.reading(), now=T + 5, env=self.core(None)))
        self.assertFalse(self.write(self.reading("n", T + 60), now=T + 65, env=self.core("launch-2")))

    def test_a_worker_is_tracked_by_its_incarnation_id(self):
        seat = WORKER["SUTANDO_TMUX_SESSION"]
        clh.record_launch_account(self.ws, self.a, now=T - 60, seat=seat, config_dir=str(self.folder), run="inc-1")
        own = {**WORKER, "SUTANDO_WORKER_INCARNATION_ID": "inc-1"}
        self.assertTrue(self.write(self.reading("w1"), now=T + 5, env=own))
        other = {**WORKER, "SUTANDO_WORKER_INCARNATION_ID": "inc-2"}
        self.assertFalse(self.write(self.reading("w2", T + 60), now=T + 65, env=other))

    def test_a_worker_started_before_the_id_reached_its_session_matches_the_pools_open_run(self):
        seat = WORKER["SUTANDO_TMUX_SESSION"]
        clh.record_launch_account(self.ws, self.a, now=T - 60, seat=seat, config_dir=str(self.folder), run="inc-1")
        base = self.ws / "state" / "workers" / "w1"
        base.mkdir(parents=True)
        (base / "current.json").write_text(json.dumps({"incarnation_id": "inc-1"}))
        runs = [{"incarnation_id": "inc-1", "tmux": {"session_name": seat}, "runtime": "claude"}]
        (base / "incarnations.json").write_text(json.dumps({"incarnations": runs}))
        self.assertTrue(self.write(self.reading("p1"), now=T + 5, env=WORKER))
        (base / "current.json").write_text(json.dumps({"incarnation_id": "inc-2"}))
        runs.append({"incarnation_id": "inc-2", "tmux": {"session_name": seat}, "runtime": "claude"})
        (base / "incarnations.json").write_text(json.dumps({"incarnations": runs}))
        self.assertFalse(self.write(self.reading("p2", T + 60), now=T + 65, env=WORKER))

    def legacy(self, **record):
        canonical = self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE
        canonical.unlink(missing_ok=True)
        (self.ws / clh.LAUNCH_ACCOUNT_FILE).write_text(json.dumps({"account": self.a, "at": T - 60, **record}))

    def test_only_the_legacy_copy_left_counts_with_a_matching_launch_id_alone(self):
        cases = {"no launch id, the session has one": ({}, "launch-2"),
                 "another launch's id": ({"run": "launch-1"}, "launch-2"),
                 "neither has an id": ({}, None)}
        for i, (name, (record, launch)) in enumerate(cases.items()):
            with self.subTest(name):
                self.legacy(**record)
                self.assertFalse(self.write(self.reading(f"l{i}", T + i), now=T + i + 1, env=self.core(launch)))
                self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.legacy(run="launch-3")
        self.assertTrue(self.write(self.reading("l9", T + 50), now=T + 51, env=self.core("launch-3")))

    def test_a_failed_write_removes_the_canonical_and_the_legacy_copy(self):
        clh.record_launch_account(self.ws, self.a, now=T - 7200, run="launch-1")
        (self.ws / clh.LAUNCH_ACCOUNT_FILE).write_text(json.dumps({"account": self.a, "run": "launch-1"}))
        with mock.patch.object(clh, "write_status", side_effect=OSError), redirect_stderr(io.StringIO()):
            self.assertFalse(clh.record_launch_account(self.ws, self.b, now=T - 60, run="launch-2"))
        self.assertFalse((self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).exists())
        self.assertFalse((self.ws / clh.LAUNCH_ACCOUNT_FILE).exists())
        self.assertFalse(self.write(self.reading(), now=T + 5, env=self.core("launch-1")))

    def test_a_rate_limit_stop_on_another_account_than_the_one_in_use_is_not_filed(self):
        clh.record_launch_account(self.ws, self.a, now=T - 60, run="launch-1")
        self.sign_in(ACC_B)
        with mock.patch.dict(os.environ, self.core("launch-1")), \
                mock.patch.object(qr, "_account_change", return_value=None):
            self.assertFalse(qr.record_rate_limit(self.ws, now=T + 5, config_dir=str(self.folder),
                                                  core_dir=str(self.folder)))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def swapped(self, first, then, legacy=False):
        """A reader of the launch record that serves `first` once, then `then`: a relaunch between reads.
        With `legacy`, the canonical file is absent and only the workspace-root copy is served."""
        real, reads = Path.read_text, []

        def read_text(path, *args, **kw):
            if legacy and path.name.startswith("core-launch-account") and path.parent.name == "state":
                raise FileNotFoundError(path)
            if path.name.startswith("core-launch-account"):
                reads.append(path.name)
                return json.dumps(first if len(reads) == 1 else then)
            return real(path, *args, **kw)
        return mock.patch.object(Path, "read_text", read_text), reads

    def test_a_record_replaced_between_reads_never_files_under_the_next_launchs_account(self):
        old = {"account": self.a, "at": T - 600, "run": "launch-1"}
        new = {"account": self.b, "at": T - 5, "run": "launch-2"}
        clh.record_launch_account(self.ws, self.a, now=T - 600, run="launch-1")
        self.sign_in(ACC_B)
        fresh = status(10, self.transcript("s", [reply(T)]), r7=R7 + 86400, r5=R5 + 1800)
        patch, reads = self.swapped(old, new)
        with patch:
            self.assertFalse(self.write(fresh, now=T + 5, env=self.core("launch-1")))
        self.assertEqual(len(reads), 1, "one read of the launch record on the write path")
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.assertEqual(self.history()[-1]["decision"], "refused")

    def test_the_legacy_copy_is_read_once_on_the_write_path_too(self):
        old = {"account": self.a, "at": T - 600, "run": "launch-1"}
        new = {"account": self.b, "at": T - 5, "run": "launch-2"}
        self.sign_in(ACC_B)
        patch, reads = self.swapped(old, new, legacy=True)
        with patch:
            self.assertFalse(self.write(status(10, self.transcript("l", [reply(T)])), now=T + 5,
                                        env=self.core("launch-1")))
        self.assertEqual(reads, [clh.LAUNCH_ACCOUNT_FILE])
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_a_workers_record_is_read_once_on_the_write_path_too(self):
        seat = WORKER["SUTANDO_TMUX_SESSION"]
        clh.record_launch_account(self.ws, self.a, now=T - 600, seat=seat, config_dir=str(self.folder), run="inc-1")
        self.sign_in(ACC_B)
        old = {"account": self.a, "at": T - 600, "run": "inc-1", "config_dir": str(self.folder)}
        new = {"account": self.b, "at": T - 5, "run": "inc-2", "config_dir": str(self.folder)}
        patch, reads = self.swapped(old, new)
        with patch:
            self.assertFalse(self.write(status(10, self.transcript("w", [reply(T)])), now=T + 5,
                                        env={**WORKER, "SUTANDO_WORKER_INCARNATION_ID": "inc-1"}))
        self.assertEqual(len(reads), 1)
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_the_gate_records_the_launch_id_the_launcher_set(self):
        with mock.patch.dict(os.environ, {"SUTANDO_CORE_LAUNCH_ID": "launch-9"}), \
                mock.patch.object(clh, "resolve_workspace", return_value=self.ws), \
                mock.patch.object(clh, "handle_owner_actions"), \
                mock.patch.object(clh, "launch_identity", return_value=("m", self.a)), \
                mock.patch.object(clh, "decide", return_value=mock.Mock(launch=True)):
            self.assertEqual(clh.main(["gate", "--cwd", str(self.root)]), 0)
        record = json.loads((self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).read_text())
        self.assertEqual((record["account"], record["run"]), (self.a, "launch-9"))

    def test_the_launcher_gives_each_core_launch_its_own_id(self):
        import subprocess
        stub = self.root / "bin"
        stub.mkdir()
        for tool in ("lsof", "launchctl", "pgrep"):
            (stub / tool).write_text("#!/bin/sh\nexit 1\n")
            (stub / tool).chmod(0o755)
        script = ROOT / "src" / "agent" / "claude" / "cli" / "start-cli.sh"
        env = {"HOME": str(self.root), "PATH": f"{stub}:/usr/bin:/bin:/usr/sbin:/sbin", "QUOTA_STATUSLINE_ENABLED": "false"}
        ids = []
        for _ in range(2):
            out = subprocess.run(["bash", str(script), "--print-core-env"], env=env, capture_output=True, text=True,
                                 timeout=60).stdout.splitlines()
            ids += [line.split("=", 1)[1] for line in out if line.startswith("SUTANDO_CORE_LAUNCH_ID=")]
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(ids) and ids[0] != ids[1])


class Correction(Base):
    """How a stored high value is corrected. A value this writer stored came from a tracked session's own
    account, dated by its reply, and usage never falls inside a window: there is no in-window lowering
    path, only the next window. An entry without that provenance (written before it existed) is not
    held to the window rules, so a wrong high left by an older writer is corrected by the next reading."""

    def test_a_reply_dated_high_is_corrected_only_by_the_next_window(self):
        self.assertTrue(self.write(status(98, self.transcript("h", [reply(T)])), now=T + 1))
        self.assertFalse(self.write(status(3, self.transcript("l", [reply(T + 60)])), now=T + 61))
        self.assertTrue(self.write(status(3, self.transcript("n", [reply(R7 + 60)]), r7=R7 + 7 * 86400,
                                          r5=R7 + 3600), now=R7 + 61))
        self.assertEqual(self.rec()["utilization_7d"], 0.03)

    def test_an_entry_without_provenance_is_corrected_by_a_tracked_reply(self):
        legacy = {"source": "statusline", "last_checked": qr.iso(T), "utilization_7d": 0.98,
                  "resets_at_7d": qr.iso(R7), "utilization_5h": 0.5, "resets_at_5h": qr.iso(R5),
                  "limit_state": "allowed", "account": self.a, "accounts": {}}
        legacy["accounts"][self.a] = {k: v for k, v in legacy.items() if k not in ("account", "accounts")}
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(legacy))
        self.assertTrue(self.write(status(61, self.transcript("c", [reply(T + 60)])), now=T + 61))
        rec = self.rec()
        self.assertEqual((rec["utilization_7d"], rec["dated_by"]), (0.61, "reply"))
        self.assertFalse(self.write(status(40, self.transcript("d", [reply(T + 120)])), now=T + 121),
                         "from then on it is held to the window rules")


class SafetyNet(Base):
    def seed(self, seven=98):
        self.assertTrue(self.write(status(seven, self.transcript("seed", [reply(T)])), now=T + 1))

    def test_a_lower_reading_in_the_same_window_is_refused(self):
        self.seed()
        self.assertFalse(self.write(status(61, self.transcript("n", [reply(T + 60)])), now=T + 61))
        self.assertEqual(self.rec()["utilization_7d"], 0.98)
        self.assertEqual(self.history()[-1]["reason"], "7d lower within its window")

    def test_a_reading_whose_reset_differs_from_the_open_window_is_refused(self):
        self.seed()
        for r7 in (R7 + 3 * 86400, R7 - 3600):
            with self.subTest(r7=r7):
                self.assertFalse(self.write(status(99, self.transcript("d", [reply(T + 60)]), r7=r7), now=T + 61))
                self.assertEqual(self.history()[-1]["reason"], "7d reset differs from the open window")
        self.assertEqual(self.rec()["resets_at_7d"], qr.iso(R7))

    def test_after_the_reset_a_new_window_is_taken_and_the_ended_one_is_not(self):
        self.seed()
        after = R7 + 60
        ended = self.transcript("e", [reply(after)])
        self.assertFalse(self.write(status(98, ended, r5=after + 3600), now=after + 1))
        self.assertEqual(self.history()[-1]["reason"], "7d window has ended")
        fresh = self.transcript("f", [reply(after + 5)])
        self.assertTrue(self.write(status(2, fresh, r7=R7 + 7 * 86400, r5=after + 3600), now=after + 6))
        self.assertEqual(self.rec()["utilization_7d"], 0.02)

    def test_a_window_the_entry_does_not_hold_is_not_compared(self):
        self.assertTrue(self.write(dict(status(98, self.transcript("s", [reply(T)])),
                                        rate_limits={"seven_day": {"used_percentage": 98, "resets_at": R7}}), now=T + 1))
        self.assertTrue(self.write(status(98, self.transcript("t", [reply(T + 60)]), five=1), now=T + 61))
        self.assertEqual(self.rec()["utilization_5h"], 0.01)

    def test_an_equal_or_higher_reading_in_the_window_is_taken(self):
        self.seed()
        self.assertTrue(self.write(status(98, self.transcript("e", [reply(T + 60)])), now=T + 61))
        self.assertTrue(self.write(status(99, self.transcript("h", [reply(T + 120)])), now=T + 121))
        self.assertEqual(self.rec()["utilization_7d"], 0.99)


class History(Base):
    def test_each_decision_is_one_line_with_its_reason_and_no_identity(self):
        busy = self.transcript("b", [reply(T)])
        self.write(status(98, busy), now=T + 5)
        self.write(status(61, self.transcript("i", [reply(T - 86400)])), now=T + 10)
        self.write(status(50, busy), now=T + 15, env={})
        first, second, third = self.history()
        self.assertEqual((first["decision"], first["reason"], first["seat"]), ("written", None, "core"))
        self.assertEqual(first["account"], self.a[-4:])
        self.assertEqual(first["offered"], {"5h": [10.0, int(R5)], "7d": [98.0, int(R7)]})
        self.assertEqual(first["replied_at"], qr.iso(T))
        self.assertEqual(first["model"], "claude-fable-5-2")
        self.assertEqual((second["decision"], second["reason"]), ("refused", "older than the record"))
        self.assertEqual(second["before"]["7d"], [98.0, int(R7)])
        self.assertEqual((third["seat"], third["reason"]), (None, "not the core or a pool worker"))
        text = qr.history_path(self.ws).read_text()
        for leak in ("@", "Org A", self.a):
            self.assertNotIn(leak, text)

    def test_a_held_history_lock_skips_the_line_and_a_broken_one_never_raises(self):
        from file_lock import locked_file
        path = qr.history_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_file(path.with_name(path.name + ".lock")):
            qr.append_history(self.ws, {"i": 1})
        self.assertFalse(path.exists())
        path.mkdir()
        qr.append_history(self.ws, {"i": 2})
        self.assertTrue(path.is_dir())

    def test_the_history_is_capped_by_one_rotation(self):
        with mock.patch.object(qr, "MAX_HISTORY_BYTES", 600):
            for i in range(20):
                qr.append_history(self.ws, {"i": i, "pad": "x" * 100})
        path = qr.history_path(self.ws)
        rotated = path.with_name(path.name + ".1")
        self.assertLess(path.stat().st_size, 600 + 200)
        self.assertLess(rotated.stat().st_size, 600 + 200)
        self.assertEqual(json.loads(path.read_text().splitlines()[-1])["i"], 19)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir() if not p.name.endswith(".lock")),
                         [path.name, rotated.name])


class WeeklyAll(unittest.TestCase):
    def rec(self, seven=0.61, checked=T, read_at=T + 300, weekly=98.0, ttl=1800, r7=R7):
        return {"source": "statusline", "last_checked": qr.iso(checked), "utilization_7d": seven,
                "resets_at_7d": qr.iso(r7), "limit_state": "allowed",
                "usage_report": {"weekly_all": {"used_pct": weekly, "resets_at": qr.iso(R7)},
                                 "weekly_scoped": [{"model": "Fable", "used_pct": 100.0, "resets_at": qr.iso(R7)}],
                                 "read_at": qr.iso(read_at), "stale_after_s": ttl}}

    def test_a_newer_usage_report_gives_seven_day_and_the_labelled_lane(self):
        block = qs.project(self.rec(), now=T + 400)
        self.assertEqual(block["seven_day"], {"used_pct": 98.0, "resets_at": int(R7)})
        self.assertEqual(block["weekly_all"], {"used_pct": 98.0, "resets_at": int(R7), "source": "usage_report",
                                               "as_of": int(T + 300)})
        self.assertEqual(block["last_checked"], int(T))

    def test_a_newer_status_line_reading_wins(self):
        block = qs.project(self.rec(seven=0.99, checked=T + 600), now=T + 700)
        self.assertEqual(block["seven_day"]["used_pct"], 99.0)
        self.assertEqual((block["weekly_all"]["source"], block["weekly_all"]["as_of"]), ("statusline", int(T + 600)))

    def test_a_stale_report_is_never_the_source(self):
        block = qs.project(self.rec(ttl=60), now=T + 400)
        self.assertEqual(block["seven_day"]["used_pct"], 61.0)
        self.assertEqual(block["weekly_all"]["source"], "statusline")

    def test_sub_second_times_are_compared_in_full(self):
        rec = self.rec(seven=0.98, weekly=61.0)
        rec["last_checked"] = qr.iso(T + 0.1)
        rec["usage_report"]["read_at"] = qr.iso(T + 0.9)
        lane = qs.weekly_all(rec, now=T + 5)
        self.assertEqual((lane["source"], lane["used_pct"], lane["as_of"]), ("usage_report", 61.0, int(T)))

    def test_no_record_no_lane(self):
        self.assertIsNone(qs.weekly_all(None, now=T))

    def test_a_status_line_window_that_has_reset_is_not_the_lane(self):
        rec = self.rec(r7=T - 60)
        rec.pop("usage_report")
        self.assertIsNone(qs.weekly_all(rec, now=T + 400))


class AfterReset(unittest.TestCase):
    """A window whose reset has passed is never published as current: not as `seven_day`, `five_hour`,
    `weekly_all` or a scoped lane, in the full block or the one a broker refusing optional lanes gets."""

    def rec(self, reply_at=T, report_at=None, report_reset=R7 + 7 * 86400):
        rec = {"source": "statusline", "last_checked": qr.iso(reply_at), "limit_state": "allowed",
               "utilization_5h": 0.9, "resets_at_5h": qr.iso(R5), "utilization_7d": 0.98, "resets_at_7d": qr.iso(R7)}
        if report_at is not None:
            rec["usage_report"] = {"weekly_all": {"used_pct": 3.0, "resets_at": qr.iso(report_reset)},
                                   "session": {"used_pct": 4.0, "resets_at": qr.iso(report_at + 3600)},
                                   "weekly_scoped": [{"model": "Fable", "used_pct": 5.0, "resets_at": qr.iso(report_reset)}],
                                   "read_at": qr.iso(report_at), "stale_after_s": 1800}
        return rec

    @staticmethod
    def shapes(block):
        from ag2_sparrow import remote_gateway_bridge as rgb
        return {"full": block, "without optional lanes": rgb._without_scoped_lanes(block) if block else None}

    def test_no_fresh_reply_and_no_fresh_report_publishes_no_stale_window(self):
        after = R7 + 60
        for name, rec in {"no report": self.rec(),
                          "a stale report": self.rec(report_at=T, report_reset=R7)}.items():
            for shape, block in self.shapes(qs.project(rec, now=after, scoped=True)).items():
                with self.subTest(name, shape=shape):
                    self.assertIsNone(block, "no current window: no block, as when there is no reading")
        five_only = dict(self.rec(), resets_at_7d=qr.iso(after + 86400))
        for shape, block in self.shapes(qs.project(five_only, now=R5 + 60, scoped=True)).items():
            with self.subTest("the 5-hour window alone has reset", shape=shape):
                self.assertNotIn("five_hour", block)
                self.assertEqual(block["seven_day"]["used_pct"], 98.0)

    def test_a_scoped_lane_whose_reset_has_passed_is_left_out(self):
        rec = self.rec(report_at=R7 - 60, report_reset=R7)
        rec["usage_report"]["weekly_scoped"].append({"model": "Opus", "used_pct": 7.0, "resets_at": qr.iso(R7 + 86400)})
        block = qs.project(dict(rec, resets_at_7d=qr.iso(R7 + 86400)), now=R7 + 10, scoped=True)
        self.assertEqual([lane["model"] for lane in block["weekly_scoped"]], ["Opus"])

    def test_a_fresh_reply_after_the_reset_is_shown(self):
        after = R7 + 60
        rec = dict(self.rec(reply_at=after), utilization_7d=0.01, resets_at_7d=qr.iso(R7 + 7 * 86400),
                   resets_at_5h=qr.iso(after + 3600), utilization_5h=0.02)
        for shape, block in self.shapes(qs.project(rec, now=after + 5, scoped=True)).items():
            with self.subTest(shape=shape):
                self.assertEqual((block["seven_day"]["used_pct"], block["five_hour"]["used_pct"]), (1.0, 2.0))

    def test_with_only_a_fresh_report_the_windows_follow_it(self):
        after = R7 + 60
        for shape, block in self.shapes(qs.project(self.rec(report_at=after), now=after + 5, scoped=True)).items():
            with self.subTest(shape=shape):
                self.assertEqual(block["seven_day"], {"used_pct": 3.0, "resets_at": int(R7 + 7 * 86400)})
                self.assertEqual(block["five_hour"], {"used_pct": 4.0, "resets_at": int(after + 3600)})
        full = qs.project(self.rec(report_at=after), now=after + 5, scoped=True)
        self.assertEqual((full["weekly_all"]["source"], full["weekly_scoped"][0]["used_pct"]), ("usage_report", 5.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
