#!/usr/bin/env python3
"""When a stopped session may start again: one start per claim, the waits, the limits, the record.

Run: python3 tests/session-restart-rules.test.py
"""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import core_limit_hold as clh  # noqa: E402
import session_restart_rules as R  # noqa: E402

T = 1_800_000_000.0
CLI = [sys.executable, str(REPO / "src" / "session_restart_rules.py"), "a"]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(os.path.realpath(tmp.name))
        self.dir = R.default_dir(self.ws)
        self.me = R.keeper_of(os.getpid())

    def claim(self, now, **kw):
        return R.claim(self.dir, "a", kw.pop("keeper", self.me), now, **kw)

    def start(self, now, **kw):
        got = self.claim(now, **kw)
        self.assertEqual(got["action"], R.START, got)
        return got["start_id"]

    def crash(self, start, end):
        R.ended(self.dir, "a", self.start(start), end)

    def rec(self):
        return R.read(self.dir, "a")

    def watch(self, sid, start, seconds, step=30):
        for at in range(step, seconds + 1, step):
            R.alive(self.dir, "a", sid, start + at)

    def crashes(self, n, at=T):
        """`n` quick crashes in a row, each as early as the waits allow; returns the last end."""
        for _ in range(n):
            got = self.claim(at)
            if got["action"] != R.START:
                at = got["until"]
                got = self.claim(at)
            R.ended(self.dir, "a", got["start_id"], at + 1)
            at += 1
        return at


