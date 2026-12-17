#!/usr/bin/env python3
"""The cached archive listing in src/local_task_protocol.py (archive_names_with_prefix,
archive_subdirs). A cached listing may answer only for the same directory, unchanged:
same device, inode and mtime, scanned more than one timestamp tick after that mtime.
A directory swapped for another with the same mtime, or one that went missing, must
never be answered from the old listing.
Run: python3 tests/local-task-protocol-archive-listing-cache.test.py"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "local_task_protocol", REPO / "src" / "local_task_protocol.py")
ltp = importlib.util.module_from_spec(spec)
sys.modules["local_task_protocol"] = ltp
spec.loader.exec_module(ltp)

OLD = 10.0               # older than any filesystem timestamp granularity


def _age(p: Path, seconds: float = OLD) -> None:
    ts = time.time() - seconds
    os.utime(p, (ts, ts))


_real_time_ns = time.time_ns


def _later():
    """The clock past the tick guard: _age's utime leaves the ctime at now."""
    return patch("time.time_ns", lambda: _real_time_ns() + 3 * 10**9)


class _Base(unittest.TestCase):
    def setUp(self):
        ltp._ARCHIVE_LISTING_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="archive-listing-")
        self.root = Path(self.tmp.name)
        self.d = self.root / "archive"
        self.d.mkdir()
        for name in ("task-a-1.txt", "task-a-2.txt", "task-ab-1.txt", "task-b-1.txt"):
            (self.d / name).write_text("x")
        (self.d / "2026-12").mkdir()
        (self.d / "zz-any-name").mkdir()
        _age(self.d)

    def tearDown(self):
        ltp._ARCHIVE_LISTING_CACHE.clear()
        self.tmp.cleanup()

    def listings(self, fn, calls: int = 1) -> int:
        real = os.scandir
        hits = []

        def counting(path=".", *a, **k):
            if os.path.realpath(os.fspath(path)) == os.path.realpath(self.d):
                hits.append(path)
            return real(path, *a, **k)

        with patch("os.scandir", counting):
            for _ in range(calls):
                fn()
        return len(hits)


class Answers(_Base):
    def test_prefix_is_literal_and_sorted(self):
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-a-"),
                         ["task-a-1.txt", "task-a-2.txt"])
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-a"),
                         ["task-a-1.txt", "task-a-2.txt", "task-ab-1.txt"])
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-*"), [])
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), [])

    def test_subdirs_any_name_sorted(self):
        self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "zz-any-name"))

    def test_an_entry_that_cannot_be_read_keeps_the_rest(self):
        os.symlink("loop", self.d / "loop")                     # is_dir() raises ELOOP
        _age(self.d)
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-a-"),
                         ["task-a-1.txt", "task-a-2.txt"])
        self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "zz-any-name"))

    def test_missing_directory_is_empty(self):
        gone = self.root / "never"
        self.assertEqual(ltp.archive_names_with_prefix(gone, "task-a"), [])
        self.assertEqual(ltp.archive_subdirs(gone), ())


class Caching(_Base):
    def test_unchanged_directory_is_listed_once(self):
        with _later():
            n = self.listings(lambda: ltp.archive_names_with_prefix(self.d, "task-a"), calls=5)
        self.assertEqual(n, 1)

    def test_fresh_entry_is_seen_at_once(self):
        ltp.archive_names_with_prefix(self.d, "task-c")
        (self.d / "task-c-1.txt").write_text("x")
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), ["task-c-1.txt"])

    def test_write_in_the_same_tick_as_the_scan(self):
        st = self.d.stat()
        os.utime(self.d, ns=(st.st_atime_ns, time.time_ns()))   # just modified
        tick = self.d.stat().st_mtime_ns
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), [])
        (self.d / "task-c-1.txt").write_text("x")
        os.utime(self.d, ns=(st.st_atime_ns, tick))             # same mtime as the scan saw
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), ["task-c-1.txt"])

    def test_rescans_only_inside_the_tick_after_a_write(self):
        # The hot-path cost of the same-tick guard: while the directory's mtime or ctime
        # is within one tick of now, every lookup lists it; after that, one more does.
        (self.d / "task-c-1.txt").write_text("x")
        self.assertEqual(self.listings(lambda: ltp.archive_subdirs(self.d), calls=4), 4)
        _age(self.d)                                            # mtime old, ctime still now
        self.assertEqual(self.listings(lambda: ltp.archive_subdirs(self.d), calls=4), 4)
        with _later():
            self.assertEqual(self.listings(lambda: ltp.archive_subdirs(self.d), calls=4), 1)

    def test_cache_is_bounded(self):
        dirs = []
        for i in range(3):
            p = self.root / f"bound-{i}"
            p.mkdir()
            _age(p)
            dirs.append(p)
        with patch.object(ltp, "_ARCHIVE_LISTING_CACHE_MAX", 2):
            for p in dirs:
                ltp.archive_subdirs(p)
            self.assertLessEqual(len(ltp._ARCHIVE_LISTING_CACHE), 2)
            self.assertIn(str(dirs[-1]), ltp._ARCHIVE_LISTING_CACHE)


