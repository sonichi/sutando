#!/usr/bin/env python3
"""The Claude core launcher on Windows, against the real multiplexer and a stand-in `claude.exe`.

Git Bash runs the launcher; the Windows multiplexer (`tmux` on PATH) holds the panes; the stand-in
draws Claude Code's empty composer. One launch is followed from the core session through a task file
to its result, then through a restart and the return of a core that ended by itself. Skipped anywhere
else, and where no multiplexer, Git Bash, node or C# compiler is there.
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
sys.path.insert(0, str(REAL_REPO / "src"))
from host_bash import bash_exe  # noqa: E402

WINDOWS = sys.platform == "win32"
BASH = bash_exe() if WINDOWS else "bash"
TMUX = shutil.which("tmux") if WINDOWS else None
NODE = shutil.which("node") if WINDOWS else None
CSC = os.path.join(os.environ.get("SystemRoot", ""), "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe")
READY = WINDOWS and bool(TMUX) and bool(NODE) and os.path.isfile(BASH) and os.path.isfile(CSC)

LOCAL_PROXY, OWNERS = "http://localhost:7846", "https://models.example.com/v1"

# The CLI is a native program there: this one hands its own command line to the script below.
SHIM = r'''
using System; using System.Diagnostics;
class Shim { static int Main() {
  string all = Environment.CommandLine; int i = 0; bool quoted = false;
  for (; i < all.Length && (quoted || all[i] != ' '); i++) if (all[i] == '"') quoted = !quoted;
  var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("FAKE_PYTHON"),
    "\"" + Environment.GetEnvironmentVariable("FAKE_CLAUDE") + "\"" + all.Substring(i));
  start.UseShellExecute = false;
  using (var p = Process.Start(start)) { p.WaitForExit(); return p.ExitCode; }
} }
'''

FAKE_CLAUDE = r'''
import ctypes, json, msvcrt, os, pathlib, re, sys, textwrap

args = sys.argv[1:]
if "--version" in args:
    print("2.1.0 (Claude Code)")
    sys.exit(0)
if "--name" not in args:
    sys.exit(0)
pathlib.Path(os.environ["FAKE_CLAUDE_ARGV"] + ".home").write_text(os.environ.get("CLAUDE_CONFIG_DIR", ""), encoding="utf-8")
pathlib.Path(os.environ["FAKE_CLAUDE_ARGV"] + ".url").write_text(os.environ.get("ANTHROPIC_BASE_URL", ""), encoding="utf-8")
pathlib.Path(os.environ["FAKE_CLAUDE_ARGV"]).write_text(json.dumps(args), encoding="utf-8")

# Cursor movement below needs virtual-terminal output on this console.
kernel = ctypes.windll.kernel32
handle = kernel.GetStdHandle(-11)
mode = ctypes.c_ulong()
if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
    kernel.SetConsoleMode(handle, mode.value | 0x4)


def draw(text):
    # The boxed composer, wrapped at words and indented as in the CLI, with the mode row under it.
    width = os.get_terminal_size().columns
    rows, rule = textwrap.wrap(text, width - 4, break_on_hyphens=False) or [""], "\u2500" * width
    sys.stdout.write("\x1b[2J\x1b[H" + rule + "\x1b[2;1H\u276f " + "\r\n  ".join(rows) + "\r\n" + rule
                     + f"\x1b[{len(rows) + 3};1H  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)"
                     + f"\x1b[{len(rows) + 1};{len(rows[-1]) + 3}H")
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


while True:
    line = read_line()
    if line.strip() == "quit":
        break
    found = re.search(r"write the result to (.+?[\\/]results[\\/]task-\S+?\.txt)", line)
    if not found:
        name = re.search(r"(task-\d+)\.txt", line)
        path = pathlib.Path(os.environ["FAKE_RESULTS"]) / f"{name.group(1)}.txt" if name else None
    else:
        path = pathlib.Path(found.group(1))
    if path:
        with open(os.environ["FAKE_CLAUDE_ARGV"] + ".tasks", "a", encoding="utf-8") as seen:
            seen.write(path.name + "\n")
        path.write_text("done by the stand-in\n", encoding="utf-8")
'''


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


@unittest.skipUnless(os.environ.get("PSMUX_REQUIRED") == "1", "only where the job installs it")
class EverythingIsThere(unittest.TestCase):
    def test_the_job_has_it(self):
        self.assertTrue(READY, (TMUX, NODE, BASH, CSC))


@unittest.skipUnless(READY, "needs Windows with Git Bash, a tmux-compatible multiplexer, node and a C# compiler")
class ClaudeCoreOnWindows(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claude core live "))
        self.root = self.tmp / "repo"
        for name in ("src", "scripts", "hooks"):
            shutil.copytree(REAL_REPO / name, self.root / name,
                            ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        # Services the launcher starts beside the core; none belongs in a test.
        (self.root / "src/local_services.sh").write_text("ensure_agent_api() { :; }\n", newline="\n")
        # The monitor doesn't start; the notifier still loads its screen rules from this file.
        watch = self.root / "src/core-input-watch.py"
        watch.rename(watch.with_name("core_input_watch_rules.py"))
        watch.write_text('import sys\nif __name__ == "__main__":\n    sys.exit(0)\n'
                         'from pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n'
                         'import core_input_watch_rules\nglobals().update(vars(core_input_watch_rules))\n', newline="\n")
        (self.root / "src/core_heartbeat.py").write_text("", newline="\n")
        self.workspace = self.tmp / "workspace"
        for sub in ("state", "tasks", "results", "logs"):
            (self.workspace / sub).mkdir(parents=True)
        self.home = self.tmp / "claude-home"
        self.home.mkdir()
        # Without a recorded sign-in the notifier types nothing.
        (self.home / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"accountUuid": "one", "emailAddress": "one@example.com"}}), encoding="utf-8")
        (self.root / "sutando.config.json").write_text(json.dumps({
            "core": {"runtime": "claude"},
            "workspace": {"path": str(self.workspace)},
            "core_config_dirs": [
                {"id": "codex-test", "type": "codex", "env_name": "CODEX_HOME", "synced": False,
                 "value": str(self.tmp / "codex-home")},
                {"id": "claude-test", "type": "claude", "env_name": "CLAUDE_CONFIG_DIR", "synced": False,
                 "value": str(self.home)},
            ],
        }), encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8", newline="\n")
        (self.tmp / "shim.cs").write_text(SHIM, encoding="utf-8")
        built = run([CSC, "/nologo", f"/out:{self.bin / 'claude.exe'}", str(self.tmp / "shim.cs")])
        self.assertEqual(built.returncode, 0, built.stdout)
        self.socket = (self.tmp / "t.sock").as_posix()
        self.session = f"cclive-{os.getpid()}"
        self.argv_file = self.tmp / "claude-argv.json"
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
            "SUTANDO_TASK_WATCH_MOD_CORE": "0",
            "SUTANDO_NO_HELD_INBOX": "1",
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "SUTANDO_NOTIFIER_GRACE_PERIOD": "2",
            "SUTANDO_NOTIFIER_ROLE_POLL": "1",
            "SUTANDO_RESTART_GRACE_S": "5",
            "FAKE_CLAUDE_ARGV": str(self.argv_file),
            "FAKE_CLAUDE": str(self.bin / "fake_claude.py"),
            "FAKE_PYTHON": sys.executable,
            "FAKE_RESULTS": str(self.workspace / "results"),
            "PYTHONUTF8": "1",
            "PSMUX_NO_WARM": "1",
            # Claude goes direct, as by default, and this launcher was started with the local proxy's address.
            "QUOTA_STATUSLINE_ENABLED": "true",
            "ANTHROPIC_BASE_URL": LOCAL_PROXY,
        }
        (self.tmp / "home").mkdir()
        self.pids, self.newer = {}, []

    def tearDown(self):
        for name in (self.session, f"{self.session}-watcher", *self.newer):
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
        return run([BASH, (self.root / "src/agent/claude/cli/start-cli.sh").as_posix(), *args],
                   env=self.env, cwd=self.root, stdin=subprocess.DEVNULL, timeout=180)

    @staticmethod
    def alive(pid):
        from tmux_pane_keys import _windows_started
        return _windows_started(pid)   # its start time; nothing once it ended

    def core_panes(self):
        rows = self.tmux("list-panes", "-s", "-t", f"={self.session}", "-F",
                         "#{pane_pid} #{window_index} #{pane_dead} #{pane_start_command}").stdout
        panes = []
        for row in rows.splitlines():
            pid, index, dead, command = (row.strip().split(" ", 3) + [""])[:4]
            if dead == "0" and ("claude.exe" in command or "/bin/claude" in command):
                self.pids[int(pid)] = self.alive(int(pid))
                panes.append((int(pid), index, command))
        return panes

    def started_with(self):
        argv = json.loads(self.wait_for("the stand-in's start", lambda: self.argv_file.exists() and
                                        self.argv_file.read_text(encoding="utf-8"), 30))
        self.argv_file.unlink()
        return argv

    def api_address(self):
        """ANTHROPIC_BASE_URL as the core started last has it; read it after `started_with`."""
        return Path(f"{self.argv_file}.url").read_text(encoding="utf-8")

    def end_core_with_server_address(self, pid, address):
        """The core ends; the next one gets this address from its session's environment. A newer session
        stands beside it: unnamed, the multiplexer would answer for that one."""
        self.env.pop("ANTHROPIC_BASE_URL", None)
        self.newer.append(f"{self.session}-newer{len(self.newer)}")
        self.tmux("new-session", "-d", "-s", self.newer[-1], "--", sys.executable, "-c", "import time; time.sleep(300)")
        self.assertEqual(self.tmux("has-session", "-t", f"={self.newer[-1]}").returncode, 0)
        here = ("-g", "-t", f"={self.session}")
        self.tmux("set-environment", *here, "ANTHROPIC_BASE_URL", address)
        self.assertIn(address, self.tmux("show-environment", *here, "ANTHROPIC_BASE_URL").stdout)
        self.assertNotIn(address, self.tmux("show-environment", "-g", "ANTHROPIC_BASE_URL").stdout)
        start = self.pids[pid]  # Windows soon gives the number of a process that ended to another one
        run(["taskkill", "/PID", str(pid), "/T", "/F"])
        self.wait_for("the core's end", lambda: self.alive(pid) != start, 20)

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
        for name in (self.session, f"{self.session}-watcher"):
            parts.append(f"--- pane {name}\n" + self.tmux("capture-pane", "-p", "-t", f"={name}").stdout[-1500:])
        for path in sorted((self.workspace / "logs").glob("*")) + sorted((self.workspace / "state").glob("*.json")):
            try:
                parts.append(f"--- {path.name}\n" + path.read_text(encoding="utf-8", errors="replace")[-1500:])
            except OSError:
                pass
        return "\n".join(parts)

    def assert_pane_goes_with_its_core(self):
        windows = self.tmux("list-windows", "-t", f"={self.session}", "-F", "#{window_index}").stdout.split()
        self.assertTrue(windows)
        for window in windows:
            shown = self.tmux("show-options", "-w", "-t", f"={self.session}:{window}").stdout
            self.assertNotIn("remain-on-exit on", shown, "a core that exits later leaves a dead pane")

    def test_launch_task_restart_and_heal(self):
        started = self.launch()
        said = started.stdout + started.stderr
        self.assertEqual(started.returncode, 0, said + self.diagnostics())
        [(pid, _, command)] = self.core_panes()
        self.assertTrue(self.alive(pid), command)
        argv = self.started_with()
        self.assertEqual(argv[argv.index("--name") + 1], self.session)
        self.assertEqual(argv[-2:], ["--", "/startup"], argv)
        home = Path(f"{self.argv_file}.home").read_text(encoding="utf-8")
        self.assertTrue(home and os.path.samefile(home, self.home), home)
        self.assertEqual(self.api_address(), "")
        self.assert_pane_goes_with_its_core()
        self.assertRegex(argv[argv.index("--add-dir") + 1], r"^[A-Za-z]:[\\/]")
        settings = Path(argv[argv.index("--settings") + 1])
        self.assertIn("hooks", json.loads(settings.read_text(encoding="utf-8")), said)

        # A second start keeps the one that runs.
        again = self.launch()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual([p[0] for p in self.core_panes()], [pid])
        self.assertEqual(self.tmux("has-session", "-t", f"={self.session}-watcher").returncode, 0, said)

        task = "task-1700000000000.txt"
        (self.workspace / "tasks" / task).write_text("say hello\n", encoding="utf-8", newline="\n")
        result = self.workspace / "results" / task
        self.wait_for("the task's result", result.exists, 150)
        self.assertEqual(result.read_text(encoding="utf-8"), "done by the stand-in\n")
        time.sleep(5)       # a second delivery would show up here
        self.assertEqual(Path(f"{self.argv_file}.tasks").read_text(encoding="utf-8").split(), [result.name])

        old = (pid, self.pids[pid])
        restarted = self.launch("--restart")
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr + self.diagnostics())
        [(new_pid, _, _)] = self.core_panes()
        # By number and start time: Windows soon gives the number of a process that ended to another one.
        self.assertNotEqual((new_pid, self.pids[new_pid]), old)
        self.assertNotEqual((pid, self.alive(pid)), old, "the old core outlived the restart")
        self.assertEqual(self.started_with()[-1], "/startup")
        self.assertEqual(self.api_address(), "")

        # A core that ended beside a living window comes back in a window of its own.
        self.tmux("new-window", "-d", "-t", f"={self.session}", "--", sys.executable, "-c", "import time; time.sleep(300)")
        self.end_core_with_server_address(new_pid, LOCAL_PROXY)
        # npm installs `claude` as a script that starts the native program.
        native = self.bin / "native-cli.exe"
        (self.bin / "claude.exe").rename(native)
        (self.bin / "claude").write_text(f'#!/bin/sh\nexec "{native.as_posix()}" "$@"\n', newline="\n")
        healed = self.launch()
        self.assertEqual(healed.returncode, 0, healed.stdout + healed.stderr + self.diagnostics())
        self.assertIn("Healed core window", healed.stdout, healed.stderr)
        self.assert_pane_goes_with_its_core()
        [(last_pid, _, _)] = self.core_panes()
        self.assertTrue(self.alive(last_pid))
        self.assertEqual(self.started_with()[-1], "/startup")
        self.assertIn("time.sleep(300)", self.tmux("list-panes", "-s", "-t", f"={self.session}", "-F",
                                                   "#{pane_start_command}").stdout)
        self.assertEqual(self.api_address(), "")

        # An address the owner set stays. This also shows that a core does get the server's environment.
        self.end_core_with_server_address(last_pid, OWNERS)
        healed = self.launch()
        self.assertEqual(healed.returncode, 0, healed.stdout + healed.stderr + self.diagnostics())
        self.assertEqual(self.started_with()[-1], "/startup")
        self.assertEqual(self.api_address(), OWNERS)


if __name__ == "__main__":
    unittest.main()
