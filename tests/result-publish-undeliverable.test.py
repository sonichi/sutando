#!/usr/bin/env python3
"""result_publish.py refuses a cron task's result that no bridge would deliver.

A `source: cron` task with no channel_id/chat_id has no consumer, so a plain body
is archived unsent, even with a [channel:] redirect. The CLI refuses it (exit 2,
nothing written) unless the body is a skip marker, the task names a destination, the result is not in
the canonical workspace's results/, or the caller passes --allow-undeliverable.
A missing or unreadable task file, or a helper that will not import, publishes.

A skip-marked body for such a task has the same missing consumer, so nothing would
ever move it out of results/: it is published straight into results/archive/<YYYY-MM>/,
where the result readers (task_disposition, find_ready_result) already look.

Run: python3 tests/result-publish-undeliverable.test.py
"""
from __future__ import annotations

import io
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))

import local_task_protocol  # noqa: E402
import result_publish  # noqa: E402
import task_disposition  # noqa: E402
from delivery.task_dispatch import find_ready_result  # noqa: E402

sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import result_publish as vendored_publish  # noqa: E402

SKIP_BODIES = ("[no-send] delivered via owner DM\n", "[REPLIED] posted\n", "[deduped: task-other-1]\n")

# The bridge imports the vendored copy, so every in-process decision runs on both.
MODULES = (result_publish, vendored_publish)

CRON_TASK = ("id: {tid}\ntimestamp: 2026-10-26T12:00:00Z\nsource: cron\nuser_id: cron-runner\n"
             "access_tier: owner\npriority: low\ntask: /hourly-report\n")
ROUTED_TASK = ("id: {tid}\nsource: cron\nchannel_id: 1234567890\naccess_tier: owner\n"
               "task: /hourly-report\n")


