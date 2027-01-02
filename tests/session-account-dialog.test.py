#!/usr/bin/env python3
"""Claude Code's "This session belongs to another account" screens: recognised, answered only for the
account Sutando last moved the session's sign-in folder to, verified on screen, never sent Escape.

Covers src/delivery/session_account_gate.py (recogniser, answer engine against a fake pane that changes
on keys, the fence, the per-switch record), skills/account-switch/scripts/signin_moves.py (the move
record and the expected account), the Escape refusals in src/recovery_actions.py and
src/core_recovery_state.py, and the monitor hook in src/core-input-watch.py (one real tick, its tmux
I/O faked). No key reaches a real tmux server.

Run: python3 tests/session-account-dialog.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "skills" / "account-switch" / "scripts"))

import core_recovery_state as crs
import recovery_actions as ra
from claude_account import account_digest
from delivery import pane_gate
from delivery import session_account_gate as sag
from hitl import recovery
import claude_signins as signins
import signin_moves
import tmux_pane_keys
from _helpers import tmux_format

_spec = importlib.util.spec_from_file_location("ciw_session_account", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

EMAIL = "user@example.com"
OTHER = "someone@example.org"
ACCT = {"accountUuid": "uuid-1111", "organizationUuid": "org-1111", "emailAddress": EMAIL,
        "organizationName": "Example"}
RULE = "─" * 60


STARTED = "first@example.com"
ANOTHER = "another account"
ACC = None  # set below, once sag is imported: the pair the fake pane's screens name


def account_screen(email=EMAIL, caret=0, edge="", width=0, row_email=None, org=None, four=False,
                   started="another account"):
    """The first screen; `four` draws the newer form with its "don't ask again" row, `org` the
    organisation the CLI shows after the address."""
    shown = f"{email} ({org})" if org else email
    rows = ["Exit Claude Code", "Change login", f"Copy to {row_email or shown} and continue"]
    if four:
        rows.append(f"Continue, and don't ask again for {started} → {shown}")
    body = ["This session belongs to another account", "", f"Started as    {started}",
            f"Logged in as  {shown}", ""]
    body += [("❯ " if i == caret else "  ") + r for i, r in enumerate(rows)]
    body += ["", "Enter to confirm · Esc to exit"]
    pad = (lambda s: s.ljust(width)) if width else (lambda s: s)
    return "\n".join([RULE] + [f"{edge}  {pad(ln)}{(' ' + edge) if edge else ''}" for ln in body])


def copy_screen(email=EMAIL, caret=1, org=None):
    rows = ["Continue", "Go Back"]
    body = [f"Copy this session to {email}{f' ({org})' if org else ''}?", "",
            "Continuing this conversation in a new account shares its history, including the files that Claude "
            "read, with that", "account.", ""]
    body += [("❯ " if i == caret else "  ") + r for i, r in enumerate(rows)]
    body += ["", "Enter to confirm · Esc to cancel"]
    return "\n".join([RULE] + ["  " + ln for ln in body])


def continue_screen(email=EMAIL, caret=1, org=None, started=STARTED, shown_org=None):
    """The screen after the first screen's "don't ask again" row; its title draws the address, and `org` the
    organisation when the CLI draws it there."""
    rows = ["Continue", "Go Back"]
    body = [f"Continue this session as {email}{f' ({org})' if org else ''}", "",
            f"You won't be asked again about sessions started as {started} while you're logged in as {email}.", ""]
    body += [("❯ " if i == caret else "  ") + r for i, r in enumerate(rows)]
    body += ["", "Enter to confirm · Esc to cancel"]
    return "\n".join([RULE] + ["  " + ln for ln in body])


IDLE = f"✻ Worked for 3s\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


class Recogniser(unittest.TestCase):
    def test_two_organisations_of_one_address_are_the_same_screen(self):
        # The title Claude Code draws when only the organisation differs.
        for org, started in (("AG2", "me@example.com"), (None, "me@example.com (AG2)")):
            text = account_screen(email="me@example.com", org=org, started=started, four=True)
            drawn = text.replace("belongs to another account", "belongs to another organization")
            self.assertNotEqual(drawn, text)
            self.assertTrue(sag.shown(drawn), "Escape must be refused here too")
            got, want = sag.parse(drawn), sag.parse(text)
            self.assertIsNotNone(got)
            self.assertEqual((got.stage, got.rows, got.caret, sag.account_of(got)),
                             (sag.ACCOUNT, want.rows, want.caret, sag.account_of(want)))
        self.assertFalse(sag.shown("  This session belongs to another room"))

    def test_both_screens_parse_with_email_rows_and_selection(self):
        d = sag.parse(account_screen())
        self.assertEqual((d.stage, d.email, d.caret), (sag.ACCOUNT, EMAIL, 0))
        self.assertEqual(d.rows, ("Exit Claude Code", "Change login", f"Copy to {EMAIL} and continue"))
        c = sag.parse(copy_screen())
        self.assertEqual((c.stage, c.email, c.rows, c.caret), (sag.COPY, EMAIL, ("Continue", "Go Back"), 1))

    def test_the_selection_on_any_row_is_read_and_the_moves_follow_from_it(self):
        for caret, keys in ((0, ["Down", "Down"]), (1, ["Down"]), (2, [])):
            d = sag.parse(account_screen(caret=caret))
            self.assertEqual((d.caret, sag.target(d), sag.moves(d)), (caret, 2, keys))
        self.assertEqual(sag.moves(sag.parse(copy_screen(caret=1))), ["Up"])
        self.assertEqual(sag.moves(sag.parse(copy_screen(caret=0))), [])

    def test_box_edges_padding_and_colour_do_not_change_the_reading(self):
        plain = sag.parse(account_screen())
        boxed = sag.parse(account_screen(edge="│", width=90))
        coloured = sag.parse("\x1b[1m" + account_screen().replace("❯", "\x1b[36m❯\x1b[39m") + "\x1b[0m")
        for d in (boxed, coloured):
            self.assertEqual((d.stage, d.email, d.rows, d.caret), (plain.stage, plain.email, plain.rows, plain.caret))
        self.assertIn("│", boxed.lines[2], "the row as drawn is kept for the fence")

    def test_another_email_is_read_as_written(self):
        d = sag.parse(account_screen(email="a.b+c@example.net"))
        self.assertEqual((d.email, sag.target(d)), ("a.b+c@example.net", 2))
        self.assertTrue(sag.same_email("User@Example.com", EMAIL))
        self.assertFalse(sag.same_email("", ""))

    def test_a_screen_it_cannot_read_exactly_is_not_parsed_but_still_shown(self):
        cases = {
            "no key hint": account_screen().replace("Enter to confirm · Esc to exit", ""),
            "two selections": account_screen().replace("  Change login", "❯ Change login"),
            "a line between rows": account_screen().replace("  Change login", "  Change login\n  (details)\n"),
            "no logged-in line": account_screen().replace("Logged in as", "Signed in as"),
            "a copy row for another address": account_screen(row_email=OTHER),
            "copy rows reworded": copy_screen().replace("Go Back", "Cancel"),
            "not an address": account_screen(email="nobody"),
            "a malformed copy address": copy_screen(email="a@b@example.com"),
        }
        for name, text in cases.items():
            d = sag.parse(text)
            self.assertTrue(d is None or sag.target(d) is None or d.caret is None, name)
            self.assertTrue(sag.shown(text) or name in ("no logged-in line", "not an address"), name)
        self.assertIsNone(sag.parse(account_screen(row_email=OTHER)))
        self.assertEqual(sag.moves(sag.parse(copy_screen()).__class__(sag.COPY, EMAIL, ("Go Back",), 0, ("x",))), [])
        self.assertIsNone(sag.parse(IDLE))
        self.assertFalse(sag.shown(IDLE))
        self.assertIsNone(sag.parse(None))

    def test_it_is_its_own_gate_kind_apart_from_the_limit_menu_and_other_gates(self):
        for text in (account_screen(), copy_screen(), continue_screen()):
            self.assertEqual(pane_gate.classify_pane(text + "\n", pane_gate.CLAUDE),
                             pane_gate.Verdict("busy", sag.KIND))
            self.assertEqual(M.classify(text)[0], sag.KIND)
            self.assertFalse(pane_gate.is_usage_limit(sag.KIND, text))
        self.assertIsNone(M.auto_answer(sag.KIND), "never answered by the blind allowlist")
        self.assertEqual(M.compose_state(account_screen(), "idle", True)[0], "blocked-human")

    @mock.patch.object(sag, "CHOOSE_DONT_ASK_AGAIN", False)
    def test_the_four_row_form_with_an_organisation_is_read_and_the_copy_row_found_by_its_text(self):
        for caret, keys in ((0, ["Down", "Down"]), (1, ["Down"]), (2, []), (3, ["Up"])):
            d = sag.parse(account_screen(caret=caret, org="Acme Corp", four=True, started=STARTED))
            self.assertEqual((d.email, d.shown, d.started), (EMAIL, f"{EMAIL} (Acme Corp)", STARTED))
            self.assertEqual(len(d.rows), 4)
            self.assertEqual((d.caret, sag.target(d), sag.moves(d)), (caret, 2, keys))
            self.assertEqual(d.rows[sag.target(d)], f"Copy to {EMAIL} (Acme Corp) and continue")
        three = sag.parse(account_screen(caret=0, org="Acme Corp"))
        self.assertEqual((len(three.rows), sag.target(three), three.shown), (3, 2, f"{EMAIL} (Acme Corp)"))
        c = sag.parse(copy_screen(org="Acme Corp"))
        self.assertEqual((c.stage, c.email, c.shown, sag.target(c)), (sag.COPY, EMAIL, f"{EMAIL} (Acme Corp)", 0))
        self.assertTrue(sag.shown(copy_screen(org="Acme Corp")))

    def test_the_dont_ask_again_row_is_chosen_where_it_is_drawn_unless_the_card_asks_for_this_once(self):
        self.assertTrue(sag.CHOOSE_DONT_ASK_AGAIN)
        named = sag.parse(account_screen(caret=0, org="Acme Corp", four=True, started=STARTED))
        self.assertEqual((sag.target(named), sag.draws_dont_ask(named), sag.picks_dont_ask(named)), (2, True, False),
                         "an account with an organisation goes through the copy screen, which names it")
        d = sag.parse(account_screen(caret=0, four=True, started=STARTED))
        self.assertEqual((sag.target(d), sag.moves(d), sag.picks_dont_ask(d)), (3, ["Down"] * 3, True))
        self.assertEqual((sag.target(d, False), sag.moves(d, False)), (2, ["Down", "Down"]), "this once: the copy row")
        three = sag.parse(account_screen(org="Acme Corp"))
        self.assertEqual((sag.target(three), sag.draws_dont_ask(three)), (2, False), "only where it is drawn")
        self.assertEqual((sag.next_stage(d, 3), sag.next_stage(d, 2)), (sag.CONTINUE_AS, sag.COPY))
        with mock.patch.object(sag, "CHOOSE_DONT_ASK_AGAIN", False):
            self.assertEqual(sag.target(d), 2)

    def test_the_continue_as_screen_is_read_like_the_copy_screen(self):
        for org in (None, "Acme Corp"):
            c = sag.parse(continue_screen(org=org))
            self.assertEqual((c.stage, c.email, c.rows, c.caret), (sag.CONTINUE_AS, EMAIL, ("Continue", "Go Back"), 1))
            self.assertEqual((sag.target(c), sag.moves(c), sag.org_of(c)), (0, ["Up"], org or ""))
            self.assertTrue(sag.shown(continue_screen(org=org)))
        self.assertEqual(sag.parse(continue_screen(caret=0)).caret, 0)
        self.assertIsNone(sag.parse(continue_screen().replace("Go Back", "Cancel")))
        self.assertIsNone(sag.parse(continue_screen(email="nobody")))
        self.assertIsNone(sag.account_of(sag.parse(continue_screen())), "it names no start account")

    def test_the_account_is_compared_on_its_address_and_the_organisation_cannot_stand_in_for_it(self):
        d = sag.parse(account_screen(email=OTHER, org=f"{EMAIL}"))
        self.assertEqual(d.email, OTHER)
        self.assertFalse(sag.same_email(d.email, EMAIL))
        self.assertIsNone(sag.parse(account_screen(org="Acme", row_email=f"{EMAIL} (Other)")),
                          "a copy row naming another account is not this screen")

    def test_a_four_row_screen_with_anything_unrecognised_is_not_read(self):
        base = account_screen(org="Acme Corp", four=True, started=STARTED)
        cases = {
            "a fifth row": base.replace("→ ", "→ ").replace("Enter to confirm", "  Something new\n  Enter to confirm", 1),
            "a reworded fourth row": base.replace("don't ask again", "never ask again"),
            "a fourth row for another start": base.replace(f"for {STARTED}", "for someone@example.net"),
            "no started line": base.replace(f"Started as    {STARTED}", ""),
        }
        for name, text in cases.items():
            self.assertIsNone(sag.parse(text), name)
            self.assertTrue(sag.shown(text), name)

    def test_an_account_screen_with_any_other_row_set_is_not_read(self):
        extra = account_screen().replace("  Change login", "  Change login\n  Switch account")
        renamed = account_screen().replace("Change login", "Change your login")
        missing = account_screen().replace("    Change login\n", "")
        for text in (extra, renamed, missing):
            self.assertIsNone(sag.parse(text))
            self.assertTrue(sag.shown(text), "still never sent Escape")


PANE = sag.Pane("%3", 4242, "claude", (12, 0, 0, 40, 120))


def pane_vars(pane):
    return {"pane_id": pane.pane_id, "pane_pid": str(pane.pid), "pane_current_command": pane.command,
            "pane_in_mode": "0", **dict(zip(sag.DRAWN, map(str, pane.drawn or PANE.drawn)))}


UNKNOWN_QUESTION = "Use this folder?\n\n \u276f 1. Yes\n   2. No\n\n Enter to confirm \u00b7 Esc to cancel\n"
INPUT_BOX = "Done. Nothing else to do.\n\n" + "\u2500" * 60 + "\n\u276f \n" + "\u2500" * 60 + "\n  ? for shortcuts\n"


def old_copies():
    """(name, a whole earlier question, the live one that cannot be read, what stands between them)."""
    first = account_screen(started=STARTED, four=True)
    wrapped = first.replace("belongs to another account", "belongs to another\n  account")
    second = copy_screen().replace("Copy this session to ", "Copy this session to\n  ")
    assert sag.parse(first) and not any(map(sag.parse, (wrapped, second, UNKNOWN_QUESTION, INPUT_BOX)))
    for between in ("\n", "\n\u273b Worked for 3s\n"):
        for name, live in (("unknown", UNKNOWN_QUESTION), ("wrapped", wrapped), ("wrapped second", second), ("input box", INPUT_BOX)):
            yield name + repr(between), first, live, between


class OldCopies(unittest.TestCase):
    def sent(self, *screens):
        """(result, keys sent) of the answering step, which reads `screens` in turn and then the last one again."""
        keys, left, pane = [], list(screens), sag.Pane("%1", 42, "claude", PANE.drawn)
        got = sag.answer(lambda: (left.pop(0) if len(left) > 1 else left[0], pane),
                         lambda p, pred, key, ans: keys.append(key) or "sent", sag.Account(STARTED, EMAIL, ""), sleep=lambda s: None, wait_s=0)
        return got, keys

    def test_no_key_is_sent_for_an_earlier_copy_above_a_question_that_cannot_be_read(self):
        for name, old, live, between in old_copies():
            with self.subTest(name):
                self.assertIsNone(sag.parse(old + between + live))
                self.assertEqual(self.sent(old + between + live), (sag.UNCONFIRMED, []))

    def test_no_enter_is_sent_when_the_live_question_changes_into_an_unknown_one_between_two_reads(self):
        moved = account_screen(started=STARTED, four=True, caret=3)
        self.assertEqual(self.sent(account_screen(started=STARTED, four=True), moved)[1][-1], "Enter", "the row it goes to")
        for name, old, live, between in old_copies():
            with self.subTest(name):
                got, keys = self.sent(old, moved + between + live)
                self.assertEqual((got, "Enter" in keys), (sag.UNCONFIRMED, False))

    def test_the_live_question_is_read_below_an_earlier_copy_with_only_blanks_or_its_frame_under_it(self):
        old, live = account_screen(started=STARTED, four=True), account_screen(email="new@example.com", started=STARTED, four=True)
        self.assertEqual(sag.parse(old + "\n" + live).email, "new@example.com")
        for below in ("\n\n", "\n" + "\u2500" * 60 + "\n", "\n\u2570" + "\u2500" * 58 + "\u256f\n\n"):
            for screen in (live, copy_screen(), continue_screen()):
                self.assertEqual(sag.parse(screen + below), sag.parse(screen))
                self.assertIsNotNone(sag.parse(screen + below))

    def test_a_question_with_any_text_under_its_key_hint_is_old_and_gets_no_key(self):
        for below in ("Background update waiting", "Press Enter to continue", "Proceed? (y/n)", "> ", "1. Yes\n  2. No",
                      "\u23fa Done.", "\x1b[2mopus \u00b7 42%\x1b[0m"):
            for screen in (account_screen(started=STARTED, four=True), copy_screen(), continue_screen()):
                text = screen + "\n\n  " + below + "\n"
                with self.subTest(below=below, title=screen.splitlines()[1]):
                    self.assertIsNotNone(sag.parse(screen))
                    self.assertIsNone(sag.parse(text))
                    self.assertTrue(sag.shown(text), "Escape is still refused")
                    self.assertEqual(self.sent(text), (sag.UNCONFIRMED, []))

    def test_the_recorded_question_is_live_and_no_recorded_session_screen_makes_it_so(self):
        seen = json.loads((REPO / "tests" / "fixtures" / "account-question-screens.json").read_text(encoding="utf-8"))
        live = "\n".join(seen["live"])
        d = sag.parse(live)
        self.assertEqual((d.stage, d.email, d.started, d.caret, len(d.rows)), (sag.ACCOUNT, EMAIL, STARTED, 0, 4))
        self.assertEqual(self.sent(live, account_screen(started=STARTED, four=True, caret=3))[1][-1], "Enter")
        self.assertEqual(len(seen["sessions"]), 6)
        for name, lines in seen["sessions"].items():
            session = "\n".join(lines)
            with self.subTest(name):
                self.assertIsNone(sag.parse(session))
                self.assertFalse(sag.shown(session))
                self.assertIsNone(sag.parse(live + "\n\n" + session))
                self.assertEqual(self.sent(live + "\n\n" + session), (sag.UNCONFIRMED, []))


class Fences(unittest.TestCase):
    """The production fence text, decided by the tmux-format evaluator against a drawn screen."""

    def holds(self, fmt, text, pane=PANE):
        return tmux_format.holds(fmt, pane_vars(pane), text.splitlines())

    def test_the_enter_fence_holds_only_on_the_screen_the_capture_verified(self):
        for screen, other_email in ((account_screen(caret=2), account_screen(OTHER, caret=2)),
                                    (copy_screen(caret=0), copy_screen(OTHER, caret=0))):
            d = sag.parse(screen)
            f = sag.enter_fence(PANE, d, sag.target(d))
            self.assertTrue(self.holds(f, screen))
            self.assertFalse(self.holds(f, other_email), "the account is bound on this step")
            for pane in (sag.Pane("%4", 4242, "claude"), sag.Pane("%3", 4243, "claude"), sag.Pane("%3", 4242, "zsh")):
                self.assertFalse(self.holds(f, screen, pane), pane)
            self.assertFalse(self.holds(f, IDLE))
        d = sag.parse(account_screen(caret=2))
        f = sag.enter_fence(PANE, d, 2)
        self.assertFalse(self.holds(f, account_screen(caret=1)), "the selected row is matched exactly")
        self.assertFalse(self.holds(f, account_screen(caret=2).replace("continue", "continue.")))
        self.assertFalse(self.holds(f, account_screen(caret=2).replace("❯ Copy to", "❯  Copy to")))
        self.assertFalse(self.holds(f, copy_screen(caret=0)), "another stage never satisfies it")

    def test_on_the_four_row_form_the_fence_binds_address_organisation_and_row(self):
        screen = account_screen(caret=2, org="Acme Corp", four=True, started=STARTED)
        d = sag.parse(screen)
        f = sag.enter_fence(PANE, d, 2)
        self.assertTrue(self.holds(f, screen))
        self.assertFalse(self.holds(f, screen.replace("Acme Corp", "Other Org")), "the organisation is bound too")
        self.assertFalse(self.holds(f, account_screen(caret=3, org="Acme Corp", four=True, started=STARTED)))

    def test_the_fourth_rows_enter_fence_carries_its_comma_and_binds_the_row_as_drawn(self):
        screen = account_screen(caret=3, org="Acme Corp", four=True, started=STARTED)
        d = sag.parse(screen)
        row = sag.exact_row(d.lines[3])
        self.assertIsNotNone(row, "a comma in a row is carried exactly")
        f = sag.enter_fence(PANE, d, 3)
        self.assertIsNotNone(f)
        self.assertTrue(self.holds(f, screen))
        for name, other in {"no comma": screen.replace("Continue, and", "Continue and"),
                            "another start": screen.replace(f"again for {STARTED}", "again for x@example.net"),
                            "another arrow": screen.replace("→", "->"),
                            "another organisation": screen.replace("→ user@example.com (Acme Corp)",
                                                                    "→ user@example.com (Other Org)"),
                            "the copy row selected": account_screen(caret=2, org="Acme Corp", four=True, started=STARTED)
                            }.items():
            self.assertFalse(self.holds(f, other), name)
        self.assertTrue(self.holds("#{!=:%s,0}" % sag.exact_row("a, b (c)"), "a, b (c)"))
        self.assertFalse(self.holds("#{!=:%s,0}" % sag.exact_row("a, b"), "a b"))

    def test_the_continue_as_fence_binds_its_title_account_and_selected_row(self):
        for org in (None, "Acme Corp"):
            screen = continue_screen(caret=0, org=org)
            d = sag.parse(screen)
            f = sag.enter_fence(PANE, d, 0)
            self.assertTrue(self.holds(f, screen), org)
            self.assertFalse(self.holds(f, continue_screen(OTHER, caret=0, org=org)), "another account")
            self.assertFalse(self.holds(f, continue_screen(caret=1, org=org)), "the selected row")
            self.assertFalse(self.holds(f, continue_screen(caret=0, org="Other Org")), "another organisation")
            self.assertFalse(self.holds(f, copy_screen(caret=0, org=org)), "another stage never satisfies it")
            for pane in (sag.Pane("%4", 4242, "claude"), sag.Pane("%3", 4243, "claude")):
                self.assertFalse(self.holds(f, screen, pane))

    def test_the_move_fence_requires_the_screen_and_its_account_row(self):
        d = sag.parse(account_screen())
        f = sag.screen_fence(PANE, d)
        self.assertTrue(self.holds(f, account_screen(caret=1)), "any selection: the screen is what it binds")
        self.assertFalse(self.holds(f, account_screen(OTHER)))
        self.assertFalse(self.holds(f, IDLE))

    def test_rows_that_cannot_be_matched_exactly_are_refused_not_loosened(self):
        for row in ("a}b", "a#b", "a{b", "a\\b", "tab\there", "   "):
            self.assertIsNone(sag.exact_row(row), repr(row))
        weird = sag.parse(account_screen(email="a{b@example.com"))
        self.assertIsNone(sag.screen_fence(PANE, weird) if weird else None)
        self.assertIsNone(sag.screen_fence(sag.Pane("x", 1, "claude"), sag.parse(account_screen())))
        self.assertIsNone(sag.screen_fence(sag.Pane("%1", 1, "two words"), sag.parse(account_screen())))
        self.assertTrue(self.holds("#{!=:%s,0}" % sag.exact_row("x.y*z (1) [a]+?|^$"), "x.y*z (1) [a]+?|^$"))
        self.assertFalse(self.holds("#{!=:%s,0}" % sag.exact_row("x.y"), "xzy"))


class FakePane:
    """A pane drawing the screens. A key lands only when the tmux-format evaluator finds the send's
    predicate true at that moment, composed as tmux-pane-keys.sh composes it (its screen guard first)."""

    def __init__(self, stage=sag.ACCOUNT, caret=0, email=EMAIL, stuck=False, inert_enter=False, org=None,
                 four=False, copy_org=..., continue_org=None, continue_email=None):
        self.stage, self.caret, self.email, self.org, self.four = stage, caret, email, org, four
        self.copy_org = org if copy_org is ... else copy_org  # what the second screen's title shows
        self.continue_org, self.continue_email = continue_org, continue_email  # and the "continue as" screen's
        self.stuck, self.inert_enter, self.keys, self.exited = stuck, inert_enter, [], False
        self.pane, self.before_key, self.preds = PANE, None, []

    def text(self):
        if self.exited:
            return "$ "
        if self.stage == sag.ACCOUNT:
            return account_screen(self.email, self.caret, org=self.org, four=self.four, started=STARTED)
        if self.stage == sag.COPY:
            return copy_screen(self.email, self.caret, org=self.copy_org)
        if self.stage == sag.CONTINUE_AS:
            return continue_screen(self.continue_email or self.email, self.caret, org=self.continue_org)
        return IDLE

    def now(self):
        """The pane with its cursor on the line under the last text, scrolled when that is off the screen."""
        end, height = len(self.text().splitlines()), PANE.drawn[3]
        return replace(self.pane, drawn=(min(end, height - 1), 0, max(0, end - height + 1), *PANE.drawn[3:]))

    def read(self):
        return self.text(), self.now()

    def send(self, pane, pred, key, answer):
        self.preds.append(pred)
        if self.before_key:
            self.before_key()
        args = (["--account-answer"] if answer else []) + ["--fence-keys", pred, "--", key]
        guard = tmux_pane_keys.screen_guard(args)
        if guard is None or pane.pane_id != self.pane.pane_id:
            return "not-sent"
        absent, required = guard
        full = "#{&&:#{==:%s,0},%s}" % (absent, pred) if absent else pred
        full = "#{&&:%s,%s}" % (required, full) if required else full
        if not tmux_format.holds(full, pane_vars(self.now()), self.text().splitlines()):
            return "not-sent"
        self.press(key)
        return "sent"

    def press(self, key):
        self.keys.append(key)
        if key == "Escape":
            self.exited = self.stage == sag.ACCOUNT
        elif key in ("Up", "Down"):
            if not self.stuck:
                top = (3 if self.four else 2) if self.stage == sag.ACCOUNT else 1
                self.caret = max(0, min(self.caret + (1 if key == "Down" else -1), top))
        elif key == "Enter" and not self.inert_enter:
            if self.stage == sag.ACCOUNT:
                if self.caret == 0:
                    self.exited = True
                elif self.caret == 2:
                    self.stage, self.caret = sag.COPY, 1
                elif self.caret == 3:
                    self.stage, self.caret = sag.CONTINUE_AS, 1  # "don't ask again" asks once more
            elif self.stage in sag.SECOND:
                self.stage = None if self.caret == 0 else sag.ACCOUNT
                self.caret = 0

    def account(self, email=EMAIL):
        return sag.Account(STARTED, email, self.org or "")

    def answer(self, email=EMAIL, **kw):
        return sag.answer(self.read, self.send, self.account(email), sleep=lambda s: None, **kw)


class TextUnderTheQuestionAtTheKey(unittest.TestCase):
    """A prompt drawn under a question after its last read: the key-time check stops Enter."""

    def at_enter(self, change, **kw):
        pane = FakePane(four=True, **kw)
        d = sag.parse(pane.text())
        pane.caret = sag.target(d)
        pane.before_key = lambda: change(pane)
        return pane, pane.answer(lone_second=True)

    def test_a_new_prompt_under_a_question_read_as_live_gets_no_enter(self):
        def below(text):
            return lambda pane: setattr(pane, "text", lambda drawn=pane.text(): drawn + text)
        for stage in (sag.ACCOUNT, *sag.SECOND):
            for name, text in (("prompt", "\n Delete all files?\n \u276f 1. Yes\n"), ("one line", "\nProceed? (y/n)\n"),
                               ("scrolled", "\n" * 32 + "Press Enter to continue\n")):
                with self.subTest(stage=stage, below=name):
                    pane, got = self.at_enter(below(text), stage=stage)
                    self.assertEqual((got, pane.keys), (sag.UNVERIFIED, []))
            pane, _ = self.at_enter(lambda p: None, stage=stage)
            self.assertEqual(pane.keys[0], "Enter", "the same question with nothing drawn is answered")

    def test_a_pane_read_without_its_cursor_gets_no_enter_fence(self):
        d = sag.parse(account_screen(caret=2))
        self.assertIsNone(sag.enter_fence(sag.Pane("%3", 4242, "claude"), d, 2))
        self.assertEqual(sag.Pane("%3", 4242, "claude"), PANE, "where the cursor stands is not who the pane is")

    def test_a_cursor_scroll_or_size_that_differs_from_the_capture_stops_enter(self):
        screen = account_screen(caret=2)
        fence = sag.enter_fence(PANE, sag.parse(screen), 2)
        self.assertTrue(tmux_format.holds(fence, pane_vars(PANE), screen.splitlines()))
        for i, name in enumerate(sag.DRAWN):
            other = replace(PANE, drawn=tuple(v + (j == i) for j, v in enumerate(PANE.drawn)))
            self.assertFalse(tmux_format.holds(fence, pane_vars(other), screen.splitlines()), name)

    def test_moving_the_selection_first_still_ends_in_enter(self):
        pane = FakePane(four=True, caret=0)
        self.assertEqual(pane.answer(), sag.ANSWERED)
        self.assertEqual(pane.keys.count("Enter"), 2)


def traced(run):
    """`run(trace)` with the monitor's own trace record set, as `answer_account` sets it."""
    trace = []
    got = run(trace)
    M.LAST_TRACE[:] = trace
    return got


