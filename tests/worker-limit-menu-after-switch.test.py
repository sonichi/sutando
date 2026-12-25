#!/usr/bin/env python3
"""A worker sitting on Claude Code's usage-limit menu when its account moves leaves the menu and goes on.

The pool's Escape for that menu is fenced by tmux on every row the reader found: the menu's rows, its
heading and its key hint. The reader used to find the heading and the hint only when no blank line stood
between them and the rows; the menu as a worker drew it at the incident (a banner above a rule, a heading, the
three rows, the hint; blank lines between the parts) gave it neither, so the Escape was refused again and again
("no heading or key hint is drawn against the menu") while the sweep kept logging "seat restart asked". The
reader now takes the heading and the hint across up to two blank lines. A pane that is not the limit menu gets
no key. A worker still on the menu a minute after its move gets one card.

The last class runs the pool's real Escape against a fake CLI in a private tmux server; the fake records every
byte it receives. Its menu is the one a worker drew (captured text, without names).

Run: python3 tests/worker-limit-menu-after-switch.test.py
"""
from __future__ import annotations

import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "skills" / "worker-pool" / "scripts"))

import core_limit_hold as clh
import pool_account_move as pam

_spec = importlib.util.spec_from_file_location("ciw_menu", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

BANNER = "Background update waiting while this panel is open"
RULE = "▔" * 60
HEADING = "  What do you want to do?"
ROWS = ["  ❯ 1. Stop and wait for limit to reset",
        "    2. Wait here, then continue automatically at Dec 26 at 1am",
        "    3. Add funds to continue with usage credits"]
HINT = "  Enter to confirm · Esc to cancel"


def menu(heading_gap=0, hint_gap=0, rows=ROWS, heading=HEADING, hint=HINT):
    return "\n".join([BANNER, RULE, *([""] * 0), heading, *([""] * heading_gap), *rows, *([""] * hint_gap), hint]) + "\n"


class Reader(unittest.TestCase):
    def test_the_captured_menu_gives_its_heading_and_hint_with_zero_one_or_two_blank_lines_between_the_parts(self):
        for heading_gap in (0, 1, 2):
            for hint_gap in (0, 1, 2):
                with self.subTest(heading_gap=heading_gap, hint_gap=hint_gap):
                    text = menu(heading_gap, hint_gap)
                    self.assertEqual(pam.stopped_at_limit(text), "menu")
                    self.assertEqual(len(pam.menu_rows(text)), 3)
                    self.assertEqual([ln.strip() for ln in pam.menu_context(text)],
                                     ["What do you want to do?", "Enter to confirm · Esc to cancel"])

    def test_the_banner_above_the_panels_rule_is_not_part_of_the_menu(self):
        self.assertNotIn(BANNER, " ".join(pam.menu_context(menu(1, 1))))

    def test_three_blank_lines_are_too_many_for_the_heading_and_the_hint_is_still_found(self):
        got = [ln.strip() for ln in pam.menu_context(menu(3, 0))]
        self.assertEqual(got, ["Enter to confirm · Esc to cancel"])
        self.assertEqual(pam.menu_context(menu(3, 3, hint="")), [], "no heading and no hint: no fence")

    def test_a_screen_that_is_not_a_menu_has_no_context(self):
        self.assertEqual(pam.menu_context("just some output\n\n❯ \n"), [])
        self.assertEqual(pam.menu_context(""), [])

    def test_the_rows_as_close_together_as_before_read_as_before(self):
        fixture = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
        self.assertEqual(pam.menu_context(fixture), ["❯ /rate-limit-options", "What do you want to do?",
                                                     "Enter to confirm · Esc to cancel"])


FAKE_CLI = r'''
import os, sys, tty
log, lines = sys.argv[1], sys.argv[2:]
sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines) + "\r\n"); sys.stdout.flush()
tty.setraw(0)
with open(log, "ab", buffering=0) as out:
    while True:
        got = os.read(0, 64)
        if not got:
            break
        out.write(got)
        if got == b"\x1b":
            sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(["❯ task-9", "  ⎿  You've hit your usage limit · resets 3pm",
                                                          "─" * 60, "❯ ", "─" * 60]) + "\r\n"); sys.stdout.flush()
'''


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmux(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lm", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock = os.path.join(self.dir, "s")
        self.addCleanup(lambda: subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True))
        self.n = 0

    def pane(self, text):
        self.n += 1
        self.log = Path(self.dir) / f"bytes-{self.n}"
        self.log.write_bytes(b"")
        script = Path(self.dir) / "cli.py"
        script.write_text(FAKE_CLI)
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        cmd = " ".join(shlex.quote(a) for a in [sys.executable, str(script), str(self.log), *text.splitlines()])
        for _ in range(20):
            time.sleep(0.2)
            made = subprocess.run(["tmux", "-u", "-f", os.devnull, "-S", self.sock, "new-session", "-d", "-s", "worker",
                                   "-x", "120", "-y", "30", cmd], capture_output=True, timeout=10)
            if made.returncode == 0:
                break
        self.assertEqual(made.returncode, 0, made.stderr)
        first = next(ln for ln in text.splitlines() if ln.strip() and "▔" not in ln).strip()
        end = time.monotonic() + 8
        while first not in self.screen() and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.3)

    def screen(self):
        return subprocess.run(["tmux", "-S", self.sock, "capture-pane", "-p", "-t", "=worker:0"],
                              capture_output=True, text=True, timeout=10).stdout

    def bytes(self):
        time.sleep(0.3)
        return self.log.read_bytes()

    def test_one_escape_closes_the_menu_whatever_blank_lines_stand_between_its_parts(self):
        for heading_gap, hint_gap in ((0, 0), (1, 0), (0, 1), (1, 1), (2, 2)):
            with self.subTest(heading_gap=heading_gap, hint_gap=hint_gap):
                self.pane(menu(heading_gap, hint_gap))
                sent, why = pam.send_menu_escape(self.sock, "worker")
                self.assertEqual((sent, why), ("sent", ""))
                self.assertEqual(self.bytes(), b"\x1b", "exactly one Escape reached the pane")
                end = time.monotonic() + 5
                while "usage limit" not in self.screen() and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertNotIn("What do you want to do?", self.screen())

    def test_the_key_hint_in_lower_case_is_the_menus_own_in_the_spaced_and_the_older_layout(self):
        low = HINT.replace("Enter", "enter").replace("Esc", "esc")
        for name, gap in (("spaced", 1), ("older, no blank lines", 0)):
            with self.subTest(name):
                self.pane(menu(gap, gap, hint=low))
                self.assertEqual(pam.send_menu_escape(self.sock, "worker"), ("sent", ""))
                self.assertEqual(self.bytes(), b"\x1b", "exactly one Escape reached the pane")

    def test_a_lower_case_hint_with_anything_else_on_or_under_it_gets_no_key(self):
        low = HINT.lower()
        for name, text in (("more on the hint line", menu(1, 1, hint=low + " · tab to amend")),
                           ("another panel's hint", menu(1, 1, hint="  enter to select · esc to cancel")),
                           ("a dotless i", menu(1, 1, hint=low.replace("confirm", "conf\u0131rm"))),
                           ("a long s", menu(1, 1, hint=low.replace("esc", "e\u017fc"))),
                           ("an input box below", menu(1, 1, hint=low) + "\n│ >        │\n")):
            with self.subTest(name):
                self.pane(text)
                self.assertEqual(pam.send_menu_escape(self.sock, "worker")[0], "not-sent")
                self.assertEqual(self.bytes(), b"", "no key reached it")

    def test_a_menu_that_is_not_the_limit_menu_gets_no_key(self):
        other = "\n".join([RULE, "  Do you want to proceed?", "", "  ❯ 1. Yes", "    2. No", "", "  Enter to confirm · Esc to cancel"])
        for text in (other, menu(0, 0, rows=["  ❯ 1. Yes", "    2. No"], heading="  Pick one"), "plain output\n❯ \n"):
            self.pane(text)
            sent, why = pam.send_menu_escape(self.sock, "worker")
            self.assertEqual(sent, "not-sent", text)
            self.assertEqual(self.bytes(), b"", "no key reached it")

    def test_the_limit_menus_own_rows_are_enough_when_its_heading_and_hint_are_not_found(self):
        """Its "Stop and wait" and "Add funds" rows name it; Escape on it only cancels, fenced on every row drawn."""
        self.pane(menu(3, 3, heading="", hint=""))
        sent, why = pam.send_menu_escape(self.sock, "worker")
        self.assertEqual((sent, why), ("sent", ""))
        self.assertEqual(self.bytes(), b"\x1b")

    def test_rows_that_are_not_both_of_the_limit_menus_get_no_key_even_with_a_heading_and_hint(self):
        only = menu(0, 0, rows=ROWS[:1] + ["    2. Something else"])
        self.pane(only)
        sent, why = pam.send_menu_escape(self.sock, "worker")
        self.assertEqual(sent, "not-sent")
        self.assertEqual(self.bytes(), b"")


    def test_a_screen_that_only_quotes_the_menu_or_is_another_panel_gets_no_key(self):
        box = ["╭" + "─" * 50 + "╮", "│ >                                              │", "╰" + "─" * 50 + "╯"]
        quoted = [ROWS[0].strip().replace("❯ ", "❯ "), *ROWS[1:]]
        cases = {
            "a reply quoting the three rows, an empty input box below": ["Here is what it showed:", "", *ROWS, "", *box],
            "a finished turn's line, then the quoted rows, the input box below": ["✻ Baked for 12s", "", *ROWS, "", *box],
            "the same rows under another panel's heading": [RULE, "  Buy more usage?", "", *ROWS, "", HINT],
            "a question to the owner offering both rows": [RULE, "  Which would you rather do?", "", *ROWS, "", HINT],
            "the menu quoted with heading and hint, the input box below": [RULE, HEADING, "", *ROWS, "", HINT, "", *box],
            "an unsent draft that quotes the rows": ["Earlier output", "", *box[:2], *ROWS, *box[2:]],
            "tool output quoting the rows, a spinner below, no 'esc to interrupt'": [HEADING, *ROWS, HINT, "", "✳ Moonwalking… (15s · ↓ 1.2k tokens)"],
            "a question about this menu that contains its words": [RULE, "  Worker 3 is stuck. What do you want to do?", "", *ROWS, "", HINT],
            "a question that names the limit, with the select hint": [RULE, "  At the usage limit, which row should the worker choose?", "", *ROWS, "",
                                                                     "  Enter to select · ↑/↓ to navigate · Esc to cancel"],
            "the menu's own heading with another hint": [RULE, HEADING, "", *ROWS, "", "  Enter to select · ↑/↓ to navigate · Esc to cancel"],
            "the same with 'esc to interrupt' in the footer": [HEADING, *ROWS, HINT, "", "✳ Moonwalking… (15s · ↓ 1.2k tokens)", "  esc to interrupt"],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.pane("\n".join(lines) + "\n")
                sent, why = pam.send_menu_escape(self.sock, "worker")
                self.assertEqual(sent, "not-sent", why)
                self.assertEqual(self.bytes(), b"", "no key reached it")

    def test_a_spinner_drawn_after_the_read_stops_the_key_at_the_fence(self):
        """The read passes (as it would a moment earlier); tmux, checking in the key's own command, finds the spinner."""
        self.pane("\n".join([HEADING, *ROWS, HINT, "", "✳ Moonwalking… (15s · ↓ 1.2k tokens)"]) + "\n")
        with mock.patch.object(pam, "_not_this_menu", return_value=""):
            sent, why = pam.send_menu_escape(self.sock, "worker")
        self.assertEqual((sent, why), ("not-sent", "a running turn's line is on the screen"))
        self.assertEqual(self.bytes(), b"")

    def test_every_form_of_a_running_turns_line_above_the_menu_holds_the_key_back(self):
        fence, reader = "a running turn's line is on the screen", "the menu was gone when it was read again"
        for line, whose in (("✢ Transmogrifying… (1m 46s)", fence), ("✽ Fixing the tests… (2h 3m · ↓ 5.9k tokens)", fence),
                            ("✻ Pondering… (2s · esc to interrupt)", reader), ("  2 monitors · esc to interrupt", reader)):
            with self.subTest(line):
                self.pane("\n".join([line, RULE, HEADING, "", *ROWS, "", HINT]) + "\n")
                self.assertEqual(pam.send_menu_escape(self.sock, "worker"), ("not-sent", whose))
                self.assertEqual(self.bytes(), b"", "no key reached it")

    def test_finished_output_with_a_time_above_the_menu_does_not_hold_the_escape_back(self):
        for line in ("test_a passed (12s)", "  ⎿  built the app (3m 4s)", "Ran 40 tests (2h)", "✻ Cooked for 44s · done 1:14 PM"):
            with self.subTest(line):
                self.pane("\n".join([line, RULE, HEADING, "", *ROWS, "", HINT]) + "\n")
                self.assertEqual(pam.send_menu_escape(self.sock, "worker"), ("sent", ""))
                self.assertEqual(self.bytes(), b"\x1b", "exactly one Escape reached the pane")

    def test_the_recorded_stuck_screen_still_gets_its_one_escape(self):
        self.pane(menu(1, 1))
        self.assertEqual(pam.send_menu_escape(self.sock, "worker"), ("sent", ""))
        self.assertEqual(self.bytes(), b"\x1b")


class ReadAgain(unittest.TestCase):
    def test_a_seat_held_at_its_limit_that_the_reader_does_not_recognise_is_read_again(self):
        reads, naps = iter(["", "half a screen", menu()]), []
        with mock.patch.object(pam, "capture", lambda *a: next(reads)), \
                mock.patch.object(clh, "active_hold", lambda *a: {"source": "pane"}):
            self.assertEqual(pam._look(Path("/ws"), "w1", "/s", "sess", None, naps.append), "menu")
        self.assertEqual(naps, [pam.LOOK_GAP_S, pam.LOOK_GAP_S], "two more looks, a gap before each")

    def test_a_seat_not_held_is_read_once_and_a_screen_that_never_comes_gives_up_after_the_looks(self):
        naps = []
        with mock.patch.object(pam, "capture", lambda *a: ""), mock.patch.object(clh, "active_hold", lambda *a: None):
            self.assertEqual(pam._look(Path("/ws"), "w1", "/s", "sess", None, naps.append), "")
        self.assertEqual(naps, [])
        with mock.patch.object(pam, "capture", lambda *a: ""), mock.patch.object(clh, "active_hold", lambda *a: {"x": 1}):
            self.assertEqual(pam._look(Path("/ws"), "w1", "/s", "sess", None, naps.append), "")
        self.assertEqual(len(naps), pam.LOOKS - 1)

    def test_the_escape_is_tried_again_only_when_the_screen_could_not_be_read_whole(self):
        for first, tries in (("tmux could not read the pane", 3), ("choice 2 is not drawn as one screen row", 3),
                             ("the menu was gone when it was read again", 1), ("the key sender withheld it (exit 2)", 1)):
            outcomes = [("not-sent", first), ("not-sent", first), ("sent", "")]
            naps, calls = [], []
            with mock.patch.object(pam, "send_menu_escape", lambda *a: calls.append(1) or outcomes[len(calls) - 1]):
                got = pam.escape_menu("/s", "sess", None, naps.append)
            self.assertEqual((len(calls), got[0] == "sent"), (tries, tries == 3), first)
        always = ("not-sent", "tmux could not read the pane")
        with mock.patch.object(pam, "send_menu_escape", lambda *a: always):
            self.assertEqual(pam.escape_menu("/s", "sess", None, lambda s: None), always)


class StuckCard(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        (self.ws / "state").mkdir(parents=True)
        from hitl.manager import HitlManager, HitlStore, default_store
        self.hitl = HitlManager(HitlStore(default_store(self.ws)))

    def cards(self):
        return [r for r in self.hitl.active() if (r.subject or {}).get("gate") == "limit-menu-after-switch"]

    def test_the_waiting_is_dated_from_the_first_look_whatever_the_moves_key_and_cleared_with_the_menu(self):
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m1", 100.0), 100.0)
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m1", 400.0), 100.0)
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m2", 500.0), 100.0, "the key changing after 30 minutes does not restart it")
        self.assertFalse(clh.seat_carded(self.ws, "sutando-worker-a"))
        clh.mark_seat_carded(self.ws, "sutando-worker-a")
        self.assertTrue(clh.seat_carded(self.ws, "sutando-worker-a"))
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m3", 900.0), 100.0)
        self.assertTrue(clh.seat_carded(self.ws, "sutando-worker-a"), "kept with the wait")
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-b", "m2", 900.0), 900.0, "per seat")
        clh.clear_seat_waiting(self.ws, "sutando-worker-a")
        self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m2", 950.0), 950.0)
        self.assertFalse(clh.seat_carded(self.ws, "sutando-worker-a"), "a new screen may be carded again")
        clh.clear_seat_waiting(self.ws, "sutando-never")  # nothing to clear: no error

    def test_a_wait_or_card_mark_that_cannot_be_kept_never_raises_and_a_mark_needs_a_wait(self):
        clh.mark_seat_carded(self.ws, "sutando-worker-a")  # no wait on record: nothing to mark
        self.assertFalse(clh.seat_carded(self.ws, "sutando-worker-a"))
        with mock.patch.object(clh, "write_status", side_effect=OSError("disk full")):
            self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m1", 100.0), 100.0)
            self.assertEqual(clh.note_seat_waiting(self.ws, "sutando-worker-a", "m1", 400.0), 400.0, "nothing kept: dated afresh")
        clh.note_seat_waiting(self.ws, "sutando-worker-a", "m1", 100.0)
        with mock.patch.object(clh, "write_status", side_effect=OSError("disk full")):
            clh.mark_seat_carded(self.ws, "sutando-worker-a")
        self.assertFalse(clh.seat_carded(self.ws, "sutando-worker-a"))
        with mock.patch.object(clh, "_seat_file", side_effect=ValueError("bad name")):
            clh.clear_seat_waiting(self.ws, "sutando-worker-a")  # never raises
        clh.clear_seat_waiting(self.ws, "sutando-worker-a")

    def test_one_card_per_seat_and_move_says_what_to_do_and_a_second_look_adds_none(self):
        for _ in range(3):
            M.stuck_menu_card(self.hitl, self.ws, "sutando-worker-a", "worker a (1)", "claude", "menu text", "m1", 1_800_000_000.0)
        [card] = self.cards() or [None]
        self.assertIsNotNone(card, "one card")
        self.assertEqual(len(self.cards()), 1)
        self.assertIn("One tap on Continue makes it go on", card.message)
        self.assertNotIn("Esc", card.message)
        self.assertIn("If it is still stuck after that, it is restarted; the restart keeps its conversation and its waiting tasks.",
                      card.message)
        self.assertIn("worker a (1) has stood still since", card.message)
        self.assertEqual([(a.id, a.label) for a in card.actions if a.kind != "open_terminal"], [("retry_now", "Continue")])
        self.assertTrue(card.subject.get("recovery") and card.subject.get("seat"), "the seat's own recovery card")
        M.stuck_menu_card(self.hitl, self.ws, "sutando-worker-a", "worker a (1)", "claude", "menu text", "m2")
        self.assertEqual(len(self.cards()), 2, "another move, another card")

    def test_a_card_that_failed_once_is_tried_again_at_a_bounded_pace_and_marked_only_when_posted(self):
        real, fail = self.hitl.create, [True]

        def flaky(req):
            if fail[0]:
                fail[0] = False
                raise OSError("store busy")
            return real(req)
        self.hitl.create = flaky
        seat = "sutando-worker-a"
        clh.note_seat_waiting(self.ws, seat, "m1", 100.0)
        self.assertTrue(clh.seat_card_due(self.ws, seat, 200.0))
        self.assertFalse(M.stuck_menu_card(self.hitl, self.ws, seat, "worker a (1)", "claude", "menu text", "100"))
        clh.note_seat_card_tried(self.ws, seat, 200.0)
        self.assertFalse(clh.seat_carded(self.ws, seat))
        self.assertFalse(clh.seat_card_due(self.ws, seat, 210.0), "bounded pace: not at once")
        self.assertTrue(clh.seat_card_due(self.ws, seat, 200.0 + clh.SEAT_CARD_RETRY_S))
        self.assertTrue(M.stuck_menu_card(self.hitl, self.ws, seat, "worker a (1)", "claude", "menu text", "100"))
        clh.mark_seat_carded(self.ws, seat)
        self.assertEqual(len(self.cards()), 1)
        self.assertFalse(clh.seat_card_due(self.ws, seat, 9999.0), "made: never again for this screen")

    def test_a_card_waits_for_another_open_card_of_the_worker_and_comes_when_it_closes(self):
        from hitl import tui_gate
        seat = "sutando-worker-a"
        other = tui_gate.requirement_for("blocked-human", "unknown", "some other screen", seat, "awaiting user: x", "other card",
                                         runtime="claude", guard="other-" + seat)
        other.device = {"id": seat, "name": "worker a"}
        self.hitl.create(other)
        clh.note_seat_waiting(self.ws, seat, "m1", 100.0)
        self.assertFalse(M.stuck_menu_card(self.hitl, self.ws, seat, "worker a (1)", "claude", "menu text", "100"))
        self.assertEqual(self.cards(), [], "not posted while the other card is open")
        clh.note_seat_card_tried(self.ws, seat, 200.0)
        self.assertFalse(clh.seat_carded(self.ws, seat), "not marked")
        self.hitl.cancel(other.id)
        self.assertTrue(M.stuck_menu_card(self.hitl, self.ws, seat, "worker a (1)", "claude", "menu text", "100"))
        self.assertEqual(len(self.cards()), 1, "this card comes once the other is closed")

    def test_the_continue_button_is_one_the_executor_accepts_for_that_seat(self):
        import core_recovery_state
        from hitl import recovery
        M.stuck_menu_card(self.hitl, self.ws, "sutando-worker-a", "worker a (1)", "claude", "menu text", "m1", 1.0)
        [card] = self.cards()
        [button] = [a for a in card.actions if a.id == recovery.RETRY_NOW]
        self.assertEqual(button.kind, recovery.kind_of(recovery.RETRY_NOW))
        self.assertIsNotNone(core_recovery_state.parse_action_id(button.id, "claude"), "the runtime carries it out")
        self.assertEqual((card.subject["session"], bool(card.subject["seat"])), ("sutando-worker-a", True))

    def test_a_card_that_cannot_be_posted_never_raises(self):
        M.stuck_menu_card(None, self.ws, "sutando-worker-a", None, "claude", "x", "m1")

    def test_the_step_raises_it_after_the_minute_only_for_a_move_the_seat_is_owed(self):
        calls = []
        with mock.patch.object(clh, "seat_move_due", lambda ws, seat, now: "m1"), \
                mock.patch.object(clh, "hold_while_wedged", lambda *a, **k: object()), \
                mock.patch.object(clh, "restart_seat_on_account_change", lambda *a, **k: False), \
                mock.patch.object(clh, "handle_owner_actions", lambda *a, **k: []), \
                mock.patch.object(M, "stuck_menu_card", lambda *a, **k: calls.append(a[2:]) or True), \
                mock.patch.object(M, "is_usage_limit", lambda kind, prompt: True):
            prompt = menu()
            for at, want in ((1000.0, 0), (1030.0, 0), (1061.0, 1), (1100.0, 1), (4000.0, 1)):
                M.limit_reply_step(self.ws, ("blocked-human", "selection", prompt), ("blocked-human", "selection", prompt),
                                   prompt, "claude", now=at, seat="sutando-worker-a", label="a",
                                   retry_cmd=["x"], account_cmd=["y"], hitl=self.hitl)
                self.assertEqual(len(calls), want, at)
                if at == 1100.0:  # after 30 minutes the switch's key is another one: the same screen, the same card
                    clh.seat_move_due = lambda ws, seat, now: "m2"
        with mock.patch.object(clh, "seat_move_due", lambda ws, seat, now: None):
            before = len(calls)
            M.limit_reply_step(self.ws, ("blocked-human", "selection", menu()), ("blocked-human", "selection", menu()),
                               menu(), "claude", now=2000.0, seat="sutando-worker-a", label="a", retry_cmd=["x"],
                               account_cmd=["y"], hitl=self.hitl)
            self.assertEqual(len(calls), before, "no move owed: no card")


if __name__ == "__main__":
    unittest.main()
