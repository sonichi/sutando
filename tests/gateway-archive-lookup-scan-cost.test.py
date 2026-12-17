#!/usr/bin/env python3
"""The bridge's archive lookups (`_delivered_copy_exists`, `_archived_task_file`,
`_task_archived`) run per in-flight task on every poll pass. Each lookup used to list the whole
archive root (~31k results / ~20k tasks on a long-lived host), several times a
call. A repeated lookup against an unchanged archive must not list the root
again, and must answer exactly what the glob-based lookups answered.
Run: python3 tests/gateway-archive-lookup-scan-cost.test.py"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
_GW, _IMPORT_READS = isolate_then_import()   # before anything else imports the bridge

_REPO = Path(__file__).resolve().parent.parent
_PKG = _REPO / "packages" / "ag2-sparrow"
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

from ag2_sparrow import remote_gateway_bridge as gw  # noqa: E402

TID = "task-00000000000000000a"
OLD = 10.0               # older than any filesystem timestamp granularity


def _age(p: Path, seconds: float = OLD) -> None:
    ts = time.time() - seconds
    os.utime(p, (ts, ts))


_real_time_ns = time.time_ns


def _later():
    """The clock past the tick guard: _age's utime leaves the ctime at now."""
    return patch("time.time_ns", lambda: _real_time_ns() + 3 * 10**9)


# The lookups as they were, before any caching: the oracle the cached ones
# must agree with on every fixture.
_SUFFIX = re.compile(r"-\d+(?:-late-duplicate)?(?:\.\d+)?\.txt\Z")


def _old_delivered(root: Path, tid: str) -> bool:
    if any(_SUFFIX.fullmatch(p.name[len(tid):]) for p in root.glob(f"{tid}-*.txt")):
        return True
    if (root / f"{tid}.txt").exists():
        return True
    if any(root.glob(f"*/{tid}.txt")):
        return True
    return any(_SUFFIX.fullmatch(p.name[len(tid):]) for p in root.glob(f"*/{tid}-*.txt"))


def _old_archived(base: Path, tid: str):
    flat = base / f"{tid}.txt"
    if flat.exists():
        return flat
    hits = sorted(base.glob(f"*/{tid}.txt"))
    return hits[-1] if hits else None


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-scan-")
        root = Path(self.tmp.name)
        self._saved = {n: getattr(gw, n) for n in ("TASKS_DIR", "RESULTS_DIR", "ARCHIVE_RESULTS_DIR")}
        gw.TASKS_DIR = root / "tasks"
        gw.RESULTS_DIR = root / "results"
        gw.ARCHIVE_RESULTS_DIR = gw.RESULTS_DIR / "archive"
        self.results = gw.ARCHIVE_RESULTS_DIR
        self.tasks = gw.TASKS_DIR / "archive"
        for d in (self.results, self.tasks):
            d.mkdir(parents=True)
            for i in range(300):                       # the flat backlog
                (d / f"task-{i:020d}-1790000000.txt").write_text("x")
            for month in ("2026-11", "2026-12"):
                (d / month).mkdir()
                (d / month / f"task-{month}-filler.txt").write_text("x")
                _age(d / month)
            _age(d)

    def tearDown(self):
        for n, v in self._saved.items():
            setattr(gw, n, v)
        self.tmp.cleanup()

    def _count_root_listings(self, root: Path, fn, calls: int = 5) -> int:
        real = os.scandir
        hits = []

        def counting(path=".", *a, **k):
            if os.path.realpath(os.fspath(path)) == os.path.realpath(root):
                hits.append(path)
            return real(path, *a, **k)

        with patch("os.scandir", counting):
            for _ in range(calls):
                fn()
        return len(hits)


class RepeatedLookupsDoNotRelistTheRoot(_Base):
    def test_delivered_lookup(self):
        with _later():
            gw._delivered_copy_exists(TID)             # a first call may list it
        n = self._count_root_listings(self.results, lambda: gw._delivered_copy_exists(TID))
        self.assertEqual(n, 0, f"results archive root re-listed {n} times across 5 lookups "
                               "of an unchanged archive")

    def test_archived_task_lookup(self):
        with _later():
            gw._archived_task_file(TID)
        n = self._count_root_listings(self.tasks, lambda: gw._archived_task_file(TID))
        self.assertEqual(n, 0, f"tasks archive root re-listed {n} times across 5 lookups "
                               "of an unchanged archive")

    def test_task_archived_lookup(self):
        # Asked for every replayed task on reconnect: a miss must not list the root.
        with _later():
            gw._task_archived(TID)
        n = self._count_root_listings(self.tasks, lambda: gw._task_archived(TID))
        self.assertEqual(n, 0, f"tasks archive root re-listed {n} times across 5 "
                               "_task_archived lookups of an unchanged archive")