def _boom():
    raise OSError("capture failed")


BROKEN_COPY = copy_screen().replace("Go Back", "Go Back\n  (something new)")
FAILED_READS = {"none": lambda: None, "empty": lambda: ("  \n", PANE), "raises": _boom,
                "unparseable": lambda: (BROKEN_COPY, PANE)}


class FlakyPane(FakePane):
    """A FakePane whose capture fails once, right after its `after`-th Enter."""

    def __init__(self, after, how, **kw):
        super().__init__(**kw)
        self.after, self.how, self.enters, self.failed = after, how, 0, False

    def press(self, key):
        super().press(key)
        self.enters += key == "Enter"

    def read(self):
        if self.enters == self.after and not self.failed:
            self.failed = True
            return FAILED_READS[self.how]()
        return super().read()


class Engine(unittest.TestCase):
    def test_both_screens_are_answered_by_row_text_and_never_with_escape(self):
        for caret in (0, 1, 2):
            pane = FakePane(caret=caret)
            self.assertEqual(pane.answer(), sag.ANSWERED)
            self.assertEqual(pane.keys, ["Down"] * (2 - caret) + ["Enter", "Up", "Enter"])
            self.assertFalse(pane.exited)
            self.assertNotIn("Escape", pane.keys)

    def test_every_key_carries_the_captured_pane_and_its_screen(self):
        pane = FakePane()
        pane.answer()
        for pred in pane.preds:
            self.assertIn("#{==:#{pane_pid},4242}", pred)
            self.assertIn("#{==:#{pane_id},%3}", pred)
            self.assertIn("#{==:#{pane_current_command},claude}", pred)
        self.assertIn("Logged in as  user@example\\.com", pane.preds[0])
        self.assertIn("Copy this session to user@example\\.com\\?", pane.preds[-1])

    @mock.patch.object(sag, "CHOOSE_DONT_ASK_AGAIN", False)
    def test_the_four_row_form_with_an_organisation_is_answered_through_the_copy_row(self):
        for caret in (0, 1, 2, 3):
            pane = FakePane(caret=caret, org="Acme Corp", four=True)
            self.assertEqual(pane.answer(), sag.ANSWERED, caret)
            moves = ["Down"] * (2 - caret) if caret <= 2 else ["Up"]
            self.assertEqual(pane.keys, moves + ["Enter", "Up", "Enter"], caret)
            self.assertNotIn("Escape", pane.keys)
        self.assertIn("Copy to user@example\\.com \\(Acme Corp\\) and continue", pane.preds[-3])
        self.assertIn("Copy this session to user@example\\.com \\(Acme Corp\\)\\?", pane.preds[-1])

    def test_on_a_screen_that_wraps_the_fourth_row_the_copy_row_is_answered_the_same_way(self):
        pane = FakePane(org="Acme Corp", four=True)
        drawn = pane.text
        pane.text = lambda: word_wrap(drawn(), 70)
        self.assertNotEqual(pane.text(), drawn())
        self.assertEqual(pane.answer(), sag.ANSWERED)
        self.assertEqual(pane.keys, ["Down", "Down", "Enter", "Up", "Enter"])

    def test_a_dont_ask_row_wrapped_at_80_columns_is_left_for_the_copy_row(self):
        """The wrapped row can get no Enter, so choosing it would leave the session stopped."""
        start, dest = "first.middle.lastname@example.com", "second.account.name@example.org"
        account = sag.Account(start, dest, "")
        for caret in (0, 1, 2, 3):
            pane = FakePane(caret=caret, email=dest, four=True)
            whole = pane.text
            pane.text = lambda: word_wrap(whole().replace(STARTED, start), 80)
            d = sag.parse(pane.text())
            self.assertEqual((len(d.rows), d.caret, d.lines[3]), (4, caret, ""), "the fourth row is wrapped")
            self.assertEqual((sag.picks_dont_ask(d), sag.target(d)), (False, 2), caret)
            trace = []
            got = sag.answer(pane.read, pane.send, account, sleep=lambda s: None, trace=trace)
            self.assertEqual(got, sag.ANSWERED, (caret, trace))
            self.assertEqual((pane.stage, pane.exited), (None, False), caret)
            self.assertNotIn("Escape", pane.keys)

    def test_the_dont_ask_again_row_is_chosen_and_the_screen_after_it_answered(self):
        for caret in (0, 1, 2, 3):
            pane = FakePane(caret=caret, four=True)
            self.assertEqual(pane.answer(), sag.ANSWERED, caret)
            self.assertEqual(pane.keys, ["Down"] * (3 - caret) + ["Enter", "Up", "Enter"], caret)
            self.assertEqual((pane.stage, pane.exited), (None, False), caret)
            self.assertNotIn("Escape", pane.keys)
        self.assertIn("Continue, and don't ask again for first@example\\.com → user@example\\.com",
                      pane.preds[-3])
        self.assertIn("Continue this session as user@example\\.com", pane.preds[-1])

    def test_this_once_copies_even_where_the_fourth_row_is_drawn(self):
        pane = FakePane(org="Acme Corp", four=True)
        got = sag.answer(pane.read, pane.send, pane.account(), dont_ask=False, sleep=lambda s: None)
        self.assertEqual((got, pane.keys), (sag.ANSWERED, ["Down", "Down", "Enter", "Up", "Enter"]))
        self.assertIn("Copy this session to user@example\\.com", pane.preds[-1])

    def test_the_screen_after_the_fourth_row_names_the_account_or_gets_no_second_enter(self):
        for name, kw in {"another address": {"continue_email": OTHER},
                         "an organisation the first screen did not name": {"continue_org": "Other Org"}}.items():
            pane = FakePane(caret=3, four=True, **kw)
            self.assertEqual(pane.answer(), sag.MISMATCH, name)
            self.assertEqual(pane.keys, ["Enter"], name)
        pane = FakePane(caret=3, four=True)
        real = pane.press
        pane.press = lambda key, real=real, p=pane: (real(key), (setattr(p, "stage", sag.COPY), setattr(p, "caret", 1))
                                                     if key == "Enter" and p.stage == sag.CONTINUE_AS else None)[0]
        clock = iter(range(100))
        self.assertEqual(pane.answer(clock=lambda: next(clock), wait_s=3), sag.UNCONFIRMED,
                         "the copy question is not what that row opens")
        self.assertEqual(pane.keys, ["Enter"])

    def test_a_screen_with_no_organisation_never_confirms_an_approval_that_names_one(self):
        account = sag.Account(STARTED, EMAIL, "Acme Corp")
        first = sag.parse(account_screen(org="Acme Corp", four=True, started=STARTED))
        for screen in (continue_screen(), copy_screen()):
            d = sag.parse(screen)
            self.assertFalse(sag.matches(d, account) or sag.same_account(d, first))
        self.assertTrue(sag.matches(sag.parse(continue_screen(org="Acme Corp")), account))
        # Even were the "don't ask again" row chosen, a screen naming no organisation ends the flow there.
        pane = FakePane(caret=3, org="Acme Corp", four=True, continue_org=None)
        with mock.patch.object(sag, "picks_dont_ask", sag.draws_dont_ask):
            self.assertEqual(pane.answer(), sag.MISMATCH)
        self.assertEqual((pane.keys, pane.stage), (["Enter"], sag.CONTINUE_AS), "its Continue is never pressed")

    def test_a_lone_continue_as_screen_never_gets_a_key(self):
        for org, caret in ((None, 1), ("Acme Corp", 1), (None, 0)):
            pane = FakePane(stage=sag.CONTINUE_AS, caret=caret, continue_org=org, org=org)
            self.assertEqual(pane.answer(), sag.UNVERIFIED, (org, caret))
            self.assertEqual((pane.keys, pane.preds), ([], []), (org, caret))

    def test_the_approved_pair_and_organisation_is_answered_through_both_screens(self):
        pane = FakePane(org="Acme Corp", four=True)
        self.assertEqual(pane.answer(), sag.ANSWERED)
        self.assertEqual(pane.keys, ["Down", "Down", "Enter", "Up", "Enter"])
        self.assertIn("Copy this session to user@example\\.com \\(Acme Corp\\)", pane.preds[-1])

    def test_the_same_address_in_another_organisation_is_refused_on_the_first_screen(self):
        pane = FakePane(org="Acme Corp", four=True)
        for account in (sag.Account(STARTED, EMAIL, "Other Org"), sag.Account(STARTED, EMAIL, ""),
                        sag.Account("someone@example.net", EMAIL, "Acme Corp")):
            self.assertEqual(sag.answer(pane.read, pane.send, account, sleep=lambda s: None), sag.MISMATCH, account)
        self.assertEqual(pane.keys, [])
        bare = FakePane()
        self.assertEqual(sag.answer(bare.read, bare.send, sag.Account(STARTED, EMAIL, "Acme Corp"),
                                    sleep=lambda s: None), sag.MISMATCH, "a recorded organisation the screen lacks")
        self.assertEqual(bare.keys, [])

    @mock.patch.object(sag, "CHOOSE_DONT_ASK_AGAIN", False)
    def test_an_organisation_that_changes_between_the_screens_stops_before_the_second_enter(self):
        for copy_org in ("Other Org", None):
            pane = FakePane(org="Acme Corp", four=True, copy_org=copy_org)
            self.assertEqual(pane.answer(), sag.MISMATCH, copy_org)
            self.assertEqual(pane.keys, ["Down", "Down", "Enter"], copy_org)
        pane = FakePane(copy_org="Acme Corp")
        self.assertEqual(pane.answer(), sag.MISMATCH, "an organisation that appears only on the second screen")
        self.assertEqual(pane.keys, ["Down", "Down", "Enter"])

    def test_the_three_row_form_without_an_organisation_needs_that_exact_pair(self):
        pane = FakePane()
        self.assertEqual(pane.answer(), sag.ANSWERED)
        self.assertEqual(sag.account_of(sag.parse(account_screen(started=STARTED))), sag.Account(STARTED, EMAIL, ""))
        self.assertIsNone(sag.account_of(sag.parse(copy_screen())), "the second screen names no start account")

    def test_a_lone_second_screen_never_gets_a_key(self):
        for org, caret in ((None, 1), ("Acme Corp", 1), (None, 0)):
            pane = FakePane(stage=sag.COPY, caret=caret, org=org)
            self.assertEqual(pane.answer(), sag.UNVERIFIED, (org, caret))
            self.assertEqual((pane.keys, pane.preds), ([], []), (org, caret))

    def test_a_first_enter_not_confirmed_sent_ends_the_flow_even_if_the_second_screen_follows(self):
        for reported, want in (("unknown", sag.UNCONFIRMED), ("not-sent", sag.UNVERIFIED)):
            pane = FakePane(caret=2)
            real = pane.send

            def send(p, pred, key, ans, r=reported, real=real):
                got = real(p, pred, key, ans)
                return r if key == "Enter" else got  # the key landed, but its sender could not confirm it
            self.assertEqual(sag.answer(pane.read, send, pane.account(), sleep=lambda s: None), want, reported)
            self.assertEqual((pane.keys, pane.stage), (["Enter"], sag.COPY), "no key to the second screen")

    def test_the_flow_stops_when_anything_but_its_second_screen_follows(self):
        cases = {
            "another dialog": lambda p: setattr(p, "text", lambda: "  Do you want to proceed?\n  ❯ 1. Yes\n  Enter to confirm"),
            "the first screen again": lambda p: setattr(p, "stage", sag.ACCOUNT),
            "another pane": lambda p: setattr(p, "pane", sag.Pane("%9", 4242, "claude")),
        }
        for name, change in cases.items():
            pane = FakePane(caret=2)
            real = pane.press
            pane.press = lambda key, real=real, change=change, p=pane: (real(key), change(p))[0]
            clock = iter(range(100))
            self.assertEqual(pane.answer(clock=lambda: next(clock), wait_s=3), sag.UNCONFIRMED, name)
            self.assertEqual(pane.keys, ["Enter"], name)

    def test_a_start_account_that_changes_between_the_read_and_the_enter_is_withheld(self):
        for when in ("before the recapture", "at the send"):
            pane = FakePane(caret=2, org="Acme Corp", four=True)
            other = account_screen(caret=2, org="Acme Corp", four=True, started="someone@example.net")
            if when == "at the send":
                pane.before_key = lambda p=pane, o=other: setattr(p, "text", lambda: o)
            else:
                reads = iter([pane.read(), (other, PANE)])
                pane.read = lambda r=reads: next(r)
            self.assertEqual(pane.answer(), sag.UNVERIFIED, when)
            self.assertEqual(pane.keys, [], when)

    def test_another_account_is_not_answered(self):
        pane = FakePane(email=OTHER)
        self.assertEqual((pane.answer(), pane.keys), (sag.MISMATCH, []))

    def test_a_selection_that_does_not_move_gets_no_enter(self):
        pane = FakePane(stuck=True)
        self.assertEqual(pane.answer(), sag.UNVERIFIED)
        self.assertEqual(pane.keys, ["Down", "Down"])
        self.assertEqual(pane.stage, sag.ACCOUNT)

    def test_a_key_outside_up_and_down_is_never_sent(self):
        pane = FakePane()
        with mock.patch.object(sag, "moves", lambda d, dont_ask=None: ["Escape"]):
            self.assertEqual(pane.answer(), sag.UNVERIFIED)
        self.assertEqual((pane.keys, pane.preds), ([], []))

    def test_a_move_the_sender_refused_stops_it(self):
        pane = FakePane()
        self.assertEqual(sag.answer(pane.read, lambda *a: "not-sent", pane.account(), sleep=lambda s: None), sag.UNVERIFIED)
        self.assertEqual(sag.answer(pane.read, lambda *a: "unknown", pane.account(), sleep=lambda s: None), sag.UNCONFIRMED)
        self.assertEqual(pane.keys, [])

    def test_an_enter_whose_fence_failed_or_is_unknown(self):
        pane = FakePane(caret=2)
        for got, want in (("not-sent", sag.UNVERIFIED), ("unknown", sag.UNCONFIRMED)):
            self.assertEqual(sag.answer(pane.read, lambda *a, g=got: g, pane.account(), sleep=lambda s: None), want)

    def test_the_screen_changing_between_the_read_and_a_key_withholds_that_key(self):
        changes = {
            "another account": lambda p: setattr(p, "email", OTHER),
            "the screen closed": lambda p: setattr(p, "stage", None),
            "the selection moved": lambda p: setattr(p, "caret", 0),
            "the process changed": lambda p: setattr(p, "pane", sag.Pane("%3", 9999, "claude")),
            "another program": lambda p: setattr(p, "pane", sag.Pane("%3", 4242, "zsh")),
        }
        for name, change in changes.items():
            pane = FakePane(caret=2)
            pane.before_key = lambda p=pane, c=change: c(p)
            got = pane.answer()
            self.assertIn(got, (sag.UNVERIFIED, sag.UNCONFIRMED), name)
            self.assertEqual(pane.keys, [], name)

    def test_an_arrow_is_withheld_once_the_screen_is_gone(self):
        pane = FakePane(caret=0)
        pane.before_key = lambda: setattr(pane, "stage", None)
        self.assertEqual((pane.answer(), pane.keys), (sag.UNVERIFIED, []))

    def test_a_screen_that_does_not_move_on_after_enter_is_unconfirmed(self):
        clock = iter(range(100))
        pane = FakePane(caret=2, inert_enter=True)
        self.assertEqual(pane.answer(clock=lambda: next(clock), wait_s=3), sag.UNCONFIRMED)
        self.assertEqual(pane.keys, ["Enter"])

    def test_a_back_step_after_the_last_enter_is_unconfirmed(self):
        pane = FakePane(caret=2)
        real = pane.press

        def back(key):
            on_copy = pane.stage == sag.COPY
            real(key)
            if key == "Enter" and on_copy:
                pane.stage, pane.caret = sag.ACCOUNT, 1
        pane.press = back
        self.assertEqual(pane.answer(), sag.UNCONFIRMED)

    def test_a_pane_replaced_after_the_enter_is_never_success(self):
        pane = FakePane(caret=2)
        real = pane.press
        pane.press = lambda key: (real(key), pane.stage is None and setattr(pane, "pane", sag.Pane("%3", 1, "zsh")))[0]
        self.assertEqual(pane.answer(), sag.UNCONFIRMED)

    def test_a_screen_with_no_single_selection_gets_no_key(self):
        two = account_screen().replace("  Change login", "❯ Change login")
        sent = []
        self.assertEqual(sag.answer(lambda: (two, PANE), lambda *a: sent.append(a) or "sent", sag.Account(ANOTHER, EMAIL)), sag.UNVERIFIED)
        self.assertEqual(sent, [])

    def test_a_capture_that_cannot_be_read_after_either_enter_is_never_success(self):
        for after, keys in ((1, ["Down", "Down", "Enter"]), (2, ["Down", "Down", "Enter", "Up", "Enter"])):
            for how in FAILED_READS:
                pane = FlakyPane(after, how)
                got = sag.answer(pane.read, pane.send, pane.account(), sleep=lambda s: None)
                self.assertEqual((got, pane.keys), (sag.UNCONFIRMED, keys), (after, how))

    def test_a_capture_lost_after_the_moves_gets_no_enter(self):
        pane = FakePane()
        reads = iter([pane.read()])
        got = sag.answer(lambda: next(reads, None), pane.send, pane.account(), sleep=lambda s: None)
        self.assertEqual((got, pane.keys), (sag.UNCONFIRMED, ["Down", "Down"]))

    def test_a_first_screen_that_vanishes_without_the_second_is_not_success(self):
        pane = FakePane(caret=2)
        real = pane.press
        pane.press = lambda key: (real(key), setattr(pane, "stage", None))[0]
        self.assertEqual((pane.answer(), pane.keys), (sag.UNCONFIRMED, ["Enter"]))

    def test_an_unreadable_first_look_sends_nothing(self):
        for how, read in FAILED_READS.items():
            sent = []
            self.assertEqual(sag.answer(read, lambda *a: sent.append(a) or "sent", sag.Account(STARTED, EMAIL)), sag.UNCONFIRMED, how)
            self.assertEqual(sent, [])
        self.assertEqual(sag.answer(lambda: ("text", "not a pane"), None, sag.Account(STARTED, EMAIL)), sag.UNCONFIRMED)

    def test_nothing_on_screen(self):
        self.assertEqual(sag.answer(lambda: (IDLE, PANE), None, sag.Account(STARTED, EMAIL)), sag.NOT_SHOWN)


