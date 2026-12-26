#!/usr/bin/env python3
"""An announcement that never reached the notifier is made good after a time-out, and nothing runs twice.

The watcher writes each announcement into a log before it sends it; what is in the log and never arrived is queued. Each
case runs both notifiers' own loop and their own way of queueing, with the real checks for a claim, a worker and a
result. Only the typing into the core is replaced: a queued task whose file is still there is noted, and answered at once.

Run: python3 tests/lost-announcement-is-queued.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env
from _helpers.process_group import popen_bound

isolate_os_environ()

import ast
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NOTIFIERS = {name: REPO / "src" / "agent" / name / "cli" / "task-notifier.sh" for name in ("claude", "codex")}
OWN = ("has_result", "filename_is_worker_held", "filename_is_claimed", "enqueue_announced_task")
LOG, SEND = "SUTANDO_ANNOUNCED_LOG", "emit_dispatch_task_file task-1.txt"
LOSE = f"{SEND} >/dev/null"

WORKER = ("mkdir -p \"$DELIVERIES_DIR/w1\"; TASKS_DIR=\"$DELIVERIES_DIR/w1\"; SUTANDO_INBOX_KIND=deliveries; "
          "SUTANDO_INBOX_RESOLVER=x")
NOTE = "note_announced \"$WORKSPACE_DIR/tasks/task-1.txt\""

# What the watcher does, what else is there, and what runs in the end. The time limit is one second.
CASES = {
    "the line is lost": (LOSE, "", ["task-1.txt"]),
    "the line arrives": (SEND, "", ["task-1.txt"]),
    "it arrives a moment after it was noted": (f"{LOSE}; sleep 0.7; echo 'TASK_FILE: task-1.txt'", "", ["task-1.txt"]),
    "announced twice, one of them lost": (f"{SEND}; {LOSE}", "", ["task-1.txt"]),
    "two are lost, and one between them arrives": (f"{LOSE}; emit_dispatch_task_file task-2.txt; emit_dispatch_task_file task-3.txt >/dev/null", "", ["task-1.txt", "task-2.txt", "task-3.txt"]),
    "lost, and still in the queue": (LOSE, "printf normal > \"$queue_dir/task-1.txt\"; printf %s \"$TASKS_DIR/task-1.txt\" > \"$PAYLOAD_DIR/task-1.txt\"; KEEP=1", ["task-1.txt"]),
    "lost, and claimed by a handler": (LOSE, "mkdir -p \"$CLAIMS_DIR/task-1.txt\"", []),
    "lost, and handed to a worker": (LOSE, "mkdir -p \"$DELIVERIES_DIR/w1\"; : > \"$DELIVERIES_DIR/w1/task-1.txt\"", []),
    "lost, and answered but not archived": (LOSE, "echo done > \"$RESULTS_DIR/task-1.txt\"", []),
    "lost, and gone since": (LOSE, "mv \"$TASKS_DIR/task-1.txt\" \"$TASKS_DIR/archive/\"", []),
    "lost, while the core is working": (f"{LOSE}; sleep 2.6; rm \"$BUSY\"", ": > \"$BUSY\"", ["task-1.txt"]),
    "lost, and the core found it itself": (f"{LOSE}; sleep 2.6; echo done > \"$RESULTS_DIR/task-1.txt\"; rm \"$BUSY\"", ": > \"$BUSY\"", []),
    "lost on its way to a worker": (NOTE, f"{WORKER}; : > \"$DELIVERIES_DIR/w1/task-1.txt\"", ["task-1.txt"]),
    "announced to a worker, and taken back from it since": (NOTE, WORKER, []),
    "announced to a worker, and accepted since": (NOTE, f"{WORKER}; : > \"$DELIVERIES_DIR/w1/task-1.accepted\"", []),
    "never announced: held, routed elsewhere, or another worker's": (":", "", []),
    "still being written": (":", "mv \"$TASKS_DIR/task-1.txt\" \"$TASKS_DIR/.task-1.txt.tmp\"", []),
}

# Nothing is said of these: the file is gone from the inbox, or it is answered before anybody looks.
SILENT = ("lost, and gone since",)


def _function(source: str, name: str) -> str:
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}$", source, re.M | re.S).group(0)


class Lost(unittest.TestCase):
    def ran(self, notifier: Path, does: str, there: str) -> "tuple[list[str], str]":
        source = notifier.read_text()
        loop = re.search(r"^while :; do\n(?:(?!^done).*\n)*?.*read_event.*\n(?:(?!^done).*\n)*^done < \"\$event_dir/events\"$", source, re.M).group(0)
        own = "\n".join(_function(source, n) for n in OWN)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for d in ("tasks/archive", "results", "state/inflight", "claims", "deliveries", "ev/queue", "ev/payload"):
                (ws / d).mkdir(parents=True)
            for n in (1, 2, 3):
                (ws / "tasks" / f"task-{n}.txt").write_text(f"id: task-{n}\nsource: x\ntask: hi\n")
            script = f'''set -euo pipefail
. "{REPO}/src/read-event.sh"
NOTIFIER_PY="{sys.executable}" DISPATCH_PY="{REPO}/src/delivery/task_dispatch.py" WORKSPACE_DIR="{ws}" TASKS_DIR="{ws}/tasks"
RESULTS_DIR="{ws}/results" INFLIGHT_DIR="{ws}/state/inflight" CLAIMS_DIR="{ws}/claims" DELIVERIES_DIR="{ws}/deliveries"
event_dir="{ws}/ev" queue_dir="{ws}/ev/queue" PAYLOAD_DIR="{ws}/ev/payload" RETRY_POLL_SEC=1 KEEP="" BUSY="{ws}/busy"
core_is_idle() {{ [ ! -e "$BUSY" ]; }}
log_notifier() {{ echo "log: $*"; }}; mark_worker_stage() {{ :; }}; pickup_event() {{ :; }}; queue_retry_interval() {{ echo 1; }}
{own}
process_announced_queue() {{
  local f
  for f in "$queue_dir"/*; do
    [ -e "$f" ] || continue
    f="${{f##*/}}"
    [ ! -e "$RESULTS_DIR/$f" ] || continue
    if "$NOTIFIER_PY" "$DISPATCH_PY" head-abandoned "$RESULTS_DIR" "$f" "$(cat "$PAYLOAD_DIR/$f")"; then rm -f "$queue_dir/$f"; continue; fi
    echo "ran: $f"; echo done > "$RESULTS_DIR/$f"; [ -n "$KEEP" ] || rm -f "$queue_dir/$f"
  done
}}
{there or ":"}
ANNOUNCED_LOG="$event_dir/announced"; : > "$ANNOUNCED_LOG"; : > "$ANNOUNCED_LOG.read"
mkfifo "$event_dir/events"
( set +e; export {LOG}="$ANNOUNCED_LOG"; TASKS_DIR=""; . "{REPO}/src/task-emit.sh"; {does}; sleep 3.6 ) > "$event_dir/events" &
watcher_pid=$!
{loop}
'''
            done = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stderr, "")
        return [line[5:] for line in done.stdout.split("\n") if line.startswith("ran: ")], done.stdout

    def test_every_case_for_both_notifiers(self):
        cases = [(name, case) for name in NOTIFIERS for case in CASES]
        with ThreadPoolExecutor(8) as pool:                     # each only waits for time-outs
            done = list(pool.map(lambda c: self.ran(NOTIFIERS[c[0]], *CASES[c[1]][:2]), cases))
        for (name, case), (ran, out) in zip(cases, done):
            with self.subTest(notifier=name, case=case):
                self.assertEqual(sorted(ran), CASES[case][2], out)
                self.assertEqual("never arrived" in out, "lost" in case and case not in SILENT, out)

    def test_the_claude_core_is_idle_only_with_no_turn_and_an_empty_composer(self):
        harness = {}
        for name in ("IDLE_FOOTER", "BUSY_FOOTER", "DRAFT_FOOTER"):
            harness[name] = ast.literal_eval(re.search(rf"^{name} = (.*)$", (REPO / "tests/claude-task-notifier.test.py").read_text(), re.M).group(1))
        for name, idle in (("IDLE_FOOTER", True), ("BUSY_FOOTER", False), ("DRAFT_FOOTER", False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as td:
                (Path(td) / "pane").write_text(harness[name] + "\n")
                done = subprocess.run(["/bin/bash", "-c", f'tmux() {{ cat "{td}/pane"; }}; NOTIFIER_PY="{sys.executable}"\n'
                                       f'PANE_GATE_PY="{REPO}/src/delivery/pane_gate.py" WORKSPACE_DIR="{td}" TMUX_SOCKET=x SESSION=x TARGET=x\n'
                                       + _function(NOTIFIERS["claude"].read_text(), "core_is_idle") + "\ncore_is_idle"], timeout=60)
                self.assertEqual(done.returncode == 0, idle)

    def test_the_watcher_keeps_the_log_to_itself(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for d in ("tasks", "results", "state", "bin"):
                (ws / d).mkdir()
            (ws / "tasks" / "task-1.txt").write_text("id: task-1\nsource: x\ntask: hi\n")
            (ws / "bin" / "fswatch").write_text(f"#!/bin/bash\nenv > '{ws}/env.tmp'; mv '{ws}/env.tmp' '{ws}/env'; exec sleep 60\n")
            (ws / "bin" / "fswatch").chmod(0o755)
            env = isolated_child_env(PATH=f"{ws}/bin:/usr/bin:/bin", TMPDIR=td, SUTANDO_WORKSPACE_DIR=td, SUTANDO_ANNOUNCED_LOG=f"{ws}/announced",
                                     SUTANDO_PY=sys.executable)
            watcher = popen_bound(["/bin/bash", str(REPO / "src/watch-tasks-stream.sh"), f"{ws}/tasks", "--role", "standby", "--inbox", f"{ws}/tasks"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                end = time.monotonic() + 60
                while not (ws / "env").exists() and watcher.poll() is None and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertTrue((ws / "env").exists(), "the watcher started its fswatch")
                self.assertNotIn("SUTANDO_ANNOUNCED_LOG", (ws / "env").read_text())
                self.assertEqual((ws / "announced").read_text(), "TASK_FILE: task-1.txt\n", "it still notes what it announces")
            finally:
                os.killpg(watcher.pid, signal.SIGKILL)
                watcher.communicate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
