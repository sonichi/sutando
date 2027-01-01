#!/usr/bin/env python3
"""scripts/sutando-config.sh hands Python a checkout path it can open: Git Bash spells it /c/...,
which a native Windows Python can't."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "sutando-config.sh"
sys.path.insert(0, str(REPO / "src"))

import util_paths  # noqa: E402

WINDOWS = sys.platform == "win32"


def _run(bash, command, env, script=SCRIPT):
    # From another folder: inside the checkout Python would find `src` by itself.
    return subprocess.run([bash, str(script), command], env=env, capture_output=True, text=True, timeout=60,
                          cwd=tempfile.gettempdir())


class PythonRoot(unittest.TestCase):
    @unittest.skipIf(WINDOWS, "the live test below covers Git Bash")
    def test_every_inline_program_gets_the_converted_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("cygpath", 'printf "X:/native"'), ("python", 'printf "%s\\n" "$@"')):
                stub = Path(tmp) / name
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{os.environ['PATH']}", SUTANDO_PY=f"{tmp}/python")
            for command in ("workspace", "host-label", "launch-route", "vault-enabled"):
                with self.subTest(command=command):
                    sent = _run("bash", command, env).stdout
                    self.assertIn("X:/native", sent)
                    self.assertNotIn(str(REPO), sent)

    @unittest.skipIf(WINDOWS, "a symlink needs a permission there")
    def test_a_folder_name_with_an_apostrophe_or_a_backslash_works_from_another_folder(self):
        env = dict(os.environ, SUTANDO_PY=sys.executable)
        with tempfile.TemporaryDirectory() as tmp:
            for name, command, start in ((n, *c) for n in ("O'Neil's code", r"back\Users\new")
                                         for c in (("workspace", "/"), ("launch-route", "p"), ("dump", "{"))):
                checkout = Path(tmp) / name
                if not checkout.is_symlink():
                    checkout.symlink_to(REPO)
                with self.subTest(command=command, name=name):
                    out = _run("bash", command, env, checkout / "scripts" / "sutando-config.sh")
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertTrue(out.stdout.startswith(start), out.stdout)

    @unittest.skipIf(WINDOWS, "Git Bash has its own cygpath")
    def test_a_cygpath_that_fails_stops_no_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "cygpath"
            stub.write_text("#!/bin/sh\nexit 1\n")
            stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{os.environ['PATH']}", SUTANDO_PY=sys.executable)
            for command in ("subdirs", "workspace"):
                out = _run("bash", command, env)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertTrue(out.stdout)

    def test_no_inline_program_names_the_shell_spelling(self):
        self.assertNotIn("'$REPO_ROOT'", SCRIPT.read_text(encoding="utf-8"))

    def test_no_inline_program_asks_whether_a_process_lives_by_signalling_it(self):
        # On Windows os.kill(pid, 0) is a console event and, before Python 3.13, may end the process.
        self.assertNotIn("os.kill(vpid", SCRIPT.read_text(encoding="utf-8"))
        self.assertNotIn("os.kill(cpid", SCRIPT.read_text(encoding="utf-8"))

    @unittest.skipUnless(WINDOWS, "needs Git Bash")
    def test_git_bash_and_python_agree_on_the_host_label(self):
        git = shutil.which("git")
        found = [up / "bin" / "bash.exe" for up in Path(git).resolve().parents[1:3]] if git else []
        bash = next((str(p) for p in found if p.is_file()), None)
        if bash is None:
            self.skipTest("Git for Windows is not installed")
        out = _run(bash, "host-label", dict(os.environ, SUTANDO_PY=sys.executable))
        self.assertEqual((out.returncode, out.stdout), (0, util_paths.host_label()), out.stderr)


if __name__ == "__main__":
    unittest.main()