class DirectoryIdentity(_Base):
    def _replace_keeping_mtime(self, with_names=()):
        mt = self.d.stat().st_mtime_ns
        self.d.rename(self.root / "archive-old")                # keep the old inode alive
        self.d.mkdir()
        for name in with_names:
            (self.d / name).write_text("x")
        os.utime(self.d, ns=(mt, mt))
        self.assertEqual(self.d.stat().st_mtime_ns, mt)

    def test_replaced_directory_with_the_same_mtime(self):
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-a-"),
                         ["task-a-1.txt", "task-a-2.txt"])   # warm
        self._replace_keeping_mtime(with_names=("task-b-1.txt",))
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-a-"), [])
        self.assertEqual(ltp.archive_subdirs(self.d), ())

    def test_restored_in_place_with_the_same_mtime(self):
        # `cp -a backup/. archive/` keeps the inode and sets the mtime back; ctime still moves.
        with _later():
            self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-b"), ["task-b-1.txt"])
        st = self.d.stat()
        time.sleep(0.05)                                        # past a coarse ctime tick
        (self.d / "task-b-1.txt").unlink()
        (self.d / "task-c-1.txt").write_text("x")
        os.utime(self.d, ns=(st.st_atime_ns, st.st_mtime_ns))
        now = self.d.stat()
        self.assertEqual((now.st_dev, now.st_ino, now.st_mtime_ns),
                         (st.st_dev, st.st_ino, st.st_mtime_ns))
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-b"), [])
        self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), ["task-c-1.txt"])

    def test_change_in_the_same_ctime_tick_as_the_scan(self):
        # Right after a restore the mtime is old and the ctime new; a coarse ctime can keep
        # the whole stamp across a second change, so the fresh ctime alone must force a scan.
        st = self.d.stat()
        frozen = SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino,
                                 st_mtime_ns=st.st_mtime_ns, st_ctime_ns=time.time_ns())
        real_stat = Path.stat

        def stat(p, *a, **k):
            return frozen if p == self.d else real_stat(p, *a, **k)

        with patch.object(Path, "stat", stat):
            self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), [])
            (self.d / "task-c-1.txt").write_text("x")
            self.assertEqual(ltp.archive_names_with_prefix(self.d, "task-c"), ["task-c-1.txt"])

    def test_missing_directory_drops_its_listing(self):
        ltp.archive_subdirs(self.d)                             # warm
        self.assertIn(str(self.d), ltp._ARCHIVE_LISTING_CACHE)
        shutil.rmtree(self.d)
        self.assertEqual(ltp.archive_subdirs(self.d), ())
        self.assertNotIn(str(self.d), ltp._ARCHIVE_LISTING_CACHE)

    def test_unlistable_directory_drops_its_listing(self):
        ltp.archive_subdirs(self.d)                             # warm
        self.assertIn(str(self.d), ltp._ARCHIVE_LISTING_CACHE)
        _age(self.d, 20)                                        # a new mtime forces a scan

        def refuse(path=".", *a, **k):
            raise PermissionError(13, "Permission denied", os.fspath(path))

        with patch("os.scandir", refuse):
            self.assertEqual(ltp.archive_subdirs(self.d), ())
        self.assertNotIn(str(self.d), ltp._ARCHIVE_LISTING_CACHE)


class TypeChecksAreNotCached(_Base):
    """A link's target, or an entry whose type check failed, can change without
    the parent's mtime: archive_subdirs re-checks them without re-listing."""

    def test_link_target_that_appears_after_warmup(self):
        target = self.root / "elsewhere" / "2027-01"
        os.symlink(target, self.d / "2027-01")
        _age(self.d)
        with _later():
            self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "zz-any-name"))
        target.mkdir(parents=True)
        seen = []
        self.assertEqual(self.listings(lambda: seen.append(ltp.archive_subdirs(self.d))), 0)
        self.assertEqual(seen, [("2026-12", "2027-01", "zz-any-name")])

    def test_link_target_that_goes_away(self):
        target = self.root / "elsewhere" / "2027-01"
        target.mkdir(parents=True)
        os.symlink(target, self.d / "2027-01")
        _age(self.d)
        self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "2027-01", "zz-any-name"))
        target.rmdir()
        self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "zz-any-name"))

    def test_type_check_that_raised_is_not_kept(self):
        real = os.scandir

        class Flaky:
            def __init__(self, entry):
                self._e, self.name, self.path = entry, entry.name, entry.path

            def is_symlink(self):
                return self._e.is_symlink()

            def is_dir(self, *a, **k):
                if self.name == "zz-any-name":
                    raise OSError(5, "Input/output error", self.path)
                return self._e.is_dir(*a, **k)

        class Listing:
            def __init__(self, it):
                self._it = it

            def __enter__(self):
                return (Flaky(e) for e in self._it.__enter__())

            def __exit__(self, *exc):
                return self._it.__exit__(*exc)

        with patch("os.scandir", lambda path=".", *a, **k: Listing(real(path, *a, **k))):
            ltp.archive_subdirs(self.d)                         # warm while the check fails
        self.assertIn(str(self.d), ltp._ARCHIVE_LISTING_CACHE)
        self.assertEqual(ltp.archive_subdirs(self.d), ("2026-12", "zz-any-name"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
