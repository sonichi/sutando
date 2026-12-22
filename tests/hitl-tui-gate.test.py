#!/usr/bin/env python3
"""A dialog becomes a card with the buttons a human expects; a click becomes the keys that
answer THAT dialog: never a guessed key, never a key into a dialog the human did not see."""
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
from hitl import tui_gate as G  # noqa: E402

PERM = ("  Dangerous rm operation on a possibly-empty path\n"
        "  Do you want to proceed?\n"
        "  ❯ 1. Yes\n"
        "    2. Yes, and don't ask again for rm commands\n"
        "    3. No\n"
        "  Esc to cancel")
PERM_CARET_ON_NO = PERM.replace("  ❯ 1. Yes", "    1. Yes").replace("    3. No", "  ❯ 3. No")
SELECT = ("  Select a tsconfig\n"
          "  ❯ 1. ./tsconfig.json\n"
          "    2. ./tsconfig.base.json\n"
          "  Enter to confirm · Esc to cancel")
LOGIN = "  Login\n  Select login method:\n  ❯ 1. Claude account with subscription\n    2. Anthropic Console account"
PRESS = "  Login\n  Logged in as x@example.com\n  Login successful. Press Enter to continue…"
FABLE = "  You've reached your Fable limit\n    Switch to Opus 5 and continue\n  ❯ Continue with Fable 5.1"
FALLBACK = "I am blocked and cannot continue without you."


def req(gate, prompt, state="blocked-human", session="s"):
    return G.requirement_for(state, gate, prompt, session, f"awaiting user: {gate}", FALLBACK)


def clicked(r, action_id):
    r.chosen_action = action_id
    return r


class TestParsing(unittest.TestCase):
    def test_options_and_caret(self):
        self.assertEqual(G.parse_options(PERM),
                         (["Yes", "Yes, and don't ask again for rm commands", "No"], 0))
        self.assertEqual(G.parse_options(PERM_CARET_ON_NO)[1], 2)

    def test_the_question_is_the_prose_above_the_options_without_frames_or_hints(self):
        self.assertEqual(G.question(PERM, "d"),
                         "Dangerous rm operation on a possibly-empty path Do you want to proceed?")
        self.assertEqual(G.question(SELECT, "d"), "Select a tsconfig")
        self.assertEqual(G.question("  ────────\n  Esc to cancel", "detail wins"), "detail wins")


