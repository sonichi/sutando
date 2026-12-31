#!/usr/bin/env python3
"""Guarded sends into a real psmux pane on Windows: what arrives is what was sent, and nothing arrives
when the guard says no. Skipped without psmux 3.4.0 or later; with PSMUX_REQUIRED=1 that fails."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys as keys  # noqa: E402
from delivery import pane_gate  # noqa: E402
from host_bash import bash_exe  # noqa: E402

WINDOWS = sys.platform == "win32"
# psmux starts a pane's command with $SHELL when it is set (Git Bash sets it); these commands are PowerShell's.
os.environ.pop("SHELL", None)
REQUIRED = os.environ.get("PSMUX_REQUIRED") == "1"
TMUX = shutil.which("tmux") if WINDOWS else None
# Older ones ignore -S for kill-server, so the clean-up here would end the user's own sessions.
OLDEST = (3, 4, 0)


def psmux_version(said):
    """(3, 4, 0) from what `tmux -V` prints, or None when that isn't psmux."""
    found = re.search(r"^psmux (\d+)\.(\d+)\.(\d+)", said, re.MULTILINE)
    return tuple(int(part) for part in found.groups()) if found else None


def installed_psmux():
    if not TMUX:
        return None
    try:
        return psmux_version(subprocess.run([TMUX, "-V"], capture_output=True, text=True, encoding="utf-8",
                                            errors="replace", stdin=subprocess.DEVNULL, timeout=30).stdout)
    except (OSError, subprocess.SubprocessError):
        return None


VERSION = installed_psmux()
SCREEN = "This session belongs to another account"
# Runs in the pane and reads raw terminal input, as the CLIs do; all it is given goes to a file.
READER = '''
import ctypes, sys
kernel, got, text = ctypes.windll.kernel32, ctypes.c_ulong(), ctypes.create_unicode_buffer(256)
kernel.GetStdHandle.restype = ctypes.c_void_p
keyboard = ctypes.c_void_p(kernel.GetStdHandle(-10))
assert kernel.SetConsoleMode(keyboard, 0x200)
sys.stdout.reconfigure(encoding="utf-8")
print(sys.argv[2] if len(sys.argv) > 2 else "ready", flush=True)
with open(sys.argv[1], "ab") as log:
    while kernel.ReadConsoleW(keyboard, text, 200, ctypes.byref(got), None):
        log.write(ctypes.string_at(text, got.value * 2))
        log.flush()
'''
# The same, drawn as Codex's input box: what is typed stands in the box, and Enter empties it.
BOX = '''
import ctypes, sys
kernel, got, text = ctypes.windll.kernel32, ctypes.c_ulong(), ctypes.create_unicode_buffer(256)
kernel.GetStdHandle.restype = ctypes.c_void_p
keyboard = ctypes.c_void_p(kernel.GetStdHandle(-10))
assert kernel.SetConsoleMode(keyboard, 0x200)
assert kernel.SetConsoleMode(ctypes.c_void_p(kernel.GetStdHandle(-11)), 7)
sys.stdout.reconfigure(encoding="utf-8")
def draw(typed):
    hint = "\\x1b[2mAsk Codex to do anything\\x1b[0m"
    print("\\x1b[2J\\x1b[H\\x1b[1m\\u203a\\x1b[0m " + (typed or hint) + "\\n\\n  gpt-5 \\u00b7 90% left", flush=True)
typed = sys.argv[2] if len(sys.argv) > 2 else ""
draw(typed)
with open(sys.argv[1], "ab") as log:
    while kernel.ReadConsoleW(keyboard, text, 200, ctypes.byref(got), None):
        keys = ctypes.wstring_at(text, got.value)
        log.write(keys.encode("utf-16-le", "surrogatepass"))
        log.flush()
        typed = "" if "\\r" in keys else typed + keys
        draw(typed)
'''


class PsmuxIsThere(unittest.TestCase):
    @unittest.skipUnless(REQUIRED, "only where the job installs it")
    def test_the_job_has_it(self):
        self.assertTrue(TMUX, "PSMUX_REQUIRED=1, but no tmux on PATH")
        self.assertGreaterEqual(VERSION or (0,), OLDEST)

    def test_the_version_is_read_from_psmuxs_own_line(self):
        for said, version in (("tmux 3.4.0\npsmux 3.4.0 (20aa1d7 2026-10-13)\n", (3, 4, 0)),
                              ("tmux 3.4.0\r\npsmux 3.10.2 (abc)\r\n", (3, 10, 2)), ("psmux 3.3.9\n", (3, 3, 9)),
                              ("tmux 3.5a\n", None), ("", None)):
            self.assertEqual(psmux_version(said), version, said)
        self.assertLess((3, 3, 9), OLDEST)
        self.assertGreater((3, 10, 2), OLDEST)


