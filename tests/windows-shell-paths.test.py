#!/usr/bin/env python3
"""The shell helpers under Git Bash: one socket spelling, native paths, no CRLF; every other host as before.

Bash keeps an inherited $OSTYPE, so Git Bash is imitated with a stand-in cygpath."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import hermetic_env
from _helpers.temp_cleanup import CALLER_TEMP

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import tmux_probe  # noqa: E402
from host_bash import bash_exe  # noqa: E402

HOSTS = ("darwin24", "linux-gnu")


@unittest.skipIf(sys.platform == "win32", "imitates Git Bash; see OnWindows")
class Imitated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        cygpath = self.bin / "cygpath"
        cygpath.write_text('#!/bin/sh\ncase "$1" in -m|-u) ;; *) exit 1 ;; esac\nprintf "%s" "$2" | sed "/\\\\.sock$/s|^/tmp/|C:/Temp/|"\n')
        cygpath.chmod(0o755)

    def bash(self, ostype, *argv, **env):
        full = hermetic_env(OSTYPE=ostype, **env)
        full["PATH"] = f"{self.bin}{os.pathsep}{full.get('PATH', os.defpath)}"
        return subprocess.run(["bash", *argv], capture_output=True, text=True, env=full, timeout=60)

    def config(self, ostype, *args, **env):
        done = self.bash(ostype, str(REPO / "scripts/sutando-config.sh"), *args, **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_the_socket_has_the_native_spelling_only_under_git_bash(self):
        self.assertEqual(self.config("msys", "tmux-socket"), "C:/Temp/sutando-tmux.sock")
        self.assertEqual(self.config("msys", "tmux-socket", SUTANDO_TMUX_SOCKET="/tmp/x.sock"), "C:/Temp/x.sock")
        for host in HOSTS:
            self.assertEqual(self.config(host, "tmux-socket"), "/tmp/sutando-tmux.sock")

    def test_the_runtime_answer_names_the_same_socket(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as home:
            for host, said in (("msys", "C:/Temp/sutando-tmux.sock"), ("darwin24", "/tmp/sutando-tmux.sock")):
                # Told it is a Mac, the script refuses Linux's own python3 as Apple's placeholder.
                answer = self.config(host, "runtime", HOME=home, SUTANDO_RUN_DIR=f"{home}/run", SUTANDO_PY=sys.executable)
                self.assertEqual(json.loads(answer)["socket"], said, host)

    def test_the_run_folder_under_git_bash_is_the_portable_one(self):
        self.assertTrue(self.config("msys", "run-dir").endswith("/.sutando/run"))
        self.assertEqual(self.config("msys", "run-dir", SUTANDO_RUN_DIR="/x/run"), "/x/run")

    def test_a_drive_path_is_absolute_only_under_git_bash(self):
        ask = '. "$1"; sutando_core_working_dir'
        lib = str(REPO / "scripts/core-working-dir.sh")
        body = Path(lib).read_text()
        self.assertIn("sutando_core_working_dir", body)
        for host, refused in (("msys", False), *((h, True) for h in HOSTS)):
            done = self.bash(host, "-c", ask, "x", lib, SUTANDO_CLAUDE_WORKING_DIR="C:/nowhere/here")
            self.assertEqual("must be an absolute path" in done.stderr, refused, (host, done.stderr))

    def test_only_the_first_line_of_the_version_counts_under_git_bash(self):
        script = ('. "$1"\n'
                  'faketmux() { if [ "$1" = -V ]; then printf "tmux 3.5a\\r\\nother 1.0\\n"; else echo 3.5a; fi; }\n'
                  '_sutando_tmux_probe faketmux /tmp/x.sock; echo $?\n')
        guard = str(REPO / "src/agent/tmux-socket-guard.sh")
        self.assertEqual(self.bash("msys", "-c", script, "x", guard).stdout.strip(), "0")
        for host in HOSTS:
            self.assertEqual(self.bash(host, "-c", script, "x", guard).stdout.strip(), "2")


@unittest.skipUnless(sys.platform == "win32" and os.path.isfile(bash_exe()), "Windows with Git Bash")
class OnWindows(unittest.TestCase):
    def config(self, *args, env=None):
        done = subprocess.run([bash_exe(), (REPO / "scripts/sutando-config.sh").as_posix(), *args],
                              capture_output=True, env=env or hermetic_env(), timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.decode("utf-8")

    def test_bash_and_python_name_the_same_socket(self):
        # The test helpers may have moved the temp folder: ask both with the caller's own. The texts must be
        # equal, since the multiplexer takes two spellings of one folder for two servers.
        env = hermetic_env()
        env.pop("TMPDIR", None)
        env.update(TEMP=CALLER_TEMP, TMP=CALLER_TEMP)
        said = self.config("tmux-socket", env=env)
        self.assertRegex(said, r"^[A-Za-z]:/.*/sutando-tmux\.sock$")
        ask = "import sys; sys.path.insert(0, sys.argv[1]); import tmux_probe; print(tmux_probe.default_socket())"
        done = subprocess.run([sys.executable, "-X", "utf8", "-c", ask, str(REPO / "src")],
                              capture_output=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.decode("utf-8").strip(), said.strip())

    def test_answers_hold_no_carriage_return(self):
        for args in (("workspace",), ("host-label",), ("python-bin",), ("run-dir",)):
            with self.subTest(args):
                said = self.config(*args)
                self.assertTrue(said.strip())
                self.assertNotIn("\r", said)


if __name__ == "__main__":
    unittest.main()
