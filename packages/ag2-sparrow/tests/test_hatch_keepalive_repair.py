#!/usr/bin/env python3
"""The Hatch keepalive's reinstall: `install --wheel W --wheel-sha256 S` records a pinned wheel and
schedules a script under the home directory. When the listener's command no longer runs, that
script reinstalls the wheel only while its sha256 is the recorded one, then runs keepawake. It does
nothing once the install is uninstalled or its config or token is gone, runs one at a time, and
builds a venv beside the old one before moving it into place. The script runs under a real sh
with a stub Python, pip, timeout and listener command."""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shlex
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow.adapters.hatch import cli as hatch_cli, keepalive  # noqa: E402

AGENT = "@agent-a:ag2.space"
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
    sleep "${PIP_SLEEP:-0}"
    printf '#!/bin/sh\\n[ "$1" = --help ] && exit "${PIP_BAD:-0}"\\nsleep "${RUN_SLEEP:-0}"\\nprintf "%%s\\\\n" "$*" >>"$RAN"\\n' >"$here/ag2-sparrow-hatch"
    chmod 755 "$here/ag2-sparrow-hatch" ;;
esac
exit 0
"""
LISTENER = '#!/bin/sh\n[ "$1" = --help ] && exit 0\nsleep "${RUN_SLEEP:-0}"\nprintf "%s\\n" "$*" >>"$RAN"\n'
# `mv` that kills the script calling it on its $KILL_AT_MV-th call, before moving anything.
KILLING_MV = """#!/bin/sh
n=$(($(cat "$MV_COUNT" 2>/dev/null || echo 0) + 1))
echo "$n" >"$MV_COUNT"
if [ "$n" = "${KILL_AT_MV:-0}" ]; then
  kill -9 "$PPID"
  exit 1
fi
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
        executable(self.root / "stubs" / "timeout", '#!/bin/sh\nshift\nexec "$@"\n')
        executable(self.root / "stubs" / "mv", KILLING_MV)
        self.env = {"HOME": str(self.home), "PATH": f"{self.root / 'stubs'}:/usr/bin:/bin",
                    "CALLS": str(self.root / "calls"), "RAN": str(self.root / "ran"),
                    "MV_COUNT": str(self.root / "mv-count")}

    def put_listener(self):
        executable(self.command, LISTENER)

    def read(self, name: str) -> str:
        path = self.root / name
        return path.read_text() if path.exists() else ""

    def pip_calls(self) -> list:
        return [line for line in self.read("calls").splitlines() if "pip install" in line]


