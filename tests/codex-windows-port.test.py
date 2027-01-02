#!/usr/bin/env python3
"""The pane command's leading words, and the choice between the Codex screen and the app-server seat, on Windows."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
# ruff: noqa: E402 — imports follow the sys.path inserts below
sys.path.insert(0, str(REPO / "src"))
from host_bash import bash_exe

WINDOWS = sys.platform == "win32"


class PaneExecTests(unittest.TestCase):
    def words(self, bindir):
        script = ('. "$1/src/agent/host-proc.sh"; d="$2"; if sutando_host_windows; then d="$(cygpath -u "$d")"; fi; '
                  'PATH="$d:$PATH"; hash -r; sutando_pane_exec codex; '
                  'printf "%s\\n" "${SUTANDO_PANE_EXEC[@]}"')
        out = subprocess.run([bash_exe(), "-c", script, "words", REPO.as_posix(), Path(bindir).as_posix()],
                             capture_output=True, text=True, check=True)
        return out.stdout.split("\n")[:-1]

    def test_a_script_is_named_bare_on_posix_and_started_through_env_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "codex"
            cli.write_bytes(b"#!/bin/sh\nexit 0\n")
            cli.chmod(0o755)
            words = self.words(tmp)
            if not WINDOWS:
                self.assertEqual(words, ["codex"])
                return
            self.assertEqual(words[0], "--")
            self.assertRegex(words[1], r"^[A-Za-z]:/.*/env\.exe$")
            self.assertTrue(os.path.samefile(words[2], cli), words)
            self.assertRegex(words[2], r"^[A-Za-z]:/")

    @unittest.skipUnless(WINDOWS, "a native program is started by its path only on Windows")
    def test_a_native_program_is_started_by_its_own_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "codex.exe"
            exe.write_bytes(Path(sys.executable).read_bytes())
            words = self.words(tmp)
            self.assertEqual(words[0], "--")
            self.assertEqual(len(words), 2)
            self.assertRegex(words[1], r"^[A-Za-z]:/.*/codex\.exe$")
            self.assertTrue(os.path.samefile(words[1], exe))


class SeatChoiceOnWindowsTests(unittest.TestCase):
    """Each launcher's own resolution of CODEX_SEAT_ON, run with the host and the saved choice faked."""
    LAUNCHERS = ("src/agent/codex/cli/start-cli.sh",)

    def resolved(self, launcher, windows, env=None):
        text = (REPO / launcher).read_text(encoding="utf-8")
        start = text.index("unset CODEX_SEAT_ON\n")
        end = text.index("starting the Codex TUI", start)
        block = text[start:text.index("fi\n", end) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            (fake / "scripts").mkdir()
            (fake / "scripts" / "sutando-config.sh").write_bytes(b"printf 1\n")
            seat = fake / "src" / "agent" / "codex" / "app-server"
            seat.mkdir(parents=True)
            (seat / "seat-launch.sh").write_text("", encoding="utf-8")
            script = ("tmux_available() { return 0; }\n"
                      f"sutando_host_windows() {{ return {0 if windows else 1}; }}\n"
                      f"REPO='{fake.as_posix()}'\n" + block + 'printf "[%s]" "$CODEX_SEAT_ON"\n')
            environ = {k: v for k, v in os.environ.items() if k != "SUTANDO_CODEX_APP_SERVER"}
            if env is not None:
                environ["SUTANDO_CODEX_APP_SERVER"] = env
            run = subprocess.run([bash_exe(), "-c", script], capture_output=True, text=True, env=environ, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout, run.stderr

    def test_elsewhere_the_saved_choice_and_the_override_start_the_seat(self):
        for launcher in self.LAUNCHERS:
            for env in (None, "1"):
                with self.subTest(launcher=launcher, env=env):
                    self.assertEqual(self.resolved(launcher, False, env), ("[1]", ""))

    def test_on_windows_the_tui_starts_whatever_was_chosen_and_one_line_says_so(self):
        for launcher in self.LAUNCHERS:
            for env in (None, "1"):
                with self.subTest(launcher=launcher, env=env):
                    out, err = self.resolved(launcher, True, env)
                    self.assertEqual(out, "[]")
                    self.assertEqual(err.count("does not run on Windows yet; starting the Codex TUI"), 1, err)

    def test_on_windows_a_choice_of_off_stays_silent(self):
        for launcher in self.LAUNCHERS:
            with self.subTest(launcher=launcher):
                self.assertEqual(self.resolved(launcher, True, "0"), ("[]", ""))


if __name__ == "__main__":
    unittest.main()
