#!/usr/bin/env python3
"""skills/memory-guard: reading a cgroup v2 memory limit, and stopping a command before it.

Every test points the guard at a fake cgroup directory, so it runs the same on a Mac and in CI.
Run: python3 skills/memory-guard/tests/memory-guard.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "memory_guard.py"  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(SCRIPT.parent))
import memory_guard as mg  # noqa: E402

GIB = 1024 ** 3
MIB = 1024 ** 2


def fake_cgroup(root: Path, limit="3221225472", current=str(800 * MIB), inactive_file=0,
                oom_group="1", oom_kill=0) -> Path:
    cg = root / "cg"
    cg.mkdir(exist_ok=True)
    (cg / "memory.max").write_text(f"{limit}\n")
    (cg / "memory.current").write_text(f"{current}\n")
    (cg / "memory.stat").write_text(f"anon 1\ninactive_file {inactive_file}\nactive_file 2\n")
    (cg / "memory.oom.group").write_text(f"{oom_group}\n")
    (cg / "memory.events").write_text(f"low 0\nhigh 0\nmax 0\noom 0\noom_kill {oom_kill}\n")
    return cg


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_limit_and_working_set_subtract_inactive_file_cache(self):
        cg = fake_cgroup(self.tmp, current=str(2 * GIB), inactive_file=GIB // 2)
        snap = mg.snapshot(cg)
        self.assertEqual(snap["limit_bytes"], 3 * GIB)
        self.assertEqual(snap["working_set_bytes"], 2 * GIB - GIB // 2)
        self.assertEqual(snap["headroom_bytes"], 3 * GIB - (2 * GIB - GIB // 2))
        self.assertTrue(snap["oom_kills_whole_container"])
        self.assertEqual(snap["oom_kills"], 0)

    def test_no_limit_spellings_read_as_none(self):
        for spelling in ("max", "9223372036854771712", "", "garbage"):
            with self.subTest(spelling=spelling):
                self.assertIsNone(mg.limit_bytes(fake_cgroup(self.tmp, limit=spelling)))
        self.assertIsNone(mg.limit_bytes(self.tmp / "absent"))

    def test_status_line_names_the_whole_container_risk_only_when_oom_group_is_set(self):
        line = mg.status_line(mg.snapshot(fake_cgroup(self.tmp, current=str(768 * MIB))))
        self.assertIn("limit 3072 MiB, in use 768 MiB (25%), headroom 2304 MiB", line)
        self.assertIn("restarts the whole container", line)
        line = mg.status_line(mg.snapshot(fake_cgroup(self.tmp, oom_group="0")))
        self.assertNotIn("whole container", line)
        self.assertIn("no container memory limit",
                      mg.status_line(mg.snapshot(fake_cgroup(self.tmp, limit="max"))))

    def test_status_cli_json(self):
        cg = fake_cgroup(self.tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(mg.main(["--cgroup-dir", str(cg), "status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["limit_bytes"], 3 * GIB)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def guard(self, cg: Path, *cmd: str, fraction="0.85"):
        return subprocess.run([sys.executable, str(SCRIPT), "--cgroup-dir", str(cg), "run",
                               "--max-fraction", fraction, "--interval", "0.05", "--grace", "1",
                               "--", *cmd], capture_output=True, text=True, timeout=60)

    def test_command_exit_status_passes_through_under_the_limit(self):
        cg = fake_cgroup(self.tmp)
        r = self.guard(cg, sys.executable, "-c", "import sys; print('hi'); sys.exit(7)")
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (7, "hi", ""))

    def test_without_a_limit_the_command_only_runs(self):
        cg = fake_cgroup(self.tmp, limit="max", current=str(100 * GIB))
        r = self.guard(cg, sys.executable, "-c", "import sys; sys.exit(5)")
        self.assertEqual((r.returncode, r.stderr), (5, ""))

    def test_reclaimable_cache_does_not_stop_a_run(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB), inactive_file=GIB)
        r = self.guard(cg, sys.executable, "-c", "import time; time.sleep(0.4)")
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_crossing_the_threshold_stops_the_whole_process_group(self):
        cg = fake_cgroup(self.tmp)
        pidfile = self.tmp / "grandchild.pid"
        # The shell backgrounds a grandchild and waits: both must be gone when the guard returns.
        script = f"sleep 60 & echo $! > {pidfile}; wait"

        def climb():
            deadline = time.time() + 10
            while not pidfile.exists() and time.time() < deadline:
                time.sleep(0.05)
            (cg / "memory.current").write_text(f"{int(2.9 * GIB)}\n")

        t = threading.Thread(target=climb)
        t.start()
        started = time.monotonic()
        r = self.guard(cg, "sh", "-c", script)
        t.join()
        self.assertEqual(r.returncode, mg.STOPPED_EXIT)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn("memory-guard: stopped sh -c", r.stderr)
        self.assertIn("reached 85% of the 3072 MiB limit", r.stderr)
        grandchild = int(pidfile.read_text().strip())
        deadline = time.time() + 5
        while alive(grandchild) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(grandchild), "the guard left the command's background child running")

    def test_a_child_that_ignores_sigterm_is_killed_after_the_grace(self):
        cg = fake_cgroup(self.tmp, current=str(3 * GIB))
        code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        started = time.monotonic()
        r = self.guard(cg, sys.executable, "-c", code)
        self.assertEqual(r.returncode, mg.STOPPED_EXIT)
        self.assertLess(time.monotonic() - started, 15)

    def test_fraction_is_bounded(self):
        cg = fake_cgroup(self.tmp)
        for bad in ("0.99", "0", "lots"):
            with self.subTest(bad=bad):
                r = self.guard(cg, "true", fraction=bad)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("--max-fraction", r.stderr)

    def test_run_needs_a_command(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "run", "--"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_manifest_declares_the_default(self):
        cfg = json.loads((SCRIPT.parent.parent / "manifest.json").read_text())["config"]
        self.assertEqual(float(cfg["MEMORY_GUARD_MAX_FRACTION"]), mg.DEFAULT_FRACTION)


if __name__ == "__main__":
    unittest.main()
