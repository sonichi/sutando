#!/usr/bin/env python3
"""The core stopped at its usage limit is sent one "continue" after its folder is signed in to another account.

Claude Code sessions on one folder pick up a sign-in another session made there by themselves, on
their next request, unless the folder holds a stored sign-in file. A session parked at the limit
sends no request of its own: the change stops its automatic continue, and its next prompt runs on
the new sign-in. The core's own monitor (`core-input-watch.py`, one real tick at a time, only its
tmux key sender faked) types that prompt once through the path it already types the core's other
answers with (`send_keys`), and never restarts the core.

Run: python3 tests/core-account-continue.test.py
"""
from __future__ import annotations

import builtins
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
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402
from _helpers.launch_seat import seat_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import core_limit_hold as clh  # noqa: E402
from delivery import pane_gate  # noqa: E402

_spec = importlib.util.spec_from_file_location("ciw_account_continue", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

SESSION = "sutando-core"
RULE = "─" * 40 + "\n"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
DONE = "● Sent a cross-session message.\n✻ Worked for 27s · done 6:54 PM\n"
BANNER = ("❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
          f"{RULE}❯ \n{RULE}  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n{FOOTER}")
LOGIN_STOPPED = (f"{DONE}  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n"
                 f"{RULE}❯ \n{RULE}{FOOTER}")
IDLE = f"{DONE}{RULE}❯ \n{RULE}{FOOTER}"
WORKING = f"● Reading the task.\n✳ Thinking… (12s · esc to interrupt)\n{RULE}❯ \n{RULE}{FOOTER}"
DRAFT = (f"{DONE}  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n"
         f"{RULE}❯ half a thought\n{RULE}{FOOTER}")
MENU = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
ACCOUNTS = {"A": "uuid-aaaa-1111", "B": "uuid-bbbb-2222", "C": "uuid-cccc-3333"}


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle", "signals": {"process": True}}


class CoreContinue(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.cfg = Path(td.name) / "claude"
        self.cfg.mkdir()
        env = mock.patch.dict(os.environ, seat_env(self.cfg, self.ws))
        env.start()
        self.addCleanup(env.stop)
        self.sign_in("A")
        clh.record_launch_account(self.ws, clh.account_fingerprint(str(self.cfg)))  # the core launched on A
        self.out = str(self.ws / "state" / "core-supervisor.json")
        self.typed, self.calls, self.outcome, self.live, self.restarts = [], [], None, None, []
        real = subprocess.Popen

        def popen(cmd, **kw):
            if "relaunch" in cmd:
                self.restarts.append(cmd)
                return None
            return real(cmd, **kw)
        p = mock.patch("subprocess.Popen", side_effect=popen)
        p.start()
        self.addCleanup(p.stop)

    def sign_in(self, which):
        (self.cfg / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"accountUuid": ACCOUNTS[which], "emailAddress": f"{which}@example.test",
                              "organizationUuid": f"org-{which}"}}))

    def deliver(self, line, session, runtime, socket_path=None, refuse_if_pending=False, require_stopped=False,
                **kw):
        """The guarded sender: its flags recorded; by default its own checks on the live pane (the real
        pane_gate readers), else the outcome a test set."""
        self.calls.append((line, refuse_if_pending, require_stopped))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        code = self.outcome
        if code is None:
            line_now = pane_gate.prompt_line(self.live, pane_gate.CLAUDE) if self.live else None
            if line_now is None or line_now.text:
                code = 5
            elif not (pane_gate.limit_holds(self.live, pane_gate.CLAUDE)
                      or pane_gate.stopped_by_sign_in(self.live, pane_gate.CLAUDE)):
                code = 8
            else:
                code = 0
        if code == 0:
            self.typed.append(line)
        return pane_gate.Outcome(pane_gate.EXIT_STATUS.get(code, "failed"), code, "")

    def tick(self, pane, extra=(), live=None):
        self.live = pane if live is None else live
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", SESSION,
                "--out", self.out, "--once", "--stable", "1", "--no-chat-escalation", "--quota-card-script=", *extra]
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane), \
                mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", lambda *a: False), \
                mock.patch.object(M, "_pg_deliver", side_effect=self.deliver), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def continues(self):
        """Each continue the guarded sender confirmed."""
        return [M.CONTINUE_AFTER_ACCOUNT_CHANGE for line in self.typed if line == "continue"]

    def claim(self):
        return json.loads((self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).read_text())

    def test_a_core_parked_on_the_wait_banner_is_sent_continue_exactly_once(self):
        self.tick(BANNER)
        self.assertEqual(self.continues(), [], "the same account sends nothing")
        self.sign_in("B")
        for _ in range(4):
            self.tick(BANNER)
        self.assertEqual(self.continues(), [("continue", "Enter")])
        self.assertEqual(self.restarts, [], "the core is never restarted for it")

    def test_a_switch_back_to_the_launch_account_sends_one_more(self):
        self.tick(BANNER)  # launched on A, at A's limit
        self.sign_in("B")
        self.tick(BANNER)
        self.tick(BANNER)  # it moved to B and hit B's limit too: nothing more for this switch
        self.sign_in("A")
        self.tick(BANNER)
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 2, "A to B, then B back to A")

    def test_switching_back_and_forth_sends_one_per_switch(self):
        self.tick(BANNER)
        for which in ("B", "A", "B"):
            self.sign_in(which)
            self.tick(BANNER)
            self.tick(BANNER)
        self.assertEqual(len(self.continues()), 3)
        self.assertEqual(self.restarts, [])

    def test_a_switch_while_the_core_works_is_still_counted(self):
        self.tick(IDLE)
        self.sign_in("B")
        self.tick(WORKING)  # seen while it works; it hits the limit later
        self.sign_in("A")
        self.tick(WORKING)
        self.tick(LOGIN_STOPPED)
        self.assertEqual(len(self.continues()), 1)

    def test_a_core_whose_automatic_continue_the_change_stopped_is_sent_continue(self):
        self.sign_in("B")
        self.tick(LOGIN_STOPPED)
        self.tick(LOGIN_STOPPED)
        self.assertEqual(self.continues(), [("continue", "Enter")])

    def test_a_third_account_sends_one_more(self):
        self.sign_in("B")
        self.tick(BANNER)
        self.sign_in("C")
        self.tick(BANNER)
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 2)

    def test_a_refused_send_is_tried_again_and_then_not_again(self):
        self.sign_in("B")
        self.outcome = 5  # a draft appeared under the sender's lock
        self.tick(BANNER)
        self.outcome = None
        self.tick(BANNER)
        self.tick(BANNER)
        self.assertEqual(len(self.calls), 2, "the refused one, then the one that went through")
        self.assertEqual(len(self.continues()), 1)
        self.assertEqual(self.claim()["state"], "sent")
        self.assertEqual(self.calls[0], ("continue", True, True), "through the one guarded sender, both guards on")

    def test_a_dialog_below_the_box_leaves_its_continue_unspent(self):
        self.sign_in("B")
        self.assertEqual(M.account_continue_step(self.ws, BANNER + "  Delete it? (yes/no)\n", "claude", None), (None, None))
        self.assertEqual(M.account_continue_step(self.ws, BANNER, "claude", None)[0], ("continue", "Enter"))

    def test_an_unknown_outcome_stays_claimed_and_is_never_typed_again(self):
        for outcome in (125, 1, 9, 75, 124, 42, -9, subprocess.TimeoutExpired("tmux-send-line.sh", 60)):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.sign_in("B")
                self.outcome = outcome
                self.tick(BANNER)
                self.outcome = None
                self.tick(BANNER)
                self.assertEqual(self.unconfirmed_notes(), [], "not told while the core may still resume")
                with mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0):
                    self.tick(BANNER)
                    self.tick(BANNER)
                self.assertEqual(len(self.calls), 1, "an outcome nobody confirmed is not replayed")
                self.assertEqual(self.claim()["state"], "unknown")
                notes = list((self.ws / "results").glob("proactive-core-account-continue-*.txt"))
                self.assertEqual(len(notes), 1, "the owner is told once")
                self.assertIn("I couldn't confirm that the core received \"continue\" after the account switch",
                              notes[0].read_text())
                self.assertNotIn("auto_answered", json.loads(Path(self.out).read_text()),
                                 "never reported as answered without confirmation")

    def unconfirmed_notes(self):
        return list((self.ws / "results").glob("proactive-core-account-continue-*.txt"))

    def long_after(self):
        """The wait for the core to show a turn is over, from here on."""
        wait = mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0)
        wait.start()
        self.addCleanup(wait.stop)

    def test_an_unconfirmed_continue_the_core_resumed_from_is_never_told(self):
        self.sign_in("B")
        self.outcome = 9
        self.tick(BANNER)
        self.assertEqual(self.claim()["state"], "unknown")
        self.outcome = None
        self.tick(WORKING)
        self.assertEqual(self.claim()["state"], "sent", "a running turn is the confirmation")
        self.long_after()
        self.tick(BANNER)
        self.tick(IDLE)
        self.assertEqual(self.unconfirmed_notes(), [], "a switch that worked says nothing more")
        self.assertEqual(len(self.calls), 1)

    def test_a_second_switch_closes_the_firsts_unconfirmed_continue_without_a_word(self):
        self.sign_in("B")
        self.outcome = 9
        self.tick(BANNER)
        first = self.claim()["key"]
        self.outcome = None
        self.sign_in("C")                       # switched again; the pane asks for no new continue
        self.tick(IDLE)
        self.assertEqual((self.claim()["key"], self.claim()["state"]), (first, "superseded"))
        self.long_after()
        for pane in (IDLE, IDLE, WORKING):
            self.tick(pane)
        self.assertEqual(self.unconfirmed_notes(), [], "the first switch's continue is never reported late")
        self.assertEqual(len(self.calls), 1)

    def test_a_switch_arriving_while_the_notice_is_decided_waits_until_it_is_staged(self):
        import threading
        self.sign_in("B")
        self.outcome = 9
        self.tick(BANNER)
        self.outcome = None
        order, real, seen = [], clh._current_switch, []

        def then_a_switch_arrives(ws, key):
            ok = real(ws, key)
            self.sign_in("C")
            racer = threading.Thread(target=lambda: (clh.observe_session_switch(self.ws, None),
                                                     order.append("switch recorded")))
            racer.start()
            racer.join(0.5)
            seen.append((racer, racer.is_alive()))
            return ok
        with mock.patch.object(clh, "_current_switch", then_a_switch_arrives), \
                mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0), \
                mock.patch.object(clh, "_tell_owner", side_effect=lambda *a: order.append("notice staged")):
            self.assertEqual(clh.confirm_account_continue(self.ws, False), "told")
        racer, waited = seen[0]
        racer.join(10)
        self.assertTrue(waited, "the newer switch could not be recorded while the notice was being decided")
        self.assertEqual(order, ["notice staged", "switch recorded"])
        with mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0):
            self.assertIsNone(clh.confirm_account_continue(self.ws, False), "and it is not told again")

    def test_two_switches_inside_the_wait_give_one_notice_and_only_for_an_unconfirmed_second(self):
        for second, notes in ((9, 1), (0, 0)):
            with self.subTest(second=second):
                self.setUp()
                self.sign_in("B")
                self.outcome = 9
                self.tick(BANNER)
                self.sign_in("C")
                self.outcome = second or None
                self.tick(BANNER)               # the second switch's own continue
                self.outcome = None
                with mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0):
                    self.tick(BANNER)
                    self.tick(BANNER)
                self.assertEqual(len(self.unconfirmed_notes()), notes)
                self.assertEqual(len(self.calls), 2)
                self.assertTrue(self.claim()["key"].endswith(":2"), "the record on file is the second switch's")

    def test_an_unconfirmed_continue_is_told_only_after_the_wait_and_only_while_no_turn_ran(self):
        self.sign_in("B")
        self.outcome = 9
        self.tick(BANNER)
        self.outcome = None
        for pane in (BANNER, IDLE, LOGIN_STOPPED):
            self.tick(pane)
        self.assertEqual(self.unconfirmed_notes(), [])
        self.long_after()
        self.tick(IDLE)
        self.assertEqual(len(self.unconfirmed_notes()), 1)
        self.tick(WORKING)
        self.tick(BANNER)
        self.assertEqual(len(self.unconfirmed_notes()), 1)

    def test_the_unconfirmed_notice_is_sent_once_per_switch_across_ticks_and_a_monitor_restart(self):
        self.long_after()
        self.sign_in("B")
        self.outcome = 1
        self.tick(BANNER)
        key = self.claim()["key"]
        for _ in range(3):
            self.tick(BANNER)
        global M
        first, M = M, importlib.util.module_from_spec(_spec)  # a restarted monitor: a fresh module
        self.addCleanup(lambda: globals().__setitem__("M", first))
        _spec.loader.exec_module(M)
        for _ in range(3):
            self.tick(BANNER)
        clh.settle_account_continue(self.ws, key, "unknown")  # an old monitor settling late
        self.assertEqual((len(self.calls), len(self.unconfirmed_notes())), (1, 1))
        self.sign_in("C")
        self.tick(BANNER)
        self.assertEqual(len(self.unconfirmed_notes()), 2, "a new switch is a new notice")

    def _race(self, call):
        """Run `call` in a slow thread that stops just before writing the claim record, and again
        in this thread meanwhile, as two monitors overlapping across a restart would."""
        import threading
        real, at_write, go = clh.write_status, threading.Event(), threading.Event()

        def write(name, *a, **k):
            if name == clh.ACCOUNT_CONTINUE_FILE and threading.current_thread().name == "slow":
                at_write.set()
                go.wait(1.0)
            return real(name, *a, **k)
        got = []
        with mock.patch.object(clh, "write_status", side_effect=write):
            slow = threading.Thread(target=lambda: got.append(call()), name="slow")
            slow.start()
            at_write.wait(1.0)
            got.append(call())
            go.set()
            slow.join()
        return got

    def test_two_monitors_claiming_at_once_claim_one_switch_once(self):
        self.sign_in("B")
        self.tick(IDLE)  # the switch is seen
        got = self._race(lambda: clh.claim_account_continue(self.ws, stopped_line=True))
        self.assertEqual(len([k for k in got if k]), 1, "one claim per switch, whichever monitor takes it")

    def test_a_delayed_monitor_never_claims_an_older_switch(self):
        """A monitor observes switch 1 (to B) and stalls; meanwhile the folder moves to C and switch 2 is
        recorded: claimed and sent, only observed (no claim yet), or claimed and refused (claim cleared).
        The stalled one, resuming, claims nothing, and switch 2 stays claimable exactly as it was."""
        import threading
        for newer in ("sent", "absent", "cleared"):
            with self.subTest(newer=newer):
                self.setUp()
                real, observed, go = clh.observe_session_switch, threading.Event(), threading.Event()

                def observe(*a, **k):
                    seen = real(*a, **k)
                    if threading.current_thread().name == "slow":
                        observed.set()
                        go.wait(1.0)
                    return seen
                self.sign_in("B")
                got = []
                with mock.patch.object(clh, "observe_session_switch", side_effect=observe):
                    slow = threading.Thread(name="slow", target=lambda: got.append(
                        clh.claim_account_continue(self.ws, stopped_line=True)))
                    slow.start()
                    observed.wait(1.0)
                    self.sign_in("C")
                    if newer == "absent":
                        current = clh.observe_session_switch(self.ws)["key"]
                    else:
                        current = clh.claim_account_continue(self.ws, stopped_line=True)
                        clh.settle_account_continue(self.ws, current, "sent" if newer == "sent" else "refused")
                    go.set()
                    slow.join()
                self.assertEqual(got, [None], "the stale observation claims nothing")
                again = clh.claim_account_continue(self.ws, stopped_line=True)
                self.assertEqual(again, None if newer == "sent" else current)
        self.assertFalse(clh._newer_switch(None, "f:1"))
        self.assertFalse(clh._newer_switch("g:9", "f:1"), "another folder's claim is not newer")
        self.assertFalse(clh._current_switch(self.ws, "not-a-key"))

    def test_a_continue_refused_after_a_later_switch_keeps_track_of_the_one_still_standing(self):
        self.sign_in("B")
        first = clh.claim_account_continue(self.ws, stopped_line=True)
        clh.settle_account_continue(self.ws, first, "unknown")
        self.sign_in("C")
        second = clh.claim_account_continue(self.ws, stopped_line=True)
        self.assertNotIn(second, (None, first))
        self.assertFalse(clh.left_continue(self.ws), "a send under way is not one left there")
        clh.settle_account_continue(self.ws, second, "refused")  # the box held the first one's word
        self.assertTrue(clh.left_continue(self.ws))
        self.assertEqual(clh.claim_account_continue(self.ws, stopped_line=True), second, "the later one may still go")
        clh.settle_account_continue(self.ws, second, "sent")
        self.assertFalse(clh.left_continue(self.ws))

    def test_a_continue_the_sender_took_out_again_is_not_looked_for_later(self):
        self.sign_in("B")
        key = clh.claim_account_continue(self.ws, stopped_line=True)
        clh.settle_account_continue(self.ws, key, "removed")
        kept = json.loads((self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).read_text())
        self.assertEqual((kept["state"], kept["removed"]), ("unknown", True))
        self.assertFalse(clh.left_continue(self.ws), "one standing there now is a person's")

    def test_a_continue_nobody_saw_taken_is_sent_once_more_while_the_core_stands_there(self):
        for outcome, removed in ((125, False), (10, True), (subprocess.TimeoutExpired("send", 60), False)):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.tick(BANNER)
                self.sign_in("B")
                self.outcome = outcome
                self.tick(BANNER)
                self.assertEqual((self.claim()["state"], bool(self.claim().get("removed"))), ("unknown", removed))
                self.outcome = None
                self.tick(BANNER)
                self.assertEqual((len(self.calls), self.typed), (1, []), "it gets a moment to answer")
                (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text(json.dumps(
                    {**self.claim(), "unknown_at": time.time() - clh.CONTINUE_AGAIN_S}))
                self.tick(BANNER.replace("❯ \n", "❯ my own words\n"))
                self.assertEqual(self.typed, [], "not beside anything in the box")
                self.assertNotIn("again", self.claim())
                self.tick(BANNER)
                self.assertEqual((self.typed, self.claim()["state"], self.claim()["again"]), (["continue"], "sent", True))
                (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text(json.dumps({**self.claim(), "state": "unknown", "at": 1.0}))
                for pane in (BANNER, LOGIN_STOPPED):
                    self.tick(pane)
                self.assertEqual(self.typed, ["continue"], "never a third")

    def test_a_running_turn_does_not_vouch_for_a_word_that_still_stands_in_the_box(self):
        self.tick(BANNER)
        self.sign_in("B")
        self.outcome = 125
        self.tick(BANNER)
        self.tick(WORKING.replace("❯ \n", "❯ continue\n"))
        self.assertEqual(self.claim()["state"], "unknown", "so its monitor still knows it for ours and takes it out")
        self.tick(WORKING)
        self.assertEqual(self.claim()["state"], "sent")

    def test_two_monitors_settling_an_unknown_send_at_once_tell_the_owner_once(self):
        self.sign_in("B")
        key = clh.claim_account_continue(self.ws, stopped_line=True)
        told = []
        clh.settle_account_continue(self.ws, key, "unknown")
        with mock.patch.object(clh, "_tell_owner", side_effect=lambda *a: told.append(a)), \
                mock.patch.object(clh, "CONTINUE_CONFIRM_S", 0.0):
            self._race(lambda: clh.confirm_account_continue(self.ws, False))
        self.assertEqual(len(told), 1, "one notice per switch")

    def test_a_sender_that_could_not_run_is_tried_again(self):
        self.sign_in("B")
        self.outcome = OSError("no bash")
        self.tick(BANNER)
        self.outcome = None
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 1)

    def test_a_confirmed_send_is_reported_answered(self):
        self.sign_in("B")
        self.tick(BANNER)
        self.assertEqual(list((self.ws / "results").glob("proactive-core-account-continue-*.txt")), [])
        self.assertEqual(json.loads(Path(self.out).read_text())["auto_answered"]["kind"], "account-continue")

    def test_nothing_is_typed_unless_the_core_is_stopped_at_its_limit_with_an_empty_composer(self):
        self.sign_in("B")
        for pane in (IDLE, WORKING, MENU, DRAFT, ""):
            self.tick(pane)
        self.assertEqual(self.continues(), [])
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 1, "the claim was not spent on those panes")

    def test_a_stored_signin_file_sends_nothing_and_restarts_nothing(self):
        (self.cfg / ".credentials.json").write_text("{}")
        self.sign_in("B")
        self.tick(BANNER)
        self.assertEqual((self.continues(), self.restarts), ([], []))

    def test_a_passive_monitor_and_a_worker_seat_never_take_it(self):
        self.sign_in("B")
        self.tick(BANNER, extra=("--no-auto-answer",))
        self.assertEqual(self.continues(), [])
        self.assertEqual(M.account_continue_step(self.ws, BANNER, "claude", "sutando-w-1"), (None, None))
        self.assertEqual(M.account_continue_step(self.ws, BANNER, "codex", None), (None, None))

    def test_an_account_that_cannot_be_read_sends_nothing(self):
        (self.cfg / ".claude.json").write_text("{ not json")
        self.tick(BANNER)
        self.assertEqual(self.continues(), [])

    def test_the_stored_signin_check_never_opens_the_file(self):
        f = self.cfg / ".credentials.json"
        f.write_text("{}")
        f.chmod(0)
        self.addCleanup(f.chmod, 0o600)
        real_open, real_os_open = builtins.open, os.open

        def refuse(path, *a, **k):
            if str(path).endswith(".credentials.json"):
                raise AssertionError("the stored sign-in file was opened")
            return real_open(path, *a, **k)

        def refuse_os(path, *a, **k):
            if str(path).endswith(".credentials.json"):
                raise AssertionError("the stored sign-in file was opened")
            return real_os_open(path, *a, **k)
        with mock.patch("builtins.open", refuse), mock.patch("io.open", refuse), mock.patch("os.open", refuse_os):
            self.assertTrue(clh.stored_signin(self.cfg))

    def test_claims_that_cannot_be_written_or_read(self):
        self.sign_in("B")
        with mock.patch.object(clh, "write_status", side_effect=OSError):
            self.tick(BANNER)
        self.assertEqual(self.continues(), [], "nothing is typed without a kept claim")
        (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text("{ torn")
        self.outcome = 5
        real, reads = clh.status_read_path, []

        def second_read_fails(name, ws):
            if name == clh.ACCOUNT_CONTINUE_FILE:
                reads.append(name)
                if len(reads) > 1:
                    raise OSError("gone")
            return real(name, ws)
        with mock.patch.object(clh, "status_read_path", side_effect=second_read_fails):
            self.tick(BANNER)
        self.assertEqual(len(self.calls), 1, "a torn record reads as none, and a failed give-back is quiet")

    def test_the_switch_record_and_the_claim_read_failures(self):
        with mock.patch.object(clh, "launch_folder", side_effect=RuntimeError):
            self.assertIsNone(clh.observe_session_switch(self.ws))
        self.sign_in("B")
        (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text("{ torn")
        self.assertTrue(clh.claim_account_continue(self.ws, stopped_line=True), "a torn record reads as none")
        self.assertIsNone(clh.claim_account_continue(self.ws, stopped_line=True), "once per switch")
        self.assertFalse(clh.switch_due(None))
        self.sign_in("C")
        real = clh.write_status

        def claim_fails(name, *a, **k):
            if name == clh.ACCOUNT_CONTINUE_FILE:
                raise OSError("disk full")
            return real(name, *a, **k)
        with mock.patch.object(clh, "write_status", side_effect=claim_fails):
            self.assertIsNone(clh.claim_account_continue(self.ws, stopped_line=True), "an unkept claim types nothing")

    def test_a_pane_that_moved_since_the_capture_is_not_typed_into(self):
        self.sign_in("B")
        self.tick(BANNER, live=DRAFT)  # the owner started typing after the monitor's capture
        self.assertEqual(self.typed, [], "the sender re-reads the pane under its lock: a draft is never typed over")
        self.tick(BANNER, live=IDLE)  # it left the limit by itself
        self.assertEqual(self.typed, [])
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 1, "each refusal gave the claim back")

    def test_the_send_verdicts(self):
        self.assertEqual(pane_gate.send_verdict(0), "sent")
        for code in (2, 3, 4, 5, 6, 7, 8):
            self.assertEqual(pane_gate.send_verdict(code), "refused", "refused before anything was typed")
        for code in (1, 9, 75, 124, 125, 42, 137, -9, None):
            self.assertEqual(pane_gate.send_verdict(code), "unknown", f"exit {code} may have typed")
        for code, said in ((5, "refused"), (7, "refused"), (9, "unknown"), (10, "unknown")):
            self.assertEqual(pane_gate.send_verdict(code, "codex"), said, "5 and 7 are before the typing for Codex too")
        self.assertEqual(pane_gate.EXIT_STATUS[9], "typed-not-sent")

    def test_the_post_write_reading(self):
        typed = BANNER.replace(f"{RULE}❯ \n", f"{RULE}❯ continue\n", 1)
        stopped_typed = LOGIN_STOPPED.replace("❯ \n", "❯ continue\n", 1)
        self.assertTrue(pane_gate.staged_stop_holds(typed, pane_gate.CLAUDE, "continue"))
        self.assertTrue(pane_gate.staged_stop_holds(stopped_typed, pane_gate.CLAUDE, "continue"))
        self.assertFalse(pane_gate.staged_stop_holds(stopped_typed, pane_gate.CLAUDE, "continue", or_sign_in_stop=False))
        wrapped = BANNER.replace(f"{RULE}❯ \n", f"{RULE}❯ please continue now\nthen stop\n", 1)
        self.assertTrue(pane_gate.staged_stop_holds(wrapped, pane_gate.CLAUDE, "please continue nowthen stop",
                                                    width=len("❯ please continue now")),
                        "a line wider than the pane is read whole, and its wrapped rows go with it")
        for pane in (BANNER, LOGIN_STOPPED.replace("❯ \n", "❯ continue more\n", 1),
                     IDLE.replace("❯ \n", "❯ continue\n", 1), "", None):
            self.assertFalse(pane_gate.staged_stop_holds(pane, pane_gate.CLAUDE, "continue"))

    def test_a_reader_that_saw_the_old_account_never_records_a_switch_back(self):
        import threading
        current = {"account": "acct-A"}
        first_read, second_done = threading.Event(), threading.Event()

        def fingerprint(folder):
            seen = current["account"]
            if threading.current_thread().name == "slow":
                first_read.set()  # it has read A; the switch lands now
                second_done.wait(1.0)
            return seen
        gens = []
        with mock.patch.object(clh, "account_fingerprint", side_effect=fingerprint):
            clh.observe_switch(self.ws, self.cfg)  # A seen, no switch
            slow = threading.Thread(target=lambda: gens.append(clh.observe_switch(self.ws, self.cfg)), name="slow")
            slow.start()
            first_read.wait(1.0)
            current["account"] = "acct-B"
            gens.append(clh.observe_switch(self.ws, self.cfg))
            second_done.set()
            slow.join()
            gens.append(clh.observe_switch(self.ws, self.cfg))  # the next tick
        self.assertEqual(max(g["gen"] for g in gens), 1, "one real switch is one switch")
        self.assertEqual(gens[-1]["account"], "acct-B")

    def test_a_settle_that_cannot_read_its_record_is_quiet(self):
        self.assertIsNone(clh.observe_switch(self.ws, None))
        (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text("{ torn")
        clh.settle_account_continue(self.ws, "k:1", "sent")
        self.assertEqual((self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).read_text(), "{ torn")

    def test_the_senders_stopped_check_on_the_command_line(self):
        import io
        typed = LOGIN_STOPPED.replace("❯ \n", "❯ continue\n", 1)
        for pane, flags, want in ((LOGIN_STOPPED, ["--or-sign-in-stop"], 0), (LOGIN_STOPPED, [], pane_gate.EXIT_UNSAFE),
                                  (BANNER, [], 0), (MENU, ["--or-sign-in-stop"], pane_gate.EXIT_UNSAFE),
                                  (typed, ["--or-sign-in-stop", "--staged", "continue"], 0),
                                  (typed, ["--or-sign-in-stop", "--staged", "go"], pane_gate.EXIT_UNSAFE)):
            with mock.patch.object(sys, "stdin", io.StringIO(pane)), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pane_gate.main(["limit-holds", "--runtime", "claude", *flags]), want)

    def test_the_prompt_row_a_cleanup_checks_the_cursor_against(self):
        import io
        self.assertEqual(pane_gate.prompt_row(LOGIN_STOPPED, pane_gate.CLAUDE), 4)
        self.assertEqual(pane_gate.prompt_row(f"❯ old\n{LOGIN_STOPPED}", pane_gate.CLAUDE), 5, "the last prompt row")
        for pane in ("no prompt here\n", "", None):
            self.assertIsNone(pane_gate.prompt_row(pane, pane_gate.CLAUDE))
        for pane, want, out in ((LOGIN_STOPPED, 0, "4\n"), ("no prompt\n", pane_gate.EXIT_UNSAFE, "")):
            stdout = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(pane)), mock.patch.object(sys, "stdout", stdout), \
                    mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(pane_gate.main(["prompt-row", "--runtime", "claude"]), want)
            self.assertEqual(stdout.getvalue(), out)

    def test_the_stopped_continue_reading(self):
        self.assertTrue(pane_gate.stopped_by_sign_in(LOGIN_STOPPED))
        for pane in (IDLE, WORKING, DRAFT, BANNER, "", None):
            self.assertFalse(pane_gate.stopped_by_sign_in(pane))


if __name__ == "__main__":
    unittest.main()
