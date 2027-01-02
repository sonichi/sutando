#!/usr/bin/env python3
"""A line sent the way Windows sends it, on a real tmux server and a stand-in that draws Codex's box.

Codex shows a row of hints below its box only while the box is empty. Windows also starts several programs
between a look and its key, so every key carries the question of that look, to be asked once more, and a line
counts as sent only once the box was seen to take it.

Run: python3 tests/tmux-send-line-codex-windows.test.py
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO / "src/delivery")]
import core_limit_hold  # noqa: E402
import pane_gate  # noqa: E402

TMUX = shutil.which("tmux") if os.name != "nt" else None
BOX = r'''
import os, sys, termios, tty
top, menu, notice = sys.argv[1], sys.argv[2] == "menu", sys.argv[2] == "notice"
tty.setraw(0)
def draw(typed):
    if menu and typed:
        out = "\x1b[2J\x1b[H\r\n  Update available\r\n\r\n\u203a 1. Update now\r\n  2. Skip\r\n  Press enter to continue"
    else:
        out = ("\x1b[2J\x1b[H\x1b[1m\u203a\x1b[0m " + (typed or "\x1b[2mAsk Codex to do anything\x1b[0m") + "\r\n\r\n  gpt-5 \u00b7 90% left"
               + "\r\n  \u2190 for agents \u00b7 ? for shortcuts" * (not typed)
               + "\r\n  Press Enter to continue\u2026" * (notice and bool(typed)) + "\x1b[1;%dH" % (3 + len(typed)))
    os.write(1, out.encode())
def question():
    os.write(1, "\x1b[2J\x1b[H  Would you like to run this command?\r\n\r\n\u203a 1. Yes, proceed (y)\r\n  2. No (esc)\x1b[3;3H".encode())
typed = "my own words" if sys.argv[2] == "draft" else ""
if sys.argv[2] in ("taking", "waiting"):        # Claude Code with its cursor in the box, maybe with a dialog waiting above it
    def draw(typed):
        rule = "\u2500" * 60
        above = "\r\n Do you want to proceed?\r\n   1. Yes\r\n   2. No\r\n\r\n  Send or clear your message to answer \u00b7 ctrl+s to stash"
        out = ("gpt-5" + above * (sys.argv[2] == "waiting" and bool(typed)) + "\r\n" + rule + "\r\n\u276f\u00a0" + typed + "\x1b7\r\n" + rule
               + "\r\n  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)\x1b8")
        os.write(1, ("\x1b[2J\x1b[H" + out).encode())
if sys.argv[2] == "claude":
    rule = "\u2500" * 60
    os.write(1, ("\x1b[2J\x1b[H" + rule + "\r\n\u276f\u00a0\r\n" + rule + "\r\n  \u23f5\u23f5 bypass permissions on \u00b7 gpt-5\x1b[9;20H").encode())
elif sys.argv[2] == "no box":
    os.write(1, b"\x1b[2J\x1b[H  gpt-5 is loading\r\n")
else:
    draw(typed)
while True:
    keys = os.read(0, 200).decode()
    with open(os.path.join(top, "got"), "a") as log:
        log.write(repr(keys) + "\n")
    if sys.argv[2] in ("deaf", "waiting") and keys == "\r":
        continue
    if sys.argv[2] == "question" and keys == "\r":
        question()
        continue
    for key in keys:
        typed = "" if key == "\r" else typed[:-1] if key == "\x7f" else typed + key
    draw(typed)
'''


@unittest.skipUnless(TMUX, "tmux not installed")
class CodexOnWindows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cdx")
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.sock = str(self.top / "s")
        (self.top / "box.py").write_text(BOX, encoding="utf-8")
        # The sender asks the shell which system this is; its own copy is told. All else is the checkout's.
        (self.top / "repo/scripts").mkdir(parents=True)
        for path in REPO.iterdir():
            if path.name not in ("scripts", "src") and not path.name.startswith("."):
                (self.top / "repo" / path.name).symlink_to(path)
        (self.top / "repo/src").mkdir()
        for path in (*(REPO / "scripts").iterdir(), *(REPO / "src").iterdir()):
            (self.top / "repo" / path.relative_to(REPO)).symlink_to(path)
        keys = self.top / "repo/src/tmux-pane-keys.sh"      # the checkout's, and a note of what it was asked
        keys.unlink()
        keys.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" --end >> "{self.top}/asked"\nexec bash "{REPO}/src/tmux-pane-keys.sh" "$@"\n',
                        encoding="utf-8")
        self.sender = self.top / "repo/scripts/tmux-send-line.sh"
        text, told = re.subn(r'^WINDOWS="".*$', "WINDOWS=1", self.sender.read_text(encoding="utf-8"), count=1, flags=re.M)
        self.assertEqual(told, 1)
        self.sender.unlink()
        self.sender.write_text(text, encoding="utf-8")
        self.addCleanup(self.tmux, "kill-server")
        hold = self.top / "repo/src/core_limit_hold.py"      # the checkout's, asked about this test's own workspace
        hold.unlink()
        hold.write_text(f'import os, sys\nos.execv(sys.executable, [sys.executable, "{REPO}/src/core_limit_hold.py", *sys.argv[1:], '
                        f'"--workspace", "{self.top}/ws"])\n', encoding="utf-8")
        (self.top / "ws/state").mkdir(parents=True)
        self.sign_in("one")
        core_limit_hold.record_launch_account(self.top / "ws", core_limit_hold.account_fingerprint(str(self.top)), seat="c", config_dir=str(self.top))

    def sign_in(self, who):
        """An invented account in an invented sign-in file."""
        account = {"oauthAccount": {"accountUuid": f"uuid-{who}", "emailAddress": f"{who}@example.com", "organizationUuid": f"org-{who}"}}
        (self.top / ".claude.json").write_text(json.dumps(account if who else {}), encoding="utf-8")

    def tmux(self, *args):
        return subprocess.run([TMUX, "-S", self.sock, *args], capture_output=True, text=True, timeout=20).stdout

    def send(self, line, kind="box", runtime="codex", *more):
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "c", "-x", "90", "-y", "20",
                  sys.executable, str(self.top / "box.py"), str(self.top), kind)
        end = time.monotonic() + 15
        while "gpt-5" not in self.tmux("capture-pane", "-p", "-t", "c") and time.monotonic() < end:
            time.sleep(0.05)
        return self.again(line, runtime, *more)

    def again(self, line, runtime="codex", *more):
        done = subprocess.run(["bash", str(self.sender), "c", line, "--socket", self.sock, "--runtime", runtime, *more],
                              capture_output=True, text=True, timeout=60)
        got = self.top / "got"
        return done.returncode, done.stderr, got.read_text() if got.exists() else ""

    def test_the_line_goes_although_the_hints_leave_with_the_first_letter(self):
        code, said, got = self.send("hello there")
        self.assertEqual((code, got), (0, "'hello there'\n'\\r'\n"), said)

    def test_every_key_carries_the_question_of_its_look(self):
        self.assertEqual(self.send("/clear it")[0], 0)
        calls = [call.split("\n") for call in (self.top / "asked").read_text().split("--end\n")[:-1]]
        asked = [json.loads(base64.urlsafe_b64decode(call[call.index("--look-again") + 1])) for call in calls]
        self.assertEqual([(a[0], a[1], call[call.index("--") + 1]) for a, call in zip(asked, calls)],
                         [("codex", "", "-l"), ("codex", "/clear it", "Enter")])
        self.assertTrue(asked[0][-1] and asked[0][-1] == asked[1][-1], "what stood below the box goes with both")

    def test_a_notice_below_the_box_gets_no_enter(self):
        code, said, got = self.send("hello", "notice")
        self.assertIn(code, (9, 10), said)
        self.assertNotIn("\\r", got)

    def test_a_menu_that_takes_the_boxs_place_gets_no_enter(self):
        code, said, got = self.send("hello", "menu")
        self.assertEqual(code, 9, said)
        self.assertNotIn("\\r", got)

    def test_a_box_that_keeps_the_line_is_never_told_as_sent(self):
        code, said, got = self.send("hello", "deaf")
        self.assertEqual(code, 125, said)
        self.assertIn("not known whether it arrived", said)
        self.assertEqual(got, "'hello'\n'\\r'\n", "one Enter, and no key after it")

    def test_a_question_in_the_boxs_place_after_the_enter_is_never_told_as_sent(self):
        code, said, got = self.send("hello", "question")
        self.assertEqual((code, got), (125, "'hello'\n'\\r'\n"), said)
        # Its first answer is the one preselected, so the same line sent again must not press a key.
        code, said, got = self.again("hello")
        self.assertIn(code, (5, 7, 11), said)
        self.assertEqual(got, "'hello'\n'\\r'\n", said)

    def test_a_cursor_outside_claudes_box_names_the_setting(self):
        code, said, got = self.send("hello", "claude", "claude")
        self.assertEqual((code, got), (7, ""), said)
        self.assertIn("CLAUDE_CODE_NATIVE_CURSOR=1", said)

    def test_a_line_goes_while_the_account_is_the_one_it_was_started_with(self):
        code, said, got = self.send("hello", "taking", "claude")
        self.assertEqual((code, got), (0, "'hello'\n'\\r'\n"), said)

    def test_no_key_goes_once_the_account_is_another_one_or_is_not_known(self):
        record = self.top / "ws/state/core-launch-account.c.json"
        for why, change in (("another", lambda: self.sign_in("two")), ("signed out", lambda: self.sign_in("")),
                            ("never recorded", lambda: (self.sign_in("one"), record.unlink()))):
            with self.subTest(why):
                change()
                code, said, got = self.send("hello", "taking", "claude")
                self.assertEqual((code, got), (12, ""), said)
                self.assertIn("account", said)
                self.tmux("kill-session", "-t", "c")

    def test_an_account_that_changes_after_the_typing_gets_no_further_key(self):
        keys = self.top / "repo/src/tmux-pane-keys.sh"
        self.sign_in("two")
        other = (self.top / ".claude.json").read_text()
        self.sign_in("one")
        (self.top / "two").write_text(other)
        keys.write_text(keys.read_text().replace("exec bash", "bash") + f'rc=$?; cp "{self.top}/two" "{self.top}/.claude.json"; exit $rc\n')
        code, said, got = self.send("hello", "taking", "claude")
        self.assertEqual((code, got), (125, "'hello'\n"), said)

    def test_a_line_is_not_taken_out_of_the_way_of_a_dialog_that_waits_for_that(self):
        # The caller's condition ends once the line stands there, so the sender would take it out again.
        for where in ("", "windows"):
            if not where:       # other systems go on as before
                was = self.sender.read_text(encoding="utf-8")
                self.sender.write_text(was.replace("WINDOWS=1\n", 'WINDOWS=""\n', 1), encoding="utf-8")
            code, said, got = self.send("hello", "waiting", "claude", "--only-while", f"! grep -q hello '{self.top}/got'")
            if where:
                self.assertEqual((code, got), (125, "'hello'\n"), said)
            else:
                self.assertEqual((code, got), (12, "'hello'\n" + repr("\x7f" * 5) + "\n"), said)
                self.sender.write_text(was, encoding="utf-8")
            self.tmux("kill-session", "-t", "c")
            (self.top / "got").unlink()

    def test_a_dialog_that_waits_does_not_keep_the_line_from_going_once(self):
        code, said, got = self.send("hello", "waiting", "claude")
        self.assertEqual((code, got), (125, "'hello'\n'\\r'\n"), said)
        self.assertIn("not known whether it arrived", said)

    def test_nothing_is_typed_behind_a_text_or_without_a_box(self):
        for kind, want, why in (("draft", 5, "pending text"), ("no box", 7, "no codex prompt line")):
            with self.subTest(kind):
                code, said, got = self.send("hello", kind)
                self.assertEqual((code, got), (want, ""), said)
                self.assertIn(why, said)
                self.tmux("kill-session", "-t", "c")


class ADialogThatWaits(unittest.TestCase):
    def test_our_line_may_be_sent_from_under_it_but_never_taken_out(self):
        rule = "\u2500" * 60
        box = f"{rule}\n\u276f\u00a0hello\n{rule}\n  \u23f8 manual mode on"
        dialog = " Do you want to proceed?\n   1. Yes\n   2. No\n\n  Send or clear your message to answer \u00b7 ctrl+s to stash\n"
        for screen, below, want in ((dialog + box, "dialog", "may"), (dialog + box, "clear", "below"), (box, "clear", "may"),
                                    (dialog.replace("message to", "message\n  to") + box, "clear", "below")):
            self.assertEqual(pane_gate.may_key(screen, pane_gate.CLAUDE, "hello", 60, below=below)[0], want, below)


class TextBelowAnEmptyRow(unittest.TestCase):
    def test_the_box_is_neither_empty_nor_sent(self):
        rule = "\u2500" * 60
        claude = f"{rule}\n\u276f\u00a0\n  %s\n{rule}\n  \u23f5\u23f5 bypass permissions on"
        codex = "\u203a \n  %s\n\n  gpt-5 \u00b7 ~/x"
        for adapter, box in ((pane_gate.CLAUDE, claude), (pane_gate.CODEX, codex)):
            for text, want in (("my draft", "other"), ("\x1b[2mgrey words\x1b[0m", "may")):
                self.assertEqual(pane_gate.may_key(box % text, adapter, "", 60, below="dialog")[0], want, text)
            self.assertEqual(pane_gate.may_key(box % "hello", adapter, "hello", 60, below="dialog")[0], "other")

    def test_a_codex_draft_that_starts_with_empty_rows_is_seen(self):
        foot, hint = "\n\n  gpt-5 \u00b7 ~/x", "\x1b[2mAsk Codex to do anything\x1b[0m"
        for box, want in (("\u203a \n\n  my draft" + foot, "other"), ("\u203a\n\n\n  my\n\n  draft" + foot, "other"),
                          ("\u203a \n\n  my draft", "other"), ("\u00bb \n\n  my draft" + foot, "other"),
                          ("\u203a \n\n  ? for shortcuts\n  my draft" + foot, "other"),
                          ("\u203a \n\n  ? for shortcuts \u00b7 Plan mode (\u21e7tab to cycle)", "may"),
                          ("\u203a " + foot + "\n  ? for shortcuts", "may"), ("\u203a " + foot, "may"), ("\u203a " + hint + foot, "may")):
            mark = pane_gate.below_mark(box, pane_gate.CODEX, 60)
            self.assertEqual(pane_gate.may_key(box, pane_gate.CODEX, "", 60, below="dialog", below_was=mark)[0], want, box)

    def test_such_a_draft_is_pending_before_anything_is_typed(self):
        codex, claude = "\u203a \n\n  my draft\n\n  gpt-5 \u00b7 ~/x", "\u2500" * 60 + "\n\u276f \n\n  my draft\n" + "\u2500" * 60
        for box, adapter, draft in ((codex, pane_gate.CODEX, "my draft"), (codex.replace("my draft", ""), pane_gate.CODEX, ""),
                                    (claude, pane_gate.CLAUDE, "my draft"), (claude.replace("my draft", ""), pane_gate.CLAUDE, "")):
            self.assertEqual(pane_gate.pending_text(box, adapter, 60), "")      # the first row alone, as other callers need it
            self.assertEqual(pane_gate.classify_pane(box, adapter).state == "pending", bool(draft) and adapter is pane_gate.CODEX)
            self.assertEqual(pane_gate.what_stands(box, adapter, 60), "text" if draft else "empty")
        self.assertEqual(pane_gate.classify_pane("\u203a \n\n  my draft", pane_gate.CODEX).state, "unknown")     # no footer seen

    @unittest.skipUnless(TMUX, "needs tmux")
    def test_the_sender_types_nothing_into_such_a_box_on_any_system(self):
        tmp = tempfile.TemporaryDirectory(prefix="cdx")
        self.addCleanup(tmp.cleanup)
        top = tmp.name
        sock, screen = top + "/s", Path(top, "screen")
        screen.write_text("\u203a \n\n  my draft\n\n  gpt-5 \u00b7 ~/x", encoding="utf-8")
        tmux = lambda *args: subprocess.run([TMUX, "-S", sock, *args], capture_output=True, text=True, timeout=20).stdout
        self.addCleanup(tmux, "kill-server")
        tmux("-f", "/dev/null", "new-session", "-d", "-s", "c", "-x", "90", "-y", "20", f"cat {screen}; exec cat > {top}/typed")
        end = time.monotonic() + 15
        while "gpt-5" not in tmux("capture-pane", "-p", "-t", "c") and time.monotonic() < end:
            time.sleep(0.05)
        start = time.monotonic()
        done = subprocess.run(["bash", str(REPO / "scripts/tmux-send-line.sh"), "c", "hello", "--socket", sock, "--runtime", "codex",
                               "--refuse-if-pending"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertLess(time.monotonic() - start, 8)        # not the 10 s a program may take to draw
        self.assertNotIn("hello", tmux("capture-pane", "-p", "-t", "c"))

    def test_a_code_no_terminal_writes_is_no_text_below(self):
        self.assertFalse(pane_gate.pane_composer.typed_below("\u203a \x1b[38:5:232:1m\n  mine\n\n  gpt-5 \u00b7 ~/x", pane_gate.CODEX))

    def test_what_stands_below_codexs_box_may_not_have_changed(self):
        box = "\u203a hello\n\n  gpt-5 \u00b7 ~/x%s"
        mark = pane_gate.below_mark(box % "", pane_gate.CODEX, 60)
        for more, want in (("", "may"), ("\n\n  Something new", "below")):
            self.assertEqual(pane_gate.may_key(box % more, pane_gate.CODEX, "hello", 60, below="dialog", below_was=mark)[0], want, more)


class OnTheAccountItWasStartedWith(unittest.TestCase):
    def test_the_last_look_asks_about_the_account_again(self):
        rule = "\u2500" * 60
        box = f"{rule}\n\u276f\u00a0hello\n{rule}\n  \u23f5\u23f5 bypass permissions on"
        asked = base64.urlsafe_b64encode(json.dumps(["claude", "hello", 60, False, False, "dialog", ""]).encode()).decode()
        folder = str if os.name == "nt" else os.path.relpath     # there the temporary folder can be on another drive
        with tempfile.TemporaryDirectory() as top, mock.patch.object(core_limit_hold, "_launch_config_dir", lambda: folder(top)):
            (Path(top) / "state").mkdir()
            signed_in = Path(top, ".claude.json")
            signed_in.write_text('{"oauthAccount": {"accountUuid": "u", "emailAddress": "one@example.com"}}')
            core_limit_hold.record_launch_account(Path(top), core_limit_hold.account_fingerprint(top))
            token = f'{asked}.{core_limit_hold.on_launch_account(Path(top), "sutando-core")}'
            self.assertTrue(pane_gate.asked_again(token, box, (7, 1)))
            self.assertTrue(os.path.isabs(json.loads(base64.urlsafe_b64decode(token.split(".")[1]))[0]))
            self.assertFalse(pane_gate.asked_again(token, box.replace("hello", "other"), (7, 1)))
            signed_in.write_text('{"oauthAccount": {"accountUuid": "v", "emailAddress": "two@example.com"}}')
            self.assertFalse(pane_gate.asked_again(token, box, (7, 1)), "another account since")
            signed_in.unlink()
            self.assertFalse(pane_gate.asked_again(token, box, (7, 1)), "signed out since")
            self.assertTrue(pane_gate.asked_again(asked, box, (7, 1)), "no account was asked about")
            self.assertFalse(pane_gate.asked_again(asked + ".", box, (7, 1)), "asked about, and none named")

    def test_the_core_and_a_worker_are_asked_about_their_own_record_and_not_known_is_a_no(self):
        with tempfile.TemporaryDirectory() as top, mock.patch.object(core_limit_hold, "_launch_config_dir", lambda: top):
            ws, asked = Path(top, "ws"), core_limit_hold.on_launch_account
            (ws / "state").mkdir(parents=True)
            Path(top, ".claude.json").write_text('{"oauthAccount": {"accountUuid": "u", "emailAddress": "one@example.com"}}')
            self.assertFalse(asked(ws, "sutando-core"), "never recorded")
            core_limit_hold.record_launch_account(ws, core_limit_hold.account_fingerprint(top))
            self.assertTrue(asked(ws, "sutando-core"))
            self.assertFalse(asked(ws, "sutando-worker-w1"), "the core's record says nothing about a worker")
            self.assertFalse(asked(ws, "no such/name"))
            self.assertEqual(core_limit_hold.main(["on-launch-account", "--session", "sutando-core", "--workspace", str(ws)]), 0)
            with mock.patch.object(core_limit_hold, "_launch_record", side_effect=OSError("unreadable")):
                self.assertFalse(asked(ws, "sutando-core"), "an unreadable record is a no")
            Path(top, ".claude.json").unlink()
            self.assertEqual(core_limit_hold.main(["on-launch-account", "--session", "sutando-core", "--workspace", str(ws)]), 1)


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
