#!/usr/bin/env python3
"""Contract for src/delivery/pane_gate.py — the shared pane idle-gate + delivery.

Run: python3 tests/pane-gate-contract.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import ntpath
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from delivery import pane_gate as pg  # noqa: E402
import cli_wedge as wedge  # noqa: E402
import quota_availability as qa  # noqa: E402

FOOTER = "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
CODEX_DIM_IDLE = "\x1b[1m›\x1b[0m \x1b[2mImprove documentation in @filename\x1b[0m\n"
CODEX_PICKER = "  Select Model and Effort\n› 4. gpt-5.5 (current)  Proven previous-generation model\n"
CODEX_IDLE = f"\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n{FOOTER}\n"
CODEX_157_FOOTER = "  GPT-6-Sol ultra · ~/Library/Application Support/sp…  ⚠ 1 warning · f2 to view"
CODEX_157_IDLE = f"\x1b[1m»\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n{CODEX_157_FOOTER}\n"
CLAUDE_IDLE = f"❯ \n{FOOTER}\n"
# (gate kind, prose a finished turn may print, the live dialog of that kind)
BROAD_SIGNATURES = [
    ("selection", "Select the best file for the user.",
     "Select an option:\n❯ 1. main.py\n  2. util.py\n  Enter to select · Esc to cancel\n"),
    ("permission", "I do not have permission to read that file.",
     "  Do you want to proceed?\n  Allow this action\n  Esc to cancel\n"),
    ("folder-trust", "Do you trust the summary above?",
     "Do you trust the files in this folder?\n❯ 1. Yes, proceed\n  2. No, exit\n  Enter to confirm · Esc to cancel\n"),
    ("press-enter", "The dialog said Press Enter to continue.",
     "  Login\n  Logged in as x@example.com\n  Login successful. Press Enter to continue…\n"),
    ("bypass-permissions", "Bypass Permissions mode is already on, so no prompt appeared.",
     "WARNING: Claude Code running in Bypass Permissions mode\n❯ 1. No, exit\n  2. Yes, I accept\n"
     "  Enter to confirm · Esc to cancel\n"),
    ("login", "The Select login method dialog did not appear.",
     "  Select login method:\n  ❯ 1. Claude account with subscription\n    2. Anthropic Console account\n"
     "  Esc to cancel\n"),
    ("fable-limit-unfocused", "You've reached your Fable limit, the dialog said, so I switched.",
     "  You've reached your Fable limit\n  You've used your included Fable usage for this week.\n"
     "    Switch to Opus 5 and continue\n  ❯ Continue with Fable 5.1\n  Esc to cancel\n"),
]


def state(text, runtime):
    return pg.classify_pane(text, pg.ADAPTERS[runtime]).state


class PersonOnlyGates(unittest.TestCase):
    CODEX_TRUST = ("  Trust this folder? Codex can read, edit, and run files here.\n"
                   "\u203a 1. Trust and continue\n  2. Quit\n\n  enter continue \u00b7 esc quit\n")

    def test_codex_folder_trust_wording_is_folder_trust(self):
        v = pg.classify_pane(self.CODEX_TRUST, pg.CODEX)
        self.assertEqual((v.state, v.reason), ("busy", "folder-trust"))
        self.assertTrue(pg.waits_for_a_person(v))

    def test_only_person_only_dialogs_wait_for_a_person(self):
        for kind, _, dialog in BROAD_SIGNATURES:
            v = pg.classify_pane(dialog, pg.CLAUDE)
            self.assertEqual(pg.waits_for_a_person(v), kind in pg.PERSON_ONLY_GATES, kind)
        self.assertFalse(pg.waits_for_a_person(pg.classify_pane(CODEX_PICKER, pg.CODEX)))
        self.assertFalse(pg.waits_for_a_person(pg.classify_pane(CLAUDE_IDLE, pg.CLAUDE)))


class GateEvidence(unittest.TestCase):
    def test_completed_recap_requires_completion_context(self):
        recap = "※ recap: if you typed X, press Enter there to send it."
        for composer in ("❯ ", "  ❯ "):
            pane = recap + "\nNothing needs you this round.\n" + composer + "\n" + FOOTER
            self.assertNotRegex(pg.gate_evidence(pane), pg.AWAIT_HINT)
            self.assertEqual(state(pane, "claude"), "idle-ready")
        self.assertIn(recap, pg.gate_evidence(recap + "\n❯ "))

    def test_unknown_dialog_evidence_survives_idle_chrome(self):
        for hint in ("Enter to confirm · Esc to cancel", "Keyboard: Enter to confirm",
                     "Keyboard: Enter to confirm.", "Keyboard: Enter to confirm your choice",
                     "Please press Enter to overwrite the file.",
                     "※ Please press Enter to overwrite the file.",
                     "※ recap: Please press Enter to overwrite the file."):
            dialog = "Overwrite the existing config file?\n" + hint
            for suffix in ("\n❯ ", "\n❯ \x1b[2mshow me how to navigate\x1b[0m",
                           "\n" + FOOTER, "\n❯ \n" + FOOTER):
                styled = dialog + suffix
                with self.subTest(frame=styled):
                    evidence = pg.gate_evidence(pg._SGR.sub("", styled), styled)
                    self.assertIn(dialog, evidence)
                    self.assertNotIn(FOOTER, evidence)

    def test_footer_boundary_survives_filtering(self):
        dialog = "Overwrite the existing config file?\nEnter to confirm · Esc to cancel"
        for composer in ("❯ ", "❯ \x1b[2mshow me how to navigate\x1b[0m"):
            for frame in (FOOTER + "\n" + dialog + "\n" + composer,
                          composer + "\n" + FOOTER + "\n" + dialog):
                with self.subTest(frame=frame):
                    verdict = pg.classify_pane(frame, pg.CLAUDE)
                    self.assertEqual((verdict.state, verdict.reason), ("busy", "unlisted"))

    def test_no_footer_ghost_is_not_gate_evidence(self):
        styled = "❯ \x1b[2mshow me how to navigate\x1b[0m"
        self.assertEqual(pg.gate_evidence(pg._SGR.sub("", styled), styled), "")
        self.assertEqual(state(styled, "claude"), "idle-ready")


class SGRStrippingIsComplete(unittest.TestCase):
    """sonichi/sutando#5418 review: tmux 3.6a's `-e` can emit colon-separated
    SGR params and OSC 8 hyperlinks; `_SGR` must strip both, or residual
    escape bytes reach every consumer's plain-text view."""

    def test_colon_separated_sgr_is_stripped(self):
        self.assertEqual(pg._SGR.sub("", "\x1b[4:3mhello\x1b[0m"), "hello")

    def test_osc8_hyperlink_is_stripped_bel_and_st_terminated(self):
        st = "\x1b]8;;http://example.com\x1b\\click\x1b]8;;\x1b\\"
        bel = "\x1b]8;;http://example.com\x07click\x1b]8;;\x07"
        self.assertEqual(pg._SGR.sub("", st), "click")
        self.assertEqual(pg._SGR.sub("", bel), "click")


class ClaudeClassification(unittest.TestCase):
    def test_idle_footer_with_empty_prompt_is_idle_ready(self):
        v = pg.classify_pane(f"❯ \n{FOOTER}\n", pg.CLAUDE)
        self.assertEqual(v.state, "idle-ready")
        self.assertEqual(v.pending, "")

    def test_working_marker_is_busy(self):
        self.assertEqual(state(f"✻ Thinking… (12s · esc to interrupt)\n❯ \n{FOOTER}\n", "claude"), "busy")

    def test_text_at_the_prompt_is_pending_with_the_text(self):
        v = pg.classify_pane(f"❯ half typed\n{FOOTER}\n", pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "half typed"))

    def test_permission_prompt_is_busy_not_pending(self):
        v = pg.classify_pane("Do you want to proceed?\n❯ 1. Yes\n  2. No\n", pg.CLAUDE)
        self.assertEqual(v.state, "busy")
        self.assertIn(v.reason, ("permission", "selection"))
        self.assertIsNone(v.pending)

    def test_last_prompt_line_wins_over_scrollback(self):
        self.assertEqual(pg.pending_text("❯ old\n…\n❯ \n", pg.CLAUDE), "")
        self.assertEqual(pg.pending_text("❯ \n…\n❯ new\n", pg.CLAUDE), "new")

    def test_a_grey_ghost_suggestion_is_idle_ready_not_pending(self):
        """Live incident, 2026-09-17T02:22Z: the model-switch menu was refused three
        times because Claude's own inline suggestion ("merge 4269", never typed) read
        as pending text -- Claude captures had no attributes at all before this fix,
        so a styled ghost line and typed text were indistinguishable."""
        ghost = "\x1b[38;5;246m❯\xa0\x1b[39m\x1b[38;5;246mmerge 4269\x1b[39m\n"
        v = pg.classify_pane(ghost, pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("idle-ready", ""))

    def test_typed_text_before_a_ghost_completion_still_refuses_the_typed_part(self):
        line = "\x1b[38;5;246m❯\xa0\x1b[39mmerge\x1b[38;5;246m 4269\x1b[39m\n"
        v = pg.classify_pane(line, pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "merge"))

    def test_a_colour_cube_foreground_is_REAL_input_not_a_ghost(self):
        """A 256-colour foreground is only a hint when it is the GREYSCALE RAMP
        (232-255). 200-231 are colour-cube entries a CLI may use for real input, and
        reading one as a hint empties the composer -- so a pane holding typed text
        reports idle-ready and the sender types over it. Fails closed on the cube."""
        line = "\x1b[39m❯ \x1b[38;5;208mdeploy\x1b[0m\n"
        v = pg.classify_pane(line, pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "deploy"))

    def test_a_ghost_run_that_WRAPS_stays_ghost_on_its_continuation_rows(self):
        """A dim placeholder longer than the pane wraps onto rows carrying no SGR of
        their own. Stripping ghost per-row leaves that tail as pending text, so Codex's
        EMPTY composer reads as occupied on a narrow pane and delivery refuses forever."""
        row1 = "\x1b[1m\u203a\x1b[0m \x1b[2mAsk Codex to do anythi"
        row2 = "ng in @filename\x1b[0m"
        width = len("\u203a Ask Codex to do anythi")
        # Fixture precondition, asserted rather than assumed: unless the prompt row is at least
        # `width` wide the continuation loop never runs and this passes without testing the wrap.
        self.assertGreaterEqual(len(pg._SGR.sub("", row1)), width,
                                "fixture no longer reaches the wrap path — widen row1 or lower width")
        self.assertEqual(pg.pending_text(row1 + "\n" + row2 + "\n", pg.CODEX, width), "")

    def test_wrapped_REAL_input_is_still_pending(self):
        """Control for the ghost-wrap case: an unstyled draft that wraps must survive."""
        cap = "\u203a deploy the whole thing\nto production now\n"
        width = len("\u203a deploy the whole thing")
        self.assertGreaterEqual(len("\u203a deploy the whole thing"), width,
                                "fixture no longer reaches the wrap path")
        self.assertEqual(
            pg.pending_text(cap, pg.CODEX, width), "deploy the whole thingto production now")

    def test_an_SGR2_ghost_suggestion_is_idle_ready(self):
        """Verbatim `capture-pane -p -e` from Claude Code v2.1.276 (Sutando-Pro's
        witness): the suggested reply is SGR 2, not a 256-colour grey."""
        v = pg.classify_pane("\x1b[39m❯ \x1b[2myes\x1b[0m\n", pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("idle-ready", ""))

    def test_a_typed_draft_from_the_same_capture_is_pending(self):
        """Its control, captured the same way: no styled run, so it stays a draft."""
        v = pg.classify_pane("\x1b[39m❯\xa0hello draft\n", pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "hello draft"))

    def test_typed_text_beside_a_dim_span_is_pending(self):
        """The undimmed remainder is what decides, not where the span sits."""
        v = pg.classify_pane("\x1b[39m❯ hi \x1b[2mghost\x1b[0m\n", pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "hi"))

    def test_a_grey_glyph_with_no_content_reads_as_an_EMPTY_composer(self):
        """The glyph itself is drawn in the ramp, so the ramp rule must not eat the
        prompt and lose the line. Composer-level only: an empty composer carries no
        idle affordance by itself, so classify_pane stays `unknown` without a footer."""
        self.assertEqual(pg.pending_text("\x1b[38;5;246m❯\xa0\x1b[39m\n", pg.CLAUDE), "")

    def test_unanchored_for_agents_in_prose_is_not_idle(self):
        """keweichen round-4 (review 5231933087): the old CLAUDE_IDLE pattern matched
        "for agents\\b" anywhere, so ordinary prose mentioning it (no prompt line at
        all) read as idle-ready. Anchored to the real footer's "<- for agents" shape;
        bare prose no longer matches."""
        v = pg.classify_pane("This guide is for agents who review code.\n", pg.CLAUDE)
        self.assertEqual(v.state, "unknown")

    def test_the_real_footers_for_agents_still_matches(self):
        self.assertEqual(state(f"❯ \n{FOOTER}\n", "claude"), "idle-ready")


class CodexSingleLineComposer(unittest.TestCase):
    PROMPT = "Reply exactly READY. Do not use tools."
    FOOTER = ("  \x1b[38;5;223mgpt-test default\x1b[39m · "
              "\x1b[38;5;151m/tmp/test…\x1b[39m  ⚠ "
              "\x1b[38;5;179m2 warnings\x1b[39m · \x1b[1mf2\x1b[0m to view")

    def test_colored_footer_with_one_structural_gap_preserves_exact_input(self):
        capture = f"\x1b[1m›\x1b[0m {self.PROMPT}\n\n{self.FOOTER}\n\n"
        self.assertEqual(pg.composer_text(capture, pg.CODEX), self.PROMPT)
        with mock.patch.object(sys, "stdin", io.StringIO(capture)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pg.main(["composer-text", "--runtime", "codex"]), 0)
        self.assertEqual(output.getvalue(), self.PROMPT + "\n")

    def test_wrapped_old_probe_extra_rows_and_unknown_frame_are_not_exact_input(self):
        old_wrapped = ("Sutando managed liveness check. Reply exactly READY. Do not use tools, read\n"
                       "  or write files, or send messages.")
        cases = [old_wrapped, self.PROMPT + "\n  user draft", self.PROMPT + "\n\n",
                 self.PROMPT + "\n" + self.FOOTER,
                 self.PROMPT + "\n  ⚠ 2 warnings · f2 to view"]
        for text in cases:
            with self.subTest(text=text):
                self.assertIsNone(pg.composer_text(f"› {text}\n\n{self.FOOTER}\n", pg.CODEX))
        for capture in [f"› {self.PROMPT}", f"› {self.PROMPT}\n  unknown status",
                        f"› {self.PROMPT}\n\n{self.FOOTER}\n  unexpected row"]:
            self.assertIsNone(pg.composer_text(capture, pg.CODEX))

    def test_indented_glyph_is_a_continuation_not_a_new_empty_or_exact_composer(self):
        for prefix in ["unknown draft", self.PROMPT]:
            for glyph in ["›", "»"]:
                capture = f"› {prefix}\n  {glyph} {self.PROMPT}\n\n{self.FOOTER}\n"
                self.assertIsNone(pg.composer_text(capture, pg.CODEX))
        self.assertIsNone(pg.composer_text(f"  › {self.PROMPT}\n{self.FOOTER}\n", pg.CODEX))

    def test_visible_spaces_and_control_bytes_are_never_folded_into_a_match(self):
        for suffix in [" ", " extra", "\t", "\r", "\v", "\x1f", "\x1b[2J", "\x1b[2m extra\x1b[0m"]:
            with self.subTest(suffix=repr(suffix)):
                self.assertNotEqual(pg.composer_text(f"› {self.PROMPT}{suffix}\n{self.FOOTER}\n",
                                                    pg.CODEX), self.PROMPT)
        text = self.PROMPT.replace("exactly READY", "exactly  READY")
        self.assertEqual(pg.composer_text(f"› {text}\n{self.FOOTER}\n", pg.CODEX), text)


def as_psmux(pane):
    """`pane` as psmux 3.4 writes it: a row's first character and every change of style open with a reset, and the row
    ends in one."""
    rows = []
    for cells in pg.pane_composer.styled_cells(pane.rstrip("\n") + "\n\n"):
        row, last = "", None
        for ch, style in cells or [("", pg.pane_composer.Style())]:
            row, last = row + ("" if style == last else "\x1b[0" + style.codes().replace("\x1b[", ";").replace("m", "") + "m") + ch, style
        rows.append(row + "\x1b[0m" * bool(cells))
    return "\n".join(rows) + "\n"


