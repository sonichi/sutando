#!/usr/bin/env python3
"""src/stop-child.sh: a child that misses one TERM is still stopped, and every stop-and-wait uses it.

bash 5.2 drops a trapped signal that lands while it reads a `$(...)`, and a stopper that sent TERM once
and then waited hung for good. That timing is rare, so the child here drops its first TERM on purpose.
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "src" / "stop-child.sh"
# argv: how many TERMs to drop, and a file that gets one line per TERM received.
CHILD = ("import os, signal, sys\n"
         "if len(sys.argv) > 3: os.setsid()\n"
         "left = [int(sys.argv[1])]\n"
         "def term(*_):\n"
         "    open(sys.argv[2], 'a').write('TERM\\n')\n"
         "    if not left[0]: os._exit(0)\n"
         "    left[0] -= 1\n"
         "signal.signal(signal.SIGTERM, term)\n"
         "print('ready', flush=True)\n"
         "while True: signal.pause()\n")


class StopChild(unittest.TestCase):
    def stop(self, drops, group, before="", stopper='stop_child_group "$p"'):
        """What a `set -e` bash caller prints after stopping such a child, and how many TERMs the child saw."""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "terms"
            log.write_text("")
            (Path(td) / "child.py").write_text(CHILD)
            script = (f'set -euo pipefail\n. "{HELPER}"\n'
                      f'"{sys.executable}" "{td}/child.py" {drops} "{log}" {"own-group" if group else ""} > "{td}/out" &\np=$!\n'
                      f'until grep -q ready "{td}/out"; do sleep 0.05; done\n{before}\n{stopper}\n'
                      'if kill -0 "$p" 2>/dev/null; then echo alive; else echo gone; fi\njobs -r\n')
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout.strip(), log.read_text().count("TERM")

    def test_a_child_that_drops_a_term_is_stopped_by_the_next(self):
        for group in (True, False):
            with self.subTest(own_group=group):
                self.assertEqual(self.stop(2, group), (0, "gone", 3))

    def test_a_child_that_stops_at_once_gets_one_term(self):
        self.assertEqual(self.stop(0, True), (0, "gone", 1))

    def test_it_ends_its_own_sender_even_when_the_caller_ignores_term(self):
        # A notifier ignores TERM once its cleanup has begun; `jobs -r` above would list a sender left behind.
        self.assertEqual(self.stop(1, True, before="trap '' HUP INT TERM"), (0, "gone", 2))

    def test_one_term_then_wait_hangs_on_such_a_child(self):
        # The control: what the callers did before.
        # Only the KILL after 3 s, standing for somebody losing patience, ends it.
        old = 'kill -TERM "$p"; ( sleep 3; echo "still waiting"; kill -KILL "$p" ) & wait "$p" || true'
        rc, out, seen = self.stop(1, False, stopper=old)
        self.assertEqual((rc, out.splitlines()[0], seen), (0, "still waiting", 1))

    def test_every_stop_and_wait_of_a_watcher_or_notifier_uses_it(self):
        for rel, function in (("src/agent/claude/cli/task-notifier.sh", "stop_watcher"),
                              ("src/agent/codex/cli/task-notifier.sh", "stop_watcher"),
                              ("src/agent/codex/cli/task-notifier-supervisor.sh", "stop_child")):
            text = (REPO / rel).read_text()
            body = re.search(rf"^{function}\(\) \{{\n(.*?)^\}}", text, re.M | re.S).group(1)
            self.assertIn("stop_child_group ", body, rel)
            self.assertNotRegex(body, r"(?m)^\s*(kill|wait) ", rel)

    def test_a_notifier_ignores_a_repeated_term_from_the_start_of_its_cleanup(self):
        for rt in ("claude", "codex"):
            text = (REPO / f"src/agent/{rt}/cli/task-notifier.sh").read_text()
            self.assertRegex(text, r"(?m)^cleanup_notifier\(\) \{\n  trap '' HUP INT TERM")


if __name__ == "__main__":
    unittest.main()
