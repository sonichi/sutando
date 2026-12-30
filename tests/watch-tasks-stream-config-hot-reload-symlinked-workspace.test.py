#!/usr/bin/env python3
"""A held task recovers on the config file's own event even when the workspace
is named through a symlink.

fswatch reports PHYSICAL paths. When SUTANDO_WORKSPACE_DIR carries a symlinked
spelling, the config path derived from it must still match the event the
watcher receives for the config file; otherwise the reload-and-redispatch that
event carries never runs, and a task held on a broken config waits for some
later task's event instead. Against a live watcher process and REAL fswatch,
with no poll timer to fall back on:

1. The config exists but is unreadable at start: a task is held (no handler
   call, no TASK_FILE line).
2. A readable config is published (tmp-then-rename, the exact write
   pool_roster.publish_task_event_handler() performs) and NOTHING else
   happens: the held task is dispatched through the handler on that event,
   within a window shorter than any poll interval.

Run: python3 tests/watch-tasks-stream-config-hot-reload-symlinked-workspace.test.py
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


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def read_available(p, out):
    # The descriptor itself: a text stream that finds no data half-way through a read can drop what it had.
    os.set_blocking(p.stdout.fileno(), False)
    try:
        while c := os.read(p.stdout.fileno(), 65536):
            out.append(c.decode(errors="replace"))
    except BlockingIOError:
        pass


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


def start_watcher(ws_spelling, errf):
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("SUTANDO_"):
            env.pop(k)
    # The symlinked spelling, verbatim: this is what the launcher hands a core.
    env["SUTANDO_WORKSPACE_DIR"] = str(ws_spelling)
    env["SUTANDO_RESULTS_DIR"] = str(ws_spelling / "results")
    # Neither the held-set retry nor the inbox re-check may be what makes (2) pass.
    env.update(EVENTS_ONLY)
    return popen_bound(
        ["bash", "src/watch-tasks-stream.sh", str(ws_spelling / "tasks"),
         "--role", "standby", "--inbox", str(ws_spelling / "tasks")],
        cwd=str(REPO), env=env, stdout=subprocess.PIPE, stderr=errf,
        text=True)


def write_task(ws, name, body="probe"):
    final = ws / "tasks" / name
    tmp = final.with_name(f".{name}.tmp")
    tmp.write_text(f"id: {name}\naccess_tier: owner\ntask: {body}\n")
    tmp.replace(final)


def publish(cfg, handler):
    tmp_cfg = cfg.with_name(f".{cfg.name}.tmp")
    tmp_cfg.write_text(json.dumps({"handler": str(handler)}))
    tmp_cfg.replace(cfg)


tmp = Path(tempfile.mkdtemp(prefix="teh-hotreload-symlink-")).resolve()
real_ws = tmp / "real" / "ws"
(real_ws / "tasks").mkdir(parents=True)
(real_ws / "results" / "archive").mkdir(parents=True)
(real_ws / "state").mkdir()
(tmp / "link").symlink_to(tmp / "real")
ws = tmp / "link" / "ws"  # every path below is spelled through the symlink
assert os.path.realpath(ws) == str(real_ws)

log = tmp / "handler.log"
handler = tmp / "handler.sh"
handler.write_text(
    '#!/bin/sh\n'
    'for a in "$@"; do [ "$a" = "--probe" ] && { echo probe >> %s; exit 0; }; done\n'
    'echo handle >> %s\nexit 0\n' % (log, log))
handler.chmod(0o755)
cfg = ws / "state" / "task-event-handler.json"
publish(cfg, handler)
os.chmod(cfg, 0)  # present but unreadable: the watcher holds tasks on it

errf_path = tmp / "watcher.err"
errf = open(errf_path, "w")
p = start_watcher(ws, errf)
out: list[str] = []
try:
    # A held task is named on stderr alone.
    past_the_startup_sweep(p)
    held = until_an_event_does(p, lambda n: write_task(ws, f"task-one-{n}.txt"),
                               lambda: "holding task-one-" in errf_path.read_text(errors="replace"))
    time.sleep(1.0)
    read_available(p, out)
    check("(1) unreadable config: the task is held (no handler call, no TASK_FILE line)",
          held and not log.exists() and not any("TASK_FILE" in s for s in out),
          f"out={out} log={log.read_text() if log.exists() else None}")

    os.chmod(cfg, 0o644)
    out2: list[str] = []
    # The config's own event, and nothing else: no task is written any more.
    ok2 = until_an_event_does(p, lambda n: publish(cfg, handler),
                              lambda: (read_available(p, out2), log.exists() and "handle" in log.read_text())[1])
    check("(2) readable config published: the held task is dispatched through it on that event alone",
          ok2 and log.exists() and "handle" in log.read_text() and not any("TASK_FILE" in s for s in out2),
          f"out2={out2} log={log.read_text() if log.exists() else None}")
finally:
    try:
        os.chmod(cfg, 0o644)
    except OSError:
        pass
    stop(p)
    errf.close()

if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
    sys.exit(1)
print("\nall checks passed")