class CodexBoxedComposer(unittest.TestCase):
    """Codex 0.179 draws its composer between two rules, with the model footer and a hint row
    under the lower one. Rows are the CLI's own, with the path shortened."""
    PROMPT = "Reply exactly READY. Do not use tools."
    RULE = "\x1b[38;5;244m" + "─" * 80
    FOOTER = "\x1b[39m  \x1b[38;5;223mGPT-6.3-Astra default\x1b[39m · \x1b[38;5;151m/tmp/wd\x1b[39m"
    WARNING = "\x1b[39m" + " " * 55 + "⚠ \x1b[38;5;179m1 warning\x1b[39m · \x1b[1mf2\x1b[0m to view"
    FULL_FOOTER = FOOTER.replace("/tmp/wd", "/" + "d" * 51 + "/")
    HINTS = "  \x1b[1m←\x1b[0m for agents · \x1b[1m?\x1b[0m for shortcuts"

    def pane(self, *body, below=(FOOTER, WARNING), top=RULE):
        return "\n".join(["• Done.", "", top, "\x1b[1m\x1b[39m›\x1b[0m " + body[0], *body[1:],
                          self.RULE, *below]) + "\n\n"

    def test_an_empty_box_is_empty(self):
        for below in ((self.FOOTER, self.HINTS), (self.FOOTER, self.WARNING), (self.FOOTER,)):
            with self.subTest(below=below):
                pane = self.pane("\x1b[2mAsk Codex to do anything\x1b[0m", below=below)
                self.assertEqual(pg.composer_text(pane, pg.CODEX), "")
                self.assertEqual(state(pane, "codex"), "idle-ready")

    def test_a_typed_line_is_read_exactly(self):
        for below in ((self.FOOTER, self.WARNING), (self.FOOTER,), (self.FOOTER, "  \x1b[1mtab\x1b[0m to queue message"),
                      (self.FOOTER, "  \x1b[1m←\x1b[0m for agents ⚠ \x1b[38;5;179m2 warnings\x1b[39m · \x1b[1mf2\x1b[0m to view"),
                      (self.FULL_FOOTER, "  \x1b[38;5;151mwd\x1b[39m · \x1b[38;5;111msay hi\x1b[39m")):
            for text in (self.PROMPT, "/startup", "half typed"):
                with self.subTest(text=text, below=below):
                    self.assertEqual(pg.composer_text(self.pane(text, below=below), pg.CODEX), text)

    def test_a_draft_of_more_than_one_row_is_never_its_first_row(self):
        for rows in (("  my own words",), ("  " + "─" * 20, "  my own words"),
                     ("  " + "─" * 77, "  ───", "  my own words"), ("",), ("", "")):
            with self.subTest(rows=rows):
                pane = self.pane("/startup", *rows)
                self.assertIsNone(pg.composer_text(pane, pg.CODEX))
                self.assertIsNone(pg.automation_leftover(pane, pg.CODEX))

    def test_a_screen_says_the_same_where_every_row_ends_in_a_reset(self):
        # psmux 3.4 writes one after each captured row, an empty one too, and one before a plain row's text.
        def closed(pane):
            return "".join(("" if "\x1b" in row else "\x1b[0m") + f"{row}\x1b[0m\n" for row in pane.rstrip("\n").split("\n") + ["", ""])
        grey = "  \x1b[38;5;243mgpt-5 · my notes\x1b[39m"
        panes = {"typed": self.pane("/startup"), "a warning below": self.pane("/startup", below=(self.FOOTER, self.WARNING)),
                 "a full footer": self.pane("/startup", below=(self.FULL_FOOTER, "  \x1b[38;5;151mwd\x1b[39m · \x1b[38;5;111msay hi\x1b[39m")),
                 "a hint": self.pane("\x1b[2mAsk Codex to do anything\x1b[0m"), "two rows": self.pane("/startup", "  more"),
                 "cut, with a row like a footer": f"{self.RULE}\n\x1b[39m› /startup\n{grey}\n",
                 "a grey second row": f"\x1b[38;5;243m› \n  notes\x1b[39m\n{self.FOOTER}\n"}
        for on in ("1", "3", "4", "4:3", "21", "44", "48;5;17", "1;31", "38;5;1;1"):
            ends = f"\x1b[{on}mwords\x1b[39m\x1b[0m\nmore"      # this reset ends something, so it stays
            self.assertEqual(pg.without_spent_resets(ends), ends)
        for colour in ("38;5;1", "38;5;4", "38;2;1;7;40", "38:5:1", "38:2::1:7:40"):     # its numbers are no bold or background
            self.assertEqual(pg.without_spent_resets(f"\x1b[{colour}mwords\x1b[39m\x1b[0m more"), f"\x1b[{colour}mwords\x1b[39m more")
        link = "\x1b]8;;https://example.com\x07a"   # not a style: stays as it is
        self.assertEqual(pg.without_spent_resets(link), link)
        self.assertEqual(pg.without_spent_resets("\x1b[0;38;5;151ma\x1b[0;1mb\x1b[0mc\x1b[0m"), "\x1b[38;5;151ma\x1b[0;1mb\x1b[0mc")
        plain = "─" * 80
        for name in ("typed", "a full footer"):
            panes[f"{name}, a plain rule"] = panes[name].replace(self.RULE, plain)
        read = {}
        for name, pane in panes.items():
            with self.subTest(name):
                read[name] = pg.automation_leftover(pane, pg.CODEX)
                self.assertEqual(pg.automation_leftover(closed(pane), pg.CODEX), read[name])
                self.assertEqual(pg.automation_leftover(as_psmux(pane), pg.CODEX), read[name])
                self.assertEqual(pg.composer_text(pg.without_spent_resets(as_psmux(pane)), pg.CODEX), pg.composer_text(pane, pg.CODEX))
                self.assertEqual(pg.composer_text(pg.without_spent_resets(closed(pane)), pg.CODEX), pg.composer_text(pane, pg.CODEX))
                self.assertEqual(pg.without_spent_resets(pane), pane)
        self.assertEqual({name for name, text in read.items() if text}, {"typed", "a warning below", "typed, a plain rule"})

    def test_a_rejected_startup_in_the_box_is_a_leftover_and_nothing_else_is(self):
        for below in ((self.FOOTER, self.WARNING), (self.FOOTER, self.HINTS), (self.FOOTER,)):
            self.assertEqual(pg.automation_leftover(self.pane("/startup", below=below), pg.CODEX), "/startup", below)
        cases = {"longer": self.pane("/startup now"), "a second row": self.pane("/startup", "  more"),
                 "a rule typed under it": self.pane("/startup", "  " + "─" * 77, "  more"), "an empty box": self.pane(""),
                 "grey text behind it": self.pane("/startup\x1b[2m now\x1b[0m"), "no rule above": self.pane("/startup", top="  text"),
                 "cut at the bottom": f"{self.RULE}\n\x1b[39m› /startup\n", "no footer": self.pane("/startup", below=()),
                 "a question below": self.pane("/startup", below=("  Trust this folder?", self.FOOTER)),
                 "a wrapped footer": self.pane("/startup", below=(self.FULL_FOOTER, "  \x1b[38;5;151mwd\x1b[39m"))}
        for ask in ("Continue? [y/n]", "Continue? (yes/no)", "Continue? y/n", "Trust this folder?", "Press any key to continue"):
            cases[ask] = self.pane("/startup", below=(self.FULL_FOOTER, f"  \x1b[38;5;151m{ask}\x1b[39m"))
        cases["cut above a row like a footer"] = f"{self.RULE}\n\x1b[39m› /startup\n  gpt-5 · my notes\n"
        cases["a question on the footer row"] = self.pane("/startup", below=("  gpt-5 · /tmp  Continue? [y/n]",))
        cases["the same without a box"] = "• Done.\n\n› /startup\n\n  gpt-5 · /tmp  Continue? [y/n]\n"
        for name, pane in list(cases.items()):
            if "below" not in name:
                cases[f"{name}, plain rules"] = pane.replace(self.RULE, "─" * 80)
        for name, pane in cases.items():
            with self.subTest(name):
                self.assertIsNone(pg.automation_leftover(pane, pg.CODEX))

    def test_a_wrapped_footer_is_the_model_and_the_folder_alone(self):
        def footer(*rows):
            return tuple(f"  \x1b[38;5;151m{row}\x1b[39m" for row in rows)
        home = os.path.expanduser("~")
        folder = home + "/Library/Application Support/space.ag2.desktop/engine/sutando"
        model = "gpt-5.6-codex high · "
        # Wrapped at the blank, and in the middle of a word too long for the row.
        at_blank = footer(model + "~/Library/Application", "Support/space.ag2.desktop/engine/sutando")
        in_word = footer(model + "/" + "d" * (76 - len(model)), "d" * 20 + "/wd")
        long = "/" + "d" * (76 - len(model) + 20) + "/wd"
        wide = footer(model + "~/Library/Application Support/space.ag2.desktop/engine/sutando")
        for name, below, cwd in (("at a blank", at_blank, folder), ("in a word", in_word, long), ("a wide window", wide, folder)):
            with self.subTest(name):
                self.assertEqual(pg.automation_leftover(self.pane("/startup", below=below), pg.CODEX, cwd=cwd), "/startup")
        with mock.patch.object(pg, "os", SimpleNamespace(path=ntpath, sep="\\")), \
                mock.patch.dict(os.environ, {"USERPROFILE": "C:\\Users\\Me"}):
            shown = ("GPT-5.6-codex high · ~\\Sutando", "App\\Engine")
            for cwd, taken in (("C:/Users/Me/Sutando App/Engine", True), ("c:/users/me/sutando app/engine", True),
                               ("/c/Users/Me/Sutando App/Engine", False), ("C:/Users/Me/Sutando App", False)):
                with self.subTest("a Windows folder", cwd=cwd):
                    self.assertEqual(pg._is_wrapped_footer(list(shown), cwd), taken)
        asks = ("Continue? [y/n]", "Trust this folder?", "Support/space.ag2.desktop/engine/sutando [y/n]")
        refused = {ask: (self.pane("/startup", below=footer(model + "~/Library/Application", ask)), folder) for ask in asks}
        srv = "/srv/" + "a" * 50
        short = footer(model + srv, "Trust this folder? · " + srv)
        asked = footer(model + "/srv/project-alpha1  Trust this folder? · /srv/project-", "alpha1")
        before = footer("gpt-5.6-codex high  Trust the folder that is named here? · /srv/project-", "alpha1")
        press = footer("gpt-5.6 Press Enter · " + srv[:52], srv[52:] + "b" * 9)
        refused.update({
            "a question on the first row": (self.pane("/startup", below=asked), "/srv/project-alpha1"),
            "a short prompt in place of a setting": (self.pane("/startup", below=press), srv + "b" * 9),
            "a question before the folder": (self.pane("/startup", below=before), "/srv/project-alpha1"),
            "a question that repeats the folder": (self.pane("/startup", below=short), srv),
            "a draft": (self.pane("/startup now", below=at_blank), folder), "a longer draft": (self.pane("/startup", "  more", below=at_blank), folder),
            "another folder": (self.pane("/startup", below=at_blank), folder + "/x"), "the end of the folder": (self.pane("/startup", below=at_blank), "/sutando"),
            "no folder": (self.pane("/startup", below=at_blank), None), "an empty one": (self.pane("/startup", below=at_blank), ""),
            "a relative one": (self.pane("/startup", below=at_blank), "sutando"),
            "a question after the folder": (self.pane("/startup", below=(*at_blank, "  Continue? [y/n]")), folder)})
        for name, (pane, cwd) in refused.items():
            with self.subTest(name):
                self.assertIsNone(pg.automation_leftover(pane, pg.CODEX, cwd=cwd))
        with mock.patch.object(sys, "stdin", io.StringIO(self.pane("/startup", below=at_blank))), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pg.main(["leftover", "--runtime", "codex", "--cwd", folder]), 0)
        self.assertEqual(output.getvalue(), "/startup\n")

    def test_a_box_that_is_cut_or_has_something_else_under_it_is_not_read(self):
        cases = {"no rule above": self.pane(self.PROMPT, top="  text"),
                 "no lower rule": f"{self.RULE}\n› {self.PROMPT}\n",
                 "no footer": self.pane(self.PROMPT, below=()),
                 "another row first": self.pane(self.PROMPT, below=("  Trust this folder?", self.FOOTER)),
                 "an unknown second row": self.pane(self.PROMPT, below=(self.FOOTER, "  Continue? y/n")),
                 "a hint with more after it": self.pane(self.PROMPT, below=(self.FOOTER, self.HINTS + "  Continue?")),
                 "a coloured row the footer had room for": self.pane(
                     self.PROMPT, below=(self.FOOTER, "  \x1b[38;5;151mContinue?\x1b[39m")),
                 "a plain row under a full footer": self.pane(self.PROMPT, below=(self.FULL_FOOTER, "  Continue?")),
                 "a third row": self.pane(self.PROMPT, below=(self.FOOTER, self.WARNING, "  more"))}
        for name, pane in cases.items():
            with self.subTest(name):
                self.assertIsNone(pg.composer_text(pane, pg.CODEX))


class CodexClassification(unittest.TestCase):
    def test_model_footer_without_a_composer_is_not_permission_to_type(self):
        self.assertEqual(pg.classify_pane(CODEX_157_FOOTER, pg.CODEX).state, "unknown")

    def test_current_codex_composer_and_model_footer_are_idle_ready(self):
        for capture in (CODEX_157_IDLE, "› stale startup draft\n" + CODEX_157_IDLE):
            v = pg.classify_pane(capture, pg.CODEX)
            self.assertEqual((v.state, v.pending), ("idle-ready", ""))
        self.assertEqual(pg.pending_text(CODEX_157_IDLE, pg.CODEX), "")
        self.assertEqual(pg.composer_text(CODEX_157_IDLE, pg.CODEX), "")
        self.assertEqual(pg.after_prompt(CODEX_157_IDLE, pg.CODEX), f"\n{CODEX_157_FOOTER.strip()}")

    def test_current_codex_glyph_with_a_typed_draft_is_pending(self):
        capture = f"\x1b[1m»\x1b[0m half typed\n{CODEX_157_FOOTER}\n"
        v = pg.classify_pane(capture, pg.CODEX)
        self.assertEqual((v.state, v.pending), ("pending", "half typed"))
        self.assertEqual(pg.composer_text(capture, pg.CODEX), "half typed")

    def test_both_codex_glyphs_are_recognized_when_the_prompt_changes(self):
        capture = "› stale draft\n\x1b[1m»\x1b[0m current draft\n"
        self.assertEqual(pg.pending_text(capture, pg.CODEX), "current draft")
        self.assertEqual(pg.composer_text(capture + CODEX_157_FOOTER, pg.CODEX), "current draft")
        self.assertEqual(pg.after_prompt(capture, pg.CODEX), "")

    def test_current_codex_picker_row_is_busy(self):
        v = pg.classify_pane("  Select Model and Effort\n» 4. gpt-5.5 (current)\n", pg.CODEX)
        self.assertEqual((v.state, v.reason), ("busy", "selection"))

    def test_dim_placeholder_is_idle_ready_not_pending(self):
        v = pg.classify_pane(CODEX_DIM_IDLE, pg.CODEX)
        self.assertEqual((v.state, v.pending), ("idle-ready", ""))

    def test_an_UNSTYLED_literal_matching_the_placeholder_text_is_PENDING_not_idle(self):
        """keweichen/qingyun-wu, 04:07-04:23Z: the exact-text fallback let someone who
        actually TYPED this exact phrase (unstyled, e.g. a plain capture without -e) be
        read as an empty composer, and worse, let the phrase ANYWHERE in the tail (prose,
        old transcript) authorize idle-ready with no current-prompt line at all. Every
        real capture is taken with -e now (pane_gate.observe always passes escapes=True),
        so an unstyled match is never the genuine placeholder -- it fails closed as typed
        text, and prose with no glyph line stays unknown."""
        v = pg.classify_pane("› Ask Codex to do anything\n", pg.CODEX)
        self.assertEqual((v.state, v.pending), ("pending", "Ask Codex to do anything"))

    def test_the_placeholder_phrase_in_PROSE_with_no_prompt_line_is_UNKNOWN_not_idle(self):
        v = pg.classify_pane("some earlier transcript said Ask Codex to do anything once\n", pg.CODEX)
        self.assertEqual(v.state, "unknown")

    def test_the_REAL_styled_placeholder_is_still_idle_ready(self):
        v = pg.classify_pane(CODEX_DIM_IDLE, pg.CODEX)
        self.assertEqual((v.state, v.pending), ("idle-ready", ""))

    def test_shared_footer_after_bare_glyph_is_idle_ready(self):
        # The launcher's pinned stale-running recovery pane.
        self.assertEqual(state(f"›\n{FOOTER}\n", "codex"), "idle-ready")

    def test_typed_text_is_pending(self):
        v = pg.classify_pane("\x1b[1m›\x1b[0m half typed\n", pg.CODEX)
        self.assertEqual((v.state, v.pending), ("pending", "half typed"))

    def test_picker_row_is_busy(self):
        v = pg.classify_pane(CODEX_PICKER, pg.CODEX)
        self.assertEqual(v.state, "busy")
        self.assertEqual(v.reason, "selection")
        self.assertEqual(state("› 4. gpt-5.5 (current)\n", "codex"), "busy")

    def test_working_marker_is_busy(self):
        self.assertEqual(state("◦ Working (2m • esc to interrupt)\n", "codex"), "busy")

    def test_claude_glyph_is_not_the_codex_prompt(self):
        self.assertIsNone(pg.pending_text("❯ half typed\n", pg.CODEX))
        self.assertNotEqual(state("❯ half typed\n", "codex"), "pending")

    def test_a_gate_appearing_BELOW_a_stale_empty_composer_is_still_busy(self):
        """keweichen round-4, 2026-09-17 (review 5231933087): the composer/footer can
        be genuinely idle-shaped in the capture, and a gate can render UNDER it in the
        SAME capture (composer drawn first, dialog printed right after) -- the composer
        being empty is not proof nothing below it is asking for input. after_prompt()
        must be checked, not just the empty/placeholder composer line. OLD behaviour:
        idle-ready (wrong -- would send into the gate). NEW: busy/"press-enter"."""
        capture = f"{CODEX_IDLE}Login successful. Press Enter to continue\u2026\n"
        v = pg.classify_pane(capture, pg.CODEX)
        self.assertEqual((v.state, v.reason), ("busy", "press-enter"))


class QuotedDialogAboveTheTurnIsTranscript(unittest.TestCase):
    """Tool output quoting a dialog sits above the turn's spinner; only rows below it are live."""
    QUOTED = ("  ⎿  │ ❯ 1. Yes                                          │\n"
              "     │ Enter to select · ↑/↓ to navigate · Esc to cancel │\n"
              "✻ Perambulating… (1m 46s · esc to interrupt)\n")

    def test_a_working_turn_with_a_draft_is_not_held_by_quoted_output(self):
        v = pg.classify_pane(f"{self.QUOTED}❯ half typed\n{FOOTER}\n", pg.CLAUDE)
        self.assertEqual((v.state, v.reason), ("busy", "working"))

    def test_a_live_dialog_below_the_spinner_still_holds_the_pane(self):
        live = "Select an option:\n❯ 1. main.py\n  2. util.py\n  Enter to select · Esc to cancel\n"
        v = pg.classify_pane(self.QUOTED + live, pg.CLAUDE)
        self.assertEqual((v.state, v.reason), ("busy", "selection"))

    def test_live_tail_keeps_everything_without_a_turn_row(self):
        self.assertEqual(pg.live_tail(["a", "b"]), ["a", "b"])


