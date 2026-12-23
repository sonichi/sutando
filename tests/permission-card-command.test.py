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
core_block_signal = __import__("core_block_signal")
transcript_pending = __import__("transcript_pending")

HIDDEN4 = "The top 4 lines of this dialog are hidden, so the start of the command may be missing."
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
        self.assertEqual(got["missing"], HIDDEN4)

    def test_the_card_has_the_command_in_a_code_block_the_reason_and_the_note(self):
        text = dialog_command.card_text(REAL, redact=lambda t: t)
        self.assertTrue(text.startswith(HIDDEN4))
        self.assertNotIn("first 4 lines of the command", text)
        self.assertIn("```\n2>/dev/null | awk", text)
        self.assertIn('grep -i -E "sutando|ag2|$N"; crontab -l', text)
        self.assertIn("can't rule out a dangerous removal", text)
        self.assertTrue(text.rstrip().endswith("Do you want to proceed?"))
        self.assertNotIn("│", text)

    def test_a_command_that_fits_is_shown_whole(self):
        got = dialog_command.read(whole(5))
        self.assertEqual(got["missing"], "")
        text = dialog_command.card_text(whole(5), redact=lambda t: t)
        self.assertNotIn("hidden", text)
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
        self.assertIn("may be missing", dialog_command.card_text(cut, redact=lambda t: t))
        asked = []
        text = dialog_command.card_text(cut, history=lambda: asked.append(1) or whole(3), redact=lambda t: t)
        self.assertEqual(asked, [1])
        self.assertNotIn("hidden", text)
        self.assertIn("echo step-0", text)

    def test_scrollback_is_not_asked_when_the_terminal_says_lines_are_hidden(self):
        asked = []
        dialog_command.card_text(REAL, history=lambda: asked.append(1), redact=lambda t: t)
        self.assertEqual(asked, [])

    def test_backticks_in_the_command_cannot_end_the_block(self):
        screen = whole(0).replace("Do you want", " │ echo ```` done\n" + "╌" * 40 + "\n │ why\n Do you want", 1)
        text = dialog_command.card_text(screen, redact=lambda t: t)
        self.assertIn("`````\n", text)

    def test_a_title_line_is_not_part_of_the_command(self):
        got = dialog_command.read(whole(2))
        self.assertEqual(got["command"][0], "echo step-0")
        only_title = TOP + " │ Bash command\n" + "╌" * 20 + "\n │ why\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.assertIsNone(dialog_command.read(only_title))

    def test_a_dialog_without_a_command_is_not_read(self):
        for screen in ("Pick one:\n Do you want to continue?\n ❯ 1. Yes\n   2. No\n",
                       "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n", "nothing here", "", None):
            self.assertIsNone(dialog_command.read(screen))


def second_case(visible_extra=""):
    """A neutral dialog with 6 lines hidden by the terminal; the visible part holds no rm."""
    return (" │ cd work && for d in alpha beta; do\n │   echo \"$d\" | tr a-z A-Z; done\n"
            + visible_extra + "╌" * 40 + "\n │ This shell -c script runs rm and could not be checked\n"
            " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n ↑ 6 more lines \n Esc to cancel\n")


FULL_SECOND = ("rm -rf ./build-cache\n" + "\n".join(f"echo prep-{n}" for n in range(30))
               + "\ncd work && for d in alpha beta; do\n  echo \"$d\" | tr a-z A-Z; done")