@unittest.skipUnless(VERSION and VERSION >= OLDEST, "needs psmux 3.4.0 or later as tmux on PATH")
class RealPane(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # A new machine's first PowerShell can take longer than a send may; the server starts one per send.
        shell = shutil.which("pwsh") or "powershell"
        subprocess.run([shell, "-NoProfile", "-Command", "exit 0"], stdin=subprocess.DEVNULL, timeout=120)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pane keys ", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "reader.py").write_text(READER, encoding="utf-8")
        (self.tmp / "box.py").write_text(BOX, encoding="utf-8")
        self.sock = (self.tmp / "t.sock").as_posix()
        self.addCleanup(self.tmux, "kill-server")

    def tmux(self, *args):
        return subprocess.run([TMUX, "-u", "-S", self.sock, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=60)

    def pane(self, *drawn, name="one", program="reader.py", want="ready"):
        """Start a session running the reader; (target, its log, the pane's pid) once it waits for keys."""
        log = self.tmp / f"{name}.log"
        words = [sys.executable, self.tmp / program, log, *drawn]
        command = "& " + " ".join("'%s'" % str(w).replace("'", "''") for w in words)
        made = self.tmux("new-session", "-d", "-s", name, "-x", "120", "-y", "30", command)
        self.assertEqual(made.returncode, 0, made.stderr)
        want = drawn[0] if drawn else want
        shot = self.until(lambda: self.tmux("capture-pane", "-p", "-t", name).stdout, lambda text: want in text)
        self.assertIn(want, shot)
        pane, pid = self.tmux("display-message", "-p", "-t", name, "#{pane_id} #{pane_pid}").stdout.split()
        return f"={name}:0.{pane}", log, int(pid)

    @staticmethod
    def until(read, good, seconds=30):
        end = time.monotonic() + seconds
        while True:
            value = read()
            if good(value) or time.monotonic() > end:
                return value
            time.sleep(0.1)

    @staticmethod
    def typed(log):
        return log.read_bytes().decode("utf-16-le", "surrogatepass") if log.exists() else ""

    def arrives(self, log, text):
        self.assertEqual(self.until(lambda: self.typed(log), lambda got: len(got) >= len(text)), text)

    def nothing_more_arrives(self, log, text=""):
        # Long enough for a send the server still held to show up.
        time.sleep(3)
        self.assertEqual(self.typed(log), text)

    def run_argv(self, argv, **env):
        began = time.monotonic()
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env={**os.environ, **env}, timeout=120)
        print(f"  {time.monotonic() - began:.1f} s, exit {done.returncode}: {ascii(argv[-1][:40])} {env}", file=sys.stderr)
        return done

    def send(self, target, *words, env=None, **options):
        return self.run_argv(keys.argv(self.sock, target, *words, tmux=TMUX, **options), **(env or {}))

    def test_every_character_arrives_once_on_both_routes(self):
        target, log, pid = self.pane()
        # A Git Bash that isn't there: the direct route must not need one.
        routes = ({keys.DIRECT_ENV: "1", "SUTANDO_BASH": "C:/none/bash.exe"}, {keys.DIRECT_ENV: "0"})
        text = "C:\\Users\\A B\\t\\x.txt \\\"q\\\" it's \"quoted\", $HOME `x` $(y) %PATH% 100% #{pane_id} {a} & | > café “日本” ~"
        got = ""
        for env in routes:  # straight from Python, and through the script
            for word, seen in ((text, text), ("/clear", "/clear"), ("echo hi\\;", "echo hi;"), ("0x0d", "0x0d"),
                               ("-x=0x0d", "-x=0x0d"), ("--flag=1 -n 2; next \\; last", "--flag=1 -n 2; next \\; last"),
                               ("C:\\dir\\", "C:\\dir\\"), ("#S ## #(id) ~", "#S ## #(id) ~")):
                done = self.send(target, "-l", "--", word, env=env, expected_pid=pid)
                self.assertEqual(done.returncode, 0, (env, done.stderr))
                got += seen
                self.arrives(log, got)
            done = self.send(target, "Enter", env=env, expected_pid=pid)
            self.assertEqual(done.returncode, 0, (env, done.stderr))
            got += "\r"
            self.arrives(log, got)
        self.nothing_more_arrives(log, got)

    def test_the_name_of_a_key_sent_as_text_is_typed_out(self):
        target, log, _pid = self.pane()
        got = ""
        for direct in ("1", "0"):
            for word in ("Enter", "enter", "C-c"):
                done = self.send(target, "-l", "--", word, env={keys.DIRECT_ENV: direct})
                self.assertEqual(done.returncode, 0, (direct, word, done.stderr))
                got += word
                self.arrives(log, got)
        self.nothing_more_arrives(log, got)

    def test_another_process_in_the_pane_gets_nothing(self):
        target, log, pid = self.pane()
        for direct in ("1", "0"):
            for words in (("-l", "--", "secret"), ("Enter",)):
                self.assertEqual(self.send(target, *words, env={keys.DIRECT_ENV: direct}, expected_pid=pid + 1).returncode,
                                 keys.WITHHELD, (direct, words))
        self.nothing_more_arrives(log)

    def test_a_send_whose_sender_is_gone_types_nothing(self):
        target, log, _pid = self.pane()
        me, started = os.getpid(), keys._windows_started(os.getpid())
        for at, (name, start, seen) in enumerate((("gone", started + 1, ""), ("here", started, "x"))):
            work = self.tmp / name
            work.mkdir()
            (work / "ticket").touch()
            plan = keys.windows_send_plan(work, ["--tmux", TMUX, "--python", sys.executable, "-S", self.sock,
                                                 "-t", target, "--", "x"], me, start)
            subprocess.run([plan["tmux"], *plan["argv"]], timeout=60, stdin=subprocess.DEVNULL)
            ticket = "ticket.claimed" if seen else "ticket.orphaned"
            self.assertTrue(self.until((work / ticket).exists, bool), (at, sorted(p.name for p in work.iterdir())))
            self.nothing_more_arrives(log, seen)

    def test_a_claim_that_cannot_start_sends_nothing(self):
        target, log, _pid = self.pane()
        gone = (self.tmp / "no python.exe").as_posix()
        for direct in ("1", "0"):
            argv = [gone if word == sys.executable and at else word
                    for at, word in enumerate(keys.argv(self.sock, target, "-l", "--", "secret", tmux=TMUX))]
            self.assertIn(gone, argv)
            self.assertNotEqual(self.run_argv(argv, **{keys.DIRECT_ENV: direct}).returncode, 0, direct)
        self.nothing_more_arrives(log)

    def test_a_folder_with_a_curly_quote(self):
        target, log, _pid = self.pane()
        folder = self.tmp / "O\u2019Brien's"
        folder.mkdir()
        got = ""
        for direct in ("1", "0"):
            done = self.send(target, "-l", "--", "x", env={keys.DIRECT_ENV: direct, "TEMP": str(folder), "TMP": str(folder)})
            self.assertEqual(done.returncode, 0, done.stderr)
            got += "x"
            self.arrives(log, got)

    def test_the_script_given_git_bashs_own_spelling_of_the_program(self):
        target, log, pid = self.pane()
        spelled = subprocess.run([bash_exe(), "-c", 'cygpath -u "$1"', "-", TMUX], capture_output=True, text=True).stdout.strip()
        self.assertTrue(spelled.startswith("/"), spelled)
        words = [bash_exe(), str(keys.SCRIPT), "--tmux", spelled, "--python", sys.executable, "-S", self.sock, "-t", target, "--"]
        lease = f"{'0' * 32}:{int(time.time()) + 60}:{pid}"
        self.tmux("set-option", "-p", "-t", target, keys.TYPIST_OPTION, lease)
        self.assertEqual(self.run_argv([*words, "-l", "--", "secret"]).returncode, keys.BUSY)
        self.tmux("set-option", "-pu", "-t", target, keys.TYPIST_OPTION)
        self.assertEqual(self.run_argv([*words, "-l", "--", "ok"]).returncode, 0)
        self.arrives(log, "ok")

    def test_no_confirm_or_cancel_key_reaches_the_account_screen(self):
        target, log, _pid = self.pane(SCREEN)
        for direct in ("1", "0"):
            for key in ("Enter", "Escape"):
                self.assertEqual(self.send(target, key, env={keys.DIRECT_ENV: direct}).returncode, keys.WITHHELD, key)
        self.nothing_more_arrives(log)
        answer = keys.fence_keys_argv(self.sock, target, "#{==:#{pane_in_mode},0}", "Enter", tmux=TMUX, account_answer=True)
        self.assertEqual(self.run_argv(answer).returncode, 0)
        self.arrives(log, "\r")

    def test_the_account_answer_goes_to_no_other_screen(self):
        target, log, _pid = self.pane()
        answer = keys.fence_keys_argv(self.sock, target, "#{==:#{pane_in_mode},0}", "Enter", tmux=TMUX, account_answer=True)
        self.assertEqual(self.run_argv(answer).returncode, keys.WITHHELD)
        self.nothing_more_arrives(log)

    def test_a_fenced_action_runs_only_when_its_condition_holds(self):
        target, log, _pid = self.pane()
        for condition, code in (("#{==:1,0}", keys.WITHHELD), ("#{==:1,1}", 0)):
            done = self.run_argv(keys.fence_argv(self.sock, target, condition, f"send-keys -t '{target}' -l y", tmux=TMUX))
            self.assertEqual(done.returncode, code, done.stderr)
        self.arrives(log, "y")
        self.nothing_more_arrives(log, "y")

    def test_an_action_that_failed_is_not_reported_as_done(self):
        target, log, _pid = self.pane()
        done = self.run_argv(keys.fence_argv(self.sock, target, "#{==:1,1}", "send-keys -t %999 Enter", tmux=TMUX))
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.nothing_more_arrives(log)

    def test_a_person_typing_there_holds_every_automated_key(self):
        target, log, pid = self.pane()
        lease = f"{'0' * 32}:{int(time.time()) + 60}:{pid}"
        self.assertEqual(self.tmux("set-option", "-p", "-t", target, keys.TYPIST_OPTION, lease).returncode, 0)
        for direct in ("1", "0"):
            self.assertEqual(self.send(target, "-l", "--", "secret", env={keys.DIRECT_ENV: direct}).returncode, keys.BUSY)
        self.nothing_more_arrives(log)
        self.assertEqual(self.tmux("set-option", "-pu", "-t", target, keys.TYPIST_OPTION).returncode, 0)
        self.assertEqual(self.send(target, "-l", "--", "ok").returncode, 0)
        self.arrives(log, "ok")

    def test_the_pane_is_read_as_utf8(self):
        target, _log, _pid = self.pane("─── › é 日本 ───")
        self.assertIn("─── › é 日本 ───", keys._pane_run(self.sock, ["--tmux", TMUX])("capture-pane", "-p", "-t", target))

    def test_a_send_goes_to_its_own_session(self):
        first, first_log, _ = self.pane(name="one")
        _second, second_log, _ = self.pane(name="two")  # the newest server answers a command without a target
        self.assertEqual(self.send(first, "-l", "--", "mine").returncode, 0)
        self.arrives(first_log, "mine")
        self.nothing_more_arrives(second_log)

    def test_a_line_reaches_codexs_box_only_when_it_is_empty(self):
        _target, log, _pid = self.pane(program="box.py", want="90% left")
        out = pane_gate.deliver("hello", "one", "codex", self.sock, refuse_if_pending=True)
        self.assertEqual((out.status, out.code), ("sent", 0), out.message)
        self.arrives(log, "hello\r")
        _target, log, _pid = self.pane("half typed", name="two", program="box.py")
        out = pane_gate.deliver("hello", "two", "codex", self.sock, refuse_if_pending=True)
        self.assertEqual((out.status, out.code), ("pending", 5), out.message)
        self.assertIn("half typed", out.message)
        self.nothing_more_arrives(log)

    def test_senders_at_the_same_time_never_mix_their_text(self):
        target, log, _pid = self.pane()
        words = [f"<{n * 4}>" for n in "abcde"]
        runs = [subprocess.Popen(keys.argv(self.sock, target, "-l", "--", word, tmux=TMUX), stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL) for word in words]
        codes = [run.wait(timeout=120) for run in runs]
        self.assertTrue(set(codes) <= {0, keys.BUSY}, codes)
        sent = [word for word, code in zip(words, codes) if code == 0]
        self.assertTrue(sent)
        time.sleep(3)
        got = self.typed(log)
        self.assertEqual(sorted(got[i:i + 6] for i in range(0, len(got), 6)), sorted(sent))


if __name__ == "__main__":
    unittest.main(verbosity=2)
