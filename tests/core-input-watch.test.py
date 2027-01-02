#!/usr/bin/env python3
"""Tests for src/core-input-watch.py — the core supervisor MONITOR (M1).

classify() fixtures are the ACTUAL tmux panes captured from the bundled core on
the Mac mini 2026-07-14 while driving the first-run gates by hand
(bypass-permissions, /login, paste-code, login-success) plus the two states that
must NEVER flag: the idle "ready for a task" prompt and normal agent output.

compose_state() tests exercise the full state machine (crashed / blocked-human /
blocked-known / logged-out / gateway-down / idle-ready / running / hung).

Run: python3 tests/core-input-watch.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import json
import os
import re
import sys
import unittest
import unittest.mock
from pathlib import Path as _Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_HERE, "..", "src", "core-input-watch.py")
_spec = importlib.util.spec_from_file_location("core_input_watch", _SRC)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
classify = _mod.classify
compose_state = _mod.compose_state
auto_answer = _mod.auto_answer
main = _mod.main

_BYPASS = ("  in Bypass Permissions mode.\n  https://code.claude.com/docs/en/security\n"
           "  ❯ 1. No, exit\n    2. Yes, I accept\n  Enter to confirm · Esc to cancel")
_LOGIN_MENU = ("  Login\n  Select login method:\n  ❯ 1. Claude account with subscription\n"
               "    2. Anthropic Console account\n  Esc to cancel")
_PASTE = ("  Login\n  Browser didn't open? Use the url below to sign in\n"
          "https://claude.com/cai/oauth/authorize?code=true\n"
          "  Paste code here if prompted >\n  Esc to cancel")
_PRESS_ENTER = ("  Login\n  Logged in as x@example.com\n  Login successful. Press Enter to continue…")
_IDLE = ("──────── sutando-core ──\n❯ \n────────\n"
         "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
_IDLE_LOGGEDOUT = _IDLE + "\n     Not logged in · Run /login"
_WORKING = ("⏺ Bash(WS=... echo WORKSPACE=...)\n  ⎿  WORKSPACE=/Users/x\n     HOST=mini\n     … +39 lines")
# The usage-limit screen (owner screenshot 2026-09-02, Qingyuns-MacBook-Pro core):
# a wait/spend decision that the relay had been reporting as a LOGIN gate.
_SESSION_LIMIT = ("● Monitor event: \"Streaming task watcher\"\n"
                  "  ⎿  You've hit your session limit · resets 12:10pm\n"
                  "     (America/Los_Angeles)\n"
                  "     /usage-credits to finish what you're working on.\n"
                  "  Continuing automatically at 12:10pm · esc to cancel")
# A real mid-session permission prompt rendered ABOVE the persistent idle footer
# (review repro 2026-07-14). The footer's await-affordance must NOT suppress it.
_PERMISSION_WITH_FOOTER = (
    "  Do you want to proceed?\n  Allow this action\n  Esc to cancel\n"
    "  ────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
# Claude Code's Fable weekly-limit dialog, reconstructed from the CLI bundle (v2.1.258),
# not captured live: "Switch to <fallback> and continue" is focused by default.
_FABLE_LIMIT = ("  You've reached your Fable limit\n"
                "  You've used your included Fable usage for this week. Continuing on Fable 5.1 uses\n"
                "  usage credits — you have $0.00 in credits.\n"
                "  ❯ Switch to Opus 5 and continue\n"
                "    Continue with Fable 5.1\n"
                "  Esc to cancel")
# The same dialog under a select-list footer, in case the generic one is not rendered.
_FABLE_LIMIT_SELECT_FOOTER = _FABLE_LIMIT.rsplit("\n", 1)[0] + "\n  ↑/↓ to navigate · Enter to select"
# The caret on the PAYING option (rui, #3739): Enter here spends credits, so this
# must be a human gate however the text around it reads.
_FABLE_LIMIT_UNFOCUSED = _FABLE_LIMIT.replace(
    "  ❯ Switch to Opus 5 and continue\n    Continue with Fable 5.1",
    "    Switch to Opus 5 and continue\n  ❯ Continue with Fable 5.1")
assert _FABLE_LIMIT_UNFOCUSED != _FABLE_LIMIT
# A worker seat's turn opened by a Monitor event and refused at the Fable weekly limit,
# as the session transcript recorded it on 2026-09-28; the pane layout is reconstructed.
_FABLE_REFUSED_MONITOR = (
    "⏺ Monitor event: \"Streaming task watcher (worker 17c6c322 inbox)\"\n\n"
    "⏺ You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.\n\n"
    "✻ Worked for 0s\n\n" + _IDLE)
# A worker's pane on 2026-10-19: every refused turn, Monitor-event ones included, ends on the
# refusal as its own ⎿ line; the subagent's error above it quotes the same text mid-line.
_FABLE_AGENT_ERROR = ("⏺ Agent \"...\" failed: Agent terminated early due to an API error: You've reached your Fable\n"
                      "limit. Run /usage-credits to continue or switch models with /model. "
                      "(error type rate_limit, HTTP 429, ...)\n")


def _own(pane):
    """`pane` with its Fable refusal drawn as Claude Code draws its own errors: the words in the error colour."""
    return re.sub(r"(?m)^(\s*[⏺⎿]\s+)(You've reached your Fable[^\n]*(?:\n  [^\n]+)?)", "\\1\x1b[38;5;211m\\2\x1b[39m", pane)


_FABLE_REFUSAL_LINE = "  ⎿  You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.\n"
_FABLE_REFUSED_20261019 = (
    _FABLE_AGENT_ERROR + _FABLE_REFUSAL_LINE + "\n"
    "✻ Worked for 1s · done 4:32 PM\n\n"
    "⏺ Monitor event: [Monitor expired after 30m ...]\n" + _FABLE_REFUSAL_LINE + "\n"
    "✻ Crunched for 1s · done 4:47 PM\n\n" + _IDLE)
# The core's terminal on 2026-09-07 (#4015): every /startup was refused in 0-1s and the CLI
# went straight back to its idle footer, so no gate was ever on screen.
_REFUSAL_LINE = ("You're out of usage credits. Run /usage-credits to keep using Fable 5.1 "
                 "or /model to switch models.")
_IDLE_FOOTER = ("────────\n❯ \n────────\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
_REFUSED_TURNS = ("❯ /startup\n"
                  f"  ⎿  {_REFUSAL_LINE}\n"
                  "✻ Cooked for 1s · done 12:32 PM\n"
                  "❯ /startup\n"
                  f"  ⎿  {_REFUSAL_LINE}\n"
                  "✻ Cogitated for 0s · done 12:42 PM\n")
# A /startup that ran: agent output, a real duration, the same footer.
_STARTUP_OK_TURN = ("❯ /startup\n"
                    "● /startup complete: watcher streaming, 3 crons registered.\n"
                    "✻ Worked for 2m 14s · done 12:55 PM\n")


class TestClassify(unittest.TestCase):
    def test_completed_recap_and_control_are_idle(self):
        pane = ("❯ /proactive-loop\n"
                "※ recap: if you typed X in a worker window, press Enter there to send it.\n"
                "Nothing needs you this round.\n❯ \n⏵⏵ bypass permissions on · ← for agents")
        for frame in (pane, pane.replace("press Enter", "submit it")):
            with self.subTest(frame=frame):
                result = compose_state(frame, "idle", True, styled_pane=frame)
                self.assertEqual((result[0], result[2], result[3]), ("idle-ready", None, None))

    def test_real_unknown_dialogs_near_idle_chrome(self):
        footer = "⏵⏵ bypass permissions on · ← for agents"
        ghost = "❯ \x1b[2mshow me how to navigate\x1b[0m"
        for hint in ("Enter to confirm · Esc to cancel", "Keyboard: Enter to confirm",
                     "Keyboard: Enter to confirm.", "Keyboard: Enter to confirm your choice",
                     "Please press Enter to overwrite the file.",
                     "※ Please press Enter to overwrite the file.",
                     "※ recap: Please press Enter to overwrite the file."):
            for dialog in (hint, "Overwrite the existing config file?\n" + hint):
                for prefix, suffix in (("", ""), ("", "\n" + footer),
                                       ("", "\n" + ghost), ("", "\n❯ \n" + footer),
                                       (footer + "\n", "\n❯ ")):
                    styled = prefix + dialog + suffix
                    with self.subTest(frame=styled):
                        result = compose_state(_mod._ANSI_SGR.sub("", styled), "idle", True,
                                               styled_pane=styled)
                        self.assertEqual((result[0], result[3]), ("blocked-human", "unknown"))
                        self.assertIsNone(auto_answer(result[3]))

    def test_recap_requires_completion_and_preserves_other_dialogs(self):
        recap = "※ recap: if you typed X, press Enter there to send it."
        self.assertEqual(classify(recap + "\n❯ ")[0], "unknown")
        pane = recap + "\nNothing needs you this round.\nOverwrite the file?\nEnter to confirm\n❯ "
        self.assertEqual(compose_state(pane, "idle", True)[3], "unknown")

    def test_gate_composition_preserves_answer_policy(self):
        for pane, kind, state, answer in (
                (_PERMISSION_WITH_FOOTER, "permission", "blocked-human", None),
                (_LOGIN_MENU, "login", "blocked-human", None),
                (_BYPASS, "bypass-permissions", "blocked-known", None),
                (_PRESS_ENTER, "press-enter", "blocked-known", "Enter")):
            with self.subTest(kind=kind):
                result = compose_state(pane, "idle", True)
                self.assertEqual((result[0], result[3]), (state, kind))
                self.assertEqual(auto_answer(kind), answer)

    def test_bypass_flags(self):
        self.assertEqual(classify(_BYPASS)[0], "bypass-permissions")

    def test_login_menu_flags(self):
        self.assertEqual(classify(_LOGIN_MENU)[0], "login")

    def test_paste_flags(self):
        self.assertEqual(classify(_PASTE)[0], "login")

    def test_press_enter_flags(self):
        self.assertEqual(classify(_PRESS_ENTER)[0], "press-enter")

    def test_idle_does_not_flag(self):
        self.assertIsNone(classify(_IDLE))

    def test_working_does_not_flag(self):
        self.assertIsNone(classify(_WORKING))

    def test_empty_does_not_flag(self):
        self.assertIsNone(classify(""))

    def test_permission_prompt_above_footer_is_not_suppressed(self):
        # Regression (review 2026-07-14): the idle-footer suppression must not hide a
        # real permission prompt just because the persistent footer is also present.
        hit = classify(_PERMISSION_WITH_FOOTER)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "permission")

    def test_permission_with_footer_composes_blocked_human(self):
        st, _d, prompt, kind = compose_state(_PERMISSION_WITH_FOOTER, "working", True)
        self.assertEqual(st, "blocked-human")
        self.assertEqual(kind, "permission")
        self.assertIsNotNone(prompt)

    def test_idle_with_await_token_still_does_not_flag(self):
        # The idle prompt can carry an await-hint-like token ("to accept") without
        # being a real gate — the _IDLE guard must still suppress it (never nag the
        # user on the ready-for-a-task prompt).
        idle_hint = ("  ⏵⏵ bypass permissions on (shift+tab to cycle) · "
                     "press tab to accept · ← for agents")
        self.assertIsNone(classify(idle_hint))

    def test_prose_asking_the_owner_to_accept_is_not_a_gate(self):
        for words in ("You need to accept the invite in s.space first.",
                      "Ask the owner to accept the invite, then retry."):
            for footer in ("", "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"):
                pane = ("⏺ Done. I published the page and sent the invite.\n  " + words
                        + "\n────────\n❯ \n────────" + footer)
                with self.subTest(words=words, footer=footer):
                    self.assertIsNone(classify(pane))

    def test_key_hint_to_accept_still_flags(self):
        for hint in ("Press Tab to accept", "Enter to accept · Esc to cancel"):
            with self.subTest(hint=hint):
                self.assertIsNotNone(classify("  Apply the suggested edit?\n  " + hint))

    def test_session_limit_flags_as_its_own_kind(self):
        self.assertEqual(classify(_SESSION_LIMIT)[0], "session-limit")

    def test_session_limit_wins_over_stale_login_text_above_it(self):
        # The live misfire: an earlier /login menu still in the pane scrollback
        # made the limit screen read as "login". The limit must win.
        pane = _LOGIN_MENU + "\n" + _SESSION_LIMIT
        self.assertEqual(classify(pane)[0], "session-limit")

    def test_stale_limit_text_does_not_outrank_a_live_login_gate(self):
        # The symmetric twin (rui + sonichi, #3730): a full limit screen left in
        # scrollback above a live login menu; the live gate is the lower one.
        pane = _SESSION_LIMIT + "\n" + _LOGIN_MENU
        self.assertEqual(classify(pane)[0], "login")

    def test_session_limit_is_a_human_gate_never_auto_answered(self):
        st, detail, _p, kind = compose_state(_SESSION_LIMIT, "working", True)
        self.assertEqual((st, kind), ("blocked-human", "session-limit"))
        self.assertIn("session-limit", detail)
        self.assertIsNone(auto_answer("session-limit"))

    def test_fable_limit_flags_as_its_own_kind(self):
        self.assertEqual(classify(_FABLE_LIMIT)[0], "fable-limit")
        self.assertEqual(classify(_FABLE_LIMIT_SELECT_FOOTER)[0], "fable-limit")

    def test_fable_limit_is_a_known_gate_answered_with_enter(self):
        # Enter takes the default-focused "Switch to <fallback> and continue": it
        # spends nothing and keeps the core working (owner 2026-09-02).
        st, _d, _p, kind = compose_state(_FABLE_LIMIT, "working", True)
        self.assertEqual((st, kind), ("blocked-known", "fable-limit"))
        self.assertEqual(auto_answer("fable-limit"), "Enter")

    def test_fable_limit_with_the_caret_elsewhere_is_a_human_gate(self):
        # Same dialog, caret on "Continue with Fable": Enter would spend credits.
        kind, _ = classify(_FABLE_LIMIT_UNFOCUSED)
        self.assertEqual(kind, "fable-limit-unfocused")
        st, _d, _p, k = compose_state(_FABLE_LIMIT_UNFOCUSED, "working", True)
        self.assertEqual((st, k), ("blocked-human", "fable-limit-unfocused"))
        self.assertIsNone(auto_answer("fable-limit-unfocused"))
        self.assertIsNone(_mod.answer_step("blocked-known", "fable-limit-unfocused", "p", None))

    def test_switch_text_without_the_caret_is_not_the_answerable_kind(self):
        # The switch phrase alone (scrollback, an unfocused row) must not read as focus.
        pane = "  Switch to Opus 5 and continue\n  Esc to cancel"
        self.assertNotEqual((classify(pane) or (None,))[0], "fable-limit")

    def test_a_focused_switch_line_on_some_other_dialog_is_never_typed_at(self):
        # sonichi (#3739): a dialog whose own text says it discards work carried the
        # same "Switch to … and continue" row; without the Fable text it is unknown.
        pane = ("  This will discard local changes\n"
                "  ❯ Switch to origin/main and continue\n    Cancel\n  Esc to cancel")
        kind, _ = classify(pane)
        self.assertNotIn(kind, ("fable-limit", "fable-limit-unfocused"))
        self.assertIsNone(auto_answer(kind))

    def test_a_resolved_fable_dialog_above_another_dialog_does_not_vouch_for_it(self):
        # sonichi's residual: the Fable text still inside the tail, then a NEW dialog
        # with its own focused switch row. Co-presence is not adjacency.
        pane = (_FABLE_LIMIT.replace("  ❯ Switch to Opus 5 and continue", "    Switch to Opus 5 and continue")
                .rsplit("\n", 1)[0]
                + "\n  [resolved]\n  This will discard local changes\n"
                  "  ❯ Switch to origin/main and continue\n    Cancel\n  Esc to cancel")
        kind, _ = classify(pane)
        self.assertEqual(kind, "unknown")
        self.assertIsNone(auto_answer(kind))
        # ...while the real dialog, whose body wraps onto a second line, still qualifies.
        wrapped = _FABLE_LIMIT.replace("uses\n  usage credits", "uses\n  usage\n  credits")
        self.assertEqual(classify(wrapped)[0], "fable-limit")

    def test_a_monitor_started_turn_refused_at_the_fable_limit_is_switched(self):
        # A worker's turn opens on a Monitor event, not a `❯` line, and the CLI refuses it
        # with one plain line and no dialog (worker seat 2026-09-28).
        st, _d, prompt, kind = compose_state(_FABLE_REFUSED_MONITOR, "idle", True, styled_pane=_own(_FABLE_REFUSED_MONITOR))
        self.assertEqual((st, kind), ("blocked-known", "fable-limit-refused"))
        self.assertIn("reached your Fable limit", prompt)
        self.assertIsNone(auto_answer("fable-limit-refused"), "nothing is typed for it unseen: limit_auto_switch reads the menu first")

    def test_the_2026_10_19_worker_pane_is_switched(self):
        st, _d, prompt, kind = compose_state(_FABLE_REFUSED_20261019, "idle", True, styled_pane=_own(_FABLE_REFUSED_20261019))
        self.assertEqual((st, kind), ("blocked-known", "fable-limit-refused"))
        self.assertTrue(prompt.startswith("You've reached your Fable limit"), prompt)
        # The first refused turn alone, its own ⎿ line under the subagent's error, fires too.
        first = _FABLE_AGENT_ERROR + _FABLE_REFUSAL_LINE + "\n✻ Worked for 1s · done 4:32 PM\n\n" + _IDLE
        self.assertEqual(compose_state(first, "idle", True, styled_pane=_own(first))[3], "fable-limit-refused")

    def test_a_subagent_error_quoting_the_refusal_is_not_the_session_refused(self):
        # The quote mid-line, whether its line goes on past `/model.` or stops there.
        for agent in (_FABLE_AGENT_ERROR, _FABLE_AGENT_ERROR.replace(" (error type rate_limit, HTTP 429, ...)", "")):
            pane = agent + "\n✻ Worked for 1s · done 4:32 PM\n\n" + _IDLE
            self.assertIsNone(_mod.fable_refusal(pane, _own(pane)), agent)
            self.assertNotEqual(compose_state(pane, "idle", True, styled_pane=_own(pane))[3], "fable-limit-refused")

    def test_continue_waits_for_the_switch_to_settle(self):
        pending = {"key": ("continue", "Enter"), "at": 100.0}
        # A picker or a still-running switch keeps it pending; idle-ready sends it once.
        self.assertEqual(_mod.follow_up_step(pending, "blocked-human", 101.0, _IDLE), (None, pending))
        self.assertEqual(_mod.follow_up_step(pending, "running", 101.0, _IDLE), (None, pending))
        self.assertEqual(_mod.follow_up_step(pending, "idle-ready", 102.0, _IDLE), (("continue", "Enter"), None))
        # Past the window it is dropped unsent, whatever the pane then reads.
        self.assertEqual(_mod.follow_up_step(pending, "idle-ready", 100.0 + _mod.FOLLOW_UP_WINDOW_S + 1, _IDLE),
                         (None, None))
        self.assertEqual(_mod.follow_up_step(None, "idle-ready", 102.0, _IDLE), (None, None))

    def test_a_retyped_switch_stays_in_its_episode_until_a_long_gap(self):
        gap = _mod.TYPED_EPISODE_GAP_S
        self.assertEqual(_mod.typed_episode(None, None, 100.0), 100.0)
        self.assertEqual(_mod.typed_episode(100.0, 100.0, 100.0 + _mod.TYPED_ANSWER_COOLDOWN_S + 5), 100.0)
        self.assertEqual(_mod.typed_episode(700.0, 100.0, 700.0 + gap), 100.0)
        self.assertEqual(_mod.typed_episode(700.0, 100.0, 700.0 + gap + 1), 700.0 + gap + 1)

    def test_a_draft_at_idle_ready_keeps_continue_unsent(self):
        pending = {"key": ("continue", "Enter"), "at": 100.0}
        draft = _IDLE.replace("❯ ", "❯ half-typed reply")
        self.assertEqual(compose_state(draft, "idle", True)[0], "idle-ready")
        self.assertEqual(_mod.follow_up_step(pending, "idle-ready", 102.0, draft), (None, pending))
        # The draft outlasting the window drops it unsent; the draft is never submitted.
        self.assertEqual(_mod.follow_up_step(pending, "idle-ready", 100.0 + _mod.FOLLOW_UP_WINDOW_S + 1, draft),
                         (None, None))
        self.assertEqual(_mod.follow_up_step(pending, "idle-ready", 103.0, _IDLE), (("continue", "Enter"), None))

    def test_the_refusal_wrapped_over_two_lines_is_still_seen(self):
        pane = _FABLE_REFUSED_MONITOR.replace(" or switch models", "\n  or switch models")
        self.assertEqual(compose_state(pane, "idle", True, styled_pane=_own(pane))[3], "fable-limit-refused")

    def test_a_tool_output_quoting_the_refusal_is_not_a_refusal(self):
        pane = _FABLE_REFUSED_MONITOR.replace(
            "⏺ You've reached", "⏺ Bash(grep -r Fable limit src/)\n  ⎿  You've reached")
        self.assertNotEqual(compose_state(pane, "idle", True, styled_pane=_own(pane))[3], "fable-limit-refused")

    def test_the_refusal_followed_by_later_output_is_not_current(self):
        pane = _FABLE_REFUSED_MONITOR.replace(
            "✻ Worked for 0s", "⏺ Done — PR opened.\n\n✻ Worked for 4m 12s")
        self.assertNotEqual(compose_state(pane, "idle", True, styled_pane=_own(pane))[3], "fable-limit-refused")

    def test_a_typed_draft_blocks_the_switch(self):
        pane = _FABLE_REFUSED_MONITOR.replace("❯ \n", "❯ half-typed reply\n")
        self.assertNotEqual(compose_state(pane, "idle", True, styled_pane=_own(pane))[3], "fable-limit-refused")

    def test_send_keys_gives_a_line_to_the_guarded_sender_and_presses_a_key_itself(self):
        from unittest.mock import patch
        calls = []

        class _R:
            returncode, stdout, stderr = 0, "", ""
        orig_run, orig_sleep = _mod.subprocess.run, _mod.time.sleep
        _mod.subprocess.run = lambda argv, **kw: calls.append(argv) or _R()
        _mod.time.sleep = lambda s: None
        try:
            with patch.object(_mod.cli_wedge, "core_target", return_value="=seat:0"):
                self.assertTrue(_mod.send_keys("/s", "seat", "Enter"))
                with patch.object(_mod, "session_runtime", return_value=None):
                    self.assertTrue(_mod.send_keys("/s", "seat", ("/model opus", "Enter")))
                for bad in (("/model opus",), ("/model opus", "Enter", "continue", "Enter")):
                    with self.assertRaises(ValueError):
                        _mod.send_keys("/s", "seat", bad)
        finally:
            _mod.subprocess.run, _mod.time.sleep = orig_run, orig_sleep
        argv = __import__("tmux_pane_keys").argv
        self.assertEqual(calls[0], argv("/s", "=seat:0", "Enter"))
        self.assertEqual([c[2:4] for c in calls[1:]], [["seat", "/model opus"]])
        for call in calls[1:]:
            self.assertTrue(call[1].endswith("scripts/tmux-send-line.sh"))
            self.assertEqual(call[4:], ["--runtime", "claude", "--socket", "/s", "--refuse-if-pending", "--only-while", "true"])

    def test_fable_limit_and_session_limit_stay_distinct(self):
        # One is a switch the monitor may take; the other is a wait/spend decision.
        self.assertEqual(classify(_FABLE_LIMIT)[0], "fable-limit")
        self.assertEqual(classify(_SESSION_LIMIT)[0], "session-limit")
        self.assertIsNone(auto_answer("session-limit"))

    def test_unforeseen_prompt_surfaces_as_unknown(self):
        # No matching signature, but an input affordance is present and it is NOT
        # the idle prompt → must surface as "unknown" (owner's no-dead-end rule),
        # never fall through silently.
        novel = "  Overwrite the existing config file?\n  (Enter to confirm · Esc to cancel)"
        hit = classify(novel)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")

    # Real `tmux capture-pane -e -p` byte format (nbsp after the glyph, SGR 2
    # dim): text coincidentally contains an await-hint phrase, nothing else around.
    GHOST_NO_FOOTER_STYLED = "❯\xa0\x1b[2mshow me how to navigate the codebase\x1b[0m"
    GHOST_NO_FOOTER_PLAIN = _mod._ANSI_SGR.sub("", GHOST_NO_FOOTER_STYLED)

    def test_ghost_suggestion_with_no_footer_is_idle_when_styled_capture_given(self):
        self.assertIsNone(classify(self.GHOST_NO_FOOTER_PLAIN, self.GHOST_NO_FOOTER_STYLED))

    def test_ghost_suggestion_with_no_footer_without_a_styled_capture_stays_unknown(self):
        # Documents the prior (unfixed) behavior for a caller with no styled capture
        # to offer: unchanged, not silently "fixed" by this feature.
        hit = classify(self.GHOST_NO_FOOTER_PLAIN)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")

    def test_a_real_typed_draft_with_no_footer_still_surfaces_as_unknown(self):
        # Same text, typed for real (no dim span to strip): must not be
        # suppressed just because it happens to contain an await-hint phrase.
        draft = "❯\xa0show me how to navigate the codebase"
        hit = classify(draft, draft)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")

    # An empty "❯ " (no dim span -- nothing stripped) with a real dialog's hint
    # below it: no ghost/placeholder span here to vouch for it, so stays blocked.
    EMPTY_COMPOSER_REAL_DIALOG = "❯ \nEnter to confirm · Esc to cancel"

    def test_empty_composer_with_a_real_dialog_hint_below_stays_blocked(self):
        hit = classify(self.EMPTY_COMPOSER_REAL_DIALOG)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")

    def test_empty_composer_with_a_real_dialog_hint_below_stays_blocked_even_styled(self):
        # Same pane as both plain and styled: no SGR anywhere, so there is no
        # dim span to find regardless of which capture mode produced it.
        hit = classify(self.EMPTY_COMPOSER_REAL_DIALOG, self.EMPTY_COMPOSER_REAL_DIALOG)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")

    def test_an_unforeseen_dialog_above_a_ghost_composer_stays_blocked(self):
        # A real dialog sitting in scrollback above an unrelated ghost
        # suggestion must not be silenced by the composer's own placeholder.
        dlg = ("Allow the frobnicator to rewrite settings?\n  1. Yes\n  2. No\n"
               "Enter to confirm · Esc to cancel\n")
        styled = dlg + self.GHOST_NO_FOOTER_STYLED
        plain = _mod._ANSI_SGR.sub("", styled)
        hit = classify(plain, styled)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "unknown")


class TestEscapeStrippingIsComplete(unittest.TestCase):
    """qingyun-wu's PR review: tmux 3.6a's `-e` can emit colon-separated SGR
    params and OSC 8 hyperlinks, neither of which the plain `\\x1b\\[[0-9;]*m`
    pattern matched -- residual bytes would reach every matcher, not just the
    ghost check."""

    def test_colon_separated_sgr_is_stripped(self):
        self.assertEqual(_mod._ANSI_SGR.sub("", "\x1b[4:3mhello\x1b[0m"), "hello")

    def test_osc8_hyperlink_is_stripped_bel_and_st_terminated(self):
        st = "\x1b]8;;http://example.com\x1b\\click\x1b]8;;\x1b\\"
        bel = "\x1b]8;;http://example.com\x07click\x1b]8;;\x07"
        self.assertEqual(_mod._ANSI_SGR.sub("", st), "click")
        self.assertEqual(_mod._ANSI_SGR.sub("", bel), "click")

    def test_a_known_gate_beside_an_osc8_link_still_classifies(self):
        # The link text sits right next to the gate's own row; stray escape
        # bytes left behind would break the `^\s*❯` / signature matchers.
        link = "\x1b]8;;https://code.claude.com/docs\x1b\\docs\x1b]8;;\x1b\\"
        styled = _BYPASS.replace("https://code.claude.com/docs/en/security", link)
        plain = _mod._ANSI_SGR.sub("", styled)
        self.assertEqual(classify(plain, styled)[0], "bypass-permissions")

    def test_a_stray_line_outside_the_tail_window_is_not_consulted(self):
        # A `styled_pane` one line longer than `pane` -- never a real
        # co-derived capture -- must not let that extra line decide anything.
        plain = TestClassify.GHOST_NO_FOOTER_PLAIN
        mismatched_styled = TestClassify.GHOST_NO_FOOTER_STYLED + "\n❯ a totally different later line"
        # Scoped to the one real line: the ghost suggestion, correctly idle.
        self.assertIsNone(classify(plain, mismatched_styled))


class TestGhostComposerComposeState(unittest.TestCase):
    """compose_state()-level regression: with the real monitor loop now passing a
    styled capture through, the ghost suggestion must compose to a non-blocking
    state instead of blocked-human/unknown."""

    STYLED = TestClassify.GHOST_NO_FOOTER_STYLED
    PLAIN = TestClassify.GHOST_NO_FOOTER_PLAIN

    def test_without_styled_pane_it_falsely_blocks(self):
        st, _d, _p, kind = compose_state(self.PLAIN, "idle", True)
        self.assertEqual(st, "blocked-human")
        self.assertEqual(kind, "unknown")

    def test_with_styled_pane_it_does_not_block(self):
        st, *_ = compose_state(self.PLAIN, "idle", True, styled_pane=self.STYLED)
        self.assertNotEqual(st, "blocked-human")



# The core reading a test file mid-turn: its tool output quotes a boxed selection
# dialog, caret and key hints included, above the live spinner and empty composer.
_TOOL_OUTPUT_DIALOG = (
    "⏺ Read(tests/core-input-watch.test.py)\n"
    "  ⎿  ╭───────────────────────────────────────────────────╮\n"
    "     │ Overwrite the existing config file?               │\n"
    "     │ ❯ 1. Yes                                          │\n"
    "     │   2. No                                           │\n"
    "     │ Enter to select · ↑/↓ to navigate · Esc to cancel │\n"
    "     ╰───────────────────────────────────────────────────╯\n")
_SPINNER = "✻ Perambulating… (1m 46s · ↓ 2.1k tokens · esc to interrupt)\n"
_LIVE_SELECTION = ("  Overwrite the existing config file?\n"
                   "  ❯ 1. Yes\n    2. No\n"
                   "  Enter to select · ↑/↓ to navigate · Esc to cancel")


class TestToolOutputIsNotAGate(unittest.TestCase):
    """A dialog quoted in tool output is transcript; only rows below the turn's
    spinner or completion line are the live input region."""

    def test_working_pane_quoting_a_dialog_is_running_not_blocked_human(self):
        pane = _TOOL_OUTPUT_DIALOG + _SPINNER + _IDLE_FOOTER
        self.assertIsNone(classify(pane))
        st, _d, prompt, kind = compose_state(pane, "working", True)
        self.assertEqual((st, kind, prompt), ("running", None, None))

    def test_finished_turn_quoting_a_dialog_is_idle_ready(self):
        pane = _TOOL_OUTPUT_DIALOG + "✻ Worked for 2m 14s · done 12:55 PM\n" + _IDLE_FOOTER
        self.assertIsNone(classify(pane))
        self.assertEqual(compose_state(pane, "idle", True)[0], "idle-ready")

    def test_a_real_selection_below_quoted_output_still_flags(self):
        pane = _TOOL_OUTPUT_DIALOG + _SPINNER + _LIVE_SELECTION
        kind, excerpt = classify(pane)
        self.assertEqual(kind, "selection")
        self.assertNotIn("Read(", excerpt)
        self.assertEqual(compose_state(pane, "working", True)[0], "blocked-human")

    def test_a_real_permission_prompt_mid_turn_still_flags(self):
        pane = (_TOOL_OUTPUT_DIALOG + _SPINNER + "⏺ Bash(rm -rf build)\n"
                "  Do you want to proceed?\n  Allow this action\n  Esc to cancel")
        self.assertEqual(compose_state(pane, "working", True)[:4:3], ("blocked-human", "permission"))

# Live Claude Code v2.1.296 shapes: the spinner row carries no "esc to interrupt";
# the busy footer below it does.
_LIVE_SPINNER = "✳ Moonwalking… (15s · ↓ 237 tokens)\n"
_BUSY_FOOTER = "  ⏵⏵ bypass permissions on · 1 monitor · esc to interrupt · ← for agents\n"


class TestTheBusyFooterIsNotTheTurnRow(unittest.TestCase):
    """The live region is cut at the spinner, never at the footer: a dialog drawn
    between them is live, and tool output above the spinner is transcript."""

    LOGIN_PANE = (
        "───────────────────────────────── sutando-core ─\n"
        "Browser didn't open? Use the url below to sign in:\n"
        "https://claude.ai/oauth/authorize?code=true&client_id=abc&scope=user%3Aprofile\n"
        "Paste code here if prompted > \n"
        "Esc to cancel\n"
        "  ⏵⏵ bypass permissions on · 1 monitor · esc to interrupt · ← for agents\n"
        "[sutando-c0:2.1.261* 2:monitor                       \"✳ sutando-core\" 00:55 06-Sep-26\n")
    PERMISSION_UNDER_SPINNER = (
        _TOOL_OUTPUT_DIALOG + _LIVE_SPINNER + "⏺ Bash(rm -rf build)\n"
        "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n"
        "  Esc to cancel · Tab to amend\n" + _BUSY_FOOTER)

    def verdicts(self, pane):
        v = _mod._pg_classify_pane(pane, _mod.CLAUDE)
        return (classify(pane) or (None,))[0], compose_state(pane, "working", True)[0], f"{v.state}:{v.reason}"

    def test_login_dialog_above_the_busy_footer_is_login(self):
        self.assertEqual(self.verdicts(self.LOGIN_PANE), ("login", "blocked-human", "busy:login"))

    def test_permission_dialog_between_spinner_and_busy_footer_is_blocked_human(self):
        kind, state, verdict = self.verdicts(self.PERMISSION_UNDER_SPINNER)
        self.assertIn(kind, ("selection", "permission"))
        self.assertEqual((state, verdict), ("blocked-human", "busy:selection"))

    def test_quoted_dialog_above_the_live_spinner_is_running(self):
        pane = _TOOL_OUTPUT_DIALOG + _LIVE_SPINNER + _BUSY_FOOTER
        self.assertEqual(self.verdicts(pane), (None, "running", "busy:working"))


# A finished turn whose verb is not ASCII, under the agent's own reply quoting a key hint.
_ACCENTED_DONE = "  ✻ Sautéed for 1m 4s · done 9:32 AM · 1 shell still running"
_QUOTED_HINT_TAIL = (
    '  Enter to accept the change", indented under a menu row. It checks that this line still raises'
    " no alert today, so a\n"
    "  later change in that behaviour will show up as a test failure.\n"
    "  The fix itself is unchanged. All 10 tests in that file pass and the repo's review checks pass.\n"
    + _ACCENTED_DONE + "\n")


class TestNonAsciiTurnVerb(unittest.TestCase):
    """The CLI's turn verb may carry any letter ("Sautéed", "Élucidating"): its row still
    cuts the transcript above it off from the live region."""

    def test_finished_turn_with_an_accented_verb_quoting_a_hint_is_idle(self):
        pane = (_QUOTED_HINT_TAIL + _IDLE_FOOTER
                + "\n  Sutando: idle                                                     [-]")
        self.assertIsNone(classify(pane))

    def test_accented_completion_row_is_a_finished_turn(self):
        for row in (_ACCENTED_DONE, _ACCENTED_DONE.split(" · 1 shell")[0]):
            with self.subTest(row=row):
                m = _mod.TURN_DONE.search(row)
                self.assertIsNotNone(m)
                self.assertEqual(m.group("dur"), "1m 4s")

    def test_accented_spinner_is_a_spinner_not_a_finished_turn(self):
        pg = sys.modules["delivery.pane_gate"]
        row = "✳ Élucidating… (5s · ↓ 237 tokens)"
        self.assertTrue(pg._SPINNER_ROW.search(row))
        self.assertFalse(_mod.TURN_DONE.search(row))
        self.assertIsNotNone(pg.turn_status([row, "  ⏵⏵ bypass permissions on"]))

    def test_decomposed_accents_and_combining_marks_read_as_letters(self):
        # "Saute\u0301ed" composes under NFC; Cyrillic stress (U+0301) has no precomposed form.
        for verb in ("Saute\u0301ed", "Ва\u0301рил"):
            with self.subTest(verb=verb):
                done = f"  ✻ {verb} for 1m 4s · done 9:32 AM · 1 shell still running"
                pane = (_QUOTED_HINT_TAIL.replace(_ACCENTED_DONE, done) + _IDLE_FOOTER
                        + "\n  Sutando: idle                                                     [-]")
                self.assertIsNone(classify(pane))
                self.assertEqual(_mod.TURN_DONE.match(done).group("dur"), "1m 4s")

    def test_a_decomposed_spinner_is_still_the_live_turn(self):
        pg = sys.modules["delivery.pane_gate"]
        for verb in ("E\u0301lucidating", "Ва\u0301рю"):
            row = f"✳ {verb}… (5s · ↓ 237 tokens)"
            with self.subTest(verb=verb):
                self.assertFalse(_mod.TURN_DONE.search(row))
                self.assertIsNotNone(pg.turn_status(["✻ Worked for 2s", row, "  ⏵⏵ bypass permissions on"]))


class TestUnobservedProbeIsNotHung(unittest.TestCase):
    """An unobserved process probe (tmux refused the client, binary missing) must
    hold, never become the RECOVER-facing `hung`; only a SEEN session with stale
    status is `hung`, and a server that answered "no session" is `crashed`."""

    def test_unobserved_probe_holds(self):
        st, detail, _p, kind = compose_state("", "unknown", True, process=None)
        self.assertEqual(st, "unobserved")
        self.assertIn("unobserved", detail)
        self.assertNotEqual(st, "hung")

    def test_present_and_stale_is_still_hung(self):
        st, *_ = compose_state("Running step 3...\n(no prompt, no footer)", "unknown", True, process=True)
        self.assertEqual(st, "hung")

    def test_definitive_absence_is_crashed(self):
        st, *_ = compose_state("", "offline", True, process=False)
        self.assertEqual(st, "crashed")

    def test_refused_client_through_derive_and_compose(self):
        """Full path: refused tmux client → runtime_health.derive() → compose_state()."""
        import subprocess as _sp
        import sys as _sys
        import tempfile
        from unittest import mock
        _sys.path.insert(0, os.path.join(_HERE, "..", "src"))
        import tmux_probe  # noqa: E402
        rh_spec = importlib.util.spec_from_file_location(
            "runtime_health_pin", os.path.join(_HERE, "..", "src", "runtime-health.py"))
        rh = importlib.util.module_from_spec(rh_spec); rh_spec.loader.exec_module(rh)
        tmp = tempfile.mkdtemp()
        # Every unrelated probe held healthy so only the process signal varies.
        with mock.patch.object(rh, "_resolve_workspace", lambda repo: tmp), \
             mock.patch.object(rh, "_gateway_running", lambda: True), \
             mock.patch.object(rh, "_ag2space_app_running", lambda *a: True), \
             mock.patch.object(rh, "_station_cached", lambda ws: True), \
             mock.patch.object(rh, "_heartbeat_fresh", lambda ws: True):
            def refused(*a, **k):
                return _sp.CompletedProcess(["tmux"], 1, "", "server exited unexpectedly\n")
            with mock.patch.object(tmux_probe.subprocess, "run", refused):
                base = rh.derive()
            self.assertEqual(base["health"], "unknown")
            self.assertIsNone(base["signals"]["process"])
            st, *_ = compose_state("", base["health"], True, process=base["signals"]["process"])
            self.assertEqual(st, "unobserved")

            def gone(*a, **k):
                return _sp.CompletedProcess(["tmux"], 1, "", "can't find session: sutando-core\n")
            with mock.patch.object(tmux_probe.subprocess, "run", gone):
                base = rh.derive()
            self.assertEqual(base["health"], "offline")
            self.assertIs(base["signals"]["process"], False)
            st, *_ = compose_state("", base["health"], True, process=base["signals"]["process"])
            self.assertEqual(st, "crashed")


class TestComposeState(unittest.TestCase):
    """compose_state REFINES runtime-health's coarse `base_health` (one shared
    derivation, #2092) into the 8 supervisor states — signature is
    (pane, base_health, gateway_alive). base_health ∈
    {offline, needs_login, working, idle, unknown}."""

    def test_crashed_when_base_offline(self):
        # runtime-health "offline" (no session) dominates everything.
        st, *_ = compose_state(_WORKING, "offline", gateway_alive=True)
        self.assertEqual(st, "crashed")

    def test_blocked_human_on_login(self):
        # An ACTIVE /login menu is finer than the coarse health → carry the prompt.
        st, detail, prompt, kind = compose_state(_LOGIN_MENU, "working", True)
        self.assertEqual(st, "blocked-human")
        self.assertEqual(kind, "login")
        self.assertIsNotNone(prompt)

    def test_blocked_known_on_bypass(self):
        st, _d, _p, kind = compose_state(_BYPASS, "working", True)
        self.assertEqual(st, "blocked-known")
        self.assertEqual(kind, "bypass-permissions")

    def test_logged_out_when_base_needs_login_no_active_gate(self):
        # Passive "Not logged in · Run /login" banner (no active menu) → the
        # base needs_login maps straight to logged-out.
        st, *_ = compose_state(_IDLE_LOGGEDOUT, "needs_login", True)
        self.assertEqual(st, "logged-out")

    def test_gateway_down_when_base_ok_gateway_dead(self):
        st, *_ = compose_state(_IDLE, "idle", gateway_alive=False)
        self.assertEqual(st, "gateway-down")

    def test_idle_ready_when_base_idle(self):
        st, *_ = compose_state(_IDLE, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_running_when_base_working(self):
        st, *_ = compose_state(_WORKING, "working", True)
        self.assertEqual(st, "running")

    def test_blocked_base_is_never_hung(self):
        # runtime-health "blocked" (queued tasks held behind the composer) must not fall
        # through to "unknown" -> hung, which reads as a wedge and invites a restart.
        st, detail, _p, kind = compose_state(_WORKING, "blocked", True)
        self.assertEqual(st, "blocked-known")
        self.assertIn("queued", detail)
        self.assertIsNone(kind)

    def test_hung_when_base_unknown(self):
        # runtime-health "unknown" = live session but stale/absent core-status
        # (wedged loop) → the supervisor's hung, carrying the pane tail. Uses a
        # WORKING (no-affordance) pane: no idle footer → genuinely wedged.
        st, _d, prompt, _k = compose_state(_WORKING, "unknown", True)
        self.assertEqual(st, "hung")
        self.assertIsNotNone(prompt)

    def test_idle_ready_overrides_stale_status_when_pane_is_idle(self):
        # #2112: a healthy core sitting at its idle prompt writes core-status
        # rarely, so runtime-health goes "unknown" (stale status) and WOULD be
        # falsely flagged hung (→ spurious ESCALATE / RECOVER). When the pane
        # POSITIVELY shows the idle-ready footer, trust it: idle, not wedged.
        idle_footer = ("prior output\n\n"
                       "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        st, _d, _p, _k = compose_state(idle_footer, "unknown", True)
        self.assertEqual(st, "idle-ready")
        # A no-affordance pane (mid-work / frozen) with the same stale status must
        # STILL read hung — the override is positive-idle-only, so genuine wedge
        # detection is preserved.
        st2, *_ = compose_state("Running step 3...\n(no prompt, no footer)", "unknown", True)
        self.assertEqual(st2, "hung")


# A turn in flight, as Claude Code renders it: output above, the spinner line below.
_TURN_A = ("⏺ Bash(gh pr list --state open)\n  ⎿  #4944 feat(health): …\n"
           "✻ Perambulating… (12s · ↓ 1.2k tokens · esc to interrupt)")
_TURN_B = ("⏺ Bash(gh pr list --state open)\n  ⎿  #4944 feat(health): …\n"
           "⏺ Read(src/health_snapshot.py)\n  ⎿  Read 400 lines\n"
           "✻ Perambulating… (15s · ↓ 1.9k tokens · esc to interrupt)")
# The same frame three minutes later: only the clock and the token count moved.
_TURN_A_TICKED = ("⏺ Bash(gh pr list --state open)\n  ⎿  #4944 feat(health): …\n"
                  "✻ Perambulating… (3m 12s · ↓ 4.8k tokens · esc to interrupt)")


class TestMovingTurnIsNotHung(unittest.TestCase):
    """A stale self-report is not a wedge when the pane shows a turn in flight AND it
    changed since the last poll; a frozen turn still reads hung."""

    def test_a_moving_working_pane_reads_running(self):
        st, detail, prompt, _k = compose_state(_TURN_B, "unknown", True, prev_pane=_TURN_A)
        self.assertEqual((st, detail, prompt), ("running", "actively processing", None))

    def test_a_frozen_working_pane_stays_hung(self):
        st, *_ = compose_state(_TURN_A, "unknown", True, prev_pane=_TURN_A)
        self.assertEqual(st, "hung")

    def test_a_turn_drawn_as_its_spinner_alone_is_in_flight(self):
        # Claude Code 2.1.322 prints no "esc to interrupt" while a turn runs.
        a, b = (t.replace(" · esc to interrupt", "") for t in (_TURN_A, _TURN_B))
        self.assertFalse(_mod.cli_wedge.frame_working(b))
        self.assertEqual(compose_state(b, "unknown", True, prev_pane=a)[0], "running")
        self.assertEqual(compose_state(a, "unknown", True, prev_pane=a)[0], "hung")

    def test_the_first_poll_has_no_motion_to_see(self):
        st, *_ = compose_state(_TURN_A, "unknown", True)
        self.assertEqual(st, "hung")

    def test_only_the_spinner_clock_moving_is_still_hung(self):
        st, *_ = compose_state(_TURN_A_TICKED, "unknown", True, prev_pane=_TURN_A)
        self.assertEqual(st, "hung")

    def test_only_the_spinner_glyph_cycling_is_still_hung(self):
        for glyph in "✶✳✢·✽*":
            with self.subTest(glyph=glyph):
                st, *_ = compose_state(_TURN_A.replace("✻ ", glyph + " "), "unknown", True, prev_pane=_TURN_A)
                self.assertEqual(st, "hung")

    def test_a_hyphenated_spinner_verb_cycling_its_glyph_is_still_hung(self):
        prev = _TURN_A.replace("Perambulating", "Dilly-dallying")
        for glyph in "✶✳✢·✽*":
            with self.subTest(glyph=glyph):
                st, *_ = compose_state(prev.replace("✻ ", glyph + " "), "unknown", True, prev_pane=prev)
                self.assertEqual(st, "hung")

    def test_a_real_captured_turn_reads_as_in_flight_and_its_glyph_cycle_is_not_motion(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                            "pane-claude-turn-in-flight.txt")
        with open(path, encoding="utf-8") as f:
            real = f.read()
        self.assertTrue(_mod.cli_wedge.frame_working(real))
        cycled = real.replace("✢ Transmogrifying…", "✻ Transmogrifying…")
        self.assertNotEqual(cycled, real)
        st, *_ = compose_state(cycled, "unknown", True, prev_pane=real)
        self.assertEqual(st, "hung")
        grown = real.replace("⏺\n", "⏺ Rain on the roof,\n")
        st, *_ = compose_state(grown, "unknown", True, prev_pane=real)
        self.assertEqual(st, "running")

    def test_a_changing_pane_without_a_turn_in_flight_stays_hung(self):
        st, *_ = compose_state("Running step 4...", "unknown", True, prev_pane="Running step 3...")
        self.assertEqual(st, "hung")

    def test_the_idle_footer_override_is_unchanged(self):
        idle = "prior output\n\n⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
        st, *_ = compose_state(idle, "unknown", True, prev_pane=_TURN_A)
        self.assertEqual(st, "idle-ready")

    def test_the_watcher_carries_the_previous_capture_between_polls(self):
        self.assertEqual(self._watch([_TURN_A, _TURN_B], [0.0, 3.0]), ["running", "running"])

    def test_the_watcher_reads_hung_once_the_turn_has_stood_still_past_the_bound(self):
        frozen = _mod.FROZEN_TURN_S
        states = self._watch([_TURN_A, _TURN_A_TICKED, _TURN_A_TICKED], [0.0, frozen - 1, frozen + 1])
        self.assertEqual(states, ["running", "running", "hung"])

    def test_a_wall_clock_jump_forward_does_not_freeze_a_quiet_turn(self):
        # Three real seconds, but the wall clock jumped forward 600s: still in flight.
        states = self._watch([_TURN_A, _TURN_A_TICKED], [0.0, 3.0], wall=[1000.0, 1603.0])
        self.assertEqual(states, ["running", "running"])

    def test_a_wall_clock_jump_back_does_not_hide_a_frozen_turn(self):
        # Past the bound in real time, with the wall clock set back 600s: frozen.
        still = _mod.FROZEN_TURN_S + 1
        states = self._watch([_TURN_A, _TURN_A_TICKED], [0.0, still], wall=[1000.0, 1000.0 + still - 600])
        self.assertEqual(states, ["running", "hung"])

    def _watch(self, frames, clock, wall=None):
        import sys
        import tempfile
        from unittest.mock import patch
        out = os.path.join(tempfile.mkdtemp(), "core-supervisor.json")
        panes, states, times = iter(frames), [], iter(clock)
        walls = iter(wall if wall is not None else clock)
        now, wall_now = [0.0], [0.0]

        def _capture(_s, _sess):
            now[0], wall_now[0] = next(times), next(walls)
            return next(panes)

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": "unknown", "signals": {"process": True}}

        class _Stop(Exception):
            pass

        def _sleep(_s):
            with open(out) as f:
                states.append(json.load(f)["state"])
            if len(states) == len(frames):
                raise _Stop
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", out, "--no-chat-escalation"]
        with patch.object(_mod, "capture_styled", _capture), \
                patch.object(_mod, "_load_runtime_health", lambda: _RH()), \
                patch.object(_mod, "gateway_alive", lambda *a: True), \
                patch.object(_mod, "session_runtime", lambda *a: None), \
                patch.object(_mod, "_ensure_tmux_on_path", lambda: None), \
                patch.object(_mod.time, "monotonic", lambda: now[0]), \
                patch.object(_mod.time, "time", lambda: wall_now[0]), \
                patch.object(_mod, "_sleep", _sleep), \
                patch.object(sys, "argv", argv), self.assertRaises(_Stop):
            main()
        return states


# The CLI's refusal when its 5-hour window runs out, as a refused turn printed it.
_HOUR_LIMIT_LINE = "You've hit your 5-hour limit · resets 8:50pm (Australia/Sydney)"


class TestHourWindowLimitWording(unittest.TestCase):
    """The CLI names its 5-hour window by its length; any "N-hour limit" is a limit like
    "session limit", so a turn it refuses is turn-rejected and its menu is session-limit."""

    def _turn(self, line=_HOUR_LIMIT_LINE, done="✻ Worked for 0s\n", below=""):
        return f"❯ TASK_FILE: task-1.txt\n  ⎿  {line}\n{done}" + _IDLE_FOOTER.replace(
            "  ⏵⏵", below + "  ⏵⏵", 1)

    def test_a_refused_turn_without_a_banner_is_turn_rejected(self):
        for line in (_HOUR_LIMIT_LINE, "You've hit your 24-hour limit · resets Dec 14 at 9am",
                     "You've hit your 5-hour limit"):
            for done in ("✻ Worked for 0s\n", "✻ Cooked for 1s · done 7:12 PM\n"):
                with self.subTest(line=line, done=done):
                    st, _d, prompt, kind = compose_state(self._turn(line, done), "idle", True)
                    self.assertEqual((st, kind, prompt), ("blocked-human", "turn-rejected", line))
                    self.assertTrue(_mod.is_usage_limit(kind, prompt))

    def test_a_one_row_banner_under_the_refused_turn_keeps_the_turn_rejected_reading(self):
        # The refusal is the evidence: a lone "Usage limit reached" row carries no wait to read.
        pane = self._turn(below="  ⚠ Usage limit reached · limit resets 8:50pm\n")
        self.assertEqual(compose_state(pane, "idle", True)[3], "turn-rejected")

    def test_the_two_row_banner_is_the_usage_limit_wait(self):
        pane = self._turn(below="  ⚠ Usage limit reached · limit resets 8:50pm\n"
                                "  Continuing automatically at 8:50pm · Esc to cancel\n")
        st, *_rest, kind = compose_state(pane, "idle", True, styled_pane=pane)
        self.assertEqual((st, kind), ("blocked-human", "usage-limit"))

    def test_the_limit_menu_naming_the_hour_window_reads_as_the_session_window_does(self):
        def menu(line):
            return (f"  ⎿  {line}\n  What do you want to do?\n"
                    "  ❯ 1. Stop and wait for limit to reset\n    2. Switch to extra usage\n"
                    "  Enter to confirm · Esc to cancel\n")
        hour = compose_state(menu(_HOUR_LIMIT_LINE), "idle", True)
        session = compose_state(menu(_HOUR_LIMIT_LINE.replace("5-hour", "session")), "idle", True)
        self.assertEqual((hour[0], hour[3]), (session[0], session[3]))
        self.assertTrue(_mod.is_usage_limit(hour[3], hour[2]))

    def test_hours_in_other_text_are_not_a_limit(self):
        for line in ("Booked a 5-hour slot; the limit is fine.", "Ran the 5-hour test suite."):
            with self.subTest(line=line):
                st, *_rest, kind = compose_state(self._turn(line), "idle", True)
                self.assertEqual((st, kind), ("idle-ready", None))


class TestRefusedTurn(unittest.TestCase):
    """#4015: a turn the CLI refuses is a FINISHED turn at the idle footer — no gate, no
    affordance — so classify() cannot see it and every base health reads idle-ready.
    The refused-turn detector must flag it as blocked-human/turn-rejected, carrying the
    refusal line, and must leave every other idle pane exactly as it was."""

    def test_the_pane_shows_no_gate(self):
        # The blind spot itself: nothing for the gate classifier to match.
        self.assertIsNone(classify(_REFUSED_TURNS + _IDLE_FOOTER))

    def test_refused_turns_at_the_idle_footer_are_blocked_human(self):
        for base in ("idle", "unknown", "working"):
            st, detail, prompt, kind = compose_state(_REFUSED_TURNS + _IDLE_FOOTER, base, True)
            self.assertEqual((st, kind), ("blocked-human", "turn-rejected"), base)
            self.assertEqual(prompt, _REFUSAL_LINE, base)
            self.assertIn("turn-rejected", detail)

    def test_a_bare_done_line_counts(self):
        # The captured shape without "· done HH:MM" (tests/runtime-health.test.py). A refused
        # LOGIN is the signed-out state itself, whatever the shared health made of the pane.
        pane = ("❯ /startup\n  ⎿  OAuth access token has expired · Please run /login\n"
                "✻ Worked for 0s\n" + _IDLE_FOOTER)
        for base in ("idle", "working", "unknown", "needs_login"):
            st, _d, prompt, kind = compose_state(pane, base, True)
            self.assertEqual((st, kind), ("logged-out", "login"), base)
            self.assertEqual(prompt, "OAuth access token has expired · Please run /login")

    def test_a_successful_last_turn_stays_idle_ready(self):
        for base in ("idle", "unknown"):
            st, *_ = compose_state(_STARTUP_OK_TURN + _IDLE_FOOTER, base, True)
            self.assertEqual(st, "idle-ready", base)

    def test_a_refusal_in_scrollback_under_a_later_success_stays_idle_ready(self):
        st, *_ = compose_state(_REFUSED_TURNS + _STARTUP_OK_TURN + _IDLE_FOOTER, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_long_turn_that_mentions_the_words_is_not_a_refusal(self):
        for done in ("✻ Worked for 12s · done 1:00 PM", "✻ Worked for 2m 3s · done 1:00 PM"):
            pane = f"❯ /startup\n  ⎿  {_REFUSAL_LINE}\n{done}\n" + _IDLE_FOOTER
            st, *_ = compose_state(pane, "idle", True)
            self.assertEqual(st, "idle-ready", done)

    def test_agent_output_in_a_short_turn_is_not_a_refusal(self):
        # The words in the agent's own reply (`●`), not in a `⎿` result: the turn ran.
        pane = ("❯ usage?\n● You are not out of usage credits; /usage-credits shows $12.\n"
                "✻ Worked for 1s · done 1:00 PM\n" + _IDLE_FOOTER)
        st, *_ = compose_state(pane, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_tool_result_carrying_the_words_is_not_a_refusal(self):
        # `⎿` is also the tool-result marker. A short turn whose tool READ a refusal line
        # (and whose agent then answered) ran: the result belongs to the tool, not the CLI.
        pane = ("❯ check credits\n"
                "⏺ Bash(cat diagnostic.txt)\n"
                f"  ⎿  {_REFUSAL_LINE}\n"
                "● The diagnostic was read successfully.\n"
                "✻ Worked for 1s\n" + _IDLE_FOOTER)
        for base in ("idle", "unknown"):
            st, _d, prompt, kind = compose_state(pane, base, True)
            self.assertEqual((st, kind), ("idle-ready", None), (base, prompt))

    def test_not_logged_in_inside_ordinary_output_is_not_a_refusal(self):
        # Three common words: a slash-command result that merely contains them (no ⏺, ≤1s)
        # must not escalate. Only the CLI's own line-start form or /login adjacency counts.
        for line in ("gh: not logged in to github.com",
                     "src/auth.py:42: raise RuntimeError('not logged in')",
                     "shown to a visitor who is not logged in",
                     "ok test_errors_when_not_logged_in"):
            pane = f"❯ /somecommand\n  ⎿  {line}\n✻ Worked for 1s\n" + _IDLE_FOOTER
            st, _d, prompt, kind = compose_state(pane, "idle", True)
            self.assertEqual((st, kind), ("idle-ready", None), (line, prompt))

    def test_the_clis_own_not_logged_in_line_is_a_refusal(self):
        for line in ("Not logged in · Please run /login", "You are not logged in. Run /login",
                     "Run /login first: not logged in"):
            pane = f"❯ /startup\n  ⎿  {line}\n✻ Worked for 0s\n" + _IDLE_FOOTER
            st, _d, prompt, kind = compose_state(pane, "idle", True)
            self.assertEqual((st, kind), ("logged-out", "login"), line)
            self.assertEqual(prompt, line)
        # The bare three words with no /login token are not the signed-out state: the shared
        # banner grammar (cli_wedge needs-login) keeps prose clean; the turn is still refused.
        pane = "❯ /startup\n  ⎿  not logged in\n✻ Worked for 0s\n" + _IDLE_FOOTER
        st, _d, prompt, kind = compose_state(pane, "idle", True)
        self.assertEqual((st, kind, prompt), ("blocked-human", "turn-rejected", "not logged in"))

    def test_a_tool_result_alone_in_a_short_turn_is_not_a_refusal(self):
        # Same ownership, no trailing agent line: the `⏺` header already says the turn ran.
        pane = ("❯ check credits\n⏺ Bash(cat diagnostic.txt)\n"
                f"  ⎿  {_REFUSAL_LINE}\n✻ Worked for 0s\n" + _IDLE_FOOTER)
        st, *_ = compose_state(pane, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_refused_turn_under_a_newer_active_turn_stays_running(self):
        # History plus an active turn: the refusal completed, then a newer prompt started
        # and is still spinning. The old completion must not be reused.
        pane = (_REFUSED_TURNS
                + "❯ try again\n"
                + "● Checking the connection.\n"
                + "✻ Perambulating… (1m 46s · ↓ 5.9k tokens)\n" + _IDLE_FOOTER)
        st, _d, prompt, kind = compose_state(pane, "working", True)
        self.assertEqual((st, kind), ("running", None), prompt)

    def test_a_refused_turn_under_a_newer_typed_prompt_is_not_reused(self):
        # The owner has typed the next prompt but not sent it: the refusal is history.
        pane = _REFUSED_TURNS + _IDLE_FOOTER.replace("❯ \n", "❯ try again\n", 1)
        self.assertIn("❯ try again", pane)
        st, _d, prompt, kind = compose_state(pane, "idle", True)
        self.assertEqual((st, kind), ("idle-ready", None), prompt)

    def test_a_short_result_without_the_words_is_not_a_refusal(self):
        # The CLI's own `⎿` result, ended in 0s, but not one of the refusal lines.
        pane = ("❯ /nosuch\n  ⎿  Unknown slash command: /nosuch\n"
                "✻ Worked for 0s\n" + _IDLE_FOOTER)
        st, *_ = compose_state(pane, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_the_spinner_is_not_a_completed_turn(self):
        pane = (f"❯ /startup\n  ⎿  {_REFUSAL_LINE}\n"
                "✻ Perambulating… (1m 46s · ↓ 5.9k tokens)\n" + _IDLE_FOOTER)
        st, *_ = compose_state(pane, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_refusal_without_the_idle_footer_is_not_flagged(self):
        # Mid-render: no footer yet, so no evidence the core came back to rest.
        st, *_ = compose_state(_REFUSED_TURNS, "working", True)
        self.assertEqual(st, "running")

    def test_the_footer_alone_stays_idle_ready(self):
        st, *_ = compose_state(_IDLE, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_refused_turn_is_never_auto_answered(self):
        self.assertIsNone(auto_answer("turn-rejected"))
        self.assertIsNone(_mod.answer_step("blocked-human", "turn-rejected", _REFUSAL_LINE, None))


_LOGIN_EXPIRED = "Login expired · Please run /login"
_LOGIN_REFUSED = f"❯ /startup\n  ⎿  {_LOGIN_EXPIRED}\n✻ Worked for 0s\n"


class TestLoginExpiredStands(unittest.TestCase):
    """User feedback 2026-09-29 (P1-41): four workers on a six-seat pool host printed
    "Login expired · Please run /login" in a 0 s turn, and every "session expired" card was
    edited to Resolved within 30 s. The refusal was no longer the LAST completed turn (the
    seat had been typed at again, or a turn was spinning), so `refused_turn` stood down and
    the tick read idle-ready — and on a worker seat the shared health reads the CORE's fresh
    status file and calls the pane's login marker a false positive. The pane's own refusal
    is the signed-out state until the pane shows a turn that ran."""

    def test_a_refused_login_under_a_newer_typed_prompt_is_still_logged_out(self):
        pane = _LOGIN_REFUSED + _IDLE_FOOTER.replace("❯ \n", "❯ try again\n", 1)
        for base in ("idle", "working", "unknown"):
            st, _d, prompt, kind = compose_state(pane, base, True)
            self.assertEqual((st, kind, prompt), ("logged-out", "login", _LOGIN_EXPIRED), base)

    def test_a_refused_login_under_a_spinning_turn_is_still_logged_out(self):
        pane = _LOGIN_REFUSED + "❯ try again\n✻ Perambulating… (1m 46s · ↓ 5.9k tokens)\n" + _IDLE_FOOTER
        st, _d, prompt, kind = compose_state(pane, "working", True)
        self.assertEqual((st, kind, prompt), ("logged-out", "login", _LOGIN_EXPIRED))

    def test_a_refused_login_repeated_by_a_re_armed_seat_is_one_episode(self):
        # Two refusals, same line: the card's episode key is the line, so one card.
        pane = _LOGIN_REFUSED + _LOGIN_REFUSED + _IDLE_FOOTER
        st, _d, prompt, kind = compose_state(pane, "idle", True)
        self.assertEqual((st, kind, prompt), ("logged-out", "login", _LOGIN_EXPIRED))

    def test_a_signed_in_turn_after_the_refusal_is_idle_ready(self):
        st, _d, prompt, kind = compose_state(_LOGIN_REFUSED + _STARTUP_OK_TURN + _IDLE_FOOTER, "idle", True)
        self.assertEqual((st, kind, prompt), ("idle-ready", None, None))

    def test_login_successful_after_the_refusal_is_idle_ready(self):
        st, *_ = compose_state(_LOGIN_REFUSED + "  ⎿  Login successful\n" + _IDLE_FOOTER, "idle", True)
        self.assertEqual(st, "idle-ready")

    def test_a_credits_refusal_is_still_a_rejected_turn_not_a_login(self):
        # Only the login family is the signed-out state; the spend/wait refusal keeps its kind.
        st, _d, prompt, kind = compose_state(_REFUSED_TURNS + _IDLE_FOOTER, "idle", True)
        self.assertEqual((st, kind, prompt), ("blocked-human", "turn-rejected", _REFUSAL_LINE))

    def test_a_live_login_menu_still_outranks_the_refusal_in_scrollback(self):
        st, _d, _p, kind = compose_state(_LOGIN_REFUSED + _LOGIN_MENU, "idle", True)
        self.assertEqual((st, kind), ("blocked-human", "login"))

    def test_the_words_inside_a_turn_that_ran_are_not_a_login_refusal(self):
        pane = ("❯ check auth\n⏺ Bash(cat diagnostic.txt)\n"
                f"  ⎿  {_LOGIN_EXPIRED}\n● The diagnostic was read successfully.\n"
                "✻ Worked for 1s\n" + _IDLE_FOOTER)
        st, *_ = compose_state(pane, "idle", True)
        self.assertEqual(st, "idle-ready")


class TestNovelPromptBesideAnOldFooter(unittest.TestCase):
    """An unforeseen confirmation rendered under an idle footer that is still
    in the 14-line window. The footer vouches only for itself: the prompt is
    live, so this is `unknown`, not idle, and never idle-ready."""

    PANE = "\n".join([
        "❯",
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
        "Overwrite the existing config file?",
        "Enter to confirm · Esc to cancel",
        "❯",
    ])

    def test_classify_surfaces_it_as_unknown(self):
        kind, _ = _mod.classify(self.PANE)
        self.assertEqual(kind, "unknown")

    def test_it_is_not_idle_ready(self):
        self.assertFalse(_mod._is_idle_ready(self.PANE))

    def test_a_plain_idle_footer_is_still_idle(self):
        self.assertIsNone(_mod.classify(_IDLE))
        self.assertTrue(_mod._is_idle_ready(_IDLE))


class TestComposerIsEmpty(unittest.TestCase):
    """_composer_is_empty: distinct from _is_idle_ready -- an idle-ready
    footer and an unsent owner draft in the composer are not mutually
    exclusive (task-notifier.sh's typing-safety gate, #4307)."""

    def test_empty_composer_is_empty(self):
        self.assertTrue(_mod._composer_is_empty(_IDLE))

    def test_a_draft_in_the_composer_is_not_empty(self):
        draft = _IDLE.replace("❯ ", "❯ owner draft")
        self.assertFalse(_mod._composer_is_empty(draft))

    def test_no_prompt_line_at_all_fails_closed(self):
        self.assertFalse(_mod._composer_is_empty("no prompt line here\njust text"))

    def test_the_bottommost_prompt_line_wins_over_older_scrollback(self):
        pane = "❯ stale text\n" + _IDLE
        self.assertTrue(_mod._composer_is_empty(pane))

    # Verbatim `capture-pane -e` composer lines from Claude Code v2.1.276: the
    # suggested reply is an SGR-2 span, the typed draft carries no escape at all.
    GHOST = "\x1b[39m❯ \x1b[2myes\x1b[0m"
    TYPED = "\x1b[39m❯ hello draft"

    def test_dim_ghost_text_is_not_a_draft(self):
        self.assertTrue(_mod._composer_is_empty(_IDLE.replace("❯ ", self.GHOST)))

    def test_a_typed_draft_in_an_escaped_capture_is_not_empty(self):
        self.assertFalse(_mod._composer_is_empty(_IDLE.replace("❯ ", self.TYPED)))

    def test_typed_text_beside_a_dim_span_is_not_empty(self):
        mixed = _IDLE.replace("❯ ", "\x1b[39m❯ hel\x1b[2mlo\x1b[0m")
        self.assertFalse(_mod._composer_is_empty(mixed))

    # A peer build dims with 256-colour grey and never emits SGR 2: its idle line is
    # the grey glyph, a no-break space and a reset; a suggestion there would be grey text.
    def test_grey_glyph_only_line_is_empty(self):
        pane = _IDLE.replace("❯ ", "\x1b[38;5;246m❯\xa0\x1b[39m")
        self.assertTrue(_mod._composer_is_empty(pane))

    def test_grey_ghost_text_is_not_a_draft(self):
        pane = _IDLE.replace("❯ ", "\x1b[38;5;246m❯\xa0\x1b[39m\x1b[38;5;246myes\x1b[39m")
        self.assertTrue(_mod._composer_is_empty(pane))

    def test_the_queued_messages_line_is_not_a_draft(self):
        # After Enter on a running turn the composer shows this hint, not our text.
        pane = _IDLE.replace("❯ ", "❯ Press up to edit queued messages")
        self.assertTrue(_mod._composer_is_empty(pane))

    def test_a_grey_colour_outside_the_ramp_is_not_dim(self):
        pane = _IDLE.replace("❯ ", "\x1b[39m❯ \x1b[38;5;208mdraft\x1b[39m")
        self.assertFalse(_mod._composer_is_empty(pane))


class TestComposerText(unittest.TestCase):
    """_composer_text: the composer's dewrapped content for EXACT-equality
    staging checks (task-notifier.sh, #4307 round 3) -- distinct from
    _composer_is_empty, which only asks whether it's blank."""

    def test_empty_composer_returns_empty_string(self):
        self.assertEqual(_mod._composer_text(_IDLE), "")

    def test_single_line_draft_is_returned_verbatim(self):
        draft = _IDLE.replace("❯ ", "❯ owner draft")
        self.assertEqual(_mod._composer_text(draft), "owner draft")

    def test_no_prompt_line_at_all_returns_none(self):
        self.assertIsNone(_mod._composer_text("no prompt line here\njust text"))

    def test_wrapped_rows_are_dewrapped_with_no_separator(self):
        pane = "❯ Sutando task rea\ndy: task-x.txt\n" + "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
        self.assertEqual(_mod._composer_text(pane), "Sutando task ready: task-x.txt")

    def test_trailing_status_rows_are_stripped(self):
        pane = ("❯ Sutando task ready: task-x.txt\n"
                "──────────\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n")
        self.assertEqual(_mod._composer_text(pane), "Sutando task ready: task-x.txt")

    def test_a_trailing_row_that_only_resembles_a_gate_is_kept(self):
        # A gate never coexists with an editable composer; a row below the
        # marker matching gate wording is what the owner typed last.
        pane = "❯ Sutando task ready: task-x.txt\npermission to continue\n"
        self.assertEqual(_mod._composer_text(pane),
                         "Sutando task ready: task-x.txtpermission to continue")

    def test_interior_row_resembling_ui_text_is_kept_as_typed_text(self):
        # An owner row matching a gate signature ("permission to ...") inside the
        # composer is typed text: it must survive so the mix compares unequal.
        pane = ("❯ Sutando task ready: task-x.txt\n"
                "permission to continue\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        self.assertEqual(_mod._composer_text(pane),
                         "Sutando task ready: task-x.txtpermission to continue")

    def test_interior_row_matching_the_idle_footer_words_is_kept(self):
        pane = ("❯ notes for agents in prod\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        self.assertEqual(_mod._composer_text(pane), "notes for agents in prod")

    def test_the_box_rule_between_composer_and_footer_is_stripped(self):
        pane = "❯ Sutando task rea\ndy: task-x.txt\n──────────\n" + \
               "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
        self.assertEqual(_mod._composer_text(pane), "Sutando task ready: task-x.txt")

    def test_an_owner_continuation_row_reading_for_agents_survives_the_footer_strip(self):
        # Popping the real footer must not re-classify the row it exposes:
        # "for agents" matches the idle regex but here it is what was typed.
        pane = ("❯ Sutando task ready: task-x.txt\n"
                "for agents\n"
                "──────────\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        self.assertEqual(_mod._composer_text(pane), "Sutando task ready: task-x.txtfor agents")

    def test_for_agents_row_survives_with_no_box_rule_between_it_and_the_footer(self):
        # With nothing structural between them, popping the footer exposes the
        # owner row directly; a strip that loops on the idle regex eats it.
        pane = ("❯ Sutando task ready: task-x.txt\n"
                "for agents\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        self.assertEqual(_mod._composer_text(pane), "Sutando task ready: task-x.txtfor agents")

    def test_an_owner_row_of_box_characters_survives(self):
        pane = ("❯ Sutando task ready: task-x.txt\n"
                "────\n"
                "more owner text\n"
                "──────────\n"
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents")
        self.assertEqual(_mod._composer_text(pane),
                         "Sutando task ready: task-x.txt────more owner text")

    def test_interleaved_owner_text_survives_in_the_result(self):
        # The exact-equality caller depends on this NOT silently dropping
        # owner text -- a mix must compare unequal to the bare prompt.
        pane = _IDLE.replace("❯ ", "❯ Sutando task ready: task-x.txt OWNERTEXT")
        self.assertEqual(_mod._composer_text(pane),
                          "Sutando task ready: task-x.txt OWNERTEXT")

    def test_the_bottommost_prompt_line_wins_over_older_scrollback(self):
        pane = "❯ stale text\n" + _IDLE
        self.assertEqual(_mod._composer_text(pane), "")

    # Captured live from Claude Code v2.1.275 on an idle, never-typed-in pane:
    # the empty composer renders a hint, and a plain capture loses its dimming.
    LIVE_PLACEHOLDER_PANE = (
        "                                            ● high · /effort\n"
        "────────────────────────────────────────────────────────────────\n"
        '❯ Try "refactor <filepath>"\n'
        "────────────────────────────────────────────────────────────────\n"
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n")

    def test_live_placeholder_hint_is_an_empty_composer(self):
        self.assertEqual(_mod._composer_text(self.LIVE_PLACEHOLDER_PANE), "")
        self.assertTrue(_mod._composer_is_empty(self.LIVE_PLACEHOLDER_PANE))

    def test_a_draft_that_starts_like_the_hint_is_still_a_draft(self):
        pane = self.LIVE_PLACEHOLDER_PANE.replace('❯ Try "refactor <filepath>"',
                                                  '❯ Try "refactor <filepath>" on main')
        self.assertFalse(_mod._composer_is_empty(pane))
        self.assertEqual(_mod._composer_text(pane), 'Try "refactor <filepath>" on main')


class TestAutoAnswer(unittest.TestCase):
    """M4 decision safety: only strictly-safe gates auto-answer; all else escalates."""

    def test_allowlist_is_exactly_press_enter_and_the_fable_switch_row(self):
        self.assertEqual(auto_answer("press-enter"), "Enter")
        self.assertEqual(auto_answer("fable-limit"), "Enter")
        self.assertEqual(set(_mod._AUTO_ANSWER), {"press-enter", "fable-limit"})

    def test_login_never_auto_answered(self):
        self.assertIsNone(auto_answer("login"))

    def test_unknown_never_auto_answered(self):
        # The no-dead-end catch-all must escalate, never guess a keystroke.
        self.assertIsNone(auto_answer("unknown"))

    def test_selection_and_permission_never_auto_answered(self):
        self.assertIsNone(auto_answer("selection"))
        self.assertIsNone(auto_answer("permission"))

    def test_trust_and_bypass_escalate_not_auto_accepted(self):
        # Handled by PREVENT seeds; if they surface at runtime we ESCALATE — never
        # auto-accept a trust / dangerous-mode prompt without explicit opt-in.
        self.assertIsNone(auto_answer("folder-trust"))
        self.assertIsNone(auto_answer("bypass-permissions"))


class TestAnswerStep(unittest.TestCase):
    """The actor's pure half: a settled, allowlisted gate gets one key per instance."""

    def test_sends_enter_for_a_settled_fable_limit(self):
        self.assertEqual(_mod.answer_step("blocked-known", "fable-limit", "p1", None), "Enter")

    def test_same_prompt_instance_is_answered_once(self):
        self.assertIsNone(_mod.answer_step("blocked-known", "fable-limit", "p1", "p1"))
        self.assertEqual(_mod.answer_step("blocked-known", "fable-limit", "p2", "p1"), "Enter")

    def test_human_gates_are_never_typed_at(self):
        for kind in ("login", "session-limit", "fable-limit-unfocused", "permission", "selection", "unknown"):
            self.assertIsNone(_mod.answer_step("blocked-known", kind, "p", None), kind)
        self.assertIsNone(_mod.answer_step("blocked-human", "fable-limit", "p", None))

    def test_a_settling_prompt_is_not_answered(self):
        self.assertIsNone(_mod.answer_step("running", "fable-limit", None, None))

    def test_disabled_flag_reports_only(self):
        self.assertIsNone(_mod.answer_step("blocked-known", "fable-limit", "p1", None, enabled=False))


# An idle Codex core as the monitor captures it: plain text, so the composer's dim
# placeholder arrives as ordinary characters. Footer from a live Codex 0.157 pane.
_CODEX_FOOTER = "  GPT-6-Sol ultra · ~/Library/Application Support/sp…  ⚠ 1 warning · f2 to view"
_CODEX_IDLE = f"• Done — PR #5169 updated.\n\n» Ask Codex to do anything\n\n{_CODEX_FOOTER}"
_CODEX_IDLE_CARET = f"• Done.\n\n› Improve documentation in @filename\n\n{_CODEX_FOOTER}"
_CODEX_WORKING = f"• Working (3m 02s • esc to interrupt)\n\n› \n\n{_CODEX_FOOTER}"
_CODEX_PICKER = f"  Select Model and Effort\n› 4. gpt-5.5 (current)  Proven model\n\n{_CODEX_FOOTER}"


# A Codex core mid-turn, three seconds apart: the model is thinking, so only the clock moved.
_CODEX_THINKING_A = f"• Ran gh pr list --state open\n  └ #4944 feat(health): …\n\n• Working (1m 12s • esc to interrupt)\n\n› \n\n{_CODEX_FOOTER}"
_CODEX_THINKING_B = _CODEX_THINKING_A.replace("1m 12s", "1m 15s")


class TestAQuietTurnIsNotHung(unittest.TestCase):
    """A core that writes no fresh core-status (a Codex core, or any long turn) read hung on the
    first poll its turn printed nothing new, and /health showed it red while it worked (#6063)."""

    def test_a_codex_turn_quiet_for_one_poll_reads_running(self):
        st, detail, prompt, _k = compose_state(_CODEX_THINKING_B, "unknown", True,
                                               prev_pane=_CODEX_THINKING_A, runtime="codex", still_s=3.0)
        self.assertEqual((st, detail, prompt), ("running", "actively processing", None))

    def test_a_turn_still_past_the_bound_reads_hung(self):
        for runtime, pane, prev in (("codex", _CODEX_THINKING_B, _CODEX_THINKING_A),
                                    (None, _TURN_A_TICKED, _TURN_A)):
            with self.subTest(runtime=runtime):
                st, *_ = compose_state(pane, "unknown", True, prev_pane=prev, runtime=runtime,
                                       still_s=_mod.FROZEN_TURN_S)
                self.assertEqual(st, "hung")

    def test_a_still_pane_with_no_turn_in_flight_is_not_vouched_for(self):
        st, *_ = compose_state(f"Running step 3...\n{_CODEX_FOOTER}", "unknown", True,
                               runtime="codex", still_s=3.0)
        self.assertEqual(st, "hung")

    def test_still_step_counts_from_the_last_change_ignoring_the_clock(self):
        pair, age = _mod.still_step(_CODEX_THINKING_A, None, 100.0)
        self.assertEqual(age, 0.0)
        pair, age = _mod.still_step(_CODEX_THINKING_B, pair, 103.0)
        self.assertEqual(age, 3.0)
        pair, age = _mod.still_step(_CODEX_THINKING_B.replace("1m 15s", "6m 0s"), pair, 400.0)
        self.assertEqual(age, 300.0)
        _pair, age = _mod.still_step(_CODEX_THINKING_B + "\n• Ran npm test", pair, 401.0)
        self.assertEqual(age, 0.0)
        self.assertEqual(_mod.still_step(None, pair, 402.0), (None, None))


class TestCodexIdleIsNotHung(unittest.TestCase):
    """After a switch to Codex an idle core writes core-status rarely, exactly as
    Claude's does, so the stale-status `hung` must yield to Codex's own idle footer."""

    def test_an_idle_codex_pane_with_stale_status_is_idle_ready(self):
        for pane in (_CODEX_IDLE, _CODEX_IDLE_CARET):
            with self.subTest(pane=pane.splitlines()[2]):
                st, detail, prompt, _k = compose_state(pane, "unknown", True, runtime="codex")
                self.assertEqual((st, detail, prompt), ("idle-ready", "ready for a task", None))

    def test_a_codex_pane_that_is_not_at_rest_stays_hung(self):
        for name, pane in (("working", _CODEX_WORKING), ("picker", _CODEX_PICKER),
                           ("no footer", "» Ask Codex to do anything"),
                           ("no prompt", f"Running step 3...\n{_CODEX_FOOTER}")):
            with self.subTest(name):
                st, *_ = compose_state(pane, "unknown", True, runtime="codex")
                self.assertEqual(st, "hung")

    def test_the_claude_rule_is_unchanged(self):
        idle = "prior output\n\n⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
        for runtime in (None, "claude", "something-new"):
            with self.subTest(runtime=runtime):
                self.assertEqual(compose_state(idle, "unknown", True, runtime=runtime)[0], "idle-ready")
                self.assertEqual(compose_state(_CODEX_IDLE, "unknown", True, runtime=runtime)[0], "hung")

    def _fake_tmux(self, body):
        import stat
        import tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "tmux")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n. " + json.dumps(os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "tmux-fake-unwrap.sh")) + "\n" + body + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return d

    def test_session_runtime_reads_the_sessions_own_stamp(self):
        from unittest.mock import patch
        cases = (('[ "$3" = show-environment ] && echo SUTANDO_CORE_RUNTIME=codex', "codex"),
                 ("echo -SUTANDO_CORE_RUNTIME", None),
                 ("echo SUTANDO_CORE_RUNTIME=codex; exit 1", None),
                 ("echo SUTANDO_CORE_RUNTIME=", None))
        for body, want in cases:
            with self.subTest(body=body), \
                    patch.dict(os.environ, {"PATH": self._fake_tmux(body) + os.pathsep + os.environ["PATH"]}):
                self.assertEqual(_mod.session_runtime("/tmp/x.sock", "sutando-core"), want)
        with patch.object(_mod.subprocess, "run", side_effect=OSError("no tmux")):
            self.assertIsNone(_mod.session_runtime("/tmp/x.sock", "sutando-core"))

    def test_a_monitor_started_for_claude_reads_the_codex_core_that_replaced_it(self):
        # The watcher re-reads the stamp each poll: a switch keeps the socket, so the
        # running monitor is the Claude one. Here tmux is the only runtime source.
        import sys
        import tempfile
        from unittest.mock import patch
        out = os.path.join(tempfile.mkdtemp(), "core-supervisor.json")
        tmux = self._fake_tmux('[ "$3" = show-environment ] && echo SUTANDO_CORE_RUNTIME=codex')

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": "unknown", "signals": {"process": True}}
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", out,
                "--once", "--no-chat-escalation"]
        with patch.object(_mod, "capture_styled", lambda s, sess: _CODEX_IDLE), \
                patch.object(_mod, "_load_runtime_health", lambda: _RH()), \
                patch.object(_mod, "gateway_alive", lambda *a: True), \
                patch.object(_mod, "_ensure_tmux_on_path", lambda: None), \
                patch.dict(os.environ, {"PATH": tmux + os.pathsep + os.environ["PATH"]}), \
                patch.object(sys, "argv", argv):
            main()
        with open(out) as f:
            self.assertEqual(json.load(f)["state"], "idle-ready")


_SWITCH = "the automatic switch"


def _switches(sent):
    """auto_switch_step standing in for the whole switch: it answers the CLI's own Fable refusal once an episode."""
    def step(memo, workspace, socket, session, runtime, seat, state, kind, prompt, now, enabled=True, own=False, **k):
        if not (own and enabled and state == "blocked-human") or memo.get("settled"):
            return None, memo
        sent.append((socket, session, _SWITCH))
        return "switched", {"settled": True}
    return step


class TestMainAutoAnswerWiring(unittest.TestCase):
    """One --once tick against a Fable-limit pane: the key is typed through send_keys
    and the signal file records it; --no-auto-answer only reports."""

    def _tick(self, extra_args, pane=None):
        import sys
        import tempfile
        from unittest.mock import patch
        sent = []
        pane = _FABLE_LIMIT if pane is None else pane
        out = os.path.join(tempfile.mkdtemp(), "core-supervisor.json")

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": "working"}
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", out,
                "--once", "--stable", "1"] + extra_args
        with patch.object(_mod, "capture_styled", lambda s, sess: pane), \
                patch.object(_mod, "_load_runtime_health", lambda: _RH()), \
                patch.object(_mod, "gateway_alive", lambda *a: True), \
                patch.object(_mod, "_ensure_tmux_on_path", lambda: None), \
                patch.object(_mod, "auto_switch_step", _switches(sent)), \
                patch.object(_mod, "send_keys", lambda s, sess, k: sent.append((s, sess, k)) or True), \
                patch.object(sys, "argv", argv):
            main()
        with open(out) as f:
            return sent, json.load(f)

    def test_fable_limit_is_typed_at_and_recorded(self):
        sent, payload = self._tick([])
        self.assertEqual(sent, [("/tmp/x.sock", "sutando-core", "Enter")])
        self.assertEqual(payload["kind"], "fable-limit")
        self.assertEqual(payload["auto_answered"]["kind"], "fable-limit")
        self.assertEqual(payload["auto_answered"]["key"], "Enter")

    def test_a_menu_sutando_is_reading_asks_nobody_and_one_left_open_does(self):
        from unittest.mock import patch
        import time as _time
        menu = ("  Select model\n  ❯ 1. Opus  Opus 5.5 · For complex work\n    2. Haiku  Haiku 5.5 · Fastest\n\n"
                "  s to use this session only · Enter to save · Esc to cancel\n")
        rec = {"session": "sutando-core", "opened_at": _time.time(), "claim_window_s": 45.0, "dismiss_after_s": 5.0, "attended_s": 45.0}
        for kept, state in ((rec, "running"), ({**rec, "opened_at": _time.time() - 60}, "blocked-human"), (None, "blocked-human")):
            with patch.object(_mod.self_opened_gate, "load", lambda *a: kept):
                sent, payload = self._tick([], pane=menu)
            self.assertEqual((sent, payload["state"]), ([], state))

    def test_caret_on_the_paying_option_is_escalated_never_typed(self):
        sent, payload = self._tick([], pane=_FABLE_LIMIT_UNFOCUSED)
        self.assertEqual(sent, [])
        self.assertEqual((payload["state"], payload["kind"]), ("blocked-human", "fable-limit-unfocused"))
        self.assertNotIn("auto_answered", payload)

    def test_an_expired_answer_record_is_dropped_from_the_signal(self):
        # The record rides along for AUTO_ANSWER_CARRY_S; past that it is gone.
        from unittest.mock import patch
        with patch.object(_mod, "AUTO_ANSWER_CARRY_S", -1.0):
            sent, payload = self._tick([])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("auto_answered", payload)

    def test_a_refused_turn_types_only_the_switch_on_its_tick(self):
        sent, payload = self._tick([], pane=_own(_FABLE_REFUSED_MONITOR))
        self.assertEqual(sent, [("/tmp/x.sock", "sutando-core", _SWITCH)])
        self.assertEqual((payload["state"], payload["kind"]), ("blocked-human", "turn-rejected"), "a refused turn like any other")
        self.assertNotIn("auto_answered", payload)

    def test_no_auto_answer_flag_reports_only(self):
        sent, payload = self._tick(["--no-auto-answer"])
        self.assertEqual(sent, [])
        self.assertEqual(payload["kind"], "fable-limit")
        self.assertNotIn("auto_answered", payload)

    def _ticks(self, panes, extra_args=(), fail_keys=(), send=None):
        """Run main() across len(panes) real loop iterations (no --once): one
        capture() result per tick, time.sleep stubbed to stop once every pane
        has been consumed."""
        import sys
        import tempfile
        from unittest.mock import patch

        class _Stop(Exception):
            pass

        sent, calls = [], []
        pane_iter = iter(panes)

        def fake_capture(s, sess):
            return next(pane_iter)

        def fake_sleep(s):
            calls.append(s)
            if len(calls) >= len(panes):
                raise _Stop

        out = os.path.join(tempfile.mkdtemp(), "core-supervisor.json")

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": "unknown"}
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", out,
                "--stable", "1", *extra_args]
        # session_runtime's real tmux call polls time.sleep, which would spend fake_sleep's ticks.
        with patch.object(_mod, "capture_styled", fake_capture), \
                patch.object(_mod, "session_runtime", lambda *a: None), \
                patch.object(_mod, "_load_runtime_health", lambda: _RH()), \
                patch.object(_mod, "gateway_alive", lambda *a: True), \
                patch.object(_mod, "_ensure_tmux_on_path", lambda: None), \
                patch.object(_mod, "auto_switch_step", _switches(sent)), \
                patch.object(_mod, "send_keys",
                             send or (lambda s, sess, k: sent.append((s, sess, k)) or k not in fail_keys)), \
                patch.object(_mod, "_sleep", fake_sleep), \
                patch.object(sys, "argv", argv):
            try:
                main()
            except _Stop:
                pass
        return sent

    def test_a_pending_follow_up_fires_once_idle_clears(self):
        # Tick 1 types the refused-turn switch and arms the follow-up; tick 2's
        # plain idle pane (no refusal line) fires it instead of re-typing.
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), _IDLE])
        self.assertEqual(sent, [
            ("/tmp/x.sock", "sutando-core", _SWITCH),
            ("/tmp/x.sock", "sutando-core", ("continue", "Enter")),
        ])

    def test_a_draft_at_idle_ready_holds_the_follow_up_in_the_loop(self):
        draft = _IDLE.replace("❯ ", "❯ half-typed reply")
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), draft, draft])
        self.assertEqual(sent, [("/tmp/x.sock", "sutando-core", _SWITCH)])

    def test_a_second_refusal_within_the_cooldown_is_not_retyped(self):
        # tick2 (idle) resets answered_prompt; tick3's recurring refusal must
        # not be retyped inside TYPED_ANSWER_COOLDOWN_S.
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), _IDLE, _own(_FABLE_REFUSED_MONITOR)])
        self.assertEqual(sent, [
            ("/tmp/x.sock", "sutando-core", _SWITCH),
            ("/tmp/x.sock", "sutando-core", ("continue", "Enter")),
        ])