class ASpinnerRowAloneIsATurnRunning(unittest.TestCase):
    """Claude Code 2.1.322 draws a running turn as its spinner row alone, with no "esc to
    interrupt" anywhere on the pane. A live -e capture (tool rows made generic): 19m into a turn.
    The fixture spells ESC as the text \\x1b, since `gh pr diff` refuses raw escape bytes."""

    REAL = (Path(__file__).resolve().parent / "fixtures" / "pane-claude-turn-in-flight-spinner-only.txt"
            ).read_text(encoding="utf-8").replace("\\x1b", "\x1b")
    SPINNER = next(ln for ln in REAL.splitlines() if "Shimmying" in ln)
    TIP = next(ln for ln in REAL.splitlines() if "Tip:" in ln)
    PERMISSION = "⏺ Bash(rm -rf build)\n  Do you want to proceed?\n  Allow this action\n  Esc to cancel\n"

    def verdict(self, pane, adapter=pg.CLAUDE):
        v = pg.classify_pane(pane, adapter)
        return v.state, v.reason

    def test_a_live_turn_without_the_busy_marker_is_working(self):
        self.assertFalse(wedge.frame_working(self.REAL))
        self.assertEqual(self.verdict(self.REAL), ("busy", "working"))
        self.assertTrue(pg.accepts_input(pg.classify_pane(self.REAL, pg.CLAUDE)))

    def test_a_turn_seconds_old_is_working_from_its_first_second(self):
        fresh = self.REAL.replace("19m 30s", "2s")
        self.assertNotEqual(fresh, self.REAL)
        self.assertFalse(pg.turn_in_flight(fresh))  # the limit-outrun threshold is unchanged
        self.assertEqual(self.verdict(fresh), ("busy", "working"))

    def test_a_turn_retrying_with_no_limit_on_screen_is_still_working(self):
        retry = self.REAL.replace("(19m 30s", "(retrying in 30s · attempt 3/10 · 19m 30s")
        self.assertNotEqual(retry, self.REAL)
        self.assertEqual(self.verdict(retry), ("busy", "working"))

    def test_control_a_finished_turn_is_idle_ready(self):
        done = self.REAL.replace(f"{self.SPINNER}\n{self.TIP}\n", "✻ Cooked for 2m 3s\n")
        self.assertNotIn("Shimmying", done)
        self.assertEqual(self.verdict(done), ("idle-ready", "idle footer or empty composer"))

    def test_control_a_spinner_under_a_later_finished_turn_is_history(self):
        later = self.REAL.replace(f"{self.TIP}\n", f"{self.TIP}\n⏺ Done.\n✻ Cooked for 2m 3s\n")
        self.assertEqual(self.verdict(later), ("idle-ready", "idle footer or empty composer"))

    def idle_after(self, reply):
        """The capture's frame after a short turn whose reply is `reply`, with no completion row."""
        return self.REAL.replace(f"{self.SPINNER}\n{self.TIP}\n", reply)

    def test_a_spinner_quoted_in_a_finished_reply_is_not_a_turn(self):
        # Reply and tool text are indented; the CLI draws its live spinner at column 0.
        quoted = "⏺ The worker pane reads:\n  ✳ Moonwalking… ({}s · ↓ 12 tokens)\n  so it was busy then.\n"
        fenced = ("⏺ The worker pane reads:\n  ```\n  ✳ Moonwalking… ({}s · ↓ 12 tokens)\n"
                  "  ```\n")
        for name, reply in (("indented", quoted), ("fenced", fenced)):
            with self.subTest(quote=name):
                pane = self.idle_after(reply.format(3))
                self.assertIsNotNone(pg.turn_status(pane.splitlines()))  # the row reads as a spinner
                self.assertEqual(self.verdict(pane), ("idle-ready", "idle footer or empty composer"))
                self.assertFalse(pg.turn_in_flight(self.idle_after(reply.format(30))))

    def test_control_a_reply_whose_bullet_row_quotes_a_spinner_is_idle(self):
        pane = self.idle_after("⏺ ✳ Moonwalking… (3s · ↓ 12 tokens) was the worker pane.\n")
        self.assertEqual(self.verdict(pane), ("idle-ready", "idle footer or empty composer"))

    def test_control_a_dialog_under_the_spinner_still_holds_its_gate(self):
        rows = self.REAL.splitlines()
        at = rows.index(self.TIP) + 1
        pane = "\n".join(rows[:at]) + "\n" + self.PERMISSION + rows[-1] + "\n"
        self.assertEqual(self.verdict(pane), ("busy", "permission"))

    def test_control_a_codex_pane_quoting_a_claude_spinner_stays_idle(self):
        # Column 0 too: Codex draws no such row, so the adapter, not the indent, is what refuses it.
        row = pg.SGR_STRIP.sub("", self.SPINNER)
        for indent in ("    ", ""):
            with self.subTest(indent=len(indent)):
                quoted = (f"• Ran tmux capture-pane -p -t worker\n  └ ⏺ Waiting for CI\n"
                          f"{indent}{row}\n\n{CODEX_IDLE}")
                self.assertIsNotNone(pg.turn_status(quoted.splitlines()))  # the row reads as a spinner
                self.assertEqual(self.verdict(quoted, pg.CODEX)[0], "idle-ready")


class GateSignaturesNeedACurrentAffordance(unittest.TestCase):
    """A finished turn's prose above the runtime's empty composer is history; only a dialog that
    shows how to answer it (caret on a numbered row, an Enter/Esc hint) holds the pane."""

    def test_select_prose_above_the_codex_composer_is_idle_ready(self):
        # The reviewer's repro; "Choose" is the control that never matched a signature.
        for prose in ("Select the best file for the user.", "Choose the best file for the user."):
            v = pg.classify_pane(f"• {prose}\n\n{CODEX_IDLE}", pg.CODEX)
            self.assertEqual((v.state, v.pending), ("idle-ready", ""), prose)

    def test_a_real_codex_picker_or_approval_stays_busy(self):
        v = pg.classify_pane(CODEX_PICKER + "  Press enter to confirm or esc to go back\n", pg.CODEX)
        self.assertEqual((v.state, v.reason), ("busy", "selection"))
        approval = ("Would you like to run the following command?\n  $ rm -rf build\n"
                    "› 1. Yes, proceed\n  2. No, and tell Codex what to do differently (esc)\n")
        self.assertEqual(pg.classify_pane(approval, pg.CODEX).state, "busy")

    def test_a_codex_picker_quoting_a_limit_still_asks_for_a_selection(self):
        dialog = ("The export says you hit your usage limit. What should it do?\n"
                  "› 1. Retry\n  2. Exit\n  Press enter to confirm or esc to go back\n")
        v = pg.classify_pane(dialog, pg.CODEX)
        self.assertEqual((v.state, v.reason), ("busy", "selection"))
        self.assertFalse(pg.is_usage_limit(v.reason, dialog))
        banner = "You've hit your weekly limit · resets at 3pm\n" + dialog
        self.assertEqual(pg.classify_pane(banner, pg.CODEX).reason, "session-limit")

    def test_select_prose_above_the_claude_composer_is_idle_ready_and_a_row_picker_is_busy(self):
        self.assertEqual(state(f"● Select the best file for the user.\n{CLAUDE_IDLE}", "claude"), "idle-ready")
        self.assertEqual(state("● Select the best file.\n❯ 1. main.py\n  2. util.py\n", "claude"), "busy")

    def test_prose_above_typed_text_is_pending_not_busy(self):
        v = pg.classify_pane(f"● Select the best file for the user.\n❯ half typed\n{FOOTER}\n", pg.CLAUDE)
        self.assertEqual((v.state, v.pending), ("pending", "half typed"))

    def test_every_broad_signature_is_prose_above_an_empty_composer(self):
        for kind, prose, _ in BROAD_SIGNATURES:
            self.assertEqual(state(f"● {prose}\n{CLAUDE_IDLE}", "claude"), "idle-ready", kind)
            self.assertEqual(state(f"• {prose}\n{CODEX_IDLE}", "codex"), "idle-ready", kind)

    def test_every_broad_signature_is_a_gate_in_its_live_dialog(self):
        for kind, _, dialog in BROAD_SIGNATURES:
            v = pg.classify_pane(dialog, pg.CLAUDE)
            self.assertEqual((v.state, v.reason), ("busy", kind))

    def test_focused_fable_switch_row_is_the_fable_gate(self):
        dialog = ("  You've reached your Fable limit\n  ❯ Switch to Opus 5 and continue\n"
                  "    Continue with Fable 5.1\n  Esc to cancel\n")
        self.assertEqual(pg.classify_pane(dialog, pg.CLAUDE).reason, "fable-limit")

    def test_an_unlisted_dialog_with_a_hint_is_unknown_never_idle(self):
        novel = "  Overwrite the existing config file?\n  (Enter to confirm · Esc to cancel)\n"
        for runtime in pg.ADAPTERS:
            self.assertEqual(state(novel, runtime), "unknown", runtime)

    def test_an_unlisted_dialog_BELOW_a_stale_idle_composer_is_not_idle_ready(self):
        """The dialog-alone case already passed; the defect needed the stale composer above it.
        keweichen/round-4: a styled empty composer + footer flipped the verdict to idle-ready."""
        novel = "  Overwrite the existing config file?\n  (Enter to confirm \u00b7 Esc to cancel)\n"
        v = pg.classify_pane(f"{CLAUDE_IDLE}{novel}", pg.CLAUDE)
        self.assertNotEqual(v.state, "idle-ready", f"stale composer vouched for a live dialog: {v}")
        self.assertIn(v.state, pg.UNSAFE_STATES, v)
        # the control: a genuinely idle composer with nothing under it must still deliver
        self.assertEqual(pg.classify_pane(CLAUDE_IDLE, pg.CLAUDE).state, "idle-ready")

    def test_an_empty_composer_outside_the_tail_window_vouches_for_nothing(self):
        far = "\n".join(f"line {i}" for i in range(20))
        dialog = "  Login successful. Press Enter to continue…\n"
        self.assertEqual(pg.classify_pane(f"❯ \n{far}\n{dialog}", pg.CLAUDE).reason, "press-enter")


class SharedStates(unittest.TestCase):
    def test_abnormal_patterns_win_over_gate_text(self):
        self.assertEqual(state("Compacting context…\n", "codex"), "abnormal")
        v = pg.classify_pane(f"You've hit your session limit\n❯ \n{FOOTER}\n", pg.CLAUDE)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("quota-limit", v.reason)

    def test_empty_or_failed_capture_is_unknown_never_idle(self):
        for runtime in pg.ADAPTERS:
            for text in (None, "", "\n\n", "   \n"):
                self.assertEqual(state(text, runtime), "unknown", (runtime, text))

    def test_prose_without_affordance_is_unknown(self):
        self.assertEqual(state("Reading the file now.\nDone.\n", "claude"), "unknown")

    def test_classify_reads_the_same_tail_window_as_the_monitor(self):
        far = "\n".join(f"line {i}" for i in range(40))
        self.assertEqual(state(f"❯ \n{FOOTER}\n{far}\n", "claude"), "unknown")


class WrappedComposerIsStillTheComposer(unittest.TestCase):
    """A composer wider than the pane continues onto glyph-less rows.

    Read without `width`, those rows look like content sitting BELOW an empty
    prompt, which inverts both answers: the pending text comes back truncated,
    and the wrapped tail gets fingerprinted as a gate beneath the composer.
    """

    # "\u203a abcdefgh" is exactly 10 columns, so the row is full and wraps.
    WRAPPED = "\u203a abcdefgh\nijklm\nGATE?\n"

    def test_a_full_width_prompt_row_absorbs_the_rows_that_wrapped_from_it(self):
        self.assertEqual(pg.pending_text(self.WRAPPED, pg.CODEX, 10), "abcdefghijklm")

    def test_without_a_width_the_wrapped_tail_is_lost(self):
        # Why every caller must pass its real pane width, not 0.
        self.assertEqual(pg.pending_text(self.WRAPPED, pg.CODEX), "abcdefgh")

    def test_a_row_short_of_the_width_did_not_wrap_so_nothing_is_absorbed(self):
        self.assertEqual(pg.pending_text("\u203a short\ntrailing\n", pg.CODEX, 40), "short")

    def test_a_following_prompt_glyph_ends_the_continuation(self):
        # The next composer is a new prompt, never a continuation of the last.
        self.assertEqual(pg.pending_text("\u203a abcdefgh\n\u203a second\n", pg.CODEX, 10), "second")

    def test_after_prompt_starts_below_the_wrapped_rows_not_inside_them(self):
        self.assertEqual(pg.after_prompt(self.WRAPPED, pg.CODEX, 10), "GATE?")
        # Without the width the composer's own tail is misread as content below it.
        self.assertEqual(pg.after_prompt(self.WRAPPED, pg.CODEX), "ijklm\nGATE?")

    def test_after_prompt_keeps_unwrapped_rows_below_a_short_prompt(self):
        self.assertEqual(pg.after_prompt("\u203a hi\nGATE?\n", pg.CODEX, 40), "GATE?")


class ClassifyPaneSeesPastTheTailTruncation(unittest.TestCase):
    """classify_pane read only the last TAIL_LINES rows before searching for the
    prompt glyph, so a draft with more continuation rows than that lost its own
    glyph line to truncation -- the footer beneath it then read as an empty,
    idle composer, and a notifier would type the next task over the unsubmitted
    draft and press Enter (keweichen, #4320 review, live capture with 20+ rows).
    """

    def test_a_draft_wrapped_past_the_tail_window_is_still_pending_not_idle(self):
        self.assertGreater(24, pg.TAIL_LINES,
                            "fixture no longer exceeds TAIL_LINES \u2014 it would no longer reach the bug")
        rows = "\n".join(f"continuation row {i}" for i in range(24))
        capture = f"\u203a owner draft starts\n{rows}\n{FOOTER}\n"
        v = pg.classify_pane(capture, pg.CODEX)
        self.assertEqual(v.state, "pending")
        self.assertEqual(v.pending, "owner draft starts")

    def test_control_the_same_capture_truncated_to_the_tail_loses_the_glyph(self):
        # Proves the fixture actually exercises truncation, not some other path.
        rows = "\n".join(f"continuation row {i}" for i in range(24))
        capture = f"\u203a owner draft starts\n{rows}\n{FOOTER}\n"
        lines = pg._tail_lines(capture)
        self.assertIsNone(pg.prompt_line("\n".join(lines), pg.CODEX),
                           "control invalid: the truncated tail still contains the glyph line")