FAKE_TMUX = REPO / "tests" / "_helpers" / "fake_tmux.py"
IDLE_ROWS = IDLE.splitlines()
DIALOG_ROWS = account_screen().splitlines()
SWITCH_ROWS = ["  Switch model?", "", "  ❯ 1. Yes, switch to Opus 5.5", "    2. No, go back"]


class SendBoundary(unittest.TestCase):
    """Every sender's keys pass src/tmux-pane-keys.sh; its composed server command is run by a stand-in
    tmux whose if-shell decisions are the tmux-format evaluator's. The screen may change after the
    caller's read (`on_claim`): the check is the server's, at delivery."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        self.sock = str(self.dir / "sock")
        self.state = self.dir / "state.json"
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "tmux").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_TMUX}" "$@"\n')
        (self.bin / "tmux").chmod(0o755)
        self.env = {**os.environ, "FAKE_TMUX_STATE": str(self.state),
                    "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"}

    def screen(self, rows, on_claim=None):
        self.state.write_text(json.dumps({"lines": rows, "vars": {**pane_vars(PANE), "cursor_x": "2", "cursor_y": "0"}, "sent": [],
                                          **({"on_claim": {"lines": on_claim}} if on_claim else {})}))

    def sent(self):
        return json.loads(self.state.read_text())["sent"]

    def run_argv(self, argv):
        return subprocess.run(argv, env=self.env, capture_output=True, text=True, timeout=60)

    def builders(self):
        """Each sender's argv shape: the bare send (wedge card, recovery executor, notifiers, picker,
        probe), the pid-bound send (codex pickup), the fenced send (Stop, account move) and a fenced
        action that types (the package's launcher)."""
        k = tmux_pane_keys
        return {
            "bare Escape": lambda: k.argv(self.sock, "%3", "Escape"),
            "bare Enter": lambda: k.argv(self.sock, "%3", "Enter"),
            "bare C-m": lambda: k.argv(self.sock, "%3", "C-m"),
            "text then Enter": lambda: k.argv(self.sock, "%3", "/schedule-crons", "Enter"),
            "literal carriage return": lambda: k.argv(self.sock, "%3", "-l", "x\r"),
            "pid-bound C-m": lambda: k.argv(self.sock, "%3", "C-m", expected_pid=4242),
            "fenced Escape": lambda: k.fence_keys_argv(self.sock, "%3", "#{==:#{pane_pid},4242}", "Escape"),
            "fenced action typing": lambda: k.fence_argv(self.sock, "%3", "#{==:#{pane_pid},4242}",
                                                         "send-keys -t %3 /exit Enter"),
        }

    def test_no_confirm_or_cancel_key_reaches_the_account_screen_from_any_sender(self):
        for name, build in self.builders().items():
            for when, (rows, later) in {"drawn": (DIALOG_ROWS, None), "drawn after the read": (IDLE_ROWS, DIALOG_ROWS),
                                         "copy screen": (copy_screen().splitlines(), None),
                                         "continue screen": (continue_screen().splitlines(), None)}.items():
                self.screen(rows, later)
                r = self.run_argv(build())
                self.assertNotEqual(r.returncode, 0, (name, when, r.stderr))
                self.assertEqual(self.sent(), [], (name, when))

    def test_the_same_senders_still_deliver_on_any_other_screen(self):
        for name, build in self.builders().items():
            self.screen(IDLE_ROWS)
            r = self.run_argv(build())
            self.assertEqual(r.returncode, 0, (name, r.stderr))
            self.assertEqual(len(self.sent()), 1, name)

    def test_keys_that_answer_nothing_are_not_held_by_the_screen(self):
        self.screen(DIALOG_ROWS)
        self.assertEqual(self.run_argv(tmux_pane_keys.argv(self.sock, "%3", "-l", "typed")).returncode, 0)
        self.assertEqual(self.sent(), [["-l", "typed"]])

    def test_only_a_bound_answer_may_press_enter_on_it(self):
        d = sag.parse(account_screen(caret=2))
        fence = sag.enter_fence(replace(PANE, drawn=(0, 2, 0, 40, 120)), d, 2)
        self.screen(account_screen(caret=2).splitlines())
        r = self.run_argv(tmux_pane_keys.fence_keys_argv(self.sock, "%3", fence, "Enter", account_answer=True))
        self.assertEqual((r.returncode, self.sent()), (0, [["Enter"]]), r.stderr)
        self.screen(IDLE_ROWS)
        r = self.run_argv(tmux_pane_keys.fence_keys_argv(self.sock, "%3", "#{==:#{pane_pid},4242}", "Enter",
                                                         account_answer=True))
        self.assertEqual((r.returncode, self.sent()), (1, []), "the sender itself requires the screen")
        for keys in (["Escape"], ["Enter", "Enter"], ["C-m"]):
            self.screen(account_screen(caret=2).splitlines())
            r = self.run_argv(tmux_pane_keys.fence_keys_argv(self.sock, "%3", fence, *keys, account_answer=True))
            self.assertEqual((r.returncode, self.sent()), (2, []), keys)
        self.screen(account_screen(caret=1).splitlines())
        r = self.run_argv(tmux_pane_keys.fence_keys_argv(self.sock, "%3", fence, "Enter", account_answer=True))
        self.assertEqual((r.returncode, self.sent()), (1, []), "the selected row moved: withheld")

    SPELLINGS = ("escape", "ESCAPE", "Escape", "^[", "c-[", "C-[", "enter", "ENTER", "^M", "^m", "C-M", "c-m",
                 "kpenter", "KPEnter", "^C", "C-c", "C-d", "^J", "C-j", "M-Enter", "m-escape", "S-Enter", "0x1b",
                 "0X0d", "Space", "Tab", "F1", "Esc", "continue")

    def test_every_spelling_of_a_confirm_or_cancel_key_is_withheld(self):
        k = tmux_pane_keys
        shapes = [[s] for s in self.SPELLINGS] + [["-H", "1b"], ["-H", "0d"], ["-l", "\x1b"], ["-l", "x\r"],
                                                  ["-N", "2", "escape"], ["-K", "Escape"], ["-X", "cancel"],
                                                  ["-F", "#{e|:x}"]]
        for keys in shapes:
            for rows, later in ((DIALOG_ROWS, None), (IDLE_ROWS, DIALOG_ROWS)):
                self.screen(rows, later)
                r = self.run_argv(k.argv(self.sock, "%3", *keys))
                self.assertNotEqual(r.returncode, 0, (keys, r.stderr))
                self.assertEqual(self.sent(), [], keys)
            self.screen(IDLE_ROWS)
            self.assertEqual(self.run_argv(k.argv(self.sock, "%3", *keys)).returncode, 0, keys)
        self.screen(IDLE_ROWS)
        r = self.run_argv(k.argv(self.sock, "%3", "-Z", "x"))      # no option of tmux: refused on any screen
        self.assertEqual((r.returncode, self.sent()), (2, []), r.stderr)

    def test_the_key_reading_follows_tmux_and_fails_closed(self):
        from pane_key_policy import key_needs_guard, send_needs_guard
        for key in self.SPELLINGS + ("\x1b", "x\x03", "\x7f"):
            self.assertTrue(key_needs_guard(key), repr(key))
        for key in ("Up", "down", "LEFT", "Right", "BSpace", "Home", "End", "PgUp", "NPage", "DC", "x", "1",
                    "/schedule-crons", "[watcher-ping]", "a b", "^", "C-", "--x"):
            self.assertFalse(key_needs_guard(key), repr(key))
        self.assertFalse(send_needs_guard(["-l", "--", "plain text"]))
        self.assertFalse(send_needs_guard(["-N", "3", "BSpace"]))
        self.assertFalse(send_needs_guard(["-N3", "BSpace"]))
        self.assertFalse(send_needs_guard(["-lN", "2", "typed"]))
        for key in ("Enter;", "Escape;", "C-m;"):   # the sender drops a last ';', as tmux does
            self.assertTrue(send_needs_guard([key]), key)
        for key in ("Up;", "Enter;;", ";" * 5000):
            self.assertFalse(send_needs_guard([key]), key[:9])
        self.assertFalse(send_needs_guard(["-l", "--", "Enter;"]))
        for args in (["-N"], ["-N", "x", "Up"], ["-Nx", "Up"], ["-l", "a\nb"], ["-R"], ["-M"], ["-c", "c", "x"],
                     ["-t", "%1", "x"], ["-", "Enter"]):
            self.assertTrue(send_needs_guard(args), args)

    def test_the_sender_decides_which_sends_carry_the_condition(self):
        g = tmux_pane_keys.screen_guard
        shown = tmux_pane_keys.ACCOUNT_SCREEN_SHOWN
        self.assertEqual(g(["-t", "%3", "--fence", "P", "send-keys -t %3 Enter"]), (shown, ""))
        self.assertEqual(g(["-t", "%3", "--fence", "P", "send -t %3 Enter"]), (shown, ""))
        self.assertEqual(g(["-t", "%3", "--fence", "P", "respawn-pane -k -t %3"]), (shown, ""), "unknown: guarded")
        self.assertEqual(g(["-t", "%3", "--fence", "P", "kill-session -t '$1'"]), ("", ""))
        self.assertEqual(g(["-t", "%3", "--", "-l", "text"]), ("", ""))
        self.assertEqual(g(["--account-answer", "-t", "%3", "--fence-keys", "P", "--", "Enter"]), ("", shown))
        self.assertIsNone(g(["--account-answer", "-t", "%3", "--", "Enter"]))
        with mock.patch.object(tmux_pane_keys, "prepare_guard", side_effect=AssertionError("no guard taken")):
            self.assertEqual(tmux_pane_keys._run_guarded(self.sock, ["--account-answer", "--fence-keys", "P",
                                                                      "--", "Escape"]), 2)

    def test_the_monitors_own_sender_withholds_escape_from_the_screen(self):
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: "%3"):
            for rows, later, want in ((DIALOG_ROWS, None, False), (IDLE_ROWS, DIALOG_ROWS, False), (IDLE_ROWS, None, True)):
                self.screen(rows, later)
                self.assertEqual(M.send_keys(self.sock, "sutando-core", "Escape"), want)
                self.assertEqual(bool(self.sent()), want)

    def test_the_model_switch_helpers_cancel_and_confirm_are_withheld(self):
        observe = REPO / "skills" / "model-switch" / "scripts" / "pane-observe.sh"
        for mode in (["--cancel", "--model", "opus"], ["--wait", "--baseline", "0", "--timeout", "1", "--answer-enter", "--model", "opus"]):
            for rows, later in ((DIALOG_ROWS, None), (SWITCH_ROWS, DIALOG_ROWS), (IDLE_ROWS, None)):
                self.screen(rows, later)
                r = self.run_argv(["bash", str(observe), "sutando-core", "--socket", self.sock, *mode])
                self.assertNotEqual(r.returncode, 0, (mode, r.stdout, r.stderr))
                self.assertEqual(self.sent(), [], mode)
        self.screen(SWITCH_ROWS)  # the same call does reach the sender: not a vacuous refusal
        r = self.run_argv(["bash", str(observe), "sutando-core", "--socket", self.sock, "--model", "opus", "--cancel"])
        self.assertEqual((r.returncode, r.stdout.strip(), self.sent()), (0, "CANCELLED", [["Escape"]]), r.stderr)

    def test_the_stop_path_never_picks_the_account_screen(self):
        spec = importlib.util.spec_from_file_location(
            "stop_interrupt_t", REPO / "skills" / "agent-activity" / "scripts" / "stop_interrupt.py")
        si = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(si)
        turn = {"tasks": ["task-1"]}
        for screen in (account_screen(), copy_screen(), continue_screen()):
            self.assertFalse(si.live_dialog(screen))
            send, why = si.decide("task-1", turn=turn, pane_text=screen)
            self.assertFalse(send)
            self.assertIn("Escape would close Claude Code", why)
        self.assertTrue(si.live_dialog("  Do you want to proceed?\n  ❯ 1. Yes\n  Enter to confirm"))