class TestResumeAfterSignIn(unittest.TestCase):
    """A /login on the core pane leaves the CLI idle with the refused /startup never re-run, so
    nothing re-arms its watcher or crons; the monitor types the boot prompt once."""
    _ticks = TestMainAutoAnswerWiring._ticks
    SIGNED_IN = _REFUSED_TURNS + "❯ /login\n  ⎿  Login successful\n" + _IDLE_FOOTER
    BOOT = ("/tmp/x.sock", "sutando-core", ("/startup", "Enter"))

    def test_the_boot_prompt_is_typed_once_after_a_sign_in(self):
        self.assertEqual(self._ticks([self.SIGNED_IN, self.SIGNED_IN]), [self.BOOT])

    def test_a_turn_after_the_sign_in_is_not_re_prompted(self):
        ran = self.SIGNED_IN.replace(_IDLE_FOOTER, _STARTUP_OK_TURN + _IDLE_FOOTER)
        self.assertEqual(self._ticks([ran]), [])

    def test_a_draft_a_seat_or_no_auto_answer_is_never_typed_into(self):
        draft = self.SIGNED_IN.replace("❯ \n", "❯ half-typed reply\n")
        self.assertEqual(self._ticks([draft]), [])
        self.assertEqual(self._ticks([self.SIGNED_IN], ["--seat", "worker-1"]), [])
        self.assertEqual(self._ticks([self.SIGNED_IN], ["--no-auto-answer"]), [])

    def test_a_refused_boot_prompt_is_not_retyped_within_the_cooldown(self):
        again = self.SIGNED_IN.replace(_IDLE_FOOTER, _REFUSED_TURNS + _IDLE_FOOTER)
        self.assertEqual(self._ticks([self.SIGNED_IN, again, self.SIGNED_IN]), [self.BOOT])

    def test_the_live_v2_1_275_idle_frame_after_a_sign_in_is_resumed(self):
        live = "Login successful\n" + TestComposerText.LIVE_PLACEHOLDER_PANE
        self.assertEqual(self._ticks([live]), [self.BOOT])

    def test_the_words_quoted_outside_a_login_result_are_not_resumed(self):
        for quoted in ("❯ check the auth log\n⏺ Bash(tail -1 auth.log)\n  ⎿  Login successful\n",
                       "❯ did it work?\n● The CLI printed this line:\n  Login successful\n",
                       "❯ the worker said:\n  Login successful\n  is that enough?\n",
                       "❯ the worker printed:\n  ⎿ Login successful\n  was that enough?\n"):
            with self.subTest(quoted):
                self.assertEqual(self._ticks([_REFUSED_TURNS + quoted + _IDLE_FOOTER]), [])

    def test_one_capture_drives_one_actor_and_resume_waits_for_a_fresh_one(self):
        # A pending model-switch follow-up and a sign-in on the same frame: the follow-up
        # goes first; the boot prompt is judged again on the next capture.
        both = "❯ /login\n  ⎿  Login successful\n" + _IDLE
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), both, both])
        self.assertEqual([k for _s, _x, k in sent],
                         [_SWITCH, ("continue", "Enter"), ("/startup", "Enter")])
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), both])
        self.assertEqual([k for _s, _x, k in sent], [_SWITCH, ("continue", "Enter")])

    def test_a_failed_follow_up_send_still_spends_the_capture(self):
        # The follow-up's Enter failed: "continue" may sit staged in the composer, so the
        # boot prompt must wait for a fresh capture instead of submitting "continue/startup".
        both = "❯ /login\n  ⎿  Login successful\n" + _IDLE
        sent = self._ticks([_own(_FABLE_REFUSED_MONITOR), both], fail_keys=(("continue", "Enter"),))
        self.assertEqual([k for _s, _x, k in sent], [_SWITCH, ("continue", "Enter")])

    def test_resume_step_skips_codex_and_honours_the_cooldown(self):
        rs = _mod.resume_step
        self.assertEqual(rs("idle-ready", self.SIGNED_IN, None, "", None, 0.0), ("/startup", "Enter"))
        self.assertIsNone(rs("idle-ready", self.SIGNED_IN, "codex", "", None, 0.0))
        self.assertIsNone(rs("blocked-known", self.SIGNED_IN, None, "", None, 0.0))
        self.assertIsNone(rs("idle-ready", self.SIGNED_IN, None, "", 0.0, 1.0))
        self.assertEqual(rs("idle-ready", self.SIGNED_IN, None, "", 0.0, _mod.TYPED_ANSWER_COOLDOWN_S + 1),
                         ("/startup", "Enter"))