class ComposerTextStripsTheWholeFooterNotJustOneRow(unittest.TestCase):
    """composer_text() (moved here from core-input-watch.py's `_composer_text`,
    which now aliases it) parses task-notifier.sh's EXACT-equality staging
    checks. A live Claude Code footer can render the idle-footer row AND a
    separate rotating "Tip: ..." row beneath it; the old implementation popped
    only one non-border trailing row, so the tip leaked straight into staged
    text and a real prompt never compared equal to itself (keweichen/qingyun,
    #4320 round 5 -- a live incident, not a hypothetical: 47 minutes of a
    Claude task-notifier refusing every delivery with "composer holds <task>'s
    prompt with other text").
    """

    def test_a_footer_with_a_status_row_and_a_tip_row_still_strips_clean(self):
        capture = f"❯ Sutando task ready: task-x.txt\n{FOOTER}\nTip: Use /btw to send feedback\n"
        self.assertEqual(pg.composer_text(capture), "Sutando task ready: task-x.txt")

    def test_control_the_single_row_footer_already_stripped_clean(self):
        # Proves the fixture reaches the leak path for the right reason: the
        # ONE-row footer was already clean before this fix.
        capture = f"❯ Sutando task ready: task-x.txt\n{FOOTER}\n"
        self.assertEqual(pg.composer_text(capture), "Sutando task ready: task-x.txt")

    def test_an_owner_row_reading_tip_survives_the_strip(self):
        # Popping the real tip row must not re-classify an interior row: only
        # the LAST matching row is ever popped, same guarantee as the idle row.
        capture = f"❯ Sutando task ready: task-x.txt\nTip: this is what I typed\n{FOOTER}\n"
        self.assertEqual(pg.composer_text(capture),
                          "Sutando task ready: task-x.txtTip: this is what I typed")

    def test_no_prompt_line_is_none_not_a_leaked_footer(self):
        self.assertIsNone(pg.composer_text("no prompt line here\njust text"))

    def test_composer_text_cli_subcommand_matches_the_pending_contract(self):
        out, err = io.StringIO(), io.StringIO()
        stdin = f"❯ Sutando task ready: task-x.txt\n{FOOTER}\nTip: Use /btw to send feedback\n"
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pg.main(["composer-text", "--runtime", "claude"])
        self.assertEqual((code, out.getvalue().strip()), (0, "Sutando task ready: task-x.txt"))

    def test_composer_text_cli_refuses_with_no_prompt_line(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("just prose, no glyph\n")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pg.main(["composer-text", "--runtime", "claude"])
        self.assertEqual(code, pg.EXIT_UNSAFE)
        self.assertEqual(out.getvalue(), "")


class ComposerTextEndsAtTheClosingRule(unittest.TestCase):
    """The recurrence of #4320 round 5 with a new trailing row (2026-09-25, two
    deliveries the owner had to press Enter on himself): Claude Code boxes the
    composer, and below the closing rule it now also draws an attachment strip
    ("⧉ <artifact>") after the status row. The trailing-row pops matched neither
    that strip nor the status row behind it, so the rule, the status row and the
    strip were all glued onto the staged text and EXACT equality never held.
    The composer ends at its closing rule; everything after it is frame."""

    REAL = Path(__file__).resolve().parent / "fixtures" / "pane-claude-composer-staged-with-artifact-strip.txt"

    def test_the_real_capture_reads_as_exactly_the_staged_prompt(self):
        text = pg.composer_text(self.REAL.read_text())
        self.assertTrue(text.startswith("Sutando task ready: task-325dc8f4149e103d54.txt."), text[:80])
        self.assertTrue(text.rstrip().endswith('--inbox  "/Users/wangchi/stando-ui/sutando/workspace/deliveries/17c6c3222a4a483b8c68652d58018ad7"'), text[-120:])
        for frame in ("⏵⏵", "⧉", "─", "bypass permissions"):
            self.assertNotIn(frame, text)

    def test_a_status_row_and_an_attachment_strip_below_the_rule_are_frame(self):
        capture = ("❯ Sutando task ready: task-x.txt\n"
                   "────────────────────────────\n"
                   "  ⏵⏵ bypass permissions on · 3 shells, 1 monitor · 1 feedback draft\n"
                   "  ⧉  errand-deck\n")
        self.assertEqual(pg.composer_text(capture), "Sutando task ready: task-x.txt")

    def test_owner_rows_above_the_rule_survive_even_when_they_look_like_frame(self):
        capture = ("❯ first line\n"
                   "  ⧉ this is what I typed\n"
                   "────────────────────────────\n"
                   "  ⏵⏵ bypass permissions on · 3 shells\n")
        self.assertEqual(pg.composer_text(capture), "first line  ⧉ this is what I typed")

    def test_an_interior_rule_row_is_typed_text_and_the_owner_draft_after_it_survives(self):
        # An interior rule is typed text: the draft after it must stay in the text, so
        # EXACT equality with the prompt cannot hold (a first-rule cut hid it: fail-open).
        capture = ("❯ Sutando task ready: task-x.txt\n"
                   "  ────────────\n"
                   "  owner draft\n"
                   "────────────────────────────\n"
                   "  ⏵⏵ bypass permissions on · 3 shells\n")
        text = pg.composer_text(capture)
        self.assertIn("owner draft", text)
        self.assertNotEqual(text.replace(" ", ""), "Sutandotaskready:task-x.txt")

    def test_no_rule_still_strips_the_one_row_footer(self):
        capture = f"❯ Sutando task ready: task-x.txt\n{FOOTER}\n"
        self.assertEqual(pg.composer_text(capture), "Sutando task ready: task-x.txt")

    CUT = Path(__file__).resolve().parent / "fixtures" / "pane-claude-composer-cut-whole-paste.txt"

    def test_a_whole_paste_cut_to_its_tail_parses_to_the_tail_never_the_prompt(self):
        # One tmux write past the CLI's input limit lands as its tail only; the reader
        # must report that tail as-is, so EXACT equality cannot hold and Enter is refused.
        text = pg.composer_text(self.CUT.read_text())
        self.assertEqual(text, '/scratchpad/witness-4795/ws/tasks"')
        prompt = 'Sutando task ready: task-witness-4795.txt. Read it and reply. --inbox "/x/scratchpad/witness-4795/ws/tasks"'
        self.assertNotEqual(text, prompt)
        self.assertTrue(prompt.endswith(text))
        for frame in ("⏵⏵", "⧉", "─", "Spinning"):
            self.assertNotIn(frame, text)


class ComposerFrameVisibility(unittest.TestCase):
    """composer_frame_visible: the closing rule or the idle footer below the prompt line
    means the box's end is on screen; neither means the screen bottom cut the box."""

    REAL = Path(__file__).resolve().parent / "fixtures" / "pane-claude-composer-staged-with-artifact-strip.txt"

    def test_the_real_capture_shows_its_frame(self):
        self.assertIs(pg.composer_frame_visible(self.REAL.read_text()), True)

    def test_a_box_running_off_the_screen_bottom_is_cut(self):
        capture = ("❯ Sutando task ready: task-x.txt. Read /some/where/task-x.txt, follow\n"
                   "  CLAUDE.md, complete the task, and write the result to /some/where/results\n")
        self.assertIs(pg.composer_frame_visible(capture), False)

    def test_no_prompt_line_is_unknown(self):
        self.assertIsNone(pg.composer_frame_visible("just transcript\n"))

    def test_the_cli_prints_visible_cut_or_refuses(self):
        import contextlib
        import io
        cases = [(self.REAL.read_text(), "visible\n", 0), ("❯ typed text\n  more typed text\n", "cut\n", 0),
                 ("just transcript\n", "", pg.EXIT_UNSAFE)]
        for capture, want, want_code in cases:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                sys.stdin = io.StringIO(capture)
                try:
                    code = pg.main(["composer-frame", "--runtime", "claude"])
                finally:
                    sys.stdin = sys.__stdin__
            self.assertEqual((out.getvalue(), code), (want, want_code), err.getvalue())


class TheAbnormalVerdictIsCliWedgesNotTheGatesOwn(unittest.TestCase):
    """The gate asks cli_wedge one question -- frame_abnormal -- and ranks nothing
    itself. A gate that composed the detectors and ordered them by hand once put
    the interrupt affordance above a retry, against the rule the window classifier
    already held (abnormal text outranks motion). Pinned by substitution: whatever
    cli_wedge answers is the verdict, and without its answer no banner is seen."""

    RETRY = "  ⎿  Connection error. Retrying in 2 seconds…"
    PARKED = "API Error: 529 Overloaded"
    INTERRUPT = "✻ Thinking… (12s · esc to interrupt)"

    def test_cli_wedges_answer_is_the_verdict_even_over_an_idle_footer(self):
        stub = wedge.FrameAbnormal("abnormal", ("stubbed-family",), False)
        with mock.patch.object(pg, "frame_abnormal", return_value=stub):
            v = pg.classify_pane(CLAUDE_IDLE, pg.CLAUDE)
        self.assertEqual((v.state, v.reason), ("abnormal", "stubbed-family"))

    def test_without_cli_wedges_answer_the_gate_sees_no_banner_at_all(self):
        with mock.patch.object(pg, "frame_abnormal", return_value=None):
            for text in (self.RETRY, self.PARKED):
                with self.subTest(text=text):
                    self.assertEqual(state(f"{text}\n{CLAUDE_IDLE}", "claude"), "idle-ready")

    def test_a_parked_line_beside_the_affordance_is_abnormal_as_the_window_rule_says(self):
        # cli_wedge: moving + abnormal is a warning; the affordance is motion, not health.
        v = pg.classify_pane(f"{self.INTERRUPT}\n{self.PARKED}\n{CLAUDE_IDLE}", pg.CLAUDE)
        self.assertEqual((v.state, v.reason, pg.accepts_input(v)), ("abnormal", "api-error", False))

    def test_a_named_dialog_still_outranks_a_parked_line_that_is_its_own_text(self):
        dialog = ("  You've reached your Fable limit\n  ❯ Switch to Opus 5 and continue\n"
                  "    Continue with Fable 5.1\n  Esc to cancel\n")
        self.assertIsNotNone(wedge.frame_abnormal(dialog))   # control: the line IS parked text
        self.assertEqual(pg.classify_pane(dialog, pg.CLAUDE).reason, "fable-limit")

    def test_a_retry_outranks_a_named_dialog(self):
        dialog = f"{self.RETRY}\n  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n  Esc to cancel\n"
        v = pg.classify_pane(dialog, pg.CLAUDE)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("retry:retrying", v.reason)


class ANamedLoginGateOutranksCliWedgesNewCoarserLabel(unittest.TestCase):
    """cli_wedge now recognises the login dialog's title as abnormal/needs-login
    (a narrower fix, this repo). The gate must still report the SPECIFIC named
    kind -- HITL's kind-string contract depends on "login", not "needs-login"."""

    def test_the_named_gate_wins(self):
        dialog = ("Select login method\n  \u276f 1. Log in with browser\n"
                  "    2. Paste code manually\n  Esc to cancel\n")
        v = pg.classify_pane(dialog, pg.CLAUDE)
        self.assertEqual((v.state, v.reason), ("busy", "login"))


class ARetryIsAbnormalEvenInsideARunningTurn(unittest.TestCase):
    """Owner's rule: retry means abnormal. The interrupt affordance stays on screen
    while the CLI retries, so "esc to interrupt" cannot vouch for a served turn --
    a line typed then queues into a turn that is not being served. Pinned in both
    orderings because the first draft ranked the affordance above the banner."""

    RETRY = "  ⎿  Connection error. Retrying in 2 seconds…"
    INTERRUPT = "✻ Thinking… (12s · esc to interrupt)"

    def test_control_the_affordance_alone_is_a_running_turn_that_accepts_input(self):
        v = pg.classify_pane(f"{self.INTERRUPT}\n{CLAUDE_IDLE}", pg.CLAUDE)
        self.assertEqual((v.state, v.reason, pg.accepts_input(v)), ("busy", "working", True))

    def test_a_retry_beside_the_affordance_holds_whichever_comes_first(self):
        for order in ((self.INTERRUPT, self.RETRY), (self.RETRY, self.INTERRUPT)):
            with self.subTest(order=order):
                v = pg.classify_pane("\n".join(order) + f"\n{CLAUDE_IDLE}", pg.CLAUDE)
                self.assertEqual(v.state, "abnormal")
                self.assertIn("retry:retrying", v.reason)
                self.assertFalse(pg.accepts_input(v))


class AbnormalIsBothOfCliWedgesFamilies(unittest.TestCase):
    """The gate is the ONE caller of cli_wedge's single-capture detectors. Before
    this it read only the line-anchored parked patterns, so a live retry banner
    ("Retrying in 2s") classified idle-ready and a caller typed into it; the Claude
    notifier compensated with its own second detector in a second place."""

    RETRY = "  ⎿  Connection error. Retrying in 2 seconds…"
    PARKED = "API Error: 529 Overloaded"
    PROSE = (
        "⏺ I once saw a Connection error. Retrying was the fix.",
        "  ⎿  Connection error. Retrying was the fix.",
        "⏺ API Error handling is covered by tests.",
        "  ⎿  Connection error. The fix was retrying",
        "⏺ I verified the docs that say\n  Connection error handling is covered by tests.",
    )

    def test_a_live_retry_banner_is_abnormal(self):
        v = pg.classify_pane(f"{self.RETRY}\n{CLAUDE_IDLE}", pg.CLAUDE)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("retry:retrying", v.reason)

    def test_control_the_same_retry_banner_was_invisible_to_the_parked_patterns(self):
        # Proves the fixture reaches the family only the banner grammar reads.
        self.assertEqual(wedge.matched_abnormal([self.RETRY]), [])

    def test_a_parked_api_error_banner_is_abnormal(self):
        v = pg.classify_pane(f"{self.PARKED}\n{CLAUDE_IDLE}", pg.CLAUDE)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("api-error", v.reason)

    def test_prose_about_errors_and_retries_stays_idle_ready(self):
        for line in self.PROSE:
            with self.subTest(line=line):
                self.assertEqual(state(f"{line}\n{CLAUDE_IDLE}", "claude"), "idle-ready")

    def test_accepts_input_is_idle_a_draft_or_a_running_turn_and_nothing_else(self):
        yes = [pg.Verdict("idle-ready", "idle footer or empty composer", ""),
               pg.Verdict("pending", "text at the prompt", "draft"),
               pg.Verdict("busy", "working")]
        no = [pg.Verdict("busy", "permission"), pg.Verdict("busy", "unlisted"),
              pg.Verdict("abnormal", "retry:retrying"), pg.Verdict("unknown", "no capture")]
        for v in yes:
            self.assertTrue(pg.accepts_input(v), v)
        for v in no:
            self.assertFalse(pg.accepts_input(v), v)

    def _healthy(self, stdin):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pg.main(["healthy", "--runtime", "claude"])
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_healthy_cli_exits_zero_for_a_running_turn_and_an_idle_composer(self):
        busy = f"✻ Thinking… (12s · esc to interrupt)\n❯ \n{FOOTER}\n"
        self.assertEqual(self._healthy(busy)[:2], (0, "busy"))
        self.assertEqual(self._healthy(CLAUDE_IDLE)[:2], (0, "idle-ready"))

    def test_healthy_cli_refuses_a_retry_banner_a_dialog_and_an_empty_capture(self):
        for cap in (f"{self.RETRY}\n{CLAUDE_IDLE}",
                    "Do you want to proceed?\n❯ 1. Yes\n  2. No\n", ""):
            with self.subTest(cap=cap[:30]):
                code, out, err = self._healthy(cap)
                self.assertEqual(code, pg.EXIT_UNSAFE)
                self.assertEqual(out, "", "a refusal must print no state on stdout")
                self.assertIn("not accepting input", err)


class CliExitCodesAreTheContract(unittest.TestCase):
    """Callers are shell. They branch on the exit code, so each one is pinned here."""

    def _run(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pg.main(argv)
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_safe_states_lists_exactly_the_safe_set_and_needs_no_runtime(self):
        code, out, _ = self._run(["safe-states"])
        self.assertEqual(code, 0)
        self.assertEqual(out.split(), [s for s in pg.STATES if not pg.state_is_unsafe(s)])

    def test_safe_states_omits_every_unsafe_state(self):
        # Membership is fail-closed: a caller matching against this list must
        # refuse anything absent from it, including `unknown`.
        _, out, _ = self._run(["safe-states"])
        for unsafe in pg.UNSAFE_STATES:
            self.assertNotIn(unsafe, out.split())

    def test_safe_prints_the_state_and_exits_zero_on_an_idle_composer(self):
        code, out, err = self._run(["safe", "--runtime", "codex"], "\u203a \n\u2190 for agents\n")
        self.assertEqual((code, out, err), (0, "idle-ready", ""))

    def test_safe_refuses_a_pending_composer_with_the_unsafe_code(self):
        code, out, err = self._run(["safe", "--runtime", "codex"], "\u203a half typed\n\u2190 for agents\n")
        self.assertEqual(code, pg.EXIT_UNSAFE)
        self.assertEqual(out, "", "a refusal must print no state on stdout")
        self.assertIn("pending", err)

    def test_safe_refuses_an_unreadable_capture_rather_than_calling_it_safe(self):
        code, _, err = self._run(["safe", "--runtime", "codex"], "")
        self.assertEqual(code, pg.EXIT_UNSAFE)
        self.assertIn("unknown", err)


class UnknownIsUnsafe(unittest.TestCase):
    """`unknown` is an absence of evidence, not evidence of safety.

    It authorized injection at three sites: the `pending` CLI collapsed None into "",
    tmux-send-line.sh's `[ -n "$PENDING" ]` therefore sent under --refuse-if-pending,
    and the notifier kept its own list that omitted it.
    """

    def test_unknown_is_in_the_unsafe_set(self):
        self.assertIn("unknown", pg.UNSAFE_STATES)
        self.assertTrue(pg.state_is_unsafe("unknown"))

    def test_only_idle_ready_is_safe_among_known_states(self):
        safe = [s for s in pg.STATES if not pg.state_is_unsafe(s)]
        self.assertEqual(safe, ["idle-ready"])

    def test_an_unrecognised_state_refuses_too(self):
        self.assertTrue(pg.state_is_unsafe("something-new"))
        self.assertTrue(pg.state_is_unsafe(""))

    def test_the_notifier_does_not_keep_its_own_copy_of_the_set(self):
        """One owner. A second list is how `unknown` stayed permissive after this
        module already classified the pane as unreadable."""
        src = (REPO / "src" / "agent" / "codex" / "cli" / "task-notifier.sh").read_text()
        self.assertNotIn("pending|busy|abnormal", src,
                         "task-notifier.sh restates the unsafe set instead of asking for it")
        self.assertIn("safe-states", src)

    def test_the_notifiers_predicate_actually_RUNS(self):
        """Extract pane_is_unsafe from the script and execute it on every state.

        The grep above is decorative on its own: the first version of this delegation
        omitted the sys.modules registration that dataclasses needs on 3.9, so the import
        raised, python exited 1, the shell read 1 as "not unsafe", and EVERY state --
        pending and abnormal included -- reported safe-to-type. The text assertion passed
        throughout. A predicate is only pinned by running it.
        """
        import re as _re
        script = (REPO / "src" / "agent" / "codex" / "cli" / "task-notifier.sh").read_text()
        m = _re.search(r'^pane_is_unsafe\(\) \{.*?^\}', script, _re.S | _re.M)
        self.assertTrue(m, "pane_is_unsafe not found in task-notifier.sh")
        gate = REPO / "src" / "delivery" / "pane_gate.py"
        with tempfile.TemporaryDirectory() as d:
            sh = Path(d) / "probe.sh"
            sh.write_text(f'NOTIFIER_PY={sys.executable}\nPANE_GATE_PY="{gate}"\n{m.group(0)}\n'
                          'if pane_is_unsafe "$1" 2>/dev/null; then echo UNSAFE; else echo SAFE; fi\n')
            def verdict(state):
                return subprocess.run(["bash", str(sh), state],
                                      capture_output=True, text=True).stdout.strip()
            self.assertEqual(verdict("idle-ready"), "SAFE")
            for state in ("unknown", "pending", "busy", "abnormal", "not-a-state"):
                self.assertEqual(verdict(state), "UNSAFE", f"{state} must refuse")
            # "" was SAFE here to stop a blank pane starving delivery; the real cause was
            # a fixture never staging sutando_platform.py, so every classify died on import.
            self.assertEqual(verdict(""), "UNSAFE",
                             "an unreadable pane may hold an unsent draft; absence of "
                             "evidence is not evidence of safety")


class ClaudeConstantsHaveOneOwner(unittest.TestCase):
    def test_core_input_watch_aliases_the_gate_constants(self):
        spec = importlib.util.spec_from_file_location("ciw", REPO / "src" / "core-input-watch.py")
        ciw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ciw)
        self.assertIs(ciw._IDLE, pg.CLAUDE_IDLE)
        self.assertIs(ciw._AWAIT_HINT, pg.AWAIT_HINT)
        self.assertIs(ciw._FABLE_TEXT, pg.FABLE_TEXT)
        self.assertIs(ciw._ANSI_SGR, pg.SGR_STRIP)
        self.assertEqual(ciw._SIGNATURES, pg.CLAUDE_GATE_SIGNATURES)
        self.assertTrue(ciw._is_idle_ready(f"❯ \n{FOOTER}\n"))


class VerdictShape(unittest.TestCase):
    def test_as_dict_is_exactly_the_three_fields(self):
        self.assertEqual(pg.Verdict("pending", "text at the prompt", "half typed").as_dict(),
                         {"state": "pending", "reason": "text at the prompt", "pending": "half typed"})
        self.assertEqual(pg.Verdict("unknown", "no capture").as_dict(),
                         {"state": "unknown", "reason": "no capture", "pending": None})


class Observe(unittest.TestCase):
    def _runner(self, calls, pane):
        def run(argv, **kw):
            calls.append(argv)
            if "list-windows" in argv:
                return SimpleNamespace(returncode=0, stdout="0\n")
            return SimpleNamespace(returncode=0, stdout=pane)
        return run

    def test_both_runtimes_capture_WITH_attributes(self):
        """Claude ghost suggestions and Codex's dim placeholder are both styled;
        prompt_line() needs attributes on either runtime to tell them from typed text."""
        calls = []
        v = pg.observe("/x.sock", "core", pg.CODEX, runner=self._runner(calls, CODEX_DIM_IDLE))
        self.assertEqual(v.state, "idle-ready")
        cap = [c for c in calls if "capture-pane" in c][0]
        self.assertEqual(cap[cap.index("capture-pane") + 1:cap.index("-t")], ["-e", "-p"])
        self.assertEqual(cap[cap.index("-t") + 1], "=core:0")
        calls.clear()
        pg.observe("/x.sock", "core", pg.CLAUDE, runner=self._runner(calls, f"❯ \n{FOOTER}\n"))
        cap = [c for c in calls if "capture-pane" in c][0]
        self.assertEqual(cap[cap.index("capture-pane") + 1:cap.index("-t")], ["-e", "-p"])

    def test_no_core_window_is_unknown(self):
        def run(argv, **kw):
            return SimpleNamespace(returncode=1, stdout="")
        self.assertEqual(pg.observe("/x.sock", "core", pg.CODEX, runner=run).state, "unknown")


class DeliverDelegates(unittest.TestCase):
    def test_calls_the_one_sender_with_runtime_and_maps_its_exit_codes(self):
        for code, status in ((0, "sent"), (3, "no-session"), (4, "no-tmux"), (5, "pending"),
                             (6, "queued"), (7, "unknown"), (2, "rejected"), (1, "failed")):
            calls = []

            def run(argv, **kw):
                calls.append(argv)
                return SimpleNamespace(returncode=code, stdout="", stderr=f"rc {code}")
            out = pg.deliver("hello", "core", "codex", "/s.sock", refuse_if_pending=True,
                             skip_if_queued="watcher", runner=run)
            self.assertEqual(len(calls), 1, "deliver must make exactly one call: the sender")
            argv = calls[0]
            self.assertEqual(argv[:4], [pg.bash_exe(), str(REPO / "scripts" / "tmux-send-line.sh"), "core", "hello"])
            self.assertEqual(argv[argv.index("--runtime") + 1], "codex")
            self.assertIn("--refuse-if-pending", argv)
            self.assertEqual(argv[argv.index("--skip-if-queued") + 1], "watcher")
            self.assertNotIn("tmux", argv)
            self.assertEqual((out.status, out.code, out.message), (status, code, f"rc {code}"))

    def test_dry_run_forwards_only_the_flags_it_was_given(self):
        calls, seen = [], {}

        def run(argv, **kw):
            calls.append(argv)
            seen.update(kw)
            return SimpleNamespace(returncode=0, stdout="would send: hello\n", stderr="")
        out = pg.deliver("hello", "core", "claude", dry_run=True, runner=run)
        self.assertEqual(seen.get("encoding"), "utf-8", "the sender hands on what this file prints, in UTF-8")
        argv = calls[0]
        self.assertIn("--dry-run", argv)
        for absent in ("--socket", "--refuse-if-pending", "--skip-if-queued"):
            self.assertNotIn(absent, argv)
        self.assertEqual((out.status, out.code, out.message), ("sent", 0, "would send: hello"))

    def test_unknown_runtime_is_rejected_before_any_call(self):
        with self.assertRaises(ValueError):
            pg.deliver("x", "core", "agy", runner=lambda *a, **k: self.fail("must not run"))

    def test_gate_owns_no_send_or_capture_of_its_own(self):
        src = (REPO / "src" / "delivery" / "pane_gate.py").read_text()
        # As argv tokens, not prose: the docstring names the sender it does not call.
        self.assertNotIn('"send-keys"', src)
        self.assertNotIn('"capture-pane"', src)


class EndToEndThroughTheRealScript(unittest.TestCase):
    """The real tmux-send-line.sh, a PATH tmux shim, and the gate's `pending` parse it calls back into."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.log = Path(self.tmp.name) / "tmux.log"
        shim = self.bin / "tmux"
        shim.write_text(
            "#!/usr/bin/env bash\n"
            f'. "{REPO}/tests/lib/tmux-fake-unwrap.sh"\n'
            "printf '%s\\n' \"$*\" >> \"$TMUX_LOG\"\n"
            "case \" $* \" in\n"
            "  *' capture-pane '*)\n"
            "    # After the payload is typed, a real terminal echoes it back on re-read --\n"
            "    # the sender's post-delay recheck (see tmux-send-line.sh) depends on that.\n"
            "    if grep -q -- \"-l hello\" \"$TMUX_LOG\" 2>/dev/null; then printf '\u203a hello\\n'\n"
            "    else printf '%b' \"$TMUX_PANE_TEXT\"; fi ;;\n"
            "esac\n"
            "exit 0\n")
        shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, pane, **kw):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", TMUX_LOG=str(self.log),
                   TMUX_PANE_TEXT=pane)
        return pg.deliver("hello", "probe", "codex", f"{self.tmp.name}/s.sock", refuse_if_pending=True,
                          runner=lambda argv, **k: subprocess.run(argv, env=env, **k), **kw)

    # There the key sender starts tmux without a shell, and a script can't stand in for it.
    @unittest.skipIf(sys.platform == "win32", "on Windows tmux-pane-keys-psmux-live covers this in a real pane")
    def test_dim_placeholder_sends_and_typed_text_refuses(self):
        out = self._run(CODEX_DIM_IDLE)
        self.assertEqual((out.status, out.code), ("sent", 0), out.message)
        log = self.log.read_text()
        self.assertIn("capture-pane -e -p -t probe", log)
        self.assertIn("send-keys -t probe -l hello", log)
        self.log.write_text("")
        out = self._run("\\033[1m›\\033[0m half typed\\n")
        self.assertEqual((out.status, out.code), ("pending", 5), out.message)
        self.assertIn("half typed", out.message)
        self.assertNotIn("send-keys", self.log.read_text())

    def test_picker_row_refuses(self):
        out = self._run(CODEX_PICKER.replace("\n", "\\n"))
        self.assertEqual((out.status, out.code), ("not-clear-below", 11), out.message)


# Codex rejects /startup and leaves it in the composer above an idle footer.
REJECTED_STARTUP = ("■ Unrecognized command '/startup'. Type \"/\" for a list of supported commands.\n\n"
                    f"\x1b[1m»\x1b[0m /startup\n\n{CODEX_157_FOOTER}\n")


class AutomationLeftoverIsExactlyAutomationText(unittest.TestCase):
    """Only a composer holding exactly text automation types may be cleared; anything else is a draft."""

    def test_a_rejected_startup_is_a_leftover_and_blocks_codex_dispatch(self):
        v = pg.classify_pane(REJECTED_STARTUP, pg.CODEX)
        self.assertEqual((v.state, v.pending), ("pending", "/startup"))
        self.assertEqual(pg.automation_leftover(REJECTED_STARTUP, pg.CODEX), "/startup")
        self.assertTrue(pg.blocks_dispatch(v, pg.CODEX))

    def test_a_leftover_is_known_where_every_row_ends_in_a_code(self):
        # As psmux 3.4 gave it back: a reset before and after a row's text, and on an empty row.
        self.assertEqual(pg.automation_leftover("\x1b[0;1m›\x1b[0m /startup\x1b[0m\n\x1b[0m\n\x1b[0m  gpt-5 · 90% left\x1b[0m\n\x1b[0m\n",
                                                pg.CODEX), "/startup")

        def closed(capture):
            return "".join(f"{row}\x1b[0m\n" for row in capture.rstrip("\n").split("\n") + ["", ""])
        self.assertEqual(pg.automation_leftover(closed(REJECTED_STARTUP), pg.CODEX), "/startup")
        self.assertEqual(pg.automation_leftover(as_psmux(REJECTED_STARTUP), pg.CODEX), "/startup")
        for more in ("m /startup now\n", "m /startup\n  and the rest\n"):
            self.assertIsNone(pg.automation_leftover(closed(REJECTED_STARTUP.replace("m /startup\n", more)), pg.CODEX), more)

    def test_every_other_composer_is_left_alone(self):
        cases = {
            "longer draft": REJECTED_STARTUP.replace("m /startup\n", "m /startup now\n"),
            "other command": REJECTED_STARTUP.replace("m /startup\n", "m /status\n"),
            "multi-line draft": REJECTED_STARTUP.replace("m /startup\n", "m /startup\n  and the rest\n"),
            "frame off screen": "\x1b[1m»\x1b[0m /startup\n",
            "empty composer": CODEX_157_IDLE,
            "plain draft": f"\x1b[1m»\x1b[0m half typed\n{CODEX_157_FOOTER}\n",
        }
        for name, capture in cases.items():
            with self.subTest(name):
                self.assertIsNone(pg.automation_leftover(capture, pg.CODEX))
        self.assertNotEqual(cases["longer draft"], REJECTED_STARTUP)
        self.assertNotEqual(cases["multi-line draft"], REJECTED_STARTUP)

    def test_claude_has_no_leftovers_and_its_drafts_do_not_block(self):
        capture = f"❯ /startup\n{FOOTER}\n"
        v = pg.classify_pane(capture, pg.CLAUDE)
        self.assertEqual(v.state, "pending")
        self.assertIsNone(pg.automation_leftover(capture, pg.CLAUDE))
        self.assertFalse(pg.blocks_dispatch(v, pg.CLAUDE))

    def test_abnormal_blocks_dispatch_on_every_runtime(self):
        for adapter in (pg.CLAUDE, pg.CODEX):
            self.assertTrue(pg.blocks_dispatch(pg.Verdict("abnormal", "provider-limit"), adapter))
            self.assertFalse(pg.blocks_dispatch(pg.Verdict("idle-ready", "idle"), adapter))

    def test_cli_exits_zero_only_for_a_leftover(self):
        argv = [sys.executable, str(REPO / "src" / "delivery" / "pane_gate.py"), "leftover", "--runtime", "codex"]
        hit = subprocess.run(argv, input=REJECTED_STARTUP, capture_output=True, text=True)
        self.assertEqual((hit.returncode, hit.stdout), (0, "/startup\n"))
        miss = subprocess.run(argv, input=f"\x1b[1m»\x1b[0m half typed\n{CODEX_157_FOOTER}\n",
                              capture_output=True, text=True)
        self.assertEqual((miss.returncode, miss.stdout), (1, ""))


class Cli(unittest.TestCase):
    def _cli(self, args, stdin):
        return subprocess.run([sys.executable, str(REPO / "src" / "delivery" / "pane_gate.py"), *args],
                              input=stdin, capture_output=True, text=True)

    def test_classify_prints_the_state(self):
        self.assertEqual(self._cli(["classify", "--runtime", "codex"], CODEX_DIM_IDLE).stdout.strip(), "idle-ready")
        self.assertEqual(self._cli(["classify", "--runtime", "codex"], "").stdout.strip(), "unknown")
        self.assertEqual(self._cli(["classify", "--runtime", "claude"], f"❯ x\n{FOOTER}\n").stdout.strip(), "pending")
        r = self._cli(["classify", "--runtime", "codex", "--json"], "◦ Working (esc to interrupt)\n")
        self.assertIn('"state": "busy"', r.stdout)

    def test_pending_prints_the_prompt_text_or_empty(self):
        self.assertEqual(self._cli(["pending", "--runtime", "codex"], CODEX_DIM_IDLE).stdout, "\n")
        self.assertEqual(self._cli(["pending", "--runtime", "claude"], "❯ half typed\n").stdout, "half typed\n")

    def test_pending_refuses_rather_than_printing_empty_when_no_prompt_is_found(self):
        """A readably-empty composer and an unparseable pane are OPPOSITE answers.

        This case previously asserted stdout == "\\n", i.e. it pinned the collapse as
        intended: a shell caller's `[ -n "$PENDING" ]` then authorized a send into a
        pane nobody could parse. Retargeted, not relaxed.
        """
        empty = self._cli(["pending", "--runtime", "claude"], "❯ \n")
        unknown = self._cli(["pending", "--runtime", "claude"], "no prompt here\n")
        self.assertEqual((empty.returncode, empty.stdout), (0, "\n"))
        self.assertEqual(unknown.returncode, pg.EXIT_UNSAFE)
        self.assertNotEqual(empty.returncode, unknown.returncode,
                            "empty composer and unknown pane must be distinguishable by exit code")
        self.assertIn("unknown", unknown.stderr)

    def test_safe_refuses_every_unsafe_state_and_admits_idle_ready(self):
        self.assertEqual(self._cli(["safe", "--runtime", "codex"], CODEX_DIM_IDLE).returncode, 0)
        for capture in ("", "no prompt here\n", "◦ Working (esc to interrupt)\n"):
            self.assertEqual(self._cli(["safe", "--runtime", "codex"], capture).returncode,
                             pg.EXIT_UNSAFE, f"should refuse: {capture!r}")

    def test_after_prints_everything_below_the_prompt_line(self):
        self.assertEqual(self._cli(["after", "--runtime", "codex"], CODEX_DIM_IDLE).stdout, "\n")
        self.assertEqual(self._cli(["after", "--runtime", "codex"],
                                    "› hello\nLogin successful. Press Enter to continue\n").stdout,
                          "Login successful. Press Enter to continue\n")
        self.assertEqual(self._cli(["after", "--runtime", "codex"], "no prompt line here\n").stdout, "\n")

    def test_unknown_runtime_is_rejected(self):
        self.assertNotEqual(self._cli(["classify", "--runtime", "agy"], "").returncode, 0)


class CliInProcess(unittest.TestCase):
    """main() called directly — the surface Cli pins through a subprocess, but visible to the
    instrumented run. stdin is a StringIO (no reconfigure(), so _read_stdin's fallback runs too)."""

    def _main(self, args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = pg.main(args)
            except SystemExit as e:  # argparse rejections
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def test_classify_prints_the_state(self):
        self.assertEqual(self._main(["classify", "--runtime", "codex"], CODEX_DIM_IDLE), (0, "idle-ready\n", ""))
        self.assertEqual(self._main(["classify", "--runtime", "codex"], ""), (0, "unknown\n", ""))
        self.assertEqual(self._main(["classify", "--runtime", "claude"], f"❯ x\n{FOOTER}\n"), (0, "pending\n", ""))

    def test_leftover_prints_only_an_automation_leftover(self):
        self.assertEqual(self._main(["leftover", "--runtime", "codex"], REJECTED_STARTUP), (0, "/startup\n", ""))
        self.assertEqual(self._main(["leftover", "--runtime", "codex"],
                                    f"\x1b[1m»\x1b[0m half typed\n{CODEX_157_FOOTER}\n"), (1, "", ""))
        self.assertEqual(self._main(["leftover", "--runtime", "claude"], f"❯ /startup\n{FOOTER}\n"), (1, "", ""))

    def test_classify_json_is_the_verdict_dict(self):
        rc, out, err = self._main(["classify", "--runtime", "codex", "--json"], "◦ Working (esc to interrupt)\n")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out), {"state": "busy", "reason": "working", "pending": None})
        rc, out, _ = self._main(["classify", "--runtime", "codex", "--json"], "\x1b[1m›\x1b[0m half typed\n")
        self.assertEqual(json.loads(out), {"state": "pending", "reason": "text at the prompt", "pending": "half typed"})

    def test_pending_prints_the_prompt_text_or_empty(self):
        self.assertEqual(self._main(["pending", "--runtime", "codex"], CODEX_DIM_IDLE), (0, "\n", ""))
        self.assertEqual(self._main(["pending", "--runtime", "claude"], "❯ half typed\n"), (0, "half typed\n", ""))

    def test_pending_refuses_rather_than_printing_empty_when_no_prompt_is_found(self):
        """Second copy of the collapse assertion — the subprocess Cli class held one too,
        so the defect was pinned in two places and either alone would have re-admitted it."""
        rc, out, err = self._main(["pending", "--runtime", "claude"], "no prompt here\n")
        self.assertEqual((rc, out), (pg.EXIT_UNSAFE, ""))
        self.assertIn("unknown", err)

    def test_after_prints_everything_below_the_prompt_line(self):
        self.assertEqual(self._main(["after", "--runtime", "codex"], CODEX_DIM_IDLE), (0, "\n", ""))
        self.assertEqual(self._main(["after", "--runtime", "codex"],
                                     "› hello\nLogin successful. Press Enter to continue\n"),
                          (0, "Login successful. Press Enter to continue\n", ""))
        self.assertEqual(self._main(["after", "--runtime", "codex"], "no prompt line here\n"), (0, "\n", ""))

    def test_unknown_runtime_is_rejected_by_the_parser(self):
        rc, out, err = self._main(["classify", "--runtime", "agy"], "")
        self.assertEqual((rc, out), (2, ""))
        # The offered choices, never the rejected value: what was typed is not printed back (quiet_args).
        rejection = [ln for ln in err.splitlines() if "can't be used" in ln]
        self.assertEqual(len(rejection), 1, err)
        for word in ("--runtime", "claude", "codex"):
            self.assertIn(word, rejection[0])
        self.assertNotIn("agy", err)

    def _deliver_via_main(self, args, returncode, stdout="", stderr=""):
        """main() has no runner seam: deliver's default runner is bound at definition, so stub
        pg.deliver with the REAL deliver given a fake runner. Records the sender argv; touches no tmux."""
        calls = []
        real = pg.deliver

        def run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

        def stubbed(*a, **kw):
            return real(*a, runner=run, **kw)
        with mock.patch.object(pg, "deliver", stubbed), mock.patch.dict(os.environ):
            os.environ.pop("SUTANDO_TMUX_SOCKET", None)
            rc, out, err = self._main(["deliver", *args])
        self.assertEqual(len(calls), 1, "main must reach the one sender exactly once")
        return rc, out, err, calls[0]

    def test_deliver_dry_run_reaches_the_sender_with_the_flag_and_reports_on_stdout(self):
        rc, out, err, argv = self._deliver_via_main(["core", "hello", "--runtime", "codex", "--dry-run"], 0)
        self.assertEqual(argv[:4], [pg.bash_exe(), str(REPO / "scripts" / "tmux-send-line.sh"), "core", "hello"])
        self.assertEqual(argv[argv.index("--runtime") + 1], "codex")
        self.assertIn("--dry-run", argv)
        self.assertNotIn("--socket", argv)
        self.assertEqual((rc, out, err), (0, "sent\n", ""))

    def test_deliver_forwards_socket_and_policy_flags(self):
        rc, out, err, argv = self._deliver_via_main(
            ["core", "hello", "--runtime", "claude", "--socket", "/s.sock", "--refuse-if-pending",
             "--skip-if-queued", "watcher", "--dry-run"], 0, stdout="would send\n")
        self.assertEqual(argv[argv.index("--socket") + 1], "/s.sock")
        self.assertIn("--refuse-if-pending", argv)
        self.assertEqual(argv[argv.index("--skip-if-queued") + 1], "watcher")
        self.assertEqual((rc, out, err), (0, "sent: would send\n", ""))

    def test_deliver_nonzero_exit_is_the_return_code_and_goes_to_stderr(self):
        rc, out, err, _ = self._deliver_via_main(["core", "hello", "--runtime", "codex"], 5,
                                                 stderr="pending: half typed\n")
        self.assertEqual((rc, out), (5, ""))
        self.assertTrue(err.startswith("pending: "), err)
        self.assertIn("half typed", err)



class AStaleLimitBannerYieldsToTheProxyRecord(unittest.TestCase):
    """A weekly-limit row that has scrolled into the transcript reads as a live
    limit for as long as it stays in the tail window, so the hold outlives the
    reset. The provider's own record, written by the credential proxy on every
    request, outranks that screenshot -- and ONLY when it is fresh, says allowed,
    and the banner is the sole abnormality. Everything else still holds."""

    BANNER = "  ⎿  You've hit your weekly limit · resets Sep 27 at 2am (America/Los_Angeles)"
    GHOST = "❯ \x1b[2mcheck the watcher's still running\x1b[0m"
    # The seat measured on 2026-09-24: banner 7 non-blank rows from the bottom, then
    # an idle footer under an empty composer holding a dimmed CLI suggestion.
    PANE = (
        "⏺ Re-armed. Holding.\n"
        "✻ Worked for 10s · done 4:26 AM\n"
        "⏺ Monitor event: \"worker task watcher on its own delivery inbox\"\n"
        f"{BANNER}\n"
        "✻ Crunched for 1s · done 4:56 AM\n"
        "                    0% until auto-compact\n"
        "──────────────────────────── sutando-worker ─\n"
        f"{GHOST}\n"
        "─────────────────────────────────────────────\n"
        f"  {FOOTER} · 1 feedback draft\n"
    )
    MENU = (
        "⏺ Writing the result file.\n"
        f"{BANNER}\n"
        "✻ Churned for 49s · done 4:37 AM\n"
        "▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔\n"
        "   What do you want to do?\n"
        "   ❯ 1. Stop and wait for limit to reset\n"
        "     2. Wait here, then continue automatically at Sep 27 at 2am\n"
        "     3. Switch to usage credits\n"
        "   Enter to confirm · Esc to cancel\n"
    )

    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.ws = Path(self._t.name) / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.record = self.ws / "state" / "quota-state.json"
        self.socket, self.session = "/tmp/gate-test.sock", "sutando-worker-test"
        self._seat(qa.SeatEnv(True, "http://localhost:7846"))
        # The seat's model is known and the record names the same one, so the
        # model check is satisfied unless a test says otherwise.
        (self.ws / "state" / "model-switch.json").write_text(json.dumps({"model": "claude-fable-5-1"}))

    def _seat(self, env):
        """What the seat's process environment reads as, through the one probe."""
        if getattr(self, "_seat_patch", None):
            self._seat_patch.stop()
        self._seat_patch = mock.patch.object(qa, "seat_env_base_url", return_value=env)
        self._seat_patch.start()
        self.addCleanup(self._seat_patch.stop)

    def _write(self, allowed=True, age_s=30):
        from datetime import datetime, timezone
        when = datetime.fromtimestamp(__import__("time").time() - age_s, tz=timezone.utc)
        status = "allowed" if allowed else "rejected"
        self.record.write_text(json.dumps({
            "available": allowed,
            "last_checked": when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "last_request": {"model": "claude-fable-5-1"},
            "headers": {
                "anthropic-ratelimit-unified-status": "allowed",
                "anthropic-ratelimit-unified-5h-status": "allowed",
                "anthropic-ratelimit-unified-7d-status": status,
            },
        }))

    def _verdict(self, pane):
        return pg.classify_pane(pane, pg.CLAUDE, self.ws, self.socket, self.session)

    def test_the_fixture_itself_reads_as_a_quota_only_limit(self):
        # Control: without a record the banner holds, and for exactly the family named.
        v = self._verdict(self.PANE)
        self.assertEqual((v.state, v.reason), ("abnormal", "quota-limit"))
        self.assertFalse(pg.accepts_input(v))

    def test_a_fresh_allowed_record_makes_the_banner_scrollback(self):
        self._write(allowed=True, age_s=30)
        v = self._verdict(self.PANE)
        self.assertEqual(v.state, "idle-ready", v)
        self.assertTrue(pg.accepts_input(v))

    def test_a_stale_record_does_not_vouch(self):
        self._write(allowed=True, age_s=3600)
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_a_record_that_says_rejected_keeps_the_hold(self):
        self._write(allowed=False, age_s=30)
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_a_rejected_window_under_an_allowed_overall_status_keeps_the_hold(self):
        # bassil's regression record at the gate: overall allowed, flag true, 7d rejected.
        # bfd4a51e held on it; the head that adopted the skill's reader released. Never again.
        from datetime import datetime, timezone
        when = datetime.fromtimestamp(__import__("time").time() - 30, tz=timezone.utc)
        self.record.write_text(json.dumps({
            "available": True,
            "last_checked": when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "last_request": {"model": "claude-fable-5-1"},
            "headers": {"anthropic-ratelimit-unified-status": "allowed",
                        "anthropic-ratelimit-unified-5h-status": "allowed",
                        "anthropic-ratelimit-unified-7d-status": "rejected"},
        }))
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_a_record_refreshed_on_another_model_keeps_the_hold(self):
        # A haiku probe on a seat whose own model is limited writes exactly this.
        # (The seat's settings outrank the fixture's model-switch record.)
        from datetime import datetime, timezone
        when = datetime.fromtimestamp(__import__("time").time() - 30, tz=timezone.utc)
        cfg = self.ws / "cfg"; cfg.mkdir()
        (cfg / "settings.json").write_text(json.dumps({"model": "claude-fable-5-1[1m]"}))
        self._seat(qa.SeatEnv(True, "http://localhost:7846", str(cfg)))
        self.record.write_text(json.dumps({
            "available": True,
            "last_checked": when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "last_request": {"model": "claude-haiku-4-5-20251001"},
            "headers": {"anthropic-ratelimit-unified-status": "allowed",
                        "anthropic-ratelimit-unified-7d-status": "allowed"},
        }))
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_an_unreadable_record_keeps_the_hold(self):
        self.record.write_text("{not json")
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_a_workspace_that_does_not_exist_keeps_the_hold(self):
        self._write(allowed=True, age_s=30)
        v = pg.classify_pane(self.PANE, pg.CLAUDE, Path(self._t.name) / "nowhere", self.socket, self.session)
        self.assertEqual(v.reason, "quota-limit")

    def test_the_record_never_vouches_for_an_unrouted_seat(self):
        # Routed seats speak as one account through the proxy; an unrouted seat keeps
        # its own credential, so the record is about somebody else. Both shapes hold.
        self._write(allowed=True, age_s=30)
        for env in (qa.SeatEnv(True, None), qa.SeatEnv(True, "https://api.anthropic.com")):
            self._seat(env)
            self.assertEqual(self._verdict(self.PANE).reason, "quota-limit", env)

    def test_an_unobserved_seat_holds(self):
        self._write(allowed=True, age_s=30)
        self._seat(qa.SeatEnv(False, None))
        self.assertEqual(self._verdict(self.PANE).reason, "quota-limit")

    def test_no_seat_named_means_no_release(self):
        self._write(allowed=True, age_s=30)
        v = pg.classify_pane(self.PANE, pg.CLAUDE, self.ws, self.socket, None)
        self.assertEqual(v.reason, "quota-limit")
        v = pg.classify_pane(self.PANE, pg.CLAUDE, self.ws)
        self.assertEqual(v.reason, "quota-limit")

    def test_the_record_never_overrides_a_second_abnormal_family(self):
        self._write(allowed=True, age_s=30)
        pane = self.PANE.replace("✻ Crunched for 1s · done 4:56 AM\n",
                                 "✻ Crunched for 1s · done 4:56 AM\nSession expired\n")
        v = self._verdict(pane)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("needs-login", v.reason)
        self.assertIn("quota-limit", v.reason)

    def test_the_record_never_overrides_a_retry(self):
        self._write(allowed=True, age_s=30)
        pane = self.PANE.replace("✻ Crunched for 1s · done 4:56 AM\n",
                                 "  ⎿  Connection error. Retrying in 2 seconds…\n")
        v = self._verdict(pane)
        self.assertEqual(v.state, "abnormal")
        self.assertIn("retry:retrying", v.reason)

    def test_the_record_never_overrides_a_live_limit_dialog(self):
        # The menu IS the limit, live and waiting on a key; the gate reads it first.
        self._write(allowed=True, age_s=30)
        v = self._verdict(self.MENU)
        self.assertEqual(v.state, "busy", v)
        self.assertFalse(pg.accepts_input(v))

    def test_a_plain_capture_still_passes_healthy_as_pending(self):
        # The notifier hands `healthy` a colour-stripped capture, where the dimmed
        # suggestion reads as typed text: pending, and pending accepts input.
        self._write(allowed=True, age_s=30)
        plain = pg._SGR.sub("", self.PANE)
        v = self._verdict(plain)
        self.assertEqual(v.state, "pending", v)
        self.assertTrue(pg.accepts_input(v))

    def _healthy(self, stdin, *extra):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pg.main(["healthy", "--runtime", "claude", *extra])
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_healthy_cli_honours_workspace_end_to_end(self):
        seat = ("--workspace", str(self.ws), "--socket", self.socket, "--session", self.session)
        code, out, err = self._healthy(self.PANE, *seat)
        self.assertEqual(code, pg.EXIT_UNSAFE, (out, err))
        self.assertIn("quota-limit", err)
        self._write(allowed=True, age_s=30)
        code, out, err = self._healthy(self.PANE, *seat)
        self.assertEqual((code, out), (0, "idle-ready"), err)
        # Without the seat named, the same record releases nothing.
        code, out, err = self._healthy(self.PANE, "--workspace", str(self.ws))
        self.assertEqual(code, pg.EXIT_UNSAFE, (out, err))

    def test_healthy_cli_without_workspace_resolves_the_configured_one(self):
        # No --workspace: the configured workspace is consulted, and its record
        # (whatever it holds) must never turn a live dialog into a pass.
        seat = ("--socket", self.socket, "--session", self.session)
        with mock.patch.object(pg, "resolve_workspace", return_value=self.ws):
            self._write(allowed=True, age_s=30)
            self.assertEqual(self._healthy(self.PANE, *seat)[:2], (0, "idle-ready"))
            self.assertEqual(self._healthy(self.MENU, *seat)[0], pg.EXIT_UNSAFE)

    def test_probe_is_off_unless_the_caller_asks(self):
        # The probe spends a request; only a caller that says --probe may cause one.
        with mock.patch.object(pg, "provider_allows_now", return_value=False) as allows:
            self._verdict(self.PANE)
            self._healthy(self.PANE, "--workspace", str(self.ws), "--socket", self.socket, "--session", self.session)
            self._healthy(self.PANE, "--workspace", str(self.ws), "--socket", self.socket, "--session", self.session, "--probe")
        probes = [c.kwargs.get("probe") for c in allows.call_args_list]
        self.assertEqual(probes, [False, False, True])
        self.assertEqual(allows.call_args_list[-1].args[1:3], (self.socket, self.session))

    def test_a_resolver_that_raises_keeps_the_hold(self):
        with mock.patch.object(pg, "resolve_workspace", side_effect=RuntimeError("no config")):
            v = pg.classify_pane(self.PANE, pg.CLAUDE, None, self.socket, self.session)
        self.assertEqual(v.reason, "quota-limit")


class AUsageLimitBannerTheSeatHasOutrun(unittest.TestCase):
    """The CLI's "Usage limit reached · … / Continuing automatically at …" banner is its own
    gate kind, and a turn that finishes after it was first seen makes it stale."""

    PANE = ("✻ Churned for 27s · done 1:55 PM\n"
            "──────── seat-1 ─\n❯ \n────────\n"
            "  ⚠ Usage limit reached · limit resets Oct 13 at 11pm\n"
            "    Continuing automatically at Oct 13 at 11pm · esc to cancel\n"
            "  ⏵⏵ bypass permissions on · 1 monitor · ← for agents\n")
    LATER = PANE.replace("done 1:55 PM\n", "done 1:55 PM\n✻ Brewed for 22s · done 1:58 PM\n")

    def test_the_banner_is_a_named_gate_not_unlisted(self):
        v = pg.classify_pane(self.PANE, pg.CLAUDE, "/nonexistent-ws")
        self.assertEqual((v.state, v.reason), ("busy", "usage-limit"))

    def test_a_banner_only_pane_reads_as_main_did(self):
        # Not a cli_wedge banner: an idle pane under it is not held for the notifier.
        pane = ("──────── seat-1 ─\n❯ \n────────\n"
                "  ⚠ Usage limit reached · limit resets Oct 13 at 11pm\n"
                "  ⏵⏵ bypass permissions on · 1 monitor · ← for agents\n")
        v = pg.classify_pane(pane, pg.CLAUDE, "/nonexistent-ws")
        self.assertEqual(v.state, "idle-ready")
        self.assertFalse(pg.blocks_dispatch(v, pg.CLAUDE))
        self.assertIsNone(pg.frame_abnormal(pane))

    def test_the_full_banner_still_refuses_input(self):
        v = pg.classify_pane(self.PANE, pg.CLAUDE, "/nonexistent-ws")
        self.assertFalse(pg.accepts_input(v))

    def test_a_turn_finished_after_first_sight_makes_it_stale(self):
        abn = pg.limit_banner(self.LATER)
        self.assertEqual(abn.kind, "provider-limit")
        base = pg.limit_baseline(self.PANE)
        self.assertTrue(pg.limit_is_stale(abn, "/nonexistent-ws", None, None,
                                          capture=self.LATER, baseline=base))
        self.assertFalse(pg.limit_is_stale(abn, "/nonexistent-ws", None, None,
                                           capture=self.PANE, baseline=base))
        self.assertFalse(pg.limit_is_stale(abn, "/nonexistent-ws", None, None))

class SharedLimitStepUnknownQueueHolds(unittest.TestCase):
    """limit_step: only a queue read as empty (False) outruns a banner; unknown holds."""

    PANE = ("\u276f task-1\n\u23bf You've hit your usage limit \u00b7 resets 3pm\n"
            "\u273b Cooked for 1s\n\n\u2500\u2500\u2500\u2500\n\u276f \n\u2500\u2500\u2500\u2500\n"
            "  Usage limit reached \u00b7 resets 3pm\n")

    def step(self, owes):
        return pg.limit_step(self.PANE, None, "/nonexistent-ws", owes_work=owes)[0]

    def test_empty_queue_outruns_but_unknown_and_owed_hold(self):
        self.assertTrue(self.step(False))
        self.assertFalse(self.step(None))
        self.assertFalse(self.step(True))


class SpinnerAboveComposerOutrunsTheBanner(unittest.TestCase):
    """A turn in flight above the composer outruns the limit banner pinned under it; the
    same banner under a finished turn, with work owed, still stands."""

    RULE = "\u2500" * 40 + "\n"
    BANNER = ("  \u26a0 Usage limit reached \u00b7 continuing automatically at 1am \u00b7 esc to cancel\n"
              "  \u26a0 /usage-credits to continue now\n")
    TAIL = ("  \u2714 Update installed \u00b7 Restart to update\n" + RULE + "\u276f \n" + RULE
            + BANNER + "  " + FOOTER)
    MID_TURN = ("\u25cf Writing the result file now.\n"
                "\u2733 Choreographing\u2026 (running Stop hooks\u2026 2/3 \u00b7 2m 37s)\n" + TAIL)
    STANDING = "\u25cf Logged. Standing by.\n\u273b Worked for 3m \u00b7 done 3:16 PM\n" + TAIL

    def outrun(self, pane):
        baseline = pg.limit_step(pane, None, "/nonexistent-ws", owes_work=True)[1]
        return pg.limit_step(pane, baseline, "/nonexistent-ws", owes_work=True)[0]

    def test_a_turn_in_flight_outruns_the_banner_for_every_caller(self):
        self.assertTrue(pg.turn_in_flight(self.MID_TURN))
        outrun = self.outrun(self.MID_TURN)
        self.assertTrue(outrun)
        self.assertFalse(pg.limit_standing(self.MID_TURN, "claude", outrun))
        self.assertNotIn("usage", pg.strip_limit_banners(self.MID_TURN).lower())
        v = pg.classify_pane(self.MID_TURN, pg.CLAUDE, "/nonexistent-ws")
        self.assertEqual((v.state, v.reason), ("busy", "working"))
        self.assertFalse(pg.is_usage_limit(v.reason, self.MID_TURN))

    def test_control_a_banner_under_a_finished_turn_still_stands(self):
        self.assertFalse(pg.turn_in_flight(self.STANDING))
        outrun = self.outrun(self.STANDING)
        self.assertFalse(outrun)
        self.assertTrue(pg.limit_standing(self.STANDING, "claude", outrun))
        v = pg.classify_pane(self.STANDING, pg.CLAUDE, "/nonexistent-ws")
        self.assertEqual((v.state, v.reason), ("busy", "usage-limit"))

    def test_a_spinner_in_scrollback_under_a_later_finished_turn_is_not_in_flight(self):
        pane = self.MID_TURN.replace("2m 37s)\n", "2m 37s)\n\u273b Worked for 3m \u00b7 done 3:16 PM\n")
        self.assertFalse(pg.turn_in_flight(pane))
        self.assertFalse(self.outrun(pane))

    def test_a_delivery_seconds_old_is_not_yet_outrun(self):
        pane = self.MID_TURN.replace("running Stop hooks\u2026 2/3 \u00b7 2m 37s", "2s \u00b7 esc to interrupt")
        self.assertFalse(pg.turn_in_flight(pane))
        self.assertFalse(self.outrun(pane))
        self.assertTrue(pg.turn_in_flight(pane.replace("(2s", "(12s")))

    def spinner(self, paren):
        return self.MID_TURN.replace("(running Stop hooks\u2026 2/3 \u00b7 2m 37s)", paren)

    def test_the_threshold_is_inclusive(self):
        at = pg.FLIGHT_MIN_S
        self.assertTrue(pg.turn_in_flight(self.spinner(f"({at}s \u00b7 esc to interrupt)")))
        self.assertFalse(pg.turn_in_flight(self.spinner(f"({at - 1}s \u00b7 esc to interrupt)")))

    def test_only_the_spinners_own_clock_counts(self):
        for paren, secs in (("(8s \u00b7 \u2193 42 tokens \u00b7 thought for 4s)", 8),
                            ("(5s \u00b7 thought for 6s)", 5),
                            ("(running Stop hooks\u2026 2/3 \u00b7 2m 37s)", 157),
                            ("(1h 2m \u00b7 \u2193 1.2k tokens)", 3720),
                            ("(thought for 40s)", None)):
            with self.subTest(paren=paren):
                self.assertEqual(pg.spinner_elapsed(f"\u2733 Pondering\u2026 {paren}"), secs)
        self.assertFalse(pg.turn_in_flight(self.spinner("(8s \u00b7 \u2193 42 tokens \u00b7 thought for 4s)")))

    def test_control_a_turn_waiting_on_a_limit_or_retry_mid_turn_still_stands(self):
        waits = (
            ("spinner names the limit", self.spinner(
                "(Usage limit reached \u00b7 continuing automatically at 1am \u00b7 esc to cancel \u00b7 2m 37s)")),
            ("spinner names a retry", self.spinner("(retrying in 30s \u00b7 attempt 3/10 \u00b7 2m 37s)")),
            ("spinner names a rate limit", self.spinner("(rate limited \u00b7 2m 37s \u00b7 esc to interrupt)")),
            ("wait row under the spinner", self.MID_TURN.replace(
                "  \u2714 Update installed",
                "  \u23bf  Continuing automatically at 1am \u00b7 esc to cancel\n  \u2714 Update installed")),
            ("retry row under the spinner", self.MID_TURN.replace(
                "  \u2714 Update installed",
                "  \u23bf  API Error (529 Overloaded) \u00b7 Retrying in 8 seconds\u2026 (attempt 2/10)\n"
                "  \u2714 Update installed")),
        )
        for name, pane in waits:
            with self.subTest(wait=name):
                self.assertFalse(pg.turn_in_flight(pane))
                outrun = self.outrun(pane)
                self.assertFalse(outrun)
                self.assertTrue(pg.limit_standing(pane, "claude", outrun))
                v = pg.classify_pane(pane, pg.CLAUDE, "/nonexistent-ws")
                self.assertNotEqual((v.state, v.reason), ("busy", "working"))

    def test_a_spinner_below_the_composer_is_not_a_turn_in_flight(self):
        row = "\u2733 Choreographing\u2026 (30s \u00b7 esc to interrupt)\n"
        self.assertTrue(pg.turn_in_flight(self.STANDING.replace("\u273b Worked for 3m \u00b7 done 3:16 PM\n", row)))
        pane = self.STANDING.replace(self.BANNER, self.BANNER + row)
        self.assertFalse(pg.turn_in_flight(pane))
        self.assertFalse(self.outrun(pane))


class ALoginAfterTheLimitReleasesThePane(unittest.TestCase):
    """#6322: after /login to a seat with headroom the refusal above it is the old account's,
    so the pane takes input again; the same refusal with no login after it still holds."""

    RULE = "\u2500" * 40 + "\n"
    REFUSED = ("\u276f Process task-123\n"
               "  \u23bf  You've hit your weekly limit \u00b7 resets Nov 12, 5pm (America/Los_Angeles)\n"
               "\u273b Worked for 0s\n\n")
    LOGIN = "\u276f /login\n  \u23bf  Login successful\n\n"
    IDLE = RULE + "\u276f \n" + RULE + "  " + FOOTER + "\n"

    def classify(self, pane):
        return pg.classify_pane(pane, pg.CLAUDE, "/nonexistent-ws", None, "sutando-core")

    def test_a_login_after_the_refusal_accepts_input(self):
        v = self.classify(self.REFUSED + self.LOGIN + self.IDLE)
        self.assertEqual(v.state, "idle-ready")
        self.assertTrue(pg.accepts_input(v))

    def test_the_notifiers_healthy_check_passes(self):
        pane = self.REFUSED + self.LOGIN + self.IDLE
        with mock.patch.object(sys, "stdin", io.StringIO(pane)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pg.main(["healthy", "--runtime", "claude", "--workspace", "/nonexistent-ws",
                                      "--session", "sutando-core"]), 0)

    def test_control_no_login_still_holds(self):
        v = self.classify(self.REFUSED + self.IDLE)
        self.assertEqual((v.state, v.reason), ("abnormal", "quota-limit"))

    def test_the_words_in_a_quoted_prompt_do_not_release_the_limit(self):
        quoted = "\u276f the worker said:\n  Login successful\n  is that enough?\n"
        self.assertFalse(pg.signed_in_after_limit(self.REFUSED + quoted + self.IDLE))
        v = self.classify(self.REFUSED + quoted + self.IDLE)
        self.assertEqual((v.state, v.reason), ("abnormal", "quota-limit"))

    def test_control_a_refusal_after_the_login_still_holds(self):
        v = self.classify(self.LOGIN + self.REFUSED + self.IDLE)
        self.assertEqual((v.state, v.reason), ("abnormal", "quota-limit"))


class LimitHolds(unittest.TestCase):
    """The recovery sender's under-lock predicate: a limit alone, nothing running or asking."""

    GATE = ("──────── seat-1 ─\n❯ \n────────\n"
            "  ⚠ Usage limit reached · limit resets Oct 13 at 11pm\n"
            "    Continuing automatically at Oct 13 at 11pm · esc to cancel\n")

    def holds(self, capture):
        return pg.limit_holds(capture, pg.CLAUDE)

    def test_a_limit_alone_holds(self):
        self.assertTrue(self.holds("  ⎿  You've hit your weekly limit · resets 2pm (UTC)\n❯ \n"))
        self.assertTrue(self.holds(self.GATE))

    def test_anything_else_refuses(self):
        for capture in ("", "   \n", "❯ \n",
                        "You've hit your weekly limit\n✳ Moonwalking… (3s · esc to interrupt)\n❯ \n",
                        "  ⎿  You've hit your weekly limit\n❯ draft\n",
                        "  ⎿  You've hit your weekly limit\n",
                        "❯ \n Do you want to make this edit?\n Enter to confirm · Esc to cancel\n",
                        "──────── seat-1 ─\n❯ \n────────\n  ⚠ Usage limit reached · limit resets Oct 13 at 11pm\n"):
            with self.subTest(capture=capture):
                self.assertFalse(self.holds(capture))

    REFUSED = "  ⎿  You've hit your weekly limit · resets 2pm (UTC)\n"

    def test_a_turn_seconds_old_refuses_without_the_busy_marker(self):
        # A recovery line's own turn shows a spinner before any refusal: a second send doubles it.
        self.assertFalse(self.holds(self.REFUSED + "✳ Moonwalking… (3s · ↓ 12 tokens)\n❯ \n"))

    def test_control_a_spinner_waiting_on_a_retry_still_holds(self):
        self.assertTrue(self.holds(self.REFUSED + "✳ Moonwalking… (retrying in 30s · attempt 3/10 · 2m 37s)\n❯ \n"))

    def test_cli_exit_codes(self):
        for capture, code in ((self.GATE, 0), ("❯ \n", pg.EXIT_UNSAFE)):
            with mock.patch.object(sys, "stdin", io.StringIO(capture)), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(pg.main(["limit-holds", "--runtime", "claude"]), code)


class WeeklyLimit(unittest.TestCase):
    """The weekly limit's screen and its /rate-limit-options menu are a usage limit, not a plain
    selection, so the core's quota card is posted for it."""

    MENU = ("  ⎿  You've used your weekly limit · resets Nov 28 at 1pm (UTC)\n"
            "❯ /rate-limit-options\n"
            "What do you want to do?\n"
            "❯ 1. Stop and wait for the weekly limit to reset\n"
            "  2. Add funds to continue with usage credits\n"
            "Enter to confirm · Esc to cancel\n")

    def test_the_weekly_menu_and_its_title_are_a_usage_limit(self):
        self.assertTrue(pg.is_usage_limit("selection", self.MENU))
        self.assertTrue(pg.limit_line("Weekly limit · resets Nov 28 at 1pm"))
        self.assertTrue(pg.limit_line("You've reached your weekly limit."))
        self.assertTrue(pg.is_usage_limit("turn-rejected", "⎿  You've used your weekly limit · resets Nov 28"))

    def test_the_vms_own_weekly_screen_is_a_usage_limit(self):
        vm = ("  ⎿  You've hit your weekly limit · resets Nov 28 at 1pm (UTC)\n❯ /rate-limit-options\n"
              "What do you want to do?\n❯ 1. Stop and wait for limit to reset\n"
              "  2. Wait here, then continue automatically at Nov 28 at 1pm\n  3. Switch to usage credits\n"
              "Enter to confirm · Esc to cancel\n")
        self.assertTrue(pg.is_usage_limit("selection", vm))

    def test_an_ordinary_menu_or_reply_is_not(self):
        menu = "Pick one\n❯ 1. Keep the weekly report\n  2. Drop it\nEnter to confirm · Esc to cancel\n"
        self.assertFalse(pg.is_usage_limit("selection", menu))
        self.assertFalse(pg.limit_line("The weekly report resets the counters."))

    def test_an_option_naming_a_limit_and_a_reset_is_not(self):
        option = "your weekly limit for uploads resets on Monday"
        menu = f"Pick one\n❯ 1. Upload now\n  2. {option}\nEnter to confirm · Esc to cancel\n"
        self.assertFalse(pg.limit_line(option))
        self.assertFalse(pg.is_usage_limit("selection", menu))
        kind = next((k for k, rx in pg.CLAUDE_GATE_SIGNATURES if rx.search(menu)), None)
        self.assertEqual(kind, "selection")
        self.assertTrue(pg.limit_line("  ⎿  Weekly limit · resets Nov 28 at 1pm"))

    def test_an_ordinary_dialog_that_names_a_limit_is_not_the_limit(self):
        question = ("Pick one\nDo you want to retry the upload now that the team reached your usage limit.\n"
                    "❯ 1. Retry\n  2. Cancel\nEnter to confirm · Esc to cancel\n")
        option = ("Pick one\nThe export is paused.\n❯ 1. Wait for the limit to reset\n  2. Cancel the export\n"
                  "Enter to confirm · Esc to cancel\n")
        for dialog in (question, option):
            with self.subTest(dialog=dialog):
                self.assertFalse(pg.is_usage_limit("selection", dialog))
                self.assertFalse(pg.is_usage_limit("unknown", dialog))
                self.assertFalse(any(pg.limit_line(ln) for ln in dialog.splitlines()))
        self.assertTrue(pg.is_usage_limit("selection", self.MENU), "the CLI's own menu still is")

    def test_a_line_that_used_a_limit_on_something_else_is_no_refusal(self):
        line = "  ⎿  You've used your weekly limit for uploads; it resets on Monday"
        self.assertFalse(pg.limit_line(line))
        self.assertFalse(pg.is_usage_limit("turn-rejected", line))
        self.assertTrue(pg.is_usage_limit("turn-rejected", "  ⎿  You've used your weekly limit\n❯ "))



class HourWindowLimitWording(unittest.TestCase):
    """The limit grammar reads "N-hour limit" as it reads "session limit", and nothing more."""

    def test_the_hour_window_reads_as_a_limit_everywhere_a_window_does(self):
        for line in ("You've hit your 5-hour limit · resets 8:50pm (Australia/Sydney)",
                     "  ⎿  You've hit your 5-hour limit", "You've used your 24-hour limit · resets 9am"):
            with self.subTest(line=line):
                self.assertTrue(pg.refusal_line(line))
                self.assertTrue(pg.limit_line(line))
        self.assertTrue(pg.LIMIT_WAIT.search("  ⚠ 5-hour limit reached · resets 8:50pm"))
        self.assertTrue(pg.LIMIT_WAIT.search("5-hour limit · resets 8:50pm"))
        self.assertTrue(pg.is_usage_limit("turn-rejected", "You've hit your 5-hour limit · resets 8:50pm"))

    def test_hours_that_name_no_limit_are_not_one(self):
        for line in ("Booked a 5-hour slot; the limit is fine.", "hit your 5-hour target",
                     "You've hit your hour limit"):
            with self.subTest(line=line):
                self.assertFalse(pg.refusal_line(line))
                self.assertFalse(pg.limit_line(line))


class MayKey(unittest.TestCase):
    """The one question a sender asks of one screen right before every key: each answer, and which comes first."""

    RULE = "─" * 60 + "\n"
    STOPPED = ("● done.\n✻ Worked for 27s · done 6:54 PM\n  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n")
    LIMIT = "❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
    MODE = "  ⏵⏵ bypass permissions on\n"

    def screen(self, box="", above=None, below=None):
        """(the screen, the row of its input box)."""
        above = self.STOPPED if above is None else above
        return above + self.RULE + f"❯ {box}\n" + self.RULE + (self.MODE if below is None else below), above.count("\n") + 1

    def ask(self, holds="", at=None, limit=True, stop=True, below="known", **screen):
        text, row = self.screen(**screen)
        state, why, got, held = pg.may_key(text, pg.CLAUDE, holds, 60, limit, stop, below, (2, row) if at is None else at)
        self.assertEqual(bool(why), state != pg.MAY, "a no always says why")
        return state, held

    def test_yes_for_the_empty_box_and_for_exactly_the_line(self):
        self.assertEqual(self.ask(), ("may", ""))
        self.assertEqual(self.ask("continue", box="continue"), ("may", "continue"))
        self.assertEqual(self.ask(above=self.LIMIT, stop=False), ("may", ""))
        self.assertEqual(self.ask("continue", box="continue", above=self.LIMIT, stop=False), ("may", "continue"))

    def test_the_box_must_hold_exactly_that(self):
        for holds, box, want in (("", "and stop", "other"), ("continue", "", "empty"), ("continue", "co", "part"), ("continue", "continue with the", "more"),
                                 ("continue", "and stopcontinue", "other"), ("continue", "Continue", "other")):
            self.assertEqual(self.ask(holds, box=box), (want, box))
        self.assertEqual(pg.may_key("no box at all\n", pg.CLAUDE)[0], "unread")

    def test_the_session_must_still_wait_and_only_where_that_is_asked(self):
        works = "● Working.\n✳ Thinking… (2s · esc to interrupt)\n"
        for holds in ("", "continue"):
            self.assertEqual(self.ask(holds, box=holds, above=works), ("ended", holds))
            self.assertEqual(self.ask(holds, box=holds, stop=False), ("ended", holds), "stopped by a sign-in is no limit unless it is said to do")
            self.assertEqual(self.ask(holds, box=holds, above="● done.\n", limit=False), ("may", holds))

    def test_below_it_only_what_is_asked_for(self):
        row, dialog = self.MODE + "  Password for keychain:\n", self.MODE + "  Pick one\n  1. Opus\n  Enter to confirm\n"
        for text, known, no_dialog in ((row, "below", "may"), (dialog, "below", "below")):
            screen, at = self.screen(box="continue", below=text)
            for below, want in (("known", known), ("dialog", no_dialog)):
                self.assertEqual(pg.may_key(screen, pg.CLAUDE, "continue", 60, False, False, below, (10, at))[0], want, (text, below))

    def test_the_cursor_must_be_in_the_box(self):
        self.assertEqual(self.ask("continue", box="continue", at=(10, 0)), ("away", "continue"))
        text, _ = self.screen()
        self.assertEqual(pg.may_key(text, pg.CLAUDE, cursor=None)[0], "may", "not asked for")

    def test_the_same_question_is_asked_again_of_a_newer_screen(self):
        foot, hint = "\n\n  gpt-5 · ~/x\n", "  ← for agents · ? for shortcuts\n"
        empty = "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m" + foot + hint
        with mock.patch.object(pg, "_read_stdin", return_value=empty), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pg.main(["below-mark", "--runtime", "codex"]), 0)
        was = out.getvalue().strip()
        self.assertRegex(was, r"^[0-9a-f]{16}$")
        flags = ["may-key", "--runtime", "codex", "--holds=/clear it", "--below", "dialog", "--below-was", was]
        typed = "› /clear it" + foot
        with mock.patch.object(pg, "_read_stdin", return_value="%1 42 11 0 0\n" + typed), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pg.main(flags), 0)
        bare = pg.below_mark(CODEX_DIM_IDLE, pg.CODEX)
        self.assertEqual(pg.may_key(CODEX_DIM_IDLE, pg.CODEX, below="dialog", cursor=(2, 0), below_was=bare)[0], "may", "no footer at all")
        self.assertEqual(pg.may_key(CODEX_DIM_IDLE, pg.CODEX, below="dialog", cursor=(2, 0))[0], "below")
        token = out.getvalue().split()[2]
        self.assertTrue(pg.asked_again(token, typed, (11, 0)))
        for name, newer, cursor in (("another text", "› /clear" + foot, (8, 0)), ("emptied", empty, (2, 0)),
                                    ("a person's second row", "› /clear it\n  and more" + foot, (11, 0)),
                                    ("a notice that waits", typed + "  Login successful. Press Enter to continue…\n", (11, 0)),
                                    ("the cursor elsewhere", typed, (11, 2)), ("a list", "  Select\n› 1. Yes\n  2. No\n", (3, 1))):
            self.assertFalse(pg.asked_again(token, newer, cursor), name)

    def test_the_command_reads_the_cursor_off_its_first_line(self):
        text, row = self.screen(box="continue")
        flags = ["may-key", "--runtime", "claude", "--width", "60", "--holds", "continue", "--limit", "--or-sign-in-stop"]
        for first, code, said in ((f"%1 42 10 {row} 0", 0, "may 8 ?"), ("%1 42 10 999 0", pg.EXIT_UNSAFE, "away 8 ? the cursor is not in the input box"),
                                  ("%1 42 10 0 0", pg.EXIT_UNSAFE, "away 8 ? the cursor is not in the input box"),
                                  ("%1 42 x y 0", pg.EXIT_UNSAFE, "unread 0 ? the pane did not answer"), ("%1", pg.EXIT_UNSAFE, "unread 0 ? the pane did not answer")):
            with mock.patch.object(pg, "_read_stdin", return_value=first + "\n" + text), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pg.main(flags), code)
            word, held, _asked, *why = out.getvalue().split(" ", 3)
            self.assertEqual(" ".join([word, held, "?", *why]).strip(), said)


