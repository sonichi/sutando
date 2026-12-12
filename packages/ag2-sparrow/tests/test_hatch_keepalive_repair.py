#!/usr/bin/env python3
"""The Hatch keepalive's reinstall: `install --wheel W --wheel-sha256 S` records a pinned wheel and
schedules a script under the home directory. When the listener's command or package is gone, that
script reinstalls the wheel only while its sha256 is the recorded one, then runs keepawake. The
script runs under a real sh with a stub Python, pip, timeout and listener command."""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shlex
import stat
import subprocess
import sys
import tempfile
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

# `-c` passes while the package marker exists; a pip install puts the package and command back.
FAKE_PYTHON = """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
case "$1" in
  -c) [ -f "$ROOT/pkg" ]; exit $? ;;
esac
case "$*" in
  *"pip install"*)
    [ "${PIP_FAILS:-0}" = 1 ] && exit 1
    : >"$ROOT/pkg"
    mkdir -p "$ROOT/bin"
    printf '#!/bin/sh\\nprintf "%%s\\\\n" "$*" >>"$RAN"\\n' >"$ROOT/bin/ag2-sparrow-hatch"
    chmod 755 "$ROOT/bin/ag2-sparrow-hatch" ;;
esac
exit 0
"""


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
        self.command = self.root / "bin" / "ag2-sparrow-hatch"
        self.python = executable(self.root / "py" / "python3", FAKE_PYTHON)
        executable(self.root / "stubs" / "timeout", '#!/bin/sh\nshift\nexec "$@"\n')
        self.env = {"HOME": str(self.home), "PATH": f"{self.root / 'stubs'}:/usr/bin:/bin",
                    "ROOT": str(self.root), "CALLS": str(self.root / "calls"),
                    "RAN": str(self.root / "ran")}

    def put_listener(self):
        (self.root / "pkg").write_text("")
        executable(self.command, '#!/bin/sh\nprintf "%s\\n" "$*" >>"$RAN"\n')

    def read(self, name: str) -> str:
        path = self.root / name
        return path.read_text() if path.exists() else ""


class Install(Host):
    def install(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(hatch_cli, "find_reply_command", lambda: str(self.command)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = hatch_cli.main(["install", "--mxid", AGENT, "--no-service", "--no-start", *flags])
        return rc, out.getvalue(), err.getvalue()

    def script(self) -> Path:
        return self.home / ".config" / "ag2-sparrow-hatch" / keepalive.REPAIR_NAME

    def config(self) -> dict:
        return hatch_cli.read_config(self.home / ".config" / "ag2-sparrow-hatch" / "config")

    def test_a_pinned_wheel_schedules_the_script_under_the_home_directory(self):
        self.put_listener()
        rc, out, err = self.install("--wheel", str(self.wheel), "--wheel-sha256", PIN)
        self.assertEqual(rc, 0, err)
        script = self.script()
        self.assertIn(f"REQUIRED keepalive: sparrow-keepawake every 15 minutes: {script} "
                      "(register it through your scheduler)", out)
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)
        text = script.read_text()
        self.assertIn(f"WHEEL={self.wheel}\n", text)
        self.assertIn(f"PIN={PIN}\n", text)
        self.assertTrue(text.rstrip().endswith(
            f"exec timeout 120 {self.command} keepalive keepawake"), text[-200:])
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
        rc, out, err = self.install("--wheel", str(self.wheel), "--wheel-sha256", PIN)
        self.assertEqual(rc, 2)
        self.assertIn(f"not the pinned {PIN}; nothing was installed", err)
        self.assertFalse((self.home / ".config").exists())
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


class Run(Host):
    def run_script(self, venv: bool = False, **extra):
        cfg = {"REPLY_COMMAND": str(self.command), "SPARROW_PYTHON": str(self.python),
               "KEEPAWAKE_WHEEL": str(self.wheel), "KEEPAWAKE_WHEEL_SHA256": PIN,
               "KEEPALIVE_LOG": str(self.root / "keepalive.log"), "STATE_DIR": str(self.root / "state")}
        prefix = str(self.root / "venv") if venv else sys.base_prefix
        with mock.patch.object(sys, "prefix", prefix), \
                mock.patch.object(sys, "_base_executable", str(self.python), create=True):
            text = keepalive.render_repair(cfg)
        script = executable(self.root / "keepawake.sh", text)
        return subprocess.run([str(script)], env={**self.env, **extra}, capture_output=True,
                              text=True, timeout=60)

    def test_a_missing_command_is_reinstalled_from_the_pinned_wheel_and_keepawake_runs(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        pip = [line for line in self.read("calls").splitlines() if "pip install" in line]
        self.assertEqual(len(pip), 2, pip)
        self.assertIn(f"--force-reinstall --no-deps {self.wheel}", pip[0])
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
        self.assertNotIn("pip", self.read("calls"))
        self.assertEqual(self.read("ran"), "")
        self.assertIn("reason=wheel-sha256-mismatch", self.read("keepalive.log"))

    def test_a_missing_wheel_is_refused(self):
        self.wheel.unlink()
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=refused reason=wheel-missing", r.stdout)
        self.assertEqual((self.read("ran"), "pip" in self.read("calls")), ("", False))

    def test_a_listener_that_is_there_is_not_reinstalled(self):
        self.put_listener()
        r = self.run_script()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertNotIn("pip", self.read("calls"))
        self.assertEqual(self.read("ran"), "keepalive keepawake\n")
        self.assertEqual(self.read("keepalive.log"), "")

    def test_a_command_whose_package_is_gone_is_reinstalled_too(self):
        self.put_listener()
        (self.root / "pkg").unlink()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("repair outcome=reinstalled", r.stdout)

    def test_a_venv_install_gets_its_environment_back_before_pip(self):
        r = self.run_script(venv=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = [line for line in self.read("calls").splitlines() if not line.startswith("-c")]
        self.assertEqual(calls[0], f"-m venv {self.root / 'venv'}")
        self.assertIn("pip install", calls[1])

    def test_a_failed_pip_install_ends_the_run_without_starting_the_listener(self):
        r = self.run_script(PIP_FAILS="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("repair outcome=failed reason=pip-install see=", r.stdout)
        self.assertEqual(self.read("ran"), "")

    def test_the_script_holds_its_paths_as_shell_words(self):
        self.wheel = self.wheel.with_name("ag2 sparrow.whl")
        self.wheel.write_bytes(WHEEL_BYTES)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WHEEL={shlex.quote(str(self.wheel))}\n", (self.root / "keepawake.sh").read_text())


if __name__ == "__main__":
    unittest.main()