def _outcome(code):
    from delivery.pane_gate import Outcome
    return Outcome("x", code, "as the test says")


class TestARefusedLine(unittest.TestCase):
    """What the monitor does with a line that the sender refused, through its own loop and its own send."""

    def asked(self, codes, *panes, answers=None):
        """The lines the sender was asked for, one exit code for each; `answers` stands in for the allowlist."""
        asked, codes, real = [], iter(codes), _mod.send_keys

        def deliver(line, *a, **kw):
            asked.append(line)
            return _outcome(next(codes))
        patch = unittest.mock.patch.object
        ticks = TestMainAutoAnswerWiring._ticks
        with patch(_mod, "_pg_deliver", deliver), patch(_mod, "_refused_at", {}), \
                patch(_mod, "_AUTO_ANSWER", {**_mod._AUTO_ANSWER, **(answers or {})}):
            ticks(self, list(panes), send=real)
        return asked

    def test_it_is_not_typed_again_at_every_tick(self):
        gate = "Press Enter to continue\n"
        self.assertEqual(self.asked([11] * 10, *[gate] * 10, answers={"press-enter": ("/model opus", "Enter")}), ["/model opus"])
        signed_in = TestResumeAfterSignIn.SIGNED_IN
        self.assertEqual(self.asked([11] * 10, *[signed_in] * 10), ["/startup"])

    def test_a_follow_up_stays_owed_only_when_nothing_went(self):
        refused = _own(_FABLE_REFUSED_MONITOR)
        for code, lines in ((0, 1), (5, 2), (7, 2), (8, 2), (10, 2), (11, 2), (12, 2), (9, 1), (125, 1), (1, 1)):
            with self.subTest(code), unittest.mock.patch.object(_mod, "SEND_RETRY_S", 0.0):
                self.assertEqual(self.asked([code, 0, 0], refused, _IDLE, _IDLE, _IDLE), ["continue"] * lines)

    def test_every_asker_waits_and_another_line_does_not(self):
        with unittest.mock.patch.object(_mod, "_refused_at", {}), unittest.mock.patch.object(_mod, "session_runtime", lambda *a: "claude"), \
                unittest.mock.patch.object(_mod.time, "monotonic") as clock:
            codes, asked = [11, 0, 0, 0], []
            with unittest.mock.patch.object(_mod, "_pg_deliver", lambda line, *a, **kw: asked.append(line) or _outcome(codes[len(asked) - 1])):
                for now, line, want in ((100, "/model", None), (129, "/model", None), (129, "continue", True), (130, "/model", True), (131, "/model", True)):
                    clock.return_value = float(now)
                    self.assertIs(_mod.send_keys("/s", "seat", (line, "Enter")), want, (now, line))
            self.assertEqual(asked, ["/model", "continue", "/model", "/model"])


