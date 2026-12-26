#!/usr/bin/env python3
"""When a stopped session may start again: the waits, the hourly limit, the holds, and the record.

Run: python3 tests/session-restart-rules.test.py
"""
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import session_restart_rules as R  # noqa: E402

T = 1_800_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)

    def ask(self, now, **kw):
        return R.decide(R.read(self.ws, "a"), now, **kw)

    def crash(self, start, end):
        R.started(self.ws, "a", start)
        R.ended(self.ws, "a", end)


class Waits(Base):
    def test_a_session_never_seen_may_start(self):
        self.assertEqual(self.ask(T)["action"], R.START)

    def test_waits_grow_and_stop_growing(self):
        self.assertEqual([R.wait_after(n) for n in range(9)], [0, 0, 30, 60, 120, 240, 480, 900, 900])
        self.assertEqual(R.wait_after(1000), 900)

    def test_first_restart_at_once_then_each_wait_counts_from_the_end(self):
        self.crash(T, T + 5)
        self.assertEqual(self.ask(T + 5)["action"], R.START)
        self.crash(T + 5, T + 10)
        got = self.ask(T + 10)
        self.assertEqual((got["action"], got["until"]), (R.WAIT, T + 40))
        self.assertEqual(self.ask(T + 39.9)["action"], R.WAIT)
        self.assertEqual(self.ask(T + 40)["action"], R.START)

    def test_a_healthy_run_ends_the_row(self):
        for i in range(3):
            self.crash(T + i, T + i + 0.5)
        R.started(self.ws, "a", T + 100)
        R.alive(self.ws, "a", T + 100 + R.HEALTHY_S - 1)
        self.assertEqual(R.read(self.ws, "a")["failures"], 3)
        R.alive(self.ws, "a", T + 100 + R.HEALTHY_S)
        self.assertEqual(R.read(self.ws, "a")["failures"], 0)
        R.ended(self.ws, "a", T + 800)
        self.assertEqual(self.ask(T + 800)["action"], R.START)

    def test_a_gap_nobody_watched_is_not_a_healthy_run(self):
        self.crash(T, T + 1)
        R.started(self.ws, "a", T + 1)
        R.ended(self.ws, "a", T + 5000)
        self.assertEqual(R.read(self.ws, "a")["failures"], 2)

    def test_one_end_reported_twice_counts_once(self):
        self.crash(T, T + 1)
        R.ended(self.ws, "a", T + 16)
        self.assertEqual((R.read(self.ws, "a")["failures"], R.read(self.ws, "a")["ended_at"]), (1, T + 1))

    def test_a_clock_set_back_does_not_hold_the_session(self):
        for i in range(8):
            self.crash(T + i, T + i + 0.5)
        self.assertEqual(self.ask(T - 86400)["action"], R.START)


class Hourly(Base):
    def six(self):
        for i in range(6):
            self.crash(T + i, T + i + 0.5)

    def test_the_seventh_start_waits_until_the_oldest_is_an_hour_old(self):
        for i in range(5):
            self.crash(T + i, T + i + 0.5)
        self.assertIsNone(self.ask(T + 1000)["tell"])
        self.crash(T + 5, T + 5.5)
        got = self.ask(T + 1000)
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, T + 3600, "hourly"))
        self.assertEqual(self.ask(T + 3600)["action"], R.START)

    def test_the_owner_is_told_once_until_the_session_is_healthy_again(self):
        self.six()
        R.told(self.ws, "a", "hourly")
        self.assertIsNone(self.ask(T + 1000)["tell"])
        self.crash(T + 3600, T + 3601)
        self.assertEqual((self.ask(T + 4501)["action"], self.ask(T + 4501)["tell"]), (R.START, None))
        R.started(self.ws, "a", T + 4501)
        R.alive(self.ws, "a", T + 4501 + R.HEALTHY_S)
        self.assertEqual(R.read(self.ws, "a")["told"], [])

    def test_a_wanted_start_clears_everything_and_is_not_counted(self):
        self.six()
        R.started(self.ws, "a", T + 10, wanted=True)
        r = R.read(self.ws, "a")
        self.assertEqual((r["starts"], r["failures"], r["told"]), ([], 0, []))
        R.ended(self.ws, "a", T + 11)
        self.assertEqual(self.ask(T + 11)["action"], R.START)