class OneStart(Base):
    def test_a_claim_records_its_start_and_the_next_one_waits(self):
        sid = self.start(T)
        self.assertEqual((self.rec()["starts"], self.rec()["start_id"]), ([T], sid))
        got = self.claim(T + 1)
        self.assertEqual((got["action"], got["start_id"]), (R.WAIT, sid))

    def test_keepers_at_the_same_moment_get_one_start(self):
        for n in range(3):
            ws = self.ws / str(n)
            go = time.time() + 1.5
            code = ("import sys,time;sys.path.insert(0,sys.argv[1]);import os,session_restart_rules as R;"
                    "me=R.keeper_of(os.getpid());time.sleep(max(0,float(sys.argv[3])-time.time()));"
                    "print(R.claim(sys.argv[2],'a',me)['action']);time.sleep(1)")
            ps = [subprocess.Popen([sys.executable, "-c", code, str(REPO / "src"), str(ws), str(go)],
                                   stdout=subprocess.PIPE, text=True) for _ in range(4)]
            self.assertEqual(sorted(p.communicate(timeout=30)[0].strip() for p in ps), ["start"] + ["wait"] * 3)

    def test_a_keeper_that_dies_before_the_launch_still_used_a_start(self):
        at, starts = T, 0
        while at < T + 3000:
            got = self.claim(at)
            if got["action"] == R.START:
                starts += 1
            elif got["start_id"]:
                R.ended(self.dir, "a", got["start_id"], at)
            at += 5
        self.assertEqual(starts, R.MAX_STARTS)

    def test_a_second_keeper_waits_while_the_first_lives(self):
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        them = R.keeper_of(other.pid)
        self.crash(T, T + 1)
        R.ended(self.dir, "a", self.start(T + 2), T + 3)
        got = self.claim(T + 900, keeper=them)
        self.assertEqual(got["action"], R.WAIT)
        self.assertIn(str(os.getpid()), got["reason"])
        self.assertEqual(self.rec()["keeper"], self.me, "the one it names stays on record")

    def test_a_keeper_that_lives_but_reports_nothing_is_told_once(self):
        other = R.keeper_of(os.getppid())
        sid = self.start(T)
        R.alive(self.dir, "a", sid, T + 300)
        self.assertEqual(self.claim(T + 899, keeper=other)["tell"], [])
        got = self.claim(T + 900, keeper=other)
        self.assertEqual((got["action"], got["tell"]), (R.WAIT, ["keeper-silent"]))
        R.told(self.dir, "a", "keeper-silent", T + 900)
        self.assertEqual(self.claim(T + 990, keeper=other)["tell"], [])
        R.alive(self.dir, "a", sid, T + 1000)
        self.assertEqual(self.claim(T + 1600, keeper=other)["tell"], ["keeper-silent"], "silent once more")

    def test_a_dead_keeper_or_its_reused_pid_is_taken_over(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        for at, old in ((T, {"pid": gone.pid, "started": None}),
                        (T + 5000, {"pid": os.getppid(), "started": "2001-01-01T00:00:00Z"})):
            self.crash(at, at + 1) if self.rec()["keeper"] else None
            with R._update(self.dir, "a", at + 2) as r:
                r["keeper"] = old
            sid = self.start(at + 100)
            self.assertEqual(self.rec()["keeper"], self.me)
            R.ended(self.dir, "a", sid, at + 101)

    def test_a_keeper_whose_start_time_was_once_unread_is_still_itself(self):
        unread = dict(self.me, started=None)
        R.ended(self.dir, "a", self.start(T, keeper=unread), T + 1)
        self.assertEqual(self.claim(T + 2, keeper=R.keeper_of(os.getppid()))["action"], R.WAIT,
                         "a live keeper of unknown age is not taken for a dead one")
        self.start(T + 2)


class Waits(Base):
    def test_waits_grow_and_stop_growing(self):
        self.assertEqual([R.wait_after(n) for n in range(9)], [0, 0, 30, 60, 120, 240, 480, 900, 900])
        self.assertEqual(R.wait_after(1000), 900)

    def test_first_restart_at_once_then_each_wait_counts_from_the_end(self):
        self.crash(T, T + 5)
        self.crash(T + 5, T + 10)
        got = self.claim(T + 10)
        self.assertEqual((got["action"], got["until"]), (R.WAIT, T + 40))
        self.assertEqual(self.claim(T + 39.9)["action"], R.WAIT)
        self.start(T + 40)

    def test_ten_minutes_seen_alive_end_the_row(self):
        end = self.crashes(3)
        sid = self.start(end + 60)
        self.watch(sid, end + 60, 570)
        self.assertEqual(self.rec()["failures"], 3)
        self.watch(sid, end + 60, 600)
        self.assertEqual(self.rec()["failures"], 0)

    def test_a_night_asleep_is_not_a_healthy_run(self):
        end = self.crashes(4)
        sid = self.start(end + 120)
        R.alive(self.dir, "a", sid, end + 135)
        R.alive(self.dir, "a", sid, end + 135 + 8 * 3600)
        self.assertEqual(self.rec()["failures"], 4)

    def test_a_clock_set_back_keeps_the_waits_and_they_still_end(self):
        end = self.crashes(6)
        self.assertGreater(self.claim(end)["until"], end + 1000)
        for back in (5, 86400):
            got = self.claim(end - back)
            self.assertEqual(got["action"], R.WAIT, back)
            self.assertLessEqual(got["until"], end - back + 3600)
        self.start(end - 86400 + 3600)

    def test_reports_about_an_older_start_change_nothing(self):
        old = self.start(T)
        R.ended(self.dir, "a", old, T + 1)
        self.crash(T + 2, T + 3)
        before = self.rec()
        self.assertEqual(R.alive(self.dir, "a", old, T + 4), R.IGNORED)
        self.assertEqual(R.ended(self.dir, "a", old, T + 4), R.IGNORED)
        self.assertEqual(self.rec(), before)


class Limits(Base):
    def test_the_seventh_start_waits_until_the_oldest_is_an_hour_old(self):
        end = self.crashes(6)
        got = self.claim(end + 500)
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, T + 3600, ["hourly"]))
        R.told(self.dir, "a", "hourly", end + 501)
        self.assertEqual(self.claim(end + 502)["tell"], [])
        self.start(T + 3600)

    def test_a_session_that_dies_after_each_healthy_run_is_told_once_a_day(self):
        at, tells = T, []
        while at < T + 2 * 86400:
            got = self.claim(at)
            tells += [(at, n) for n in got["tell"]]
            for n in got["tell"]:
                R.told(self.dir, "a", n, at)
            self.watch(got["start_id"], at, 600, 60)
            R.ended(self.dir, "a", got["start_id"], at + 616)
            at += 616
        self.assertEqual([n for _, n in tells], ["daily", "daily"])
        self.assertGreaterEqual(tells[1][0] - tells[0][0], 86400)

    def test_no_internet_waits_without_a_time_and_uses_no_start(self):
        got = self.claim(T, online=False)
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, None, ["offline"]))
        R.told(self.dir, "a", "offline", T)
        self.assertEqual((self.claim(T + 1, online=False)["tell"], self.rec()["starts"]), ([], []))
        self.crash(T + 2, T + 3)
        self.assertEqual(self.claim(T + 4, online=False)["tell"], ["offline"], "the next outage is news")

    def test_a_usage_limit_holds_uses_no_start_and_is_asked_only_when_due(self):
        asked = []

        def limit(now):
            asked.append(now)
            return {"until": T + 7200, "reason": "limit"} if now < T + 7200 else None
        got = self.claim(T, limit=limit)
        self.assertEqual((got["action"], got["until"], got["reason"]), (R.WAIT, T + 7200, "limit"))
        self.assertEqual((self.rec()["starts"], self.rec()["start_id"]), ([], None))
        sid = self.start(T + 7200, limit=limit)
        self.claim(T + 7201, limit=limit)
        R.ended(self.dir, "a", sid, T + 7202)
        self.crash(T + 7203, T + 7204)
        self.assertEqual(self.claim(T + 7205, limit=limit)["until"], T + 7234)
        self.assertEqual(asked, [T, T + 7200])