class RefuseUndeliverable(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = Path(self._td.name)
        (self.ws / "tasks" / "archive").mkdir(parents=True)
        (self.ws / "results").mkdir()

    def tearDown(self):
        self._td.cleanup()

    def _task(self, tid, template, archived=False):
        d = self.ws / "tasks" / ("archive" if archived else "")
        (d / f"{tid}.txt").write_text(template.format(tid=tid), encoding="utf-8")

    def _publish(self, tid, body, *flags):
        target = self.ws / "results" / f"{tid}.txt"
        proc = subprocess.run([sys.executable, str(CLI), *flags, str(target)],
                              input=body, text=True, capture_output=True, env=self._env())
        return proc, target

    def _env(self):
        return isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws))

    def test_cron_task_without_destination_is_refused(self):
        self._task("task-cron-hourly-1", CRON_TASK)
        proc, target = self._publish("task-cron-hourly-1", "Hourly report: 3 P0s resolved.\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("channel-bound result", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
        self.assertFalse(target.exists())
        self.assertEqual(list((self.ws / "results").iterdir()), [])

    def test_archived_cron_task_is_found_and_refused(self):
        self._task("task-cron-hourly-2", CRON_TASK, archived=True)
        proc, target = self._publish("task-cron-hourly-2", "Hourly report\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(target.exists())

    def test_bare_redirect_on_channel_less_cron_task_is_refused(self):
        self._task("task-cron-redirect", CRON_TASK)
        proc, target = self._publish("task-cron-redirect", "[channel: 1234567890]\nreport\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(target.exists())

    def test_redirect_on_routed_task_publishes(self):
        self._task("task-cron-redirect-routed", ROUTED_TASK)
        body = "[channel: 1234567890]\nreport\n"
        proc, target = self._publish("task-cron-redirect-routed", body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), body)

    def _archived(self, tid):
        return sorted((self.ws / "results" / "archive").glob(f"*/{tid}*.txt"))

    def test_skip_markers_retire_to_the_monthly_archive(self):
        for i, body in enumerate(SKIP_BODIES):
            with self.subTest(body=body):
                tid = f"task-cron-hourly-skip{i}"
                self._task(tid, CRON_TASK)
                proc, target = self._publish(tid, body)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse(target.exists(), "a live copy nothing would retire")
                self.assertFalse((self.ws / "tasks" / f"{tid}.txt").exists(),
                                 "its task file left in tasks/ reads as unanswered")
                self.assertEqual([p.name for p in (self.ws / "tasks").glob(f"archive/*/{tid}.txt")],
                                 [f"{tid}.txt"])
                archived = self._archived(tid)
                self.assertEqual([p.name for p in archived], [f"{tid}.txt"])
                self.assertRegex(archived[0].parent.name, r"^\d{4}-\d{2}$")
                self.assertEqual(archived[0].read_text(encoding="utf-8"), body)
                self.assertEqual(proc.stderr, "")
                lines = proc.stdout.strip().splitlines()
                self.assertEqual(len(lines), 1, proc.stdout)
                self.assertIn(str(archived[0].parent), lines[0])
                self.assertIn("nothing would retire", lines[0])
                # The readers that decide "answered" already walk the archive.
                self.assertEqual(find_ready_result(self.ws / "results", tid), archived[0])
                self.assertEqual(task_disposition.task_disposition(self.ws, tid),
                                 task_disposition.ANSWERED)
        self.assertEqual([p.name for p in (self.ws / "results").iterdir()], ["archive"])

    def test_a_retired_result_keeps_an_already_archived_task_where_it_is(self):
        tid = "task-cron-hourly-done"
        self._task(tid, CRON_TASK, archived=True)
        proc, _ = self._publish(tid, "[no-send] done\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual([p.name for p in (self.ws / "tasks" / "archive").iterdir()], [f"{tid}.txt"])

    def test_a_task_file_that_cannot_be_archived_does_not_fail_the_publish(self):
        tid = "task-cron-hourly-stuck"
        self._task(tid, CRON_TASK)
        # A file where tasks/archive/ belongs makes the CLI's real move fail.
        (self.ws / "tasks" / "archive").rmdir()
        (self.ws / "tasks" / "archive").write_text("", encoding="utf-8")
        proc, target = self._publish(tid, "[no-send] done\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(target.exists())
        self.assertEqual([p.read_text(encoding="utf-8") for p in self._archived(tid)], ["[no-send] done\n"])
        self.assertIn("nothing would retire", proc.stdout)
        self.assertIn(f"archive_file(tasks, {tid}) failed", proc.stderr)
        self.assertFalse((self.ws / "tasks" / f"{tid}.txt").exists())
        self.assertEqual((self.ws / "tasks" / f"{tid}.txt.archive-failed").read_text(encoding="utf-8"),
                         CRON_TASK.format(tid=tid))

    def test_retire_task_file_returns_false_when_the_task_stays_live(self):
        tid = "task-cron-hourly-live"
        self._task(tid, CRON_TASK)
        for mod in MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.dict("os.environ", {
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}), \
                    mock.patch.object(mod._helpers()[2], "archive_file", return_value=False):
                self.assertFalse(mod.retire_task_file(self.ws / "results" / f"{tid}.txt"))
                self.assertTrue((self.ws / "tasks" / f"{tid}.txt").exists())

    def test_retire_task_file_returns_false_when_the_task_is_already_archived(self):
        tid = "task-cron-hourly-gone"
        self._task(tid, CRON_TASK, archived=True)
        for mod in MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.dict("os.environ", {
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}):
                self.assertFalse(mod.retire_task_file(self.ws / "results" / f"{tid}.txt"))
                self.assertEqual([p.name for p in (self.ws / "tasks" / "archive").iterdir()], [f"{tid}.txt"])

    def test_retire_task_file_logs_and_returns_false_when_the_move_raises(self):
        tid = "task-cron-hourly-oserror"
        self._task(tid, CRON_TASK)
        for mod in MODULES:
            logged = []
            with self.subTest(mod=mod.__name__), mock.patch.dict("os.environ", {
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}), \
                    mock.patch.object(mod._helpers()[2], "archive_file", side_effect=OSError("disk full")):
                self.assertFalse(mod.retire_task_file(self.ws / "results" / f"{tid}.txt", log=logged.append))
                self.assertEqual(len(logged), 1)
                self.assertIn("stays in tasks/", logged[0])
                self.assertIn("disk full", logged[0])
                self.assertTrue((self.ws / "tasks" / f"{tid}.txt").exists())

    def test_a_claimed_task_variant_is_not_moved(self):
        tid = "task-cron-hourly-held"
        held = self.ws / "tasks" / f"{tid}.claimed-core-1.txt"
        held.write_text(CRON_TASK.format(tid=tid), encoding="utf-8")
        proc, target = self._publish(tid, "[no-send] done\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(target.exists())
        self.assertEqual([p.name for p in self._archived(tid)], [f"{tid}.txt"])
        self.assertTrue(held.exists(), "a worker-held variant must stay where its holder left it")
        self.assertEqual(list((self.ws / "tasks" / "archive").iterdir()), [])
        for mod in MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.dict("os.environ", {
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}):
                self.assertFalse(mod.retire_task_file(target))
                self.assertTrue(held.exists())

    def test_a_non_oserror_in_the_move_does_not_fail_the_publish(self):
        tid = "task-cron-hourly-boom"
        target = self.ws / "results" / f"{tid}.txt"
        with mock.patch.dict("os.environ", self._env()):
            for mod in MODULES:
                self._task(tid, CRON_TASK)
                with self.subTest(mod=mod.__name__), \
                        mock.patch.object(mod._helpers()[2], "archive_file", side_effect=RuntimeError("boom")), \
                        mock.patch.object(mod.sys, "stdin", io.StringIO("[no-send] done\n")), \
                        mock.patch.object(mod.sys, "stdout", io.StringIO()), \
                        mock.patch.object(mod.sys, "stderr", io.StringIO()) as err:
                    self.assertEqual(mod.main(["result_publish.py", str(target)]), 0)
                    self.assertIn("stays in tasks/", err.getvalue())
                    self.assertIn("boom", err.getvalue())
                self.assertFalse(target.exists())
                self.assertTrue((self.ws / "tasks" / f"{tid}.txt").exists(), "never deleted")
                for archived in self._archived(tid):
                    archived.unlink()
                # Past the helper boundary a non-OSError still quarantines the task, never deletes it.
                real_move, calls = mod._helpers()[2]._move_without_clobbering, []

                def archive_move_raises(src, dest):
                    calls.append(dest)
                    if len(calls) == 1:
                        raise RuntimeError("boom")
                    return real_move(src, dest)
                with self.subTest(mod=mod.__name__, step="quarantine"), \
                        mock.patch.object(mod._helpers()[2], "_move_without_clobbering",
                                          side_effect=archive_move_raises), \
                        mock.patch.object(mod.sys, "stdin", io.StringIO("[no-send] done\n")), \
                        mock.patch.object(mod.sys, "stdout", io.StringIO()), \
                        mock.patch.object(mod.sys, "stderr", io.StringIO()):
                    self.assertEqual(mod.main(["result_publish.py", str(target)]), 0)
                marker = self.ws / "tasks" / f"{tid}.txt.archive-failed"
                self.assertEqual(marker.read_text(encoding="utf-8"), CRON_TASK.format(tid=tid))
                self.assertFalse((self.ws / "tasks" / f"{tid}.txt").exists())
                marker.unlink()
                for archived in self._archived(tid):
                    archived.unlink()

    def test_a_routed_task_is_never_moved_by_retire_task_file(self):
        tid = "task-cron-hourly-routed"
        self._task(tid, ROUTED_TASK)
        for mod in MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.dict("os.environ", {
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}):
                self.assertFalse(mod.retire_task_file(self.ws / "results" / f"{tid}.txt"))
                self.assertTrue((self.ws / "tasks" / f"{tid}.txt").exists())

    def test_an_occupied_archive_slot_is_not_overwritten(self):
        tid = "task-cron-hourly-twice"
        self._task(tid, CRON_TASK)
        month = local_task_protocol.archive_month_dir(self.ws / "results", datetime.now().isoformat())
        month.mkdir(parents=True)
        (month / f"{tid}.txt").write_text("[no-send] first run\n", encoding="utf-8")
        proc, target = self._publish(tid, "[no-send] second run\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(target.exists())
        names = {p.name for p in self._archived(tid)}
        names.discard(f"{tid}.txt")
        self.assertEqual(len(names), 1, names)
        suffixed = names.pop()
        self.assertRegex(suffixed, rf"^{re.escape(tid)}-\d+\.txt$")
        self.assertEqual((month / f"{tid}.txt").read_text(encoding="utf-8"), "[no-send] first run\n")
        self.assertEqual((month / suffixed).read_text(encoding="utf-8"), "[no-send] second run\n")

    def test_retirements_within_one_second_keep_distinct_records(self):
        tid = "task-cron-hourly-burst"
        bodies = [f"[no-send] run {n}\n" for n in range(4)]
        for body in bodies:
            # Each retirement archives the task, and a closed task refuses a new body.
            self._task(tid, CRON_TASK)
            proc, _ = self._publish(tid, body)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        archived = sorted(self._archived(tid), key=lambda p: (len(p.name), p.name))
        self.assertEqual(len(archived), 4, [p.name for p in archived])
        self.assertEqual([p.read_text(encoding="utf-8") for p in archived], bodies)

    def test_a_switch_card_notice_is_retired_and_takes_no_plain_body(self):
        notice = ("id: {tid}\nsource: switch-card\naccess_tier: owner\npriority: low\ntask: answered in code\n")
        self._task("task-notice-1", notice)
        proc, target = self._publish("task-notice-1", "a reply nobody would read\n")
        self.assertNotEqual(proc.returncode, 0, "no bridge would deliver it")
        self.assertFalse(target.exists())
        proc, target = self._publish("task-notice-1", "[no-send]\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(target.exists())
        self.assertFalse((self.ws / "tasks" / "task-notice-1.txt").exists(), "a live notice is re-announced")
        self.assertIsNotNone(find_ready_result(self.ws / "results", "task-notice-1"))

    def test_non_cron_skip_marker_publishes_live(self):
        self._task("task-chat-skip", "id: task-chat-skip\nsource: chat\ntask: do it\n")
        proc, target = self._publish("task-chat-skip", "[no-send] nothing to say\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "[no-send] nothing to say\n")
        self.assertFalse((self.ws / "results" / "archive").exists())

    def test_routed_cron_skip_marker_publishes_live(self):
        self._task("task-cron-routed-skip", ROUTED_TASK)
        proc, target = self._publish("task-cron-routed-skip", "[no-send] posted in channel\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(target.exists())
        self.assertFalse((self.ws / "results" / "archive").exists())

    def test_allow_undeliverable_keeps_a_skipped_cron_result_live(self):
        self._task("task-cron-hourly-allow-skip", CRON_TASK)
        proc, target = self._publish("task-cron-hourly-allow-skip", "[no-send] x\n", "--allow-undeliverable")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "[no-send] x\n")
        self.assertFalse((self.ws / "results" / "archive").exists())

    def test_routed_task_publishes(self):
        self._task("task-cron-hourly-3", ROUTED_TASK)
        proc, target = self._publish("task-cron-hourly-3", "Hourly report\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "Hourly report\n")

    def test_missing_task_file_publishes(self):
        proc, target = self._publish("task-cron-hourly-4", "Hourly report\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(target.exists())

    def test_non_cron_task_without_channel_publishes(self):
        self._task("task-chat-5", "id: task-chat-5\nsource: chat\ntask: do it\n")
        proc, target = self._publish("task-chat-5", "done\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(target.exists())

    def test_allow_undeliverable_publishes(self):
        self._task("task-cron-hourly-6", CRON_TASK)
        proc, target = self._publish("task-cron-hourly-6", "Hourly report\n", "--allow-undeliverable")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "Hourly report\n")

    def test_result_outside_the_workspace_publishes(self):
        self._task("task-cron-hourly-7", CRON_TASK)
        with tempfile.TemporaryDirectory() as other:
            target = Path(other) / "results" / "task-cron-hourly-7.txt"
            proc = subprocess.run([sys.executable, str(CLI), str(target)], input="Hourly report\n",
                                  text=True, capture_output=True, env=self._env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(target.exists())

    def test_in_process_decisions_on_both_copies(self):
        self._task("task-cron-a", CRON_TASK)
        self._task("task-cron-routed", ROUTED_TASK)
        self._task("task-chat-b", "id: task-chat-b\nsource: chat\ntask: x\n")
        (self.ws / "tasks" / "task-cron-dir.txt").mkdir()
        res = self.ws / "results"
        cases = [
            (res / "task-cron-a.txt", "report\n", True),
            (res / "task-cron-a.txt", "[no-send] x\n", False),
            (res / "task-cron-a.txt", "[channel: 1234567890]\nreport\n", True),
            (res / "task-cron-routed.txt", "[channel: 1234567890]\nreport\n", False),
            (res / "task-cron-routed.txt", "report\n", False),
            (res / "task-chat-b.txt", "report\n", False),
            (res / "task-cron-missing.txt", "report\n", False),
            # unreadable task file: fail open
            (res / "task-cron-dir.txt", "report\n", False),
            (res / "proactive-1.txt", "report\n", False),
            (self.ws / "elsewhere" / "task-cron-a.txt", "report\n", False),
        ]
        with mock.patch.dict("os.environ", self._env()):
            for mod in MODULES:
                for target, body, refused in cases:
                    with self.subTest(mod=mod.__name__, target=target.name, body=body):
                        reason = mod.undeliverable_reason(target, body)
                        self.assertEqual(reason is not None, refused, reason)

    def test_in_process_retired_path_on_both_copies(self):
        self._task("task-cron-a", CRON_TASK)
        self._task("task-cron-routed", ROUTED_TASK)
        self._task("task-chat-b", "id: task-chat-b\nsource: chat\ntask: x\n")
        res = self.ws / "results"
        month = local_task_protocol.archive_month_dir(res.resolve(), datetime.now().isoformat())
        cases = [
            (res / "task-cron-a.txt", "[no-send] x\n", month / "task-cron-a.txt"),
            (res / "task-cron-a.txt", "[REPLIED] x\n", month / "task-cron-a.txt"),
            (res / "task-cron-a.txt", "report\n", None),
            (res / "task-cron-a.txt", "[channel: 1234567890]\nreport\n", None),
            (res / "task-cron-routed.txt", "[no-send] x\n", None),
            (res / "task-chat-b.txt", "[no-send] x\n", None),
            (res / "task-cron-missing.txt", "[no-send] x\n", None),
            (res / "proactive-1.txt", "[no-send] x\n", None),
            (self.ws / "elsewhere" / "task-cron-a.txt", "[no-send] x\n", None),
        ]
        with mock.patch.dict("os.environ", self._env()):
            for mod in MODULES:
                for target, body, expected in cases:
                    with self.subTest(mod=mod.__name__, target=target.name, body=body):
                        self.assertEqual(mod.retired_path(target, body), expected)

    def test_in_process_retired_path_steps_past_an_occupied_stamp(self):
        self._task("task-cron-a", CRON_TASK)
        res = self.ws / "results"
        month = local_task_protocol.archive_month_dir(res.resolve(), datetime.now().isoformat())
        month.mkdir(parents=True)
        for name in ("task-cron-a.txt", "task-cron-a-1700000000.txt", "task-cron-a-1700000001.txt"):
            (month / name).write_text("[no-send] taken\n", encoding="utf-8")
        with mock.patch.dict("os.environ", self._env()), \
                mock.patch("time.time", return_value=1700000000.6):
            for mod in MODULES:
                with self.subTest(mod=mod.__name__):
                    self.assertEqual(mod.retired_path(res / "task-cron-a.txt", "[no-send] x\n"),
                                     month / "task-cron-a-1700000002.txt")

    def test_helper_import_failure_publishes(self):
        self._task("task-cron-c", CRON_TASK)
        target = self.ws / "results" / "task-cron-c.txt"
        with mock.patch.dict("os.environ", self._env()):
            for mod in MODULES:
                with self.subTest(mod=mod.__name__), \
                        mock.patch.object(mod, "_helpers", side_effect=ImportError("gone")):
                    self.assertIsNone(mod.undeliverable_reason(target, "report\n"))
                    self.assertIsNone(mod.retired_path(target, "[no-send] x\n"))

    def test_in_process_main_refuses_and_overrides(self):
        self._task("task-cron-hourly-8", CRON_TASK)
        target = self.ws / "results" / "task-cron-hourly-8.txt"
        with mock.patch.dict("os.environ", self._env()):
            for mod in MODULES:
                with self.subTest(mod=mod.__name__), \
                        mock.patch.object(mod.sys, "stderr", io.StringIO()) as err:
                    with mock.patch.object(mod.sys, "stdin", io.StringIO("report\n")):
                        self.assertEqual(mod.main(["result_publish.py", str(target)]), 2)
                    self.assertIn("channel-bound result", err.getvalue())
                    self.assertFalse(target.exists())
                    with mock.patch.object(mod.sys, "stdin", io.StringIO("report\n")):
                        self.assertEqual(mod.main(
                            ["result_publish.py", "--allow-undeliverable", str(target)]), 0)
                    self.assertEqual(target.read_text(encoding="utf-8"), "report\n")
                    target.unlink()
                    with mock.patch.object(mod.sys, "stdin", io.StringIO("[no-send] x\n")), \
                            mock.patch.object(mod.sys, "stdout", io.StringIO()) as out:
                        self.assertEqual(mod.main(["result_publish.py", str(target)]), 0)
                    self.assertFalse(target.exists())
                    archived = sorted((self.ws / "results" / "archive").glob("*/task-cron-hourly-8.txt"))
                    self.assertEqual(len(archived), 1)
                    self.assertIn(str(archived[0].parent), out.getvalue())
                    archived[0].unlink()

    def test_undeliverable_published_result_retires_the_task_at_the_next_fire(self):
        # A result published with --allow-undeliverable is still a ready result: the cron runner
        # retires the task into tasks/archive/ rather than coalescing later fires into it.
        import importlib.util
        spec = importlib.util.spec_from_file_location("cron_runner", REPO / "src" / "cron-runner.py")
        cr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cr)
        tid = "task-cron-hourly-9"
        self._task(tid, CRON_TASK)
        proc, target = self._publish(tid, "Hourly report\n", "--allow-undeliverable")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "Hourly report\n")
        task_file = self.ws / "tasks" / f"{tid}.txt"
        self.assertTrue(task_file.exists())
        orig = cr.TASKS_DIR
        cr.TASKS_DIR = self.ws / "tasks"
        try:
            fresh = cr.emit_task("hourly", {"prompt": "next fire"})
        finally:
            cr.TASKS_DIR = orig
        self.assertNotEqual(fresh, task_file)
        self.assertIn("task: next fire", fresh.read_text(encoding="utf-8"))
        self.assertFalse(task_file.exists())
        self.assertEqual([p.name for p in (self.ws / "tasks" / "archive").glob("*/*.txt")], [f"{tid}.txt"])
        self.assertEqual(target.read_text(encoding="utf-8"), "Hourly report\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