class CodexBelow(unittest.TestCase):
    """Rows as Codex 0.167's footer.rs draws them, with the box empty and with a line in it."""

    def test_a_key_hint_that_changes_with_the_typing_is_no_change(self):
        for empty, typed in (("← for agents · ? for shortcuts", ""), ("← for agents · ? for shortcuts", "tab to queue message"),
                             ("? for shortcuts    ⚠ 2 warnings · f2 to view", "tab to queue    ⚠ 2 warnings · f2 to view"),
                             ("? for shortcuts · Plan mode (⇧tab to cycle)", "Plan mode (⇧tab to cycle)"),
                             ("gpt-5 · ~/x · ← for agents", "gpt-5 · ~/x"), ("← for agents", "⌃q to queue message"),
                             ("? for shortcuts", "ctrl + q to queue message")):
            self.assertEqual(pg.codex_below("\n" + empty), pg.codex_below("\n" + typed), (empty, typed))

    def test_a_row_full_of_plus_signs_takes_no_time(self):
        for row in ("a+" * 2000, "+" * 4000, "a + " * 2000 + "b", ("a+" * 50 + "b   ") * 40):
            began = time.process_time()
            self.assertEqual(pg.codex_below(row), row.rstrip())
            self.assertLess(time.process_time() - began, 1, row[:8])

    def test_every_other_row_still_counts(self):
        for row in ("Press Enter to continue", "1. Ask for shortcuts again", "⚠ 1 warning", "press ? for shortcuts and more"):
            self.assertEqual(pg.codex_below("gpt-5\n" + row), "gpt-5\n" + row)

    def test_the_command_leaves_claudes_rows_alone(self):
        for runtime, said in (("codex", "\n"), ("claude", "? for shortcuts\n")):
            glyph = pg.ADAPTERS[runtime].glyph
            with mock.patch.object(pg, "_read_stdin", return_value=glyph + " x\n  ? for shortcuts\n"), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pg.main(["after", "--runtime", runtime]), 0)
            self.assertEqual(out.getvalue(), said)