class Record(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws, self.folder = Path(td.name) / "ws", Path(td.name) / "claude"
        (self.ws / "results").mkdir(parents=True)
        self.folder.mkdir()
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT}))
        self.key = account_digest(ACCT)
        signins._write_index(self.ws, {self.key: {"label": f"{EMAIL} · Example", "account": ACCT, "at": 1}})

    def test_the_record_keeps_identifiers_only_bounded(self):
        self.assertTrue(signin_moves.record(self.ws, self.folder, self.key, signin_moves.AUTO, now=1000))
        data = json.loads((self.ws / "state" / "claude-signin-moves.json").read_text())
        self.assertEqual(data, {"v": 1, "pairs": [], "folders": {signin_moves.folder_key(self.folder):
                                                    {"to": self.key, "at": 1000, "by": "auto"}}})
        for i in range(signin_moves.MAX_FOLDERS + 3):
            signin_moves.record(self.ws, self.folder / str(i), self.key, signin_moves.TAP, now=2000 + i)
        kept = signin_moves.read(self.ws)
        self.assertEqual(len(kept), signin_moves.MAX_FOLDERS)
        self.assertNotIn(signin_moves.folder_key(self.folder), kept, "the oldest goes first")
        self.assertFalse(signin_moves.record(self.ws, self.folder, "not-a-key", "tap"))
        self.assertFalse(signin_moves.record(self.ws, self.folder, self.key, "tap", now=-5))
        self.assertFalse(signin_moves.record(self.ws, None, self.key, "tap"))
        self.assertFalse(signin_moves.record(self.ws, self.folder, self.key, "elsewhere"))

    def test_the_expected_account_and_each_reason_there_is_none(self):
        now = 10_000_000.0
        self.assertEqual(signin_moves.expected(self.ws, None, now)["why"], "no-folder")
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now)["why"], "no-record")
        signin_moves.record(self.ws, self.folder, self.key, signin_moves.TAP, now=now - 3 * 24 * 3600)
        got = signin_moves.expected(self.ws, self.folder, now)
        self.assertEqual((got["status"], got["email"], got["label"], got["by"]),
                         ("expected", EMAIL, f"{EMAIL} · Example", "tap"))
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now + signin_moves.HONOUR_S)["why"], "stale")
        signins._write_index(self.ws, {})
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now)["why"], "unsaved")
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": {**ACCT, "accountUuid": "x"}}))
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now)["why"], "moved")
        (self.ws / "state" / "claude-signin-moves.json").write_text('{"v": 2}')
        self.assertEqual(signin_moves.read(self.ws), {})

    def test_a_record_is_voided_once_the_folder_is_seen_elsewhere_or_changed_since(self):
        import core_limit_hold as clh
        now = 10_000_000.0
        changes = self.ws / "state" / clh.SWITCH_FILE
        for since, want in ((now - 3600 + 5, "expected"), (now - 3600 + signin_moves.OBSERVED_S + 1, "changed-since")):
            signin_moves.record(self.ws, self.folder, self.key, signin_moves.AUTO, now=now - 3600)
            changes.write_text(json.dumps({clh._folder_key(self.folder): {"account": "x", "gen": 3, "since": since}}))
            got = signin_moves.expected(self.ws, self.folder, now)
            self.assertEqual(got.get("status") if want == "expected" else got.get("why"), want)
        self.assertEqual(signin_moves.read(self.ws), {}, "a change after the move voids the record")
        self.assertIsNone(clh.last_signin_change(self.ws, None))
        changes.write_text("[]")
        self.assertIsNone(clh.last_signin_change(self.ws, self.folder))
        changes.unlink()
        self.assertIsNone(clh.last_signin_change(self.ws, self.folder))
        signin_moves.record(self.ws, self.folder, self.key, signin_moves.TAP, now=now)
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": {**ACCT, "accountUuid": "y"}}))
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now)["why"], "moved")
        self.assertEqual(signin_moves.read(self.ws), {}, "seen on another account: voided, so coming back does not revive it")
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT}))
        self.assertEqual(signin_moves.expected(self.ws, self.folder, now)["why"], "no-record")
        self.assertFalse(signin_moves.void(self.ws, self.folder))

    def test_the_owners_pairs_are_kept_exactly_and_bounded(self):
        self.assertFalse(signin_moves.approved(self.ws, STARTED, EMAIL, ""))
        self.assertTrue(signin_moves.approve_pair(self.ws, STARTED, EMAIL, "", now=10))
        self.assertTrue(signin_moves.approved(self.ws, STARTED, "USER@example.com", ""), "the address without case")
        self.assertFalse(signin_moves.approved(self.ws, STARTED, EMAIL, "Acme"), "a pair without an organisation is not one with")
        self.assertTrue(signin_moves.approve_pair(self.ws, STARTED, EMAIL, "Acme", now=11))
        self.assertTrue(signin_moves.approved(self.ws, STARTED, EMAIL, "Acme"))
        self.assertFalse(signin_moves.approved(self.ws, STARTED, EMAIL, "acme"), "the organisation exactly")
        self.assertFalse(signin_moves.approved(self.ws, "other@example.com", EMAIL, "Acme"))
        signin_moves.record(self.ws, self.folder, self.key, signin_moves.TAP, now=12)
        self.assertEqual(len(signin_moves.pairs(self.ws)), 2, "a move keeps the pairs")
        for bad in ((None, EMAIL, ""), ("", EMAIL, ""), (STARTED, "no-address", ""), (STARTED, EMAIL, "x\ny")):
            self.assertFalse(signin_moves.approve_pair(self.ws, *bad), bad)
        for i in range(signin_moves.MAX_PAIRS + 3):
            signin_moves.approve_pair(self.ws, f"s{i}@example.com", EMAIL, "", now=100 + i)
        self.assertEqual(len(signin_moves.pairs(self.ws)), signin_moves.MAX_PAIRS)
        self.assertFalse(signin_moves.approved(self.ws, STARTED, EMAIL, ""), "the oldest goes first")
        signin_moves.void(self.ws, self.folder)
        self.assertEqual(len(signin_moves.pairs(self.ws)), signin_moves.MAX_PAIRS, "voiding a move keeps the pairs")

    def max_pair(self, i):
        n = signin_moves.PAIR_TEXT_MAX
        return (f"s{i:02d}" + "x" * (n - 3), f"d{i:02d}@" + "y" * (n - 4), "o" * n)

    def test_at_the_byte_budget_every_save_reported_reads_back_and_no_move_is_lost(self):
        moves = {}
        for i in range(signin_moves.MAX_FOLDERS):
            self.assertTrue(signin_moves.record(self.ws, self.folder / str(i), self.key, signin_moves.TAP, now=1000 + i))
        moves = signin_moves.read(self.ws)
        path = self.ws / "state" / "claude-signin-moves.json"
        for i in range(signin_moves.MAX_PAIRS):
            pair = self.max_pair(i)
            self.assertTrue(signin_moves.approve_pair(self.ws, *pair, now=2000 + i), i)
            self.assertTrue(signin_moves.approved(self.ws, *pair), f"save {i} reported and read back")
            self.assertLessEqual(path.stat().st_size, signin_moves.MAX_BYTES)
            self.assertEqual(signin_moves.read(self.ws), moves, "no move record is dropped for pairs")
        kept = signin_moves.pairs(self.ws)
        self.assertLess(len(kept), signin_moves.MAX_PAIRS, "the budget, not the count, bounds these")
        self.assertEqual([p["at"] for p in kept], sorted(p["at"] for p in kept))
        self.assertFalse(signin_moves.approved(self.ws, *self.max_pair(0)), "the oldest gave way first")
        self.assertTrue(signin_moves.record(self.ws, self.folder / "0", self.key, signin_moves.AUTO, now=3000))
        self.assertEqual(len(signin_moves.read(self.ws)), signin_moves.MAX_FOLDERS, "a move still saves when full")

    def test_a_save_that_would_not_read_back_reports_false_and_changes_nothing(self):
        signin_moves.record(self.ws, self.folder, self.key, signin_moves.TAP, now=1000)
        self.assertTrue(signin_moves.approve_pair(self.ws, STARTED, EMAIL, "", now=1001))
        path = self.ws / "state" / "claude-signin-moves.json"
        before = path.read_bytes()
        with mock.patch.object(signin_moves, "MAX_BYTES", len(before) + 10):
            self.assertFalse(signin_moves.approve_pair(self.ws, *self.max_pair(0), now=1002),
                             "the new pair cannot fit even alone beside the moves")
            self.assertEqual(path.read_bytes(), before, "previous content, moves included, untouched")
        with mock.patch.object(signin_moves, "MAX_BYTES", 40):
            self.assertFalse(signin_moves.record(self.ws, self.folder / "x", self.key, signin_moves.TAP, now=1003))
        self.assertEqual(path.read_bytes(), before)
        with mock.patch.object(signin_moves, "_pairs", lambda data: []):
            self.assertFalse(signin_moves.approve_pair(self.ws, "a@example.com", EMAIL, "", now=1004),
                             "bytes that would not read back as written are never written")
        self.assertEqual(path.read_bytes(), before)

    def test_a_corrupt_record_approves_nothing(self):
        path = self.ws / "state" / "claude-signin-moves.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        for text in ("{not json", '{"v": 1, "pairs": "x"}', '{"v": 1, "pairs": [{"start": 1}]}', '{"v": 2, "pairs": []}',
                     json.dumps({"v": 1, "pairs": [{"start": STARTED, "dest": EMAIL, "org": "", "at": True}]})):
            path.write_text(text)
            self.assertFalse(signin_moves.approved(self.ws, STARTED, EMAIL, ""), text)
        with mock.patch.object(signin_moves, "_write", side_effect=OSError("disk")):
            self.assertFalse(signin_moves.approve_pair(self.ws, STARTED, EMAIL, ""))

    def test_an_oversized_record_is_not_parsed(self):
        path = self.ws / "state" / "claude-signin-moves.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"v": 1, "folders": {}, "pad": "x" * signin_moves.MAX_BYTES}))
        with mock.patch.object(json, "loads", side_effect=AssertionError("parsed")):
            self.assertEqual(signin_moves.read(self.ws), {})

    def test_note_logs_every_event_and_tells_the_owner_once_per_switch(self):
        ref = "f:k:1"
        self.assertTrue(sag.note(self.ws, ref, "core", sag.ANSWERED, "the label", now=100)["told"])
        self.assertFalse(sag.note(self.ws, ref, "sutando-worker-a", sag.ANSWERED, "the label", now=101)["told"])
        self.assertFalse(sag.note(self.ws, ref, "core", sag.MISMATCH, "the label", now=102)["told"])
        sag.note(self.ws, ref, "sutando-worker-b", "carded", "the label", now=103)
        told = list((self.ws / "results").glob("proactive-*.txt"))
        self.assertEqual(len(told), 1)
        self.assertTrue(told[0].read_text().startswith("[dm-only]\n"))
        log = [json.loads(ln) for ln in (self.ws / "logs" / "account-move.log").read_text().splitlines()]
        self.assertEqual([(r["seat"], r["expected"], r["outcome"]) for r in log],
                         [("core", "the label", "answered"), ("sutando-worker-a", "the label", "answered"),
                          ("core", "the label", sag.MISMATCH), ("sutando-worker-b", "the label", "carded")])
        self.assertTrue(sag.carded(self.ws, ref, "sutando-worker-b"))
        self.assertFalse(sag.carded(self.ws, ref, "core"))
        for i in range(sag.MAX_SWITCHES + 2):
            sag.note(self.ws, f"r{i}", "core", "carded", now=200 + i)
        self.assertEqual(len(sag._read(self.ws)), sag.MAX_SWITCHES)
        self.assertFalse(sag.note(self.ws, "", "core", sag.ANSWERED)["told"], "no switch: logged, not told")

    def test_a_record_or_log_that_cannot_be_written_stops_nothing(self):
        (self.ws / "logs").mkdir()
        (self.ws / "logs" / "account-move.log").mkdir()
        (self.ws / "state").mkdir(exist_ok=True)
        (self.ws / "state" / "session-account-answers.json").mkdir()
        self.assertEqual(sag.note(self.ws, "r", "core", sag.ANSWERED, "L"), {"told": False, "logged": False})