class AnswersMatchTheGlobLookups(_Base):
    LAYOUTS = {
        "flat-suffixed": f"{TID}-1790000001.txt",
        "flat-late-duplicate": f"{TID}-1790000001-late-duplicate.txt",
        "flat-uniquified": f"{TID}-1790000001.3.txt",
        "flat-bare": f"{TID}.txt",
        "month-bare": f"2026-12/{TID}.txt",
        "month-suffixed": f"2026-11/{TID}-1790000001.txt",
        "longer-id-only": f"{TID}0-1790000001.txt",
        "longer-id-dash": f"{TID}-b-1790000001.txt",
        "meta-sidecar": f"{TID}-1790000001902831000.meta.json",
        "none": None,
    }

    def test_delivered(self):
        for label, rel in self.LAYOUTS.items():
            with self.subTest(label):
                if rel:
                    (self.results / rel).write_text("reply")
                try:
                    self.assertEqual(gw._delivered_copy_exists(TID), _old_delivered(self.results, TID))
                finally:
                    if rel:
                        (self.results / rel).unlink()

    def test_archived_task(self):
        for label, rels in {
            "flat": [f"{TID}.txt"],
            "one-month": [f"2026-11/{TID}.txt"],
            "newest-month-wins": [f"2026-11/{TID}.txt", f"2026-12/{TID}.txt"],
            "flat-wins": [f"{TID}.txt", f"2026-12/{TID}.txt"],
            "suffixed-is-not-a-task": [f"{TID}-1790000001.txt"],
            "none": [],
        }.items():
            with self.subTest(label):
                for rel in rels:
                    (self.tasks / rel).write_text("task")
                try:
                    self.assertEqual(gw._archived_task_file(TID), _old_archived(self.tasks, TID))
                    self.assertEqual(gw._task_archived(TID), _old_archived(self.tasks, TID) is not None)
                finally:
                    for rel in rels:
                        (self.tasks / rel).unlink()


