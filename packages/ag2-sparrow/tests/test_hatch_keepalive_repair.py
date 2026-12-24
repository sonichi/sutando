#!/usr/bin/env python3
"""The Hatch keepalive's reinstall: `install --wheel W --wheel-sha256 S` records a pinned wheel and
schedules a script under the home directory. When the listener's command no longer runs, that
script reinstalls the wheel only while its sha256 is the recorded one, then runs keepawake. It does
nothing once the install is uninstalled or its config or token is gone, runs one at a time under
flock, and switches a rebuilt venv in by a step the next run can finish or undo. The script runs under a real sh
with a stub Python, pip, timeout and listener command."""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
import fcntl  # noqa: E402
import importlib.util  # noqa: E402

import tarfile  # noqa: E402
import zipfile  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow.adapters.hatch import cli as hatch_cli, keepalive  # noqa: E402

AGENT = "@agent-a:ag2.space"
CI = bool(os.environ.get("CI"))
WHEEL_BYTES = b"a released wheel"
PIN = hashlib.sha256(WHEEL_BYTES).hexdigest()

# A stub interpreter: `-m venv DIR` copies itself to DIR/bin/python, and a pip install writes
# the listener's command beside itself, after $PIP_SLEEP seconds.
FAKE_PYTHON = """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
here=$(dirname "$0")
case "$*" in
  "-m venv "*)
    mkdir -p "$3/bin"
    cp "$0" "$3/bin/python" ;;
  *"pip install"*)
    [ "${PIP_FAILS:-0}" = 1 ] && exit 1
    case "$0" in "${PIP_FAIL_UNDER:-none}"*) exit 1 ;; esac
    case "$0" in "${KILL_ON_PIP_UNDER:-none}"*) kill -9 "$(cat "$SCRIPT_PID")"; exit 1 ;; esac
    sleep "${PIP_SLEEP:-0}"
    printf '#!/bin/sh\\ncase "$0" in "${FAIL_UNDER:-none}"*) exit 1;; esac\\n[ "$1" = --help ] && exit "${PIP_BAD:-0}"\\nsleep "${RUN_SLEEP:-0}"\\nprintf "%%s\\\\n" "$*" >>"$RAN"\\n' >"$here/ag2-sparrow-hatch"
    chmod 755 "$here/ag2-sparrow-hatch" ;;
esac
exit 0
"""
LISTENER = '#!/bin/sh\n[ "$1" = --help ] && sleep "${PROBE_SLEEP:-0}" && exit 0\nsleep "${RUN_SLEEP:-0}"\nprintf "%s\\n" "$*" >>"$RAN"\n'
# flock(1) for a host that has none: the same flock(2) on the caller's descriptor.
FLOCK = """#!%s
import fcntl, sys, time
args = sys.argv[1:]
fd = int(args[-1])
if "-u" in args:
    fcntl.flock(fd, fcntl.LOCK_UN)
    sys.exit(0)
wait = float(args[args.index("-w") + 1]) if "-w" in args else None
end = time.time() + (wait or 0)
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except OSError:
        if "-n" in args or (wait is not None and time.time() >= end):
            sys.exit(1)
        time.sleep(0.02)
""" % sys.executable
# timeout(1) for a host that has none: the command's exit code, or 124 once the seconds are up.
TIMEOUT = """#!%s
import subprocess, sys
args = sys.argv[1:]
grace = float(args[1]) if args[0] == "-k" else None
args = args[2:] if grace is not None else args
child = subprocess.Popen(args[1:])
try:
    sys.exit(child.wait(timeout=float(args[0])))
except subprocess.TimeoutExpired:
    child.terminate()
    try:
        child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        child.kill()
    sys.exit(124)
""" % sys.executable
# `mv` that on its n-th call kills the script calling it, fails, empties or garbles what it moves.
KILLING_MV = """#!/bin/sh
n=$(($(cat "$MV_COUNT" 2>/dev/null || echo 0) + 1))
echo "$n" >"$MV_COUNT"
if [ "$n" = "${KILL_AT_MV:-0}" ]; then
  kill -9 "$PPID"
  exit 1
fi
[ "$n" = "${FAIL_AT_MV:-0}" ] && exit 1
[ "$n" = "${TRUNCATE_AT_MV:-0}" ] && : >"$1"
[ "$n" = "${GARBLE_AT_MV:-0}" ] && printf '%s\\n' "$GARBLE" >"$1"
exec /bin/mv "$@"
"""
NOT_ENABLED = "keepawake: this install is not enabled; nothing was done\n"


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class Host(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.wheel = self.home / ".ag2-sparrow" / "wheel" / "ag2_sparrow-9.9.9-py3-none-any.whl"
        self.wheel.parent.mkdir(parents=True)
        self.wheel.write_bytes(WHEEL_BYTES)
        self.python = executable(self.root / "py" / "python3", FAKE_PYTHON)
        self.command = self.root / "py" / "ag2-sparrow-hatch"
        self.token = self.home / ".config" / "ag2-sparrow" / "relay.env"
        self.token.parent.mkdir(parents=True)
        self.token.write_text("REMOTE_TASK_TOKEN=x\n")
        executable(self.root / "stubs" / "mv", KILLING_MV)
        path = f"{self.root / 'stubs'}:/usr/bin:/bin"
        for tool, stub in (("flock", FLOCK), ("timeout", TIMEOUT)):
            if not shutil.which(tool, path=path):
                executable(self.root / "stubs" / tool, stub)
        self.config_dir = self.home / ".config" / "ag2-sparrow-hatch"
        self.reqs = self.config_dir / "keepawake.requirements"
        self.env = {"HOME": str(self.home), "PATH": path,
                    "CALLS": str(self.root / "calls"), "RAN": str(self.root / "ran"),
                    "MV_COUNT": str(self.root / "mv-count")}

    def put_listener(self):
        executable(self.command, LISTENER)

    def read(self, name: str) -> str:
        path = self.root / name
        return path.read_text() if path.exists() else ""

    def expire_backoff(self):
        old = time.time() - (keepalive.BACKOFF_MIN + 1) * 60
        failed = self.config_dir / "keepawake.failed"
        if failed.exists():
            os.utime(failed, (old, old))

    def pip_calls(self) -> list:
        return [line for line in self.read("calls").splitlines() if "pip install" in line]


class Install(Host):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(hatch_cli, "find_reply_command", lambda: str(self.command)), \
                mock.patch.object(keepalive, "_pip_download", self.fetched), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = hatch_cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def fetched(self, wheel, dest):
        """What pip download leaves: the wheel and one dependency wheel; or what `self.fetch` says."""
        shutil.copy(wheel, dest)
        (dest / "Dep_Thing-2.0-py3-none-any.whl").write_bytes(b"a dependency")
        for name, data in getattr(self, "extra", {}).items():
            (dest / name).write_bytes(data)
        return subprocess.CompletedProcess([], getattr(self, "fetch_rc", 0), "", "")

    def install(self, *flags):
        return self.cli("install", "--mxid", AGENT, "--no-service", "--no-start", *flags)

    def pinned(self):
        return self.install("--wheel", str(self.wheel), "--wheel-sha256", PIN)

    def script(self) -> Path:
        return self.home / ".config" / "ag2-sparrow-hatch" / keepalive.REPAIR_NAME

    def scheduled(self):
        """Run the command the scheduler was given, as a schedule that still fires would."""
        return subprocess.run([str(self.script())], env=self.env, capture_output=True, text=True,
                              timeout=60)

    def config(self) -> dict:
        return hatch_cli.read_config(self.home / ".config" / "ag2-sparrow-hatch" / "config")

    def test_a_pinned_wheel_schedules_the_script_under_the_home_directory(self):
        self.put_listener()
        rc, out, err = self.pinned()
        self.assertEqual(rc, 0, err)
        script = self.script()
        self.assertIn(f"REQUIRED keepalive: sparrow-keepawake every 15 minutes: {script} "
                      "(register it through your scheduler)", out)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)
        text = script.read_text()
        self.assertIn(f"WHEEL={self.wheel}\n", text)
        self.assertIn(f"PIN={PIN}\n", text)
        house = self.config_dir / "keepawake.wheels"
        self.assertIn(f"HOUSE={house}\nREQS={self.reqs}\n", text)
        self.assertEqual(sorted(p.name for p in house.iterdir()),
                         ["Dep_Thing-2.0-py3-none-any.whl", self.wheel.name])
        self.assertEqual(self.reqs.read_text(),
                         f"dep-thing==2.0 --hash=sha256:{hashlib.sha256(b'a dependency').hexdigest()}\n"
                         f"ag2-sparrow==9.9.9 --hash=sha256:{PIN}\n")
        self.assertIn(f"TOKEN={self.token}\n", text)
        self.assertTrue(text.endswith(f"\ntimeout 120 {self.command} keepalive keepawake 9>&- 8>&-\n"), text[-200:])
        self.assertEqual((self.config()["KEEPAWAKE_WHEEL"], self.config()["KEEPAWAKE_WHEEL_SHA256"]),
                         (str(self.wheel), PIN))
        task = self.home / "workspace" / "cron.d" / "minutely" / keepalive.task_file()
        self.assertIn(f"```sh\n{script}\n```", task.read_text())
        # A later install that names no wheel keeps the recorded one.
        rc, out, _ = self.install()
        self.assertEqual(rc, 0)
        self.assertIn(f"sparrow-keepawake every 15 minutes: {script} ", out)
        self.assertEqual(self.config()["KEEPAWAKE_WHEEL_SHA256"], PIN)

    def test_a_wheel_with_another_sha256_is_refused_before_anything_is_written(self):
        self.put_listener()
        self.wheel.write_bytes(WHEEL_BYTES + b"!")
        rc, out, err = self.pinned()
        self.assertEqual(rc, 2)
        self.assertIn(f"not the pinned {PIN}; nothing was installed", err)
        self.assertFalse((self.home / ".config" / "ag2-sparrow-hatch").exists())
        self.assertNotIn("REQUIRED", out)

    def test_each_wheel_flag_needs_the_other_and_a_whole_digest(self):
        self.put_listener()
        for flags, shown in ((("--wheel", str(self.wheel)), "go together"),
                             (("--wheel-sha256", PIN), "go together"),
                             (("--wheel", str(self.wheel), "--wheel-sha256", PIN[:12]), "64 lowercase hex"),
                             (("--wheel", str(self.root / "none.whl"), "--wheel-sha256", PIN), "cannot be read")):
            rc, _, err = self.install(*flags)
            self.assertEqual(rc, 2, flags)
            self.assertIn(shown, err)
        self.assertFalse(self.script().exists())

    def test_dependency_wheels_that_cannot_be_fetched_or_are_not_wheels_refuse_the_install(self):
        self.put_listener()
        self.fetch_rc = 1
        rc, out, err = self.pinned()
        self.assertEqual(rc, 2)
        self.assertIn("could not be fetched (pip download exited 1); nothing was installed", err)
        self.fetch_rc, self.extra = 0, {"dep-1.0.tar.gz": b"a source archive"}
        rc, out, err = self.pinned()
        self.assertEqual(rc, 2)
        self.assertIn("dep-1.0.tar.gz is not a wheel", err)
        self.assertNotIn("REQUIRED", out)
        self.assertFalse(self.script().exists() or self.reqs.exists())

    def test_without_a_wheel_the_scheduled_command_is_keepawake_itself(self):
        self.put_listener()
        rc, out, err = self.install()
        self.assertEqual(rc, 0, err)
        self.assertIn("REQUIRED keepalive: sparrow-keepawake every 15 minutes: timeout 120 "
                      f"{self.command} keepalive keepawake (register", out)
        self.assertFalse(self.script().exists())
        self.assertNotIn("KEEPAWAKE_WHEEL", self.config())

    def test_a_schedule_that_still_fires_after_uninstall_installs_and_starts_nothing(self):
        self.put_listener()
        self.assertEqual(self.pinned()[0], 0)
        r = self.scheduled()
        self.assertEqual((r.returncode, r.stdout, self.read("ran")), (0, "", "keepalive keepawake\n"))
        rc, out, _ = self.cli("uninstall", "--keepalive")
        self.assertEqual(rc, 0)
        self.assertIn(f"disabled: {self.script()} is kept and now does nothing", out)
        self.assertIn("delete the sparrow-keepawake task from your scheduler", out)
        # The listener's command is gone too: the old schedule must not put it back.
        self.command.unlink()
        r = self.scheduled()
        self.assertEqual((r.returncode, r.stdout), (0, NOT_ENABLED))
        self.assertEqual((self.read("calls"), self.read("ran")), ("", "keepalive keepawake\n"))
        self.assertFalse(self.command.exists())
        # Installing again turns it back on.
        self.put_listener()
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(self.scheduled().stdout, "")
        self.assertEqual(self.read("ran"), "keepalive keepawake\n" * 2)

    def test_an_install_without_the_keepalive_turns_the_schedule_off(self):
        self.put_listener()
        self.assertEqual(self.pinned()[0], 0)
        self.assertEqual(self.install("--no-keepalive")[0], 0)
        self.command.unlink()
        r = self.scheduled()
        self.assertEqual((r.returncode, r.stdout, self.read("calls")), (0, NOT_ENABLED, ""))

    def test_a_missing_token_or_config_leaves_the_schedule_doing_nothing(self):
        self.put_listener()
        self.assertEqual(self.pinned()[0], 0)
        self.command.unlink()
        config = self.home / ".config" / "ag2-sparrow-hatch" / "config"
        for gone in (self.token, config):
            kept = gone.read_text()
            gone.unlink()
            r = self.scheduled()
            self.assertEqual((r.returncode, r.stdout), (0, NOT_ENABLED), gone)
            self.assertEqual((self.read("calls"), self.read("ran")), ("", ""))
            gone.write_text(kept)


