#!/usr/bin/env python3
"""The Codex core launcher on Windows, against the real multiplexer and a stand-in `codex`.

Git Bash runs the launcher; the Windows multiplexer (`tmux` on PATH) holds the panes; the stand-in
draws Codex's idle composer and writes a rollout the way the CLI does. One launch is followed from
the core session through a task file to its result, then through a restart. Skipped anywhere else,
and where no multiplexer, Git Bash or node is installed.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REAL_REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
sys.path[:0] = [str(REAL_REPO / "src"), str(REAL_REPO / "tests")]
from host_bash import bash_exe  # noqa: E402
from _helpers.codex_rows import IMPORT  # noqa: E402

WINDOWS = sys.platform == "win32"
BASH = bash_exe() if WINDOWS else "bash"
TMUX = shutil.which("tmux") if WINDOWS else None
NODE = shutil.which("node") if WINDOWS else None
READY = WINDOWS and bool(TMUX) and bool(NODE) and os.path.isfile(BASH)

FAKE_CODEX = IMPORT + r'''
import ctypes, datetime, json, msvcrt, os, pathlib, re, sys, uuid

args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    sys.exit(0)
if args[:1] == ["--version"]:
    print("codex-cli 0.0.0-standin")
    sys.exit(0)
pathlib.Path(os.environ["FAKE_CODEX_ARGV"]).write_text(json.dumps(args), encoding="utf-8")

# Cursor movement below needs virtual-terminal output on this console.
kernel = ctypes.windll.kernel32
handle = kernel.GetStdHandle(-11)
mode = ctypes.c_ulong()
if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
    kernel.SetConsoleMode(handle, mode.value | 0x4)

now = datetime.datetime.now()
day = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / f"{now:%Y}" / f"{now:%m}" / f"{now:%d}"
day.mkdir(parents=True, exist_ok=True)
rollout = day / f"rollout-{now:%Y-%m-%dT%H-%M-%S}-{uuid.uuid4()}.jsonl"
opened = rollout.open("a", encoding="utf-8", newline="\n")  # kept open, as Codex does


def emit(kind, payload):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    opened.write(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n")
    opened.flush()


def turn(text):
    tid = str(uuid.uuid4())
    emit("event_msg", {"type": "task_started", "turn_id": tid})
    emit("turn_context", {"turn_id": tid})
    emit("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
    emit("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]})
    emit("event_msg", {"type": "task_complete", "turn_id": tid})


def draw(text):
    # Wrapped at words and indented as in the CLI, with the model row one empty row below the text.
    rows = codex_rows(text, os.get_terminal_size().columns) or [""]
    sys.stdout.write("\x1b[2J\x1b[H› " + "\r\n  ".join(rows) + "\r\n\r\n  gpt-5.5 high · 100% context left"
                     + f"\x1b[{len(rows)};{len(rows[-1]) + 3}H")
    sys.stdout.flush()


def read_line():
    text = ""
    draw(text)
    while True:
        key = msvcrt.getwch()
        if key in "\r\n":
            return text
        if key in "\x00\xe0":
            msvcrt.getwch()        # a key without a character comes as two
        elif key in "\x08\x7f":
            text = text[:-1]
        elif key == "\x15":
            text = ""
        elif key >= " ":
            text += key
        if not msvcrt.kbhit():
            draw(text)


emit("session_meta", {"id": str(uuid.uuid4()), "cwd": sys.argv[sys.argv.index("-C") + 1], "source": "cli"})
turn(args[-1])
while True:
    line = read_line()
    if not line:
        continue
    turn(line)
    found = re.search(r"write the result to (.+?task-[^\s]+?\.txt)\.", line)
    if found:
        pathlib.Path(found.group(1)).write_text("done by the stand-in\n", encoding="utf-8")
'''


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


@unittest.skipUnless(os.environ.get("PSMUX_REQUIRED") == "1", "only where the job installs it")
class EverythingIsThere(unittest.TestCase):
    def test_the_job_has_it(self):
        self.assertTrue(READY, (TMUX, NODE, BASH))


@unittest.skipUnless(READY, "needs Windows with Git Bash, a tmux-compatible multiplexer and node on PATH")
class CodexCoreOnWindows(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex core live "))
        self.root = self.tmp / "repo"
        for name in ("src", "scripts"):
            shutil.copytree(REAL_REPO / name, self.root / name,
                            ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        # Services the launcher starts beside the core; none belongs in a test.
        (self.root / "src/local_services.sh").write_text("ensure_agent_api() { :; }\n", newline="\n")
        (self.root / "src/core-input-watch.py").write_text("", newline="\n")
        (self.root / "src/core_heartbeat.py").write_text("", newline="\n")
        self.workspace = self.tmp / "workspace"
        for sub in ("state", "tasks", "results", "logs"):
            (self.workspace / sub).mkdir(parents=True)
        self.codex_home = self.tmp / "codex-home"
        (self.root / "sutando.config.json").write_text(json.dumps({
            "core": {"runtime": "codex"},
            "workspace": {"path": str(self.workspace)},
            "core_config_dirs": [
                {"id": "codex-test", "type": "codex", "env_name": "CODEX_HOME", "synced": False,
                 "value": str(self.codex_home)},
                {"id": "claude-test", "type": "claude", "env_name": "CLAUDE_CONFIG_DIR", "synced": False,
                 "value": str(self.tmp / "claude-home")},
            ],
        }), encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "fake_codex.py").write_text(FAKE_CODEX, encoding="utf-8", newline="\n")
        # A script, as `npm install -g` leaves one: the launcher must start it through env.
        (self.bin / "codex").write_text(
            '#!/bin/bash\nexec "$SUTANDO_PY" "$(cygpath -m "$(dirname "$0")")/fake_codex.py" "$@"\n', newline="\n")
        self.socket = (self.tmp / "t.sock").as_posix()
        self.session = f"cxlive-{os.getpid()}"
        self.argv_file = self.tmp / "codex-argv.json"
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("SUTANDO_", "CODEX_", "CLAUDE_", "TMUX"))}
        self.env = {
            **keep,
            "PATH": os.pathsep.join([str(self.bin), os.path.dirname(TMUX), os.path.dirname(NODE),
                                     os.path.dirname(sys.executable), keep.get("PATH", "")]),
            "SUTANDO_PY": sys.executable,
            "SUTANDO_BASH": BASH,
            # Nothing spawned from this core registers a pool remedy task.
            "SUTANDO_POOL_REMEDY_TIMER": "0",
            "SUTANDO_WORKSPACE_DIR": str(self.workspace),
            "SUTANDO_TMUX_SOCKET": self.socket,
            "SUTANDO_TMUX_SESSION": self.session,
            "SUTANDO_CODEX_WAIT_TIMEOUT": "2",
            "SUTANDO_NOTIFIER_GRACE_PERIOD": "2",
            "SUTANDO_NOTIFIER_ROLE_POLL": "1",
            "SUTANDO_RESTART_GRACE_S": "5",
            "FAKE_CODEX_ARGV": str(self.argv_file),
            "PYTHONUTF8": "1",
            "PSMUX_NO_WARM": "1",
        }
        self.pids = {}

    def tearDown(self):
        for name in (self.session, f"{self.session}-watcher", f"{self.session}-observer"):
            self.tmux("kill-session", "-t", f"={name}")
        # Only what this test's own panes ran.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(self.alive(pid) == start for pid, start in self.pids.items()):
            time.sleep(0.5)
        for pid, start in self.pids.items():
            if self.alive(pid) == start:
                run(["taskkill", "/PID", str(pid), "/T", "/F"])
        for _ in range(20):
            shutil.rmtree(self.tmp, ignore_errors=True)
            if not self.tmp.exists():
                break
            time.sleep(0.5)

    def tmux(self, *args):
        return run([TMUX, "-S", self.socket, *args], env=self.env)

    def launch(self, *args):
        return run([BASH, (self.root / "src/agent/codex/cli/start-cli.sh").as_posix(), *args],
                   env=self.env, cwd=self.root, stdin=subprocess.DEVNULL, timeout=180)

    @staticmethod
    def alive(pid):
        from tmux_pane_keys import _windows_started
        return _windows_started(pid)   # its start time; nothing once it ended

    def core_pane(self):
        out = self.tmux("list-panes", "-s", "-t", f"={self.session}", "-F", "#{pane_pid} #{pane_start_command}").stdout
        pid, _, command = out.strip().partition(" ")
        if pid.isdigit():
            self.pids[int(pid)] = self.alive(int(pid))
        return (int(pid) if pid.isdigit() else 0), command

    def wait_for(self, what, check, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.5)
        self.fail(f"{what} did not happen within {seconds}s\n{self.diagnostics()}")

    def diagnostics(self):
        parts = []
        for name in (self.session, f"{self.session}-watcher", f"{self.session}-observer"):
            parts.append(f"--- pane {name}\n" + self.tmux("capture-pane", "-p", "-t", f"={name}").stdout[-1500:])
        for path in sorted((self.workspace / "logs").glob("*")) + sorted((self.workspace / "state").glob("*.json")):
            try:
                parts.append(f"--- {path.name}\n" + path.read_text(encoding="utf-8", errors="replace")[-1500:])
            except OSError:
                pass
        return "\n".join(parts)

    def test_launch_delivers_a_task_and_a_restart_replaces_the_core(self):
        started = self.launch()
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertIn("with Codex", started.stdout)
        self.assertNotIn("fswatch not found", started.stderr)

        pid, command = self.core_pane()
        self.assertTrue(pid and self.alive(pid), command)
        # The script went through env, by native paths; the launcher finds it again as `codex`.
        self.assertIn("env.exe", command)
        self.assertRegex(command, r"[A-Za-z]:/[^\"]*bin/codex\b")
        argv = json.loads(self.wait_for("the stand-in codex start", lambda: self.argv_file.exists() and
                                        self.argv_file.read_text(encoding="utf-8"), 30))
        self.assertEqual(argv[-1], "Reply exactly READY. Do not use tools.")
        self.assertRegex(argv[argv.index("-C") + 1], r"^[A-Za-z]:[\\/]")
        self.assertRegex(argv[argv.index("--add-dir") + 1], r"^[A-Za-z]:[\\/]")
        self.assertEqual(self.launch().stdout.strip().splitlines()[-1], f"{self.session} already running (codex).")
        self.assertEqual(self.tmux("has-session", "-t", f"={self.session}-watcher").returncode, 0)
        self.assertEqual(self.tmux("has-session", "-t", f"={self.session}-observer").returncode, 0)

        # The observer found the core's rollout without lsof and binds it to this core process.
        incarnation = run([sys.executable, str(self.root / "src/process_incarnation.py"), str(pid)]).stdout.strip()
        self.assertTrue(incarnation.startswith(f"{pid}:"), incarnation)

        def observed():
            path = self.workspace / "state"
            for record in path.rglob("*.json"):
                try:
                    data = json.loads(record.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("observer") == "codex-observer":
                    return data
            return None
        record = self.wait_for("the observer's first record", observed, 60)
        self.assertEqual(record.get("core_incarnation"), incarnation, record)
        self.wait_for("an idle, healthy observation",
                      lambda: (observed() or {}).get("phase") == "idle" and observed().get("condition") == "healthy", 30)

        task = "task-1700000000000.txt"
        (self.workspace / "tasks" / task).write_text("say hello\n", encoding="utf-8", newline="\n")
        result = self.workspace / "results" / task
        self.wait_for("the task's result", result.exists, 150)
        self.assertEqual(result.read_text(encoding="utf-8"), "done by the stand-in\n")

        old = (pid, self.pids[pid])
        restarted = self.launch("--restart")
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        new_pid, _ = self.core_pane()
        # By number and start time: Windows soon gives the number of a process that ended to another one.
        self.assertTrue(new_pid and (new_pid, self.pids[new_pid]) != old, (old, new_pid))
        self.assertNotEqual((pid, self.alive(pid)), old, "the old core outlived the restart")
        self.assertTrue(self.alive(new_pid))


if __name__ == "__main__":
    unittest.main()
