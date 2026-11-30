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
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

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
TYPED = f"{DONE}{RULE}❯ continue\n{RULE}{FOOTER}"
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
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)
        self.sign_in("A")
        clh.record_launch_account(self.ws, clh.account_fingerprint(str(self.cfg)))  # the core launched on A
        self.out = str(self.ws / "state" / "core-supervisor.json")
        self.typed, self.send_ok, self.enter_ok, self.restarts = [], True, True, []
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

    def send(self, socket, session, key):
        self.typed.append(key)
        return self.enter_ok if key == "Enter" else self.send_ok

    def tick(self, pane, extra=()):
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", SESSION,
                "--out", self.out, "--once", "--stable", "1", "--no-chat-escalation", "--quota-card-script=", *extra]
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane), \
                mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", side_effect=self.send), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def tick_raw(self):
        """One tick with the capture the caller patched."""
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", SESSION,
                "--out", self.out, "--once", "--stable", "1", "--no-chat-escalation", "--quota-card-script="]
        with mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", side_effect=self.send), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def continues(self):
        """Each continue typed and entered: its text, then its Enter."""
        return [M.CONTINUE_AFTER_ACCOUNT_CHANGE for i, k in enumerate(self.typed)
                if k == M.CONTINUE_AFTER_ACCOUNT_CHANGE[:1] and self.typed[i + 1:i + 2] == ["Enter"]]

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

    def test_a_send_that_failed_is_tried_again_and_then_not_again(self):
        self.sign_in("B")
        self.send_ok = False
        self.tick(BANNER)
        self.send_ok = True
        self.tick(BANNER)
        self.tick(BANNER)
        self.assertEqual(self.typed.count(("continue",)), 2, "the failed one, then the one that went through")
        self.assertEqual(len(self.continues()), 1)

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
        self.send_ok = False
        real, reads = clh.status_read_path, []

        def second_read_fails(name, ws):
            if name == clh.ACCOUNT_CONTINUE_FILE:
                reads.append(name)
                if len(reads) > 1:
                    raise OSError("gone")
            return real(name, ws)
        with mock.patch.object(clh, "status_read_path", side_effect=second_read_fails):
            self.tick(BANNER)
        self.assertEqual(self.typed.count(("continue",)), 1,
                         "a torn record reads as none, and a failed give-back is quiet")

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
        panes = iter([BANNER, DRAFT])  # the tick's capture, then the re-read right before the send
        with mock.patch.object(M, "capture_styled", lambda s, sess: next(panes, DRAFT)):
            self.tick_raw()
        self.assertEqual(self.typed, [], "an owner who started typing is never typed over")
        self.tick(BANNER)
        self.assertEqual(len(self.continues()), 1, "the claim was given back")

    def test_an_enter_that_failed_is_tried_once_more_onto_its_own_line(self):
        self.sign_in("B")
        self.enter_ok = False
        self.tick(BANNER)
        self.assertEqual(self.typed, [("continue",), "Enter"])
        self.enter_ok = True
        self.tick(TYPED)
        self.assertEqual(self.typed, [("continue",), "Enter", "Enter"])
        self.tick(TYPED)
        self.assertEqual(len(self.typed), 3, "one retry only")

    def test_a_retried_enter_needs_exactly_its_own_line(self):
        self.sign_in("B")
        self.enter_ok = False
        self.tick(BANNER)
        self.enter_ok = True
        self.tick(DRAFT.replace("half a thought", "continue and more"))
        self.tick(TYPED)
        self.assertEqual(self.typed, [("continue",), "Enter"], "never onto anything else, never later")

    def test_the_composer_reading(self):
        self.assertTrue(M.continue_typed(TYPED))
        for pane in (BANNER, DRAFT, IDLE, "", None):
            self.assertFalse(M.continue_typed(pane))
        self.assertTrue(M.still_stopped(BANNER) and M.still_stopped(LOGIN_STOPPED))
        self.assertFalse(M.still_stopped(DRAFT) or M.still_stopped(None))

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

    def test_the_owed_enter_record_reads_and_writes(self):
        self.assertIsNone(clh.observe_switch(self.ws, None))
        self.assertFalse(clh.enter_owed(self.ws))
        (self.ws / "state" / clh.ACCOUNT_CONTINUE_FILE).write_text("{ torn")
        clh.owe_enter(self.ws, None, True)  # a torn record is left alone, quietly
        self.assertFalse(clh.enter_owed(self.ws))

    def test_the_stopped_continue_reading(self):
        self.assertTrue(pane_gate.stopped_by_sign_in(LOGIN_STOPPED))
        for pane in (IDLE, WORKING, DRAFT, BANNER, "", None):
            self.assertFalse(pane_gate.stopped_by_sign_in(pane))


if __name__ == "__main__":
    unittest.main()
