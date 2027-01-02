#!/usr/bin/env python3
"""On Windows a plain guarded key send goes to the multiplexer straight from tmux_pane_keys.py
(windows_direct_send) instead of through Git Bash. The guard must be exactly the script's: this
holds the Python-built command line to the one src/tmux-pane-keys.sh builds, argument for
argument, and pins which sends are left to the script and that no other host takes this path."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys as keys  # noqa: E402

WINDOWS = sys.platform == "win32"
BASH = ""
if WINDOWS:
    from host_bash import bash_exe  # noqa: E402
    BASH = bash_exe()

# Stands in for `tmux` under the script: writes its arguments, NUL-ended, and sends nothing.
RECORDER = '#!/bin/bash\nfor a in "$@"; do printf \'%s\\0\' "$a"; done > "$RECORD_TO"\nexit 0\n'

TEXT = "Sutando task ready: task-a~b.txt. Read C:\\Users\\A B\\tasks\\task-a~b.txt, it's \"quoted\", $HOME `x` 100% done; next"
SENDS = [
    ("Enter", ["Enter"]),
    ("clear line", ["C-a", "C-k"]),
    ("literal text", ["-l", "--", TEXT]),
    ("a key ending in a semicolon", ["-l", "--", "echo hi;"]),
    ("a key ending in an escaped semicolon", ["-l", "--", "echo hi\\;"]),
    ("non-ASCII", ["-l", "--", "caf\u00e9 \u201cquoted\u201d \u2014 \u65e5\u672c"]),
    ("only quotes", ["-l", "--", "''\"\"'"]),
]


@unittest.skipUnless(WINDOWS and os.path.isfile(BASH), "Git Bash on Windows only")
class SameCommandLineAsTheScript(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pane keys O\u2019B's ")       # as real profiles have
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.recorder = self.root / "tmux-recorder"
        self.recorder.write_text(RECORDER, encoding="utf-8", newline="\n")
        self.sock = str(self.root / "t s.sock")
        self.started = keys._windows_started(os.getpid())

    def script_argv(self, work: Path, args: list) -> list:
        """The multiplexer command line the script builds for these arguments."""
        work.mkdir()
        (work / "ticket").touch()
        (work / "args").write_bytes("".join(a + "\0" for a in args).encode("utf-8"))
        record = work / "recorded"
        env = dict(os.environ, RECORD_TO=str(record),
                   **{keys.GUARD_ENV: "%d %d" % (os.getpid(), self.started)})
        run = subprocess.run([BASH, str(keys.SCRIPT), "--guarded", str(work)], env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        return record.read_bytes().decode("utf-8").split("\0")[:-1]

    def test_every_plain_send_is_the_scripts_command_line(self):
        n = 0
        for expected_pid in (None, 4242):
            for target in ("=sutando-core:0.%1", "%7", "=it's a name:2.%0"):
                for label, send in SENDS:
                    n += 1
                    work = self.root / f"work {n}"
                    common = ["--python", sys.executable, "-S", self.sock, "-t", target]
                    if expected_pid is not None:
                        common += ["--expected-pid", str(expected_pid)]
                    from_script = self.script_argv(work, ["--tmux", self.recorder.as_posix(), *common, "--", *send])
                    plan = keys.windows_send_plan(work, ["--tmux", sys.executable, *common, "--", *send],
                                                  os.getpid(), self.started)
                    self.assertIsNotNone(plan, label)
                    self.assertEqual(plan["argv"], from_script, f"{label} / {target} / pid {expected_pid}")
                    # And the command the script leaves on disk for a post-mortem.
                    self.assertEqual((work / "cmd").read_text(encoding="utf-8"), plan["send"] + "\n", label)

    def test_a_timeout_option_is_honoured_and_never_reaches_the_command_line(self):
        work = self.root / "work t"
        args = ["--python", sys.executable, "-S", self.sock, "-t", "%1", "--timeout", "9", "--", "Enter"]
        from_script = self.script_argv(work, ["--tmux", self.recorder.as_posix(), *args])
        plan = keys.windows_send_plan(work, ["--tmux", sys.executable, *args], os.getpid(), self.started)
        self.assertEqual((plan["argv"], plan["timeout"]), (from_script, 9))


class WhatIsLeftToTheScript(unittest.TestCase):
    """windows_send_plan declines everything that is not a plain send it can spell exactly."""

    def plan(self, *args, started=1, work="C:/w/tmux-pane-keys.x"):
        with mock.patch.object(keys.shutil, "which", lambda name: "C:/bin/tmux.exe" if "tmux" in name else None):
            return keys.windows_send_plan(work, list(args), 77, started)

    BASE = ("--tmux", "tmux", "--python", "C:/py/python.exe", "-S", "C:/s/t.sock", "-t", "%1")

    @unittest.skipUnless(os.name == "nt", "Windows path rules")
    def test_a_plain_send_is_planned(self):
        plan = self.plan(*self.BASE, "--expected-pid", "5", "--", "Enter")
        self.assertEqual(plan["argv"][:6], ["-u", "-S", "C:/s/t.sock", "if-shell", "-t", "%1"])
        self.assertIn(" claim 'C:/w/tmux-pane-keys.x' 77 1; exit $LASTEXITCODE", plan["argv"][6])
        self.assertTrue(plan["argv"][6].startswith("$global:LASTEXITCODE = 1; & "), plan["argv"][6])
        self.assertIn("#{==:#{pane_pid},5}", plan["send"])
        self.assertIn("#{==:#{pane_in_mode},0}", plan["send"])
        # The orphan command rides inside two layers of multiplexer quoting.
        self.assertRegex(plan["send"], r"run-shell .* orphan .*C:/w/tmux-pane-keys\.x.*; exit \$LASTEXITCODE")

    def test_fenced_actions_and_anything_unusual_go_to_the_script(self):
        declined = {
            "a fenced action": (*self.BASE, "--fence", "#{pane_pid}", "kill-pane"),
            "fenced keys": (*self.BASE, "--fence-keys", "#{pane_pid}", "--", "Enter"),
            "an unknown option": (*self.BASE, "--nope", "--", "Enter"),
            "no keys": (*self.BASE, "--"),
            "no target": ("--tmux", "tmux", "--python", "C:/py/python.exe", "-S", "C:/s/t.sock", "--", "Enter"),
            "no interpreter": ("--tmux", "tmux", "-S", "C:/s/t.sock", "-t", "%1", "--", "Enter"),
            "a non-numeric pid": (*self.BASE, "--expected-pid", "5x", "--", "Enter"),
            "a zero timeout": (*self.BASE, "--timeout", "0", "--", "Enter"),
            "an MSYS socket path": ("--tmux", "tmux", "--python", "C:/py/python.exe", "-S", "/tmp/t.sock", "-t", "%1", "--", "Enter"),
            "an MSYS interpreter path": ("--tmux", "tmux", "--python", "/usr/bin/python", "-S", "C:/s/t.sock", "-t", "%1", "--", "Enter"),
            "a key with a line break": (*self.BASE, "--", "-l", "--", "two\nlines"),
            "a dangling option": (*self.BASE, "--timeout"),
        }
        for label, args in declined.items():
            self.assertIsNone(self.plan(*args), label)
        self.assertIsNone(self.plan(*self.BASE, "--", "Enter", started=0), "no start time for the claim")
        with mock.patch.object(keys.shutil, "which", lambda name: "C:/fake/tmux"):          # a script stand-in
            self.assertIsNone(keys.windows_send_plan("C:/w/x", [*self.BASE, "--", "Enter"], 77, 1))
        with mock.patch.object(keys.shutil, "which", lambda name: None):
            self.assertIsNone(keys.windows_send_plan("C:/w/x", [*self.BASE, "--", "Enter"], 77, 1))

    def test_no_other_host_and_no_switched_off_run_takes_the_direct_path(self):
        out, err = io.BytesIO(), io.BytesIO()
        args = [*self.BASE, "--", "Enter"]
        with mock.patch.object(keys, "WINDOWS", False), \
                mock.patch.object(keys, "windows_send_plan", side_effect=AssertionError("planned off Windows")), \
                mock.patch.object(keys.subprocess, "Popen", side_effect=AssertionError("ran off Windows")):
            self.assertIsNone(keys.windows_direct_send("C:/w/x", args, 77, 1, out, err))
        with mock.patch.object(keys, "WINDOWS", True), mock.patch.dict(os.environ, {keys.DIRECT_ENV: "0"}), \
                mock.patch.object(keys, "windows_send_plan", side_effect=AssertionError("planned while off")):
            self.assertIsNone(keys.windows_direct_send("C:/w/x", args, 77, 1, out, err))
        self.assertEqual((out.getvalue(), err.getvalue()), (b"", b""))


class WhatWindowsIsGiven(unittest.TestCase):
    HEAD = ["-t", "%1", "--"]

    def test_text_that_looks_like_a_key_number_stays_text(self):
        for given, sent in ((["-l", "--", "0x0d"], ["-l", "--", "0", "x0d"]),
                            (["-l", "--", "0X1B;"], ["-l", "--", "0", "X1B;"]),
                            (["-l", "0xd"], ["-l", "--", "0", "xd"]),
                            (["-l", "--", "-x=0x0d"], ["-l", "--", "-", "x=0x0d"]),
                            (["-N", "1", "-l", "0x0d"], ["-N", "1", "-l", "--", "0", "x0d"]),
                            (["-lN", "1", "0x0d"], ["-lN", "1", "--", "0", "x0d"]),
                            (["-l", "hello", "-t=%9"], ["-l", "--", "hello", "-", "t=%9"]),
                            (["-l", "--", "--x=1"], ["-l", "--", "--x=1"]),
                            (["-l", "--", "0xyz"], ["-l", "--", "0xyz"]),
                            (["-l", "--", "a 0x0d"], ["-l", "--", "a 0x0d"]),
                            (["0x0d"], ["0x0d"]), (["Enter"], ["Enter"])):
            self.assertEqual(keys.windows_keys([*self.HEAD, *given]), [*self.HEAD, *sent])
        fence = ["-t", "%1", "--fence", "1", "kill-pane"]
        self.assertEqual(keys.windows_keys(fence), fence)

    def test_a_line_break_is_refused_before_anything_is_sent(self):
        for text in ("two\nlines", "two\rlines"):
            with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys, "prepare_guard") as guard:
                self.assertEqual(keys._run_guarded("sock", ["-t", "%1", "--", "-l", "--", text]), 2)
            guard.assert_not_called()

    def test_a_failure_told_only_as_text_is_a_failure(self):
        for said, keys_sent, failed in ((b"", True, False), (b"can't find pane: %9\n", True, True), (b"", False, False),
                                        (b"mine\n", False, False), (b"ERROR: can't find pane: %9\n", False, True),
                                        (b"ERROR table x doesn't exist\n", False, True)):
            self.assertEqual(keys._psmux_failed(said, keys_sent), failed, said)

    def test_an_answer_without_the_pane_is_no_answer(self):
        for rc, said, code in ((1, "", 124), (0, "\n", 124), (0, "%1", 124), (0, "%1 42 \n", 0),
                               (0, "%%1 %s:%d" % ("a" * 32, time.time() + 60), 124)):
            shot = subprocess.CompletedProcess([], rc, said, "")
            with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys.subprocess, "run", return_value=shot), \
                    mock.patch.object(keys, "_held_since"):
                self.assertEqual(keys._wait_for_person("sock", ["-t", "%1", "--", "x"]), code, (rc, said))

    def test_a_question_that_cannot_be_asked_is_no_answer(self):
        with mock.patch.object(keys.subprocess, "run", side_effect=OSError("no such program")):
            with mock.patch.object(keys, "WINDOWS", True):
                self.assertEqual(keys._wait_for_person("sock", ["-t", "%1", "--", "x"]), 124)
            with mock.patch.object(keys, "WINDOWS", False):
                self.assertEqual(keys._wait_for_person("sock", ["-t", "%1", "--", "x"]), 0)

    def test_every_quote_powershell_knows_is_doubled(self):
        self.assertEqual(keys._ps_quote("O\u2019Brien 'x' \u2018\u201a\u201b"),
                         "'O\u2019\u2019Brien ''x'' \u2018\u2018\u201a\u201a\u201b\u201b'")

    def test_a_ticket_that_cannot_be_renamed_back_is_still_orphaned(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            self.assertEqual(keys.windows_orphan(work), 1)
            self.assertFalse((work / "ticket.orphaned").exists())
            (work / "ticket.claimed").touch()
            with mock.patch.object(keys.os, "rename", side_effect=PermissionError("held open")):
                self.assertEqual(keys.windows_orphan(work), 0)
            self.assertTrue((work / "ticket.orphaned").exists())


class DirectSendOutcome(unittest.TestCase):
    """What windows_direct_send reports for each way the one multiplexer command can end."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.work = Path(self._td.name)
        self.plan = {"tmux": sys.executable, "argv": ["-c", "pass"], "send": "send-keys -t '%1' 'Enter'",
                     "target": "%1", "timeout": 5, "expected_pid": "5"}

    def send(self, plan):
        out, err = io.BytesIO(), io.BytesIO()
        with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys, "windows_send_plan", return_value=plan), \
                mock.patch.dict(os.environ, {keys.DIRECT_ENV: "1"}):
            result = keys.windows_direct_send(self.work, ["ignored"], 77, 1, out, err)
        return result, out.getvalue(), err.getvalue()

    def test_a_clean_run_reports_zero_and_leaves_the_command_on_disk(self):
        plan = dict(self.plan, argv=["-c", "import sys; sys.stdout.write('o'); sys.stderr.write('e')"])
        result, out, err = self.send(plan)
        self.assertEqual((result.returncode, out, err), (0, b"o", b"e"))
        self.assertEqual((self.work / "cmd").read_text(encoding="utf-8"), plan["send"] + "\n")

    def test_the_multiplexers_failure_is_reported_as_is(self):
        result, _out, _err = self.send(dict(self.plan, argv=["-c", "import sys; sys.exit(3)"]))
        self.assertEqual(result.returncode, 3)

    def test_an_orphaned_ticket_on_a_pid_fenced_send_is_a_refusal(self):
        (self.work / "ticket.orphaned").touch()
        self.assertEqual(self.send(self.plan)[0].returncode, 1)
        # Without a pid fence the script leaves that to the claim check in run_guarded; so does this.
        self.assertEqual(self.send(dict(self.plan, expected_pid=""))[0].returncode, 0)

    def test_a_hung_multiplexer_is_ended_at_the_time_limit_and_reported_as_124(self):
        plan = dict(self.plan, argv=["-c", "import time; time.sleep(60)"], timeout=1)
        result, _out, err = self.send(plan)
        self.assertEqual(result.returncode, 124)
        self.assertIn(b"if-shell to %1 timed out after 1s", err)
        self.assertTrue((self.work / "timed-out").exists())

    def test_a_multiplexer_that_cannot_be_started_leaves_the_send_to_the_script(self):
        result, _out, _err = self.send(dict(self.plan, tmux=str(self.work / "no-such-program.exe")))
        self.assertIsNone(result)

    def test_nothing_planned_means_nothing_run(self):
        self.assertIsNone(self.send(None)[0])
        self.assertFalse((self.work / "cmd").exists())


