#!/usr/bin/env python3
"""The gateway's results archive keeps month folders only at its root (sonichi/sutando#7302).

A root holding ~33k flat result bodies and `.meta.json` side files made every listing of it slow
enough to stall the bridge at start. Every gateway archive write lands in `archive/<YYYY-MM>/`,
the start-up partition folds an older flat root into month folders, and the readers that looked
at the root alone also look in the month folders.
Run: python3 tests/gateway-results-archive-month-folders.test.py
"""
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
_GW, _IMPORT_READS = isolate_then_import()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import remote_gateway_bridge as gw, result_labels as rl  # noqa: E402
from ag2_sparrow import task_archive as pkg_task_archive  # noqa: E402

sys.path.insert(0, str(REPO / "src"))
import task_archive  # noqa: E402

MONTH = datetime.now().strftime("%Y-%m")


def _at(path: Path, when: float) -> Path:
    os.utime(path, (when, when))
    return path


def _ts(year: int, month: int) -> float:
    return datetime(year, month, 15, 12).timestamp()


class _Gateway(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="archive-month-")
        self.addCleanup(tmp.cleanup)
        self.results = Path(tmp.name) / "results"
        self.archive = self.results / "archive"
        self.archive.mkdir(parents=True)
        (self.results.parent / "tasks").mkdir()
        self.log = []
        stack = contextlib.ExitStack()
        for name, value in dict(RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.archive,
                                TASKS_DIR=self.results.parent / "tasks",
                                UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered",
                                _log=self.log.append).items():
            stack.enter_context(patch.object(gw, name, value))
        self.addCleanup(stack.close)

    def root_files(self):
        return sorted(p.name for p in self.archive.iterdir() if not p.is_dir())


class Writers(_Gateway):
    def test_a_side_file_is_archived_into_the_month_folder(self):
        rl.write(self.results / "task-1.txt", {"title": "T"}, "4")
        gw._archive_result_labels("task-1")
        self.assertEqual(self.root_files(), [])
        self.assertEqual(len(list((self.archive / MONTH).glob("task-1-*.meta.json"))), 1)

    def test_a_hidden_delivered_proactive_is_reaped_into_the_month_folder(self):
        (self.results / f".proactive-x{gw._DELIVERED_INFIX}123").write_text("sent")
        gw._reap_hidden_delivered()
        self.assertEqual(self.root_files(), [])
        self.assertEqual(len(list((self.archive / MONTH).glob("proactive-x*"))), 1)

    def test_an_orphan_retirement_lands_in_the_month_folder(self):
        rfile = self.results / "task-2.txt"
        rfile.write_text("done")
        gen = gw.identity_of(rfile)[1]
        self.assertTrue(gw._retire_orphan(rfile, gw._archive_dir(), "task-2-1", gen))
        self.assertEqual(self.root_files(), [])
        self.assertTrue((self.archive / MONTH / "task-2-1.txt").is_file())
        self.assertTrue(gw._delivered_copy_exists("task-2"))

    def test_no_gateway_write_names_the_archive_root_as_its_destination(self):
        src = Path(gw.__file__).read_text(encoding="utf-8")
        uses = [line.strip() for line in src.splitlines() if "ARCHIVE_RESULTS_DIR" in line]
        allowed = ("ARCHIVE_RESULTS_DIR = RESULTS_DIR", "return archive_month_dir(ARCHIVE_RESULTS_DIR)",
                   "return [ARCHIVE_RESULTS_DIR,", "for sub in local_task_protocol.archive_subdirs(",
                   "partition_flat_archive(ARCHIVE_RESULTS_DIR", "root = ARCHIVE_RESULTS_DIR",
                   'folders = (TASKS_DIR, TASKS_DIR / "archive", RESULTS_DIR, ARCHIVE_RESULTS_DIR,')  # reads
        self.assertEqual([u for u in uses if not u.startswith(allowed)], [])


class Readers(_Gateway):
    def test_an_owner_mention_copy_in_a_month_folder_counts_as_queued(self):
        name = gw._owner_mention_dm_name("task-3")
        self.assertFalse(gw._owner_mention_dm_queued("task-3"))
        (self.archive / MONTH).mkdir()
        (self.archive / MONTH / f"{name}-{int(time.time())}.txt").write_text("sent")
        self.assertTrue(gw._owner_mention_dm_queued("task-3"))

    def test_a_flat_owner_mention_copy_still_counts(self):
        name = gw._owner_mention_dm_name("task-4")
        (self.archive / f"{name}-1.txt").write_text("sent")
        self.assertTrue(gw._owner_mention_dm_queued("task-4"))

    def test_a_side_file_with_the_prefix_is_not_a_copy(self):
        name = gw._owner_mention_dm_name("task-5")
        (self.archive / MONTH).mkdir()
        (self.archive / MONTH / f"{name}-1.meta.json").write_text("{}")
        self.assertFalse(gw._owner_mention_dm_queued("task-5"))


class StatusAckPublished(unittest.TestCase):
    def test_a_proactive_archived_in_a_month_folder_counts_as_published(self):
        from _helpers import status_ack_env as sa
        mod = sa.runner()
        with tempfile.TemporaryDirectory(prefix="status-ack-") as tmp:
            ws = Path(tmp)
            (ws / "results" / "archive" / MONTH).mkdir(parents=True)
            self.assertFalse(mod._published(ws, "proactive-x.txt"))
            (ws / "results" / "archive" / MONTH / "proactive-x-1700000000.txt").write_text("sent")
            self.assertTrue(mod._published(ws, "proactive-x.txt"))