class EscapeNeverReachesIt(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        (self.ws / "state").mkdir()
        self.sent = []

    def target(self, pane, seat=None, answer=None):
        return ra.Target(self.ws, "/tmp/none.sock", "sutando-core", seat=seat, send_key=lambda k: self.sent.append(k) or True,
                         retry_cmd=["true"], read_pane=lambda: pane, answer_account=answer)

    def test_escape_and_retry_is_refused_on_either_screen(self):
        for pane in (account_screen(), copy_screen(), continue_screen()):
            got = ra._execute(recovery.ESCAPE_PROMPT, None, None, self.target(pane), mock.Mock(), time.time(), [])
            self.assertEqual(got[:2], ("refused", ra.ACCOUNT_SCREEN))
        self.assertEqual(self.sent, [])
        got = ra._execute(recovery.ESCAPE_PROMPT, None, None, self.target(IDLE), mock.Mock(), time.time(), [])
        self.assertEqual((got[0], self.sent), ("done", ["Escape"]))

    def test_a_pane_that_cannot_be_read_gets_no_escape(self):
        for how, read in {"none": lambda: None, "empty": lambda: "  \n", "raises": _boom}.items():
            t = ra.Target(self.ws, "/tmp/none.sock", "sutando-core", send_key=lambda k: self.sent.append(k) or True,
                          read_pane=read)
            got = ra._execute(recovery.ESCAPE_PROMPT, None, None, t, mock.Mock(), time.time(), [])
            self.assertEqual(got[0], "refused", how)
        self.assertEqual(self.sent, [])

    def test_a_workers_retry_now_sends_no_escape_to_it_and_keeps_its_hold(self):
        import core_limit_hold as clh
        with mock.patch.object(clh, "active_hold", lambda *a, **k: {"source": "pane"}), \
                mock.patch.object(clh, "clear") as clear:
            got = ra._execute(recovery.RETRY_NOW, None, None, self.target(account_screen(), seat="w"),
                              mock.Mock(), time.time(), [])
        self.assertEqual(got[:2], ("refused", ra.ACCOUNT_SCREEN))
        self.assertEqual((self.sent, clear.call_count), ([], 0))

    def test_its_card_offers_only_the_verified_answer_and_the_record_no_escape(self):
        self.assertEqual(ra.card_controls(self.ws, "claude", seat=False, kind=sag.KIND, prompt=account_screen(),
                                          limit=False),
                         [recovery.CONTINUE_ACCOUNT_ALWAYS, recovery.CONTINUE_ACCOUNT, recovery.LEAVE_ACCOUNT])
        self.assertEqual(ra.card_controls(self.ws, "codex", seat=True, kind=sag.KIND, prompt="", limit=False), [])
        sup = {"state": "blocked-human", "kind": sag.KIND, "prompt": account_screen()}
        rec = crs.derive(sup, None, None, None, None, now=1000.0, runtime="claude")
        self.assertEqual(rec["state"], "blocked_prompt")
        self.assertNotIn("escape_prompt", rec["actions"])
        other = crs.derive({**sup, "kind": "unknown"}, None, None, None, None, now=1000.0, runtime="claude")
        self.assertIn("escape_prompt", other["actions"])
        self.assertEqual(crs.parse_action_id(recovery.CONTINUE_ACCOUNT, "claude"), (recovery.CONTINUE_ACCOUNT, None))
        self.assertIsNone(crs.parse_action_id(recovery.CONTINUE_ACCOUNT, "codex"))
        self.assertEqual([recovery.label(a) for a in (recovery.CONTINUE_ACCOUNT_ALWAYS, recovery.CONTINUE_ACCOUNT,
                                                      recovery.LEAVE_ACCOUNT)],
                         ["Continue, and don't ask again", "Continue this once", "Leave it"])

    def test_the_cards_button_runs_the_same_verified_answer(self):
        asked = []
        req = mock.Mock(subject={"account_email": EMAIL, "account_ref": "r", "account_start": STARTED,
                                 "account_org": "Acme", "account_paired": True})
        for got, outcome in ((sag.ANSWERED, "done"), (sag.MISMATCH, "refused"), (sag.UNVERIFIED, "failed")):
            t = self.target(account_screen(), answer=lambda a, d, g=got: asked.append((a, d)) or g)
            self.assertEqual(ra._execute(recovery.CONTINUE_ACCOUNT, None, req, t, mock.Mock(), 1.0, [])[0], outcome)
        self.assertEqual(asked, [(sag.Account(STARTED, EMAIL, "Acme"), False)] * 3, "this once: the copy row")
        for saved, said in ((True, "continues on user@example.com (Acme) without asking"),
                            (False, "This pair could not be remembered, so the next session that asks will ask you again.")):
            approved, asked = [], []
            t = self.target(account_screen(), answer=lambda a, d: asked.append((a, d)) or sag.ANSWERED)
            t.approve_pair = lambda a, s=saved: approved.append(a) or s
            got = ra._execute(recovery.CONTINUE_ACCOUNT_ALWAYS, None, req, t, mock.Mock(), 1.0, [])
            self.assertEqual((got[0], approved), ("done", [sag.Account(STARTED, EMAIL, "Acme")]))
            self.assertEqual(asked, [(sag.Account(STARTED, EMAIL, "Acme"), True)], "the screen's own row, where drawn")
            self.assertIn(said, got[2])
        once = []
        t = self.target(account_screen(), answer=lambda a, d: sag.ANSWERED)
        t.approve_pair = lambda a: once.append(a) or True
        self.assertEqual(ra._execute(recovery.CONTINUE_ACCOUNT, None, req, t, mock.Mock(), 1.0, [])[0], "done")
        self.assertEqual(once, [], "this once keeps no consent")
        left = ra._execute(recovery.LEAVE_ACCOUNT, None, req, self.target(account_screen(), answer=lambda a, d: asked.append(a)),
                           mock.Mock(), 1.0, [])
        self.assertEqual((left[0], left[1], len(asked)), ("refused", ra.LEFT, 1), "Leave it presses nothing")
        for verb in (recovery.CONTINUE_ACCOUNT, recovery.CONTINUE_ACCOUNT_ALWAYS):
            for lone in (FakePane(stage=sag.COPY, caret=1, org="Acme"), FakePane(stage=sag.CONTINUE_AS, caret=1)):
                t = self.target(lone.text(), answer=lambda a, d, p=lone: sag.answer(p.read, p.send, a, dont_ask=d,
                                                                                     sleep=lambda s: None))
                t.approve_pair = lambda a: True
                got = ra._execute(verb, None, req, t, mock.Mock(), 1.0, [])
                self.assertEqual((got[0], lone.keys), ("failed", []), "a lone second screen: the owner answers it there")
        unpaired = mock.Mock(subject={"account_email": EMAIL, "account_paired": False})
        self.assertEqual(ra._execute(recovery.CONTINUE_ACCOUNT, None, unpaired, self.target(""), mock.Mock(), 1.0, [])[0],
                         "refused")
        no_email = ra._execute(recovery.CONTINUE_ACCOUNT, None, mock.Mock(subject={}), self.target(""), mock.Mock(), 1.0, [])
        self.assertEqual(no_email[0], "refused")
        log = (self.ws / "logs" / "account-move.log").read_text()
        self.assertIn('"by": "owner"', log)

    def test_the_cards_dont_ask_again_button_drives_the_real_fourth_row_end_to_end(self):
        copy, fourth = ["Down", "Down", "Enter", "Up", "Enter"], ["Down", "Down", "Down", "Enter", "Up", "Enter"]
        for org, verb, keys in ((None, recovery.CONTINUE_ACCOUNT_ALWAYS, fourth), (None, recovery.CONTINUE_ACCOUNT, copy),
                                ("Acme Corp", recovery.CONTINUE_ACCOUNT_ALWAYS, copy),
                                ("Acme Corp", recovery.CONTINUE_ACCOUNT, copy)):
            req = mock.Mock(subject={"account_email": EMAIL, "account_ref": "r", "account_start": STARTED,
                                     "account_org": org or "", "account_paired": True})
            pane = FakePane(org=org, four=True)
            t = self.target(pane.text(), answer=lambda a, d, p=pane: sag.answer(p.read, p.send, a, dont_ask=d,
                                                                                 sleep=lambda s: None))
            t.approve_pair = lambda a: True
            got = ra._execute(verb, None, req, t, mock.Mock(), 1.0, [])
            self.assertEqual((got[0], pane.keys), ("done", keys), verb)

    def test_a_refusal_on_the_second_screen_is_told_as_partly_carried_out(self):
        pane, trace = FakePane(four=True), []

        def send(at, pred, key, answer):
            return "not-sent" if pane.stage == sag.CONTINUE_AS else pane.send(at, pred, key, answer)

        def answer(account, dont_ask):
            return sag.answer(pane.read, send, account, dont_ask=dont_ask, sleep=lambda s: None, trace=trace)

        req = mock.Mock(subject={"account_email": EMAIL, "account_ref": "r", "account_start": STARTED,
                                 "account_org": "", "account_paired": True})
        t = self.target(pane.text(), answer=answer)
        t.approve_pair, t.answer_trace = lambda a: True, lambda: list(trace)
        got = ra._execute(recovery.CONTINUE_ACCOUNT_ALWAYS, None, req, t, mock.Mock(), 1.0, [])
        self.assertEqual((got[0], pane.stage, pane.keys.count("Enter")), ("failed", sag.CONTINUE_AS, 1))
        self.assertIn("first question was answered", got[2])
        self.assertIn("may still be stopped", got[2])
        for untrue in ("NOT carried out", "Enter was not pressed", "nothing was sent"):
            self.assertNotIn(untrue, got[2])

    def test_a_card_answer_that_did_not_go_through_says_so(self):
        for outcome, said in ((sag.UNVERIFIED, "NOT carried out"), (sag.MISMATCH, "NOT carried out"),
                              (sag.UNCONFIRMED, "may still be stopped"), (sag.NOT_SHOWN, "nothing was sent")):
            req = mock.Mock(subject={"account_email": EMAIL, "account_ref": "r", "account_start": STARTED,
                                     "account_org": "", "account_paired": True})
            t = self.target(account_screen(), answer=lambda a, d, o=outcome: o)
            t.approve_pair = lambda a: True
            got = ra._execute(recovery.CONTINUE_ACCOUNT_ALWAYS, None, req, t, mock.Mock(), 1.0, [])
            self.assertIn(said, got[2], outcome)
            self.assertEqual("still stopped" in got[2], outcome in (sag.UNVERIFIED, sag.MISMATCH), outcome)


class MonitorHook(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.lookups, self.answers, self.pairs = [], [], []
        self.info = {"status": "expected", "email": EMAIL, "label": f"{EMAIL} · Example", "ref": "f:k:1",
                     "approved": True}
        self.outcome = sag.ANSWERED

    def lookup(self, script, ws, seat, account=None):
        self.pairs.append(account)
        self.lookups.append(seat)
        return {"approved": True, **self.info} if self.info.get("status") == "expected" else dict(self.info)

    def answer(self, socket, session, account, **kw):
        self.answers.append((session, account.email))
        return self.outcome

    def step(self, memo=None, prompt=None, seat="", enabled=True, kind=sag.KIND, runtime="claude"):
        return M.account_dialog_step(memo or {}, self.ws, "x", "/tmp/none.sock", "sutando-worker-a" if seat else
                                     "sutando-core", seat, runtime, "blocked-human", kind,
                                     prompt or account_screen(), enabled, lookup=self.lookup, answer=self.answer)

    def test_the_expected_account_is_answered_once_per_screen(self):
        acted, memo, card = self.step(seat="w-a")
        self.assertTrue(acted)
        self.assertEqual((self.lookups, self.answers), (["sutando-worker-a"], [("sutando-worker-a", EMAIL)]))
        again = self.step(memo)
        self.assertFalse(again[0])
        self.assertEqual(len(self.answers), 1, "one try per screen, then the card")

    def test_refusals_lead_to_the_card_with_plain_reasons(self):
        self.info = {"status": "expected", "email": OTHER, "label": "Other", "ref": "f:k:2"}
        acted, memo, card = self.step()
        self.assertEqual((acted, self.answers, card["why"], card["email"]), (False, [], sag.MISMATCH, EMAIL))
        self.assertIn("Other, not user@example.com", M.account_card_copy(card)[1])
        self.info = {"status": "none", "why": "no-record"}
        _, _, card = self.step()
        self.assertIn("no current record", M.account_card_copy(card)[1])
        _, _, card = self.step(enabled=False)
        self.assertEqual(card["why"], "off")
        _, _, card = self.step(prompt=account_screen().replace("Enter to confirm", ""))
        self.assertEqual(card["why"], "unreadable")
        self.info = {"status": "expected", "email": EMAIL, "label": "L", "ref": "r"}
        self.outcome = sag.UNVERIFIED
        acted, _, card = self.step()
        self.assertEqual((acted, card["why"]), (False, sag.UNVERIFIED))
        title, body = M.account_card_copy(card)
        self.assertIn("never pressed", body)
        self.assertNotIn("sutando", body.lower())

    def test_the_monitor_answers_a_screen_whose_dont_ask_row_is_wrapped_at_80_columns(self):
        start, dest = "first.middle.lastname@example.com", "second.account.name@example.org"
        pane = FakePane(email=dest, four=True)
        whole = pane.text
        pane.text = lambda: word_wrap(whole().replace(STARTED, start), 80)
        self.info = {"status": "expected", "email": dest, "label": "L", "ref": "r", "approved": True}
        self.answer = lambda socket, session, account, **kw: sag.answer(pane.read, pane.send, account,
                                                                        sleep=lambda s: None, **kw)
        acted, _, card = self.step(prompt=pane.text())
        self.assertEqual((acted, card["why"], card["dont_ask"]), (True, sag.ANSWERED, False))
        self.assertEqual(pane.keys, ["Down", "Down", "Enter", "Up", "Enter"])

    def test_the_cards_reason_survives_a_tick_that_is_not_blocked(self):
        self.outcome = sag.UNVERIFIED
        _, memo, _ = self.step()
        _, memo, _ = M.account_dialog_step(memo, self.ws, "x", "/tmp/none.sock", "sutando-core", "", "claude",
                                           "running", None, "", lookup=self.lookup, answer=self.answer)
        _, _, card = self.step(memo, prompt=account_screen(caret=2))
        self.assertEqual(card["why"], sag.UNVERIFIED)
        self.assertIn("could not confirm the selection", M.account_card_copy(card)[1])

    def test_each_screen_keeps_its_own_reason(self):
        self.info = {"status": "expected", "email": EMAIL, "label": "L", "ref": "one", "approved": True}
        self.outcome = sag.UNVERIFIED
        _, memo, _ = self.step()
        self.info["ref"], self.outcome = "two", sag.UNCONFIRMED
        _, memo, card = self.step(memo, prompt=account_screen(caret=1))
        self.assertEqual(card["why"], sag.UNCONFIRMED)
        self.info["ref"] = "one"
        _, _, card = self.step(memo, prompt=account_screen(caret=2))
        self.assertEqual(card["why"], sag.UNVERIFIED)

    def test_a_question_the_filters_cut_is_read_from_the_pane_itself(self):
        screen = account_screen(started=STARTED, four=True)
        drawn = "\n".join(f"\x1b[38;5;246m{ln}\x1b[39m" if "Exit Claude Code" in ln else ln for ln in screen.splitlines())
        kind, cut = M.classify(M._plain(drawn), drawn)
        self.assertEqual((kind, sag.parse(cut)), (sag.KIND, None), "the grey caret row is dropped on the way")
        pane = sag.Pane("%1", 42, "claude")
        with mock.patch.object(M, "read_with_width", lambda *a, **k: (screen, pane, 110)):
            acted, _, card = self.step(prompt=cut)
            self.assertEqual((acted, card["why"], self.answers), (True, sag.ANSWERED, [("sutando-core", EMAIL)]))
            self.assertEqual(self.pairs[-1], sag.Account(STARTED, EMAIL, ""))
            self.info = {"status": "none", "why": "no-record"}
            acted, _, card = self.step(prompt=cut)
        self.assertEqual((acted, card["why"], card["email"]), (False, "no-record", EMAIL))
        self.assertEqual(card["account"]["start"], STARTED, "the card's buttons know the pair")

    def test_an_earlier_copy_of_the_question_is_not_taken_for_the_live_one(self):
        pane = sag.Pane("%1", 42, "claude")
        for name, old, live, between in old_copies():
            with self.subTest(name), mock.patch.object(M, "read_with_width", lambda *a, **k: (old + between + live, pane, 110)):
                acted, _, card = self.step(prompt=live)
                self.assertEqual((acted, card["why"], card["account"], self.answers), (False, "unreadable", None, []))

    def test_a_pane_that_does_not_show_the_whole_question_stays_unreadable(self):
        cut = account_screen(started=STARTED, four=True).replace("Exit Claude Code", "")
        pane = sag.Pane("%1", 42, "claude")
        for got in (None, (cut, pane, 110), ("", pane, 110), ("$ ", pane, 110)):
            with mock.patch.object(M, "read_with_width", lambda *a, **k: got):
                acted, _, card = self.step(prompt=cut)
            self.assertEqual((acted, card["why"], card["account"], self.answers), (False, "unreadable", None, []), got)

    def test_a_screen_tried_once_is_not_tried_again_when_only_its_drawing_changed(self):
        self.outcome = sag.UNVERIFIED
        _, memo, _ = self.step()
        acted, memo2, card = self.step(memo, prompt=account_screen(caret=2))
        self.assertEqual((acted, len(self.answers), card["why"]), (False, 1, sag.UNVERIFIED))
        self.assertEqual(memo2["prompt"], account_screen(caret=2))

    def test_an_unreadable_capture_mid_answer_is_unconfirmed_and_the_screen_left_is_the_owners(self):
        (self.ws / "results").mkdir(exist_ok=True)
        for after in (1, 2):
            for how in FAILED_READS:
                ws = self.ws / f"{after}-{how}"
                (ws / "results").mkdir(parents=True)
                pane = FlakyPane(after, how)
                drive = lambda s, sess, a, p=pane, lone_second=False, **kw: traced(
                    lambda tr: sag.answer(p.read, p.send, a, sleep=lambda x: None, lone_second=lone_second, trace=tr))
                step = lambda memo, prompt, readable=True, w=ws, d=drive: M.account_dialog_step(
                    memo, w, "x", "/tmp/none.sock", "sutando-core", "", "claude", "blocked-human",
                    sag.KIND if prompt else None, prompt, True, lookup=self.lookup, answer=d, readable=readable)
                acted, memo, card = step({}, pane.text())
                self.assertEqual((acted, card["why"]), (False, sag.UNCONFIRMED), (after, how))
                sent = list(pane.keys)
                log = (ws / "logs" / "account-move.log").read_text()
                self.assertNotIn('"outcome": "answered"', log)
                self.assertEqual(list((ws / "results").glob("proactive-*")), [], "not told before success")
                acted, memo, _ = step(memo, None, readable=False)  # an unreadable tick changes nothing
                self.assertFalse(acted)
                if after == 1:  # the second screen is up on its own: the unknown outcome closed the yes, so the owner is asked
                    acted, memo, card = step(memo, pane.text())
                    self.assertEqual((acted, card["why"]), (False, M.LONE_SECOND), how)
                    self.assertEqual(pane.keys, sent)
                else:  # past both screens: a readable tick sees neither, and nothing more is sent
                    self.assertEqual(step(memo, None)[0], False)
                    self.assertEqual(pane.keys, sent)

    def test_the_same_screen_again_is_not_retried_after_an_unreadable_tick(self):
        self.outcome = sag.UNCONFIRMED
        _, memo, _ = self.step()
        memo = M.account_dialog_step(memo, self.ws, "x", "/tmp/none.sock", "sutando-core", "", "claude", "running",
                                     None, None, readable=False)[1]
        self.step(memo, prompt=account_screen(caret=1))
        self.assertEqual(len(self.answers), 1, "bounded: one try per screen and switch")

    def test_a_pair_the_owner_has_not_approved_goes_to_the_owner_with_no_key(self):
        self.info = {**self.info, "approved": False}
        screen = account_screen(org="Acme Corp", four=True, started=STARTED)
        acted, _, card = self.step(prompt=screen)
        self.assertEqual((acted, card["why"], self.answers), (False, M.NEW_PAIR, []))
        self.assertEqual(self.pairs[-1], sag.Account(STARTED, EMAIL, "Acme Corp"), "the lookup is asked about this pair")
        self.assertFalse(card["dont_ask"], "its row's screen may not name the organisation")
        title, body = M.account_card_copy(card)
        self.assertIn("this copies the session's history and the files it read to user@example.com (Acme Corp); "
                      "that organisation's admins may be able to read it", body)
        self.assertIn(f"does not cover a session started on {STARTED} continuing on user@example.com (Acme Corp)", body)
        self.info = {**self.info, "approved": True}
        _, _, card = self.step(prompt=account_screen(started=STARTED, four=True), enabled=False)
        self.assertNotIn("admins", M.account_card_copy(card)[1], "no organisation, no organisation sentence")
        self.assertTrue(card["dont_ask"])
        self.assertIn("picks that row on the screen and confirms it", M.account_card_copy(card)[1])

    def drive(self, pane, memo=None, seat="", dont_ask=None):
        """One monitor step whose keys go to `pane`."""
        answer = lambda socket, session, account, lone_second=False, **kw: traced(lambda tr: sag.answer(
            pane.read, pane.send, account, dont_ask=dont_ask, lone_second=lone_second, sleep=lambda s: None, trace=tr))
        return M.account_dialog_step(memo or {}, self.ws, "x", "/tmp/none.sock",
                                     "sutando-worker-a" if seat else "sutando-core", seat, "claude", "blocked-human",
                                     sag.KIND, pane.text(), True, lookup=self.lookup, answer=answer)

    def test_an_approved_pair_on_the_four_row_screen_is_answered_on_the_core_and_on_a_worker(self):
        copy, fourth = ["Down", "Down", "Enter", "Up", "Enter"], ["Down", "Down", "Down", "Enter", "Up", "Enter"]
        for seat in ("", "worker w (1)"):
            for org, keys in (("Acme Corp", copy), (None, fourth)):
                pane = FakePane(org=org, four=True)
                acted, _, card = self.drive(pane, seat=seat)
                self.assertEqual((acted, card["why"], pane.keys), (True, sag.ANSWERED, keys), (seat, org))
            self.assertEqual(self.lookups[-1], "sutando-worker-a" if seat else "", "the seat's own sign-in is looked up")

    def test_a_second_screen_naming_no_organisation_stops_that_answer_and_is_answered_on_the_next_look(self):
        pane = FakePane(org="Acme Corp", four=True, copy_org=None)
        acted, memo, card = self.drive(pane, seat="worker w (1)")
        self.assertEqual((acted, card["why"], pane.keys), (False, sag.MISMATCH, ["Down", "Down", "Enter"]))
        # the second screen draws no organisation, which the switch's consent allows: the next look answers it
        acted, _, card = self.drive(pane, memo, seat="worker w (1)")
        self.assertEqual((acted, card["why"], pane.keys[3:]), (True, sag.ANSWERED, ["Up", "Enter"]))

    def test_the_card_text_says_what_its_button_does_where_the_row_is_not_drawn(self):
        self.info = {**self.info, "approved": False}
        _, _, card = self.step(prompt=account_screen(started=STARTED))
        self.assertFalse(card["dont_ask"])
        body = M.account_card_copy(card)[1]
        self.assertIn("copies the session and continues, and I remember the pair: Claude Code may still ask, and I "
                      "answer it for you. This covers every session on this computer, the core and its workers", body)
        self.assertNotIn("Always for these two accounts", body)

    def test_a_lone_second_screen_is_answered_once_inside_a_flow_that_is_open_for_its_pane(self):
        for second in (copy_screen(org="Acme Corp"), continue_screen(org="Acme Corp")):
            sag.open_flow(self.ws, "f:k:1", sag.CORE, now=time.time())
            before = len(self.answers)
            acted, _, card = self.step({}, prompt=second)
            self.assertEqual((acted, card["why"], len(self.answers)), (True, sag.ANSWERED, before + 1))
            self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE), "answered: the yes is used up")
            acted, _, card = self.step({}, prompt=second)
            self.assertEqual((acted, card["why"], len(self.answers)), (False, M.LONE_SECOND, before + 1), "no second key")
        # another switch, no flow of this seat's under it: the owner's, no key
        self.info = {**self.info, "ref": "f:k:2"}
        before = len(self.answers)
        for second in (copy_screen(org="Acme Corp"), continue_screen(org="Acme Corp")):
            acted, _, card = self.step({}, prompt=second)
            self.assertEqual((acted, card["why"]), (False, M.LONE_SECOND))
        self.assertEqual(len(self.answers), before, "no key without an open flow")
        title, body = M.account_card_copy(card)
        self.assertIn("Answer it in its terminal.", body)
        # and one that the switch's consent does not cover is the owner's too, flow or not
        self.info = {**self.info, "ref": "f:k:1", "approved": False}
        sag.open_flow(self.ws, "f:k:1", sag.CORE, now=time.time())
        acted, _, card = self.step({}, prompt=copy_screen(org="Acme Corp"))
        self.assertEqual((acted, card["why"], len(self.answers)), (False, M.LONE_SECOND, before))

    def test_a_first_screen_the_switch_does_not_cover_ends_the_flow_even_when_it_is_already_tried(self):
        first = account_screen(org="Acme Corp", four=True, started=STARTED)
        second = copy_screen(org="Acme Corp")
        _, memo, _ = self.step(prompt=first)  # the key is tried; an answered screen is not remembered as tried
        self.info = {**self.info, "approved": False}  # a first screen of a third account
        _, memo, _ = self.step({}, prompt=first)
        self.assertIn("f:k:1|account", memo["tried"])
        sag.open_flow(self.ws, "f:k:1", sag.CORE, now=time.time())
        self.step(memo, prompt=first)  # tried already: it still closes the flow before the early return
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))
        self.info = {**self.info, "approved": True}
        before = len(self.answers)
        acted, _, card = self.step({}, prompt=second)
        self.assertEqual((acted, card["why"], len(self.answers)), (False, M.LONE_SECOND, before))

    def test_the_flow_ends_with_time_or_another_pane_process(self):
        sag.open_flow(self.ws, "f:k:1", sag.CORE, now=1000.0, pane="1:100")
        self.assertTrue(sag.flow_open(self.ws, "f:k:1", sag.CORE, pane="1:100", now=1000.0 + sag.FLOW_TTL_S))
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE, pane="1:100", now=1000.0 + sag.FLOW_TTL_S + 1), "too old")
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE, pane="2:100", now=1001.0), "another process in the pane")
        self.assertTrue(sag.flow_open(self.ws, "f:k:1", sag.CORE, pane="", now=1001.0), "a pane not known now ties it to nothing")


    def test_other_screens_and_codex_are_left_alone(self):
        self.assertEqual(self.step(kind="unknown"), (False, {"tried": []}, None))
        self.assertEqual(self.step(runtime="codex"), (False, {"tried": []}, None))
        self.assertEqual(self.lookups, [])

    def test_the_lookup_reads_the_injected_skill_script(self):
        self.assertEqual(M.expected_account("", self.ws, ""), {"status": "none", "why": "no-skill"})
        script = self.ws / "card.py"
        script.write_text("")
        seen = []

        def runner(argv, **kw):
            seen.append(argv)
            return mock.Mock(stdout='noise\n{"status": "expected", "email": "e@example.com"}\n')
        got = M.expected_account(str(script), self.ws, "sutando-worker-a", runner=runner)
        self.assertEqual(got["email"], "e@example.com")
        self.assertEqual(seen[0][1:], [str(script), "--workspace", str(self.ws), "session-account", "--seat",
                                       "sutando-worker-a"])
        bad = M.expected_account(str(script), self.ws, "", runner=lambda *a, **k: mock.Mock(stdout="[]"))
        self.assertEqual(bad["why"], "unread")

        def boom(*a, **k):
            raise subprocess.TimeoutExpired("x", 1)
        self.assertEqual(M.expected_account(str(script), self.ws, "", runner=boom)["why"], "unread")

    def test_every_answer_key_goes_through_the_shared_fenced_sender(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return mock.Mock(returncode=self.rc)
        with mock.patch.object(M.subprocess, "run", side_effect=run):
            for self.rc, want in ((0, "sent"), (1, "not-sent"), (125, "unknown")):
                self.assertEqual(M.send_fenced("/tmp/none.sock", PANE, "P", "Enter", True), want)
            M.send_fenced("/tmp/none.sock", PANE, "Q", "Down")
        self.assertEqual(calls[0], tmux_pane_keys.fence_keys_argv("/tmp/none.sock", "%3", "P", "Enter",
                                                                  account_answer=True))
        self.assertEqual(calls[-1], tmux_pane_keys.fence_keys_argv("/tmp/none.sock", "%3", "Q", "Down"))
        with mock.patch.object(M, "_held", lambda what: True):
            self.assertEqual(M.send_fenced("/tmp/none.sock", PANE, "P", "Enter", True), "not-sent")
        # Another session's sender is busy: no key went, so the same fenced send is tried again, for a bounded time.
        busy = lambda *codes: mock.patch.object(M.subprocess, "run", side_effect=[mock.Mock(returncode=c) for c in codes])  # noqa: E731
        with mock.patch.object(M, "_SENDER_RETRY_S", 0):
            for codes, want in (((75, 75, 0), "sent"), ((75, 1), "not-sent"), ((75, 125), "unknown")):
                with busy(*codes) as run:
                    self.assertEqual(M.send_fenced("/tmp/none.sock", PANE, "P", "Enter", True), want, codes)
                self.assertEqual(run.call_count, len(codes))
                self.assertEqual(len({tuple(c.args[0]) for c in run.call_args_list}), 1, "the same fence each time")
            with mock.patch.object(M, "_SENDER_WAIT_S", 0), busy(75) as run:
                self.assertEqual(M.send_fenced("/tmp/none.sock", PANE, "P", "Enter", True), "not-sent")
        for exc, want in ((subprocess.TimeoutExpired("x", 1), "unknown"), (OSError("no"), "not-sent")):
            with mock.patch.object(M.subprocess, "run", side_effect=exc):
                self.assertEqual(M.send_fenced("/tmp/none.sock", PANE, "P", "Enter", True), want)
        self.assertTrue(M._card_open(None, "sutando-core"), "an unreadable store never hides a card")

    def test_the_capture_carries_the_pane_incarnation_read_around_it(self):
        ident = "%3 4242 claude 7 2 130 40 120"
        outputs = {"same": (0, f"{ident}\nline one\nline two\n{ident}\n"),
                   "replaced": (0, f"{ident}\nline one\n%3 4243 claude 7 2 130 40 120\n"),
                   "drawn on": (0, f"{ident}\nline one\n%3 4242 claude 9 2 130 40 120\n"),
                   "no cursor": (0, "%3 4242 claude\nline one\n%3 4242 claude\n"),
                   "failed": (1, ""), "odd": (0, "garbage\ngarbage\n")}
        seen = []

        def runner(argv, **kw):
            seen.append(argv)
            rc, out = outputs[self.case]
            return mock.Mock(returncode=rc, stdout=out)
        with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"):
            self.case = "same"
            self.assertEqual(M.read_identified("/tmp/none.sock", "sutando-core", runner=runner),
                             ("line one\nline two", PANE))
            self.assertEqual(M.read_identified("/tmp/none.sock", "sutando-core", runner=runner)[1].drawn, (7, 2, 130, 40, 120))
            for self.case in ("replaced", "drawn on", "no cursor", "failed", "odd"):
                self.assertIsNone(M.read_identified("/tmp/none.sock", "sutando-core", runner=runner), self.case)
        self.assertEqual(seen[0].count(";"), 2, "identity, capture and identity in one tmux command list")

        def boom(*a, **k):
            raise subprocess.TimeoutExpired("tmux", 10)
        with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: "t"):
            self.assertIsNone(M.read_identified("/tmp/none.sock", "sutando-core", runner=boom))
        with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: None):
            self.assertIsNone(M.read_identified("/tmp/none.sock", "sutando-core"))

    def test_answer_account_drives_the_pane_through_its_senders(self):
        pane = FakePane()
        with mock.patch.object(M, "read_identified", lambda s, sess: pane.read()), \
                mock.patch.object(M, "send_fenced", lambda s, p, pred, key, ans: pane.send(p, pred, key, ans)), \
                mock.patch.object(sag.time, "sleep", lambda s: None):
            self.assertEqual(M.answer_account("/tmp/none.sock", "sutando-core", pane.account()), sag.ANSWERED)
        self.assertEqual(pane.keys, ["Down", "Down", "Enter", "Up", "Enter"])