class TestRequirement(unittest.TestCase):
    def test_a_three_option_permission_dialog_keeps_all_three(self):
        """V42 (owner, 2026-11-06): the card's options must match the terminal's. This
        dialog offers three; the card showed No/Yes, so "don't ask again" had no button
        at all. Supersedes the earlier no-yes-in-the-owner's-words shape, which is kept
        below for a dialog that really does offer two."""
        r = req("permission", PERM)
        self.assertEqual(r.kind, "choice")
        self.assertEqual(r.title, "Agent needs a decision")
        self.assertEqual([a.label for a in r.actions],
                         ["Yes", "Yes, and don't ask again for rm commands", "No",
                          "Open terminal"])
        self.assertEqual(r.message, "Dangerous rm operation on a possibly-empty path Do you want to proceed?")
        self.assertEqual(r.subject["option_for_action"], {"opt1": 0, "opt2": 1, "opt3": 2})

    def test_a_two_option_yes_no_dialog_is_still_a_no_yes_card(self):
        r = req("permission", "  Proceed?\n  \u276f 1. Yes\n    2. No")
        self.assertEqual(r.kind, "permission")
        self.assertEqual([a.label for a in r.actions], ["No", "Yes", "Open terminal"])
        self.assertEqual([a.kind for a in r.actions], ["reject_once", "allow_once", "open_terminal"])
        self.assertEqual(r.subject["option_for_action"], {"deny": 1, "allow": 0})
        self.assertEqual(r.subject["source"], G.SOURCE)
        self.assertEqual(r.device, {"id": "s", "name": "s"})

    def test_the_yes_and_no_buttons_carry_the_terminals_own_words(self):
        """A client numbers each button by its row; "No" never matched Claude Code's own row."""
        prompt = PERM.replace("3. No", "3. No, and tell Claude what to do differently (esc)")
        options = G.parse_options(prompt)[0]
        self.assertEqual(options[2], "No, and tell Claude what to do differently (esc)")
        r = req("permission", prompt)
        self.assertEqual([a.label for a in r.actions][:2],
                         ["No, and tell Claude what to do differently (esc)", "Yes"])
        self.assertEqual([a.label for a in r.actions][:2], [options[2], options[0]],
                         "each label is its row, as the terminal lists it")
        self.assertEqual(G._option_label("x" * (G.OPTION_LABEL_MAX + 1), "No"), "No", "too long: the short word")

    def test_the_producer_leaves_the_host_to_the_wire(self):
        # One policy, in schema.wire_device: every producer (this gate, driver events,
        # the auth card) gets `host` there, so the gate itself must not add one.
        self.assertNotIn("host", req("permission", PERM).device)

    def test_an_unreadable_host_label_never_breaks_the_card(self):
        from hitl.host import device_host
        with mock.patch("util_paths._host_label", side_effect=RuntimeError("no scutil")):
            self.assertEqual(device_host(), "")

    def test_a_selection_is_a_choice_with_one_button_per_option(self):
        r = req("selection", SELECT)
        self.assertEqual(r.kind, "choice")
        self.assertEqual([a.id for a in r.actions], ["opt1", "opt2", "open_terminal"])
        self.assertEqual([a.label for a in r.actions][:2], ["./tsconfig.json", "./tsconfig.base.json"])
        self.assertEqual(r.subject["option_for_action"], {"opt1": 0, "opt2": 1})

    def test_login_is_an_auth_card_with_a_local_sign_in_and_no_keys(self):
        for gate, state in (("login", "blocked-human"), (None, "logged-out")):
            r = req(gate, LOGIN if gate else None, state=state)
            self.assertEqual(r.kind, "auth")
            self.assertEqual(r.title, "Claude needs you to sign in again")
            self.assertEqual([a.kind for a in r.actions], ["authenticate", "open_terminal"])
            self.assertIsNone(G.keys_for(clicked(r, "authenticate"), LOGIN if gate else None, state))

    def test_a_signed_out_codex_core_never_gets_a_claude_sign_in_card(self):
        expired = "  ⎿  Login expired · Please run /login"
        for gate, state, prompt in (("login", "blocked-human", LOGIN), (None, "logged-out", None),
                                    ("login", "logged-out", expired)):
            r = G.requirement_for(state, gate, prompt, "s", "d", FALLBACK, runtime="codex")
            self.assertEqual(r.kind, "auth")
            self.assertEqual(r.runtime, "codex")
            text = " ".join([r.title or "", r.message] + [a.label for a in r.actions])
            self.assertNotIn("Claude", text)
            self.assertEqual(r.title, "Codex needs you to sign in again")
            self.assertIn("codex login", r.message)

    def test_an_unnamed_runtime_gets_a_generic_sign_in_card(self):
        r = G.requirement_for("logged-out", None, None, "s", "d", FALLBACK, runtime="agy")
        self.assertEqual(r.kind, "auth")
        self.assertNotIn("Claude", " ".join([r.title or "", r.message] + [a.label for a in r.actions]))

    def test_press_enter_is_a_confirmation_that_continues(self):
        r = req("press-enter", PRESS)
        self.assertEqual(r.kind, "confirmation")
        self.assertEqual([a.id for a in r.actions], ["continue", "open_terminal"])
        self.assertEqual(G.keys_for(clicked(r, "continue"), PRESS, "blocked-human"), ["Enter"])

    def test_an_unparseable_or_paying_dialog_keeps_the_blocked_card_with_no_guessed_button(self):
        for gate, prompt in (("fable-limit-unfocused", FABLE), ("unknown", "  something odd\n  >")):
            r = req(gate, prompt)
            self.assertEqual(r.kind, G.FALLBACK_KIND, gate)
            self.assertEqual([a.id for a in r.actions], ["open_terminal"], gate)
            self.assertEqual(r.message, FALLBACK, gate)

    def test_kind_follows_the_options_not_the_gate_label(self):
        """classify() calls a real permission dialog `selection` (its caret row is
        nearest the bottom); the buttons must still be No/Yes. And a gate labelled
        permission whose options are not yes/no is a choice, one button per option."""
        self.assertEqual(req("selection", PERM).kind, "choice")
        self.assertEqual([a.label for a in req("selection", PERM).actions],
                         ["Yes", "Yes, and don't ask again for rm commands", "No",
                          "Open terminal"])
        r = req("permission", "  Proceed?\n  ❯ 1. Continue\n    2. Abort")
        self.assertEqual(r.kind, "choice")
        self.assertEqual([a.label for a in r.actions], ["Continue", "Abort", "Open terminal"])

    def test_the_guard_is_session_plus_dialog(self):
        self.assertEqual(req("permission", PERM).guard, req("permission", PERM).guard)
        self.assertNotEqual(req("permission", PERM).guard, req("permission", PERM, session="t").guard)
        self.assertNotEqual(req("permission", PERM).guard, req("permission", SELECT).guard)

    def test_the_guard_ignores_the_pane_repainting_around_the_dialog(self):
        framed = "  ─────────\n" + PERM
        for chrome in ("⏺ Running sleep 5 … · 3s\n", "Sutando: thinking [-]\n  ⎿  Churned for 9s\n"):
            self.assertEqual(req("permission", chrome + framed).guard, req("permission", framed).guard)
        self.assertEqual(req("permission", framed + "\n  ⏵⏵ bypass permissions on · 1 monitor").guard,
                         req("permission", framed).guard)
        self.assertEqual(req("permission", PERM_CARET_ON_NO).guard, req("permission", PERM).guard)

    def test_everything_inside_the_dialog_still_keys_it(self):
        edit = ("  ─────────\n  Edit file\n  ╭──────╮\n  │ - a = 1 │\n  │ + a = {} │\n  ╰──────╯\n"
                "  Do you want to make this edit to a.py?\n  ❯ 1. Yes\n    2. No\n")
        self.assertNotEqual(req("permission", edit.format(2)).guard, req("permission", edit.format(3)).guard)

    def test_a_numbered_list_above_a_press_enter_gate_does_not_key_it(self):
        for plan in ("Plan:\n 1. migrate db\n 2. deploy\n", "Pick one:\n ❯ 1. migrate db\n   2. deploy\n"):
            run = req("press-enter", plan + "Press Enter to run migration\n")
            delete = plan + "Press Enter to delete backups\n"
            self.assertNotEqual(run.guard, req("press-enter", delete).guard)
            self.assertIsNone(G.keys_for(clicked(run, "continue"), delete, "blocked-human"))