class WholeSend(unittest.TestCase):
    """run_guarded as on Windows, with a stand-in for the multiplexer that claims the ticket the way its server does."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pane keys ")
        self.addCleanup(self._td.cleanup)
        self.sock = os.path.join(self._td.name, "s")
        self.sent = []

    def send(self, *args, screen="$ \n", shown=0, said=b"", guard_runs=True, direct=True, later=None):
        screens = [screen, screen if later is None else later]

        def program(argv, **_kwargs):
            if "--guarded" in argv:         # the script, for what the direct way declines
                return deliver(Path(argv[argv.index("--guarded") + 1]))
            asked = "display-message" in argv and "capture-pane" not in argv
            return subprocess.CompletedProcess(argv, 0 if asked else shown, "%1 42 \n" if asked else screens.pop(0), "")

        def deliver(work, *_rest):
            typed = (work / "args").read_bytes().decode("utf-8").split("\0")[:-1]
            if keys.windows_claim(work, os.getpid(), 1234 if guard_runs else 99) == 0:
                self.sent.append(typed[typed.index("--") + 1:] if "--" in typed else typed[-1:])
            _rest[-2].write(said) if _rest else None
            return subprocess.CompletedProcess([], 0)

        with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys, "_windows_started", return_value=1234), \
                mock.patch.object(keys, "_bash", return_value="bash.exe"), \
                mock.patch.object(keys.subprocess, "run", side_effect=program), \
                mock.patch.object(keys.shutil, "which", return_value="C:/t/tmux.exe"), \
                mock.patch.object(keys, "windows_direct_send", side_effect=deliver if direct else lambda *_a: None), \
                mock.patch("sys.stdout", io.TextIOWrapper(io.BytesIO())), \
                mock.patch("sys.stderr", io.TextIOWrapper(io.BytesIO())):
            return keys.run_guarded(self.sock, ["--tmux", "tmux", "-t", "%1", *args])

    def test_a_key_is_sent_once_and_the_lock_is_a_real_folder(self):
        self.assertEqual(self.send("--", "Enter"), 0)
        self.assertEqual(self.send("--", "Up"), 0)
        self.assertEqual(self.sent, [["Enter"], ["Up"]])
        self.assertFalse(keys.guard_path(self.sock).is_symlink())

    def test_the_script_sends_what_the_direct_way_declines(self):
        self.assertEqual(self.send("--", "Enter", direct=False), 0)
        self.assertEqual(self.sent, [["Enter"]])

    def test_the_account_screen_or_an_unreadable_one_stops_enter(self):
        account = "This session belongs to another account\n"
        self.assertEqual(self.send("--", "Enter", screen=account), keys.WITHHELD)
        self.assertEqual(self.send("--", "Enter", shown=1), keys.WITHHELD)
        self.assertEqual(self.send("--fence", "#{==:1,1}", "send-keys -t %1 Enter", shown=1), keys.UNREADABLE)
        self.assertEqual(self.sent, [])

    def asks(self, holds):
        """What the sender's own look gives it: the question whether the box holds `holds`."""
        out = subprocess.run([sys.executable, str(REPO / "src/delivery/pane_gate.py"), "may-key", "--runtime", "codex", f"--holds={holds}",
                              "--below", "dialog"], input="%1 42 0 0 0\n", capture_output=True, text=True).stdout
        return ["--look-again", out.split()[2]]

    def test_the_screen_is_looked_at_again_right_before_the_key(self):
        account, foot = "$ \n\nThis session belongs to another account\n", "\n\n  gpt-5 · ~/x\n"
        ours, asked = "7 0\n› hello" + foot, self.asks("hello")
        for args, now, later, code in ((["--", "Enter"], "$ \n", account, keys.WITHHELD), (["--", "Enter"], "$ \n", "\n\n", keys.WITHHELD),
                                       ([*asked, "--", "Enter"], ours, ours, 0),
                                       ([*asked, "--", "Enter"], ours, "3 1\n  Select\n› 1. Yes\n  2. No\n", keys.WITHHELD),
                                       ([*asked, "--", "Enter"], ours, "7 3\n› hello" + foot, keys.WITHHELD),
                                       ([*asked, "--", "Enter"], ours, "\n", keys.WITHHELD), ([*asked, "--", "Enter"], ours, "x\n› hello" + foot, keys.WITHHELD),
                                       ([*self.asks(""), "--", "-l", "--", "hi"], ours, None, keys.WITHHELD),
                                       (["--look-again", "e30=", "--", "Enter"], ours, None, keys.WITHHELD)):
            for direct in (True, False):
                with self.subTest(args=args, later=later, direct=direct):
                    self.sent.clear()
                    self.assertEqual(self.send(*args, screen=now, later=later, direct=direct), code)
                    self.assertEqual(self.sent, [] if code else [["Enter"]])

    def test_an_action_whose_last_look_got_no_answer_says_so(self):
        self.assertEqual(self.send("--fence", "#{==:1,1}", "send-keys -t %1 Enter", later=""), keys.UNREADABLE)
        self.assertEqual(self.sent, [])

    def test_a_last_look_that_cannot_be_read_lets_nothing_go(self):
        work = Path(self._td.name)
        self.assertTrue(keys._last_look(work), "none was asked for")
        for asked in ("", "[1]", "{}"):
            (work / "look").write_text(asked)
            self.assertFalse(keys._last_look(work), asked)
        (work / "look").unlink()
        (work / "look").mkdir()
        self.assertFalse(keys._last_look(work))

    def test_the_question_is_read_before_the_keys_only(self):
        keyed = ["-t", "%1", "--", "-l", "--look-again", "x"]
        self.assertEqual(keys._look_again(keyed), (keyed, None))
        self.assertEqual(keys._look_again(["-t", "%1", "--look-again", "ab", "--fence", "1", "kill-pane"]),
                         (["-t", "%1", "--fence", "1", "kill-pane"], "ab"))

    def test_a_failure_the_multiplexer_only_prints_is_not_a_delivery(self):
        self.assertNotEqual(self.send("--", "Up", said=b"can't find pane: %1\n"), 0)

    def test_nothing_is_sent_once_the_guard_is_another_process(self):
        self.assertEqual(self.send("--", "Up", guard_runs=False), 1)
        self.assertEqual(self.sent, [])