class DialogBelow(unittest.TestCase):
    """What stands under the input box: its own chrome may change as it likes, a dialog may not be there."""

    BOX = "─" * 60 + "\n❯ continue\n" + "─" * 60 + "\n"
    CHROME = ("  Opus 5.6 · 5h 18%% · 7d 38%%\n  ⏵⏵ bypass permissions on · %d background tasks · ↓ to manage\n\n"
              "  ⏺ main\n  ◯ general-purpose  waiting on %d shells · Rebase 2. a branch   4m %ds · ↓ %d.5k tokens\n  ↓ %d more\n")

    def test_the_chrome_whatever_its_numbers_is_no_dialog(self):
        for n in (1, 2, 30, 59):
            for chrome in (self.CHROME % (n, n, n, n, n), "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n",
                           "  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n  ⏵⏵ bypass permissions on\n"):
                self.assertIsNone(pg.dialog_below(self.BOX + chrome, pg.CLAUDE, 100), chrome)

    def test_a_dialog_below_it_is_one_with_or_without_a_key_hint(self):
        for dialog in (" Pick one\n   1. Opus\n   2. Haiku\n Enter to confirm · Esc to cancel\n", "  ╭ Select a model ╮\n  › 1. Opus\n",
                       "  Delete it? (y/n)\n", "  │ Really? │\n",
                       "  What do you want to do?\n  ❯ 1. Stop and wait for limit to reset\n  2. Add funds\n  Enter to confirm · Esc to cancel\n"):
            for chrome in ("", self.CHROME % (1, 1, 1, 1, 1)):
                why = pg.dialog_below(self.BOX + chrome + dialog, pg.CLAUDE, 100)
                self.assertIsNotNone(why, dialog)
                if "❯" not in dialog:       # its marked row is read as the prompt: no frame below that one
                    self.assertIn("a dialog stands below it", why)

    def test_only_rows_claude_code_is_known_to_draw_there_let_a_key_through(self):
        bypass = "  ⏵⏵ bypass permissions on"
        known = [self.CHROME % (1, 1, 1, 1, 1), "", bypass + " · 1 shell, 1 monitor · esc to interrupt · ↓ to man…\n",
                 bypass + " (shift+tab to cycle) · esc to interrupt · ← for ag…\n", bypass + " · 3 shells, 2 moni…\n",
                 bypass + " · 3 shells, 2 monitors · 1 feedback draft\n  ⧉  a-page\n", "  ⏵⏵ auto mode on · esc to interrupt · ← 2 agents\n",
                 "  ⏵⏵ accept edits on (shift+tab to cycle)\n",
                 # the hint after the tasks changes by itself, and a window cuts the row anywhere
                 bypass + " · 27 background tasks · /tasks to s…\n", bypass + " · 57 background tasks · /tasks to see them   ✔ Update installed\n",
                 bypass + " (shift+tab to…\n", bypass + " …\n", "  ⏵⏵ bypass permis…\n", "  ? for shortcuts · ← for agents\n",
                 "  ✔ Update installed · Restart to update\n" + bypass + "\n",
                 # right after a change of the account
                 *(f"  {status}\n{bypass} · 57 background tasks · ↓ to manage\n" for status in (
                     "Opus 5.6 · 5h 41% · 7d 42% · me@example.com · Example · next request uses me@example.org · Example", "Sonnet 5.6 · next request us…",
                     "Opus 5.6 · previous account · restart to switch", "Opus 5.6 · 5h 4…", "Opus 5.6…", "Opus …", "previous account · next request uses me@example.com",
                     "me@example.com · Example · restart to switch", "5h 41% · 7d 42% · me@example.com")),
                 bypass + "\n\n  ⏺ main\n  ◯ general-purpose  Polling CI checks on PR #1 1m 2s · ↓ 2k tokens\n  ◯ general-purpose  waiting on 2 shells\n  ◯ general-p…\n  ↑ 3 more · ↓ 12 more\n",
                 bypass + "\n\n  ↑ 3 more\n  ◯ general-purpose  waiting on 2 shells\n  ↓ 2 more\n", "  Other 9 · 5h 12.5% · 7d 3%\n" + bypass + "\n",
                 "  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n" + bypass + "\n",
                 "  ⚠ Usage limit reached · Continuing shortly · esc to cancel\n" + bypass + "\n",
                 *(p.read_text().replace("\\x1b", "\x1b") for p in sorted((REPO / "tests/fixtures/claude-below-box").glob("*.txt")))]
        for below in known:
            self.assertIsNone(pg.unknown_below(self.BOX + below, pg.CLAUDE, 100), below)
        for row in ("Delete it? (yes/no)", "◉ Opus", "Opus", "Opus Sonnet Haiku", "Sonnet · Opus · Haiku", "Really? · 7d 3%", "◯ general-purpose  a helper with no list above it",
                    "⏵⏵ Yes", "⏵⏵ Pick on…", "Yes, and bypass permissions on",
                    "⚠ Usage limit reached · Continuing automatically at 8pm · stop it?", "› main"):
            for below in (f"  {row}\n", f"{bypass}\n  {row}\n", f"  {row}\n{bypass}\n"):
                why = pg.unknown_below(self.BOX + below, pg.CLAUDE, 100)
                self.assertTrue(why and (row.split(" · ")[0][:40] in why or "status line" in why or "a dialog" in why or "frame" in why), (row, why))
        self.assertIn("'Sonnet 5.6'", pg.unknown_below(self.BOX + f"  Opus 5.6\n  Sonnet 5.6\n{bypass}\n", pg.CLAUDE, 100), "one status line, not a list of models")
        for head in ("↑ 3 more", "⏺ main", "⏺ main menu"):
            for below in (f"  {head}\n  ◯ Delete all\n  ◯ Keep them\n", f"{bypass}\n\n  {head}\n  ◯ Delete all\n  ◯ Keep them\n", f"  {head}\n  ◯ Delete\n{bypass}\n"):
                self.assertIn("'◯ Delete", pg.unknown_below(self.BOX + below, pg.CLAUDE, 100), "choices, not helpers: no two spaces before a description")

    def test_the_limit_row_wrapped_by_a_narrow_window_is_known_as_a_whole(self):
        pane = (REPO / "tests/fixtures/pane-claude-titled-box-at-limit.txt").read_text()
        self.assertIsNone(pg.unknown_below(pane, pg.CLAUDE, 80))
        end = "  /usage-credits to keep using Claude Code\n"
        bypass = "  ⏵⏵ bypass permissions on\n"
        for below in (end, bypass + end, "  ⚠ Usage limit reached · resets 2pm ·\n  Delete it all\n", "  ⚠ Usage limit reached · resets 2pm ·\n" + end.rstrip() + " now? \n"):
            self.assertIsNotNone(pg.unknown_below(self.BOX + below, pg.CLAUDE, 100), below)

    def test_the_task_watch_mods_own_waiting_row_does_not_hold_up_its_line(self):
        source = (REPO / "src/agent/claude/task-watch-mod/hooks/register.ts").read_text()
        for tail in ("waiting — type anything to resume", "waiting — type once more to resume"):
            self.assertIn(tail, source)
        for row in ("1 task waiting — type anything to resume", "12 tasks waiting — type anything to resume", "3 waiting — type once more to resume"):
            below = f"  ⚠ task-watch: {row}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
            self.assertIsNone(pg.unknown_below(self.BOX + below, pg.CLAUDE, 100), row)
        for row in ("⚠ task-watch: 1 task waiting — type anything to resume · Delete it?", "⚠ other-mod: 1 task waiting — type anything to resume"):
            self.assertIsNotNone(pg.unknown_below(self.BOX + f"  {row}\n", pg.CLAUDE, 100), row)

    # Notes and hints Claude Code 2.1.353 has in its own text for the rows below its box.
    NOTES = (REPO / "tests/fixtures/claude-below-box-notes.txt").read_text().splitlines()

    def test_the_mode_and_status_rows_are_known_with_any_note_on_them_but_a_question(self):
        for row in ("⏵⏵ bypass permissions on", "⏵⏵ bypass permissions on (shift+tab to cycle)", "? for shortcuts", "Opus 5.6 · 7d 3%"):
            for gap in (" · ", " " * 12):
                for note in self.NOTES:
                    self.assertIsNone(pg.unknown_below(self.BOX + f"  {row}{gap}{note}\n", pg.CLAUDE, 100), (row, note))
                for asks in ("Delete it? (yes/no)", "Delete it? [Y/n]", "Really?", "❯ Yes", "◉ Opus", "[x] Opus", "1. Yes", "1: Yes", "a) once  2) always",
                             "Press any key to continue", "Password for keychain:"):
                    self.assertIsNotNone(pg.unknown_below(self.BOX + f"  {row}{gap}{asks}\n", pg.CLAUDE, 100), (row, asks))
        for note in self.NOTES[5:13]:
            self.assertIsNone(pg.unknown_below(self.BOX + f"{' ' * 40}{note}\n  ⏵⏵ bypass permissions on\n", pg.CLAUDE, 100), note)

    def test_the_reason_never_shows_an_account_or_a_usage_figure(self):
        for row in ("Sam Sample <sam@example.com> 41% of the week", "[me@example.com] main", "week 41 % · Example Org"):
            self.assertEqual(pg.unknown_below(self.BOX + f"  {row}\n", pg.CLAUDE, 100), "an unknown status line stands below its input box")
        self.assertEqual(pg.unknown_below(self.BOX + "  my-branch · Example Org\n", pg.CLAUDE, 100), "an unknown line stands below its input box: 'my-branch'")

    def test_the_rows_a_long_line_of_ours_wraps_onto_are_its_own(self):
        line = "Read " + "x" * 115
        pane = "─" * 60 + "\n❯ " + line[:58] + "\n" + line[58:118] + "\n" + line[118:] + "\n" + "─" * 60 + "\n"
        self.assertEqual(pg.prompt_line(pane, pg.CLAUDE, 60).text, line)
        self.assertIsNone(pg.unknown_below(pane, pg.CLAUDE, 60, line))
        self.assertIsNotNone(pg.unknown_below(pane + "  Delete it? (yes/no)\n", pg.CLAUDE, 60, line))

    def test_a_window_too_low_for_the_mode_row_still_shows_the_box_by_its_coloured_rule(self):
        rule = "\x1b[38;5;244m" + "─" * 60 + "\x1b[39m\n"
        for below in ("", "  \x1b[38;5;246mOpus 5.6 · 7d 3%\x1b[39m\n"):
            self.assertIsNone(pg.unknown_below(rule + "❯ continue\n" + rule + below, pg.CLAUDE, 60))
        self.assertIsNotNone(pg.unknown_below(rule + "❯ continue\n", pg.CLAUDE, 60), "its lower rule is cut off")

    def test_a_box_cut_off_by_the_screen_is_not_read(self):
        for capture in ("❯ continue\n", "no prompt at all\n"):
            self.assertEqual(pg.dialog_below(capture, pg.CLAUDE, 100), "its frame is not on the screen")

    def test_the_command_says_why_and_exits_by_it(self):
        for below, code, said in (("", 0, ""), ("  Delete it? (y/n)\n", pg.EXIT_UNSAFE, "a dialog stands below it (unlisted)\n")):
            with mock.patch.object(pg, "_read_stdin", return_value=self.BOX + below), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(pg.main(["dialog-below", "--runtime", "claude", "--width", "100"]), code)
            self.assertEqual(out.getvalue(), said)
        with mock.patch.object(pg, "_read_stdin", return_value=self.BOX + "  Password:\n"), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pg.main(["unknown-below", "--runtime", "claude", "--staged", "continue"]), pg.EXIT_UNSAFE)
        self.assertEqual(out.getvalue(), "an unknown line stands below its input box: 'Password:'\n")
        self.assertEqual((pg.EXIT_STATUS[11], pg.send_verdict(11), pg.send_verdict(11, "codex")), ("not-clear-below", "refused", "refused"))