class TestKeys(unittest.TestCase):
    def test_the_option_under_the_caret_is_just_enter(self):
        self.assertEqual(G.keys_for(clicked(req("permission", PERM), "opt1"), PERM, "blocked-human"),
                         ["Enter"])

    def test_a_lower_option_walks_the_caret_down(self):
        self.assertEqual(G.keys_for(clicked(req("permission", PERM), "opt3"), PERM, "blocked-human"),
                         ["Down", "Down", "Enter"])

    def test_the_middle_option_is_now_reachable(self):
        """V42: "don't ask again" had no button, so no keys could reach it."""
        self.assertEqual(G.keys_for(clicked(req("permission", PERM), "opt2"), PERM, "blocked-human"),
                         ["Down", "Enter"])

    def test_an_upper_option_walks_the_caret_up(self):
        r = clicked(req("permission", PERM_CARET_ON_NO), "opt1")
        self.assertEqual(G.keys_for(r, PERM_CARET_ON_NO, "blocked-human"), ["Up", "Up", "Enter"])

    def test_a_two_option_dialog_still_answers_by_allow_and_deny(self):
        two = "  Proceed?\n  \u276f 1. Yes\n    2. No"
        self.assertEqual(G.keys_for(clicked(req("permission", two), "allow"), two, "blocked-human"),
                         ["Enter"])
        self.assertEqual(G.keys_for(clicked(req("permission", two), "deny"), two, "blocked-human"),
                         ["Down", "Enter"])

    def test_a_click_against_a_dialog_that_changed_sends_nothing(self):
        """The most important check (owner): the card showed prompt A; by the click
        the terminal shows prompt B. Enter into B is a decision nobody made."""
        r = clicked(req("permission", PERM), "allow")
        self.assertIsNone(G.keys_for(r, SELECT, "blocked-human"))
        self.assertIsNone(G.keys_for(r, PERM.replace("possibly-empty", "non-empty"), "blocked-human"))
        self.assertIsNone(G.keys_for(r, None, "idle-ready"))

    def test_no_caret_on_screen_means_no_navigation_is_attempted(self):
        flat = PERM.replace("  ❯ 1. Yes", "    1. Yes")
        self.assertIsNone(G.keys_for(clicked(req("permission", flat), "deny"), flat, "blocked-human"))

    def test_an_unknown_action_sends_nothing(self):
        self.assertIsNone(G.keys_for(clicked(req("permission", PERM), "open_terminal"), PERM, "blocked-human"))


