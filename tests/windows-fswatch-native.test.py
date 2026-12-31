#!/usr/bin/env python3
"""The Windows `fswatch` in src/agent/host-posix-tools.sh: one native watcher process
(src/agent/windows_fswatch.py, ReadDirectoryChangesW) behind the same lines the polling loop prints, and the polling
loop still there when the native one cannot start. Git Bash on Windows only; skipped elsewhere."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
WINDOWS = sys.platform == "win32"
BASH = ""
if WINDOWS:
    from host_bash import bash_exe  # noqa: E402
    BASH = bash_exe()
READY = WINDOWS and os.path.isfile(BASH)

# Starts the shim on "$2" with its lines going to "$3", then waits to be told to stop (a line
# on stdin), so the test owns every write into the directory.
DRIVER = r'''
. "$1/src/agent/host-proc.sh"
. "$1/src/agent/host-posix-tools.sh"
[ "$(type -t fswatch)" = function ] || { echo "fswatch on PATH: the shim is not in use" >&2; exit 77; }
fswatch -l 0.2 --event Created --event Renamed --event Updated "$2" > "$3" 2> "$3.err" &
fp=$!
echo "started $fp $(cat /proc/$$/winpid)"
read -r _
kill -TERM "$fp" 2>/dev/null
wait "$fp" 2>/dev/null
echo "stopped $?"
'''


def helpers_for(marker: str) -> list:
    """Windows pids of native watcher processes whose command line names `marker`."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "Get-CimInstance Win32_Process | "
         "Where-Object { $_.CommandLine -like '*windows_fswatch.py*' -and $_.CommandLine -like '*" + marker + "*' -and $_.ProcessId -ne $PID } | "
         "ForEach-Object { $_.ProcessId }"],
        capture_output=True, text=True, timeout=60).stdout
    return [ln.strip() for ln in out.splitlines() if ln.strip().isdigit()]


