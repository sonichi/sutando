#!/usr/bin/env python3
"""extract.py pick('last'/'current') skips pool-worker transcripts.

A worker seat writes its transcript into the core's project dir and stays live,
so by mtime it is always newest; the boot recap then summarized the worker
instead of the core's previous session.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXTRACT = REPO / "skills" / "session-recap" / "scripts" / "extract.py"

STARTUP = ("<command-message>startup</command-message>\n"
           "<command-name>/startup</command-name>")


def _load():
    spec = importlib.util.spec_from_file_location("recap_extract", EXTRACT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(path: Path, first_user, mtime: float) -> None:
    lines = [json.dumps({"type": "custom-title", "title": "x"}),
             json.dumps({"type": "user", "isSidechain": False,
                         "message": {"content": first_user}})]
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (mtime, mtime))


class TestPickSkipsWorker(unittest.TestCase):
    def setUp(self):
        self.mb = _load()

    def _sorted(self, d: Path):
        return sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)

    def test_last_and_current_skip_live_workers(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _write(d / "prev-core.jsonl", STARTUP, 1000)
            _write(d / "cur-core.jsonl", STARTUP, 2000)
            _write(d / "worker-a.jsonl", STARTUP + "\n<command-args>--worker</command-args>", 3000)
            # list-form content, as Claude Code also writes user messages
            _write(d / "worker-b.jsonl",
                   [{"type": "text", "text": STARTUP + "\n<command-args>--worker</command-args>"}], 4000)
            s = self._sorted(d)
            self.assertEqual(self.mb.pick(s, "current").name, "cur-core.jsonl")
            self.assertEqual(self.mb.pick(s, "last").name, "prev-core.jsonl")

    def test_classifier_needs_both_startup_and_worker_args(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cases = {
                "core.jsonl": (STARTUP, False),
                "worker.jsonl": (STARTUP + "\n<command-args>--worker</command-args>", True),
                # a core session whose owner merely mentions --worker is still the core
                "mention.jsonl": ("please run /startup --worker on the pro seat", False),
                "other-cmd.jsonl": ("<command-name>/loop</command-name>\n"
                                    "<command-args>--worker</command-args>", False),
                "workers-arg.jsonl": (STARTUP + "\n<command-args>--workers</command-args>", False),
            }
            for name, (body, want) in cases.items():
                _write(d / name, body, 1000)
                self.assertEqual(self.mb.is_worker_transcript(d / name), want, name)

    def test_only_workers_besides_current_errors_on_last(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _write(d / "cur-core.jsonl", STARTUP, 1000)
            _write(d / "worker.jsonl", STARTUP + "\n<command-args>--worker</command-args>", 2000)
            with self.assertRaises(SystemExit):
                self.mb.pick(self._sorted(d), "last")

    def test_classifier_unreadable_empty_and_malformed(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.assertFalse(self.mb.is_worker_transcript(d / "missing.jsonl"))
            (d / "meta-only.jsonl").write_text('{"type": "custom-title"}\n')
            self.assertFalse(self.mb.is_worker_transcript(d / "meta-only.jsonl"))
            (d / "torn.jsonl").write_text(
                "{not json\n" + json.dumps({"type": "user", "message": {"content":
                    STARTUP + "\n<command-args>--worker</command-args>"}}) + "\n")
            self.assertTrue(self.mb.is_worker_transcript(d / "torn.jsonl"))

    def test_cli_resolve_list_and_dump_agree_past_many_workers(self):
        # 15 newer workers fill list's whole window; resolve and dump must still name the core.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _write(d / "prev-core.jsonl", STARTUP + " prev-core-marker", 1000)
            _write(d / "cur-core.jsonl", STARTUP, 2000)
            for i in range(15):
                _write(d / f"worker-{i:02d}.jsonl",
                       STARTUP + "\n<command-args>--worker</command-args>", 3000 + i)

            def run(*a):
                return subprocess.run([sys.executable, str(EXTRACT), *a, "--root", str(d)],
                                      capture_output=True, text=True, check=True).stdout

            self.assertEqual(run("resolve", "--session", "last").strip(), "prev-core")
            self.assertEqual(run("resolve", "--session", "current").strip(), "cur-core")
            self.assertIn("prev-core-marker", run("dump", "--session", "last", "--filter", "user"))
            rows = [json.loads(line) for line in run("list").splitlines()]
            self.assertEqual({r["kind"] for r in rows}, {"worker"})
            self.assertEqual(len(rows), 15)

    def test_resolve_in_process(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            _write(d / "prev-core.jsonl", STARTUP, 1000)
            _write(d / "cur-core.jsonl", STARTUP, 2000)
            _write(d / "worker.jsonl", STARTUP + "\n<command-args>--worker</command-args>", 3000)
            out, argv = io.StringIO(), sys.argv
            sys.argv = ["extract.py", "resolve", "--session", "last", "--root", str(d)]
            try:
                with contextlib.redirect_stdout(out):
                    self.mb.main()
            finally:
                sys.argv = argv
            self.assertEqual(out.getvalue().strip(), "prev-core")

    def test_a_meta_user_event_before_the_command_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "w.jsonl"
            path.write_text("\n".join([
                json.dumps({"type": "user", "isMeta": True, "message": {"content": "caveat"}}),
                json.dumps({"type": "user", "message": {"content":
                    STARTUP + "\n<command-args>--worker</command-args>"}})]) + "\n")
            self.assertTrue(self.mb.is_worker_transcript(path))


if __name__ == "__main__":
    unittest.main()