class Run(Host):
    def render(self, venv: bool = False) -> Path:
        self.venv = self.root / "venv"
        if venv:
            self.command = self.venv / "bin" / "ag2-sparrow-hatch"
        cfg = {"REPLY_COMMAND": str(self.command), "SPARROW_PYTHON": str(self.python),
               "KEEPAWAKE_WHEEL": str(self.wheel), "KEEPAWAKE_WHEEL_SHA256": PIN,
               "KEEPALIVE_LOG": str(self.root / "keepalive.log"), "STATE_DIR": str(self.root / "state")}
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "config").write_text("")
        (self.config_dir / "keepawake.wheels").mkdir(exist_ok=True)
        self.reqs.write_text("")
        (self.config_dir / "keepawake.enabled").write_text("")
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(keepalive, "PROBE_TIMEOUT_S", getattr(self, "probe_timeout", 20)), \
                mock.patch.object(sys, "prefix", str(self.venv) if venv else sys.base_prefix), \
                mock.patch.object(sys, "_base_executable", str(self.python), create=True):
            text = keepalive.render_repair(cfg)
        return executable(self.root / "keepawake.sh", text)

    def run_script(self, venv: bool = False, **extra):
        return subprocess.run([str(self.render(venv))], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=60)

    def test_a_missing_command_is_reinstalled_from_the_pinned_wheel_and_keepawake_runs(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        pip = self.pip_calls()
        house = self.config_dir / "keepawake.wheels"
        self.assertEqual(pip, ["-m pip install --isolated --disable-pip-version-check --no-index "
                               f"--find-links {house} --only-binary :all: --require-hashes "
                               f"--force-reinstall -r {self.reqs}"])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        self.assertTrue((self.root / "state" / "hatch-keepalive-repair.log").is_file())
        line = r.stdout.strip()
        self.assertRegex(line, rf"^\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ repair outcome=reinstalled "
                               rf"wheel={self.wheel}$")
        self.assertEqual(self.read("keepalive.log").strip(), line)
        # The repair line is not a keepawake line: the health row is timed from keepawake's own.
        self.assertIsNone(keepalive.last_keepawake(self.root / "keepalive.log"))

    def test_a_wheel_whose_sha256_changed_is_not_installed_and_the_line_says_why(self):
        self.wheel.write_bytes(WHEEL_BYTES + b"!")
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"repair outcome=refused reason=wheel-sha256-mismatch wheel={self.wheel}", r.stdout)
        self.assertEqual((self.pip_calls(), self.read("ran")), ([], ""))
        self.assertIn("reason=wheel-sha256-mismatch", self.read("keepalive.log"))

    def test_a_missing_wheel_is_refused(self):
        self.wheel.unlink()
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=refused reason=wheel-missing", r.stdout)
        self.assertEqual((self.pip_calls(), self.read("ran")), ([], ""))

    def test_a_listener_that_runs_is_not_reinstalled(self):
        self.put_listener()
        r = self.run_script()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual((self.read("calls"), self.read("ran")), ("", "keepalive keepawake\n"))
        self.assertEqual(self.read("keepalive.log"), "")

    def test_a_command_that_is_there_but_does_not_run_is_reinstalled(self):
        executable(self.command, "#!/bin/sh\nexit 1\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_venv_is_built_beside_the_old_one_and_moved_into_place(self):
        script = self.render(venv=True)
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "old-file").write_text("")
        r = subprocess.run([str(script)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        calls = self.read("calls").splitlines()
        self.assertRegex(calls[0], rf"^-m venv {self.venv}\.new\.\d+$")
        self.assertTrue(calls[1].endswith(f"--require-hashes -r {self.reqs}"), calls[1])
        # Once in place, pip writes the commands again, so they name the final path.
        self.assertTrue(calls[2].endswith(f"--require-hashes --force-reinstall --no-deps -r {self.reqs}"), calls[2])
        self.assertEqual(len(calls), 3)
        self.assertFalse((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_failed_venv_build_leaves_the_old_environment_as_it_was(self):
        script = self.render(venv=True)
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "old-file").write_text("")
        r = subprocess.run([str(script)], env={**self.env, "PIP_FAILS": "1"}, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=blocked reason=pip-install see=", r.stdout)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "")

    def test_two_runs_at_once_install_once_and_the_second_says_it_is_busy(self):
        script = self.render(venv=True)
        env = {**self.env, "PIP_SLEEP": "2"}
        first = subprocess.Popen([str(script)], env=env, stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.pip_calls() and time.time() < deadline:
            time.sleep(0.05)
        second = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((second.returncode, second.stderr), (0, ""))
        self.assertRegex(second.stdout, r"^\S+ repair outcome=busy reason=another-run-holds-the-lock\n$")
        out, _ = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(out.count("repair outcome=reinstalled"), 1)
        self.assertEqual(len([c for c in self.read("calls").splitlines() if c.startswith("-m venv")]), 1)
        self.assertEqual(len(self.pip_calls()), 2)
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_run_killed_mid_install_leaves_no_half_environment_and_the_next_run_finishes(self):
        script = self.render(venv=True)
        first = subprocess.Popen([str(script)], env={**self.env, "PIP_SLEEP": "30"},
                                 stdout=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 10
        while not self.pip_calls() and time.time() < deadline:
            time.sleep(0.05)
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        # Killed while pip filled the new environment: the real one was never touched, and
        # the lock went with the process.
        self.assertFalse(self.venv.exists())
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertEqual(self.left(), ["venv"])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def old_venv(self) -> Path:
        script = self.render(venv=True)
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "old-file").write_text("")
        return script

    def go(self, script, **extra):
        return subprocess.run([str(script)], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=60)

    def left(self) -> list:
        return sorted(p.name for p in self.root.glob("venv*"))

    def test_two_runs_that_find_a_lock_file_left_behind_start_together_and_one_proceeds(self):
        script = self.render(venv=True)
        for name in ("keepawake.lock", "keepawake.switch"):
            (self.config_dir / name).write_text("12345\n")
        env = {**self.env, "PIP_SLEEP": "2"}
        runs = [subprocess.Popen([str(script)], env=env, stdout=subprocess.PIPE, text=True)
                for _ in range(2)]
        outs = [run.communicate(timeout=30)[0] for run in runs]
        self.assertEqual([run.returncode for run in runs], [0, 0])
        self.assertEqual(sorted(out.count("repair outcome=reinstalled") for out in outs), [0, 1])
        self.assertEqual(sorted(out.count("repair outcome=busy") for out in outs), [0, 1])
        self.assertEqual(len(self.pip_calls()), 2)
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def no_flock_path(self) -> str:
        empty = self.root / "no-flock"
        if empty.exists():
            return str(empty)
        empty.mkdir()
        for tool in ("sh", "date", "cat", "rm", "mkdir", "sleep"):
            os.symlink(shutil.which(tool, path="/usr/bin:/bin"), empty / tool)
        os.symlink(self.root / "stubs" / "timeout", empty / "timeout")
        return str(empty)

    def test_without_flock_nothing_is_started_or_repaired_and_the_line_names_flock(self):
        # Uninstall's guard on a start is the lock, so a host without flock gets no unguarded start.
        script = self.render()
        for healthy in (False, True):
            if healthy:
                self.put_listener()
            r = self.go(script, PATH=self.no_flock_path())
            self.assertEqual(r.returncode, 1)
            self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=flock-missing needs=flock\n$")
            self.assertEqual((self.read("calls"), self.read("ran")), ("", ""))

    def test_an_uninstall_that_completes_while_a_healthy_run_probes_the_command_stops_its_start(self):
        self.put_listener()
        script = self.render()
        run = subprocess.Popen([str(script)], env={**self.env, "PROBE_SLEEP": "2"},
                               stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.held("keepawake.lock") and time.time() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.held("keepawake.switch"))
        with mock.patch.dict(os.environ, self.env, clear=True):
            keepalive.disable_repair()
        self.assertIsNone(run.poll())
        out, _ = run.communicate(timeout=30)
        self.assertEqual((run.returncode, out, self.read("ran")), (0, NOT_ENABLED, ""))

    def test_a_new_environment_whose_command_does_not_run_never_replaces_the_old_one(self):
        r = self.go(self.old_venv(), PIP_BAD="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=blocked reason=new-command-does-not-run", r.stdout)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(self.left(), ["venv"])
        # The only renames were the staging record's and the backoff marker's.
        self.assertEqual((self.read("ran"), self.read("mv-count")), ("", "2\n"))

    def fresh(self) -> Path:
        for name in ("calls", "ran", "mv-count", "venv.switching"):
            (self.root / name).unlink(missing_ok=True)
        for name in ("keepawake.failed", "keepawake.staging"):
            (self.config_dir / name).unlink(missing_ok=True)
        for made in self.root.glob("venv*"):
            shutil.rmtree(made) if made.is_dir() else made.unlink()
        return self.old_venv()

    def journal(self) -> str:
        return self.read("venv.switching")

    # Renames in order: 1 staging record, 2 journal, 3 old aside, 4 new in; when the new one does
    # not run in place: 5 it back out, 6 old in, 7 journal. A failure adds one, the backoff marker.
    def test_a_journal_that_cannot_be_written_leaves_the_environment_untouched(self):
        for how in ("FAIL_AT_MV", "TRUNCATE_AT_MV", "KILL_AT_MV", "in-the-way"):
            with self.subTest(how=how):
                script = self.fresh()
                if how == "in-the-way":
                    (self.root / "venv.switching").mkdir()
                    r = self.go(script)
                else:
                    r = self.go(script, **{how: "2"})
                if how == "KILL_AT_MV":
                    self.assertEqual(r.returncode, -signal.SIGKILL)
                else:
                    self.assertEqual(r.returncode, 1)
                    self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=journal-not-written see=\S+\n$")
                    self.assertEqual([p.name for p in self.root.glob("venv.new.*")], [])
                # Nothing moved: no rename of a directory was reached.
                self.assertEqual(self.read("mv-count").strip(), "2" if how == "KILL_AT_MV" else "3")
                self.assertTrue((self.venv / "old-file").exists())
                self.assertEqual(list(self.root.glob("venv.old*")), [])
                self.assertEqual(self.read("ran"), "")
                if how == "in-the-way":
                    shutil.rmtree(self.root / "venv.switching")
                else:
                    self.assertFalse((self.root / "venv.switching").exists())
                (self.root / "mv-count").unlink()
                self.expire_backoff()
                r = self.go(script)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_a_switch_stopped_at_either_rename_is_finished_by_the_next_run(self):
        for how in ("KILL_AT_MV", "FAIL_AT_MV"):
            for step in ("3", "4"):
                with self.subTest(how=how, step=step):
                    script = self.fresh()
                    r = self.go(script, **{how: step})
                    self.assertEqual(r.returncode, -signal.SIGKILL if how == "KILL_AT_MV" else 1)
                    if how == "FAIL_AT_MV":
                        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=switch-not-finished see=")
                    # Stopped mid-switch: what was there is kept, and the journal names the new one.
                    self.assertRegex(self.journal(), r"/venv\.new\.\d+\n$")
                    self.assertEqual(self.read("ran"), "")
                    (self.root / "mv-count").unlink()
                    r = self.go(script)
                    self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
                    self.assertEqual(len(self.pip_calls()), 2)
                    # The command ran in place, and only then did the backup and the journal go.
                    self.assertEqual(self.left(), ["venv"])
                    self.assertFalse((self.venv / "old-file").exists())
                    self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_new_environment_that_does_not_run_in_place_gives_way_to_the_old_one(self):
        script = self.old_venv()
        bad = {"FAIL_UNDER": f"{self.venv}/"}
        r = self.go(script, **bad)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-command-does-not-run see=\S+\n$")
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(self.read("ran"), "")
        # The old environment is back but does not run: it and the journal are kept.
        self.assertEqual((self.left(), self.journal()), (["venv", "venv.switching"], "restored\n"))
        # Once the restored command runs, the journal goes and nothing is rebuilt.
        pip = len(self.pip_calls())
        executable(self.venv / "bin" / "ag2-sparrow-hatch", LISTENER)
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual((self.left(), len(self.pip_calls())), (["venv"], pip))
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_directory_named_like_a_backup_that_the_script_did_not_make_is_left_alone(self):
        # An operator's own copies, with no journal: healthy runs and a repair both leave them.
        script = self.old_venv()
        mine = [self.root / "venv.old", self.root / "venv.old.7", self.root / "venv.new.7"]
        for path in mine:
            path.mkdir()
            (path / "kept").write_text("")
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        for _ in range(2):
            self.assertEqual(self.go(script).stdout, "")
        self.assertEqual(self.left(), ["venv", "venv.new.7", "venv.old", "venv.old.7"])
        self.assertTrue(all((path / "kept").exists() for path in mine))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n" * 3)

    def test_a_backup_the_journal_names_goes_only_after_the_final_path_has_run(self):
        # Stopped after both renames, before the command in place has run: the backup is still there.
        script = self.old_venv()
        self.assertEqual(self.go(script, KILL_AT_MV="5", FAIL_UNDER=f"{self.venv}/").returncode, -signal.SIGKILL)
        backups = list(self.root.glob("venv.old.*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "old-file").exists())
        (self.root / "mv-count").unlink()
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_without_timeout_nothing_is_probed_and_the_line_names_timeout(self):
        self.put_listener()
        script = self.render()
        bare = self.root / "no-timeout"
        bare.mkdir()
        for tool in ("sh", "date", "cat", "rm", "mkdir", "flock"):
            os.symlink(shutil.which(tool, path=self.env["PATH"]), bare / tool)
        r = self.go(script, PATH=str(bare))
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=timeout-missing needs=timeout\n$")
        self.assertEqual((self.read("calls"), self.read("ran")), ("", ""))

    def test_a_recorded_path_that_is_not_new_dot_digits_removes_nothing(self):
        # A journal or staging record written by hand: a way out of the directory, or other letters.
        for where in ("venv.switching", "keepawake.staging"):
            for record in ("venv.new.1/../kept", "venv.new.abc", "venv.new.", "venv.new.1x"):
                with self.subTest(where=where, record=record):
                    script = self.fresh()
                    mine = [self.root / name for name in ("venv.new.1", "venv.new.abc", "venv.new.1x",
                                                          "venv.new.", "venv.old.", "venv.old.1",
                                                          "venv.old.abc", "kept")]
                    for path in mine:
                        path.mkdir(exist_ok=True)
                        (path / "file").write_text("")
                    target = (self.root if where == "venv.switching" else self.config_dir) / where
                    target.write_text(f"{self.root}/{record}\n")
                    if where == "venv.switching":
                        # No staging record to read it from: nothing starts and the journal stays.
                        for _ in range(3):
                            r = self.go(script)
                            self.assertEqual(r.returncode, 1)
                            self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=journal-unrecognized see=\S+ next=\S+ recover\n$")
                        self.assertEqual((self.read("calls"), self.read("ran")), ("", ""))
                        self.assertEqual(self.journal(), f"{self.root}/{record}\n")
                        self.assertTrue(all((path / "file").exists() for path in mine))
                        target.unlink()
                        self.expire_backoff()
                    r = self.go(script)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertIn("repair outcome=reinstalled", r.stdout)
                    self.assertEqual(self.go(script).stdout, "")
                    self.assertTrue(all((path / "file").exists() for path in mine))
                    self.assertEqual(self.read("ran"), "keepalive keepawake\n" * 2)
                    for path in mine:
                        shutil.rmtree(path)

    def test_a_journal_cut_to_nothing_is_finished_from_the_staging_record(self):
        script = self.old_venv()
        self.assertEqual(self.go(script, KILL_AT_MV="4").returncode, -signal.SIGKILL)
        backups = list(self.root.glob("venv.old.*"))
        self.assertEqual((len(backups), self.venv.exists()), (1, False))
        (self.root / "venv.switching").write_text("")
        (self.root / "mv-count").unlink()
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_someone_elses_directory_under_the_backups_name_drops_the_switch_and_is_kept(self):
        script = self.old_venv()
        new = self.root / "venv.new.5"
        shutil.copytree(self.venv, new)
        theirs = self.root / "venv.old.5"
        theirs.mkdir()
        (theirs / "file").write_text("")
        (self.root / "venv.switching").write_text(f"{new}\n")
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertEqual(self.left(), ["venv", "venv.old.5"])
        self.assertTrue((theirs / "file").exists())

    def test_an_environment_in_place_that_does_not_run_gets_one_try_then_the_backoff(self):
        # The journal names a new environment already in place, with no backup to go back to.
        script = self.old_venv()
        shutil.copy(self.python, self.venv / "bin" / "python")
        (self.root / "venv.switching").write_text(f"{self.root}/venv.new.5\n")
        bad = {"FAIL_UNDER": f"{self.venv}/"}
        r = self.go(script, **bad)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-command-does-not-run see=\S+\n$")
        for _ in range(2):
            r = self.go(script, **bad)
            self.assertEqual(r.returncode, 1)
            self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=backoff "
                                       r"last=in-place-command-does-not-run retry-after=30m\n$")
        self.assertEqual(len(self.pip_calls()), 1)
        self.assertEqual((self.left(), self.read("ran")), ([], ""))

    def test_a_probe_that_ignores_the_stop_signal_is_killed(self):
        executable(self.command, "#!/bin/sh\ntrap '' TERM\n[ \"$1\" = --help ] && sleep 60\n")
        self.probe_timeout = 1
        script = self.render()
        began = time.time()
        r = self.go(script)
        self.assertLess(time.time() - began, 45)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertFalse(self.held("keepawake.lock") or self.held("keepawake.switch"))

    def test_a_restore_keeps_the_backup_until_the_restored_command_has_run(self):
        # A journal naming a new environment that does not run, beside a backup that does.
        script = self.render(venv=True)
        new = self.root / "venv.new.1"
        executable(new / "bin" / "ag2-sparrow-hatch", "#!/bin/sh\nexit 1\n")
        executable(self.root / "venv.old.1" / "bin" / "ag2-sparrow-hatch", LISTENER)
        shutil.copy(self.python, new / "bin" / "python")
        (self.root / "venv.switching").write_text(f"{new}\n")
        r = self.go(script, FAIL_UNDER=f"{self.venv}/")
        # The switch did not stand: the backup is back in place, kept, and the run says so.
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-command-does-not-run see=\S+\n$")
        self.assertEqual((self.left(), self.journal(), self.read("ran")),
                         (["venv", "venv.switching"], "restored\n", ""))
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual((self.left(), len(self.pip_calls())), (["venv"], 1))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_an_in_place_install_that_fails_restores_the_backup_though_the_command_answers(self):
        # pip writes the commands again in place and exits non-zero; --help still passes.
        for kept in ("backup", "no-backup"):
            with self.subTest(kept=kept):
                script = self.fresh()
                shutil.rmtree(self.venv)
                new = self.root / "venv.new.1"
                executable(new / "bin" / "ag2-sparrow-hatch", LISTENER)
                shutil.copy(self.python, new / "bin" / "python")
                if kept == "backup":
                    executable(self.root / "venv.old.1" / "bin" / "ag2-sparrow-hatch", "#!/bin/sh\nexit 1\n")
                    (self.root / "venv.old.1" / "old-file").write_text("")
                (self.root / "venv.switching").write_text(f"{new}\n")
                r = self.go(script, PIP_FAILS="1")
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-install-failed see=\S+\n$")
                self.assertEqual(self.read("ran"), "")
                self.assertEqual((self.config_dir / "keepawake.failed").read_text(), "in-place-install-failed\n")
                if kept == "backup":
                    self.assertTrue((self.venv / "old-file").exists())
                    self.assertEqual((self.left(), self.journal()), (["venv", "venv.switching"], "restored\n"))
                else:
                    # Nothing to go back to: the environment is taken out, so nothing can start it.
                    self.assertEqual(self.left(), [])
                # A second run starts nothing and prints the backoff line.
                pip = len(self.pip_calls())
                r = self.go(script)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=backoff "
                                           r"last=in-place-install-failed retry-after=30m\n$")
                self.assertEqual((self.read("ran"), len(self.pip_calls())), ("", pip))
                if kept == "backup":
                    self.assertTrue((self.venv / "old-file").exists())
                else:
                    self.assertEqual(self.left(), [])
                # Once the backoff is over a fresh build goes through.
                self.expire_backoff()
                r = self.go(script)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("repair outcome=reinstalled", r.stdout)
                self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_a_run_killed_while_taking_a_failed_environment_out_is_finished_by_the_next(self):
        # Renames here: 1 the new one in, 2 the staging record, 3 the journal, 4 it out again, 5 the marker.
        for step in ("4", "5"):
            with self.subTest(step=step):
                script = self.fresh()
                shutil.rmtree(self.venv)
                new = self.root / "venv.new.1"
                executable(new / "bin" / "ag2-sparrow-hatch", LISTENER)
                shutil.copy(self.python, new / "bin" / "python")
                theirs = [self.root / "venv.new.7", self.root / "venv.old.1"]
                for path in theirs[:1]:
                    path.mkdir()
                    (path / "file").write_text("")
                (self.root / "venv.switching").write_text(f"{new}\n")
                self.assertEqual(self.go(script, PIP_FAILS="1", KILL_AT_MV=step).returncode, -signal.SIGKILL)
                self.assertEqual(self.journal(), "discard\n")
                (self.root / "mv-count").unlink()
                r = self.go(script)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-install-failed see=\S+\n$")
                # Only the directory the record names went; the final path holds nothing to start.
                self.assertEqual(self.left(), ["venv.new.7"])
                self.assertTrue((theirs[0] / "file").exists())
                self.assertEqual(self.read("ran"), "")
                self.assertRegex(self.go(script).stdout, r"reason=backoff last=in-place-install-failed")

    def test_a_discard_that_cannot_be_journaled_keeps_the_old_journal_and_starts_nothing(self):
        # Renames here: 1 the new one in, 2 the staging record, 3 the journal's discard, 4 the marker.
        garbled = ("disc", "\x01\x7fzz", "venv.new.1/../kept")
        for how, kept in [("FAIL_AT_MV", None), ("TRUNCATE_AT_MV", "")] + [("GARBLE_AT_MV", g) for g in garbled]:
            with self.subTest(how=how, kept=kept):
                script = self.fresh()
                shutil.rmtree(self.venv)
                new = self.root / "venv.new.1"
                executable(new / "bin" / "ag2-sparrow-hatch", LISTENER)
                shutil.copy(self.python, new / "bin" / "python")
                (self.root / "venv.switching").write_text(f"{new}\n")
                fault = {"PIP_FAILS": "1", how: "3", "GARBLE": kept or ""}
                r = self.go(script, **fault)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-install-failed see=\S+\n$")
                # The failed environment is in the final path; what the journal held still names it.
                kept = f"{new}\n" if kept is None else kept + "\n" if kept else ""
                self.assertEqual((self.left(), self.journal()), (["venv", "venv.switching"], kept))
                pip = len(self.pip_calls())
                for _ in range(2):
                    r = self.go(script, **fault)
                    self.assertEqual(r.returncode, 1)
                    self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=backoff "
                                               r"last=in-place-install-failed retry-after=30m\n$")
                    self.assertEqual((self.read("ran"), len(self.pip_calls()), self.journal()), ("", pip, kept))
                # Without the fault, the next run after the backoff finishes the discard.
                (self.root / "mv-count").unlink()
                self.expire_backoff()
                r = self.go(script, PIP_FAILS="1")
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-install-failed see=\S+\n$")
                self.assertEqual((self.left(), self.read("ran"), len(self.pip_calls())), ([], "", pip + 1))
                self.assertRegex(self.go(script).stdout, r"reason=backoff last=in-place-install-failed")

    def suspect(self) -> Path:
        # A journal no run can read, beside an environment that answers but was never verified.
        script = self.fresh()
        executable(self.venv / "bin" / "ag2-sparrow-hatch", LISTENER)
        shutil.copy(self.python, self.venv / "bin" / "python")
        (self.root / "venv.switching").write_text("disc\n")
        return script

    def recover(self, script, **extra):
        return subprocess.run([str(script), "recover"], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=60)

    def test_recover_holds_the_lock_quarantines_and_clears_the_journal_after_an_offline_rebuild(self):
        script = self.suspect()
        r = self.go(script)
        self.assertRegex(r.stdout, rf"reason=journal-unrecognized see=\S+ next={script} recover\n$")
        run = subprocess.Popen([str(script), "recover"], env={**self.env, "PIP_SLEEP": "2"},
                               stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.held("keepawake.lock") and time.time() < deadline:
            time.sleep(0.02)
        r = self.go(script)
        self.assertEqual((r.returncode, self.read("ran")), (0, ""))
        self.assertIn("repair outcome=busy", r.stdout)
        self.assertEqual(self.journal(), "disc\n")
        out, _ = run.communicate(timeout=30)
        self.assertEqual(run.returncode, 0, out)
        self.assertRegex(out, r"^\S+ repair recover outcome=recovered quarantined=\S+/venv\.quarantine\.\d+\n$")
        # The suspect environment is kept for inspection; the final path holds the fresh build.
        [quarantined] = self.root.glob("venv.quarantine.*")
        self.assertTrue((quarantined / "old-file").exists())
        self.assertFalse((self.venv / "old-file").exists())
        self.assertEqual(len(self.pip_calls()), 2)
        self.assertEqual([p.name for p in (self.root / "venv.switching", self.config_dir / "keepawake.staging",
                                           self.config_dir / "keepawake.failed") if p.exists()], [])
        self.assertEqual(self.read("ran"), "")
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout, self.read("ran")), (0, "", "keepalive keepawake\n"))

    def test_recover_changes_nothing_without_a_wheelhouse_that_verifies(self):
        for how in ("wheel-sha256-mismatch", "wheelhouse-missing", "pip-install"):
            with self.subTest(how=how):
                self.wheel.write_bytes(WHEEL_BYTES)
                script = self.suspect()
                extra = {}
                if how == "wheel-sha256-mismatch":
                    self.wheel.write_bytes(b"another build")
                elif how == "wheelhouse-missing":
                    shutil.rmtree(self.config_dir / "keepawake.wheels")
                else:
                    extra = {"PIP_FAILS": "1"}
                r = self.recover(script, **extra)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, rf"outcome=(refused|blocked) reason={how}")
                self.assertEqual((self.left(), self.journal(), self.read("ran")),
                                 (["venv", "venv.switching"], "disc\n", ""))
                self.assertTrue((self.venv / "old-file").exists())

    def recover_killed(self, script, **extra):
        pidfile = self.root / "script-pid"
        wrapper = f'echo $$ >"{pidfile}"; exec "{script}" recover'
        return subprocess.run(["/bin/sh", "-c", wrapper], env={**self.env, "SCRIPT_PID": str(pidfile), **extra},
                              capture_output=True, text=True, timeout=60)

    def test_recover_refuses_and_changes_nothing_unless_a_switch_is_blocked(self):
        for journal in (None, "venv.new.5", "restored"):
            with self.subTest(journal=journal):
                script = self.fresh()
                if journal:
                    (self.root / "venv.switching").write_text(f"{self.root}/{journal}\n" if "new" in journal
                                                              else journal + "\n")
                before = (self.left(), self.journal())
                r = self.recover(script)
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair recover outcome=refused reason=nothing-to-recover\n$")
                self.assertEqual((self.left(), self.journal(), self.read("calls")), (*before, ""))

    # Renames in recover: 1 the record, 2 the environment aside, 3 the build in; then pip in place.
    def test_a_recover_cut_short_at_any_step_blocks_every_run_until_recover_finishes_it(self):
        for step in ("2", "3", "pip"):
            with self.subTest(step=step):
                script = self.suspect()
                fault = {"KILL_ON_PIP_UNDER": f"{self.venv}/"} if step == "pip" else {"KILL_AT_MV": step}
                self.assertEqual(self.recover_killed(script, **fault).returncode, -signal.SIGKILL)
                self.assertRegex(self.journal(), r"^recovering \d+\n$")
                record = self.journal()
                (self.root / "mv-count").unlink()
                pip = len(self.pip_calls())
                for _ in range(2):
                    r = self.go(script)
                    self.assertEqual(r.returncode, 1)
                    self.assertRegex(r.stdout, r"reason=journal-unrecognized see=\S+ next=\S+ recover\n$")
                    self.assertEqual((self.read("ran"), self.journal(), len(self.pip_calls())), ("", record, pip))
                r = self.recover(script)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("recover outcome=recovered", r.stdout)
                # The environment first set aside is the one kept; nothing else of this run is left.
                [kept] = self.root.glob("venv.quarantine.*")
                self.assertTrue((kept / "old-file").exists())
                self.assertEqual([n for n in self.left() if not n.startswith("venv.quarantine.")], ["venv"])
                r = self.go(script)
                self.assertEqual((r.returncode, self.read("ran")), (0, "keepalive keepawake\n"))

    def test_a_recover_whose_install_in_place_fails_puts_everything_back(self):
        script = self.suspect()
        r = self.recover(script, PIP_FAIL_UNDER=f"{self.venv}/")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair recover outcome=blocked reason=in-place-install-failed see=\S+\n$")
        self.assertEqual((self.left(), self.journal(), self.read("ran")), (["venv", "venv.switching"], "disc\n", ""))
        self.assertTrue((self.venv / "old-file").exists())
        self.assertRegex(self.go(script).stdout, r"reason=journal-unrecognized")
        self.assertIn("recover outcome=recovered", self.recover(script).stdout)

    def test_a_backoff_marker_that_cannot_be_written_stops_the_run_and_keeps_the_journal(self):
        script = self.old_venv()
        shutil.copy(self.python, self.venv / "bin" / "python")
        (self.root / "venv.switching").write_text(f"{self.root}/venv.new.5\n")
        r = self.go(script, FAIL_UNDER=f"{self.venv}/", FAIL_AT_MV="4")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=backoff-marker-not-written see=\S+\n$")
        # The environment is already out of the final path; the journal still says what is owed.
        self.assertEqual((self.journal(), self.venv.exists(), len(self.pip_calls())), ("discard\n", False, 1))
        (self.root / "mv-count").unlink()
        r = self.go(script)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=in-place-install-failed see=\S+\n$")
        self.assertEqual((self.left(), self.read("ran"), len(self.pip_calls())), ([], "", 1))

    def test_a_staging_record_that_cannot_be_written_builds_nothing(self):
        for how in ("FAIL_AT_MV", "TRUNCATE_AT_MV"):
            with self.subTest(how=how):
                script = self.fresh()
                r = self.go(script, **{how: "1"})
                self.assertEqual(r.returncode, 1)
                self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=staging-not-recorded see=\S+\n$")
                self.assertEqual((self.read("calls"), self.left()), ("", ["venv"]))
                self.assertFalse((self.config_dir / "keepawake.staging").exists())

    def test_a_rollback_stopped_at_any_rename_ends_with_the_old_environment_and_one_blocked_line(self):
        bad = {"FAIL_UNDER": f"{self.root / 'venv'}/"}
        for how in ("KILL_AT_MV", "FAIL_AT_MV"):
            for step in ("3", "4", "5", "6", "7"):
                with self.subTest(how=how, step=step):
                    script = self.fresh()
                    r = self.go(script, **bad, **{how: step})
                    self.assertNotEqual(r.returncode, 0)
                    self.assertEqual(self.read("ran"), "")
                    (self.root / "mv-count").unlink(missing_ok=True)
                    for _ in range(2):
                        r = self.go(script, **bad)
                        self.assertEqual(r.returncode, 1)
                        lines = r.stdout.splitlines()
                        self.assertEqual(len(lines), 1, lines)
                        self.assertRegex(lines[0], r" repair outcome=blocked reason=(in-place-command-does-not-run see=|backoff last=)")
                        self.assertTrue((self.venv / "old-file").exists())
                        self.assertEqual(list(self.root.glob("venv.old*")), [])
                        # (A journal temporary file a killed run left goes at the next rebuild.)
                        self.assertEqual(([n for n in self.left() if ".tmp." not in n], self.journal()),
                                         (["venv", "venv.switching"], "restored\n"))
                    self.assertEqual(self.read("ran"), "")
                    self.assertTrue(self.wheel.is_file())
                    # Once the new one can run in place, the next run gets there.
                    self.expire_backoff()
                    r = self.go(script)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_a_repair_that_started_before_uninstall_neither_switches_nor_starts(self):
        script = self.old_venv()
        run = subprocess.Popen([str(script)], env={**self.env, "PIP_SLEEP": "2"},
                               stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.pip_calls() and time.time() < deadline:
            time.sleep(0.05)
        with mock.patch.dict(os.environ, self.env, clear=True):
            keepalive.disable_repair()
        out, _ = run.communicate(timeout=30)
        self.assertEqual((run.returncode, out), (0, NOT_ENABLED))
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(self.left(), ["venv"])
        self.assertEqual(self.read("ran"), "")
        self.assertFalse((self.config_dir / "keepawake.enabled").exists())

    def held(self, name: str) -> bool:
        fd = os.open(str(self.config_dir / name), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(fd)
        return False

    def test_uninstall_waits_for_a_start_already_under_way_and_none_follows_it(self):
        self.put_listener()
        script = self.render()
        run = subprocess.Popen([str(script)], env={**self.env, "RUN_SLEEP": "2"},
                               stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.held("keepawake.switch") and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.read("ran"), "")
        with mock.patch.dict(os.environ, self.env, clear=True):
            keepalive.disable_repair()
        # The start that held the lock had finished by the time the marker went.
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        run.communicate(timeout=30)
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, NOT_ENABLED))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_uninstall_does_not_take_a_lock_a_live_run_holds_and_still_removes_the_marker(self):
        self.put_listener()
        script = self.render()
        fd = os.open(str(self.config_dir / "keepawake.switch"), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(keepalive, "SWITCH_WAIT_S", 0.3), contextlib.redirect_stdout(out):
            keepalive.disable_repair()
        self.assertIn("NOTE keepalive: a run still held", out.getvalue())
        self.assertFalse((self.config_dir / "keepawake.enabled").exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout, self.read("ran")), (0, NOT_ENABLED, ""))

    def test_a_repair_that_failed_is_not_tried_again_until_the_backoff_is_over(self):
        script = self.old_venv()
        r = self.go(script, PIP_FAILS="1")
        self.assertIn("repair outcome=blocked reason=pip-install see=", r.stdout)
        calls = self.read("calls")
        r = self.go(script)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, rf"^\S+ repair outcome=blocked reason=backoff last=pip-install "
                                   rf"retry-after={keepalive.BACKOFF_MIN}m\n$")
        self.assertEqual((self.read("calls"), self.read("ran")), (calls, ""))
        self.expire_backoff()
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertFalse((self.config_dir / "keepawake.failed").exists())

    def test_a_probe_that_hangs_is_cut_off_counts_as_not_running_and_frees_the_lock(self):
        self.put_listener()
        self.probe_timeout = 1
        script = self.render()
        began = time.time()
        r = self.go(script, PROBE_SLEEP="60")
        self.assertLess(time.time() - began, 30)
        # The hung command counts as not running, so it is reinstalled; the new one answers.
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=reinstalled wheel=\S+\n$")
        self.assertEqual((len(self.pip_calls()), self.read("ran")), (1, "keepalive keepawake\n"))
        self.assertFalse(self.held("keepawake.lock") or self.held("keepawake.switch"))

    def test_a_recorded_wheelhouse_that_is_gone_is_refused(self):
        script = self.render()
        self.reqs.unlink()
        r = self.go(script)
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=refused reason=wheelhouse-missing", r.stdout)
        self.assertEqual((self.pip_calls(), self.read("ran")), ([], ""))

    def test_the_script_holds_its_paths_as_shell_words(self):
        self.wheel = self.wheel.with_name("ag2 sparrow.whl")
        self.wheel.write_bytes(WHEEL_BYTES)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WHEEL={shlex.quote(str(self.wheel))}\n", (self.root / "keepawake.sh").read_text())


def make_wheel(directory: Path, name: str, version: str, requires=(), console=False) -> Path:
    """A pure-Python wheel pip installs; with `console`, it carries the listener's command."""
    info = f"{name}-{version}.dist-info"
    files = {f"{name}/__init__.py": (
        "import os, sys\n\n\ndef main():\n    if sys.argv[1:] == ['--help']:\n        return 0\n"
        "    with open(os.environ['RAN'], 'a') as fh:\n        fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "    return 0\n"),
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        + "".join(f"Requires-Dist: {r}\n" for r in requires),
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    if console:
        files[f"{info}/entry_points.txt"] = f"[console_scripts]\nag2-sparrow-hatch = {name}:main\n"
    files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*files, f"{info}/RECORD"])
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    return wheel


class RealPip(Host):
    """The script with a real venv and a real pip, against wheels made here; no network."""

    def setUp(self):
        super().setUp()
        if not (importlib.util.find_spec("pip") and importlib.util.find_spec("ensurepip")):
            # Under CI a missing pip fails; these are the only tests that run the real one.
            (self.fail if CI else self.skipTest)("needs pip and a venv with pip")
        self.source = self.root / "index"
        self.source.mkdir()
        make_wheel(self.source, "demo_dep", "1.0")
        self.wheel = make_wheel(self.wheel.parent, "demo_listener", "1.0", ["demo_dep==1.0"], console=True)
        self.venv = self.root / "venv"
        self.command = self.venv / "bin" / "ag2-sparrow-hatch"
        self.config_dir.mkdir(parents=True)
        (self.config_dir / "config").write_text("")
        (self.config_dir / "keepawake.enabled").write_text("")
        (self.venv / "old-file").parent.mkdir()
        (self.venv / "old-file").write_text("")
        self.house = self.config_dir / "keepawake.wheels"
        # pip download at install time reads the index its environment names: here, a directory.
        fetch = {**self.env, "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(self.source)}
        with mock.patch.dict(os.environ, fetch, clear=True):
            self.assertEqual(keepalive.build_wheelhouse(str(self.wheel), keepalive.file_sha256(self.wheel)), "")
        cfg = {"REPLY_COMMAND": str(self.command), "SPARROW_PYTHON": str(self.venv / "bin" / "python"),
               "KEEPAWAKE_WHEEL": str(self.wheel), "KEEPAWAKE_WHEEL_SHA256": keepalive.file_sha256(self.wheel),
               "KEEPALIVE_LOG": str(self.root / "keepalive.log"), "STATE_DIR": str(self.root / "state")}
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(sys, "prefix", str(self.venv)):
            self.script = executable(self.root / "keepawake.sh", keepalive.render_repair(cfg))

    def go(self, **extra):
        return subprocess.run([str(self.script)], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=300)

    def refused(self, r):
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=pip-install see=\S+\n$")
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "")

    def test_the_wheelhouse_holds_the_wheel_and_its_dependency_each_by_sha256(self):
        self.assertEqual(sorted(p.name for p in self.house.iterdir()),
                         ["demo_dep-1.0-py3-none-any.whl", "demo_listener-1.0-py3-none-any.whl"])
        self.assertEqual(self.reqs.read_text(), "".join(
            f"{name}==1.0 --hash=sha256:{keepalive.file_sha256(self.house / wheel)}\n"
            for name, wheel in (("demo-dep", "demo_dep-1.0-py3-none-any.whl"),
                                ("demo-listener", "demo_listener-1.0-py3-none-any.whl"))))

    def test_the_reinstalled_command_names_the_final_path_and_runs(self):
        r = self.go()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr + self.read("state/hatch-keepalive-repair.log"))
        self.assertRegex(r.stdout, r"^\S+ repair outcome=reinstalled wheel=\S+\n$")
        launcher = self.command.read_text()
        self.assertIn(str(self.venv / "bin" / "python"), launcher.split("\n", 3)[0] + launcher.split("\n", 3)[1])
        self.assertNotIn("venv.new.", launcher)
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertFalse((self.venv / "old-file").exists())

    def test_a_dependency_wheel_whose_bytes_changed_is_refused(self):
        with (self.house / "demo_dep-1.0-py3-none-any.whl").open("ab") as fh:
            fh.write(b"\n")
        self.refused(self.go())

    def test_a_dependency_offered_only_by_a_configured_index_is_refused(self):
        # The wheelhouse lacks the dependency; the environment and a pip config file both name
        # a place that has the very same wheel. Neither is read.
        (self.house / "demo_dep-1.0-py3-none-any.whl").unlink()
        conf = self.root / "pip.conf"
        conf.write_text(f"[global]\nfind-links = {self.source}\n")
        for env in ({"PIP_CONFIG_FILE": str(conf)}, {"PIP_FIND_LINKS": str(self.source)},
                    {"PIP_EXTRA_INDEX_URL": f"file://{self.source}", "PIP_NO_INDEX": "0"}):
            with self.subTest(env=sorted(env)):
                (self.config_dir / "keepawake.failed").unlink(missing_ok=True)
                self.refused(self.go(**env))

    def test_another_build_of_a_dependency_is_refused_wherever_it_comes_from(self):
        # Same name and version, other bytes, in the wheelhouse itself: its sha256 is not the recorded one.
        other = self.root / "other"
        other.mkdir()
        make_wheel(other, "demo_dep", "1.0", ["demo_listener"])
        shutil.copy(other / "demo_dep-1.0-py3-none-any.whl", self.house)
        self.refused(self.go())

    def test_a_dependency_there_only_as_a_source_archive_is_refused(self):
        (self.house / "demo_dep-1.0-py3-none-any.whl").unlink()
        sdist = self.house / "demo_dep-1.0.tar.gz"
        with tarfile.open(sdist, "w:gz") as archive:
            setup = self.root / "setup.py"
            setup.write_text("from setuptools import setup\nsetup(name='demo_dep', version='1.0')\n")
            archive.add(setup, "demo_dep-1.0/setup.py")
        self.reqs.write_text(self.reqs.read_text().replace(
            self.reqs.read_text().splitlines()[0],
            f"demo-dep==1.0 --hash=sha256:{keepalive.file_sha256(sdist)}"))
        self.refused(self.go())
        # pip never opened the archive: to it there was no such distribution at all.
        said = self.read("state/hatch-keepalive-repair.log")
        self.assertIn("No matching distribution found for demo-dep==1.0", said)
        self.assertNotIn("setup.py", said)
        self.assertNotIn("build", said.lower())


if __name__ == "__main__":
    unittest.main()
