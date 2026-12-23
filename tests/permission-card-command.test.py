#!/usr/bin/env python3
"""A permission card shows the command it asks about, not only "Do you want to proceed?".

The screen in tests/fixtures/permission_card is a real capture of a dialog about a shell command
whose first lines Claude Code itself scrolled out of view ("↑ 4 more lines"). The longer screens
below are that capture with lines added above it, so the same dialog can be seen whole.
"""
import importlib.util as u
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SRC = HERE.parent / "src"
sys.path.insert(0, str(SRC))
spec = u.spec_from_file_location("ciw", SRC / "core-input-watch.py")
M = u.module_from_spec(spec)
spec.loader.exec_module(M)

cli_wedge = u.module_from_spec(importlib_spec := u.find_spec("cli_wedge"))
importlib_spec.loader.exec_module(cli_wedge)
dialog_command = __import__("dialog_command")
tui_gate = __import__("hitl.tui_gate", fromlist=["x"])
HitlManager = __import__("hitl.manager", fromlist=["x"]).HitlManager
HitlStore = __import__("hitl.manager", fromlist=["x"]).HitlStore

REAL = (HERE / "fixtures" / "permission_card" / "claude-rm-prompt-start-scrolled-off.txt").read_text()
TOP = "────────────────────────────────────────────────────────────────────────\n Bash command\n\n"


def whole(lines: int) -> str:
    """The real dialog with its command seen from the first of `lines` extra lines, no 'more lines' hint."""
    extra = "".join(f" │ echo step-{n}\n" for n in range(lines))
    body = "\n".join(ln for ln in REAL.splitlines() if "more lines" not in ln)
    return TOP + extra + body + "\n"


class Reading(unittest.TestCase):
    def test_the_real_screen_gives_the_command_without_its_box_lines(self):
        got = dialog_command.read(REAL)
        self.assertEqual(got["command"][0], "2>/dev/null | awk '{s+=$1} END{print s+0}')\"; done")
        self.assertEqual(len(got["command"]), 4)
        self.assertFalse(any("│" in ln for ln in got["command"]))
        self.assertIn("can't rule out a dangerous removal", got["reason"])
        self.assertEqual(got["question"], "Do you want to proceed?")
        self.assertIn("first 4 lines", got["missing"])

    def test_the_card_has_the_command_in_a_code_block_the_reason_and_the_note(self):
        text = dialog_command.card_text(REAL, redact=lambda t: t)
        self.assertTrue(text.startswith("Note: the first 4 lines of the command are not shown"))
        self.assertIn("```\n2>/dev/null | awk", text)
        self.assertIn('grep -i -E "sutando|ag2|$N"; crontab -l', text)
        self.assertIn("can't rule out a dangerous removal", text)
        self.assertTrue(text.rstrip().endswith("Do you want to proceed?"))
        self.assertNotIn("│", text)

    def test_a_command_that_fits_is_shown_whole(self):
        got = dialog_command.read(whole(5))
        self.assertEqual(got["missing"], "")
        text = dialog_command.card_text(whole(5), redact=lambda t: t)
        self.assertNotIn("Note:", text)
        self.assertNotIn("left out", text)
        self.assertIn("echo step-0", text)
        self.assertIn("echo step-4", text)

    def test_a_long_command_keeps_its_start_and_end_and_counts_what_it_left_out(self):
        text = dialog_command.card_text(whole(60), redact=lambda t: t)
        total = 60 + 4
        self.assertIn("echo step-0", text)
        self.assertIn("echo step-11", text)
        self.assertNotIn("echo step-12\n", text)
        self.assertIn(f"… {total - 24} lines left out …", text)
        self.assertIn('grep -c -E "$N"', text)

    def test_a_very_long_line_is_cut_in_the_middle(self):
        screen = whole(0).replace(" │ echo", " │ echo")
        screen = screen.replace("Do you want", " │ " + "x" * 9000 + "\n" + "╌" * 40 + "\n │ why\n Do you want", 1)
        text = dialog_command.card_text(screen, redact=lambda t: t)
        self.assertIn("characters left out", text)
        self.assertLess(len(text), 4500)

    def test_a_start_cut_by_the_screen_is_looked_up_in_scrollback_else_said_missing(self):
        cut = "\n".join(ln for ln in whole(3).splitlines()[3:] if ln.strip()) + "\n"
        self.assertIn("scrolled off the screen", dialog_command.read(cut)["missing"])
        self.assertIn("scrolled off", dialog_command.card_text(cut, redact=lambda t: t))
        asked = []
        text = dialog_command.card_text(cut, history=lambda: asked.append(1) or whole(3), redact=lambda t: t)
        self.assertEqual(asked, [1])
        self.assertNotIn("Note:", text)
        self.assertIn("echo step-0", text)

    def test_scrollback_is_not_asked_when_the_terminal_says_lines_are_hidden(self):
        asked = []
        dialog_command.card_text(REAL, history=lambda: asked.append(1), redact=lambda t: t)
        self.assertEqual(asked, [])

    def test_backticks_in_the_command_cannot_end_the_block(self):
        screen = whole(0).replace("Do you want", " │ echo ```` done\n" + "╌" * 40 + "\n │ why\n Do you want", 1)
        text = dialog_command.card_text(screen, redact=lambda t: t)
        self.assertIn("`````\n", text)

    def test_a_dialog_without_a_command_is_not_read(self):
        for screen in ("Pick one:\n Do you want to continue?\n ❯ 1. Yes\n   2. No\n",
                       "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n", "nothing here", "", None):
            self.assertIsNone(dialog_command.read(screen))