def word_wrap(text, width):
    """What a terminal that breaks between words does to `text` at `width` columns (a word longer than a line is split)."""
    import textwrap
    out = []
    for ln in text.splitlines():
        if len(ln) <= width:
            out.append(ln)
            continue
        indent = " " * (len(ln) - len(ln.lstrip()))
        out += textwrap.wrap(ln.strip(), width, initial_indent=indent, subsequent_indent=indent,
                             break_long_words=True, break_on_hyphens=False)
    return "\n".join(out)


class WrappedDrawings(unittest.TestCase):
    """An account line is read whole or not at all, whatever width the screen was drawn at."""
    LEFT, TO, LONG_TO = "from@example.com", "to@example.com", "a-very-long-local-part-for-an-address@a-long-domain-name.example.com"
    # the last one's first word is too long for the rest of its line, so the wrap falls right after the address
    TEAMS = ("Another Team", "A Very Long Team Name Incorporated International Holdings",
             "Extraordinarilylongfirstwordofateamname Inc")

    def got(self, left_org, dest, dest_org):
        return {"status": "expected", "by": "tap", "confirmed": True, "email": dest, "org": dest_org,
                "from_email": self.LEFT, "from_org": left_org}

    @staticmethod
    def intact(whole, wrapped):
        """Every account line of the screen (the ones the parse reads) is drawn unbroken; wrapped prose does not matter."""
        keys = ("Started as", "Logged in as", "Copy this session to", "Continue this session as", "Copy to")
        return all(ln in wrapped.splitlines() for ln in whole.splitlines() if ln.strip().startswith(keys))

    def covered_first(self, text, got):
        d = sag.parse(text)
        return d is not None and sag.org_of(d) is not None and signin_moves.covers(got, d.started, d.email, sag.org_of(d))

    def covered_second(self, text, got):
        d = sag.parse(text)
        return d is not None and d.stage in sag.SECOND and sag.org_of(d) is not None and signin_moves.covers(got, None, d.email, sag.org_of(d))

    def test_the_first_screen_is_covered_only_when_drawn_whole_and_a_wrapped_team_is_never_the_personal_account(self):
        for width in (40, 50, 60, 70, 80):
            for dest in (self.TO, self.LONG_TO):
                personal_dest = f"{dest}'s Organization"
                for team in self.TEAMS:
                    with self.subTest(width=width, dest=dest[:8], team=team[:8]):
                        # the account left is personal; the screen is a third account (same address, a team)
                        drawn = account_screen(email=dest, started=f"{self.LEFT} ({team})", four=False)
                        self.assertFalse(self.covered_first(word_wrap(drawn, width), self.got(f"{self.LEFT}'s Organization", dest, personal_dest)))
                        # the account left is that team: covered exactly when nothing was wrapped
                        whole = account_screen(email=dest, started=f"{self.LEFT} ({team})", four=False)
                        wrapped = word_wrap(whole, width)
                        self.assertEqual(self.covered_first(wrapped, self.got(team, dest, personal_dest)), self.intact(whole, wrapped))

    def test_the_second_screens_are_covered_only_when_drawn_whole(self):
        for width in (40, 50, 60, 70, 80):
            for make in (copy_screen, continue_screen):
                for dest in (self.TO, self.LONG_TO):
                    personal_dest = f"{dest}'s Organization"
                    for team in self.TEAMS:
                        with self.subTest(width=width, screen=make.__name__, dest=dest[:8], team=team[:8]):
                            # destination saved as personal, the screen names a team after the address
                            team_drawn = word_wrap(make(email=dest, org=team), width)
                            self.assertFalse(self.covered_second(team_drawn, self.got("x", dest, personal_dest)))
                            # destination saved as that team: covered exactly when whole
                            whole = make(email=dest, org=team)
                            wrapped = word_wrap(whole, width)
                            self.assertEqual(self.covered_second(wrapped, self.got("x", dest, team)), self.intact(whole, wrapped))
                            plain = make(email=dest)
                            wrapped = word_wrap(plain, width)
                            self.assertEqual(self.covered_second(wrapped, self.got("x", dest, personal_dest)), self.intact(plain, wrapped))

    def test_todays_real_case_at_80_goes_on_and_at_40_the_wrapped_screen_is_the_owners(self):
        got = {"status": "expected", "by": "tap", "confirmed": True, "email": "me@personal.example",
               "org": "me@personal.example's Organization", "from_email": "me@team.example", "from_org": "AG2"}
        whole = account_screen(email="me@personal.example", started="me@team.example (AG2)")
        for width, goes_on in ((80, True), (60, True), (40, False)):
            wrapped = word_wrap(whole, width)
            self.assertEqual(wrapped == whole, goes_on, width)
            self.assertEqual(self.covered_first(wrapped, got), goes_on, width)

    def test_the_dont_ask_again_row_wrapped_at_110_is_read_as_the_one_row_it_is(self):
        ours, theirs = "me@team.example (me@team.example's Organization)", "me@personal.example's Organization"
        for caret in (0, 1, 2, 3):
            whole = account_screen(email="me@personal.example", org=theirs, started=ours, four=True, caret=caret)
            wrapped = word_wrap(whole, 110)
            self.assertNotEqual(wrapped, whole)
            d, plain = sag.parse(wrapped), sag.parse(whole)
            self.assertEqual((d.rows, d.caret, d.started, d.shown), (plain.rows, plain.caret, plain.started, plain.shown))
            self.assertEqual(sag.moves(d), sag.moves(plain))
            self.assertIsNotNone(sag.enter_fence(PANE, d, sag.target(d)), "the copy row, drawn whole, is the one chosen")
            self.assertIsNone(sag.enter_fence(PANE, d, 3), "the wrapped row itself never gets an Enter")

    def test_a_wrapped_row_with_any_other_words_or_a_selection_inside_it_is_unreadable(self):
        whole = account_screen(email="me@personal.example", org="Home", started="me@team.example (Team)", four=True)
        lines = word_wrap(whole, 70).splitlines()
        at = next(i for i, ln in enumerate(lines) if "don't ask again" in ln)
        self.assertIsNotNone(sag.parse("\n".join(lines)))
        end = lines[at + 1]
        for changed in (end + " now", end.replace("Home", "Work"), "❯ " + end.strip(), ""):
            self.assertIsNone(sag.parse("\n".join([*lines[:at + 1], changed, *lines[at + 2:]])), changed)
        self.assertIsNone(sag.parse("\n".join([*lines[:at + 1], *lines[at + 2:]])), "its end is missing")
        self.assertIsNone(sag.parse("\n".join([*lines[:at + 2], "    One more", *lines[at + 2:]])), "a row nobody knows")
        # Any other row stays unreadable when it is wrapped: the copy row is the one an Enter is bound to.
        self.assertIsNone(sag.parse(word_wrap(whole, 45)))

    def test_a_started_as_line_whose_end_wraps_onto_the_next_line_is_unreadable(self):
        lines = account_screen(email=self.TO, started=self.LEFT).splitlines()
        at = next(i for i, ln in enumerate(lines) if "Started as" in ln)
        wrapped = "\n".join(lines[:at + 1] + ["  (Another Team)"] + lines[at + 1:])
        self.assertIsNone(sag.parse(wrapped))
        self.assertIsNotNone(sag.parse("\n".join(lines)))
        copy = copy_screen(email=self.TO).splitlines()
        self.assertIsNone(sag.parse("\n".join([copy[0], copy[1].replace("?", ""), "  (Another Team)?", *copy[2:]])))
        cont = continue_screen(email=self.TO).splitlines()
        self.assertIsNone(sag.parse("\n".join([cont[0], cont[1], "  (Another Team)", *cont[2:]])))