class Holds(Base):
    def test_no_internet_waits_without_a_time_and_uses_no_start(self):
        got = self.ask(T, online=False)
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, None, "offline"))
        R.told(self.ws, "a", "offline")
        self.assertIsNone(self.ask(T, online=False)["tell"])
        self.assertEqual((R.read(self.ws, "a")["starts"], self.ask(T)["action"]), ([], R.START))
        R.started(self.ws, "a", T + 1)
        self.assertEqual(self.ask(T + 2, online=False)["tell"], "offline", "the next outage is news")

    def test_the_usage_limit_holds_and_leaves_the_notice_to_its_own_module(self):
        got = self.ask(T, hold={"until": T + 7200})
        self.assertEqual((got["action"], got["until"], got["tell"]), (R.WAIT, T + 7200, None))
        self.assertEqual(self.ask(T + 7200, hold={"until": T + 7200})["action"], R.START)

    def test_the_longest_wait_is_the_answer(self):
        for i in range(6):
            self.crash(T + i, T + i + 0.5)
        self.assertEqual(self.ask(T + 10, hold={"until": T + 60})["until"], T + 3600)
        self.assertEqual(self.ask(T + 10, hold={"until": T + 9000})["until"], T + 9000)

    def test_the_real_hold_record_is_read(self):
        p = self.ws / "state" / "core-limit-hold.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"status": "held", "until": T + 500}))
        self.assertEqual(R.ask(self.ws, "a", T)["until"], T + 500)
        self.assertEqual(R.ask(self.ws, "a", T + 501)["action"], R.START)

    def test_a_meant_stop_stays_stopped_until_a_wanted_start(self):
        R.started(self.ws, "a", T)
        R.stopped(self.ws, "a")
        R.alive(self.ws, "a", T + 0.5)
        self.assertEqual(self.ask(T + 0.5)["action"], R.STOP, "seen alive while it shuts down")
        R.ended(self.ws, "a", T + 1)
        self.assertEqual(self.ask(T + 9999)["action"], R.STOP)
        R.started(self.ws, "a", T + 10000, wanted=True)
        R.ended(self.ws, "a", T + 10001)
        self.assertEqual(self.ask(T + 10001)["action"], R.START)


class Record(Base):
    def test_asking_writes_nothing(self):
        R.ask(self.ws, "a", T)
        self.assertFalse(R.record_path(self.ws, "a").parent.exists())

    def test_an_alive_check_rewrites_nothing_until_something_changes(self):
        R.started(self.ws, "a", T)
        before = R.record_path(self.ws, "a").stat().st_ino
        R.alive(self.ws, "a", T + 15)
        self.assertEqual(R.record_path(self.ws, "a").stat().st_ino, before)

    def test_damaged_records_never_raise_and_never_block(self):
        p = R.record_path(self.ws, "a")
        p.parent.mkdir(parents=True)
        for text in ("", "{", "[]", "null", '{"failures":"x","starts":[null,true,"1"],"ended_at":NaN,"told":7}'):
            p.write_text(text)
            self.assertEqual(self.ask(T)["action"], R.START, text)
        p.write_bytes(b"\xff\xfe")
        self.assertEqual(self.ask(T)["action"], R.START)

    def test_seats_are_separate_and_a_name_cannot_leave_the_folder(self):
        self.crash(T, T + 1)
        self.assertEqual(R.read(self.ws, "b")["failures"], 0)
        for bad in ("", "../x", "a/b", ".hidden", "a\n", "x" * 65):
            with self.assertRaises(ValueError):
                R.record_path(self.ws, bad)

    def test_writers_at_once_lose_nothing(self):
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda i: R.started(self.ws, "a", T + i), range(6)))
        self.assertEqual(R.read(self.ws, "a")["starts"], [T + i for i in range(6)])


class Cli(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(REPO / "src" / "session_restart_rules.py"), "a", *args,
                               "--workspace", str(self.ws)], capture_output=True, text=True, timeout=30)

    def test_exit_codes_and_a_record_that_outlives_the_process(self):
        self.assertEqual(self.run_cli("ask").returncode, 0)
        for _ in range(2):
            self.run_cli("started")
            self.run_cli("ended")
        got = self.run_cli("ask")
        self.assertEqual((got.returncode, json.loads(got.stdout)["action"]), (75, "wait"), got.stderr)
        self.assertEqual(self.run_cli("told").returncode, 2)


if __name__ == "__main__":
    unittest.main()
