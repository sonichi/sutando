#!/usr/bin/env python3
"""The task-event handler is declared by writing a config file the watcher
fswatches -- so a handler that appears (or changes) mid-run takes effect on
the NEXT task, with no watcher restart.

Three properties, against a live watcher process and REAL fswatch (no stub --
this is exactly the live-streaming path a stub fswatch never exercises):

1. No config file at start: a task is emitted straight to the live core.
2. The config file is written WHILE the watcher is already running (the same
   atomic tmp-then-rename write pool_roster.publish_task_event_handler() does):
   the VERY NEXT task is routed through the declared handler. No restart.
3. A pool worker (SUTANDO_INSTANCE_ID set, watching its own <ws>/deliveries/<id>
   inbox) never watches or reads the config file at all -- even with one
   already present, its tasks are always emitted directly. Core-only,
   unconditionally.

Run: python3 tests/watch-tasks-stream-config-hot-reload.test.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.process_group import kill_group, popen_bound, unbind  # noqa: E402
from _helpers.watcher_ready import EVENTS_ONLY, past_the_startup_sweep, until_an_event_does  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
FAILURES: list[str] = []
LAST_STDERR = [""]


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)
        if LAST_STDERR[0].strip():
            print("  watcher stderr:")
            for line in LAST_STDERR[0].strip().splitlines()[-20:]:
                print("    " + line)


def start_watcher(ws, errf, instance=None, inbox=None):
    # `instance` and `inbox` are set together: a worker's own inbox is
    # <ws>/deliveries/<id>, never the bare <ws>/tasks.
    inbox = inbox or (ws / "tasks")
    env = dict(os.environ)
    env["SUTANDO_WORKSPACE_DIR"] = str(ws)
    env["SUTANDO_RESULTS_DIR"] = str(ws / "results")
    env.update(EVENTS_ONLY)
    if instance:
        env["SUTANDO_INSTANCE_ID"] = instance
    else:
        env.pop("SUTANDO_INSTANCE_ID", None)
    env.pop("SUTANDO_TASK_EVENT_HANDLER", None)  # no operator pin -- config file only
    return popen_bound(
        ["bash", "src/watch-tasks-stream.sh", str(inbox), "--role", "standby", "--inbox", str(inbox)], cwd=str(REPO),
        env=env, stdout=subprocess.PIPE, stderr=errf,
        text=True)


def write_task(inbox, name, body="probe"):
    # Rename into place, as every bridge does: an in-place write raises a
    # Created and an Updated event, and the watcher would announce both.
    final = inbox / name
    tmp = final.with_name(f".{name}.tmp")
    tmp.write_text(f"id: {name}\naccess_tier: owner\ntask: {body}\n")
    tmp.replace(final)


def read_available(p, out):
    # The descriptor itself: a text stream that finds no data half-way through a read can drop what it had.
    os.set_blocking(p.stdout.fileno(), False)
    try:
        while c := os.read(p.stdout.fileno(), 65536):
            out.append(c.decode(errors="replace"))
    except BlockingIOError:
        pass


def snapshot_stderr(errf_path):
    # A fresh open+read: errf's own fd is the child's stderr, so seeking on
    # it (rather than reading through the path) races the watcher's writes.
    return errf_path.read_text(errors="replace") if errf_path.exists() else ""


def announced(p, out, name):
    """Whether the watcher has announced a task to the live core whose name begins like this."""
    read_available(p, out)
    return f"TASK_FILE: {name}" in "".join(out)


def stop(p):
    try:
        os.killpg(os.getpgid(p.pid), 15)
    except Exception:
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        pass
    kill_group(p.pid)
    unbind(p.pid)


tmp = Path(tempfile.mkdtemp(prefix="teh-hotreload-"))
ws = tmp / "ws"
(ws / "tasks").mkdir(parents=True)
(ws / "results" / "archive").mkdir(parents=True)
(ws / "state").mkdir()
log = tmp / "handler.log"
handler = tmp / "handler.sh"
handler.write_text(
    '#!/bin/sh\n'
    'task=""; prev=""\n'
    'for a in "$@"; do\n'
    '  [ "$a" = "--probe" ] && { echo probe >> %s; exit 0; }\n'
    '  [ "$prev" = "--task-file" ] && task="$a"\n'
    '  prev="$a"\n'
    'done\n'
    'echo "handle $(basename "$task")" >> %s\nexit 0\n' % (log, log))
handler.chmod(0o755)

cfg = ws / "state" / "task-event-handler.json"

# (1) No config file yet: a task must reach the live core directly.
# stderr is kept: a FAIL with nothing to read cannot be diagnosed (#4568).
errf_path = tmp / "watcher-first.err"
errf = open(errf_path, "w")
p = start_watcher(ws, errf)
out: list[str] = []
try:
    past_the_startup_sweep(p)
    ok = until_an_event_does(p, lambda n: write_task(ws / "tasks", f"task-one-{n}.txt"),
                             lambda: announced(p, out, "task-one-"))
    LAST_STDERR[0] = snapshot_stderr(errf_path)
    check("(1) no config file: the task is emitted straight to the live core",
          ok and not log.exists(), f"out={out} log_exists={log.exists()}")

    # (2) Publish the handler WHILE this same watcher process is still running --
    # the exact atomic write pool_roster.publish_task_event_handler() performs.
    tmp_cfg = cfg.with_name(f".{cfg.name}.tmp")
    tmp_cfg.write_text(json.dumps({"handler": str(handler)}))
    tmp_cfg.replace(cfg)

    out2: list[str] = []
    ok2 = until_an_event_does(p, lambda n: write_task(ws / "tasks", f"task-two-{n}.txt"),
                              lambda: announced(p, out2, "task-two-") or (log.exists() and "handle task-two-" in log.read_text()))
    LAST_STDERR[0] = snapshot_stderr(errf_path)
    check("(2) config written mid-run: the VERY NEXT task is routed through it, no restart",
          ok2 and not announced(p, out2, "task-two-"),
          f"out2={out2} log={log.read_text() if log.exists() else None}")
finally:
    stop(p)
    errf.close()

# (3) cfg still names `handler` from step (2); log content before this
# section is the control -- must be byte-identical after, proving no call.
log_before = log.read_text() if log.exists() else ""
worker_inbox = ws / "deliveries" / "worker-1"
worker_inbox.mkdir(parents=True)
errf2_path = tmp / "watcher-second.err"
errf2 = open(errf2_path, "w")
p2 = start_watcher(ws, errf2, instance="worker-1", inbox=worker_inbox)
out3: list[str] = []
try:
    past_the_startup_sweep(p2)
    ok3 = until_an_event_does(p2, lambda n: write_task(worker_inbox, f"task-three-{n}.txt"),
                              lambda: announced(p2, out3, "task-three-"))
    log_after = log.read_text() if log.exists() else ""
    LAST_STDERR[0] = snapshot_stderr(errf2_path)
    check("(3) a worker never reads an already-present config file -- bypasses unconditionally",
          ok3 and log_after == log_before,
          f"out3={out3} log_before={log_before!r} log_after={log_after!r}")
finally:
    stop(p2)
    errf2.close()

print(f"watch-tasks-stream-config-hot-reload: {3 - len(FAILURES)}/3 passed")
for f in FAILURES:
    print(f"  FAILED: {f}")
sys.exit(1 if FAILURES else 0)