class TestGreySuggestionIsNoDraft(unittest.TestCase):
    """Claude Code can show a grey suggested reply in an empty composer. Only its colour tells it from a typed draft."""
    _ticks = TestMainAutoAnswerWiring._ticks
    GREY = "\x1b[38;5;246m❯\xa0\x1b[39m\x1b[38;5;246mrun the tests\x1b[39m\n"
    TYPED = "\x1b[39m❯\xa0run the tests\x1b[39m\n"

    def sent(self, *panes):
        return [k for _socket, _session, k in self._ticks(list(panes))]

    def both(self, pane):
        """`pane` with the grey suggestion in its composer, and with the same words typed."""
        head, _, tail = pane.rpartition("❯ \n")
        return head + self.GREY + tail, head + self.TYPED + tail

    def test_the_boot_prompt_after_a_sign_in(self):
        grey, typed = self.both(TestResumeAfterSignIn.SIGNED_IN)
        self.assertEqual(self.sent(typed), [])
        self.assertEqual(self.sent(grey), [("/startup", "Enter")])

    def test_the_continue_after_a_model_switch(self):
        grey, typed = self.both(_IDLE)
        self.assertEqual(self.sent(_own(_FABLE_REFUSED_MONITOR), typed), [_SWITCH])
        self.assertEqual(self.sent(_own(_FABLE_REFUSED_MONITOR), grey), [_SWITCH, ("continue", "Enter")])

    def test_a_turn_refused_at_the_fable_limit(self):
        grey, typed = self.both(_own(_FABLE_REFUSED_MONITOR))
        self.assertEqual(self.sent(typed), [])
        self.assertEqual(self.sent(grey), [_SWITCH])

    def test_a_turn_refused_at_any_other_limit(self):
        refused = _REFUSED_TURNS + _IDLE_FOOTER
        own = "❯ go on\n  ⎿ \xa0\x1b[38;5;211mYou've hit your usage limit · resets 3am\x1b[39m\n" + _IDLE_FOOTER    # no completion line
        for pane in (refused, own):
            for shown, kind in zip((pane, *self.both(pane)), ("turn-rejected", "turn-rejected", None)):
                with self.subTest(shown):
                    kinds, real = [], _mod.compose_state

                    def spy(*args, **kw):
                        said = real(*args, **kw)
                        kinds.append(said[3])
                        return said
                    with unittest.mock.patch.object(_mod, "compose_state", spy):
                        self.sent(shown)
                    self.assertEqual(kinds, [kind])

    def test_the_plain_screen_has_the_same_rows(self):
        for shown in (*_KEPT.values(), "", "a", "\n", self.GREY):
            plain, bare = _mod._plain(shown), _mod._ANSI_SGR.sub("", shown)
            self.assertEqual(plain.count("\n"), bare.count("\n"), shown)
            changed = [row for row, was in zip(plain.split("\n"), bare.split("\n")) if row != was]
            self.assertIn(changed, ([], ["❯ "]), shown)

    def test_what_a_person_typed_is_a_draft_in_any_colour_and_on_any_row(self):
        rule = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m\n"
        foot = rule + "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        # The first two as Claude Code 2.1.353 drew them.
        for box, empty in (("\x1b[39m❯\xa0\x1b[7m \x1b[0m\n", True), ("\x1b[39m❯\xa0\x1b[38;5;153m/compact\x1b[7m\x1b[39m \x1b[0m\n", False),
                           ("\x1b[38;5;246m❯\xa0\x1b[38;5;153m/compact\x1b[39m\n", False), ("\x1b[39m❯\xa0\n  a second row\n", False),
                           (self.GREY, True), (self.TYPED, False), ("\x1b[39m❯\xa0run\x1b[38;5;246m the tests\x1b[39m\n", False)):
            with self.subTest(box):
                self.assertEqual(_mod._composer_is_empty(rule + box + foot), empty)
                self.assertEqual(_mod._composer_is_empty(_mod._plain(rule + box + foot)), empty)


