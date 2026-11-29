#!/usr/bin/env python3
"""extract.py pick('last'/'current') skips pool-worker transcripts.

A worker seat writes its transcript into the core's project dir and stays live,
so by mtime it is always newest; the boot recap then summarized the worker
instead of the core's previous session.
"""
import importlib.util
import json
import os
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


if __name__ == "__main__":
    unittest.main()
