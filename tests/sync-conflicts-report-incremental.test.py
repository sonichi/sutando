#!/usr/bin/env python3
"""#3824: the incremental scan equals a full scan, and the cron runs it at most daily."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "sync-conflicts-report.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sync_conflicts_report_incr", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = _load_module()


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "workspace"
        self.ws.mkdir()
        subprocess.run(["git", "init", "-q", str(self.ws)], check=True)
        self.conflicts = self.ws / ".git" / "sutando-sync-conflicts"
        self.batch = self.conflicts / "20260805T000000Z-origin_host_peer"

    def tearDown(self):
        self._tmp.cleanup()

    def _live(self, rel: str, text: str) -> Path:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def _saved(self, rel: str, text: str, batch: "Path | None" = None) -> Path:
        p = (batch or self.batch) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def _main(self, *args):
        buf = io.StringIO()
        argv = sys.argv
        sys.argv = [str(SCRIPT), *args]
        try:
            with contextlib.redirect_stdout(buf):
                rc = MOD.main()
        finally:
            sys.argv = argv
        return rc, buf.getvalue()

    def _count_scans(self):
        calls = []
        real = MOD._scan_one

        def counting(*a):
            calls.append(a[1])
            return real(*a)
        MOD._scan_one = counting
        self.addCleanup(setattr, MOD, "_scan_one", real)
        return calls


class TestIncrementalEqualsFull(_Base):
    def _assert_same(self, step: str):
        incremental = self._main(str(self.ws))
        full = self._main(str(self.ws), "--full")
        self.assertEqual(incremental, full, f"incremental != full after: {step}")
        return incremental

    def test_equivalence_across_edits_adds_deletes_and_retires(self):
        self._live("memory/a.md", "base\n")
        self._saved("memory/a.md", "base\npeer fact a\n")
        self._live("memory/b.md", "keep\npeer fact b\n")
        self._saved("memory/b.md", "keep\npeer fact b\n")
        self._saved("memory/gone.md", "only copy\n")
        rc, out = self._assert_same("initial")
        self.assertEqual(rc, 1)
        self.assertIn("a.md", out)
        self.assertNotIn("b.md", out)

        self._live("memory/a.md", "base\npeer fact a\n")          # merged back
        rc, out = self._assert_same("live edit that merges")
        self.assertNotIn("a.md", out)

        self._live("memory/b.md", "keep\n")                       # retracted
        self.assertIn("b.md", self._assert_same("live edit that drops a line")[1])

        self._saved("notes/new.md", "fresh peer line\n")          # new copy, no live
        self._live("notes/new.md", "unrelated\n")
        self.assertIn("new.md", self._assert_same("added copy")[1])

        (self.ws / "memory" / "b.md").unlink()                    # live deleted
        self.assertIn("MISSING", self._assert_same("live deleted")[1])

        (self.ws / "memory" / "b.md").mkdir()                     # live now a dir
        self.assertIn("NOT A FILE", self._assert_same("live became a dir")[1])

        (self.batch / "memory" / "gone.md").unlink()              # saved deleted
        self.assertNotIn("gone.md", self._assert_same("saved deleted")[1])

        other = self.conflicts / "batch-b"
        self._saved("memory/a.md", "base\nsecond peer\n", other)  # added batch
        self._assert_same("added batch")

        self.assertEqual(self._main(str(self.ws), "--retire",
                                    f"{self.batch.name}/notes/new.md")[0], 0)
        self.assertNotIn("new.md", self._assert_same("retired")[1])

        shutil.rmtree(other)                                      # batch deleted
        self._assert_same("batch deleted")
        cache = json.loads((self.ws / "state" / MOD.CACHE_NAME).read_text())
        self.assertFalse(any(k.startswith("batch-b/") for k in cache["entries"]),
                         "a deleted copy stayed in the cache")

    def test_a_changed_live_file_is_rescanned_not_served_from_cache(self):
        live = self._live("memory/n.md", "base\nXXXX\n")
        self._saved("memory/n.md", "base\nfact\n")
        self.assertEqual(self._main(str(self.ws))[0], 1)
        st = live.stat()
        # Same size AND the old mtime restored: only the cache key can tell.
        live.write_text("base\nfact\n")
        os.utime(live, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(live.stat().st_size, st.st_size)
        rc, out = self._main(str(self.ws))
        self.assertEqual(rc, 0, "cache served a stale row for a changed file: " + out)

    def test_a_changed_saved_copy_is_rescanned(self):
        self._live("memory/n.md", "base\n")
        saved = self._saved("memory/n.md", "base\n")
        self.assertEqual(self._main(str(self.ws))[0], 0)
        saved.write_text("base\nnew peer line\n")
        self.assertEqual(self._main(str(self.ws))[0], 1)

    def test_unchanged_files_are_not_reread_and_one_edit_rescans_one(self):
        for i in range(5):
            self._live(f"memory/{i}.md", "base\n")
            self._saved(f"memory/{i}.md", f"base\npeer {i}\n")
        calls = self._count_scans()
        self._main(str(self.ws))
        self.assertEqual(len(calls), 5)
        calls.clear()
        self._main(str(self.ws))
        self.assertEqual(calls, [], "unchanged copies were re-read")
        self._live("memory/3.md", "base\npeer 3\n")
        self._main(str(self.ws))
        self.assertEqual([str(r) for r in calls], ["memory/3.md"])
        calls.clear()
        self._main(str(self.ws), "--full")
        self.assertEqual(len(calls), 5, "--full must ignore the cache")

    def test_a_cache_from_another_scanner_version_is_ignored(self):
        self._live("memory/n.md", "base\n")
        self._saved("memory/n.md", "base\npeer\n")
        self._main(str(self.ws))
        path = self.ws / "state" / MOD.CACHE_NAME
        data = json.loads(path.read_text())
        data["version"] = "older"
        for e in data["entries"].values():
            e["row"] = "clean"
        path.write_text(json.dumps(data))
        self.assertEqual(self._main(str(self.ws))[0], 1)


class TestFailSafeBranches(_Base):
    """A stat or cache-write failure may cost speed, never a wrong report."""

    def _fail_stat_in_stat_key(self, target: Path):
        # Only the stat inside the real _stat_key fails; exists()/is_file() still work.
        real_key, real_stat = MOD._stat_key, Path.stat
        inside = []

        def key(p):
            inside.append(True)
            try:
                return real_key(p)
            finally:
                inside.pop()

        def stat(self_, *a, **kw):
            if inside and self_ == target:
                raise OSError("simulated stat failure")
            return real_stat(self_, *a, **kw)
        MOD._stat_key = key
        Path.stat = stat
        self.addCleanup(setattr, MOD, "_stat_key", real_key)
        self.addCleanup(setattr, Path, "stat", real_stat)

    def test_a_stat_failure_rescans_the_copy_instead_of_serving_the_cache(self):
        self._live("memory/n.md", "base\n")
        saved = self._saved("memory/n.md", "base\npeer fact\n")
        self._live("memory/m.md", "base\n")
        self._saved("memory/m.md", "base\nother fact\n")
        rc, expected = self._main(str(self.ws))
        self.assertEqual(rc, 1)
        self.assertIn("n.md", expected)
        # Poison the cache: a served hit would now report nothing.
        path = self.ws / "state" / MOD.CACHE_NAME
        data = json.loads(path.read_text())
        for e in data["entries"].values():
            e["row"] = "clean"
        path.write_text(json.dumps(data))

        self.assertIsNone(MOD._stat_key(self.ws / "no-such-file"))
        self._fail_stat_in_stat_key(saved)
        calls = self._count_scans()
        rc, out = self._main(str(self.ws))
        self.assertIn(Path("memory/n.md"), calls, "a copy whose stat failed was not rescanned")
        self.assertNotIn(Path("memory/m.md"), calls, "an unaffected copy was rescanned")
        self.assertIn("n.md", out, "a stat failure let a poisoned cache row hide the copy")
        ck = f"{self.batch.name}/memory/n.md"
        entries = json.loads(path.read_text())["entries"]
        self.assertNotIn(ck, entries, "a row with no stat key was cached")

    def test_a_live_stat_failure_also_rescans(self):
        live = self._live("memory/n.md", "base\n")
        self._saved("memory/n.md", "base\npeer fact\n")
        self.assertEqual(self._main(str(self.ws))[0], 1)
        self._fail_stat_in_stat_key(live)
        calls = self._count_scans()
        rc, out = self._main(str(self.ws))
        self.assertEqual((rc, [str(c) for c in calls]), (1, ["memory/n.md"]))

    def test_a_cache_that_cannot_be_written_still_gives_the_correct_report(self):
        self._live("memory/n.md", "base\n")
        self._saved("memory/n.md", "base\npeer fact\n")
        self._live("memory/m.md", "base\nmerged\n")
        self._saved("memory/m.md", "base\nmerged\n")
        expected = self._main(str(self.ws))
        self.assertEqual(expected[0], 1)
        # `state` as a regular file: every write under it raises OSError.
        shutil.rmtree(self.ws / "state")
        (self.ws / "state").write_text("not a directory\n")
        calls = self._count_scans()
        self.assertEqual(self._main(str(self.ws)), expected)
        self.assertEqual(self._main(str(self.ws)), expected)
        self.assertEqual(len(calls), 4, "without a cache every copy is rescanned each run")
        self.assertEqual(self._main(str(self.ws), "--full"), expected)
        self.assertTrue((self.ws / "state").is_file())


class TestMalformedCache(_Base):
    def setUp(self):
        super().setUp()
        self.rel = "notes/a+[1].md"
        self.ck = f"{self.batch.name}/{self.rel}"
        for rel in (self.rel, "notes/other.md"):
            self._live(rel, "local fact\n")
            self._saved(rel, "peer fact\n")
        self.expected = self._main(str(self.ws))
        self.cache_path = self.ws / "state" / MOD.CACHE_NAME
        self.cache = json.loads(self.cache_path.read_text())
        self.calls = self._count_scans()

    def _assert_recovers(self, entry):
        data = json.loads(json.dumps(self.cache))
        data["entries"][self.ck] = entry
        self.cache_path.write_text(json.dumps(data))
        self.calls.clear()
        self.assertEqual(self._main(str(self.ws)), self.expected)
        self.assertEqual(self.calls, [Path(self.rel)])
        self.assertEqual(json.loads(self.cache_path.read_text()), self.cache)

    def test_non_object_entries_are_rescanned(self):
        for entry in (None, False, True, 0, 1, "entry", [], [1]):
            with self.subTest(entry=entry):
                self._assert_recovers(entry)

    def test_incomplete_or_invalid_fields_are_rescanned(self):
        original = self.cache["entries"][self.ck]
        for field in ("saved", "live", "key", "row"):
            with self.subTest(missing=field):
                self._assert_recovers({k: v for k, v in original.items() if k != field})
        invalid = {
            "saved": [None, {}, [1], [1, 2, -1], [True, 2, 3]],
            "live": [None, {}, [1], [1, 2, -1], [1, 2.0, 3], "unknown"],
            "key": [None, [], {}, 1, "other-copy@0123456789abcdef", self.ck + "@invalid"],
            "row": [None, {}, "unknown", [], [1], [0, 0, 0], [-1, -1, 0],
                    [1, 2, -1], [1, 0, 0], [1, True, 0], [1, 1.0, 0], ["1", 1, 0]],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self._assert_recovers(dict(original, **{field: value}))

    def test_invalid_entry_collections_are_ignored(self):
        for entries in (None, [], [1], "entries", 1):
            with self.subTest(entries=entries):
                data = dict(self.cache, entries=entries)
                self.cache_path.write_text(json.dumps(data))
                self.calls.clear()
                self.assertEqual(self._main(str(self.ws)), self.expected)
                self.assertCountEqual(self.calls, [Path(self.rel), Path("notes/other.md")])

    def test_boolean_stat_fields_are_rescanned_despite_integer_equality(self):
        real = MOD._stat_key
        MOD._stat_key = lambda _path: [1, 1, 0]
        self.addCleanup(setattr, MOD, "_stat_key", real)
        self.assertEqual(self._main(str(self.ws), "--full"), self.expected)
        self.cache = json.loads(self.cache_path.read_text())
        for field in ("saved", "live"):
            for index, value in enumerate((True, True, False)):
                with self.subTest(field=field, index=index):
                    stat = [1, 1, 0]
                    stat[index] = value
                    self.assertEqual(stat, [1, 1, 0])
                    original = self.cache["entries"][self.ck]
                    self._assert_recovers(dict(original, **{field: stat}))

    def test_another_copys_retirement_key_cannot_silence_a_row(self):
        other_ck = f"{self.batch.name}/notes/other.md"
        done, err = MOD.retire(self.ws, [other_ck])
        self.assertEqual((done, err), ([other_ck], None))
        expected = self._main(str(self.ws))
        self.assertIn(self.rel, expected[1])
        self.assertNotIn("other.md", expected[1])
        data = json.loads(self.cache_path.read_text())
        data["entries"][self.ck]["key"] = data["entries"][other_ck]["key"]
        self.cache_path.write_text(json.dumps(data))
        self.calls.clear()
        self.assertEqual(self._main(str(self.ws)), expected)
        self.assertEqual(self.calls, [Path(self.rel)])

    def test_valid_row_variants_are_reused(self):
        self._live("notes/clean.md", "peer fact\n")
        self._saved("notes/clean.md", "peer fact\n")
        self._saved("notes/missing.md", "peer fact\n")
        self._saved("notes/directory.md", "peer fact\n")
        (self.ws / "notes/directory.md").mkdir()
        expected = self._main(str(self.ws), "--full")
        self.calls.clear()
        self.assertEqual(self._main(str(self.ws)), expected)
        self.assertEqual(self.calls, [])
        data = json.loads(self.cache_path.read_text())
        for rel, row in (("notes/missing.md", "clean"),
                         ("notes/directory.md", None)):
            with self.subTest(rel=rel):
                data["entries"][f"{self.batch.name}/{rel}"]["row"] = row
                self.cache_path.write_text(json.dumps(data))
                self.calls.clear()
                self.assertEqual(self._main(str(self.ws)), expected)
                self.assertIn(Path(rel), self.calls)
                data = json.loads(self.cache_path.read_text())


class TestDailyGate(_Base):
    def setUp(self):
        super().setUp()
        self._live("memory/n.md", "base\n")
        self._saved("memory/n.md", "base\npeer\n")
        self.scans = []
        real = MOD.unmerged

        def counting(ws, full=False):
            self.scans.append(full)
            return real(ws, full=full)
        MOD.unmerged = counting
        self.addCleanup(setattr, MOD, "unmerged", real)

    def test_second_daily_call_within_24h_does_not_run_and_force_does(self):
        self.assertEqual(self._main("--daily", str(self.ws))[0], 1)
        self.assertEqual(len(self.scans), 1)
        rc, out = self._main("--daily", str(self.ws))
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("sync-conflicts: skipped"), out)
        self.assertEqual(len(self.scans), 1, "a gated call still scanned")
        self.assertEqual(self._main("--daily", "--force", str(self.ws))[0], 1)
        self.assertEqual(len(self.scans), 2)
        self.assertEqual(self._main(str(self.ws))[0], 1, "a manual run must not be gated")
        self.assertEqual(len(self.scans), 3)

    def test_a_stamp_older_than_24h_runs(self):
        stamp = self.ws / "state" / MOD.LAST_RUN_NAME
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"ts": int(time.time()) - 25 * 3600}))
        self.assertEqual(self._main("--daily", str(self.ws))[0], 1)
        self.assertEqual(len(self.scans), 1)

    def test_a_failed_scan_leaves_no_stamp(self):
        missing = Path(self._tmp.name) / "nope"
        self.assertEqual(self._main("--daily", str(missing))[0], 2)
        self.assertFalse((missing / "state" / MOD.LAST_RUN_NAME).exists())


class TestRerunCost(_Base):
    def test_a_rerun_on_an_unchanged_tree_reads_no_copy(self):
        # Counted, not timed: a rerun is fast because it opens none of the compared files.
        for i in range(40):
            self._live(f"notes/{i}.md", "live line\n")
            self._saved(f"notes/{i}.md", f"peer only line {i}\n")
        opened, real = [], io.open

        def counting(file, *a, **kw):
            if isinstance(file, (str, os.PathLike)) and Path(file).parent.name == "notes":
                opened.append(str(file))
            return real(file, *a, **kw)
        with mock.patch.object(io, "open", counting):
            first = self._main(str(self.ws))
            self.assertEqual(len(opened), 80, "the first run reads each copy and its live file once")
            opened.clear()
            second = self._main(str(self.ws))
        self.assertEqual(first, second)
        self.assertEqual(opened, [], "a rerun on an unchanged tree read files again")


if __name__ == "__main__":
    unittest.main()