# The same cases with the suggestion as tmux shows it, which is not as it is written above.
_KEPT = json.loads((_Path(__file__).parent / "fixtures/composer-captures.json").read_text(encoding="utf-8"))
for _case in ("a grey mark, a dim suggestion", "a grey mark, a grey suggestion", "a hint of the program"):
    _name = "TestGreySuggestionAsTmuxShows_" + _case.replace(",", "").replace(" ", "_")
    globals()[_name] = type(_name, (TestGreySuggestionIsNoDraft,), {"GREY": _KEPT[f"claude: {_case}"].split("\n")[1] + "\x1b[0m\n"})


class TestSendKeys(unittest.TestCase):
    """send_keys reports what tmux did: True only on a zero exit, False on a
    non-zero exit or when tmux cannot be run at all — never an exception."""

    def _with_fake_tmux(self, script):
        import stat
        import tempfile
        d = tempfile.mkdtemp()
        log = os.path.join(d, "argv.log")
        p = os.path.join(d, "tmux")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n. " + json.dumps(os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib", "tmux-fake-unwrap.sh")) + "\nprintf '%s\\n' \"$@\" > " + json.dumps(log) + "\n"
                    + "[ \"$3\" = list-windows ] && { echo 1; " + script + "; }\n" + script + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return d, log

    def test_zero_exit_is_true_and_the_key_reaches_the_session_pane(self):
        from unittest.mock import patch
        d, log = self._with_fake_tmux("exit 0")
        sock = os.path.join(d, "x.sock")
        with patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ.get("PATH", "")}):
            self.assertTrue(_mod.send_keys(sock, "sutando-core", "Enter"))
        with open(log) as f:
            self.assertEqual(f.read().split("\n")[:6],
                             ["-S", sock, "send-keys", "-t", "=sutando-core:1", "Enter"])

    def test_non_zero_exit_is_false(self):
        from unittest.mock import patch
        d, _ = self._with_fake_tmux("exit 1")
        with patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ.get("PATH", "")}):
            self.assertFalse(_mod.send_keys(os.path.join(d, "x.sock"), "sutando-core", "Enter"))

    def test_an_unrunnable_tmux_is_false_not_an_exception(self):
        from unittest.mock import patch
        with patch.object(_mod.cli_wedge, "core_target", return_value="=sutando-core:0"), \
                patch.object(_mod.subprocess, "run", side_effect=OSError("no tmux")):
            self.assertFalse(_mod.send_keys("/tmp/x.sock", "sutando-core", "Enter"))


