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
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ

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

_spec = importlib.util.spec_from_file_location("ciw_session_account", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

EMAIL = "user@example.com"
OTHER = "someone@example.org"
ACCT = {"accountUuid": "uuid-1111", "organizationUuid": "org-1111", "emailAddress": EMAIL,
        "organizationName": "Example"}
RULE = "─" * 60


def account_screen(email=EMAIL, caret=0, edge="", width=0, row_email=None):
    rows = ["Exit Claude Code", "Change login", f"Copy to {row_email or email} and continue"]
    body = ["This session belongs to another account", "", "Started as    another account",
            f"Logged in as  {email}", ""]
    body += [("❯ " if i == caret else "  ") + r for i, r in enumerate(rows)]
    body += ["", "Enter to confirm · Esc to exit"]
    pad = (lambda s: s.ljust(width)) if width else (lambda s: s)
    return "\n".join([RULE] + [f"{edge}  {pad(ln)}{(' ' + edge) if edge else ''}" for ln in body])


def copy_screen(email=EMAIL, caret=1):
    rows = ["Continue", "Go Back"]
    body = [f"Copy this session to {email}?", "",
            "Continuing this conversation in a new account shares its history, including the files that Claude "
            "read, with that", "account.", ""]
    body += [("❯ " if i == caret else "  ") + r for i, r in enumerate(rows)]
    body += ["", "Enter to confirm · Esc to cancel"]
    return "\n".join([RULE] + ["  " + ln for ln in body])


IDLE = f"✻ Worked for 3s\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


class Recogniser(unittest.TestCase):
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
        self.assertEqual(sag.moves(sag.parse(account_screen(row_email=OTHER))), [])
        self.assertIsNone(sag.parse(IDLE))
        self.assertFalse(sag.shown(IDLE))
        self.assertIsNone(sag.parse(None))

    def test_it_is_its_own_gate_kind_apart_from_the_limit_menu_and_other_gates(self):
        for text in (account_screen(), copy_screen()):
            self.assertEqual(pane_gate.classify_pane(text + "\n", pane_gate.CLAUDE),
                             pane_gate.Verdict("busy", sag.KIND))
            self.assertEqual(M.classify(text)[0], sag.KIND)
            self.assertFalse(pane_gate.is_usage_limit(sag.KIND, text))
        self.assertIsNone(M.auto_answer(sag.KIND), "never answered by the blind allowlist")
        self.assertEqual(M.compose_state(account_screen(), "idle", True)[0], "blocked-human")

    def test_the_fence_names_the_pane_and_the_selected_row_only(self):
        f = sag.fence(4321, "  ❯ Copy to user@example.com and continue │")
        self.assertTrue(f.startswith("#{&&:#{==:#{pane_pid},4321},#{!=:#{C/r:^"))
        self.assertIn("[^ ]+ Copy to user.example.com and continue [^ ]+ *$}", f)
        self.assertNotIn(",", f.split("C/r:")[1].split("}")[0], "no format syntax from the row")


class FakePane:
    """A pane drawing the screens; keys change what it shows. Enter only presses while its fence row is drawn."""

    def __init__(self, stage=sag.ACCOUNT, caret=0, email=EMAIL, stuck=False, inert_enter=False):
        self.stage, self.caret, self.email = stage, caret, email
        self.stuck, self.inert_enter, self.keys, self.exited = stuck, inert_enter, [], False

    def text(self):
        if self.exited:
            return "$ "
        if self.stage == sag.ACCOUNT:
            return account_screen(self.email, self.caret)
        if self.stage == sag.COPY:
            return copy_screen(self.email, self.caret)
        return IDLE

    def move(self, key):
        self.keys.append(key)
        if key == "Escape":
            self.exited = self.stage == sag.ACCOUNT
            return True
        if not self.stuck:
            self.caret = max(0, min(self.caret + (1 if key == "Down" else -1), 2 if self.stage == sag.ACCOUNT else 1))
        return True

    def enter(self, row):
        if row not in self.text().splitlines():
            return "not-sent"
        self.keys.append("Enter")
        if self.inert_enter:
            return "sent"
        if self.stage == sag.ACCOUNT:
            if self.caret == 0:
                self.exited = True
            elif self.caret == 2:
                self.stage, self.caret = sag.COPY, 1
        elif self.stage == sag.COPY:
            self.stage = None if self.caret == 0 else sag.ACCOUNT
            self.caret = 0
        return "sent"

    def answer(self, email=EMAIL, **kw):
        return sag.answer(self.text, self.move, self.enter, email, sleep=lambda s: None, **kw)


def _boom():
    raise OSError("capture failed")


BROKEN_COPY = copy_screen().replace("Go Back", "Go Back\n  (something new)")
FAILED_READS = {"none": lambda: None, "empty": lambda: "  \n", "raises": _boom, "unparseable": lambda: BROKEN_COPY}


class FlakyPane(FakePane):
    """A FakePane whose capture fails once, right after its `after`-th Enter."""

    def __init__(self, after, how, **kw):
        super().__init__(**kw)
        self.after, self.how, self.enters, self.failed = after, how, 0, False

    def enter(self, row):
        got = super().enter(row)
        self.enters += got == "sent"
        return got

    def read(self):
        if self.enters == self.after and not self.failed:
            self.failed = True
            return FAILED_READS[self.how]()
        return self.text()


class Engine(unittest.TestCase):
    def test_both_screens_are_answered_by_row_text_and_never_with_escape(self):
        for caret in (0, 1, 2):
            pane = FakePane(caret=caret)
            self.assertEqual(pane.answer(), sag.ANSWERED)
            self.assertEqual(pane.keys, ["Down"] * (2 - caret) + ["Enter", "Up", "Enter"])
            self.assertFalse(pane.exited)
            self.assertNotIn("Escape", pane.keys)

    def test_the_second_screen_alone_is_answered(self):
        pane = FakePane(stage=sag.COPY, caret=1)
        self.assertEqual((pane.answer(), pane.keys), (sag.ANSWERED, ["Up", "Enter"]))

    def test_an_address_matched_without_case(self):
        self.assertEqual(FakePane().answer("USER@example.com"), sag.ANSWERED)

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
        with mock.patch.object(sag, "moves", lambda d: ["Escape"]):
            self.assertEqual(pane.answer(), sag.UNVERIFIED)
        self.assertEqual(pane.keys, [])

    def test_a_move_the_sender_refused_stops_it(self):
        pane = FakePane()
        self.assertEqual(sag.answer(pane.text, lambda k: False, pane.enter, EMAIL, sleep=lambda s: None),
                         sag.UNVERIFIED)
        self.assertEqual(pane.keys, [])

    def test_an_enter_whose_fence_failed_or_is_unknown(self):
        pane = FakePane(caret=2)
        self.assertEqual(sag.answer(pane.text, pane.move, lambda row: "not-sent", EMAIL, sleep=lambda s: None),
                         sag.UNVERIFIED)
        self.assertEqual(sag.answer(pane.text, pane.move, lambda row: "unknown", EMAIL, sleep=lambda s: None),
                         sag.UNCONFIRMED)

    def test_a_screen_that_does_not_move_on_after_enter_is_unconfirmed(self):
        clock = iter(range(100))
        pane = FakePane(caret=2, inert_enter=True)
        self.assertEqual(pane.answer(clock=lambda: next(clock), wait_s=3), sag.UNCONFIRMED)
        self.assertEqual(pane.keys, ["Enter"])

    def test_a_back_step_after_the_last_enter_is_unconfirmed(self):
        pane = FakePane(stage=sag.COPY, caret=1)
        real = pane.enter

        def back(row):
            got = real(row)
            pane.stage, pane.caret = sag.ACCOUNT, 1
            return got
        self.assertEqual(sag.answer(pane.text, pane.move, back, EMAIL, sleep=lambda s: None), sag.UNCONFIRMED)

    def test_a_screen_with_no_single_selection_gets_no_key(self):
        two = account_screen().replace("  Change login", "❯ Change login")
        keys = []
        self.assertEqual(sag.answer(lambda: two, keys.append, keys.append, EMAIL), sag.UNVERIFIED)
        self.assertEqual(keys, [])

    def test_a_capture_that_cannot_be_read_after_either_enter_is_never_success(self):
        for after, keys in ((1, ["Down", "Down", "Enter"]), (2, ["Down", "Down", "Enter", "Up", "Enter"])):
            for how in FAILED_READS:
                pane = FlakyPane(after, how)
                got = sag.answer(pane.read, pane.move, pane.enter, EMAIL, sleep=lambda s: None)
                self.assertEqual((got, pane.keys), (sag.UNCONFIRMED, keys), (after, how))

    def test_a_capture_lost_after_the_moves_gets_no_enter(self):
        pane = FakePane()
        reads = iter([pane.text()])
        got = sag.answer(lambda: next(reads, None), pane.move, pane.enter, EMAIL, sleep=lambda s: None)
        self.assertEqual((got, pane.keys), (sag.UNCONFIRMED, ["Down", "Down"]))

    def test_a_first_screen_that_vanishes_without_the_second_is_not_success(self):
        pane = FakePane(caret=2)
        real = pane.enter
        pane.enter = lambda row: (real(row), setattr(pane, "stage", None))[0]
        self.assertEqual((pane.answer(), pane.keys), (sag.UNCONFIRMED, ["Enter"]))

    def test_an_unreadable_first_look_sends_nothing(self):
        for how, read in FAILED_READS.items():
            keys = []
            self.assertEqual(sag.answer(read, keys.append, keys.append, EMAIL), sag.UNCONFIRMED, how)
            self.assertEqual(keys, [])

    def test_nothing_on_screen(self):
        self.assertEqual(sag.answer(lambda: IDLE, None, None, EMAIL), sag.NOT_SHOWN)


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
        self.assertEqual(data, {"v": 1, "folders": {signin_moves.folder_key(self.folder):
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
        for pane in (account_screen(), copy_screen()):
            got = ra._execute(recovery.ESCAPE_PROMPT, None, None, self.target(pane), mock.Mock(), time.time(), [])
            self.assertEqual(got[:2], ("refused", ra.ACCOUNT_SCREEN))
        self.assertEqual(self.sent, [])
        got = ra._execute(recovery.ESCAPE_PROMPT, None, None, self.target(IDLE), mock.Mock(), time.time(), [])
        self.assertEqual((got[0], self.sent), ("done", ["Escape"]))

    def test_a_pane_that_cannot_be_read_gets_no_escape(self):
        for how, read in FAILED_READS.items():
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
                                          limit=False), [recovery.CONTINUE_ACCOUNT])
        self.assertEqual(ra.card_controls(self.ws, "codex", seat=True, kind=sag.KIND, prompt="", limit=False), [])
        sup = {"state": "blocked-human", "kind": sag.KIND, "prompt": account_screen()}
        rec = crs.derive(sup, None, None, None, None, now=1000.0, runtime="claude")
        self.assertEqual(rec["state"], "blocked_prompt")
        self.assertNotIn("escape_prompt", rec["actions"])
        other = crs.derive({**sup, "kind": "unknown"}, None, None, None, None, now=1000.0, runtime="claude")
        self.assertIn("escape_prompt", other["actions"])
        self.assertEqual(crs.parse_action_id(recovery.CONTINUE_ACCOUNT, "claude"), (recovery.CONTINUE_ACCOUNT, None))
        self.assertIsNone(crs.parse_action_id(recovery.CONTINUE_ACCOUNT, "codex"))
        self.assertEqual(recovery.label(recovery.CONTINUE_ACCOUNT), "Continue on this account")

    def test_the_cards_button_runs_the_same_verified_answer(self):
        asked = []
        req = mock.Mock(subject={"account_email": EMAIL, "account_ref": "r"})
        for got, outcome in ((sag.ANSWERED, "done"), (sag.MISMATCH, "refused"), (sag.UNVERIFIED, "failed")):
            t = self.target(account_screen(), answer=lambda e, g=got: asked.append(e) or g)
            self.assertEqual(ra._execute(recovery.CONTINUE_ACCOUNT, None, req, t, mock.Mock(), 1.0, [])[0], outcome)
        self.assertEqual(asked, [EMAIL] * 3)
        no_email = ra._execute(recovery.CONTINUE_ACCOUNT, None, mock.Mock(subject={}), self.target(""), mock.Mock(), 1.0, [])
        self.assertEqual(no_email[0], "refused")
        log = (self.ws / "logs" / "account-move.log").read_text()
        self.assertIn('"by": "owner"', log)


class MonitorHook(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.lookups, self.answers = [], []
        self.info = {"status": "expected", "email": EMAIL, "label": f"{EMAIL} · Example", "ref": "f:k:1"}
        self.outcome = sag.ANSWERED

    def lookup(self, script, ws, seat):
        self.lookups.append(seat)
        return dict(self.info)

    def answer(self, socket, session, email):
        self.answers.append((session, email))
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

    def test_a_screen_tried_once_is_not_tried_again_when_only_its_drawing_changed(self):
        self.outcome = sag.UNVERIFIED
        _, memo, _ = self.step()
        acted, memo2, card = self.step(memo, prompt=account_screen(caret=2))
        self.assertEqual((acted, len(self.answers), card["why"]), (False, 1, sag.UNVERIFIED))
        self.assertEqual(memo2["prompt"], account_screen(caret=2))

    def test_an_unreadable_capture_mid_answer_is_unconfirmed_and_the_next_readable_tick_finishes(self):
        (self.ws / "results").mkdir(exist_ok=True)
        for after in (1, 2):
            for how in FAILED_READS:
                ws = self.ws / f"{after}-{how}"
                (ws / "results").mkdir(parents=True)
                pane = FlakyPane(after, how)
                drive = lambda s, sess, e, p=pane: sag.answer(p.read, p.move, p.enter, e, sleep=lambda x: None)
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
                if after == 1:  # the second screen is up: the next readable tick answers it
                    acted, memo, card = step(memo, pane.text())
                    self.assertEqual((acted, card["why"]), (True, sag.ANSWERED), how)
                    self.assertEqual(pane.keys, sent + ["Up", "Enter"])
                    self.assertEqual(len(list((ws / "results").glob("proactive-*"))), 1)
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

    def test_the_enter_goes_through_the_shared_fenced_sender(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return mock.Mock(returncode=self.rc)
        with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"), \
                mock.patch.object(M, "_hold_pane", lambda s, t: ("%7", 4321)), \
                mock.patch.object(M.subprocess, "run", side_effect=run):
            for self.rc, want in ((0, "sent"), (1, "not-sent"), (125, "unknown")):
                self.assertEqual(M.send_fenced_enter("/tmp/none.sock", "sutando-core", "  ❯ Continue"), want)
        import tmux_pane_keys
        self.assertEqual(calls[0], tmux_pane_keys.fence_keys_argv("/tmp/none.sock", "%7",
                                                                  sag.fence(4321, "  ❯ Continue"), "Enter"))
        with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: None):
            self.assertEqual(M.send_fenced_enter("/tmp/none.sock", "sutando-core", "row"), "not-sent")
        with mock.patch.object(M, "_held", lambda what: True):
            self.assertEqual(M.send_fenced_enter("/tmp/none.sock", "sutando-core", "row"), "not-sent")
        for exc, want in ((subprocess.TimeoutExpired("x", 1), "unknown"), (OSError("no"), "not-sent")):
            with mock.patch.object(M.cli_wedge, "core_target", lambda s, sess: "t"), \
                    mock.patch.object(M, "_hold_pane", lambda s, t: ("%7", 4321)), \
                    mock.patch.object(M.subprocess, "run", side_effect=exc):
                self.assertEqual(M.send_fenced_enter("/tmp/none.sock", "sutando-core", "row"), want)
        self.assertTrue(M._card_open(None, "sutando-core"), "an unreadable store never hides a card")

    def test_answer_account_drives_the_pane_through_its_senders(self):
        pane = FakePane()
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane.text()), \
                mock.patch.object(M, "send_keys", lambda s, sess, k: pane.move(k)), \
                mock.patch.object(M, "send_fenced_enter", lambda s, sess, row: pane.enter(row)), \
                mock.patch.object(sag.time, "sleep", lambda s: None):
            self.assertEqual(M.answer_account("/tmp/none.sock", "sutando-core", EMAIL), sag.ANSWERED)
        self.assertEqual(pane.keys, ["Down", "Down", "Enter", "Up", "Enter"])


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
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(folder)})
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
        self.info = {"status": "expected", "email": EMAIL, "label": "L", "ref": "f:k:1"}
        self.tick(account_screen())
        self.assertEqual((self.answers, self.cards()), ([EMAIL], []))
        payload = json.loads(Path(self.out).read_text())
        self.assertEqual((payload["kind"], payload["auto_answered"]["key"]), (sag.KIND, "continue-account"))
        self.assertNotIn("Escape", self.keys)

    def test_a_refusal_raises_one_card_per_seat_per_switch_with_the_one_button(self):
        self.tick(account_screen())
        self.tick(account_screen())
        cards = self.cards()
        self.assertEqual(len(cards), 1, "no repeat card on the next tick")
        card = cards[0]
        self.assertEqual([a.id for a in card.actions], [recovery.CONTINUE_ACCOUNT, "open_terminal"])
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