TWO_DIALOGS = ("  Do you want to proceed?\n"
               "    1. Yes\n"
               "    2. No\n"
               "  ✓ Yes\n"
               "  Select a deployment\n"
               "  ❯ 1. Production\n"
               "    2. Staging\n"
               "  Esc to cancel")
TRUST = "  Do you trust the files in this folder?\n  ❯ 1. Yes, proceed\n    2. No, exit"
BYPASS = "  in Bypass Permissions mode.\n  ❯ 1. No, exit\n    2. Yes, I accept\n  Enter to confirm"


class TestLiveDialogOnly(unittest.TestCase):
    """Reviewer P1: a resolved dialog still visible above the live one must not
    feed the buttons, even though the prompt fingerprint is identical."""

    def test_only_the_block_with_the_caret_is_parsed(self):
        self.assertEqual(G.parse_options(TWO_DIALOGS), (["Production", "Staging"], 0))

    def test_the_card_is_built_from_the_live_dialog(self):
        r = req("selection", TWO_DIALOGS)
        self.assertEqual(r.kind, "choice")
        self.assertEqual([a.label for a in r.actions], ["Production", "Staging", "Open terminal"])
        self.assertEqual(r.message, "Select a deployment")
        self.assertEqual(G.keys_for(clicked(r, "opt2"), TWO_DIALOGS, "blocked-human"), ["Down", "Enter"])

    def test_no_caret_anywhere_falls_back_to_the_last_block(self):
        flat = TWO_DIALOGS.replace("  ❯ 1. Production", "    1. Production")
        self.assertEqual(G.parse_options(flat), (["Production", "Staging"], None))