class NativePieces(unittest.TestCase):
    def test_the_start_time_is_told_only_of_a_running_process(self):
        import ctypes

        def times(_handle, created, *_rest):
            created._obj.dwHighDateTime, created._obj.dwLowDateTime = 1, 2
            return 1
        for handle, got, waited, expected in ((0, 1, 0x102, 0), (5, 0, 0x102, 0), (5, 1, 0, 0), (5, 1, 0x102, (1 << 32) | 2)):
            kernel = mock.Mock()
            kernel.OpenProcess.return_value = handle
            kernel.GetProcessTimes.side_effect = times if got else lambda *_a: 0
            kernel.WaitForSingleObject.return_value = waited
            with mock.patch.object(ctypes, "WinDLL", create=True, return_value=kernel):
                self.assertEqual(keys._windows_started(19), expected)
            self.assertEqual(kernel.CloseHandle.call_count, bool(handle))

    def test_a_send_starts_this_module_and_names_git_bash(self):
        with mock.patch.object(keys, "WINDOWS", True):
            self.assertEqual(keys.argv("s", "%1", "Enter")[:4], [sys.executable, str(Path(keys.__file__).resolve()), "run", "s"])
        with mock.patch.object(keys.sys, "platform", "win32"), mock.patch("host_bash.bash_exe", return_value="B"):
            self.assertEqual(keys._bash(), "B")

    def test_the_command_for_the_server(self):
        args = ["--tmux", "tmux", "--python", "C:/p y.exe", "-S", "C:/s", "-t", "%1"]
        with mock.patch.object(keys, "_native_spelling", side_effect=str), \
                mock.patch.object(keys.shutil, "which", return_value="C:/t/tmux.exe"):
            plain = keys.windows_send_plan("C:/w", [*args, "--", "-l", "--", "a;", "b\\;"], 7, 8)
            fenced = keys.windows_send_plan("C:/w", [*args, "--expected-pid", "42", "--", "Up"], 7, 8)
        self.assertEqual(plain["argv"][:6], ["-u", "-S", "C:/s", "if-shell", "-t", "%1"])
        self.assertIn("& 'C:/p y.exe' ", plain["argv"][6])
        self.assertTrue(plain["argv"][6].endswith(" claim 'C:/w' 7 8; exit $LASTEXITCODE"), plain["argv"][6])
        self.assertTrue(plain["send"].endswith("""a'"'"' '"'"'b;'"'"''"""), plain["send"])
        self.assertIn("#{==:#{pane_pid},42}", fenced["send"])
        self.assertEqual(fenced["expected_pid"], "42")

    def test_a_plan_that_fails_leaves_the_send_to_the_script(self):
        with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys, "windows_send_plan", side_effect=ValueError):
            self.assertIsNone(keys.windows_direct_send("w", [], 1, 2, None, None))

    def test_the_servers_two_steps(self):
        with tempfile.TemporaryDirectory() as work, mock.patch.object(keys, "_windows_started", return_value=8):
            for argv, rc in ((["claim", work, "7", "8"], 1), (["orphan", work], 1)):     # no ticket yet
                with mock.patch.object(sys, "argv", ["x", *argv]):
                    self.assertEqual(keys._main(), rc)
            Path(work, "ticket").touch()
            for argv, rc in ((["claim", work, "7", "8"], 0), (["claim", work, "7", "8"], 1), (["orphan", work], 0)):
                with mock.patch.object(sys, "argv", ["x", *argv]):
                    self.assertEqual(keys._main(), rc)
            self.assertEqual(os.listdir(work), ["ticket.orphaned"])