class FullCommand(unittest.TestCase):
    def test_a_hidden_start_is_taken_from_the_cli_record_when_it_holds_the_visible_text(self):
        screen = second_case()
        plain = dialog_command.card_text(screen, redact=lambda t: t)
        self.assertNotIn("rm -rf", plain)
        self.assertTrue(plain.startswith("The top 6 lines of this dialog are hidden, so the start of the command may be missing."))
        text = dialog_command.card_text(screen, redact=lambda t: t, command=lambda: [FULL_SECOND])
        self.assertIn("rm -rf ./build-cache", text)
        self.assertNotIn("hidden", text)

    def test_a_record_that_does_not_hold_the_visible_text_is_not_used(self):
        for other in ("rm -rf ./other\necho unrelated", "", None):
            text = dialog_command.card_text(second_case(), redact=lambda t: t, command=lambda o=other: o)
            self.assertNotIn("./other", text)
            self.assertIn("may be missing", text)

    def test_whitespace_differences_between_screen_and_record_do_not_matter(self):
        full = FULL_SECOND.replace("  echo", "\techo").replace("for d in", "for   d  in")
        self.assertIn("rm -rf", dialog_command.card_text(second_case(), redact=lambda t: t, command=lambda: full))

    def test_a_long_command_keeps_the_lines_with_the_word_the_reason_names(self):
        full = "\n".join(f"echo step-{n}" for n in range(40)) + "\nrm -rf ./build-cache\n" \
               + "\n".join(f"echo after-{n}" for n in range(40)) + "\ncd work && for d in alpha beta; do\n  echo \"$d\" | tr a-z A-Z; done"
        text = dialog_command.card_text(second_case(), redact=lambda t: t, command=lambda: full)
        self.assertIn("rm -rf ./build-cache", text)
        self.assertIn("echo step-0", text)
        self.assertIn("lines left out", text)
        self.assertLess(text.count("\n"), 50)

    def test_the_words_come_from_the_reason_and_only_those_in_the_command(self):
        cmd = ["echo this", "rm -rf x", "format-disk --all"]
        self.assertEqual(dialog_command.focus_words("This shell -c script runs rm and could not be checked", cmd), ["rm"])
        self.assertEqual(dialog_command.focus_words("can't rule out a dangerous removal", cmd), [])
        self.assertEqual(dialog_command.focus_words("", cmd), [])

    def test_a_long_line_holding_the_word_keeps_a_window_around_it(self):
        line = "a" * 5000 + " rm -rf ./cache " + "b" * 5000
        text, _ = dialog_command.shorten([line], ["rm"])
        self.assertIn("rm -rf ./cache", text)
        self.assertLess(len(text), 4200)
        text, _ = dialog_command.shorten(["rm -rf ./cache " + "b" * 9000], ["rm"])
        self.assertIn("rm -rf ./cache", text)

    def test_many_matching_lines_are_capped_and_counted(self):
        cmd = [f"echo {n}" for n in range(30)] + [f"rm file-{n}" for n in range(40)] + [f"echo {n}" for n in range(30)]
        text, left = dialog_command.shorten(cmd, ["rm"])
        self.assertIn("rm file-0", text)
        self.assertIn("rm file-39", text)
        self.assertGreater(left, 0)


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

    def test_a_press_enter_dialog_shows_its_command_too(self):
        req = tui_gate.requirement_for("blocked-human", "press-enter", REAL, "sess", "d", "fallback")
        self.assertIn("```\n2>/dev/null | awk", req.message)
        self.assertEqual([a.kind for a in req.actions], ["continue", "open_terminal"])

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
        self.assertNotIn("hidden", req.message)


def write_transcript(path, calls):
    """A transcript with Bash calls (id, command, answered)."""
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = ["not json"]
    for tid, cmd, done in calls:
        rows.append(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "x"}, {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}}))
        if done:
            rows.append(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}))
    rows.append(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "x"}}, {"type": "tool_use", "id": "e", "name": "Bash", "input": {}}]}}))
    path.write_text("\n".join(rows) + "\n")