class TestNeverAOneClickOnATrustOrSpendGate(unittest.TestCase):
    """Reviewer blocker: a numbered rendering of a trust / bypass / credit dialog
    must still keep the blocked card, whatever its options say."""

    def test_trust_bypass_fable_and_session_limit_keep_the_blocked_card(self):
        for gate, prompt in (("folder-trust", TRUST), ("bypass-permissions", BYPASS),
                             ("fable-limit-unfocused", FABLE), ("fable-limit", FABLE),
                             ("session-limit", "  You've hit your usage limit\n  ❯ 1. Upgrade\n    2. Wait"),
                             ("selection", "  You've hit your 5-hour limit · resets 8:50pm\n"
                                           "  ❯ 1. Upgrade\n    2. Wait")):
            r = req(gate, prompt)
            self.assertEqual(r.kind, G.FALLBACK_KIND, gate)
            self.assertEqual([a.id for a in r.actions], ["open_terminal"], gate)
            self.assertIsNone(G.keys_for(clicked(r, "opt1"), prompt, "blocked-human"), gate)

    def test_a_trust_dialog_labelled_selection_still_gets_no_button(self):
        """The classifier picks the match nearest the bottom, so a numbered trust dialog is
        labelled `selection`; the text, not the label, must keep the button off it."""
        for gate in ("selection", "permission", "unknown"):
            r = req(gate, TRUST)
            self.assertEqual(r.kind, G.FALLBACK_KIND, gate)
            self.assertEqual([a.id for a in r.actions], ["open_terminal"], gate)
            r = req(gate, BYPASS)
            self.assertEqual([a.id for a in r.actions], ["open_terminal"], gate)

    def test_the_allowlist_is_the_only_way_in(self):
        self.assertEqual(G.SEMANTIC_GATES, {"permission", "selection", "press-enter", "login"})


class TestNoCaretKeepsTheBlockedCard(unittest.TestCase):
    """Without a caret keys_for can never answer, so the card must not offer a button."""

    def test_options_without_a_caret_get_no_buttons(self):
        flat = PERM.replace("  ❯ 1. Yes", "    1. Yes")
        r = req("permission", flat)
        self.assertEqual(r.kind, G.FALLBACK_KIND)
        self.assertEqual([a.id for a in r.actions], ["open_terminal"])
        self.assertEqual(r.message, FALLBACK)

    def test_a_dashed_rule_is_frame_not_question(self):
        dashed = "  " + "╌" * 40 + "\n  Do you want to proceed?\n  ❯ 1. Yes\n    2. No"
        self.assertEqual(G.question(dashed, "d"), "Do you want to proceed?")


# A long option hard-wraps under its own label; every option must survive (V42).
WRAPPED = ("  Do you want to proceed?\n"
           "  \u276f 1. Yes, and allow this command for the rest of\n"
           "       this session\n"
           "    2. Yes\n"
           "    3. No, and tell Claude what to do differently\n"
           "  Enter to confirm")


class TestWrappedOptionLabels(unittest.TestCase):
    """V42: a wrapped label used to end the option block, so parse_options read only the
    run after the wrap -- the options before it vanished and the rest were renumbered."""

    def test_every_option_survives_a_wrapped_label(self):
        labels, caret = G.parse_options(WRAPPED)
        self.assertEqual(labels, [
            "Yes, and allow this command for the rest of this session",
            "Yes",
            "No, and tell Claude what to do differently",
        ])
        self.assertEqual(caret, 0)

    def test_the_card_offers_one_button_per_terminal_option(self):
        r = req("selection", WRAPPED)
        self.assertEqual([a.label for a in r.actions], [
            "Yes, and allow this command for the rest of this session",
            "Yes",
            "No, and tell Claude what to do differently",
            "Open terminal",
        ])

    def test_a_click_still_answers_the_right_row(self):
        r = req("selection", WRAPPED)
        self.assertEqual(G.keys_for(clicked(r, "opt3"), WRAPPED, "blocked-human"),
                         ["Down", "Down", "Enter"])

    def test_a_stale_dialog_above_is_still_excluded(self):
        """The control the wrap fix must not break: an answered dialog scrolled above
        the live one is separated by prose at column 0, which still ends the block."""
        self.assertEqual(G.parse_options(TWO_DIALOGS), (["Production", "Staging"], 0))


if __name__ == "__main__":
    unittest.main()