class Card(unittest.TestCase):
    def requirement(self, prompt, history=None):
        return tui_gate.requirement_for("blocked-human", "selection", prompt, "sess", "awaiting user", "fallback",
                                        history=history)

    def test_the_card_message_carries_the_command_and_the_buttons_are_unchanged(self):
        req = self.requirement(REAL)
        self.assertIn("```\n2>/dev/null | awk", req.message)
        self.assertIn("Do you want to proceed?", req.message)
        self.assertEqual([a.kind for a in req.actions], ["reject_once", "allow_once", "open_terminal"])
        self.assertEqual(req.subject["option_for_action"], {"deny": 1, "allow": 0})
        self.assertEqual(req.subject["options"], ["Yes", "No"])
        self.assertEqual((req.guard, req.kind), (tui_gate.guard_for("sess", REAL, "blocked-human"), "permission"))

    def test_a_secret_in_the_command_is_redacted(self):
        token = "ghp_" + "A1" * 18
        screen = whole(0).replace("Do you want", f" │ export GH={token}\n" + "╌" * 40 + "\n │ why\n Do you want", 1)
        req = self.requirement(screen)
        self.assertIn("export GH=", req.message)
        self.assertNotIn(token, req.message)

    def test_a_dialog_with_no_command_keeps_its_plain_question(self):
        screen = "Pick one:\n Do you want to go on?\n ❯ 1. Yes\n   2. No\n"
        self.assertEqual(self.requirement(screen).message, tui_gate.question(screen, "awaiting user"))

    def test_without_the_redaction_chain_no_command_is_shown(self):
        with mock.patch.dict(sys.modules, {"chat_redaction": None}):
            self.assertIsNone(tui_gate.command_message(REAL))
            self.assertNotIn("```", self.requirement(REAL).message)

    def test_the_monitor_hands_the_scrollback_reader_to_the_card(self):
        cut = "\n".join(ln for ln in whole(3).splitlines()[3:] if ln.strip()) + "\n"
        mgr = HitlManager(HitlStore(pathlib.Path(tempfile.mkdtemp())))
        req = M.escalate(mgr, "blocked-human", "awaiting user: selection", "selection", cut, "sess",
                         history=lambda: whole(3))
        self.assertIn("echo step-0", req.message)
        self.assertNotIn("Note:", req.message)


class Capture(unittest.TestCase):
    def test_history_asks_tmux_for_scrollback_above_the_screen(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="pane", stderr="")
        self.assertEqual(cli_wedge.capture_pane("/s", "=x:0", runner=run, history=300), "pane")
        self.assertEqual(seen[0][-4:], ["-S", "-300", "-t", "=x:0"])
        cli_wedge.capture_pane("/s", "=x:0", runner=run)
        self.assertNotIn("-S", seen[1][3:])

    def test_the_monitor_reads_history_through_the_core_target(self):
        with mock.patch.object(M.cli_wedge, "core_target", return_value="=x:0"), \
                mock.patch.object(M.cli_wedge, "capture_pane", return_value="long") as cap:
            self.assertEqual(M.capture_history("/s", "x"), "long")
            self.assertEqual(cap.call_args.kwargs["history"], 300)
        with mock.patch.object(M.cli_wedge, "core_target", return_value=None):
            self.assertIsNone(M.capture_history("/s", "x"))


if __name__ == "__main__":
    unittest.main()
