#!/usr/bin/env python3
"""A command typed into Claude Code's input box opens a list of commands: above the box in its full-screen mode, below it
in the other, its first row marked like the prompt. The box stays the box, and our line is sent from it.

The screens are the real 2.1.353's (tests/fixtures/claude-command-list: the cursor, then the styled screen).
Run: python3 tests/pane-command-list.test.py
"""
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(Path(__file__).resolve().parent), str(REPO / "src")]
from _helpers.claude_pane import HAS_TMUX, RULE, SENDER, OnTmux, drawn  # noqa: E402

import claude_model_switch, pane_composer  # noqa: E401, E402
from delivery import pane_gate  # noqa: E402

SCREENS = REPO / "tests" / "fixtures" / "claude-command-list"
OLDER = REPO / "tests" / "fixtures" / "pane-claude-slash-command-menu.txt"
LIST = ("  ❯ /model                      Switch model (currently Opus 5.5)\n"
        "    /model-switch               Change the core's model: send /model to its pane, wait for the CLI\n"
        "                                to accept it (answering its confirm dialog only under --confirm)\n"
        "    /exit                       Exit the CLI\n")
MODE = "  ⏵⏵ auto mode on (shift+tab to cycle)\n"


def screen(name):
    first, _, rest = drawn(SCREENS / f"{name}.txt").partition("\n")
    return rest, tuple(map(int, first.split()))


def box(text, below, above="⏺ ok\n\n"):
    return f"{above}{RULE}❯ {text}\n{RULE}{below}"