@unittest.skipUnless(READY, "Git Bash on Windows only")
class WindowsFswatch(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="fsw test ")   # a space, as real profiles have
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.dir = self.root / "in box"
        (self.dir / "sub").mkdir(parents=True)
        (self.dir / "before.txt").write_text("already here\n")
        self.out = self.root / "lines.txt"
        self.driver = self.root / "driver.sh"
        self.driver.write_text(DRIVER, encoding="utf-8", newline="\n")
        self.proc = None

    def start(self, **env_extra):
        # The watcher runs under the interpreter the launcher resolves; here, this one.
        env = dict(os.environ, SUTANDO_PY=sys.executable, **env_extra)
        env.pop("SUTANDO_PY_BIN", None)
        self.proc = subprocess.Popen(
            [BASH, self.driver.as_posix(), REPO.as_posix(), self.dir.as_posix(), self.out.as_posix()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self.addCleanup(self.stop)
        first = self.proc.stdout.readline()
        if self.proc.poll() == 77:
            self.skipTest("an fswatch binary is on PATH")
        self.assertTrue(first.startswith("started "), first + self.proc.stderr.read() if self.proc.poll() else first)
        # The script's own Windows pid: Popen's is Git's bash.exe launcher, a different process.
        self.script_winpid = first.split()[2]
        # Up when a probe comes back, the way the task watcher itself decides it.
        deadline = time.monotonic() + 60
        n = 0
        while time.monotonic() < deadline:
            (self.dir / f".ready-{n}").write_text("")
            n += 1
            time.sleep(0.3)
            if any("/.ready-" in ln for ln in self.lines()):
                return
        self.fail("no probe came back within 60s: " + self.err())

    def stop(self) -> str:
        if self.proc is None or self.proc.poll() is not None:
            return ""
        try:
            out, _ = self.proc.communicate("stop\n", timeout=30)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
            out = ""
        return out

    def lines(self) -> list:
        try:
            return self.out.read_bytes().decode("utf-8").split("\n")[:-1]
        except OSError:
            return []

    def err(self) -> str:
        try:
            return Path(str(self.out) + ".err").read_text(errors="replace")
        except OSError:
            return ""

    def names(self) -> list:
        return [ln.rsplit("/", 1)[-1] for ln in self.lines() if "/.ready-" not in ln]

    def wait_for(self, name: str, seconds: float = 20) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if name in self.names():
                return
            time.sleep(0.05)
        self.fail(f"{name!r} was never reported; lines={self.lines()} err={self.err()}")

    def exercise(self):
        """What both implementations owe the task watcher."""
        (self.dir / "task-one.txt").write_text("id: one\n")
        self.wait_for("task-one.txt")
        tmp = self.dir / ".task-two.tmp"
        tmp.write_text("id: two\n")
        os.replace(tmp, self.dir / "task two.txt")                 # written elsewhere, renamed into place
        self.wait_for("task two.txt")
        seen = self.names().count("task-one.txt")
        time.sleep(1.1)                                            # a later mtime even at 1s resolution
        with open(self.dir / "task-one.txt", "a") as fh:
            fh.write("more\n")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.names().count("task-one.txt") <= seen:
            time.sleep(0.05)
        self.assertGreater(self.names().count("task-one.txt"), seen, "a rewritten entry is reported again")
        (self.dir / "sub" / "inner.txt").write_text("x")
        time.sleep(1.5)
        raw = self.out.read_bytes()
        self.assertNotIn(b"\r", raw)                               # LF only: a CR would ride into a path
        self.assertNotIn("inner.txt", self.names())                # direct children only
        self.assertNotIn("before.txt", self.names())

        # The physical MSYS spelling of the directory, as the watcher compares it.
        phys = subprocess.run([BASH, "-c", 'cd "$1" && pwd -P', "x", self.dir.as_posix()],
                              capture_output=True, text=True).stdout.strip()
        self.assertIn(f"{phys}/task two.txt", self.lines())

    def test_native_watcher_reports_entries_and_ends_with_its_reader(self):
        self.start()
        marker = self.root.name
        self.assertEqual(len(helpers_for(marker)), 1, "one native watcher process serves the directory: " + self.err())
        self.exercise()
        self.assertEqual(self.err().strip(), "")
        self.assertIn("stopped", self.stop())
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and helpers_for(marker):
            time.sleep(0.5)
        self.assertEqual(helpers_for(marker), [], "the native watcher outlived the shell that read it")

    def test_native_watcher_is_never_an_orphan_when_its_script_is_killed_outright(self):
        """The script that started the watcher is ended with no chance to clean up (an app stop,
        a crash). Nothing is written and no pipe closes, so only the watched pid can tell it."""
        self.start()
        marker = self.root.name
        self.assertEqual(len(helpers_for(marker)), 1, self.err())
        subprocess.run(["taskkill", "/PID", self.script_winpid, "/F"], capture_output=True)   # the script alone
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and helpers_for(marker):
            time.sleep(0.5)
        self.assertEqual(helpers_for(marker), [], "the native watcher survived the script that started it")

    def test_polling_serves_the_same_lines_when_the_native_watcher_is_switched_off(self):
        self.start(SUTANDO_FSWATCH_NATIVE="0")
        self.assertEqual(helpers_for(self.root.name), [])
        self.exercise()

    def test_polling_takes_over_when_the_native_watcher_cannot_start(self):
        # A native watcher that gives up before it watches anything (exit 3) stands in for one
        # that is blocked or broken: the shim must carry on by polling, not go quiet.
        broken = self.root / "broken_fswatch.py"
        broken.write_text("import sys\nsys.exit(3)\n", encoding="ascii")
        posix = subprocess.run([BASH, "-c", 'cygpath -u "$1"', "x", str(broken)], capture_output=True, text=True).stdout.strip()
        driver = self.driver.read_text(encoding="utf-8")
        self.driver.write_text(driver.replace('[ "$(type -t fswatch)"', f'_SUTANDO_FSWATCH_PY="{posix}"\n[ "$(type -t fswatch)"'),
                               encoding="utf-8", newline="\n")
        self.start()
        self.exercise()


if __name__ == "__main__":
    unittest.main(verbosity=2)