class Partition(unittest.TestCase):
    ta = task_archive

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="archive-partition-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "archive"
        self.root.mkdir()
        self.log = []

    def flat(self, name, when, body="x"):
        p = self.root / name
        p.write_text(body)
        return _at(p, when)

    def test_flat_files_move_into_the_month_of_their_mtime(self):
        self.flat("task-a-1.txt", _ts(2026, 3))
        self.flat("task-a-1.meta.json", _ts(2026, 3))
        self.flat("task-b.txt", _ts(2026, 11))
        (self.root / "2026-11").mkdir()
        self.flat(".task-c.txt.part", _ts(2026, 11))
        (self.root / "superseded").mkdir()
        self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 3)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         [".task-c.txt.part", "2026-03", "2026-11", "superseded"])
        self.assertEqual(sorted(p.name for p in (self.root / "2026-03").iterdir()),
                         ["task-a-1.meta.json", "task-a-1.txt"])
        self.assertTrue((self.root / "2026-11" / "task-b.txt").is_file())
        self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 0)

    def test_a_name_already_in_its_month_is_never_replaced(self):
        (self.root / "2026-03").mkdir()
        (self.root / "2026-03" / "task-d.txt").write_text("kept")
        self.flat("task-d.txt", _ts(2026, 3), "other")
        self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 0)
        self.assertEqual((self.root / "2026-03" / "task-d.txt").read_text(), "kept")
        self.assertEqual((self.root / "task-d.txt").read_text(), "other")
        self.assertTrue(any("left flat" in line for line in self.log))

    def test_a_link_left_by_a_killed_run_is_finished(self):
        p = self.flat("task-e.txt", _ts(2026, 3))
        (self.root / "2026-03").mkdir()
        os.link(p, self.root / "2026-03" / "task-e.txt")
        self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 1)
        self.assertFalse(p.exists())
        self.assertEqual((self.root / "2026-03" / "task-e.txt").read_text(), "x")

    def test_a_missing_root_is_nothing_to_do(self):
        self.assertEqual(self.ta.partition_flat_archive(self.root / "absent", self.log.append), 0)

    def test_a_symlink_is_left_alone(self):
        target = self.flat("2026-03-target", _ts(2026, 3))
        target.rename(self.root.parent / "target")
        (self.root / "link.txt").symlink_to(self.root.parent / "target")
        self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 0)
        self.assertTrue((self.root / "link.txt").is_symlink())


    def test_a_file_that_cannot_be_linked_stays_flat_and_is_logged(self):
        self.flat("task-g.txt", _ts(2026, 3))
        with patch.object(os, "link", side_effect=PermissionError("denied")):
            self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 0)
        self.assertTrue((self.root / "task-g.txt").is_file())
        self.assertTrue(any("task-g.txt left in place" in line for line in self.log))

    def test_an_unreadable_month_copy_is_kept_flat(self):
        (self.root / "2026-03").mkdir()
        (self.root / "2026-03" / "task-h.txt").write_text("kept")
        self.flat("task-h.txt", _ts(2026, 3), "other")
        with patch.object(os.path, "samefile", side_effect=OSError("gone")):
            self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 0)
        self.assertEqual((self.root / "task-h.txt").read_text(), "other")

    def test_a_flat_file_removed_by_a_concurrent_run_still_counts_as_moved(self):
        self.flat("task-i.txt", _ts(2026, 3))
        real = os.unlink
        def gone(path, *a, **k):
            real(path, *a, **k)
            raise FileNotFoundError(path)
        with patch.object(os, "unlink", side_effect=gone):
            self.assertEqual(self.ta.partition_flat_archive(self.root, self.log.append), 1)
        self.assertTrue((self.root / "2026-03" / "task-i.txt").is_file())

class PackagePartition(Partition):
    ta = pkg_task_archive


class StartupPartition(_Gateway):
    def test_the_bridge_folds_a_flat_root_off_the_main_thread_and_lookups_still_find_it(self):
        p = self.archive / "task-f-1700000000.txt"
        p.write_text("sent")
        _at(p, _ts(2026, 3))
        self.assertTrue(gw._delivered_copy_exists("task-f"))
        seen = []
        real = gw.threading.Thread

        def spy(*a, **k):
            t = real(*a, **k)
            seen.append(t)
            return t
        with patch.object(gw.threading, "Thread", side_effect=spy):
            gw._start_archive_partition()
        for t in seen:
            t.join(10)
        self.assertEqual([t.name for t in seen], ["archive-partition"])
        self.assertTrue(seen[0].daemon)
        self.assertEqual(self.root_files(), [])
        self.assertTrue((self.archive / "2026-03" / "task-f-1700000000.txt").is_file())
        self.assertTrue(gw._delivered_copy_exists("task-f"))

    def test_a_partition_failure_is_logged_not_raised(self):
        with patch.object(gw, "partition_flat_archive", side_effect=RuntimeError("boom")), \
                patch.object(gw.threading, "Thread",
                             side_effect=lambda target, **k: types.SimpleNamespace(start=target)):
            gw._start_archive_partition()
        self.assertTrue(any("archive partition failed" in line for line in self.log))


if __name__ == "__main__":
    unittest.main()
