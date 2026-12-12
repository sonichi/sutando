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
# `mv` that on its n-th call kills the script calling it, fails, or empties what it moves.
KILLING_MV = """#!/bin/sh
n=$(($(cat "$MV_COUNT" 2>/dev/null || echo 0) + 1))
echo "$n" >"$MV_COUNT"
if [ "$n" = "${KILL_AT_MV:-0}" ]; then
  kill -9 "$PPID"
  exit 1
fi
[ "$n" = "${FAIL_AT_MV:-0}" ] && exit 1
[ "$n" = "${TRUNCATE_AT_MV:-0}" ] && : >"$1"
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
        path = f"{self.root / 'stubs'}:/usr/bin:/bin"
        if not shutil.which("flock", path=path):
            executable(self.root / "stubs" / "flock", FLOCK)
        self.env = {"HOME": str(self.home), "PATH": path,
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
        self.assertIn("repair outcome=blocked reason=pip-install see=", r.stdout)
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
        self.assertIn("", outs)
        self.assertEqual(len(self.pip_calls()), 1)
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
        self.assertEqual((self.read("ran"), self.read("mv-count")), ("", ""))

    def fresh(self) -> Path:
        for name in ("calls", "ran", "mv-count", "venv.switching"):
            (self.root / name).unlink(missing_ok=True)
        for made in self.root.glob("venv*"):
            shutil.rmtree(made, ignore_errors=True)
        return self.old_venv()

    def journal(self) -> str:
        return self.read("venv.switching")

    # The script's renames, in order: 1 the journal, 2 the old environment aside, 3 the new one
    # in; and when the new one does not run in place: 4 it back out, 5 the old one in, 6 the journal.
    def test_a_journal_that_cannot_be_written_leaves_the_environment_untouched(self):
        for how in ("FAIL_AT_MV", "TRUNCATE_AT_MV", "KILL_AT_MV", "in-the-way"):
            with self.subTest(how=how):
                script = self.fresh()
                if how == "in-the-way":
                    (self.root / "venv.switching").mkdir()
                    r = self.go(script)
                else:
                    r = self.go(script, **{how: "1"})
                if how == "KILL_AT_MV":
                    self.assertEqual(r.returncode, -signal.SIGKILL)
                else:
                    self.assertEqual(r.returncode, 1)
                    self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=journal-not-written see=\S+\n$")
                    self.assertEqual([p.name for p in self.root.glob("venv.new.*")], [])
                # Nothing moved: the one rename tried was the journal's own.
                self.assertEqual(self.read("mv-count").strip(), "1")
                self.assertTrue((self.venv / "old-file").exists())
                self.assertFalse((self.root / "venv.old").exists())
                self.assertEqual(self.read("ran"), "")
                if how == "in-the-way":
                    shutil.rmtree(self.root / "venv.switching")
                else:
                    self.assertFalse((self.root / "venv.switching").exists())
                (self.root / "mv-count").unlink()
                r = self.go(script)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual((self.left(), self.read("ran")), (["venv"], "keepalive keepawake\n"))

    def test_a_switch_stopped_at_either_rename_is_finished_by_the_next_run(self):
        for how in ("KILL_AT_MV", "FAIL_AT_MV"):
            for step in ("2", "3"):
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
                    self.assertEqual(len(self.pip_calls()), 1)
                    # The command ran in place, and only then did the backup and the journal go.
                    self.assertEqual(self.left(), ["venv"])
                    self.assertFalse((self.venv / "old-file").exists())
                    self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_new_environment_that_does_not_run_in_place_gives_way_to_the_old_one(self):
        script = self.old_venv()
        bad = {"FAIL_UNDER": f"{self.venv}/"}
        r = self.go(script, **bad)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^\S+ repair outcome=blocked reason=command-still-missing see=\S+\n$")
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

    def test_a_restore_keeps_the_backup_until_the_restored_command_has_run(self):
        # A journal naming a new environment that does not run, beside a backup that does.
        script = self.render(venv=True)
        new = self.root / "venv.new.1"
        executable(new / "bin" / "ag2-sparrow-hatch", "#!/bin/sh\nexit 1\n")
        executable(self.root / "venv.old" / "bin" / "ag2-sparrow-hatch", LISTENER)
        (self.root / "venv.switching").write_text(f"{new}\n")
        r = self.go(script)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual((self.left(), self.pip_calls()), (["venv"], []))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")

    def test_a_rollback_stopped_at_any_rename_ends_with_the_old_environment_and_one_blocked_line(self):
        bad = {"FAIL_UNDER": f"{self.root / 'venv'}/"}
        for how in ("KILL_AT_MV", "FAIL_AT_MV"):
            for step in ("2", "3", "4", "5", "6"):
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
                        self.assertRegex(lines[0], r" repair outcome=blocked reason=command-still-missing see=")
                        self.assertTrue((self.venv / "old-file").exists())
                        self.assertEqual((self.left(), self.journal()),
                                         (["venv", "venv.switching"], "restored\n"))
                    self.assertEqual(self.read("ran"), "")
                    self.assertTrue(self.wheel.is_file())
                    # Once the new one can run in place, the next run gets there.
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

    def test_the_script_holds_its_paths_as_shell_words(self):
        self.wheel = self.wheel.with_name("ag2 sparrow.whl")
        self.wheel.write_bytes(WHEEL_BYTES)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WHEEL={shlex.quote(str(self.wheel))}\n", (self.root / "keepawake.sh").read_text())


if __name__ == "__main__":
    unittest.main()