class TestStyledPermissionCaretRow(unittest.TestCase):
    """Claude Code 2.1 styles the selected option's number grey (SGR 38;5;246): the caret
    row must stay dialog evidence, or the card loses its Yes button and every click goes stale."""

    # The bottom of a real capture-pane -e frame of a Bash permission dialog.
    STYLED = (
        " Bash command\n"
        "\x1b[38;5;246m Run the specified bash command\x1b[39m\n"
        "\x1b[38;5;246m" + "╌" * 60 + "\x1b[39m\n"
        " sh -c 'for f in ./x; do rm \"$f\"; done'\n"
        "\x1b[38;5;246m" + "╌" * 60 + "\x1b[39m\n"
        " This command requires approval\n"
        "\n"
        " Do you want to proceed?\n"
        " \x1b[38;5;153m❯\x1b[39m \x1b[38;5;246m1. \x1b[38;5;153mYes\x1b[39m\n"
        "   \x1b[38;5;246m2. \x1b[39mYes, and don’t ask again for: sh -c 'for f in ./x; do rm \"$f\"; done'\n"
        "   \x1b[38;5;246m3. \x1b[39mNo\n"
        "\n"
        " \x1b[38;5;246mEsc to cancel · Tab to amend\x1b[39m\n")

    def _card(self):
        from hitl import tui_gate
        plain = _mod._ANSI_SGR.sub("", self.STYLED)
        state, detail, prompt, kind = compose_state(plain, "idle", True, styled_pane=self.STYLED)
        self.assertEqual(state, "blocked-human")
        self.assertIn("❯ 1. Yes", prompt)
        return tui_gate, prompt, state, tui_gate.requirement_for(
            state, kind, prompt, "s", detail, "fallback")

    def test_the_card_offers_yes_and_no(self):
        _, _, _, req = self._card()
        self.assertEqual(req.kind, "permission")
        self.assertEqual([a.label for a in req.actions], ["No", "Yes", "Open terminal"])
        self.assertNotIn("╌", req.message)
        self.assertIn("This command requires approval Do you want to proceed?", req.message)

    def test_yes_is_typed_into_the_dialog_on_screen(self):
        tui_gate, prompt, state, req = self._card()
        req.chosen_action = "allow"
        self.assertEqual(tui_gate.keys_for(req, prompt, state), ["Enter"])
        req.chosen_action = "deny"
        self.assertEqual(tui_gate.keys_for(req, prompt, state), ["Down", "Down", "Enter"])


class TestStyledWriteFileDialog(unittest.TestCase):
    """#5544 verification: a Write dialog asks "Do you want to create", which no permission
    signature names, so only its caret row makes it a gate; lose it and the card is Open terminal."""

    STYLED = (
        " Create file\n"
        "\x1b[38;5;246m" + "╌" * 60 + "\x1b[39m\n"
        " notes/plan.md\n"
        "   1 # Plan\n"
        "\x1b[38;5;246m" + "╌" * 60 + "\x1b[39m\n"
        " Do you want to create plan.md?\n"
        " \x1b[38;5;153m❯\x1b[39m \x1b[38;5;246m1. \x1b[38;5;153mYes\x1b[39m\n"
        "   \x1b[38;5;246m2. \x1b[39mYes, allow all edits during this session (shift+tab)\n"
        "   \x1b[38;5;246m3. \x1b[39mNo\n"
        "\n"
        " \x1b[38;5;246mEsc to cancel · Tab to amend\x1b[39m\n")

    def test_the_write_card_offers_yes_that_types_into_the_dialog(self):
        from hitl import tui_gate
        plain = _mod._ANSI_SGR.sub("", self.STYLED)
        state, detail, prompt, kind = compose_state(plain, "idle", True, styled_pane=self.STYLED)
        req = tui_gate.requirement_for(state, kind, prompt, "s", detail, "fallback")
        self.assertEqual(req.kind, "permission")
        self.assertEqual([a.label for a in req.actions], ["No", "Yes", "Open terminal"])
        req.chosen_action = "allow"
        self.assertEqual(tui_gate.keys_for(req, prompt, state), ["Enter"])


class TestEnsureTmuxOnPath(unittest.TestCase):
    """Mini-verified 2026-07-14: a detached spawn without Homebrew on PATH made bare
    `tmux` fail → healthy core mis-read as crashed. The monitor must self-heal PATH."""

    def test_prepends_tmux_dir_when_not_on_path(self):
        import sys
        orig_path = os.environ.get("PATH", "")
        orig_which = _mod.shutil.which
        orig_exists = _mod.os.path.exists
        try:
            _mod.shutil.which = lambda _n: None            # tmux not on PATH
            _mod.os.path.exists = lambda p: p == "/opt/homebrew/bin/tmux"
            os.environ["PATH"] = "/usr/bin"
            _mod._ensure_tmux_on_path()
            self.assertIn("/opt/homebrew/bin", os.environ["PATH"].split(os.pathsep))
        finally:
            _mod.shutil.which = orig_which
            _mod.os.path.exists = orig_exists
            os.environ["PATH"] = orig_path

    def test_noop_when_tmux_already_resolvable(self):
        orig_path = os.environ.get("PATH", "")
        orig_which = _mod.shutil.which
        try:
            _mod.shutil.which = lambda _n: "/usr/bin/tmux"  # already found
            os.environ["PATH"] = "/usr/bin"
            _mod._ensure_tmux_on_path()
            self.assertEqual(os.environ["PATH"], "/usr/bin")  # untouched
        finally:
            _mod.shutil.which = orig_which
            os.environ["PATH"] = orig_path


    def test_prepends_the_shared_resolvers_dir(self):
        from unittest.mock import patch
        orig_path = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = "/usr/bin"
            with patch.object(_mod.shutil, "which", return_value=None), \
                    patch.object(_mod.tmux_probe, "tmux_binary", return_value="/fake/dir/tmux"):
                _mod._ensure_tmux_on_path()
            self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], "/fake/dir")
        finally:
            os.environ["PATH"] = orig_path

    def test_bare_fallback_leaves_path_alone(self):
        from unittest.mock import patch
        orig_path = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = "/usr/bin"
            with patch.object(_mod.shutil, "which", return_value=None), \
                    patch.object(_mod.tmux_probe, "tmux_binary", return_value="tmux"):
                _mod._ensure_tmux_on_path()
            self.assertEqual(os.environ["PATH"], "/usr/bin")
        finally:
            os.environ["PATH"] = orig_path


class TestMainOnce(unittest.TestCase):
    """End-to-end --once through the SHARED runtime-health derivation: with no
    live sutando-core, runtime_health.derive() → 'offline' → the supervisor
    writes state 'crashed'. Exercises main()/_load_runtime_health()/capture()/
    gateway_alive()/_atomic_write() in-process (not just classify/compose)."""

    def test_once_writes_crashed_with_no_core(self):
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "state", "core-supervisor.json")
            argv = ["core-input-watch.py", "--socket",
                    os.path.join(td, "nope.sock"), "--out", out, "--once"]
            old = sys.argv
            sys.argv = argv
            try:
                main()
            finally:
                sys.argv = old
            with open(out) as f:
                sig = json.load(f)
        self.assertEqual(sig["state"], "crashed")
        self.assertEqual(sig["session"], "sutando-core")

    def test_a_dead_seat_whose_input_session_lives_on_is_crashed(self):
        import shutil
        import subprocess
        import sys
        import tempfile
        tmux = shutil.which("tmux")
        if tmux is None:
            self.skipTest("tmux not installed")
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "sock")
            seat = "sutando-worker-" + "a" * 32
            subprocess.run([tmux, "-S", sock, "new-session", "-d", "-s", seat + "-input", "sleep 60"],
                           check=True)
            out = os.path.join(td, "state", f"core-supervisor.{seat}.json")
            old, old_sock = sys.argv, os.environ.get("SUTANDO_TMUX_SOCKET")
            sys.argv = ["core-input-watch.py", f"--socket={sock}", f"--session={seat}",
                        f"--out={out}", "--no-chat-escalation", "--once"]
            try:
                main()
            finally:
                sys.argv = old
                if old_sock is None:
                    os.environ.pop("SUTANDO_TMUX_SOCKET", None)
                else:
                    os.environ["SUTANDO_TMUX_SOCKET"] = old_sock
                subprocess.run([tmux, "-S", sock, "kill-server"], check=False)
            with open(out) as f:
                self.assertEqual(json.load(f)["state"], "crashed")

    def test_capture_reads_the_core_on_a_base_index_1_host(self):
        import shutil
        import subprocess
        import tempfile
        import time
        tmux = shutil.which("tmux")
        if tmux is None:
            self.skipTest("tmux not installed")
        with tempfile.TemporaryDirectory() as td:
            conf, sock = os.path.join(td, "base1.conf"), os.path.join(td, "sock")
            with open(conf, "w") as f:
                f.write("set -g base-index 1\n")
            subprocess.run([tmux, "-f", conf, "-S", sock, "new-session", "-d", "-s", "sutando-core",
                            "printf 'core pane here\\n'; sleep 60"], check=True)
            try:
                frame = ""
                for _ in range(20):
                    frame = _mod.capture(sock, "sutando-core") or ""
                    if "core pane here" in frame:
                        break
                    time.sleep(0.1)
                self.assertIn("core pane here", frame)
            finally:
                subprocess.run([tmux, "-S", sock, "kill-server"], check=False)

    def test_capture_and_keys_target_the_lowest_window_exactly(self):
        from unittest.mock import patch
        seen = []

        class R:
            returncode, stdout = 0, ""
        with patch.object(_mod.cli_wedge, "core_target", return_value="=seat:1") as target, \
                patch.object(_mod.cli_wedge, "capture_pane", return_value="frame") as cap, \
                patch.object(_mod.subprocess, "run", side_effect=lambda argv, **k: seen.append(argv) or R()):
            self.assertEqual(_mod.capture("s.sock", "seat"), "frame")
            self.assertTrue(_mod.send_keys("s.sock", "seat", "Enter"))
        self.assertEqual([c.args for c in target.call_args_list], [("s.sock", "seat")] * 2)
        cap.assert_called_once_with("s.sock", "=seat:1")
        self.assertEqual(seen, [__import__("tmux_pane_keys").argv("s.sock", "=seat:1", "Enter")])

    def test_no_core_window_means_no_capture_and_no_keys(self):
        from unittest.mock import patch
        with patch.object(_mod.cli_wedge, "core_target", return_value=None), \
                patch.object(_mod.subprocess, "run") as run:
            self.assertIsNone(_mod.capture("s.sock", "seat"))
            self.assertFalse(_mod.send_keys("s.sock", "seat", "Enter"))
        run.assert_not_called()

    def test_once_blocked_prompt_debounces_on_first_tick(self):
        """A fresh gate with --stable 2 must NOT escalate on the first tick — the
        debounce holds it as 'running (settling)' until the prompt persists. Drives
        the settling branch + the --app-data gateway probe in-process."""
        import sys
        import tempfile

        class _FakeRH:  # stand in for runtime-health: session alive + working
            TMUX_SOCKET = None
            SESSION = None

            def derive(self):
                return {"health": "working"}

        orig_cap, orig_load = _mod.capture_styled, _mod._load_runtime_health
        _mod.capture_styled = lambda sock, sess: _BYPASS   # a recognized gate
        _mod._load_runtime_health = lambda: _FakeRH()
        try:
            with tempfile.TemporaryDirectory() as td:
                out = os.path.join(td, "state", "core-supervisor.json")
                argv = ["core-input-watch.py", "--socket", "/x", "--out", out,
                        "--app-data", td, "--stable", "2", "--once"]
                old = sys.argv
                sys.argv = argv
                try:
                    main()
                finally:
                    sys.argv = old
                with open(out) as f:
                    sig = json.load(f)
        finally:
            _mod.capture_styled, _mod._load_runtime_health = orig_cap, orig_load
        # stable=2, first tick → prompt seen once (< 2) → debounced to running.
        self.assertEqual(sig["state"], "running")


# A worker pane captured live 2026-10-11 (worker-a): a stale usage-limit banner under
# the composer while turns kept finishing, with the CLI's optional feedback survey above it.
_SURVEY = ("● How is Claude doing this session? (optional)\n"
           "  1: Bad    2: Fine   3: Good   0: Dismiss\n"
           "                                        ✔ Update installed · Restart to update\n")