class AFreshArchiveEntryIsSeenAtOnce(_Base):
    """Warm every cache first, then archive: the very next lookup must see it,
    including a write that lands in the same timestamp tick as the warm-up."""

    def test_flat_result_archived_after_warmup(self):
        self.assertFalse(gw._delivered_copy_exists(TID))
        (self.results / f"{TID}-1790000002.txt").write_text("reply")
        self.assertTrue(gw._delivered_copy_exists(TID))

    def test_month_result_archived_after_warmup(self):
        self.assertFalse(gw._delivered_copy_exists(TID))
        (self.results / "2026-12" / f"{TID}-1790000002.txt").write_text("reply")
        self.assertTrue(gw._delivered_copy_exists(TID))

    def test_new_month_partition_after_warmup(self):
        self.assertFalse(gw._delivered_copy_exists(TID))
        self.assertIsNone(gw._archived_task_file(TID))
        self.assertFalse(gw._task_archived(TID))
        for d in (self.results, self.tasks):
            (d / "2027-01").mkdir()
        (self.results / "2027-01" / f"{TID}.txt").write_text("reply")
        (self.tasks / "2027-01" / f"{TID}.txt").write_text("task")
        self.assertTrue(gw._delivered_copy_exists(TID))
        self.assertEqual(gw._archived_task_file(TID), self.tasks / "2027-01" / f"{TID}.txt")
        self.assertTrue(gw._task_archived(TID))

    def test_write_in_the_same_tick_as_the_scan(self):
        st = self.results.stat()
        os.utime(self.results, ns=(st.st_atime_ns, time.time_ns()))   # just modified
        tick = self.results.stat().st_mtime_ns
        self.assertFalse(gw._delivered_copy_exists(TID))
        (self.results / f"{TID}-1790000002.txt").write_text("reply")
        os.utime(self.results, ns=(st.st_atime_ns, tick))             # same mtime as the scan saw
        self.assertTrue(gw._delivered_copy_exists(TID))

    def test_archive_replaced_with_the_same_mtime(self):
        # A restored copy can keep the old mtime: the orphan sweep must not read
        # a reply as delivered from the replaced directory's listing.
        (self.results / f"{TID}-1790000002.txt").write_text("reply")
        _age(self.results)
        self.assertTrue(gw._delivered_copy_exists(TID))
        mt = self.results.stat().st_mtime_ns
        self.results.rename(self.results.with_name("archive-old"))
        (self.results / "2026-12").mkdir(parents=True)
        os.utime(self.results, ns=(mt, mt))
        self.assertFalse(gw._delivered_copy_exists(TID))

    def _restore_in_place(self, d: Path, change) -> None:
        # `cp -a backup/. archive/` keeps the inode and sets the mtime back; ctime still moves.
        st = d.stat()
        time.sleep(0.05)                                        # past a coarse ctime tick
        change()
        os.utime(d, ns=(st.st_atime_ns, st.st_mtime_ns))
        now = d.stat()
        self.assertEqual((now.st_dev, now.st_ino, now.st_mtime_ns),
                         (st.st_dev, st.st_ino, st.st_mtime_ns))

    def test_reply_removed_by_an_in_place_restore(self):
        f = self.results / f"{TID}-1790000002.txt"
        f.write_text("reply")
        _age(self.results)
        with _later():
            self.assertTrue(gw._delivered_copy_exists(TID))
        self._restore_in_place(self.results, f.unlink)
        self.assertFalse(gw._delivered_copy_exists(TID))

    def test_partition_added_by_an_in_place_restore(self):
        with _later():
            self.assertFalse(gw._task_archived(TID))

        def add():
            (self.tasks / "2027-01").mkdir()
            (self.tasks / "2027-01" / f"{TID}.txt").write_text("task")

        self._restore_in_place(self.tasks, add)
        self.assertTrue(gw._task_archived(TID))

    def test_an_entry_that_cannot_be_read_keeps_the_rest(self):
        (self.results / "2026-12" / f"{TID}-1790000002.txt").write_text("reply")
        (self.tasks / "2026-11" / f"{TID}.txt").write_text("task")
        for d in (self.results, self.tasks):
            os.symlink("loop", d / "loop")                      # is_dir() raises ELOOP
            _age(d)
        self.assertTrue(gw._delivered_copy_exists(TID))
        self.assertEqual(gw._archived_task_file(TID), self.tasks / "2026-11" / f"{TID}.txt")

    def test_removal_after_warmup(self):
        f = self.results / f"{TID}-1790000002.txt"
        f.write_text("reply")
        self.assertTrue(gw._delivered_copy_exists(TID))
        f.unlink()
        self.assertFalse(gw._delivered_copy_exists(TID))

    def _assert_root_unchanged(self, before):
        st = self.tasks.stat()
        self.assertEqual((st.st_dev, st.st_ino, st.st_mtime_ns), before,
                         "the archive root changed, so this would not test a stale listing")

    def test_linked_partition_that_appears_after_warmup(self):
        # The link's target can appear without touching the root: no cached "not a directory".
        target = Path(self.tmp.name) / "elsewhere" / "2027-01"
        os.symlink(target, self.tasks / "2027-01")
        _age(self.tasks)
        st = self.tasks.stat()
        self.assertFalse(gw._task_archived(TID))
        target.mkdir(parents=True)
        (target / f"{TID}.txt").write_text("task")
        self._assert_root_unchanged((st.st_dev, st.st_ino, st.st_mtime_ns))
        self.assertIsNotNone(_old_archived(self.tasks, TID))   # the old glob finds it
        self.assertTrue(gw._task_archived(TID))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root ignores directory permissions, so the check would not raise")
    def test_linked_partition_whose_type_check_raised(self):
        # A link behind an unsearchable directory: is_dir() raises EACCES, then recovers.
        locked = Path(self.tmp.name) / "locked"
        (locked / "2027-02").mkdir(parents=True)
        (locked / "2027-02" / f"{TID}.txt").write_text("task")
        os.symlink(locked / "2027-02", self.tasks / "2027-02")
        _age(self.tasks)
        st = self.tasks.stat()
        locked.chmod(0o000)
        try:
            self.assertFalse(gw._task_archived(TID))
        finally:
            locked.chmod(0o755)
        self._assert_root_unchanged((st.st_dev, st.st_ino, st.st_mtime_ns))
        self.assertTrue(gw._task_archived(TID))

    def test_plain_partition_whose_type_check_raised(self):
        (self.tasks / "2026-12" / f"{TID}.txt").write_text("task")
        real = os.scandir

        class Flaky:
            def __init__(self, entry):
                self._e = entry
                self.name, self.path = entry.name, entry.path

            def is_symlink(self):
                return self._e.is_symlink()

            def is_dir(self, *a, **k):
                if self.name == "2026-12":
                    raise OSError(5, "Input/output error", self.path)
                return self._e.is_dir(*a, **k)

        class Listing:
            def __init__(self, it):
                self._it = it

            def __enter__(self):
                return (Flaky(e) for e in self._it.__enter__())

            def __exit__(self, *exc):
                return self._it.__exit__(*exc)

        def flaky_scandir(path=".", *a, **k):
            return Listing(real(path, *a, **k))

        with patch("os.scandir", flaky_scandir):
            gw._task_archived(TID)                      # warm while the check fails
        self.assertTrue(gw._task_archived(TID))

    def test_missing_archive_roots(self):
        for d in (self.results, self.tasks):
            for p in sorted(d.rglob("*"), reverse=True):
                p.rmdir() if p.is_dir() else p.unlink()
            d.rmdir()
        self.assertFalse(gw._delivered_copy_exists(TID))
        self.assertIsNone(gw._archived_task_file(TID))


if __name__ == "__main__":
    unittest.main(verbosity=2)