class ScreenCheck(unittest.TestCase):
    """windows_screen_check decides screen_guard's conditions from a capture of the pane."""

    BASE = ["--tmux", "tmux", "--python", "py", "-S", "sock", "-t", "%1"]
    DRAWN = "one\n  This session belongs to another account   \n> 1. Continue\n"
    PLAIN = "$ echo This session belongs to another account, quoted in a row\n$\n"

    def check(self, args, screen, rc=0):
        shot = subprocess.CompletedProcess([], rc, screen, "")
        with mock.patch.object(keys.subprocess, "run", return_value=shot) as run, \
                mock.patch.object(keys.shutil, "which", return_value="C:/mux/tmux.exe"):
            return keys.windows_screen_check("sock", args, keys.screen_guard(args)), run

    def test_a_confirm_or_cancel_key_is_withheld_only_while_the_screen_is_drawn(self):
        for key in ("Enter", "Escape", "C-m"):
            self.assertFalse(self.check([*self.BASE, "--", key], self.DRAWN)[0], key)
            self.assertTrue(self.check([*self.BASE, "--", key], self.PLAIN)[0], key)

    def test_harmless_keys_are_sent_without_reading_the_pane(self):
        allowed, run = self.check([*self.BASE, "--", "-l", "--", "hello"], self.DRAWN)
        self.assertTrue(allowed)
        run.assert_not_called()

    def test_the_account_answer_needs_the_screen(self):
        answer = [*self.BASE, "--account-answer", "--fence-keys", "#{==:#{pane_in_mode},0}", "--", "Enter"]
        self.assertTrue(self.check(answer, self.DRAWN)[0])
        self.assertFalse(self.check(answer, self.PLAIN)[0])

    def test_every_row_a_fence_requires_must_be_drawn(self):
        row = "#{!=:#{C/r:^> 1\\. %s$},0}"
        for name, allowed in (("Continue", True), ("Copy", False)):
            fence = "#{&&:%s,#{&&:%s,#{==:#{pane_in_mode},0}}}" % (keys.ACCOUNT_SCREEN_SHOWN, row % name)
            for flags in (["--account-answer"], []):
                with self.subTest(name, flags=flags):
                    args = [*self.BASE, *flags, "--fence-keys", fence, "--", "Enter" if flags else "Down"]
                    self.assertEqual(self.check(args, self.DRAWN)[0], allowed)

    def test_the_real_account_answer_needs_its_selected_row(self):
        from delivery import session_account_gate as gate
        self.assertEqual(keys.DRAWN_ROW_RE.findall("#{!=:%s,0}" % gate.exact_row("> 1. Copy (a@b.c) [x]?")),
                         [r"^> 1\. Copy \(a@b\.c\) \[x\]\?$"])

    def test_an_unreadable_pane_sends_nothing(self):
        self.assertIs(self.check([*self.BASE, "--", "Enter"], "", rc=1)[0], keys.UNREAD)
        self.assertIs(self.check([*self.BASE, "--", "Enter"], "\n\n")[0], keys.UNREAD)
        with mock.patch.object(keys.subprocess, "run", side_effect=OSError("gone")), \
                mock.patch.object(keys.shutil, "which", return_value="C:/mux/tmux.exe"):
            self.assertIs(keys.windows_screen_check("sock", [*self.BASE, "--", "Enter"], ("x", "")), keys.UNREAD)

    def test_only_a_fenced_action_is_told_an_unreadable_pane_apart_from_the_account_screen(self):
        action = [*self.BASE, "--fence", "1", "send-keys -t %1 /exit Enter"]
        fenced_key = [*self.BASE, "--fence-keys", "1", "--", "Enter"]
        slow = subprocess.TimeoutExpired("tmux", 5)
        drawn = subprocess.CompletedProcess([], 0, self.DRAWN, "")
        for args, answer, code in ((action, slow, keys.UNREADABLE), (action, [drawn], keys.WITHHELD),
                                   (fenced_key, slow, keys.WITHHELD), (fenced_key, [drawn], keys.WITHHELD)):
            with mock.patch.object(keys, "WINDOWS", True), mock.patch.object(keys, "prepare_guard") as guard, \
                    mock.patch.object(keys, "acquire_guard", return_value=0), mock.patch.object(keys, "begin_guard") as begun, \
                    mock.patch.object(keys, "finish_guard", return_value=0), \
                    mock.patch.object(keys, "_wait_for_person", return_value=0), \
                    mock.patch.object(keys.subprocess, "run", side_effect=answer), \
                    mock.patch.object(keys.shutil, "which", return_value="C:/mux/tmux.exe"):
                guard.return_value.open.return_value = tempfile.TemporaryFile()
                self.assertEqual(keys._run_guarded("sock", args), code, (args, answer))
                begun.assert_not_called()

    def test_a_multiplexer_that_is_not_a_native_program_is_left_to_the_script(self):
        for found in (None, "C:/tests/tmux"):
            with mock.patch.object(keys.shutil, "which", return_value=found), \
                    mock.patch.object(keys.subprocess, "run", side_effect=AssertionError("captured")):
                self.assertIsNone(keys.windows_screen_check("sock", [*self.BASE, "--", "Enter"], ("x", "")))
                self.assertIs(keys.windows_screen_check("sock", [*self.BASE, "--", "Enter"], ("", ""), "asked"), keys.UNREAD)

    def test_the_capture_reads_the_sends_own_target_on_its_socket(self):
        _allowed, run = self.check([*self.BASE, "--", "Enter"], self.PLAIN)
        argv = run.call_args[0][0]
        self.assertEqual(argv, ["C:/mux/tmux.exe", "-u", "-S", "sock", "capture-pane", "-p", "-t", "%1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