_WORKER_FOOTER = ("──────── seat-1 ─\n❯ \n────────\n")
_LIMIT_BANNER = ("  ⚠ Usage limit reached · limit resets Oct 13 at 11pm\n"
                 "    Continuing automatically at Oct 13 at 11pm · esc to cancel\n")
_BYPASS_FOOTER = "  ⏵⏵ bypass permissions on · 1 monitor · ← for agents · ↓ to manage"
_EARLIER_TURN = ("⏺ The task watcher on my inbox hit its 30-minute limit, so I restarted it.\n"
                 "✻ Churned for 27s · done 1:55 PM · 1 monitor still running\n")
_LATER_TURN = ("⏺ Monitor(Streaming task watcher (worker-a inbox))\n"
               "  ⎿  Monitor started · task task-a · timeout 1800s\n"
               "✻ Brewed for 22s · done 1:58 PM · 1 monitor still running\n")
_LIVE_BEFORE = _EARLIER_TURN + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
_LIVE_PANE = _EARLIER_TURN + _LATER_TURN + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER


class TestStaleLimitBanner(unittest.TestCase):
    """A usage-limit banner the seat has outrun (a turn finished after it was first seen)
    is not a block; one with no later turn is a session-limit gate, never `unknown`."""

    def _compose(self, pane, before):
        stale, baseline = _mod.limit_step(before, None, "/nonexistent-ws")
        self.assertFalse(stale)
        stale, _ = _mod.limit_step(pane, baseline, "/nonexistent-ws")
        return compose_state(pane, "idle", True, limit_stale=stale)

    def test_live_pane_with_turns_finishing_under_the_banner_is_not_blocked(self):
        state = self._compose(_LIVE_PANE, _LIVE_BEFORE)
        self.assertEqual(state[0], "idle-ready")

    def test_banner_with_no_later_turn_escalates_as_a_usage_limit(self):
        state = self._compose(_LIVE_BEFORE, _LIVE_BEFORE)
        self.assertEqual(state[:2], ("blocked-human", "awaiting user: usage-limit"))
        self.assertEqual(state[3], "usage-limit")
        self.assertIsNone(auto_answer("usage-limit"))

    def test_first_sight_of_the_banner_is_never_stale(self):
        stale, _ = _mod.limit_step(_LIVE_PANE, None, "/nonexistent-ws")
        self.assertFalse(stale)
        self.assertEqual(compose_state(_LIVE_PANE, "idle", True)[3], "usage-limit")

    def test_the_wait_line_alone_is_a_usage_limit_never_unknown(self):
        pane = _WORKER_FOOTER + "    Continuing automatically at 11pm · esc to cancel\n" + _BYPASS_FOOTER
        self.assertEqual(classify(pane)[0], "usage-limit")

    def test_the_wait_line_under_hit_your_session_limit_stays_session_limit(self):
        self.assertEqual(classify(_SESSION_LIMIT)[0], "session-limit")

    def test_a_refused_turn_under_the_banner_is_no_evidence(self):
        refused = "❯ /startup\n  ⎿  You've hit your usage limit\n✻ Cooked for 1s · done 2:01 PM\n"
        pane = _EARLIER_TURN + refused + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
        stale, _ = _mod.limit_step(pane, _mod.limit_baseline(_LIVE_BEFORE), "/nonexistent-ws")
        self.assertFalse(stale)

    def test_a_refused_turn_of_two_seconds_or_more_is_no_evidence(self):
        for line in ("  ⎿  You've hit your usage limit · resets Oct 13 at 11pm",
                     "  ⎿  You're out of usage credits. Run /usage-credits to keep going."):
            refused = f"❯ /startup\n{line}\n✻ Cooked for 2s · done 2:01 PM\n"
            pane = _EARLIER_TURN + refused + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
            stale, _ = _mod.limit_step(pane, _mod.limit_baseline(_LIVE_BEFORE), "/nonexistent-ws")
            self.assertFalse(stale, line)
            self.assertEqual(compose_state(pane, "idle", True, limit_stale=stale)[3], "usage-limit")

    def test_a_refusal_in_an_earlier_turn_does_not_discount_a_later_one(self):
        pane = ("❯ /startup\n  ⎿  You've hit your usage limit\n✻ Cooked for 2s · done 1:57 PM\n"
                + _LATER_TURN + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER)
        stale, _ = _mod.limit_step(pane, _mod.limit_baseline(_LIVE_BEFORE), "/nonexistent-ws")
        self.assertTrue(stale)

    def _polls(self, panes, every=3.0):
        """Drive limit_step + compose_state over successive captures `every` seconds apart, as the loop does."""
        baseline, out = None, []
        for n, pane in enumerate(panes):
            stale, baseline = _mod.limit_step(pane, baseline, "/nonexistent-ws", now=n * every)
            st = compose_state(pane, "idle", True, limit_stale=stale)
            out.append((st[0], st[3]))
        return out

    def test_a_refused_turn_after_the_stale_verdict_turns_it_off(self):
        refused = "❯ /startup\n  ⎿  You've hit your usage limit\n✻ Cooked for 2s · done 2:05 PM\n"
        third = _EARLIER_TURN + _LATER_TURN + refused + _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
        self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, third]),
                         [("blocked-human", "usage-limit"), ("idle-ready", None),
                          ("blocked-human", "usage-limit")])

    # The next turn's first seconds: its spinner is up and the finished turn above has left the screen.
    _TAIL = _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
    _JUST_STARTED = "❯ task-b\n✳ Choreographing… (4s)\n" + _TAIL

    def test_a_turn_that_just_started_does_not_bring_the_stale_banner_back(self):
        """The finished turn that outran the banner scrolls away before the new one has run long enough to count."""
        self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, self._JUST_STARTED, self._TAIL])[1:],
                         [("idle-ready", None)] * 3)

    def test_a_turn_that_ran_and_shows_no_finished_row_yet_has_outrun_the_banner(self):
        """A turn ended, and its reply stood on screen with no finished row."""
        flying = "❯ task-b\n✳ Choreographing… (42s · ↓ 1.2k tokens)\n" + self._TAIL
        ended = "⏺ The rest of the push is ready in the worktree.\n  Nothing is committed.\n" + self._TAIL
        self.assertEqual(self._polls([_LIVE_BEFORE, flying, ended])[1:], [("idle-ready", None)] * 2)
        refused = "❯ task-b\n  ⎿  You've hit your usage limit\n" + self._TAIL
        self.assertEqual(self._polls([_LIVE_BEFORE, flying, refused])[2], ("blocked-human", "usage-limit"))

    def test_a_refusal_no_poll_saw_is_blocked_once_nothing_on_screen_shows_a_turn_ran(self):
        """The refused turn and its rows came and went between two polls: the screen is unknown, not still outrun."""
        blocked, ready = ("blocked-human", "usage-limit"), ("idle-ready", None)
        gone = "⏺ An earlier reply.\n" + self._TAIL
        flying = "❯ task-b\n✳ Choreographing… (42s · ↓ 1.2k tokens)\n" + self._TAIL
        for ran in (_LIVE_PANE, flying):
            self.assertEqual(self._polls([_LIVE_BEFORE, ran, gone, gone, gone, gone], every=20.0),
                             [blocked, ready, ready, ready, ready, blocked])
        # Turns too short to prove anything do not extend it.
        self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE] + [self._JUST_STARTED] * 4, every=20.0)[-1], blocked)

    def test_an_unknown_stretch_blocks_once_until_work_is_seen_again(self):
        """Every change to blocked is one message to the owner: short turns and blank looks add none."""
        blocked = ("blocked-human", "usage-limit")
        unknown = ["⏺ An earlier reply.\n" + self._TAIL, self._JUST_STARTED] * 25
        flying = "❯ task-b\n✳ Choreographing… (42s · ↓ 1.2k tokens)\n" + self._TAIL

        def warnings(panes):
            out = self._polls(panes)
            return sum(b == blocked != a for a, b in zip(out, out[1:]))
        self.assertEqual(warnings([_LIVE_BEFORE, _LIVE_PANE] + unknown), 1)
        self.assertEqual(warnings([_LIVE_BEFORE, _LIVE_PANE] + unknown + [flying] + unknown), 2)

    def test_the_bound_counts_time_since_work_was_seen_not_looks(self):
        gone = "⏺ An earlier reply.\n" + self._TAIL
        for gap, stale in ((59.0, True), (61.0, False), (3600.0, False)):
            baseline = None
            for pane, now in ((_LIVE_BEFORE, 0.0), (_LIVE_PANE, 3.0), (gone, 3.0 + gap)):
                got, baseline = _mod.limit_step(pane, baseline, "/nonexistent-ws", now=now)
            self.assertEqual(got, stale, gap)

    def test_a_banner_stays_outrun_while_the_turn_that_ran_is_on_screen(self):
        self.assertEqual(self._polls([_LIVE_BEFORE] + [_LIVE_PANE] * 3 + [self._JUST_STARTED], every=3600.0)[1:4],
                         [("idle-ready", None)] * 3)
        self.assertEqual(self._polls([_LIVE_BEFORE] + [_LIVE_PANE] * 30 + [self._JUST_STARTED], every=30.0)[1:],
                         [("idle-ready", None)] * 31)

    def test_a_turn_that_just_started_under_a_standing_banner_is_still_blocked(self):
        self.assertEqual(self._polls([_LIVE_BEFORE, self._JUST_STARTED])[1], ("blocked-human", "usage-limit"))

    def test_a_refusal_after_the_finished_turn_scrolled_away_is_blocked(self):
        for done in ("", "✻ Cooked for 2s · done 2:05 PM\n"):
            refused = "❯ task-b\n  ⎿  You've hit your usage limit\n" + done + self._TAIL
            stale, baseline = False, None
            for pane in (_LIVE_BEFORE, _LIVE_PANE, self._JUST_STARTED, refused):
                stale, baseline = _mod.limit_step(pane, baseline, "/nonexistent-ws")
            self.assertFalse(stale, done)
            # Its rows gone too, the banner stands until a turn runs again.
            self.assertFalse(_mod.limit_step(self._TAIL, baseline, "/nonexistent-ws")[0], done)

    def test_a_refusal_with_no_finished_row_below_the_finished_turn_is_blocked(self):
        """The finished turn is still on screen; the refused one below it never shows a row."""
        above, refusal = _EARLIER_TURN + _LATER_TURN, "❯ task-b\n  ⎿  You've hit your usage limit\n"
        blocked, ready = ("blocked-human", "usage-limit"), ("idle-ready", None)
        for below, want in ((refusal, blocked),
                            (refusal + "❯ /login\n  ⎿  Login successful\n", ready),
                            (refusal + "❯ task-c\n✳ Choreographing… (42s · ↓ 1.2k tokens)\n", ready)):
            panes = [_LIVE_BEFORE, _LIVE_PANE] + [above + below + self._TAIL] * 40
            self.assertEqual(self._polls(panes)[2:], [want] * 40, below)
        for quoted in ("❯ check the auth log\n⏺ Bash(tail -1 auth.log)\n  ⎿  Login successful\n",
                       "❯ the worker printed:\n  ⎿  Login successful\n", "❯ /show-log\n  ⎿  Login successful\n",
                       "● The CLI printed this line:\n  ⎿  Login successful\n", "  ⎿  Login successful\n"):
            pane = above + refusal + quoted + self._TAIL
            self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, pane])[-1], blocked, quoted)

    def test_quoted_limit_words_under_the_finished_turn_are_no_refusal(self):
        said = "You've hit your usage limit"
        above, blocked, ready = _EARLIER_TURN + _LATER_TURN, ("blocked-human", "usage-limit"), ("idle-ready", None)
        call = "❯ look at the log\n⏺ Bash(grep limit pane.log)\n"
        for below, want in (
                (f'❯ why did it say "{said}"?\n', ready),
                (f"❯ {said}\n", ready),
                (f"❯ this came:\n  {said} · resets 3am\n", ready),
                (f'❯ why?\n⏺ "{said}" is what the CLI prints when it refuses.\n', ready),
                (f"{call}  ⎿  {said} · resets 3am\n", ready),
                (f"{call}  ⎿  two rows\n     {said}\n", ready),
                (f"❯ look\n⏺ Bash(grep limit pane.log |\n      tail -1)\n  ⎿  {said}\n", ready),
                (f"❯ look\n⏺ plugin:logs - read (MCP)(limit)\n  ⎿  {said}\n", ready),
                (f"❯ look\n⏺ Web Search(limit)\n  ⎿  {said}\n", ready),
                # A screen that a tool printed: its own rows stand further in than the tool's.
                (f"{call}  ⎿  ❯ go\n       ⎿  {said}\n", ready),
                (f"{call}  ⎿  two rows\n     ❯ go\n     ⏺ {said}\n       ⎿  {said}\n     ⏺ Bash(ls)\n", ready),
                (f"{call}  ⎿  two rows\n     ⏺ Bash(ls)\n  ⎿  {said}\n", blocked),
                (f"{call}  ⎿  two rows\n       ⎿  one\n       ⎿  {said}\n", ready),
                (f"❯ go\n  ⎿  {said}\n", blocked),
                ("❯ go\n  ⎿  You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage\n", blocked),
                (f"❯ look\n⏺ Bash(grep limit pane.log)\n❯ go\n  ⎿  {said}\n", blocked),
                (f"{call}  ⎿  two rows\n       ⎿  {said}\n  ⎿  {said} · resets 3am\n", blocked),
                (f"{call}  ⎿  two rows\n❯ go\n     ⎿  {said}\n", blocked),
                (f"❯ go\n⏺ Half Done (see below)\n  ⎿  {said}\n", blocked),
                (f"❯ go\n⏺ {said} · resets 3am\n", blocked),
                # The limit hit in the middle of a turn: its row comes after the tool's own output.
                (f"{call}  ⎿  two rows\n  ⎿  {said} · resets 3am\n", blocked),
                (f"{call}  ⎿  {said}\n\n  ⎿  {said} · resets 3am\n", blocked),
                (f"❯ go\n⏺ Half of it is done.\n  ⎿  {said}\n", blocked)):
            with self.subTest(below):
                self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, above + below + self._TAIL])[-1], want)

    def test_a_finished_turn_that_quoted_limit_words_ran(self):
        gate = sys.modules[_mod.limit_step.__module__]
        done = "✻ Cooked for 22s · done 2:05 PM\n"
        call = "❯ look\n⏺ Bash(grep limit pane.log)\n"
        for turn, ran in ((call + "  ⎿  You've hit your usage limit\n", True),
                          ('❯ why "You\'ve hit your usage limit"?\n⏺ The plan ran out.\n', True),
                          (call + "  ⎿  two rows\n  ⎿  You've hit your usage limit\n", False)):
            self.assertEqual([r for _, r in gate._turns(turn + done)], [ran], turn)

    def test_a_refusal_that_stood_when_the_banner_showed_yields_to_an_accepted_record(self):
        pane = _EARLIER_TURN + "❯ task-b\n  ⎿  You've hit your usage limit\n" + self._TAIL
        gate = sys.modules[_mod.limit_step.__module__]
        for accepted in (True, False):
            with unittest.mock.patch.object(gate, "provider_allows_now", return_value=accepted):
                _, baseline = _mod.limit_step(pane, None, "/nonexistent-ws")
                self.assertEqual(_mod.limit_step(pane, baseline, "/nonexistent-ws")[0], accepted)

    def test_a_new_banner_after_the_finished_turn_scrolled_away_is_blocked(self):
        self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, self._JUST_STARTED,
                                      self._TAIL.replace("Oct 13", "Oct 20")])[-1],
                         ("blocked-human", "usage-limit"))

    def test_a_new_banner_after_the_stale_verdict_turns_it_off(self):
        third = _LIVE_PANE.replace("Oct 13", "Oct 20")
        self.assertEqual(self._polls([_LIVE_BEFORE, _LIVE_PANE, third]),
                         [("blocked-human", "usage-limit"), ("idle-ready", None),
                          ("blocked-human", "usage-limit")])

    def test_a_turn_that_runs_after_a_refusal_makes_it_stale_again(self):
        refused = "❯ /startup\n  ⎿  You've hit your usage limit\n✻ Cooked for 2s · done 2:05 PM\n"
        ran = "⏺ Done.\n✻ Worked for 9s · done 2:30 PM\n"
        body = _EARLIER_TURN + _LATER_TURN + refused
        tail = _SURVEY + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER
        self.assertEqual(self._polls([_LIVE_BEFORE, body + tail, body + ran + tail])[1:],
                         [("blocked-human", "usage-limit"), ("idle-ready", None)])

    def test_stripping_a_stale_banner_keeps_refusals_inside_turns(self):
        refusal = "  ⎿  You've hit your usage limit"
        stripped = _mod.strip_limit_banners(f"❯ /startup\n{refusal}\n✻ Cooked for 2s · done 2:05 PM\n"
                                            + _WORKER_FOOTER + _LIMIT_BANNER + _BYPASS_FOOTER)
        self.assertIn(refusal, stripped)
        self.assertNotIn("Usage limit reached", stripped)
        self.assertNotIn("Continuing automatically", stripped)

    def test_a_changed_suffix_on_the_same_turn_is_not_a_new_turn(self):
        pane = _LIVE_BEFORE.replace("1 monitor still running", "2 monitors still running")
        stale, _ = _mod.limit_step(pane, _mod.limit_baseline(_LIVE_BEFORE), "/nonexistent-ws")
        self.assertFalse(stale)

    def test_stale_banner_never_hides_a_real_prompt_below_the_survey(self):
        pane = (_EARLIER_TURN + _LATER_TURN + _SURVEY + _WORKER_FOOTER
                + "  Do you want to proceed?\n  Allow this action\n  Esc to cancel\n"
                + _LIMIT_BANNER + _BYPASS_FOOTER)
        stale, _ = _mod.limit_step(pane, _mod.limit_baseline(_LIVE_BEFORE), "/nonexistent-ws")
        self.assertTrue(stale)
        self.assertEqual(compose_state(pane, "idle", True, limit_stale=stale)[:2],
                         ("blocked-human", "awaiting user: permission"))

    def test_the_room_notice_reads_a_usage_limit(self):
        import core_gate_notice
        self.assertEqual(core_gate_notice.reason("blocked-human", "usage-limit"), "it hit a usage limit")

    def test_survey_alone_is_unchanged(self):
        self.assertIsNone(classify(_EARLIER_TURN + _SURVEY + _WORKER_FOOTER + _BYPASS_FOOTER))

    def test_survey_with_a_real_permission_prompt_below_still_escalates(self):
        pane = _SURVEY + "  Do you want to proceed?\n  Allow this action\n  Esc to cancel\n" + _BYPASS_FOOTER
        self.assertEqual(classify(pane)[0], "permission")

    def test_non_limit_abnormal_lines_are_never_stripped(self):
        pane = "Paste code here if prompted >\n" + _LIMIT_BANNER
        self.assertIn("Paste code here", _mod.strip_limit_banners(pane))


# Three false pages on worker seats, owner-marked false: a stale limit banner under an idle or
# working composer, with nothing on screen waiting for an answer.
_STALE_BANNER = ("  ⚠ Usage limit reached · continuing automatically at 2am · esc to cancel\n"
                 "  ⚠ /usage-credits to continue now\n")
_RULE = "────────────────────────────────────────\n"
_SEAT_FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
_ALERT_WORKING = ("● Sent the reviewer a cross-session message.\n"
                  "✻ Thinking… (12s · esc to interrupt)\n" + _RULE + "❯ \n" + _RULE
                  + _STALE_BANNER + _SEAT_FOOTER)