class Transcripts(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.main = self.root / "s1.jsonl"
        self.sub = self.root / "s1" / "subagents"

    def test_the_pending_bash_call_of_a_subagent_is_found_from_either_path(self):
        write_transcript(self.main, [("a", "echo done", True)])
        write_transcript(self.sub / "agent-1.jsonl", [("b", FULL_SECOND, False), ("c", "echo ok", True)])
        for start in (self.main, self.sub / "agent-1.jsonl"):
            self.assertEqual(transcript_pending.pending_commands(str(start)), [FULL_SECOND])

    def test_the_main_session_is_read_too_and_missing_files_are_skipped(self):
        write_transcript(self.main, [("a", "make build", False)])
        self.assertEqual(transcript_pending.pending_commands(str(self.main)), ["make build"])
        self.assertEqual(transcript_pending.pending_commands(str(self.root / "none.jsonl")), [])

    def test_only_the_one_pending_call_holding_the_visible_text_is_used(self):
        write_transcript(self.sub / "agent-1.jsonl", [("b", FULL_SECOND, False), ("c", "rm -rf ./old", False)])
        text = dialog_command.card_text(second_case(), redact=lambda t: t,
                                        command=lambda: transcript_pending.pending_commands(str(self.main)))
        self.assertIn("rm -rf ./build-cache", text)
        self.assertNotIn("./old", text)
        write_transcript(self.sub / "agent-2.jsonl", [("d", FULL_SECOND.replace("rm -rf ./build-cache", "rm -rf ./other"), False)])
        text = dialog_command.card_text(second_case(), redact=lambda t: t,
                                        command=lambda: transcript_pending.pending_commands(str(self.main)))
        self.assertNotIn("rm -rf", text)
        self.assertIn("may be missing", text)

    def test_the_same_command_from_the_hook_and_a_transcript_counts_once(self):
        text = dialog_command.card_text(second_case(), redact=lambda t: t, command=lambda: [FULL_SECOND, FULL_SECOND + "\n"])
        self.assertIn("rm -rf ./build-cache", text)

    def test_a_screen_with_no_candidates_keeps_the_screen_text(self):
        for cands in ([], None, ["unrelated"]):
            self.assertIn("may be missing", dialog_command.card_text(second_case(), redact=lambda t: t, command=lambda c=cands: c))


class HookRecord(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def event(self, name, **extra):
        payload = {"hook_event_name": name, "tool_name": "Bash", "tool_use_id": "t1", **extra}
        return core_block_signal.record_event(self.dir, "/s", "%5", 77, payload, "claude", "sess")

    def record(self):
        return core_block_signal.read(self.dir, "/s", "%5")

    def test_a_permission_request_keeps_its_command_redacted_and_a_notification_keeps_it(self):
        token = "ghp_" + "A1" * 18
        self.event("PermissionRequest", tool_input={"command": f"rm -rf ./x && export GH={token}"})
        got = core_block_signal.pending_command(self.record(), 77)
        self.assertIn("rm -rf ./x", got)
        self.assertNotIn(token, got)
        self.event("Notification", notification_type="permission_prompt", tool_name=None, tool_use_id=None)
        self.assertEqual(core_block_signal.pending_command(self.record(), 77), got)

    def test_the_command_goes_with_the_dialog_and_with_its_pane_process(self):
        self.event("PermissionRequest", tool_input={"command": "rm -rf ./x"})
        self.assertIsNone(core_block_signal.pending_command(self.record(), 78))
        self.assertIsNone(core_block_signal.pending_command(None, 77))
        self.event("PostToolUse", tool_input={"command": "rm -rf ./x"})
        self.assertIsNone(core_block_signal.pending_command(self.record(), 77))

    def test_other_events_and_empty_commands_store_none(self):
        self.event("PreToolUse", tool_input={"command": "ls"})
        self.assertIsNone(core_block_signal.pending_command(self.record(), 77))
        self.event("PermissionRequest", tool_input={"command": "  "})
        self.assertIsNone(core_block_signal.pending_command(self.record(), 77))
        self.event("PermissionRequest", tool_input="not a dict")
        self.assertIsNone(core_block_signal.pending_command(self.record(), 77))

    def test_a_command_that_cannot_be_redacted_is_not_kept(self):
        with mock.patch.dict(sys.modules, {"chat_redaction": None}):
            self.event("PermissionRequest", tool_input={"command": "rm -rf ./x"})
        self.assertIsNone(core_block_signal.pending_command(self.record(), 77))

    def test_the_monitor_reads_the_command_of_its_pane(self):
        self.event("PermissionRequest", tool_input={"command": "rm -rf ./x"})
        with mock.patch.object(M.cli_wedge, "core_target", return_value="=s:0"), \
                mock.patch.object(M.core_block_signal, "pane_identity", return_value=("sess", "%5", 77)):
            self.assertEqual(M.hook_commands("/s", "sess", self.dir), ["rm -rf ./x"])
        with mock.patch.object(M.cli_wedge, "core_target", return_value=None):
            self.assertEqual(M.hook_commands("/s", "sess", self.dir), [])
        self.assertEqual(M.hook_commands("/s", "sess", tempfile.mkdtemp()), [])

    def test_every_event_keeps_the_transcript_the_cli_names_even_with_no_permission_hook(self):
        self.event("PreToolUse", tool_input={"command": "ls"}, transcript_path="/t/proj/s1/subagents/agent-a.jsonl")
        self.assertEqual(core_block_signal.transcript_of(self.record(), 77), "/t/proj/s1/subagents/agent-a.jsonl")
        self.event("Notification", notification_type="permission_prompt", tool_name=None, tool_use_id=None)
        self.assertEqual(core_block_signal.transcript_of(self.record(), 77), "/t/proj/s1/subagents/agent-a.jsonl")
        self.assertIsNone(core_block_signal.transcript_of(self.record(), 78))
        self.assertIsNone(core_block_signal.transcript_of(None, 77))

    def test_the_monitor_adds_the_pending_calls_of_the_transcript(self):
        root = pathlib.Path(tempfile.mkdtemp())
        sess = root / "s1"
        write_transcript(root / "s1.jsonl", [])
        write_transcript(sess / "subagents" / "agent-a.jsonl", [("t1", FULL_SECOND, False)])
        self.event("PreToolUse", tool_input={"command": "ls"}, transcript_path=str(sess / "subagents" / "agent-a.jsonl"))
        with mock.patch.object(M.cli_wedge, "core_target", return_value="=s:0"), \
                mock.patch.object(M.core_block_signal, "pane_identity", return_value=("sess", "%5", 77)):
            self.assertEqual(M.hook_commands("/s", "sess", self.dir), [FULL_SECOND])

    def test_the_card_takes_the_command_through_escalate(self):
        mgr = HitlManager(HitlStore(pathlib.Path(tempfile.mkdtemp())))
        req = M.escalate(mgr, "blocked-human", "awaiting user: selection", "selection", second_case(), "sess",
                         command=lambda: [FULL_SECOND])
        self.assertIn("rm -rf ./build-cache", req.message)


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
