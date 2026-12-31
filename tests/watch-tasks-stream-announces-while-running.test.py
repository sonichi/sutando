#!/usr/bin/env python3
"""A running session watcher announces each task that arrives, with the host's own bash, pipe and fswatch.

The other suites feed a stand-in fswatch or an unpacked function; a pipe the shell can't open only shows here.
Run: python3 tests/watch-tasks-stream-announces-while-running.test.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
WINDOWS = sys.platform == "win32"
if WINDOWS:
    from host_bash import bash_exe  # noqa: E402
BASH = os.environ.get("SUTANDO_TEST_BASH") or (bash_exe() if WINDOWS else "bash")


@unittest.skipUnless(WINDOWS or shutil.which("fswatch"), "needs fswatch")
class RunningWatcher(unittest.TestCase):
    def test_three_tasks_written_after_it_is_ready_are_announced_in_order(self):
        with tempfile.TemporaryDirectory(prefix="watch run ", ignore_cleanup_errors=True) as td:
            inbox, state = Path(td, "tasks"), Path(td, "state")
            inbox.mkdir()
            state.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SUTANDO_", "CLAUDE_", "AGENT_ID"))}
            env.update(SUTANDO_WORKSPACE_DIR=Path(td).as_posix(), SUTANDO_TELEMETRY="0", SUTANDO_PY=sys.executable)
            own = {} if WINDOWS else {"start_new_session": True}  # its cleanup signals its whole group
            stop, handler = Path(td, "stop"), Path(td, "a handler.sh")
            handler.write_bytes(b'#!/bin/bash\necho "$*" >> "$0.asked"\nexit 3\n')  # 3: declined, so it is announced
            handler.chmod(0o755)
            Path(state, "task-event-handler.json").write_text(json.dumps({"handler": str(handler)}), encoding="utf-8")
            # Ended from inside its own shell tree: a signal from a Windows process can't reach it.
            # At most three minutes, so a killed test run leaves no watcher.
            script = ('n=0; "$BASH" "$1" "$2" --role session --inbox "$2" & w=$!\n'
                      'while [ ! -e "$3" ] && [ $((n += 1)) -lt 900 ] && kill -0 "$w" 2>/dev/null; do sleep 0.2; done\n'
                      'for _ in 1 2 3 4 5; do kill -TERM "$w" 2>/dev/null || break; sleep 1; done; wait "$w"')
            watcher = subprocess.Popen([BASH, "-c", script, "x", (REPO / "src/watch-tasks-stream.sh").as_posix(),
                                        inbox.as_posix(), stop.as_posix()], env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                       errors="replace", **own)
            out, err = [], []
            readers = [threading.Thread(target=lambda f=f, to=to: to.extend(iter(f.readline, "")), daemon=True)
                       for f, to in ((watcher.stdout, out), (watcher.stderr, err))]
            for reader in readers:
                reader.start()

            def until(done, seconds):
                end = time.monotonic() + seconds
                while not done() and watcher.poll() is None and time.monotonic() < end:
                    time.sleep(0.1)
                return done()

            try:
                self.assertTrue(until(lambda: any(state.rglob("*watch*pid*")), 60), "not ready: " + "".join(err))
                for n in (1, 2, 3):
                    name = f"task-170000000000{n}.txt"
                    part = Path(td, name)
                    part.write_text(f"id: {name[:-4]}\nsource: chat\naccess_tier: owner\ntask: say {n}\n", encoding="utf-8")
                    os.replace(part, inbox / name)
                    self.assertTrue(until(lambda: any(line.strip() == f"TASK_FILE: {name}" for line in out), 20),
                                    f"{name} not announced: " + "".join(out + err))
                    self.assertIn(name, Path(f"{handler}.asked").read_text(encoding="utf-8"))
            finally:
                stop.touch()
                try:
                    watcher.wait(timeout=30)
                except subprocess.TimeoutExpired:  # the whole tree: a watcher left behind keeps the pipes open
                    if WINDOWS:
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(watcher.pid)], capture_output=True)
                    else:
                        os.killpg(watcher.pid, signal.SIGKILL)
                    watcher.wait(timeout=10)
                for reader, pipe in zip(readers, (watcher.stdout, watcher.stderr)):
                    reader.join(5)
                    if not reader.is_alive():  # closing under a blocked reader would wait for it
                        pipe.close()


if __name__ == "__main__":
    unittest.main()