_ALERT_WAITING_PROSE = ("● Waiting on the reviewer's approval; nothing is needed from the owner.\n"
                        "  the witness with the owner's relay-pause call waits on that approval;"
                        " the inbox watcher is armed.\n" + _RULE + "❯ \n" + _RULE
                        + _STALE_BANNER + _SEAT_FOOTER)
_ALERT_DONE = ("● room-destination change that's already shipped.\n"
               "✻ Worked for 2m 27s · done 2:23 PM · 1 monitor still running\n"
               "  ✔ Update installed · Restart to update\n" + _RULE + "❯ \n" + _RULE
               + _STALE_BANNER + _SEAT_FOOTER)
_REFUSED_LIMIT_TURN = ("❯ check the inbox\n  ⎿  You've hit your session limit · resets 2am\n"
                       "✻ Worked for 0s\n" + _RULE + "❯ \n" + _RULE + _SEAT_FOOTER)
# A worker seat stopped at its limit with a delivered task refused under the CLI's live banner.
_REFUSED_UNDER_BANNER = ("❯ TASK_FILE: task-1.txt\n  ⎿  You've hit your 5-hour limit\n"
                         "✻ Worked for 0s\n" + _RULE + "❯ \n" + _RULE
                         + "  ⚠ Usage limit reached · limit resets 8:50pm\n"
                           "  Continuing automatically at 8:50pm · Esc to cancel\n" + _SEAT_FOOTER)
# The same banner over a turn that ran: only the pool's answer says whether it holds anything.
_BANNER_OVER_WORK = ("❯ TASK_FILE: task-1.txt\n● Logged the result.\n✻ Worked for 2m 27s · done 6:12 PM\n"
                     + _REFUSED_UNDER_BANNER.split(_RULE, 1)[1])
_LIMIT_MENU = ("  ⎿  You've hit your weekly limit · resets Sep 27 at 2am\n"
               "  What do you want to do?\n  ❯ 1. Stop and wait for limit to reset\n"
               "    2. Switch to extra usage\n  Enter to confirm · Esc to cancel\n")
_PERMISSION = ("● I need to run a command.\n  Bash command\n    rm -rf build\n"
               "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n  Esc to cancel\n")


class TestStaleBannerOnASeatDoesNotPage(unittest.TestCase):
    """A seat watcher that owes no work pages a gate only on a prompt on screen; whether a
    worker owes work is its pool's answer, read through the pool's `--owes-work-cmd`."""

    def _seat(self, panes, owes=False):
        baseline, out = None, []
        for pane in panes:
            stale, baseline = _mod.limit_step(pane, baseline, "/nonexistent-ws", owes_work=owes)
            st = compose_state(pane, "idle", True, limit_stale=stale, styled_pane=pane)
            out.append(st[0])
        return out

    def test_the_three_false_pages_read_as_not_blocked_on_a_seat(self):
        for name, pane in (("working", _ALERT_WORKING), ("waiting prose", _ALERT_WAITING_PROSE),
                           ("finished turn", _ALERT_DONE)):
            with self.subTest(alert=name):
                self.assertNotIn("blocked-human", self._seat([pane] * 3))

    def test_the_prose_alone_was_never_the_trigger(self):
        pane = _ALERT_WAITING_PROSE.replace(_STALE_BANNER, "")
        self.assertEqual(compose_state(pane, "idle", True)[0], "idle-ready")

    def test_control_the_core_with_queued_work_still_pages_a_banner_nothing_outran(self):
        self.assertEqual(self._seat([_ALERT_DONE] * 3, owes=True), ["blocked-human"] * 3)

    def test_controls_a_real_prompt_pages_on_a_seat(self):
        for name, pane, kind in (("refused limit turn", _REFUSED_LIMIT_TURN, "turn-rejected"),
                                 ("limit menu", _LIMIT_MENU, "selection"),
                                 ("permission dialog", _PERMISSION, "selection"),
                                 ("permission under a stale banner",
                                  _PERMISSION + _STALE_BANNER + _SEAT_FOOTER, "selection")):
            with self.subTest(control=name):
                stale, _ = _mod.limit_step(pane, None, "/nonexistent-ws", owes_work=False)
                st = compose_state(pane, "idle", True, limit_stale=stale)
                self.assertEqual((st[0], st[3]), ("blocked-human", kind))

    def test_an_unforeseen_dialog_still_pages_under_a_stale_banner(self):
        pane = ("  Overwrite the existing config file?\n  (Enter to confirm · Esc to cancel)\n"
                + _STALE_BANNER + _SEAT_FOOTER)
        stale, _ = _mod.limit_step(pane, None, "/nonexistent-ws", owes_work=False)
        self.assertEqual(compose_state(pane, "idle", True, limit_stale=stale)[0], "blocked-human")
        self.assertEqual(compose_state(pane.replace(_STALE_BANNER, ""), "idle", True)[:2],
                         ("blocked-human", "awaiting user: unknown"))

    def test_a_turn_in_flight_above_the_composer_outruns_the_banner_with_work_owed(self):
        mid_turn = ("● Writing the result file now.\n"
                    "✳ Choreographing… (running Stop hooks… 2/3 · 2m 37s)\n"
                    "  ✔ Update installed · Restart to update\n" + _RULE + "❯ \n" + _RULE
                    + _STALE_BANNER + _SEAT_FOOTER)
        for name, pane in (("stop hooks", mid_turn), ("thinking", _ALERT_WORKING)):
            with self.subTest(spinner=name):
                self.assertNotIn("blocked-human", self._seat([pane] * 3, owes=True))

    def test_owes_work_is_the_cores_queue_and_a_seat_without_its_pools_check_owes_none(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ws = _Path(td)
            self.assertIs(_mod.owes_work("worker-seat", ws), False)
            self.assertIs(_mod.owes_work("", ws), False)
            (ws / "tasks").mkdir()
            (ws / "tasks" / "task-1.txt").write_text("task: x\n")
            self.assertIs(_mod.owes_work("", ws), True)
            self.assertIs(_mod.owes_work("worker-seat", ws), False)
            # The core's own queue never answers for a seat, even with the pool's check given.
            self.assertIs(_mod.owes_work("worker-seat", ws, _owes_cmd("false")), False)


def _owes_cmd(out, code=0):
    """A stand-in for the pool's injected check: prints `out`, exits `code`."""
    return [sys.executable, "-c", f"import sys; print({out!r}); sys.exit({code})"]


class TestMonitorLoopRecapturesAfterTheOwesQuery(unittest.TestCase):
    """The seat monitor's own loop: a pool query that ran this tick (a cache miss) may have taken
    seconds, so the frame captured before it is never classified or acted on; the next capture is."""

    def _run(self, frames, answer=True, on_query=None):
        import tempfile
        from unittest.mock import patch
        frames = list(frames)
        captured, seen, replied = [], [], []
        out = os.path.join(tempfile.mkdtemp(), "core-supervisor.worker-1.json")

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": "idle", "signals": {"process": True}}

        def capture(sock, sess):
            pane = frames.pop(0) if len(frames) > 1 else frames[0]
            captured.append(pane)
            return pane

        def query(cmd):
            if on_query:
                on_query(frames)
            return answer

        def switch(memo, ws, sock, sess, runtime, seat, state, kind, prompt, now, enabled=True, **k):
            seen.append((state, kind))
            return None, memo
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", "sutando-worker-1",
                "--out", out, "--once", "--stable", "1", "--no-chat-escalation", "--seat", "worker 1",
                "--quota-card-script", "", "--owes-work-cmd", "pool-owes worker-1"]
        with patch.object(_mod, "capture_styled", capture), \
                patch.object(_mod, "_load_runtime_health", lambda: _RH()), \
                patch.object(_mod, "gateway_alive", lambda *a: True), \
                patch.object(_mod, "_ensure_tmux_on_path", lambda: None), \
                patch.object(_mod, "session_runtime", lambda *a: "claude"), \
                patch.object(_mod, "run_owes_cmd", query), \
                patch.object(_mod, "auto_switch_step", switch), \
                patch.object(_mod, "limit_reply_step", lambda ws, cur, *a, **k: replied.append(cur[:2])), \
                patch.object(_mod, "send_keys", lambda *a: self.fail("no key may be sent")), \
                patch.object(sys, "argv", argv):
            main()
        with open(out) as f:
            return captured, seen, replied, json.load(f)

    def test_a_banner_that_resolves_while_the_query_runs_is_never_acted_on(self):
        # The seat moved on: a turn ran after the refusal and the banner is gone.
        idle = (_REFUSED_UNDER_BANNER.split(_RULE, 1)[0] + "❯ TASK_FILE: task-1.txt\n● Picked it up.\n"
                "✻ Worked for 1m 2s\n" + _RULE + "❯ \n" + _RULE + _SEAT_FOOTER)

        def resolves(frames):
            frames[:] = [idle]
        captured, seen, replied, payload = self._run([_REFUSED_UNDER_BANNER], on_query=resolves)
        self.assertEqual(captured, [_REFUSED_UNDER_BANNER, idle])
        self.assertEqual(seen, [("idle-ready", None)])
        self.assertEqual(replied, [("idle-ready", None)])
        self.assertEqual(payload["state"], "idle-ready")

    def test_control_a_banner_still_standing_is_acted_on_from_the_fresh_frame(self):
        captured, seen, replied, payload = self._run([_REFUSED_UNDER_BANNER])
        self.assertEqual(len(captured), 2)
        self.assertEqual(seen, [("blocked-human", "usage-limit")])
        self.assertEqual((payload["state"], payload["kind"]), ("blocked-human", "usage-limit"))


class TestWorkerSeatOwesWorkThroughItsPool(unittest.TestCase):
    """A worker seat refused a task under a limit owes it: the banner holds as a usage limit,
    so auto-switch and the limit hold run. Nothing owed still reads idle; unknown holds."""

    def _state(self, cmd, pane=_REFUSED_UNDER_BANNER):
        owes = _mod.owes_work("worker-seat", _Path("/nonexistent-ws"), cmd)
        stale, _ = _mod.limit_step(pane, None, "/nonexistent-ws", owes_work=owes)
        st = compose_state(pane, "idle", True, limit_stale=stale, styled_pane=pane)
        return owes, stale, (st[0], st[3])

    def test_a_seat_refused_a_task_is_held_at_the_usage_limit(self):
        self.assertEqual(self._state(_owes_cmd("true")), (True, False, ("blocked-human", "usage-limit")))

    def test_a_seat_that_owes_nothing_still_outruns_the_banner(self):
        self.assertEqual(self._state(_owes_cmd("false"), _BANNER_OVER_WORK), (False, True, ("idle-ready", None)))
        self.assertEqual(self._state(_owes_cmd("true"), _BANNER_OVER_WORK),
                         (True, False, ("blocked-human", "usage-limit")))

    def test_a_refused_turn_at_the_footer_pages_whatever_the_pool_answers(self):
        # The banner goes stale, but the refused turn is its own evidence (pane_gate's refusal grammar).
        self.assertEqual(self._state(_owes_cmd("false")), (False, True, ("blocked-human", "turn-rejected")))

    def test_an_unreadable_answer_holds_like_owed(self):
        for name, cmd in (("unknown", _owes_cmd("unknown")), ("failed run", _owes_cmd("true", 1)),
                          ("garbage", _owes_cmd("maybe")), ("missing", ["/nonexistent/owes-cmd"])):
            with self.subTest(answer=name):
                self.assertEqual(self._state(cmd), (None, False, ("blocked-human", "usage-limit")))

    def test_the_answer_is_reused_within_its_ttl_and_asked_again_after(self):
        from unittest.mock import patch
        calls = []
        with patch.object(_mod, "run_owes_cmd", lambda c: calls.append(c) or True):
            memo = {}
            self.assertIs(_mod.owes_work("s", None, ["x"], memo, now=100.0), True)
            self.assertEqual(memo["asked"], 1)
            self.assertIs(_mod.owes_work("s", None, ["x"], memo, now=100.0 + _mod.OWES_CMD_TTL_S - 1), True)
            self.assertEqual(len(calls), 1)
            _mod.owes_work("s", None, ["x"], memo, now=100.0 + _mod.OWES_CMD_TTL_S)
            self.assertEqual(len(calls), 2)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root reads a mode-000 directory")
    def test_an_unreadable_queue_keeps_the_limit_block_and_an_empty_one_strips_it(self):
        """A count that could not be read is unknown, not zero: the banner holds on the core
        seat exactly as with work owed, and only a readable empty queue lets it go."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ws = _Path(td)
            tasks = ws / "tasks"
            tasks.mkdir()
            tasks.chmod(0)
            try:
                owes = _mod.owes_work("", ws)
                self.assertIsNone(owes)
                stale, baseline = _mod.limit_step(_ALERT_DONE, None, ws, owes_work=owes)
                self.assertFalse(stale)
                st = compose_state(_ALERT_DONE, "idle", True, limit_stale=stale, styled_pane=_ALERT_DONE)
                self.assertEqual((st[0], st[3]), ("blocked-human", "usage-limit"))
                # Unknown holds like owed, no harder: a turn that ran since still outruns it.
                stale, _ = _mod.limit_step(_LIVE_PANE, _mod.limit_step(_LIVE_BEFORE, None, ws, owes_work=owes)[1],
                                           ws, owes_work=owes)
                self.assertTrue(stale)
            finally:
                tasks.chmod(0o700)
            owes = _mod.owes_work("", ws)
            self.assertIs(owes, False)
            stale, _ = _mod.limit_step(_ALERT_DONE, None, ws, owes_work=owes)
            self.assertTrue(stale)
            st = compose_state(_ALERT_DONE, "idle", True, limit_stale=stale, styled_pane=_ALERT_DONE)
            self.assertEqual(st[0], "idle-ready")


# An idle worker seat captured live: two turns that ran, then the CLI's two-row limit banner left
# pinned under an empty composer (non-breaking space after the caret) while the seat kept working.
_LIVE_IDLE_SEAT = (
    "⏺ Clean start. Launching readiness probe.\n\n"
    "⏺ Monitor(Poll watcher readiness probe until confirmed ready)\n"
    "  ⎿  Monitor started · task task-a · timeout 120s\n\n  Ran 1 shell command\n\n"
    "⏺ Watcher re-armed (clean start). Readiness probe launched; waiting on confirmation.\n\n"
    "✻ Crunched for 3m 17s · done 6:46 PM · 1 monitor still running\n\n"
    "⏺ Monitor \"Poll watcher readiness probe until confirmed ready\" stream ended\n\n"
    "⏺ Watcher confirmed ready.\n\n  Ran 1 shell command\n\n"
    "⏺ Logged. Standing by for the next task notification.\n\n"
    "✻ Sautéed for 2m 29s · done 6:48 PM · 1 monitor still running\n"
    + " " * 80 + "✔ Update installed · Restart to update\n"
    + "─" * 70 + " seat-1 ─\n❯\u00a0\n" + "─" * 120 + "\n"
    "  ⚠ Usage limit reached · continuing automatically at 1am · esc to cancel\n"
    "  ⚠ /usage-credits to continue now\n"
    "  ⏵⏵ bypass permissions on · 1 monitor · ← for agents · ↓ to manage\n")


class TestLiveIdleSeatUnderAPinnedBanner(unittest.TestCase):
    """The worker seat watcher's own path on that capture: no page, and its limit card closes."""

    def test_the_seat_watcher_does_not_page_and_its_limit_card_closes(self):
        owes = _mod.owes_work("worker-seat", _Path("/nonexistent-ws"))
        stale, _ = _mod.limit_step(_LIVE_IDLE_SEAT, None, "/nonexistent-ws", owes_work=owes)
        self.assertTrue(stale)
        st = compose_state(_LIVE_IDLE_SEAT, "idle", True, limit_stale=stale, styled_pane=_LIVE_IDLE_SEAT)
        self.assertEqual(st[0], "idle-ready")
        from delivery.pane_gate import limit_standing
        self.assertFalse(limit_standing(_LIVE_IDLE_SEAT, "claude", stale))

    def test_control_with_work_owed_one_frame_cannot_order_the_banner_and_it_holds(self):
        stale, _ = _mod.limit_step(_LIVE_IDLE_SEAT, None, "/nonexistent-ws", owes_work=True)
        self.assertFalse(stale)
        st = compose_state(_LIVE_IDLE_SEAT, "idle", True, limit_stale=stale, styled_pane=_LIVE_IDLE_SEAT)
        self.assertEqual((st[0], st[3]), ("blocked-human", "usage-limit"))


class TestUsageLimitContinuingShortly(unittest.TestCase):
    """Near the reset the CLI's usage-limit footer reads "Usage limit reached · limit resets <t>" over
    "Continuing shortly · Esc to cancel". The captured tail often holds only the second row, which
    read as an unknown prompt: a held seat was carded as "awaiting user: unknown" instead of as its
    usage limit. The panes are synthetic, reduced from a real capture."""

    FULL = "  Usage limit reached · limit resets 3pm\n  Continuing shortly · Esc to cancel\n"
    ROW_ONLY = {
        "status line, empty composer":
            "  Agent: request failed\n  ❯\n  Continuing shortly · Esc to cancel\n",
        "status line, no composer":
            "  Agent: request failed\n  Continuing shortly · Esc to cancel\n",
    }

    def test_the_full_footer_is_the_usage_limit(self):
        self.assertEqual(classify(self.FULL)[0], "usage-limit")
        self.assertEqual(compose_state(self.FULL, "idle", True)[:2],
                         ("blocked-human", "awaiting user: usage-limit"))

    def test_the_continuing_row_alone_is_the_usage_limit_not_an_unknown_prompt(self):
        for name, pane in self.ROW_ONLY.items():
            with self.subTest(name):
                self.assertEqual(classify(pane)[0], "usage-limit")
                self.assertEqual(compose_state(pane, "idle", True)[1], "awaiting user: usage-limit")

    def test_a_lowercase_cancel_hint_reads_the_same(self):
        for name, pane in dict(self.ROW_ONLY, full=self.FULL).items():
            with self.subTest(name):
                pane = pane.replace("Esc to cancel", "esc to cancel")
                self.assertEqual(classify(pane)[0], "usage-limit")
                self.assertEqual(compose_state(pane, "idle", True)[:2],
                                 ("blocked-human", "awaiting user: usage-limit"))

    def test_the_footer_under_a_session_limit_stays_that_screen(self):
        pane = "  You've hit your session limit · resets 3pm\n  Continuing shortly · Esc to cancel\n"
        self.assertEqual(classify(pane)[0], "session-limit")

    def test_the_earlier_phase_of_the_same_footer_reads_the_same(self):
        for row in ("Continuing automatically at 3pm · Esc to cancel",
                    "Continuing automatically shortly · Esc to cancel"):
            with self.subTest(row):
                self.assertEqual(classify(f"  Agent: idle\n  {row}\n")[0], "usage-limit")

    def test_only_the_cancellable_row_is_the_limit(self):
        """A "Continuing shortly" row that asks for Enter is not the footer and keeps its own reading."""
        pane = "  Something new\n  Continuing shortly · Press Enter to retry now\n"
        self.assertNotEqual(classify(pane)[0], "usage-limit")

    def test_a_real_dialog_under_the_footer_is_that_dialog(self):
        self.assertEqual(classify(self.FULL + _LOGIN_MENU)[0], "login")


if __name__ == "__main__":
    unittest.main()