class WhatStands(unittest.TestCase):
    """What a line would meet: only text in the box is somebody's, a dialog in its place only reads like text."""

    def test_the_command_names_it(self):
        rule = "─" * 60
        permission = (REPO / "tests/fixtures/permission_card/claude-rm-prompt-start-scrolled-off.txt").read_text()
        trust = (REPO / "tests/fixtures/pane-claude-trust-question.txt").read_text()
        for what, runtime, screen, said, in_box in (
                ("an empty box", "claude", f"{rule}\n❯ \n{rule}\n", "empty", True), ("one row", "claude", f"{rule}\n❯ half a line\n{rule}\n", "text", True),
                ("a numbered list typed", "claude", f"{rule} a-name ─\n❯ 1. one\n  2. two\n{rule}\n", "text", True),
                ("a permission question", "claude", permission, "dialog", False), ("a question without numbers", "claude", trust, "dialog", False),
                ("a box cut by the screen", "claude", f"❯ half a line\n{rule}\n", "unseen", False), ("no box", "claude", "Loading\n", "unseen", False),
                ("Codex, a line", "codex", "› half a line\n", "text", True), ("Codex, a picker", "codex", CODEX_PICKER, "dialog", True), ("Codex, nothing", "codex", "Loading\n", "unseen", True)):
            with self.subTest(what), mock.patch.object(pg, "_read_stdin", return_value=screen):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(pg.main(["what-stands", "--runtime", runtime]), 0)
                self.assertEqual(out.getvalue(), said + "\n")
                self.assertEqual(pg.main(["in-box", "--runtime", runtime]), 0 if in_box else pg.EXIT_UNSAFE)



