#!/usr/bin/env python3
"""The pieces the Codex core needs where there is no ps for a pane pid, no lsof and no bare pane id:
the qualified pane target, and the pane command's leading words."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
# ruff: noqa: E402 — imports follow the sys.path inserts below
sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys  # noqa: F401  (loaded before any test patches os.name)
from delivery import codex_pickup, codex_recovery
from host_bash import bash_exe

WINDOWS = sys.platform == "win32"


class PaneTargetTests(unittest.TestCase):
    def send(self, target, os_name):
        done = subprocess.CompletedProcess([], 0)
        with mock.patch.object(codex_pickup.os, "name", os_name), \
                mock.patch("tmux_pane_keys.argv", return_value=["sent"]) as argv, \
                mock.patch.object(codex_pickup.subprocess, "run", return_value=done):
            rc = codex_pickup.send_keys("socket", target, "7:start", "C-m")
        return rc, argv

    def test_a_bare_pane_id_is_the_target_everywhere(self):
        for name in ("posix", "nt"):
            rc, argv = self.send("%7", name)
            self.assertEqual(rc, 0)
            argv.assert_called_once_with("socket", "%7", "C-m", expected_pid=7)

    def test_windows_also_takes_the_id_qualified_by_session_and_window(self):
        rc, argv = self.send("=sutando-core:0.%7", "nt")
        self.assertEqual(rc, 0)
        argv.assert_called_once_with("socket", "=sutando-core:0.%7", "C-m", expected_pid=7)

    def test_anything_else_is_refused_before_a_key_is_sent(self):
        for name, target in (("posix", "=sutando-core:0.%7"), ("nt", "=sutando-core:0"), ("nt", "sutando-core:0.%7"),
                             ("nt", "=a:0.%7 ; kill-server"), ("nt", "=a.b:0.%7"), ("nt", "%7x"), ("posix", "7")):
            rc, argv = self.send(target, name)
            self.assertEqual(rc, 2, (name, target))
            argv.assert_not_called()


class LookAgainTests(unittest.TestCase):
    """Windows: the key guard looks at the box once more in the same step as the key."""

    def send(self, *keys):
        with mock.patch.object(codex_pickup, "os", SimpleNamespace(name="nt")), \
                mock.patch.object(codex_pickup.subprocess, "run", return_value=subprocess.CompletedProcess([], 125)) as run:
            return codex_pickup.send_keys("socket", "=core:0.%7", "7:start", *keys), run

    def test_the_guard_gets_the_look_the_process_and_the_key(self):
        rc, run = self.send("--look-again", "the look", "--fence-keys", "#{alive}", "--", "Enter")
        command = run.call_args.args[0]
        at = command.index("--look-again")
        self.assertEqual((rc, command[at + 1], command[at + 2]), (125, "the look", "--fence-keys"))
        self.assertIn("#{&&:#{==:#{pane_pid},7},#{alive}}", command)
        self.assertEqual(command[-1], "Enter")
        self.assertNotIn("--expected-pid", command)

    def test_an_incomplete_question_sends_nothing(self):
        for keys in (("--look-again", "look"), ("--look-again", "", "--fence-keys", "x", "--", "Enter"),
                     ("--look-again", "look", "--fence-keys", "", "--", "Enter"), ("--look-again", "look", "--other", "x", "--", "Enter"),
                     ("--look-again", "look", "--fence-keys", "x", "Enter", "Enter")):
            rc, run = self.send(*keys)
            self.assertEqual((rc, run.called), (2, False), keys)


class RecoveryOnWindowsTests(unittest.TestCase):
    FAILED = {"failed_task": {"completed_at": 5.0}, "last_completed_at": None}

    def recover(self, answer, os_name="nt"):
        with tempfile.TemporaryDirectory() as top, \
                mock.patch.object(codex_recovery, "os", SimpleNamespace(name=os_name, environ={"KEEP": "1"})), \
                mock.patch.multiple(codex_recovery, candidate=mock.Mock(return_value=self.FAILED), capture=mock.Mock(return_value=""),
                                    classify_pane=mock.Mock(return_value=SimpleNamespace(state="idle-ready")),
                                    composer_text=mock.Mock(return_value=""), write_status=mock.DEFAULT), \
                mock.patch.object(codex_recovery.subprocess, "run", return_value=subprocess.CompletedProcess([], answer)) as run:
            (Path(top) / "state").mkdir()
            return codex_recovery.recovery_status(top, "core", "7:start", "socket", "=core:0.%7", 9.0), run

    def test_the_notifier_types_the_recovery_line_with_its_own_checks(self):
        for answer, status in ((0, 0), (1, 1), (2, 2), (125, 125)):
            rc, run = self.recover(answer)
            self.assertEqual(rc, status, answer)
        command, env = run.call_args.args[0], run.call_args.kwargs["env"]
        self.assertTrue(command[1].endswith("src/agent/codex/cli/task-notifier.sh"))
        self.assertEqual(command[2:], ["--recover-claimed", "=core:0.%7", "7:start", '{"completed_at":5.0}'])
        self.assertEqual((env["KEEP"], env["SUTANDO_TMUX_SESSION"], env["SUTANDO_TMUX_SOCKET"]), ("1", "core", "socket"))

    def main(self, *args, **same):
        with mock.patch.object(sys, "argv", ["codex_recovery.py", *args]), \
                mock.patch.multiple(codex_recovery, candidate=mock.Mock(return_value=same.get("record")),
                                    same_incarnation=mock.Mock(return_value=same.get("alive", True))), \
                mock.patch("builtins.print") as out:
            return codex_recovery.main(), out

    def test_the_notifier_can_ask_for_the_line_and_whether_it_still_applies(self):
        rc, out = self.main("prompt")
        self.assertEqual((rc, out.call_args.args), (0, (codex_recovery.BOOTSTRAP_PROMPT,)))
        ask = ("current", "ws", "core", "7:start")
        self.assertEqual(self.main(*ask, '{"completed_at": 5.0}', record=self.FAILED)[0], 0)
        self.assertEqual(self.main(*ask, '{"completed_at": 6.0}', record=self.FAILED)[0], 1)
        self.assertEqual(self.main(*ask, '{"completed_at": 5.0}', record=self.FAILED, alive=False)[0], 1)
        self.assertEqual(self.main(*ask, '{"completed_at": 5.0}')[0], 1)
        self.assertEqual(self.main(*ask, "no json", record=self.FAILED)[0], 2)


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
