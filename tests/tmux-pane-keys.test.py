#!/usr/bin/env python3
"""src/tmux-pane-keys.sh is the one way keys reach an agent pane: it leaves copy mode before
typing and bounds each send. Pins that behaviour against a real tmux, the timeout, and that no
other caller in src/, skills/ or scripts/ runs send-keys itself."""
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "src" / "tmux-pane-keys.sh"
sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys  # noqa: E402


PY = ["--python", sys.executable]


def run(*args, timeout=30):
    return subprocess.run(["bash", str(HELPER), *PY, *args], capture_output=True, text=True, timeout=timeout)


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class ServerPath(unittest.TestCase):
    def test_guarded_send_with_missing_server_utilities(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "CLAUDE_CONFIG_DIR") and not k.startswith("SUTANDO_")}
        tmux = shutil.which("tmux")
        with tempfile.TemporaryDirectory(prefix="pane-path-", dir="/tmp") as directory:
            socket = str(Path(directory) / "socket")
            def server(*args):
                return subprocess.run([tmux, "-f", os.devnull, "-S", socket, *args],
                                      env=env, capture_output=True, text=True, timeout=10, check=True)
            try:
                server("new-session", "-d", "-s", "scratch", "cat")
                self.assertEqual(server("display-message", "-p", "#{pane_in_mode}").stdout.strip(), "0")
                mv_only = Path(directory) / "mv-only"
                mv_only.mkdir()
                (mv_only / "mv").symlink_to(shutil.which("mv"))
                for index, path in enumerate((str(Path(directory) / "missing"), str(mv_only))):
                    with self.subTest(path=index):
                        server("set-environment", "-g", "PATH", path)
                        marker = f"guarded-marker-{index}"
                        result = subprocess.run(
                            [sys.executable, str(REPO / "src/tmux_pane_keys.py"), "run", socket,
                             "--python", sys.executable, "--tmux", tmux, "-S", socket,
                             "-t", "scratch:0", "--", "-l", marker],
                            env=env, capture_output=True, text=True, timeout=15)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        deadline = time.monotonic() + 3
                        while marker not in server("capture-pane", "-p", "-t", "scratch:0").stdout:
                            self.assertLess(time.monotonic(), deadline, "keys never reached scratch pane")
                            time.sleep(0.05)
                        self.assertEqual(tmux_pane_keys.fence_status(socket), "clear")
                        refused = subprocess.run(
                            tmux_pane_keys.fence_keys_argv(socket, "scratch:0", "0", "-l", "WITHHELD",
                                                          tmux=tmux),
                            env=env, capture_output=True, text=True, timeout=15)
                        self.assertEqual(refused.returncode, tmux_pane_keys.WITHHELD, refused.stderr)
                        self.assertNotIn("WITHHELD", server("capture-pane", "-p", "-t", "scratch:0").stdout)
                        self.assertEqual(tmux_pane_keys.fence_status(socket), "clear")
            finally:
                subprocess.run([tmux, "-S", socket, "kill-server"], env=env,
                               capture_output=True, timeout=10)


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmux(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.view = os.path.join(self.dir, "v")
        self.tmux("new-session", "-d", "-s", "core", "-x", "120", "-y", "30", "cat")
        self.tmux("set-option", "-g", "mouse", "on")
        self.tmux("set-window-option", "-g", "mode-keys", "emacs")
        # A command-prompt only blocks when a client is attached to answer it.
        subprocess.run(["tmux", "-S", self.view, "new-session", "-d", "-s", "v", "-x", "120", "-y", "30",
                        f"env -u TMUX tmux -S {self.sock} attach -t core"], check=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.tmux("list-clients").stdout.strip():
            time.sleep(0.1)

    def tearDown(self):
        for sock in (self.view, self.sock):
            subprocess.run(["tmux", "-S", sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.sock, *args], capture_output=True, text=True, timeout=10)

    def in_mode(self):
        return self.tmux("display-message", "-p", "-t", "=core:0", "#{pane_in_mode}").stdout.strip()

    def test_a_pane_in_copy_mode_is_released_and_the_text_lands(self):
        self.tmux("copy-mode", "-t", "=core:0")
        self.assertEqual(self.in_mode(), "1")
        start = time.monotonic()
        r = run("-S", self.sock, "-t", "=core:0", "--", "-l", "--", "Sutando task ready")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(self.in_mode(), "0")
        self.assertEqual(run("-S", self.sock, "-t", "=core:0", "--", "C-m").returncode, 0)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and "Sutando task ready" not in self.tmux("capture-pane", "-p", "-t", "=core:0").stdout:
            time.sleep(0.1)
        self.assertIn("Sutando task ready", self.tmux("capture-pane", "-p", "-t", "=core:0").stdout)

    def test_expected_pid_sends_only_to_same_process_outside_copy_mode(self):
        pane = self.tmux("display-message", "-p", "-t", "=core:0", "#{pane_id}").stdout.strip()
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}").stdout.strip()
        self.tmux("copy-mode", "-t", pane)
        landed = run("-S", self.sock, "-t", pane, "--expected-pid", pid, "--", "-l", "--", "EXPECTED-PID-POSITIVE")
        self.assertEqual(landed.returncode, 0, landed.stderr)
        self.assertEqual(self.in_mode(), "0")
        refused = run("-S", self.sock, "-t", pane, "--expected-pid", str(int(pid)+1), "--", "-l", "--", "WRONG-PID-NEGATIVE")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        captured = self.tmux("capture-pane", "-p", "-t", pane).stdout
        self.assertIn("EXPECTED-PID-POSITIVE", captured)
        self.assertNotIn("WRONG-PID-NEGATIVE", captured)

    def test_expected_pid_withholds_if_hook_reenters_copy_mode(self):
        pane = self.tmux("display-message", "-p", "-t", "=core:0", "#{pane_id}").stdout.strip()
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}").stdout.strip()
        self.tmux("set-hook", "-g", "after-copy-mode", "copy-mode -t " + pane)
        refused = run("-S", self.sock, "-t", pane, "--expected-pid", pid, "--", "-l", "--", "MODE-NEGATIVE")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertEqual(self.in_mode(), "1")
        self.assertNotIn("MODE-NEGATIVE", self.tmux("capture-pane", "-p", "-t", pane).stdout)

    def test_fenced_keys_land_only_while_the_predicate_holds_and_leave_copy_mode_first(self):
        self.tmux("set-option", "-p", "-t", "=core:0", "@turn", "P1")
        self.tmux("copy-mode", "-t", "=core:0")
        argv = tmux_pane_keys.fence_keys_argv(self.sock, "=core:0", "#{==:#{@turn},P2}", "-l", "--", "wrong turn")
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        argv = tmux_pane_keys.fence_keys_argv(self.sock, "=core:0", "#{==:#{@turn},P1}", "-l", "--", "right turn")
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.in_mode(), "0")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and "right turn" not in self.tmux("capture-pane", "-p", "-t", "=core:0").stdout:
            time.sleep(0.1)
        text = self.tmux("capture-pane", "-p", "-t", "=core:0").stdout
        self.assertIn("right turn", text)
        self.assertNotIn("wrong turn", text)
        r = subprocess.run(argv[:argv.index("--")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, "fenced keys need keys")

    def test_a_false_fence_leaves_the_pane_exactly_as_it_was(self):
        self.tmux("set-option", "-p", "-t", "=core:0", "@turn", "P1")
        self.tmux("copy-mode", "-t", "=core:0")
        argv = tmux_pane_keys.fence_keys_argv(self.sock, "=core:0", "#{==:#{@turn},P2}", "Escape")
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        self.assertEqual(self.in_mode(), "1", "a stale request never touches the pane, its mode included")

    def test_without_the_helper_the_same_send_blocks(self):
        # The control: plain send-keys into copy mode waits on "(jump to forward)".
        self.tmux("copy-mode", "-t", "=core:0")
        p = subprocess.Popen(["tmux", "-S", self.sock, "send-keys", "-t", "=core:0", "-l", "--", "Sutando"])
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                p.wait(timeout=2)
        finally:
            p.kill()
            p.wait()


RECORDER = """import os, sys, tty
sys.stdout.write("\\n".join(sys.argv[2:]) + "\\n")
sys.stdout.flush()
tty.setraw(0)
with open(sys.argv[1], "ab", buffering=0) as log:
    while True:
        got = os.read(0, 64)
        if not got:
            break
        log.write(got)
"""
SPELLINGS = ("Escape", "escape", "ESCAPE", "^[", "C-[", "Enter", "enter", "^M", "C-M", "c-m", "C-m", "kpenter",
             "KPEnter", "^C", "C-c", "C-d", "^J", "M-Enter", "0x1b", "Space")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class AccountScreenOnRealTmux(unittest.TestCase):
    """The tmux server itself decides the account-screen guard and the answer's exact-row fence; the pane
    records every byte it receives (raw mode), so "withheld" means no byte arrived."""

    ROWS = ["  This session belongs to another account", "  Logged in as  a.b+c@example.com",
            "    Copy to a.b+c@example.com and continue (1)", "  Enter to confirm"]
    BOXED = ["╭────────────────────────────────────────────────────╮",
             "│ This session belongs to another account            │",
             "│ Started as    another account                      │",
             "│ Logged in as  o.brien+x@example.com                │",
             "│ ❯ Exit Claude Code                                 │",
             "│   Change login                                     │",
             "│   Copy to o.brien+x@example.com and continue       │",
             "│ Enter to confirm · Esc to exit                     │",
             "╰────────────────────────────────────────────────────╯"]

    @staticmethod
    def four_rows(caret, started="a@example.com"):
        """The newer first screen, as the CLI draws it: four rows, the account with its organisation."""
        rows = ["Exit Claude Code", "Change login", "Copy to b.c@example.com (Example Org) and continue",
                f"Continue, and don't ask again for {started} → b.c@example.com (Example Org)"]
        return (["  This session belongs to another account", "", f"  Started as    {started}",
                 "  Logged in as  b.c@example.com (Example Org)", ""]
                + [("  ❯ " if i == caret else "    ") + r for i, r in enumerate(rows)]
                + ["", "", "  Enter to confirm · Esc to exit"])

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.logs = {}
        self.log = self.new_log("core")

    def new_log(self, name):
        self.logs[name] = Path(self.dir) / f"bytes-{name}"
        self.logs[name].write_bytes(b"")
        return self.logs[name]

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def start(self, rows, name="core"):
        script = Path(self.dir) / "recorder.py"
        script.write_text(RECORDER)
        log = self.logs.get(name) or self.new_log(name)
        cmd = " ".join(shlex.quote(a) for a in [sys.executable, str(script), str(log), *rows])
        subprocess.run(["tmux", "-u", "-f", os.devnull, "-S", self.sock, "new-session", "-d", "-s", name,
                        "-x", "120", "-y", "24", cmd], check=True, timeout=10)
        deadline = time.monotonic() + 5
        marker = next(r for r in rows if any(c.isalpha() for c in r)).strip("│ ")
        while marker not in self.capture(name) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)  # the recorder switches its terminal to raw mode after drawing

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.sock, *args], capture_output=True, text=True, timeout=10)

    def capture(self, name="core"):
        return self.tmux("capture-pane", "-p", "-t", f"={name}:0").stdout

    def received(self, name="core"):
        time.sleep(0.3)
        return self.logs[name].read_bytes()

    def identified(self, name):
        sys.path.insert(0, str(REPO / "src"))
        from delivery import session_account_gate as sag
        ident = self.tmux("display-message", "-p", "-t", f"={name}:0",
                          " ".join(["#{pane_id} #{pane_pid} #{pane_current_command}"] + ["#{%s}" % n for n in sag.DRAWN])).stdout.split()
        return sag, sag.Pane(ident[0], int(ident[1]), ident[2], tuple(map(int, ident[3:]))), sag.parse(self.capture(name))

    @staticmethod
    def copy_rows(org):
        return ["  Copy this session to b.c@example.com (%s)?" % org, "",
                "  Continuing this conversation in a new account shares its history, including the files that",
                "  Claude read, with that account.", "", "  ❯ Continue", "    Go Back", "",
                "  Enter to confirm · Esc to cancel"]

    def test_the_organization_wording_of_the_title_is_the_account_screen_on_the_server_too(self):
        rows = [r.replace("another account", "another organization") for r in self.ROWS]
        self.assertNotEqual(rows, self.ROWS)
        self.start(rows)
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=core:0", tmux_pane_keys.ACCOUNT_SCREEN_SHOWN).stdout.strip(), "1")
        self.start(["  An ordinary prompt"], "plain")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=plain:0", tmux_pane_keys.ACCOUNT_SCREEN_SHOWN).stdout.strip(), "0")

    def test_the_second_screens_enter_is_bound_to_the_organisation_its_title_drew(self):
        self.start(self.copy_rows("Example Org"), "same")
        self.start(self.copy_rows("Another Org"), "other")
        sag, pane, d = self.identified("same")
        self.assertEqual((d.stage, d.shown, sag.org_of(d), d.caret), (sag.COPY, "b.c@example.com (Example Org)",
                                                                       "Example Org", 0))
        _, other, d_other = self.identified("other")
        self.assertEqual(sag.org_of(d_other), "Another Org")
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, sag.enter_fence(other, d, 0),
                                                          "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, sag.enter_fence(pane, d, 0),
                                                          "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.received("same"), self.received("other")), (b"\r", b""))

    def test_the_first_screens_enter_is_bound_to_the_start_account_it_drew(self):
        self.start(self.four_rows(2), "verified")
        self.start(self.four_rows(2, started="z@example.net"), "changed")
        sag, pane, d = self.identified("verified")
        _, other, d_other = self.identified("changed")
        self.assertEqual((d.started, d_other.started), ("a@example.com", "z@example.net"))
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, sag.enter_fence(other, d, 2),
                                                          "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        self.assertEqual(self.received("changed"), b"")

    def test_the_four_row_form_is_withheld_from_and_answered_only_on_the_row_its_fence_binds(self):
        self.start(self.four_rows(2), "copy")
        self.start(self.four_rows(0), "exit")
        for key in ("Escape", "escape", "^[", "Enter", "^M", "C-m"):
            self.assertEqual(run("-S", self.sock, "-t", "=copy:0", "--", key).returncode, tmux_pane_keys.WITHHELD, key)
        sag, pane, d = self.identified("copy")
        self.assertIsNotNone(d, self.capture("copy"))
        self.assertEqual((len(d.rows), d.caret, sag.target(d), sag.target(d, False), d.shown),
                         (4, 2, 2, 2, "b.c@example.com (Example Org)"))
        bound = sag.enter_fence(pane, d, 2)
        _, other, d_exit = self.identified("exit")
        self.assertEqual((d_exit.caret, sag.moves(d_exit), sag.moves(d_exit, False)),
                         (0, ["Down", "Down"], ["Down", "Down"]))
        # The Enter bound to the copy row, sent to a pane whose selection is still on Exit, is withheld.
        moved = sag.enter_fence(other, d, 2)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, moved, "Enter",
                                                          account_answer=True), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        down = tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, sag.screen_fence(other, d_exit), "Down")
        self.assertEqual(subprocess.run(down, capture_output=True, text=True, timeout=30).returncode, 0)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, bound, "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.received("copy"), self.received("exit")), (b"\r", b"\x1b[B"))

    @staticmethod
    def continue_rows(caret=0, email="b.c@example.com"):
        rows = ["Continue", "Go Back"]
        return ([f"  Continue this session as {email}", "",
                 "  You won't be asked again about sessions started as a@example.com (Example Org) while you're",
                 f"  logged in as {email}.", ""]
                + [("  ❯ " if i == caret else "    ") + r for i, r in enumerate(rows)]
                + ["", "  Enter to confirm · Esc to cancel"])

    def test_the_fourth_rows_comma_is_carried_by_the_real_server_and_bound_to_the_row_as_drawn(self):
        self.start(self.four_rows(3), "fourth")
        self.start([r.replace("Continue, and", "Continue and") for r in self.four_rows(3)], "reworded")
        sag, pane, d = self.identified("fourth")
        self.assertEqual((d.caret, sag.draws_dont_ask(d)), (3, True))
        fence = sag.enter_fence(pane, d, 3)
        self.assertIsNotNone(fence)
        _, other, _ = self.identified("reworded")
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, sag.enter_fence(other, d, 3), "Enter",
                                                          account_answer=True), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, "the row as drawn there is another one")
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, fence, "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.received("fourth"), self.received("reworded")), (b"\r", b""))

    def test_the_continue_as_screen_withholds_every_confirm_and_cancel_key_and_answers_only_on_its_fence(self):
        self.start(self.continue_rows(0), "yes")
        self.start(self.continue_rows(0, email="z@example.net"), "other")
        for key in ("Escape", "escape", "^[", "Enter", "^M", "C-m"):
            self.assertEqual(run("-S", self.sock, "-t", "=yes:0", "--", key).returncode, tmux_pane_keys.WITHHELD, key)
        sag, pane, d = self.identified("yes")
        self.assertEqual((d.stage, d.email, d.caret), (sag.CONTINUE_AS, "b.c@example.com", 0))
        _, other, _ = self.identified("other")
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, other.pane_id, sag.enter_fence(other, d, 0), "Enter",
                                                          account_answer=True), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, sag.enter_fence(pane, d, 0), "Enter",
                                                          account_answer=True), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.received("yes"), self.received("other")), (b"\r", b""))

    def test_no_spelling_of_a_confirm_or_cancel_key_reaches_the_title(self):
        self.start(self.ROWS)
        for key in SPELLINGS:
            r = run("-S", self.sock, "-t", "=core:0", "--", key)
            self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, (key, r.stderr))
        for args in (["-H", "1b"], ["-l", "\x1b"], ["-N", "2", "escape"]):
            self.assertEqual(run("-S", self.sock, "-t", "=core:0", "--", *args).returncode, tmux_pane_keys.WITHHELD, args)
        self.assertEqual(self.received(), b"")
        self.assertEqual(run("-S", self.sock, "-t", "=core:0", "--", "-l", "z").returncode, 0)
        self.assertEqual(self.received(), b"z", "typed text is not held, and the recorder is live")

    def test_escape_still_reaches_any_other_screen(self):
        self.start(["  an ordinary prompt"])
        self.assertEqual(run("-S", self.sock, "-t", "=core:0", "--", "escape").returncode, 0)
        self.assertEqual(self.received(), b"\x1b")

    def test_an_exact_row_fence_matches_only_that_row(self):
        sys.path.insert(0, str(REPO / "src"))
        from delivery.session_account_gate import exact_row
        self.start(self.ROWS)
        for row, want in ((self.ROWS[2], 0), (self.ROWS[2].replace("(1)", "(2)"), tmux_pane_keys.WITHHELD),
                          (self.ROWS[2].replace("a.b", "axb"), tmux_pane_keys.WITHHELD)):
            argv = tmux_pane_keys.fence_keys_argv(self.sock, "=core:0", "#{!=:%s,0}" % exact_row(row), "-l", "z")
            self.assertEqual(subprocess.run(argv, capture_output=True, text=True, timeout=30).returncode, want, row)

    def test_the_answer_on_a_boxed_screen_is_bound_to_the_pane_and_the_exact_rows(self):
        sys.path.insert(0, str(REPO / "src"))
        from delivery import session_account_gate as sag
        self.start(self.BOXED)
        ident = self.tmux("display-message", "-p", "-t", "=core:0", " ".join(["#{pane_id} #{pane_pid} #{pane_current_command}"] + ["#{%s}" % n for n in sag.DRAWN])).stdout.split()
        pane = sag.Pane(ident[0], int(ident[1]), ident[2], tuple(map(int, ident[3:])))
        d = sag.parse(self.capture())
        self.assertIsNotNone(d, self.capture())
        self.assertEqual((d.stage, d.email, d.caret), (sag.ACCOUNT, "o.brien+x@example.com", 0))
        self.assertEqual(run("-S", self.sock, "-t", pane.pane_id, "--", "Escape").returncode, tmux_pane_keys.WITHHELD)
        down = tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, sag.screen_fence(pane, d), "Down")
        self.assertEqual(subprocess.run(down, capture_output=True, text=True, timeout=30).returncode, 0)
        self.assertEqual(self.received(), b"\x1b[B")
        enter = sag.enter_fence(pane, d, 0)  # the recorder never redraws: the drawn selection is row 0
        other = sag.enter_fence(sag.Pane(pane.pane_id, pane.pid + 1, pane.command, pane.drawn), d, 0)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, other, "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
        r = subprocess.run(tmux_pane_keys.fence_keys_argv(self.sock, pane.pane_id, enter, "Enter", account_answer=True),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.received(), b"\x1b[B\r")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class StoppedServer(unittest.TestCase):
    """A request queued with a stopped server is not withdrawn by killing its client; once the
    helper has reported 124, resuming the server must not apply the keys late."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.bytes = os.path.join(self.dir, "bytes")
        subprocess.run(["tmux", "-S", self.sock, "new-session", "-d", "-s", "t", "-x", "120", "-y", "20",
                        f"stty raw -echo; cat > {self.bytes}"], check=True)
        self.pid = int(subprocess.run(["tmux", "-S", self.sock, "display-message", "-p", "#{pid}"],
                                      capture_output=True, text=True, check=True).stdout)
        time.sleep(0.3)

    def tearDown(self):
        os.kill(self.pid, signal.SIGCONT)
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def landed_after_resume(self):
        os.kill(self.pid, signal.SIGCONT)
        time.sleep(1.5)
        return Path(self.bytes).read_text()

    def test_stopped_before_the_call_returns_124_and_nothing_lands_after_resume(self):
        os.kill(self.pid, signal.SIGSTOP)
        start = time.monotonic()
        r = run("-S", self.sock, "-t", "=t:0", "--timeout", "1", "--", "-l", "--", "LATE-MARKER", timeout=12)
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.landed_after_resume(), "")

    def test_stopped_just_before_the_send_returns_124_and_nothing_lands_after_resume(self):
        shim = Path(self.dir) / "tmux"
        shim.write_text(f'#!/bin/bash\ncase "$*" in *if-shell*|*send-keys*) kill -STOP {self.pid};; esac\nexec tmux "$@"\n')
        shim.chmod(0o755)
        r = run("--tmux", str(shim), "-S", self.sock, "-t", "=t:0", "--timeout", "1", "--", "-l", "--", "RACE-MARKER", timeout=12)
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertEqual(self.landed_after_resume(), "")

    def test_a_live_server_receives_the_keys_exactly(self):
        text = "it's \"x\"; a\\;b $HOME #{pane_id}"
        self.assertEqual(run("-S", self.sock, "-t", "=t:0", "--", "-l", "--", text).returncode, 0)
        self.assertEqual(run("-S", self.sock, "-t", "=t:0", "--", "-l", "--", "end\\;").returncode, 0)
        self.assertEqual(run("-S", self.sock, "-t", "=t:0", "--", "-N", "2", "BSpace").returncode, 0)
        self.assertEqual(run("-S", self.sock, "-t", "=t:0", "--", "C-m").returncode, 0)
        time.sleep(0.5)
        self.assertEqual(Path(self.bytes).read_bytes(), text.encode() + b"end;\x7f\x7f\r")

    def test_stopped_after_claim_refuses_retries_even_after_server_resumes(self):
        bin_dir = Path(self.dir) / "bin"
        bin_dir.mkdir()
        claimed = Path(self.dir) / "claimed"
        mv = bin_dir / "mv"
        mv.write_text(f'''#!/bin/sh
"{shutil.which('mv')}" "$@" || exit $?
touch "{claimed}"
kill -STOP {self.pid}
''')
        mv.chmod(0o755)
        subprocess.run(["tmux", "-S", self.sock, "set-environment", "-g", "PATH",
                        str(bin_dir) + ":" + os.environ["PATH"]], check=True)
        r = run("-S", self.sock, "-t", "=t:0", "--timeout", "1", "--", "-l", "--", "FIRST", timeout=8)
        self.assertTrue(claimed.exists())
        self.assertEqual(r.returncode, 125, r.stderr)
        before = self.landed_after_resume()
        retry = run("-S", self.sock, "-t", "=t:0", "--", "-l", "--", "UNSAFE-RETRY")
        self.assertEqual(retry.returncode, 125, retry.stderr)
        time.sleep(0.3)
        self.assertEqual(Path(self.bytes).read_text(), before)
        subprocess.run(["tmux", "-S", self.sock, "set-environment", "-g", "PATH", os.environ["PATH"]], check=True)
        subprocess.run([sys.executable, str(REPO / "src/tmux_pane_keys.py"), "recover", self.sock], check=True)
        recovered = run("-S", self.sock, "-t", "=t:0", "--", "-l", "--", "RECOVERED")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        time.sleep(0.3)
        self.assertEqual(Path(self.bytes).read_text(), before + "RECOVERED")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class LateClaim(unittest.TestCase):
    """A killed or timed-out sender's request can still be queued in tmux; it must never send, nor
    claim the next sender's ticket. The server's mv is slowed so the old request claims late."""
    MV_FIRST = "sleep 2"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.bytes = os.path.join(self.dir, "bytes")
        bin_dir = Path(self.dir) / "bin"
        bin_dir.mkdir()
        (bin_dir / "mv").write_text(f'#!/bin/sh\n{self.MV_FIRST.format(sock=self.sock)}\nexec "{shutil.which("mv")}" "$@"\n')
        (bin_dir / "mv").chmod(0o755)
        subprocess.run(["tmux", "-S", self.sock, "new-session", "-d", "-s", "t", "-x", "120", "-y", "20",
                        f"stty raw -echo; cat > {self.bytes}"], check=True)
        subprocess.run(["tmux", "-S", self.sock, "set-environment", "-g", "PATH", f"{bin_dir}:{os.environ['PATH']}"], check=True)
        time.sleep(0.3)

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def send(self, text, timeout="5"):
        return ["bash", str(HELPER), *PY, "-S", self.sock, "-t", "=t:0", "--timeout", timeout, "--", "-l", "--", text]

    def test_a_killed_senders_queued_request_cannot_take_the_next_ticket(self):
        a = subprocess.Popen(self.send("STALE-A"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.6)
        a.kill()
        a.wait()
        b = subprocess.run(self.send("FRESH-B"), capture_output=True, text=True, timeout=30)
        time.sleep(3)
        landed = Path(self.bytes).read_text()
        self.assertNotIn("STALE-A", landed)
        self.assertEqual((b.returncode, landed), (0, "FRESH-B"), b.stderr)

    def test_a_killed_senders_late_claim_sends_nothing_with_no_successor(self):
        a = subprocess.Popen(self.send("STALE-A"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.6)
        a.kill()
        a.wait()
        # Both the claim and the orphan rename go through the slowed mv.
        time.sleep(5)
        self.assertEqual(Path(self.bytes).read_text(), "")
        b = subprocess.run(self.send("FRESH-B"), capture_output=True, text=True, timeout=30)
        time.sleep(0.5)
        self.assertEqual((b.returncode, Path(self.bytes).read_text()), (0, "FRESH-B"), b.stderr)

    def test_a_killed_but_unreaped_sender_cannot_send_late(self):
        a = subprocess.Popen(self.send("STALE-ZOMBIE"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.6)
        os.kill(a.pid, signal.SIGKILL)
        time.sleep(5)  # the claim and its liveness check run while A is still a zombie
        a.wait()
        self.assertEqual(Path(self.bytes).read_text(), "")

    def test_a_timed_out_senders_late_claim_cannot_take_the_next_ticket(self):
        a = subprocess.run(self.send("STALE-A", timeout="1"), capture_output=True, text=True, timeout=30)
        self.assertEqual(a.returncode, 124, a.stderr)
        b = subprocess.run(self.send("FRESH-B"), capture_output=True, text=True, timeout=30)
        time.sleep(3)
        landed = Path(self.bytes).read_text()
        self.assertNotIn("STALE-A", landed)
        self.assertEqual((b.returncode, landed), (0, "FRESH-B"), b.stderr)


class ModeReentered(LateClaim):
    """The pane enters copy mode after the request is queued, just before it claims: the same
    uninterrupted tmux step must still leave the mode and deliver."""
    MV_FIRST = "tmux -S {sock} copy-mode -t t:0"

    def test_copy_mode_entered_before_the_claim_is_left_and_the_keys_land(self):
        r = subprocess.run(self.send("hello"), capture_output=True, text=True, timeout=30)
        time.sleep(0.3)
        mode = subprocess.run(["tmux", "-S", self.sock, "display-message", "-p", "-t", "=t:0", "#{pane_in_mode}"],
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual((r.returncode, Path(self.bytes).read_text(), mode), (0, "hello", "0"), r.stderr)

    test_a_killed_senders_queued_request_cannot_take_the_next_ticket = None
    test_a_killed_senders_late_claim_sends_nothing_with_no_successor = None
    test_a_killed_but_unreaped_sender_cannot_send_late = None
    test_a_timed_out_senders_late_claim_cannot_take_the_next_ticket = None


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class HookedServer(unittest.TestCase):
    """tmux runs hooks between the commands of a list and after each one."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.bytes = os.path.join(self.dir, "bytes")
        self.tmux("new-session", "-d", "-s", "t", "-x", "120", "-y", "20", f"stty raw -echo; cat > {self.bytes}")
        time.sleep(0.3)

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.sock, *args], capture_output=True, text=True, check=True).stdout.strip()

    def send(self, text):
        return ["bash", str(HELPER), *PY, "-S", self.sock, "-t", "=t:0", "--", "-l", "--", text]

    def test_a_hook_that_re_enters_copy_mode_withholds_the_send_and_reports_failure(self):
        self.tmux("set-hook", "-g", "after-copy-mode", "copy-mode -t t:0")
        self.tmux("copy-mode", "-t", "t:0")
        r = subprocess.run(self.send("hello"), capture_output=True, text=True, timeout=30)
        time.sleep(0.3)
        self.assertEqual((r.returncode, Path(self.bytes).read_text()), (1, ""), r.stderr)
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "clear")

    def test_a_killed_client_after_the_keys_applied_keeps_the_fence(self):
        self.tmux("set-hook", "-g", "after-send-keys", "run-shell 'sleep 4'")
        p = subprocess.Popen(self.send("FIRST"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 10
        while Path(self.bytes).read_text() != "FIRST" and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(Path(self.bytes).read_text(), "FIRST")
        subprocess.run(["pkill", "-KILL", "-f", f"tmux -u -S {self.sock} if-shell"])
        _out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, tmux_pane_keys.UNCERTAIN, err)
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "uncertain")
        time.sleep(4)
        self.assertEqual(subprocess.run(self.send("FIRST"), capture_output=True, text=True, timeout=30).returncode,
                         tmux_pane_keys.UNCERTAIN)
        self.assertEqual(Path(self.bytes).read_text(), "FIRST")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class ServerEnvironment(unittest.TestCase):
    """The tmux server runs the claim's liveness check in its own environment, not the sender's."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.bytes = os.path.join(self.dir, "bytes")
        subprocess.run(["tmux", "-S", self.sock, "new-session", "-d", "-s", "t", "-x", "120", "-y", "20",
                        f"stty raw -echo; cat > {self.bytes}"], check=True,
                       env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
        time.sleep(0.3)

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_server_in_another_zone_and_locale_still_receives_the_keys(self):
        r = subprocess.run(["bash", str(HELPER), *PY, "-S", self.sock, "-t", "=t:0", "--", "-l", "--", "TZ-MISMATCH"],
                           capture_output=True, text=True, timeout=30,
                           env={**os.environ, "TZ": "America/Los_Angeles", "LC_ALL": "fr_FR.UTF-8"})
        time.sleep(0.3)
        self.assertEqual((r.returncode, Path(self.bytes).read_text()), (0, "TZ-MISMATCH"), r.stderr)
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "clear")


class GuardState(unittest.TestCase):
    """Production writers drive the guard through the states a queued request can leave behind."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pk", dir="/tmp")
        self.sock = os.path.join(self.dir, "s")
        self.guard = tmux_pane_keys.guard_path(self.sock)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def acquire(self):
        with tmux_pane_keys.prepare_guard(self.sock).open("ab") as mutex:
            return tmux_pane_keys.acquire_guard(self.sock, mutex.fileno())

    def generation(self):
        work = Path(tempfile.mkdtemp(prefix="tmux-pane-keys."))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        tmux_pane_keys.prepare_guard(self.sock)
        tmux_pane_keys.begin_guard(self.sock, work / "ticket")
        return work

    def recover(self):
        return subprocess.run([sys.executable, str(REPO / "src" / "tmux_pane_keys.py"), "recover", self.sock],
                              capture_output=True, text=True, timeout=30)

    def test_a_late_orphan_reconciles_the_fence_it_raised(self):
        work = self.generation()
        (work / "ticket").rename(work / "ticket.claimed")
        self.assertEqual(self.acquire(), tmux_pane_keys.UNCERTAIN)
        (work / "ticket.claimed").rename(work / "ticket.orphaned")
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "clear")
        self.assertEqual(self.acquire(), 0)
        self.assertFalse((self.guard / "uncertain").exists() or (self.guard / "pending.json").exists())
        self.assertFalse(work.exists())

    def test_a_claim_that_never_orphans_stays_fenced(self):
        work = self.generation()
        (work / "ticket").rename(work / "ticket.claimed")
        for _ in range(2):
            self.assertEqual(self.acquire(), tmux_pane_keys.UNCERTAIN)
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "uncertain")
        self.assertTrue((work / "ticket.claimed").exists())

    def test_a_revoked_generation_leaves_no_work_directory(self):
        work = self.generation()
        self.assertEqual(self.acquire(), 0)
        self.assertFalse(work.exists())

    def test_recovery_replaces_every_unreadable_guard_shape(self):
        def dangling():
            self.guard.symlink_to(Path(self.dir) / "gone")
        def plain_file():
            self.guard.write_text("x")
        def mutex_directory():
            (self.guard / "mutex").mkdir(parents=True)
        def link_to_a_file():
            (Path(self.dir) / "f").write_text("x")
            self.guard.symlink_to(Path(self.dir) / "f")
        for make in (dangling, plain_file, mutex_directory, link_to_a_file):
            with self.subTest(make.__name__):
                make()
                self.assertEqual(tmux_pane_keys.fence_status(self.sock), "uncertain")
                r = self.recover()
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(tmux_pane_keys.fence_status(self.sock), "clear")
                self.assertEqual(self.acquire(), 0)
                target = self.guard.resolve()
                self.guard.unlink() if self.guard.is_symlink() else shutil.rmtree(self.guard)
                shutil.rmtree(target, ignore_errors=True)
                (Path(self.dir) / "f").unlink(missing_ok=True)

    def test_recovery_refuses_an_active_holder(self):
        work = self.generation()
        (work / "ticket").rename(work / "ticket.claimed")
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys,time; sys.path.insert(0, sys.argv[2]); from file_lock import lock_fd;"
             " f = open(sys.argv[1], 'ab'); lock_fd(f.fileno()); print('held', flush=True); time.sleep(30)",
             str(self.guard / "mutex"), str(REPO / "src")], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            r = self.recover()
            self.assertEqual(r.returncode, tmux_pane_keys.BUSY, r.stderr)
            self.assertTrue((self.guard / "mutex").is_file() and (self.guard / "pending.json").exists())
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()


