#!/usr/bin/env python3
"""src/stop-child.sh: a child that misses one TERM is still stopped, and every stop-and-wait uses it.

bash 5.2 drops a trapped signal that lands while it reads a `$(...)`, and a stopper that sent TERM once
and then waited hung for good. That timing is rare, so the child here drops its first TERM on purpose.
"""
from __future__ import annotations

import contextlib
import itertools
import os
import re
import shutil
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

    def test_a_notifier_stopped_while_it_reads_cleans_up_to_its_end(self):
        """Each notifier's own loop, clean-up and traps; the first step of the clean-up outlasts the read's second.
        From a file, as they run: with `bash -c` the fault does not show."""
        for (rt, bash) in itertools.product(("claude", "codex"), sorted({"/bin/bash", shutil.which("bash") or "/bin/bash"})):
            text = (REPO / f"src/agent/{rt}/cli/task-notifier.sh").read_text()
            clean = re.search(r"^cleanup_notifier\(\) \{\n.*?^\}$", text, re.M | re.S).group(0)
            traps = "\n".join(re.findall(r"^trap .*$", text[text.index(clean):], re.M))
            loop = re.search(r"^while :; do\n(?:(?!done).*\n)*?.*(?:read -r -t|read_event) .*\n(?:(?!done).*\n)*done < \"\$event_dir/events\"$",
                             text, re.M).group(0)
            shared = REPO / "src" / "read-event.sh"
            with self.subTest(rt, bash=bash), tempfile.TemporaryDirectory() as td:
                script = Path(td) / "notifier.sh"
                script.write_text(
                    f'set -euo pipefail\nmkfifo "{td}/events"; exec 4<> "{td}/events"\n(sleep 0.6; kill -TERM $$) > /dev/null &\n'
                    + (f'. "{shared}"\n' if shared.exists() else "")
                    + 'stop_watcher() { local x; x="$(sleep 2.5; echo cleaned)"; echo "$x"; }\n'
                    "log_notifier() { :; }; restore_window() { :; }; standby_end_log() { :; }; clear_workstream_context() { :; }\n"
                    "reconcile_finished_pickups() { :; }; process_announced_queue() { :; }; queue_lost_announcements() { :; }\n"
                    f'queue_retry_interval() {{ echo 1; }}; RETRY_POLL_SEC=1 event_dir="{td}" queue_dir=""; watcher_pid=$$\n'
                    f'rmdir() {{ echo to-its-end; }}\n{clean}\n{traps}\n{loop}\n')
                p = subprocess.Popen([bash, str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
                try:
                    out, err = p.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    self.fail("it never ended")
                finally:
                    p.kill()
                    p.communicate()
                self.assertEqual((out.split(), p.returncode), (["cleaned", "to-its-end"], 143 if rt == "claude" else 0), err[-300:])

    def fake(self, call, ps=(), jobs=(), refused=()):
        """What `call` sends when ps, kill, jobs, sleep and wait are all fakes, so no real pid is ever touched.

        ps and jobs are given one answer per second, the last one for good; kill refuses (no such process) in the
        seconds in `refused`. Returns the lines sent and said, then the call's status."""
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            for name, answers in (("ps", ps), ("jobs", jobs)):
                for i, a in enumerate(answers or [""]):
                    (t / f"{name}{i}").write_text(a + "\n" if a else "")
            for i in refused:
                (t / f"refused{i}").touch()
            script = f"""set -euo pipefail
            . "{HELPER}"
            ms=0
            answer() {{ local s=$((ms / 1000)); while [ ! -e "{td}/$1$s" ]; do s=$((s - 1)); done; cat "{td}/$1$s"; }}
            ps() {{ answer ps; }}
            jobs() {{ [ "$1" != -rp ] || answer jobs; }}
            sleep() {{ case "$1" in 0.1) ms=$((ms + 100)) ;; *) ms=$((ms + 1000)) ;; esac; }}
            wait() {{ echo waited; }}
            say() {{ echo "$((ms / 1000)) said $*"; }}
            kill() {{ [ "$1" != -0 ] || {{ [ -n "${{EXISTS:-}}" ] || [ -n "$(answer ps)" ]; return; }}
                     [ ! -e "{td}/refused$((ms / 1000))" ] || return 1; echo "$((ms / 1000)) $*"; }}
            rc=0; {call} || rc=$?
            echo "rc=$rc" """
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return r.stdout.splitlines()

    def test_a_child_is_signalled_while_the_job_table_holds_it_and_never_after(self):
        for what, jobs, refused, want in (
                ("repeated until reaped", ["42", "42", "42", ""], (), [0, 1, 2]),
                ("already reaped, whoever has its pid now", [""], (), []),
                ("reaped after the first", ["42", ""], (), [0]),
                ("gone between the check and the signal", ["42", ""], (0,), []),
                ("only other children, whose pids contain this one", ["142\n421"], (), [])):
            with self.subTest(what):
                self.assertEqual(self.fake("stop_child_group 42 30 say", jobs=jobs, refused=refused),
                                 [f"{i} -TERM -42" for i in want] + ["waited", "rc=0"])

    def test_a_child_is_stopped_without_ps(self):
        self.assertEqual(self.fake("ps() { echo 'ps was asked'; }; stop_child_group 42 30 say", jobs=["42", ""]),
                         ["0 -TERM -42", "waited", "rc=0"])

    def test_a_child_that_never_stops_is_killed_at_the_limit_and_said_once(self):
        said = "3 said stop-child: pid 42 did not stop within 3s of TERM; sending KILL"
        self.assertEqual(self.fake("stop_child_group 42 3 say", jobs=["42"] * 4 + [""]),
                         ["0 -TERM -42", "1 -TERM -42", "2 -TERM -42", said, "3 -KILL -42", "waited", "rc=0"])

    def test_the_leader_alone_is_asked_and_the_group_killed(self):
        out = self.fake("STOP_LEADER_ONLY=1 stop_child_group 42 2 say", jobs=["42"] * 3 + [""])
        self.assertEqual([line for line in out if "said" not in line],
                         ["0 -TERM 42", "1 -TERM 42", "2 -KILL -42", "waited", "rc=0"])

    def test_a_child_that_survives_kill_is_reported_not_waited_for(self):
        out = self.fake("stop_child_group 42 1 say", jobs=["42"])
        self.assertEqual(out[-2:], ["6 said stop-child: pid 42 is still there 5s after KILL; NOT stopped", "rc=1"])
        self.assertNotIn("waited", out)

    def test_a_real_child_that_ignores_term_is_killed(self):
        self.assertEqual(self.stop(1000, True, stopper='stop_child_group "$p" 2'), (0, "gone", 2))

    MARK = "Wed Dec 23 10:00:00 2026       42 bash watch.sh"
    OURS, ZOMBIE = "S    " + MARK, "Z    " + MARK

    def test_a_process_that_is_not_our_child_is_signalled_only_while_it_is_the_same_one(self):
        ours, later = self.OURS, self.OURS.replace("10:00:00", "10:00:07")
        for what, ps, refused, want, rc in (
                ("until it is gone", [ours, ours, ""], (), [0, 1], 0),
                ("its pid reused", [ours, later], (), [0], 0),
                ("its pid reused before the first signal", [later], (), [], 0),
                ("reused in the same second, by another command", [ours, ours.replace("watch.sh", "x.sh")], (), [0], 0),
                ("reused in the same second, in another group", [ours, ours.replace(" 42 ", " 43 ")], (), [0], 0),
                ("ended", [ours, self.ZOMBIE], (), [0], 0),
                ("gone between the check and the signal", [ours, ""], (0,), [], 0),
                ("never goes: it gives up and says so", [ours], (), [0, 1, 2, 3], 1)):
            with self.subTest(what):
                self.assertEqual(self.fake(f"term_until_gone 42 '{self.MARK}' 4 1", ps, refused=refused),
                                 [f"{i} -TERM 42" for i in want] + [f"rc={rc}"])

    def test_a_process_that_is_not_our_child_gets_nothing_while_ps_cannot_answer(self):
        for what, ps, want, rc in (("for good", [""], [], 1), ("for two seconds", ["", "", self.OURS], [2, 3], 1)):
            with self.subTest(what):
                self.assertEqual(self.fake(f"EXISTS=1; term_until_gone 42 '{self.MARK}' 4 1", ps),
                                 [f"{i} -TERM 42" for i in want] + [f"rc={rc}"])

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
