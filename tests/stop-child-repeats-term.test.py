#!/usr/bin/env python3
"""src/stop-child.sh: a child that misses one TERM is still stopped, and every stop-and-wait uses it.

bash 5.2 drops a trapped signal that lands while it reads a `$(...)`, and a stopper that sent TERM once
and then waited hung for good. That timing is rare, so the child here drops its first TERM on purpose.
"""
from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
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

    def test_a_caller_whose_own_read_the_signal_interrupted_still_ends(self):
        # A notifier's shape: it reads a FIFO, and TERM makes it stop its child from the EXIT trap. macOS's
        # bash 3.2 crashes, or spins for good, on a `read` in that cleanup.
        for _ in range(5):
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "child.py").write_text(CHILD)
                script = (f'set -uo pipefail\n. "{HELPER}"\nmkfifo "{td}/fifo"\n'
                          f'"{sys.executable}" "{td}/child.py" 0 "{td}/terms" own-group > "{td}/fifo" 2>/dev/null & p=$!; echo "$p" > "{td}/pid"\n'
                          "clean() { trap '' HUP INT TERM; stop_child_group \"$p\"; echo cleaned; }\n"
                          "trap clean EXIT\ntrap 'exit 0' HUP INT TERM\n"
                          f'while IFS= read -r line; do echo "$line"; done < "{td}/fifo"\n')
                p = subprocess.Popen(["/bin/bash", "-c", script], stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(p.stdout.readline(), "ready\n")
                    time.sleep(0.2)
                    p.send_signal(signal.SIGTERM)
                    self.assertEqual((p.communicate(timeout=20)[0], p.returncode), ("cleaned\n", 0))
                finally:
                    p.kill()
                    p.wait()
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(int((Path(td) / "pid").read_text()), signal.SIGKILL)

    def fake(self, call, ps, jobs="", refused=()):
        """The TERMs `call` sends when ps, kill, jobs, sleep and wait are all fakes, so no real pid is ever touched.

        ps and jobs are given one answer per second; kill refuses (no such process) in the seconds in `refused`."""
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            for name, answers in (("ps", ps), ("jobs", jobs)):
                for i, a in enumerate(answers):
                    (t / f"{name}{i}").write_text(a + "\n" if a else "")
            for i in refused:
                (t / f"refused{i}").touch()
            (t / "ms").write_text("0")
            script = f"""set -euo pipefail
            . "{HELPER}"
            now() {{ echo $(( $(cat "{td}/ms") / 1000 )); }}
            ps() {{ cat "{td}/ps$(now)" 2>/dev/null; }}
            jobs() {{ [ "$1" != -rp ] || cat "{td}/jobs$(now)" 2>/dev/null || true; }}
            sleep() {{ local ms=1000; [ "$1" != 0.1 ] || ms=100; echo $(( $(cat "{td}/ms") + ms )) > "{td}/ms"; }}
            wait() {{ echo waited; }}
            kill() {{ [ "$1" != -0 ] || {{ [ -s "{td}/ps$(now)" ]; return; }}
                     [ ! -e "{td}/refused$(now)" ] || return 1; echo "$(now) $*"; }}
            {call}
            echo end"""
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            *sent, end = r.stdout.splitlines()
            self.assertEqual(end, "end")
            return sent

    OURS, OTHER, ZOMBIE = "S  Wed Dec 23 10:00:00 2026", "S  Wed Dec 23 10:00:07 2026", "Z  Wed Dec 23 10:00:00 2026"

    def test_a_child_is_signalled_only_while_it_is_the_same_unreaped_process(self):
        ours, other, zombie = self.OURS, self.OTHER, self.ZOMBIE
        for what, ps, jobs, refused, want in (
                ("repeated until reaped", [ours] * 3, ["42"] * 3, (), [0, 1, 2]),
                ("reaped, and its pid already someone else's", [other] * 3, [""], (), []),
                ("reaped after the first, its pid reused at once", [ours, other, other], ["42", ""], (), [0]),
                ("another process under its pid", [ours, other, other], ["42"] * 3, (), [0]),
                ("start time unreadable, then readable", ["", "", ours], ["42"] * 3, (), [2]),
                ("start time never readable", [""] * 3, ["42"] * 3, (), []),
                ("ended, not yet reaped", [ours, zombie, zombie], ["42"] * 3, (), [0]),
                ("gone between the check and the signal", [ours, ""], ["42", ""], (0,), []),
                ("another child's pid contains this one", [ours] * 2, ["142\n421"] * 2, (), [])):
            with self.subTest(what):
                sent = self.fake("stop_child_group 42", ps, jobs, refused)
                self.assertEqual(sent, [f"{i} -TERM -42" for i in want] + ["waited"])

    def test_a_process_that_is_not_our_child_is_signalled_only_while_it_is_the_same_one(self):
        ours, other, zombie = self.OURS, self.OTHER, self.ZOMBIE
        for what, ps, refused, want in (
                ("until it is gone", [ours, ours], (), [0, 1]),
                ("its pid reused", [ours, other, other], (), [0]),
                ("its pid reused before the first signal", [other] * 3, (), []),
                ("start time unreadable once", ["", ours], (), []),
                ("ended", [ours, zombie, zombie], (), [0]),
                ("gone between the check and the signal", [ours, ""], (0,), []),
                ("never goes: it gives up", [ours] * 9, (), [0, 1, 2, 3])):
            with self.subTest(what):
                sent = self.fake(f"term_until_gone 42 '{ours[3:]}' 4 1", ps, refused=refused)
                self.assertEqual(sent, [f"{i} -TERM 42" for i in want])

    def test_an_unreadable_start_time_of_a_live_pid_is_asked_again_not_signalled(self):
        sent = self.fake("kill() { [ \"$1\" = -0 ] || echo \"$(now) $*\"; }\n"
                         f"term_until_gone 42 '{self.OURS[3:]}' 4 1", ["", "", self.OURS, self.OTHER])
        self.assertEqual(sent, ["2 -TERM 42"])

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