class EngineLimit(Base):
    """The usage limit is the engine's own decision, not only a hold someone else wrote."""

    def test_a_limit_only_the_provider_record_shows_holds_the_start(self):
        self.provider_says_no()
        got = self.claim(T, limit=R.usage_limit(self.ws))
        self.assertEqual((got["action"], got["start_id"]), (R.WAIT, None), got)
        self.assertGreaterEqual(got["until"], T + 500)
        self.assertEqual(clh.read_hold(self.ws)["status"], "held", "and the engine recorded it")

    def provider_says_no(self):
        when = datetime.fromtimestamp(T - 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        lane = "anthropic-ratelimit-unified"
        (self.ws / "state").mkdir(exist_ok=True)
        (self.ws / "state" / "quota-state.json").write_text(json.dumps({
            "available": False, "last_checked": when,
            "headers": {f"{lane}-status": "rejected", f"{lane}-5h-status": "rejected",
                        f"{lane}-5h-utilization": "1.0", f"{lane}-5h-reset": str(int(T + 500))},
            "recent_rejections": [{"ts": when, "status": 429, "path": "/v1/messages", "model": "claude-opus-5-6",
                                   "snippet": '{"error":{"type":"rate_limit_error","message":"usage limit"}}'}]}))

    def unread(self, at, why):
        """The answer when the limit cannot be read: wait 5 min, tell once, use no start."""
        got = self.claim(at, limit=R.usage_limit(self.ws))
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, at + 300, ["limit-unread"]), got)
        self.assertIn(why, got["reason"])
        self.assertEqual((self.rec()["starts"], self.rec()["start_id"]), ([], None))

    def test_a_held_lock_on_the_engines_record_ends_in_a_wait_and_blocks_no_stop(self):
        self.provider_says_no()
        lock = clh._state_lock(self.ws, clh._hold_file(None))
        scratch = self.ws / "tmp"
        scratch.mkdir()
        with lock, mock.patch.object(R, "LIMIT_TIMEOUT_S", 2.0), ThreadPoolExecutor(1) as pool, \
                mock.patch.object(tempfile, "tempdir", str(scratch)), \
                mock.patch.dict(os.environ, {"TMPDIR": str(scratch)}):
            asked = pool.submit(self.unread, T, "no answer")
            time.sleep(1)
            before = time.monotonic()
            R.stopped(self.dir, "a", T)
            self.assertLess(time.monotonic() - before, 0.5, "the owner's stop goes in while it is asked")
            asked.result(timeout=20)
        self.assertEqual(list(scratch.iterdir()), [], "a killed check leaves nothing")
        self.assertEqual(self.claim(T + 1)["action"], R.STOP)

    def test_a_check_that_fails_is_told_once_and_again_after_it_worked(self):
        (self.ws / "state").mkdir()
        (self.ws / "state" / "core-limit-hold.json").write_text(json.dumps({"status": "held", "until": T + 9e4}))
        self.unread(T, "failed")
        R.told(self.dir, "a", "limit-unread", T)
        self.assertEqual(self.claim(T + 300, limit=R.usage_limit(self.ws))["tell"], [])
        (self.ws / "state" / "core-limit-hold.json").unlink()
        self.start(T + 600, limit=R.usage_limit(self.ws))
        self.assertEqual(self.rec()["told"], {})

    def test_a_linked_state_or_results_folder_is_never_written_through(self):
        self.provider_says_no()
        for name in ("state", "results", "tasks"):
            ws, other = self.ws / f"ws-{name}", self.ws / f"other-{name}"
            ws.mkdir()
            other.mkdir()
            (other / "quota-state.json").write_bytes((self.ws / "state" / "quota-state.json").read_bytes())
            (ws / name).symlink_to(other)
            with self.assertRaises(R.Unusable):
                R.usage_limit(ws)(T)
            self.assertEqual([p.name for p in other.iterdir()], ["quota-state.json"], name)

    def test_folders_swapped_for_links_during_the_check_are_not_followed(self):
        self.provider_says_no()
        (self.ws / "results").mkdir()
        (self.ws / "other").mkdir()
        real = clh.launch_gate

        def swap(*a, **kw):
            for name in ("state", "results", "tasks"):
                (self.ws / name).rename(self.ws / f"hers-{name}")
                (self.ws / name).symlink_to(self.ws / "other")
            return real(*a, **kw)
        with mock.patch.object(clh, "launch_gate", swap):
            self.assertGreaterEqual(R._limit_now(self.ws, None, None, T)["until"], T + 500)
        self.assertEqual(list((self.ws / "other").iterdir()), [])
        hold = json.loads((self.ws / "hers-state" / "core-limit-hold.json").read_text())
        self.assertEqual((hold["status"], hold["notice_queued"]), ("held", True))
        self.assertEqual([p.name for p in (self.ws / "hers-results").iterdir()], [hold["notice"]])
        with self.assertRaises(R.Unusable):
            R._limit_now(self.ws, None, None, T)
        self.assertEqual(list((self.ws / "other").iterdir()), [])

    def test_a_whole_limit_leaves_the_same_records_as_the_launchers_own_gate(self):
        (self.ws / "state").mkdir()
        hers, plain = self.ws / "hers", self.ws / "plain"
        task = "source: ag2space\naccess_tier: owner\ntask: hello\n"
        for ws in (hers, plain):
            for name in ("state", "tasks"):
                (ws / name).mkdir(parents=True)
            (ws / "tasks" / "task-before.txt").write_text(task)
        self.provider_says_no()
        limited = (self.ws / "state" / "quota-state.json").read_bytes()

        def both(at):
            R._limit_now(hers, None, None, at)
            clh.launch_gate(plain, now=at)
            seen = []
            for ws in (hers, plain):
                hold = json.loads((ws / "state" / "core-limit-hold.json").read_text())
                seen.append((hold, sorted(p.name for p in (ws / "results").glob("*")),
                             sorted(p.name for p in (ws / "tasks").iterdir()), clh.held_task_ids(ws)))
            self.assertEqual(*seen)
            return seen[0]
        for ws in (hers, plain):
            (ws / "state" / "quota-state.json").write_bytes(limited)
        self.assertEqual(both(T)[0]["present_at_hold"], ["task-before"])
        for ws in (hers, plain):
            (ws / "tasks" / "task-during.txt").write_text(task)
        self.assertEqual(both(T + 60)[3], {"task-during"})
        hold, _, waiting, kept = both(T + 9 * 3600)
        self.assertNotEqual(hold["status"], "held")
        self.assertEqual((kept, waiting), ({"task-during"}, ["task-before.txt", "task-during.txt"]))
        self.assertEqual((hers / "tasks" / "task-during.txt").read_text(), task)

    def test_a_link_in_place_of_a_state_file_is_neither_read_nor_written_through(self):
        self.provider_says_no()
        away = self.ws / "away.json"
        away.write_text(json.dumps({"status": "held", "until": T + 9000, "reason": "not hers"}))
        (self.ws / "state" / "core-limit-hold.json").symlink_to(away)
        (self.ws / "state" / "a-folder").mkdir()
        os.mkfifo(self.ws / "state" / "a-pipe")
        before = away.read_bytes()
        self.assertLess(R._limit_now(self.ws, None, None, T)["until"], T + 9000)
        self.assertEqual(away.read_bytes(), before)
        self.assertFalse((self.ws / "state" / "core-limit-hold.json").is_symlink())
        lock = self.ws / "state" / clh.hold_lock_name()
        lock.unlink()
        lock.symlink_to(away)
        with self.assertRaises(OSError):
            R._limit_now(self.ws, None, None, T)

    def test_a_check_leaves_no_copy_and_no_scrap_behind(self):
        self.provider_says_no()
        scratch = self.ws / "tmp"
        scratch.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(scratch)):
            R._limit_now(self.ws, None, None, T)
            R._limit_now(self.ws, None, None, T + 1)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual([p.name for p in (self.ws / "state").iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(len(list((self.ws / "results").iterdir())), 1, "one notice")

    def test_a_stop_that_lands_during_the_check_wins(self):
        def limit(now):
            R.stopped(self.dir, "a", T)
        self.assertEqual(self.claim(T, limit=limit)["action"], R.STOP)
        self.assertEqual(self.rec()["starts"], [])

    def test_a_worker_seat_reads_its_own_hold(self):
        clh._write_hold(self.ws, {"status": "held", "until": T + 50, "reason": "r"}, "w1")
        self.assertEqual(self.claim(T, limit=R.usage_limit(self.ws, seat="w1"))["until"], T + 50)
        self.start(T + 51, limit=R.usage_limit(self.ws, seat="w1"))


class Stops(Base):
    def test_a_stop_stays_until_a_wanted_start(self):
        sid = self.start(T)
        R.stopped(self.dir, "a", T + 1)
        self.assertEqual(R.alive(self.dir, "a", sid, T + 2), R.STOP)
        self.assertEqual(self.claim(T + 2)["action"], R.STOP)
        R.ended(self.dir, "a", sid, T + 3)
        self.assertEqual((self.claim(T + 9999)["action"], self.rec()["failures"]), (R.STOP, 0))
        R.wanted(self.dir, "a", T + 10000)
        self.start(T + 10000)
        self.assertEqual(self.rec()["starts"], [], "asked for, so not counted")

    def test_a_wanted_restart_clears_the_waits_and_its_end_is_no_crash(self):
        end = self.crashes(6)
        R.wanted(self.dir, "a", end)
        sid = self.start(end)
        R.wanted(self.dir, "a", end + 5)
        R.ended(self.dir, "a", sid, end + 6)
        self.assertEqual(self.rec()["failures"], 0)
        self.start(end + 6)

    def test_a_wanted_restart_that_never_came_does_not_excuse_a_later_crash(self):
        sid = self.start(T)
        R.wanted(self.dir, "a", T + 1)
        self.watch(sid, T, 660)
        R.ended(self.dir, "a", sid, T + 700)
        self.assertEqual(self.rec()["failures"], 1)


class Record(Base):
    def test_a_damaged_record_waits_for_a_person_and_says_so(self):
        good = R.fresh()
        for text in ("", "{", "[]", "null", "[" * 100000, "{}", json.dumps(dict(good, starts=[None])),
                     json.dumps(dict(good, extra=1)), json.dumps(dict(good, ended_at=float("nan"))),
                     json.dumps(dict(good, stopped=0)), json.dumps(dict(good, start_id="x"))):
            self.dir.mkdir(parents=True, exist_ok=True)
            R.record_path(self.dir, "a").write_text(text)
            sid = self.claim(T)["start_id"]
            self.assertTrue(sid, "a session may run: look first")
            self.assertEqual(self.claim(T + 1)["start_id"], sid)
            R.ended(self.dir, "a", sid, T + 1)
            for at in (T + 1, T + 2):
                got = self.claim(at)
                self.assertEqual((got["action"], got["until"], got["tell"], got["start_id"]),
                                 (R.WAIT, None, ["damaged"], None), text[:40])
        R.told(self.dir, "a", "damaged", T + 2)
        self.assertEqual((self.claim(T + 3)["tell"], self.rec()["failures"]), ([], 0))
        R.wanted(self.dir, "a", T + 4)
        self.start(T + 4)

    def test_a_record_damaged_while_the_session_runs_never_starts_a_second_one(self):
        old = self.start(T)
        R.record_path(self.dir, "a").write_text("{")
        self.assertEqual(R.alive(self.dir, "a", old, T + 1), R.IGNORED)
        got = self.claim(T + 2)
        self.assertEqual((got["action"], got["tell"]), (R.WAIT, ["damaged"]))
        self.assertEqual(R.alive(self.dir, "a", got["start_id"], T + 3), R.GO_ON)
        R.wanted(self.dir, "a", T + 4)
        self.assertEqual(self.claim(T + 5)["start_id"], got["start_id"], "the first one still runs")
        R.ended(self.dir, "a", got["start_id"], T + 6)
        self.start(T + 7)

    def test_a_held_lock_ends_in_a_wait(self):
        self.start(T)
        with open(R.record_path(self.dir, "a").with_suffix(".lock")) as f, mock.patch.object(R, "LOCK_WAIT_S", 0.2):
            fcntl.flock(f, fcntl.LOCK_EX)
            before = time.monotonic()
            self.assertIn("locked", self.claim(T + 1)["reason"])
            self.assertLess(time.monotonic() - before, 2)
            with self.assertRaises(R.Unusable):
                R.alive(self.dir, "a", "x", T + 1)

    def test_links_are_not_followed(self):
        away = self.ws / "away"
        away.mkdir()
        self.dir.parent.mkdir(parents=True)
        for target in (away, self.ws / "nowhere"):
            self.dir.symlink_to(target)
            self.assertEqual(self.claim(T)["action"], R.WAIT)
            self.dir.unlink()
        self.dir.mkdir()
        (away / "r").write_text(json.dumps(R.fresh()))
        R.record_path(self.dir, "a").symlink_to(away / "r")
        self.assertEqual(self.claim(T)["tell"], ["damaged"])
        R.record_path(self.dir, "b").with_suffix(".lock").symlink_to(away / "l")
        self.assertEqual(R.claim(self.dir, "b", self.me, T)["action"], R.WAIT)
        self.assertEqual([p.name for p in away.iterdir()], ["r"])

    def test_a_folder_that_cannot_be_written_waits(self):
        self.crash(T, T + 1)
        self.dir.chmod(0o500)
        self.addCleanup(self.dir.chmod, 0o700)
        self.assertIn("cannot be written", self.claim(T + 2)["reason"])
        self.assertEqual(R.claim(self.dir, "b", self.me, T)["action"], R.WAIT)

    def test_seats_are_separate_and_a_name_cannot_leave_the_folder(self):
        self.start(T)
        self.assertEqual(R.read(self.dir, "b"), R.fresh())
        for bad in ("", "../x", "a/b", ".hidden", "a\n", "x" * 65):
            with self.assertRaises(ValueError):
                R.record_path(self.dir, bad)


class Cli(Base):
    def cli(self, *args):
        return subprocess.run([*CLI, *args, "--workspace", str(self.ws)], capture_output=True, text=True, timeout=30)

    def test_a_round_through_the_command_line(self):
        me = ("--keeper", str(os.getpid()))
        got = self.cli("claim", *me, "--hold-seat", "w1")
        self.assertEqual(got.returncode, 0, got.stderr)
        sid = json.loads(got.stdout)["start_id"]
        self.assertEqual(self.cli("alive", sid).stdout.strip(), R.GO_ON)
        self.assertEqual(self.cli("claim", *me).returncode, 75)
        self.assertEqual(self.cli("stopped").returncode, 0)
        self.assertEqual(self.cli("alive", sid).returncode, 75)
        self.assertEqual(self.cli("ended", sid).returncode, 0)
        self.assertEqual(json.loads(self.cli("claim", *me).stdout)["action"], R.STOP)
        self.assertTrue(json.loads(self.cli("show").stdout)["stopped"])
        for bad in (("claim",), ("claim", "--keeper", "0"), ("alive",), ("told", "x"), ("wanted", "x")):
            self.assertEqual(self.cli(*bad).returncode, 2, bad)

    def test_a_linked_state_folder_is_refused_for_the_default_record_only(self):
        (self.ws / "away").mkdir()
        (self.ws / "state").symlink_to(self.ws / "away")
        got = self.cli("claim", "--keeper", str(os.getpid()))
        self.assertEqual((got.returncode, json.loads(got.stdout)["action"]), (75, R.WAIT))
        self.assertEqual(self.cli("stopped").returncode, 1)
        got = self.cli("claim", "--keeper", str(os.getpid()), "--record-dir", str(self.ws / "mine"))
        self.assertEqual(json.loads(got.stdout)["tell"], ["limit-unread"])
        self.assertEqual(list((self.ws / "away").iterdir()), [])

    def test_a_record_folder_elsewhere(self):
        self.cli("claim", "--keeper", str(os.getpid()), "--hold-seat", "w1", "--record-dir", str(self.ws / "mine"))
        self.assertEqual((R.read(self.ws / "mine", "a")["start_id"] is None, self.dir.exists()), (False, False))


if __name__ == "__main__":
    unittest.main()