class Timeout(unittest.TestCase):
    def _interrupt_sender(self, sig, phase, claimed=False):
        with tempfile.TemporaryDirectory() as d:
            sock = str(Path(d) / "s")
            ready = Path(d) / "ready"
            fake = Path(d) / "tmux"
            claim = 'sh -c "$5"' if claimed else ":"
            fake.write_text(f'''#!/bin/bash
if [ "$4" = {phase} ] && [ ! -e '{ready}' ]; then
  {claim}
  touch '{ready}'
  exec sleep 3
fi
[ "$4" = display-message ] && {{ echo 0; exit 0; }}
[ "$4" = if-shell ] && sh -c "$5" && echo SENT
''')
            fake.chmod(0o755)
            args = ["--tmux", str(fake), *PY, "-S", sock, "-t", "=t:0", "--timeout", "5", "--", "Enter"]
            p = subprocess.Popen(["bash", str(HELPER), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists())
                p.send_signal(sig)
                p.communicate(timeout=5)
                r = run(*args)
                self.assertEqual(r.returncode, 125 if claimed else 0, r.stderr)
                self.assertEqual(tmux_pane_keys.fence_status(sock), "uncertain" if claimed else "clear")
                if not claimed:
                    self.assertEqual(r.stdout.strip(), "SENT")
            finally:
                if p.poll() is None:
                    p.kill()
                p.communicate()

    def test_term_revokes_an_unclaimed_send_and_allows_the_next_sender(self):
        self._interrupt_sender(signal.SIGTERM, "if-shell")

    def test_kill_revokes_an_unclaimed_send_and_allows_the_next_sender(self):
        self._interrupt_sender(signal.SIGKILL, "if-shell")

    def test_kill_after_claim_keeps_the_uncertain_fence(self):
        self._interrupt_sender(signal.SIGKILL, "if-shell", claimed=True)

    def test_term_after_claim_keeps_the_uncertain_fence(self):
        self._interrupt_sender(signal.SIGTERM, "if-shell", claimed=True)

    def test_concurrent_send_is_refused_and_success_releases_the_lock(self):
        with tempfile.TemporaryDirectory() as d:
            sock = str(Path(d) / "s")
            claimed = Path(d) / "claimed"
            fake = Path(d) / "tmux"
            fake.write_text(f'''#!/bin/bash
[ "$4" = display-message ] && {{ echo 0; exit 0; }}
[ "$4" = if-shell ] && {{ sh -c "$5"; touch '{claimed}'; sleep 1; }}
''')
            fake.chmod(0o755)
            args = ["--tmux", str(fake), *PY, "-S", sock, "-t", "=t:0", "--", "Enter"]
            first = subprocess.Popen(["bash", str(HELPER), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 3
                while not claimed.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(claimed.exists())
                self.assertEqual(run(*args).returncode, 75)
                _, stderr = first.communicate(timeout=5)
                self.assertEqual(first.returncode, 0, stderr)
                self.assertEqual(tmux_pane_keys.fence_status(sock), "clear")
                self.assertEqual(run(*args).returncode, 0)
            finally:
                if first.poll() is None:
                    first.kill()
                first.communicate()

    def test_claimed_timeout_blocks_every_later_sender_until_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            sock = str(Path(d) / "s")
            fake = Path(d) / "tmux"
            log = Path(d) / "calls"
            fake.write_text(f'''#!/bin/bash
echo "$*" >> '{log}'
[ "$4" = display-message ] && {{ echo 0; exit 0; }}
[ "$4" = if-shell ] && {{ sh -c "$5"; exec sleep 30; }}
''')
            fake.chmod(0o755)
            r = run("--tmux", str(fake), "-S", sock, "-t", "=t:0", "--timeout", "1", "--", "Enter")
            self.assertEqual(r.returncode, 125, r.stderr)
            calls = log.read_text()
            for target, key in (("=t:0", "Enter"), ("=other:0", "Escape")):
                retry = run("--tmux", str(fake), "-S", sock, "-t", target, "--", key)
                self.assertEqual(retry.returncode, 125, retry.stderr)
                self.assertEqual(log.read_text(), calls)
            self.assertTrue(Path(sock + ".pane-keys-lock").is_dir())

    def test_a_send_that_never_returns_fails_with_124_inside_the_bound(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            fake.write_text('#!/bin/bash\ncase "$*" in *display-message*) echo 0;; *send-keys*) exec sleep 30;; esac\n')
            fake.chmod(0o755)
            start = time.monotonic()
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=core:0", "--timeout", "1", "--", "-l", "--", "hi")
            self.assertEqual(r.returncode, 124, r.stderr)
            self.assertIn("timed out after 1s", r.stderr)
            self.assertLess(time.monotonic() - start, 5)

    def test_send_keys_status_passes_through_and_usage_is_2(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            log = Path(d) / "log"
            fake.write_text(f'#!/bin/bash\necho "$*" >> {log}\ncase "$*" in *display-message*) echo 1;; *send-keys*) exit 3;; esac\n')
            fake.chmod(0o755)
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--", "Enter")
            self.assertEqual(r.returncode, 3)
            read, call = log.read_text().splitlines()
            self.assertIn(" display-message ", read, "asks whether a person is typing")
            self.assertRegex(call, rf"^-u -S {re.escape(str(Path(d) / 's'))} if-shell PATH=.*; export PATH; mv '([^']+/ticket)' '\1\.claimed' && "
                                   r'case "\$\(LC_ALL=C TZ=UTC ps -o lstart=,stat= -p \d+ 2>/dev/null\)" in ')
            # Enter is withheld while the account screen is drawn: the mode check carries that too.
            held = "#{||:#{pane_in_mode},%s}" % tmux_pane_keys.ACCOUNT_SCREEN_SHOWN
            self.assertIn(" copy-mode -q -t '=c:0' ; if-shell -F -t '=c:0' %s " % tmux_pane_keys.tmux_quote(held), call)
            log.unlink()
            run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--", "-l", "text")
            self.assertIn(" if-shell -F -t '=c:0' '#{pane_in_mode}' ", log.read_text(), "typed text is not held")
            self.assertTrue(call.endswith("""'send-keys -t '"'"'=c:0'"'"' '"'"'Enter'"'"''"""), call)
        self.assertEqual(run("-S", str(Path(d) / "s"), "-t", "=c:0").returncode, 2)
        self.assertEqual(run("-S", str(Path(d) / "s"), "-t", "=c:0", "--timeout", "0.5", "--", "Enter").returncode, 2)

    def test_a_send_whose_descendant_holds_stdout_times_out_inside_the_bound(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            fake.write_text('#!/bin/bash\ncase "$*" in *display-message*) echo 0;; *send-keys*) sleep 8;; esac\n')
            fake.chmod(0o755)
            start = time.monotonic()
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--timeout", "1", "--", "Enter", timeout=12)
            self.assertEqual(r.returncode, 124, r.stderr)
            self.assertLess(time.monotonic() - start, 4)

    def test_term_resistant_send_is_killed_before_it_can_deliver_late(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            marker = Path(d) / "delivered"
            fake.write_text(f'''#!/bin/bash
case "$*" in
  *display-message*) echo 0;;
  *send-keys*) exec "{sys.executable}" -c 'import signal,time; from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(4); Path("{marker}").touch()';;
esac
''')
            fake.chmod(0o755)
            start = time.monotonic()
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--timeout", "1", "--", "Enter", timeout=5)
            self.assertEqual(r.returncode, 124, r.stderr)
            self.assertLess(time.monotonic() - start, 3.5)
            time.sleep(4)
            self.assertFalse(marker.exists())

    def test_a_send_tmux_never_claimed_is_not_reported_as_sent(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            fake.write_text('#!/bin/bash\ncase "$*" in *display-message*) echo 0;; esac\nexit 0\n')
            fake.chmod(0o755)
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--", "Enter")
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("tmux did not send the keys", r.stderr)

    def test_mode_exit_and_send_are_one_tmux_call(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "tmux"
            log = Path(d) / "log"
            fake.write_text(f'#!/bin/bash\ncase "$*" in *display-message*) echo display-message >> {log}; exit;; esac\necho "$4" >> {log}\n'
                            '[ "$4" = if-shell ] && sh -c "$5" && echo SENT\n')
            fake.chmod(0o755)
            r = run("--tmux", str(fake), "-S", str(Path(d) / "s"), "-t", "=c:0", "--", "Enter")
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "SENT"), r.stderr)
            self.assertEqual(log.read_text().split(), ["display-message", "if-shell"], "one read, then one call that sends")

    def test_python_argv(self):
        self.assertEqual(tmux_pane_keys.argv("/s", "=c:0", "Escape", tmux="/bin/tmux"),
                         ["bash", str(HELPER), "--tmux", "/bin/tmux", "--python", sys.executable, "-S", "/s", "-t", "=c:0",
                          "--", "Escape"])
        r = subprocess.run(["bash", str(HELPER), "-S", "/s", "-t", "=c:0", "--", "Escape"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, "no interpreter, no guard: the script never resolves one itself")
        self.assertIn("--python", r.stderr)


class OneSender(unittest.TestCase):
    # A send names its pane with -t (or types with -l / -N); `bind ... send-keys -M` and prose do not.
    # tmux takes `send` and any unique prefix of `send-keys` as the command name.
    CALL = re.compile(r"""\bsend(?:-k(?:e(?:ys?)?)?)?["',]*\s+["']?-[tlNHK]\b""")

    def test_no_other_code_runs_send_keys(self):
        hits = []
        for root in ("src", "skills", "scripts", "packages/ag2-sparrow/ag2_sparrow"):
            for path in (REPO / root).rglob("*"):
                # pane_typist.py is a person's own typing: it holds the lease this sender yields to, under the same mutex.
                # tmux_pane_keys.py is this sender's own guard: it cuts text a person left, holding that mutex.
                if (path.suffix not in (".sh", ".py", ".ts", ".mjs", ".js") or path.name in (HELPER.name, "pane_typist.py", "tmux_pane_keys.py")
                        or "node_modules" in path.parts):
                    continue
                for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                    code = line.split("#", 1)[0] if path.suffix in (".sh", ".py") else line.split("//", 1)[0]
                    # An action handed to the sender's own fenced path (fence_argv) runs there, guarded.
                    if self.CALL.search(code) and not re.search(r"\b(?:fenced|fence_argv)\(", code):
                        hits.append(f"{path.relative_to(REPO)}:{n}: {line.strip()}")
        self.assertEqual(hits, [], "send keys through src/tmux-pane-keys.sh:\n" + "\n".join(hits))


if __name__ == "__main__":
    unittest.main()