class Install(Host):
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(hatch_cli, "find_reply_command", lambda: str(self.command)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = hatch_cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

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
        self.assertIn(f"TOKEN={self.token}\n", text)
        self.assertTrue(text.endswith(f"\ntimeout 120 {self.command} keepalive keepawake\n"), text[-200:])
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
        self.config_dir = self.home / ".config" / "ag2-sparrow-hatch"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "config").write_text("")
        (self.config_dir / "keepawake.enabled").write_text("")
        with mock.patch.dict(os.environ, self.env, clear=True), \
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
        self.assertEqual(len(pip), 2, pip)
        self.assertTrue(pip[0].endswith(f"--force-reinstall --no-deps {self.wheel}"), pip[0])
        self.assertTrue(pip[1].endswith(f"--disable-pip-version-check {self.wheel}"), pip[1])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        self.assertTrue((self.root / "state" / "hatch-keepalive-repair.log").is_file())
        line = r.stdout.strip()
        self.assertRegex(line, rf"^\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ repair outcome=reinstalled "
                               rf"wheel={self.wheel}$")
        self.assertEqual(self.read("keepalive.log").strip(), line)
        # The repair line is not a keepawake line: the health row is timed from keepawake's own.
        self.assertIsNone(keepalive.last_keepawake(self.root / "keepalive.log"))
        self.assertFalse((self.config_dir / "keepawake.lock").exists())

    def test_a_wheel_whose_sha256_changed_is_not_installed_and_the_line_says_why(self):
        self.wheel.write_bytes(WHEEL_BYTES + b"!")
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"repair outcome=refused reason=wheel-sha256-mismatch wheel={self.wheel}", r.stdout)
        self.assertEqual((self.pip_calls(), self.read("ran")), ([], ""))
        self.assertIn("reason=wheel-sha256-mismatch", self.read("keepalive.log"))
        self.assertFalse((self.config_dir / "keepawake.lock").exists())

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
        self.assertTrue(calls[1].endswith(f"--disable-pip-version-check {self.wheel}"), calls[1])
        self.assertEqual(len(calls), 2)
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
        self.assertIn("repair outcome=failed reason=pip-install see=", r.stdout)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "")

    def test_two_runs_at_once_install_once_and_the_second_exits_quietly(self):
        script = self.render(venv=True)
        env = {**self.env, "PIP_SLEEP": "2"}
        first = subprocess.Popen([str(script)], env=env, stdout=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not self.pip_calls() and time.time() < deadline:
            time.sleep(0.05)
        second = subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "", ""))
        out, _ = first.communicate(timeout=30)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(out.count("repair outcome=reinstalled"), 1)
        self.assertEqual(len([c for c in self.read("calls").splitlines() if c.startswith("-m venv")]), 1)
        self.assertEqual(len(self.pip_calls()), 1)
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        self.assertFalse((self.config_dir / "keepawake.lock").exists())
        self.assertFalse((self.config_dir / "keepawake.switch").exists())

    def test_a_run_killed_mid_install_leaves_no_half_environment_and_the_next_run_finishes(self):
        script = self.render(venv=True)
        first = subprocess.Popen([str(script)], env={**self.env, "PIP_SLEEP": "30"},
                                 stdout=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 10
        while not self.pip_calls() and time.time() < deadline:
            time.sleep(0.05)
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        # Killed while pip filled the new environment: the real one was never touched.
        self.assertFalse(self.venv.exists())
        self.assertTrue((self.config_dir / "keepawake.lock" / "pid").exists())
        r = subprocess.run([str(script)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("repair outcome=reinstalled", r.stdout)
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_lock_with_no_holder_recorded_is_left_alone_until_it_is_old(self):
        self.put_listener()
        script = self.render()
        lock = self.config_dir / "keepawake.lock"
        lock.mkdir()
        r = subprocess.run([str(script)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout, self.read("ran")), (0, "", ""))
        old = time.time() - (keepalive.LOCK_STALE_MIN + 5) * 60
        os.utime(lock, (old, old))
        r = subprocess.run([str(script)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, self.read("ran")), (0, "keepalive keepawake\n"))

    def old_venv(self) -> Path:
        script = self.render(venv=True)
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "old-file").write_text("")
        return script

    def go(self, script, **extra):
        return subprocess.run([str(script)], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=60)

    def test_a_new_environment_whose_command_does_not_run_never_replaces_the_old_one(self):
        r = self.go(self.old_venv(), PIP_BAD="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=failed reason=new-command-does-not-run", r.stdout)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual((self.read("ran"), self.read("mv-count")), ("", ""))

    def test_a_kill_before_the_old_environment_moves_leaves_it_in_place(self):
        script = self.old_venv()
        r = self.go(script, KILL_AT_MV="1")
        self.assertEqual(r.returncode, -signal.SIGKILL)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(self.read("ran"), "")
        r = self.go(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_kill_between_the_two_renames_is_finished_by_the_next_run_with_the_checked_one(self):
        script = self.old_venv()
        r = self.go(script, KILL_AT_MV="2")
        self.assertEqual(r.returncode, -signal.SIGKILL)
        # Neither is in place, and both are kept: the old one and the checked new one.
        self.assertFalse(self.venv.exists())
        self.assertTrue((self.root / "venv.old" / "old-file").exists())
        made = [p for p in self.root.glob("venv.new.*") if (p / ".verified").exists()]
        self.assertEqual(len(made), 1)
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(len(self.pip_calls()), 1)
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertTrue((self.venv / "bin" / "ag2-sparrow-hatch").exists())
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_kill_between_the_renames_with_no_checked_new_one_puts_the_old_one_back(self):
        script = self.old_venv()
        self.assertEqual(self.go(script, KILL_AT_MV="2").returncode, -signal.SIGKILL)
        for made in self.root.glob("venv.new.*"):
            (made / ".verified").unlink()
        r = self.go(script, PIP_FAILS="1")
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.venv / "old-file").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])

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
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "")
        for name in ("keepawake.lock", "keepawake.switch", "keepawake.enabled"):
            self.assertFalse((self.config_dir / name).exists(), name)

    def test_uninstall_waits_for_a_start_already_under_way_and_none_follows_it(self):
        self.put_listener()
        script = self.render()
        run = subprocess.Popen([str(script)], env={**self.env, "RUN_SLEEP": "2"},
                               stdout=subprocess.PIPE, text=True)
        switch = self.config_dir / "keepawake.switch" / "pid"
        deadline = time.time() + 10
        while not switch.exists() and time.time() < deadline:
            time.sleep(0.02)
        with mock.patch.dict(os.environ, self.env, clear=True):
            keepalive.disable_repair()
        # The start that held the lock had finished by the time the marker went.
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        run.communicate(timeout=30)
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, NOT_ENABLED))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_switch_lock_left_by_a_dead_run_is_taken_over_by_uninstall_and_by_a_run(self):
        self.put_listener()
        script = self.render()
        dead = subprocess.Popen(["true"])
        dead.wait()
        switch = self.config_dir / "keepawake.switch"
        switch.mkdir()
        (switch / "pid").write_text(f"{dead.pid}\n")
        r = self.go(script)
        self.assertEqual((r.returncode, self.read("ran")), (0, "keepalive keepawake\n"))
        switch.mkdir()
        (switch / "pid").write_text(f"{dead.pid}\n")
        with mock.patch.dict(os.environ, self.env, clear=True):
            keepalive.disable_repair()
        self.assertFalse((self.config_dir / "keepawake.enabled").exists())
        self.assertFalse(switch.exists())

    def test_a_switch_lock_with_no_pid_is_left_alone_while_fresh_and_recovered_once_old(self):
        self.put_listener()
        script = self.render()
        switch = self.config_dir / "keepawake.switch"
        switch.mkdir()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(keepalive, "SWITCH_WAIT_S", 0.3), contextlib.redirect_stdout(out):
            keepalive.disable_repair()
        # A holder that has not written its pid yet keeps its lock; the marker still goes.
        self.assertTrue(switch.is_dir())
        self.assertIn("NOTE keepalive: a run still held", out.getvalue())
        self.assertFalse((self.config_dir / "keepawake.enabled").exists())
        old = time.time() - (keepalive.LOCK_STALE_MIN + 1) * 60
        for taker in ("run", "uninstall"):
            (self.config_dir / "keepawake.enabled").write_text("")
            switch.mkdir(exist_ok=True)
            os.utime(switch, (old, old))
            if taker == "run":
                r = self.go(script)
                self.assertEqual((r.returncode, self.read("ran")), (0, "keepalive keepawake\n"))
            else:
                with mock.patch.dict(os.environ, self.env, clear=True):
                    keepalive.disable_repair()
                self.assertFalse((self.config_dir / "keepawake.enabled").exists())
            self.assertFalse(switch.exists(), taker)

    def test_a_new_environment_that_went_in_but_does_not_run_gives_way_to_the_old_one(self):
        script = self.old_venv()
        self.assertEqual(self.go(script, KILL_AT_MV="2").returncode, -signal.SIGKILL)
        for made in self.root.glob("venv.new.*"):
            executable(made / "bin" / "ag2-sparrow-hatch", "#!/bin/sh\nexit 1\n")
        r = self.go(script, PIP_FAILS="1")
        self.assertEqual(r.returncode, 1)
        lines = r.stdout.splitlines()
        self.assertRegex(lines[0], r" repair outcome=restored reason=new-command-does-not-run$")
        self.assertIn("repair outcome=failed reason=pip-install", lines[1])
        self.assertTrue((self.venv / "old-file").exists())
        self.assertFalse((self.venv / ".verified").exists())
        self.assertEqual(sorted(p.name for p in self.root.glob("venv*")), ["venv"])
        self.assertEqual(self.read("ran"), "")

    def test_the_script_holds_its_paths_as_shell_words(self):
        self.wheel = self.wheel.with_name("ag2 sparrow.whl")
        self.wheel.write_bytes(WHEEL_BYTES)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WHEEL={shlex.quote(str(self.wheel))}\n", (self.root / "keepawake.sh").read_text())


if __name__ == "__main__":
    unittest.main()
