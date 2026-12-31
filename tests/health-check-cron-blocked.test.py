#!/usr/bin/env python3
"""A scheduled job whose runs fold into an answered task is reported as blocked, and nothing else is.
Run: python3 tests/health-check-cron-blocked.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["SUTANDO_TELEMETRY"] = "0"
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, REPO / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hc = load("hc_cron_blocked", "src/health-check.py")
runner = load("runner_cron_blocked", "src/cron-runner.py")
import cron_task_id  # noqa: E402
import local_task_protocol  # noqa: E402

HOST = "test-host"
BLOCKED = "blocked by an answered task"
DAY = 86400


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        for d in ("tasks", "results", "state", f"hosts/{HOST}"):
            (self.ws / d).mkdir(parents=True)
        # Noon, so a daily slot is always hours past due whatever time the suite runs.
        t = time.localtime()
        self.now = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 12, 0, 0, 0, 0, -1)))
        for target, value in (("WORKSPACE_DIR", self.ws), ("_host_label", lambda: HOST)):
            p = mock.patch.object(hc, target, value)
            p.start()
            self.addCleanup(p.stop)
        for target, value in (("WORKSPACE", self.ws), ("TASKS_DIR", self.ws / "tasks")):
            p = mock.patch.object(runner, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.entries = []

    def job(self, name, cron="*/30 * * * *", **extra):
        self.entries.append({"name": name, "cron": cron, "launchd": True, "prompt": "go", **extra})
        (self.ws / "hosts" / HOST / "crons.json").write_text(json.dumps(self.entries))

    def task(self, name, at, suffix=".txt"):
        f = self.ws / "tasks" / f"{cron_task_id.task_id(name, at * 1000)}{suffix}"
        f.write_text(f"id: {f.stem}\nsource: cron\ntask: go\n")
        return f

    def answer(self, task, at, body="[no-send] done\n", live=False):
        d = self.ws / "results" if live else local_task_protocol.archive_month_dir(
            self.ws / "results", time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)))
        d.mkdir(parents=True, exist_ok=True)
        f = d / task.name
        f.write_text(body)
        os.utime(f, (at, at))
        return f

    def fold(self, name, task, at=None):
        """The production scheduler folds a run into `task`, as it does when retiring it fails."""
        import task_archive
        clock = mock.patch.object(runner.time, "time", lambda: self.now if at is None else at)
        with mock.patch.object(task_archive, "archive_file", return_value=False), clock:
            self.assertEqual(runner.emit_task(name, {"prompt": "go"}), task)

    def blocked(self, name, at=None, **kw):
        self.job(name, **kw)
        t = self.task(name, self.now - 2 * DAY)
        self.answer(t, self.now - 2 * DAY + 60)
        self.fold(name, t, at)
        return t

    def check(self):
        return hc.check_cron_blocked()

    def punctuality(self):
        class Noon(__import__("datetime").datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(self.now, tz)
        with mock.patch("datetime.datetime", Noon):
            return hc.check_daily_cron_punctuality()["detail"]


class TestNamesEveryBlockedJob(Case):
    def test_every_blocked_job_is_named_with_its_task_whatever_its_schedule(self):
        files = {n: self.blocked(n, cron=c) for n, c in (
            ("half-hourly-sync", "*/30 * * * *"), ("daily-digest", "0 6 * * *"),
            ("weekday-scan", "0 0-23 * * 0-6"))}
        r = self.check()
        self.assertEqual(r["status"], "warn")
        for name, f in files.items():
            self.assertIn(f"{name}: {BLOCKED} ({f.name})", r["detail"])

    def test_the_check_changes_nothing(self):
        self.blocked("half-hourly-sync")
        snap = lambda: sorted((str(p), p.stat().st_mtime_ns) for p in self.ws.rglob("*"))  # noqa: E731
        before = snap()
        self.check()
        self.assertEqual(snap(), before)

    def test_it_is_part_of_the_full_run(self):
        self.assertIn("check_cron_blocked", hc.run_all_checks.__code__.co_names)


class TestDailyPunctualityNamesTheBlock(Case):
    def test_every_blocked_daily_job_says_blocked_not_that_the_schedule_did_not_fire(self):
        files = [self.blocked(n, cron="0 6 * * *") for n in ("daily-digest", "daily-scan")]
        detail = self.punctuality()
        for f in files:
            self.assertIn(f"{BLOCKED} ({f.name})", detail)
        self.assertNotIn("the schedule itself did not fire", detail)

    def test_a_run_folded_before_todays_slot_does_not_explain_today(self):
        self.blocked("daily-digest", cron="0 6 * * *", at=self.now - DAY)
        self.assertIn("the schedule itself did not fire", self.punctuality())

    def test_a_job_with_no_leftover_task_keeps_its_wording(self):
        self.blocked("daily-digest", cron="0 6 * * *").unlink()
        detail = self.punctuality()
        self.assertIn("the schedule itself did not fire", detail)
        self.assertNotIn(BLOCKED, detail)


class TestNoFalseAlarm(Case):
    def assert_quiet(self):
        r = self.check()
        self.assertEqual((r["status"], BLOCKED + " (" in r["detail"]), ("ok", False), r)
        self.assertNotIn(BLOCKED, self.punctuality())

    def leftover(self, **answer):
        self.job("daily-digest", cron="0 6 * * *")
        t = self.task("daily-digest", self.now - 2 * DAY)
        if answer:
            self.answer(t, self.now - 2 * DAY, **answer)
        return t

    def test_a_task_still_being_worked_on(self):
        self.fold("daily-digest", self.leftover())
        self.assert_quiet()

    def test_an_answer_not_delivered_yet(self):
        self.fold("daily-digest", self.leftover(live=True))
        self.assert_quiet()

    def test_a_live_answer_beside_an_archived_one_is_not_delivered_yet(self):
        t = self.blocked("daily-digest", cron="0 6 * * *")
        self.answer(t, self.now - DAY, live=True)
        self.assert_quiet()

    def test_an_empty_archived_result_is_no_answer(self):
        self.fold("daily-digest", self.leftover(body=" \n"))
        self.assert_quiet()

    def test_no_run_folded_since_the_answer(self):
        t = self.leftover()
        self.fold("daily-digest", t, self.now - 3600)
        self.answer(t, self.now - 60)
        self.assert_quiet()

    def test_a_slot_dropped_as_late_is_not_a_fold(self):
        self.leftover(body="done\n")
        state = self.ws / "state/cron-runner-state.json"
        state.write_text(json.dumps({"daily-digest": self.now - DAY}))
        emit = mock.Mock()
        with mock.patch.object(runner, "STATE_FILE", state), mock.patch.object(runner, "emit_task", emit), \
                mock.patch.object(runner, "CRONS_FILE", self.ws / "hosts" / HOST / "crons.json"), \
                mock.patch.object(runner, "local_core_alive", lambda *_: True):
            runner.run(self.now)
        emit.assert_not_called()
        self.assertEqual(json.loads(state.read_text())["daily-digest"], self.now)
        self.assert_quiet()

    def test_a_fold_into_another_task_does_not_blame_this_one(self):
        self.blocked("daily-digest", cron="0 6 * * *").unlink()
        other = self.task("daily-digest", self.now - DAY)
        self.answer(other, self.now - DAY)
        self.assert_quiet()

    def test_a_fold_into_a_task_that_is_no_longer_first(self):
        t = self.blocked("daily-digest", cron="0 6 * * *")
        t.unlink()
        self.task("daily-digest", self.now - 60)
        self.assert_quiet()

    def test_jobs_the_scheduler_does_not_emit_tasks_for(self):
        self.blocked("session-job", launchd=False)
        self.blocked("shell-job", shell_command="true")
        self.assert_quiet()

    def test_no_config_is_skipped(self):
        self.assertEqual(self.check()["status"], "ok")

    def test_a_fresh_install_without_a_fold_record(self):
        self.leftover(body="done\n")
        self.assert_quiet()

    def test_a_malformed_fold_entry(self):
        self.blocked("daily-digest", cron="0 6 * * *")
        (self.ws / "state" / cron_task_id.FOLDS_FILE).write_text('{"daily-digest": "never"}')
        self.assert_quiet()


class TestUnknownIsNotBlocked(Case):
    def test_an_unreadable_disposition_is_unchecked_and_hides_no_other_job(self):
        bad, good = self.blocked("bad-job"), self.blocked("good-job")
        real = hc.task_disposition.task_disposition

        def disposition(ws, tid):
            if tid == bad.stem:
                raise PermissionError("denied")
            return real(ws, tid)
        with mock.patch.object(hc.task_disposition, "task_disposition", disposition):
            r = self.check()
        self.assertEqual(r["status"], "warn")
        self.assertIn("could not check: bad-job (PermissionError)", r["detail"])
        self.assertNotIn(bad.name, r["detail"])
        self.assertIn(good.name, r["detail"])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs file modes that bind")
    def test_a_result_or_archive_folder_that_cannot_be_read_is_unchecked(self):
        t = self.blocked("daily-digest")
        result = next((self.ws / "results/archive").rglob(t.name))
        for path, mode in ((result, 0o600), (result.parent, 0o700), (self.ws / "results/archive", 0o700)):
            with self.subTest(path.name):
                path.chmod(0)
                try:
                    r = self.check()
                finally:
                    path.chmod(mode)
                self.assertEqual(r["status"], "warn")
                self.assertIn("could not check: daily-digest (PermissionError)", r["detail"])
                self.assertNotIn(BLOCKED, r["detail"])
        self.assertIn(t.name, self.check()["detail"])

    def test_any_disposition_but_answered_is_not_blocked(self):
        self.blocked("daily-digest")
        for word in ("pending", "claimed", "archived", "missing", "something-new"):
            with self.subTest(word), mock.patch.object(
                    hc.task_disposition, "task_disposition", lambda *_: word):
                self.assertEqual(self.check()["status"], "ok")

    def test_an_unreadable_fold_record_checks_nothing(self):
        self.blocked("daily-digest")
        for body in ("{", "[]"):
            with self.subTest(body):
                (self.ws / "state" / cron_task_id.FOLDS_FILE).write_text(body)
                r = self.check()
                self.assertEqual(r["status"], "warn")
                self.assertIn("could not check: daily-digest", r["detail"])
                self.assertNotIn(BLOCKED, r["detail"])


class TestFoldRecord(Case):
    def test_a_record_that_cannot_be_written_never_costs_the_fire(self):
        t = self.task("digest", self.now)
        with mock.patch.object(runner, "_atomic_write_text", side_effect=OSError("full")):
            self.assertEqual(runner.emit_task("digest", {"prompt": "go"}), t)

    def test_jobs_keep_their_own_entries_and_a_damaged_record_is_replaced(self):
        record = self.ws / "state" / cron_task_id.FOLDS_FILE
        record.write_text("[]")
        tasks = {n: self.task(n, self.now) for n in ("a-job", "b-job")}
        for n in tasks:
            runner.emit_task(n, {"prompt": "go"})
        self.assertEqual({n: f["task"] for n, f in json.loads(record.read_text()).items()},
                         {n: t.stem for n, t in tasks.items()})


class TestOutstandingTasks(Case):
    IGNORED = ("-late-duplicate.txt", "-1798000001.txt", ".no-task.1798000001.txt",
               ".claimed-w1.txt", ".txt.archive-failed")

    def test_names_the_scheduler_ignores_are_not_outstanding(self):
        for suffix in self.IGNORED:
            self.task("digest", 1798000000, suffix)
        self.task("digest-extra", 1798000000)
        self.assertEqual(cron_task_id.outstanding_tasks(self.ws / "tasks", "digest"), [])

    def test_oldest_first_by_stamp_and_only_directly_in_tasks(self):
        new, old = self.task("a b/c", 1798000000), self.task("a b/c", 179800000)
        (self.ws / "tasks/archive").mkdir()
        (self.ws / "tasks/archive" / old.name).write_text("")
        self.assertEqual(cron_task_id.outstanding_tasks(self.ws / "tasks", "a b/c"), [old, new])

    def test_the_scheduler_folds_into_the_first_outstanding_task_and_ignores_the_rest(self):
        with mock.patch.object(runner, "TASKS_DIR", self.ws / "tasks"):
            for suffix in self.IGNORED:
                self.task("digest", 1798000000, suffix)
            first = runner.emit_task("digest", {"prompt": "one"})
            self.assertTrue(first.stem.split("-")[-1].isdigit())
            self.assertEqual(runner.emit_task("digest", {"prompt": "two"}), first)
        self.assertEqual(cron_task_id.outstanding_tasks(self.ws / "tasks", "digest"), [first])


if __name__ == "__main__":
    unittest.main()