class OrganisationNamesWithParentheses(WrappedDrawings):
    """An account line is covered only when the whole line is exactly `<address> (<saved organisation>)`, however
    many parentheses the organisation holds; every cut, doubled, trailing or unbalanced shape is refused."""
    SAVED = ("Acme (EU)", "(EU) Team", "A (B (C))", "Acme")
    ADDR = "to@example.com"

    def shapes(self, saved):
        a = self.ADDR
        return {
            "exact": f"{a} ({saved})",
            "organisation in other case": f"{a} ({saved.upper()})",
            "unclosed": f"{a} ({saved}",
            "one closing too many": f"{a} ({saved}))",
            "trailing text": f"{a} ({saved}) · 2d ago",
            "cut inside": f"{a} ({saved[:-1]}…)",
            "cut at the end": f"{a} ({saved}…",
            "empty": f"{a} ()",
            "none drawn": a,
            "another organisation": f"{a} (Other Org)",
            "a second group": f"{a} ({saved}) (X)",
            "two spaces": f"{a}  ({saved})",
            "no outer parentheses": f"{a} {saved}",
            "outer parenthesis missing at the front": f"{a} {saved})",
            "text glued on": f"{a} ({saved})x",
            "prefix of the name": f"{a} ({saved.split(' ')[0]})",
            "inner part alone": f"{a} ({saved[saved.find('(') + 1:saved.rfind(')')]})" if "(" in saved else f"{a} (x)",
        }

    def render(self, kind, line):
        if kind == "login":
            text = account_screen(email=self.TO, started=self.LEFT)
            return text.replace(f"Logged in as  {self.TO}", f"Logged in as  {line}").replace(f"Copy to {self.TO} and", f"Copy to {line} and")
        if kind == "copy":
            return copy_screen(email=self.TO).replace(f"Copy this session to {self.TO}?", f"Copy this session to {line}?")
        if kind == "continue":
            return continue_screen(email=self.TO).replace(f"Continue this session as {self.TO}\n", f"Continue this session as {line}\n")
        return account_screen(email=self.TO, started=line.replace(self.TO, self.LEFT))

    def covered(self, kind, text, saved):
        if kind == "started":
            got = self.got(saved, self.TO, f"{self.TO}'s Organization")
            return self.covered_first(text, got)
        got = self.got(f"{self.LEFT}'s Organization", self.TO, saved)
        return self.covered_first(text, got) if kind == "login" else self.covered_second(text, got)

    def test_every_shape_on_every_line_is_covered_only_when_it_is_exactly_the_saved_account(self):
        count = 0
        for saved in self.SAVED:
            for kind in ("login", "copy", "continue", "started"):
                for name, line in self.shapes(saved).items():
                    drawn = line if kind != "started" else line.replace(self.TO, self.LEFT)
                    want = drawn.lower() == (f"{self.LEFT if kind == 'started' else self.TO} ({saved})").lower()
                    with self.subTest(saved=saved, kind=kind, shape=name):
                        self.assertEqual(self.covered(kind, self.render(kind, line), saved), want, line)
                    count += 1
        self.assertGreaterEqual(count, 200)

    def test_an_organisation_with_parentheses_inside_is_read_whole(self):
        for saved in self.SAVED[:3]:
            d = sag.parse(self.render("login", f"{self.TO} ({saved})"))
            self.assertEqual((d.shown, sag.org_of(d)), (f"{self.TO} ({saved})", saved))
            d = sag.parse(self.render("copy", f"{self.TO} ({saved})"))
            self.assertEqual(sag.org_of(d), saved)
            d = sag.parse(self.render("continue", f"{self.TO} ({saved})"))
            self.assertEqual(sag.org_of(d), saved)