class ALineInsideSomebodysDraft(unittest.TestCase):
    """A draft's later row can start with the prompt's glyph: the program indents it, and no key goes."""
    LINE = "Sutando task ready: task-a.txt."

    def ask(self, adapter, *rows, holds=LINE):
        foot = "\n\n  gpt-5 · 90% left" if adapter is pg.CODEX else f"\n{'─' * 60}\n  ? for shortcuts"
        return pg.may_key("\n".join(rows) + foot, adapter, holds, 60, below="dialog", cursor=(4, len(rows) - 1))[0]

    def test_no_key_for_our_line_or_an_empty_row_inside_a_draft(self):
        for adapter in (pg.CODEX, pg.CLAUDE):
            glyph = adapter.glyph
            for between in ((), ("",), ("  more of it", "")):
                for text in (self.LINE, ""):
                    with self.subTest(glyph=glyph, between=between, text=text):
                        self.assertEqual(self.ask(adapter, "ready", f"{glyph} my private text", *between,
                                                  f"  {glyph} {text}".rstrip(), holds=text), "other")

    def test_nor_where_the_drafts_first_row_is_above_the_window(self):
        for adapter in (pg.CODEX, pg.CLAUDE):
            for above in ((), ("  private text",), ("  private text", ""), ("! echo private",), ("• An answer",)):
                for text in (self.LINE, ""):
                    with self.subTest(glyph=adapter.glyph, above=above, text=text):
                        self.assertEqual(self.ask(adapter, *above, f"  {adapter.glyph} {text}".rstrip(), holds=text), "other")

    def test_the_box_itself_is_still_the_box(self):
        for adapter in (pg.CODEX, pg.CLAUDE):
            glyph = adapter.glyph
            for above in (("ready",), (f"{glyph} an old question", "", "• An answer", "")):
                with self.subTest(glyph=glyph, above=above):
                    self.assertEqual(self.ask(adapter, *above, f"{glyph} {self.LINE}"), pg.MAY)


if __name__ == "__main__":
    unittest.main()