class Reading(unittest.TestCase):
    def test_the_real_screens_say_our_line_stands_in_the_box_and_may_go(self):
        for name, line, width in (("below-model", "/model", 120), ("below-exit", "/exit", 120), ("below-no-match", "/schedule-crons", 120),
                                  ("below-model-80x24", "/model", 80), ("none-model-name", "/model claude-opus-5-5", 120),
                                  # With a status line, which goes while the list is below the box; and with names of other shapes.
                                  ("below-model-status-line", "/model", 120), ("below-exit-status-line-80x24", "/exit", 80), ("above-exit-status-line", "/exit", 120),
                                  ("above-model-status-line-80x24", "/model", 80), ("below-schedule-crons", "/schedule-crons", 120), ("below-exit-name-of-words", "/exit", 120),
                                  ("below-cut-name-80x24", "/zz", 80), ("below-cut-name-marked-80x24", "/zz-a", 80)):
            capture, cursor = screen(name)
            for below in ("dialog", "known"):
                self.assertEqual(pane_gate.may_key(capture, holds=line, width=width, below=below, cursor=cursor)[:2], (pane_gate.MAY, ""), (name, below))
            self.assertEqual(pane_gate.prompt_row(capture, pane_gate.CLAUDE), cursor[1], name)
            self.assertEqual((pane_composer.pending_text(capture, pane_gate.CLAUDE, width), pane_composer.composer_text(pane_composer.frame_plain(capture))), (line, line), name)
            self.assertEqual((pane_composer.box_text(capture), claude_model_switch.pane_composer.composer_boxed(capture)), (line, True), name)
            self.assertEqual(pane_gate.what_stands(capture, width=width), "text", name)
            self.assertEqual(pane_gate.may_key(capture, holds=line, width=width, below="dialog", cursor=(cursor[0], cursor[1] + 2))[0], "away", name)

    def test_the_list_above_the_box_reads_as_before(self):
        capture = OLDER.read_text(encoding="utf-8")
        self.assertEqual(pane_gate.may_key(capture, holds="/mod", below="dialog")[0], pane_gate.MAY)

    def test_letters_of_a_person_in_the_box_are_still_seen(self):
        for typed, state in (("/model", pane_gate.MAY), ("/model please", "more"), ("/modelx", "more"), ("/mod", "part"), ("/exit", "other")):
            self.assertEqual(pane_gate.may_key(box(typed, LIST), holds="/model", below="dialog")[0], state, typed)

    def test_the_marked_row_may_be_any_of_the_list_and_rows_may_wrap(self):
        rows = LIST.replace("❯", " ").splitlines()
        for i in (0, 1, 3):
            marked = "\n".join(r.replace("    /", "  ❯ /", 1) if n == i else r for n, r in enumerate(rows)) + "\n"
            self.assertEqual(marked.count("❯"), 1)
            self.assertEqual(pane_gate.may_key(box("/model", marked), holds="/model", below="dialog")[0], pane_gate.MAY, marked)

    def test_a_name_of_any_shape_is_a_row_of_the_list_marked_or_not(self):
        for name in ("/plain", "/plain (other)", "/plain (other)              Does it", "/Some Name Of Words          Does it", "…rest-of-a-long-name          Does it",
                     "/team:plain (user)           Does it", "/server:tool (MCP)           Does it"):
            for below in (f"  ❯ {name}\n    /exit                       Exit\n", f"  ❯ /exit                       Exit\n    {name}\n", f"  ❯ {name}\n"):
                for wanted in ("dialog", "known"):
                    self.assertEqual(pane_gate.may_key(box("/plain", below), holds="/plain", below=wanted)[0], pane_gate.MAY, (below, wanted))

    def test_a_question_in_the_marked_rows_own_description_holds_every_key_back(self):
        """Also with that one row alone, and when the question is broken over lines."""
        for words in (("Do you trust the files here? Enter to confirm · Esc to cancel",), ("Do you trust the files here?", "Enter to confirm · Esc to cancel")):
            wrapped = "".join(f"                                {w}\n" for w in words)
            for more in ("", "    /exit                       Exit the CLI\n"):
                capture = box("/model", f"  ❯ /model                      Switch model.\n{wrapped}{more}")
                for wanted in ("dialog", "known"):
                    self.assertNotEqual(pane_gate.may_key(capture, holds="/model", below=wanted)[0], pane_gate.MAY, (words, more, wanted))

    def test_a_dialog_or_a_picker_is_never_taken_for_the_list(self):
        ask = "  Press Enter to accept, Esc to cancel\n"
        for what, below in {"a numbered choice": "  Switch model?\n  ❯ 1. Yes, switch\n    2. No\n  Enter to confirm · Esc to cancel\n",
                            "a choice of paths": "  Trust this folder?\n  ❯ /home/me/work   the project\n    /tmp   somewhere\n  Enter to confirm · Esc to cancel\n",
                            "a question over the list": ask + LIST, "a question under it": LIST + ask,
                            "a picker under it": LIST + "\n Select a worker\n   1. one\n Enter to confirm · Esc to cancel\n",
                            "a description that asks": LIST.replace("Exit the CLI", "Exit\n                                Do you trust the files here? Enter to confirm · Esc to cancel")}.items():
            for wanted in ("dialog", "known"):
                self.assertNotEqual(pane_gate.may_key(box("/model", below), holds="/model", below=wanted)[0], pane_gate.MAY, (what, wanted))

    def test_the_box_is_known_by_its_place_whatever_stands_in_it(self):
        for text in ("hello", "", "a word /model"):
            self.assertEqual(pane_composer.pending_text(box(text, LIST), pane_gate.CLAUDE), text)
            self.assertNotEqual(pane_gate.may_key(box(text, LIST), holds=text, below="known")[0], pane_gate.MAY, "the list is not that text's own")
        for what, capture in {"no rule over it": f"⏺ ok\n❯ /model\n{RULE}{LIST}",
                              "no rule under it": f"{RULE}❯ /model\n{LIST}", "no box in view": LIST}.items():
            row = pane_gate.prompt_row(capture, pane_gate.CLAUDE)
            self.assertIn("Switch model", capture.splitlines()[row], what)

    def test_the_marked_row_of_anything_but_the_list_stays_the_last_prompt(self):
        """So that a question drawn under a box that is still in view is seen as one."""
        for below in ("  Trust this folder?\n  ❯ /home/me   the project\n", "  ❯ 1. Yes, switch\n", "  ❯ Yes\n", "  Which one shall I run?\n  ❯ /model   Switch model\n", LIST.replace("❯", " ") + "  ❯ No, go back\n", "❯ /model   at the first column\n",
                      "  ❯ /home/me   the project\n", "  ❯ /home/me\n", "  ❯ … and more   below\n"):
            capture = box("/model", below)
            row = capture.splitlines()[pane_composer.prompt_index(capture.splitlines(), pane_gate.CLAUDE)]
            self.assertIn(row + "\n", below, below)

    def test_our_line_is_taken_out_of_the_box_not_of_the_list(self):
        self.assertEqual(pane_gate._unstaged(box("/model", LIST), pane_gate.CLAUDE, "/model"), box("", LIST).rstrip("\n"))

    def test_an_enter_goes_only_when_the_marked_command_is_ours_wherever_it_stands(self):
        def may(text, line="/model", enter=True):
            return pane_gate.may_key(text, holds=line, below="dialog", enter=enter)[:2]
        rows = LIST.replace("❯", " ").splitlines(keepends=True)
        for ours in ([0, 1, 3], [3, 0, 1], [1, 3, 0]):     # rows 0, 1 (with its wrapped one) and 3 in another order
            for marked in (0, 1, 3):
                lines = [("  ❯ " + rows[n][4:] if n == marked else rows[n]) + (rows[2] if n == 1 else "") for n in ours]
                want = (pane_gate.MAY, "") if marked == 0 else ("below", "another command is marked in the list")
                for text in (box("/model", "".join(lines)), "⏺ ok\n\n" + "".join(lines) + box("/model", MODE, above="")):
                    self.assertEqual(may(text), want, text)
                    self.assertEqual(may(text, enter=False), (pane_gate.MAY, ""), "our line may still be taken out")
        for name, line, ok in (("/plain (other)   x", "/plain", True), ("/plain (other)   x", "/other", True), ("/Plain   x", "/plain", True), ("…ng-name   x", "/a-long-name", True), ("…ng-name   x", "/a-name", False),
                               ("/plain-more   x", "/plain", False), ("/plain words of it   x", "/plain", False), ("/plain", "/plain", True), ("/other", "/plain", False)):
            self.assertEqual(may(box(line, f"  ❯ {name}\n    /last   y\n"), line)[0] == pane_gate.MAY, ok, (name, line))
        for text in (box("/model", LIST.replace("❯", " ")), box("/model", MODE), "❯ /exit\n  ⎿  Bye\n\n" + box("/model", MODE, above=""), "❯ /exit\n" + box("/model", MODE, above=""),
                     "  ❯ /exit   Exit\n❯ /model\n" + box("/model", MODE, above="")):
            self.assertEqual(may(text), (pane_gate.MAY, ""), "no list, or none of it marked")
        self.assertFalse(pane_gate.marks_another_command(box("hello", "  ❯ /exit   Exit\n"), "hello"), "only a command has a list")

    def test_the_marked_row_is_named_for_tmux_by_its_line_and_what_it_reads(self):
        for name, shown in (("/model", "/model"), ("/clear (reset, new)", "/clear [^ ]+reset[^ ]+ new[^ ]+"), ("…ng-name", "[^ ]+ng-name"), ("/team:a.b", "/team[^ ]+a[^ ]+b")):
            text = box("/model", f"    /first   x\n  ❯ {name}   y\n")
            self.assertEqual(pane_gate.mark_as_tmux_finds_it(text), f"7 ^ +❯ {shown}( |$)")
        self.assertEqual((pane_gate.mark_as_tmux_finds_it(box("/model", MODE)), pane_gate.mark_as_tmux_finds_it("")), ("", ""))

    def test_the_real_screens_mark_the_command_that_was_typed_whole(self):
        for name, line, ok in (("below-model", "/model", True), ("below-exit-name-of-words", "/exit", True), ("above-exit-status-line", "/exit", True), ("above-model-status-line-80x24", "/model", True),
                               ("below-schedule-crons", "/schedule-crons", True), ("below-no-match", "/schedule-crons", True), ("below-other-name-in-brackets", "/quit", True), ("below-only-in-a-folder", "/schedule-crons", False), ("none-model-name", "/model claude-opus-5-5", True), ("below-cut-name-80x24", "/zz", False)):
            self.assertEqual(pane_gate.marks_another_command(screen(name)[0], line), not ok, name)

    def test_the_older_line_in_the_transcript_is_not_the_box(self):
        capture = box("", MODE, above=f"❯ /model\n  ⎿  Kept model as Opus 5.5\n{RULE}")
        self.assertEqual(pane_composer.pending_text(capture, pane_gate.CLAUDE), "")


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class Sending(OnTmux):
    def type(self, line, *flags):
        r = subprocess.run(["bash", SENDER, self.SEAT, line, "--socket", self.sock, *(flags or ("--refuse-if-pending",))], capture_output=True, text=True, timeout=120)
        self.said = r.stderr
        return r.returncode

    def test_each_command_we_type_goes_out_with_the_list_below_the_box(self):
        def sends(pane, case):
            line, late, below = case
            pane.pane(then_rows=RULE + below, then="typed", late=late)
            pane.assertEqual((pane.type(line), pane.got()), (0, line + "\n"), pane.said)
        none = '  No commands match "/schedule-crons"\n'
        self.each(sends, (("/model", 0, LIST), ("/model", 1.5, LIST), ("/exit", 0, LIST.replace("❯", " ").replace("    /exit", "  ❯ /exit")), ("/schedule-crons", 0, none),
                          ("/schedule-crons", 0, "  ❯ /schedule-crons             Schedule the crons\n"), ("/model claude-opus-5-5", 0, MODE)))

    def test_with_a_question_under_the_list_no_key_goes_not_even_to_take_our_line_out(self):
        self.pane(then_rows=RULE + LIST + "  Trust it? Press Enter to accept, Esc to cancel\n", then="typed")
        self.assertEqual((self.type("/model"), self.box(), self.got("enters")), (9, "/model", ""), self.said)

    def moving(self, marked, rows=LIST):
        """The list with its mark on row `marked`, drawn anew all the time, so that the file moves it."""
        rows = rows.replace("❯", " ").splitlines(keepends=True)
        return RULE + "".join("  ❯ " + r[4:] if n == marked else r for n, r in enumerate(rows))

    def mark(self, marked, rows=LIST):
        (self.dir / "new").write_text(self.moving(marked, rows))
        (self.dir / "new").rename(self.dir / "late")

    def test_the_marked_command_decides_what_becomes_of_our_line(self):
        def sends(pane, case):
            marked, later, want = case
            pane.pane(then_rows=pane.moving(marked), then="typed", helpers=True)
            sender = subprocess.Popen(["bash", SENDER, pane.SEAT, "/model", "--socket", pane.sock, "--refuse-if-pending"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if later is not None:
                pane.until(lambda: "Switch model" in pane.screen())
                time.sleep(4)
                pane.assertEqual(pane.got("enters"), "")
                pane.mark(later)
            said = sender.communicate(timeout=90)[1]
            pane.assertEqual((sender.returncode, pane.got(), "❯ /model\n" in pane.screen()), want, said)
        self.each(sends, ((0, None, (0, "/model\n", False)), (3, None, (10, "", False)), (3, 0, (0, "/model\n", False))))

    def test_a_mark_that_moves_as_the_enter_goes_lets_none_go(self):
        """The sender is stopped after its look, with the Enter on its way to the server. Also when our command is shown in
        brackets or cut at its start, and when an earlier row of the screen reads like the marked one."""
        def held(pane, case):
            line, rows, above, moves, want = case
            pane.pane(then_rows=pane.moving(0, rows), then="typed", helpers=True, above=above)
            bin_ = pane.dir / "bin"
            bin_.mkdir()
            (bin_ / "tmux").write_text(f"""#!/bin/bash
case " $* " in *" if-shell "*) echo x >> {pane.dir}/keys
  if [ "$(wc -l < {pane.dir}/keys)" -eq 2 ]; then touch {pane.dir}/held; until [ -e {pane.dir}/go ]; do sleep 0.05; done; fi ;; esac
exec {shutil.which("tmux")} "$@"
""")
            (bin_ / "tmux").chmod(0o755)
            sender = subprocess.Popen(["bash", SENDER, pane.SEAT, line, "--socket", pane.sock, "--refuse-if-pending"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                      env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"})
            pane.until((pane.dir / "held").exists)
            if moves:
                pane.mark(1, rows)
                pane.until(lambda: "❯ /last" in pane.screen())
            (pane.dir / "go").touch()
            said = sender.communicate(timeout=90)[1]
            pane.assertEqual((sender.returncode, pane.got(), "❯ " + line + "\n" in pane.screen()), want, said)
        last = "    /last                       The last one\n"
        shapes = [("/model", "    /model                      Switch model\n" + last, []), ("/reset", "    /clear (reset)              Start anew\n" + last, []), ("/a-long-name", "    …ng-name                    Do it\n" + last, []),
                  ("/a.b", "    /a.b                        Do it\n" + last, []), ("/model", "    /model                      Switch model\n" + last, ["  - /model   is what I would send", "  > /model"])]
        cases = [(*shape, moves, (10, "", False) if moves else (0, shape[0] + "\n", False)) for shape in shapes for moves in (True, False)]
        cases.append((*shapes[0][:2], ["  ❯ /model   as shown before"], False, (10, "", False)))  # not to be told apart: none goes
        self.each(held, cases)

    def test_clear_own_takes_a_command_out_that_was_left_there(self):
        self.pane(rows=RULE + LIST, draft="/model")
        self.assertIn("Switch model", self.screen())
        self.assertEqual((self.type("/model", "--clear-own"), self.box(), self.got("enters")), (0, "", ""), self.said)

    def test_a_person_who_types_behind_it_keeps_every_letter_and_nothing_is_sent(self):
        self.pane(then_rows=RULE + LIST, then="typed")
        sender = subprocess.Popen(["bash", SENDER, self.SEAT, "/model", "--socket", self.sock, "--refuse-if-pending"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.until(lambda: "❯ /model\n" in self.screen())
        subprocess.run(["tmux", "-S", self.sock, "send-keys", "-t", self.SEAT, "-l", " is it"], check=True)
        said = sender.communicate(timeout=90)[1]
        time.sleep(0.3)
        shown = re.search(r"(?m)^❯ (.*)$", self.screen())
        if self.got():      # our Enter was first
            self.assertEqual(self.got(), "/model\n", said)
        else:
            self.assertEqual((sender.returncode, shown and shown.group(1).rstrip(), self.got("enters")), (9, "/model is it", ""), said)


if __name__ == "__main__":
    unittest.main()