class ThirdAccountInTheSamePane(unittest.TestCase):
    """The yes is used up when the second screen is answered, on every path; a third account's session
    drawn in the same pane process afterwards gets no key, and a legitimate second session still goes on."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.covered = True
        self.info = {"status": "expected", "email": EMAIL, "label": "L", "ref": "f:k:1", "approved": True}

    def lookup(self, script, ws, seat, account=None):
        return {**self.info, "approved": self.covered}

    def step(self, pane, memo=None):
        answer = lambda socket, session, account, lone_second=False, **kw: traced(lambda tr: sag.answer(
            pane.read, pane.send, account, lone_second=lone_second, sleep=lambda s: None, trace=tr))
        return M.account_dialog_step(memo or {}, self.ws, "x", "/tmp/none.sock", "sutando-core", "", "claude",
                                     "blocked-human", sag.KIND, pane.text(), True, lookup=self.lookup, answer=answer)

    def third_account_second_screen(self, pane, memo):
        """Another session's first screen (uncovered), then its second screen opened by hand, in the same pane."""
        self.covered = False
        pane.stage, pane.caret = sag.ACCOUNT, 0
        acted, memo, _ = self.step(pane, memo)
        self.assertFalse(acted)
        sent = list(pane.keys)
        pane.stage, pane.caret = sag.COPY, 1
        for held in (memo, {}):
            acted, _, card = self.step(pane, held)
            self.assertEqual((acted, card["why"]), (False, M.LONE_SECOND), "the yes was used up")
            self.assertEqual(pane.keys, sent, "no key reached the third account's second screen")
        self.covered = True

    def test_after_an_answer_that_handled_both_screens_in_one_go(self):
        pane = FakePane(org="Acme Corp", four=True)
        acted, memo, _ = self.step(pane)
        self.assertTrue(acted)
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))
        self.third_account_second_screen(pane, memo)

    def test_after_a_second_screen_answered_on_its_own(self):
        sag.open_flow(self.ws, "f:k:1", sag.CORE, now=time.time())
        pane = FakePane(stage=sag.COPY, caret=1, org="Acme Corp")
        acted, memo, _ = self.step(pane)
        self.assertTrue(acted)
        self.third_account_second_screen(pane, memo)

    def test_after_a_retry_that_answered_the_second_screen(self):
        pane = FakePane(org="Acme Corp", four=True, copy_org=None)
        pane.copy_org = "Other Org"  # the second screen first names another organisation: stopped, nothing pressed there
        acted, memo, card = self.step(pane)
        self.assertEqual((acted, card["why"]), (False, sag.MISMATCH))
        self.assertTrue(sag.flow_open(self.ws, "f:k:1", sag.CORE), "parked on a second screen, nothing pressed on it")
        pane.copy_org = None
        acted, memo, _ = self.step(pane, memo)
        self.assertTrue(acted)
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))
        self.third_account_second_screen(pane, memo)

    def test_after_the_owners_tap(self):
        pane = FakePane(org="Acme Corp", four=True)
        got = sag.answer_and_close(self.ws, "f:k:1", sag.CORE, lambda: pane.answer(), second=False, owner=True)
        self.assertEqual(got, sag.ANSWERED)
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))
        self.third_account_second_screen(pane, {})
        # a tap on the second screen itself uses its own yes up too
        pane.stage, pane.caret = sag.COPY, 1
        got = sag.answer_and_close(self.ws, "f:k:1", sag.CORE, lambda: pane.answer(lone_second=True), second=True, owner=True)
        self.assertEqual(got, sag.ANSWERED)
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))

    def test_an_unknown_outcome_ends_it_and_a_legitimate_second_session_goes_on(self):
        pane = FakePane(org="Acme Corp", four=True, inert_enter=True)
        acted, memo, card = self.step(pane)
        self.assertEqual((acted, card["why"]), (False, sag.UNCONFIRMED))
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE), "unknown: the owner is asked")
        pane = FakePane(org="Acme Corp", four=True)
        acted, memo, _ = self.step(pane)
        self.assertTrue(acted)
        # the same program, another session of the approved account: its first screen opens a fresh flow and goes on
        idle = M.account_dialog_step(memo, self.ws, "x", "/tmp/none.sock", "sutando-core", "", "claude", "running",
                                     None, "", True)[1]
        pane.stage, pane.caret, pane.exited = sag.ACCOUNT, 0, False
        before = len(pane.keys)
        acted, _, card = self.step(pane, idle)
        self.assertEqual((acted, card["why"]), (True, sag.ANSWERED))
        self.assertGreater(len(pane.keys), before)

    def test_an_answer_that_raises_still_ends_the_flow_and_a_second_screen_without_a_flow_presses_nothing(self):
        def boom():
            raise RuntimeError("pane gone")
        with self.assertRaises(RuntimeError):
            sag.answer_and_close(self.ws, "f:k:1", sag.CORE, boom, second=False)
        self.assertFalse(sag.flow_open(self.ws, "f:k:1", sag.CORE))
        pressed = []
        self.assertIsNone(sag.answer_and_close(self.ws, "f:k:1", sag.CORE, lambda: pressed.append(1), second=True))
        self.assertEqual(pressed, [])
        self.assertFalse(sag.open_flow(self.ws, "", sag.CORE))
        self.assertTrue(sag.close_flow(self.ws, "f:k:1", sag.CORE), "nothing open: nothing to close")
        self.assertFalse(sag.close_flow(self.ws, "", sag.CORE))

    def test_the_account_card_is_marked_made_only_once_it_is_posted(self):
        """A post that failed (or came back as another card) is not "carded": the next look raises it again."""
        from hitl.manager import HitlManager, HitlStore, default_store
        manager = HitlManager(HitlStore(default_store(self.ws)))
        real, fail = manager.create, [True]

        def flaky(req):
            if fail[0]:
                fail[0] = False
                raise OSError("store busy")
            return real(req)
        manager.create = flaky
        card = {"info": {"label": "L"}, "ref": "f:k:1", "email": EMAIL, "why": "new-pair", "account": None, "shown": EMAIL}
        args = (manager, "blocked-human", "d", sag.KIND, account_screen(), "sutando-core")
        self.assertIsNone(M.escalate(*args, workspace=self.ws, account=card))
        self.assertFalse(sag.carded(self.ws, "f:k:1", sag.CORE), "not posted: not carded")
        self.assertIsNotNone(M.escalate(*args, workspace=self.ws, account=card))
        self.assertTrue(sag.carded(self.ws, "f:k:1", sag.CORE), "posted: carded")

    def test_every_press_of_continue_goes_through_the_one_function(self):
        """sag.answer runs only inside `answer_account`; both callers of that wrap it in answer_and_close."""
        import re
        src = (REPO / "src")
        users = {f.name for f in src.rglob("*.py") if re.search(r"\bsag\.answer\(|session_account_gate\.answer\(", f.read_text())}
        users |= {f.name for f in src.glob("*.py") if f.name == "core-input-watch.py" and "sag.answer(" in f.read_text()}
        self.assertEqual(users, {"core-input-watch.py"})
        watch = (src / "core-input-watch.py").read_text()
        self.assertIn("sag.answer_and_close(", watch)
        self.assertIn("sag.answer_and_close(", (src / "recovery_actions.py").read_text())
        self.assertNotIn("target.answer_account(", re.sub(r"sag\.answer_and_close\([^\n]*\n[^\n]*\n",
                                                         "", (src / "recovery_actions.py").read_text()).replace("lambda: target.answer_account(", ""))


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle", "signals": {"process": True}}


class MonitorTick(unittest.TestCase):
    """One real tick of the monitor: no new loop, the hook runs inside the tick that captured the pane."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.script = Path(td.name) / "account_card.py"
        self.script.write_text("")
        self.out = str(self.ws / "state" / "core-supervisor.json")
        folder = Path(td.name) / "claude"
        folder.mkdir()
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT}))
        env = mock.patch.dict(os.environ, seat_env(folder, self.ws))
        env.start()
        self.addCleanup(env.stop)
        self.info = {"status": "none", "why": "no-record"}
        self.answers, self.keys = [], []

    def tick(self, pane):
        argv = ["core-input-watch.py", "--socket", "/tmp/none.sock", "--session", "sutando-core", "--out", self.out,
                "--once", "--stable", "1", f"--quota-card-script={self.script}"]
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane), \
                mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", lambda *a: self.keys.append(a[-1]) or False), \
                mock.patch.object(M, "expected_account", lambda *a, **k: dict(self.info)), \
                mock.patch.object(M, "answer_account", lambda s, sess, e: self.answers.append(e) or sag.ANSWERED), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def cards(self):
        from hitl.manager import HitlManager, HitlStore, default_store
        return [r for r in HitlManager(HitlStore(default_store(self.ws))).active()
                if (r.subject or {}).get("gate") == sag.KIND]

    def test_an_expected_account_is_answered_in_the_tick_with_no_card(self):
        self.info = {"status": "expected", "email": EMAIL, "label": "L", "ref": "f:k:1", "approved": True}
        self.tick(account_screen())
        self.assertEqual((self.answers, self.cards()), ([sag.Account(ANOTHER, EMAIL, "")], []))
        payload = json.loads(Path(self.out).read_text())
        self.assertEqual((payload["kind"], payload["auto_answered"]["key"]), (sag.KIND, "continue-account"))
        self.assertNotIn("Escape", self.keys)

    def test_a_refusal_raises_one_card_per_seat_per_switch_with_the_one_button(self):
        self.tick(account_screen())
        self.tick(account_screen())
        cards = self.cards()
        self.assertEqual(len(cards), 1, "no repeat card on the next tick")
        card = cards[0]
        self.assertEqual([a.id for a in card.actions], [recovery.CONTINUE_ACCOUNT_ALWAYS, recovery.CONTINUE_ACCOUNT,
                                                        recovery.LEAVE_ACCOUNT, "open_terminal"])
        self.assertEqual([a.label for a in card.actions[:3]],
                         ["Continue, and don't ask again", "Continue this once", "Leave it"])
        self.assertFalse(card.subject["account_dont_ask"], "a three-row screen draws no such row")
        self.assertIn("Claude Code may still ask, and I answer it for you", card.message)
        ref = card.subject["account_ref"]
        self.assertTrue(ref.startswith("folder:"), "no move on record: keyed on the folder's last change")
        self.assertEqual((card.subject["account_email"], card.guard), (EMAIL, sag.card_guard("sutando-core", ref)))
        self.assertIn("Escape on that screen would close Claude Code", card.message)
        self.assertEqual(self.answers, [])
        self.assertNotIn("Escape", self.keys)
        record = json.loads((self.ws / "state" / "core-recovery.json").read_text())
        self.assertNotIn("escape_prompt", record["actions"])
        from hitl.manager import HitlManager, HitlStore, default_store
        HitlManager(HitlStore(default_store(self.ws))).resolve(card.id)
        self.tick(account_screen())
        self.assertEqual(self.cards(), [], "its one card for this switch has been and gone")


if __name__ == "__main__":
    unittest.main()
