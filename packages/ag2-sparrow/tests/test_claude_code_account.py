#!/usr/bin/env python3
"""claude-local `account`: reading the Anthropic account of an agent's config dir and signing it in
again. Claude Code is a stand-in script here: no real sign-in."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ag2_sparrow.adapters.claude_code import account, cli, inbox  # noqa: E402

# Claude Code's `auth` as this adapter uses it: status prints what the config dir's `account.json` says
# (else signed out), login records that it ran and with which flags, and signs the dir in as bob.
FAKE_CLAUDE = r'''#!/bin/sh
d="$CLAUDE_CONFIG_DIR"
if [ "$1 $2" = "auth status" ]; then
  [ -f "$d/stub-status-fails" ] && { echo "boom" >&2; exit 3; }
  [ -f "$d/account.json" ] && cat "$d/account.json" || echo '{"loggedIn": false, "authMethod": "none"}'
  exit 0
fi
if [ "$1 $2" = "auth login" ]; then
  echo "login $*" >> "$d/stub-logins"
  [ -f "$d/stub-login-fails" ] && exit 1
  if [ -f "$d/stub-wants-code" ]; then
    [ -f "$d/stub-no-link" ] && exit 4
    printf 'Opening browser to sign in\nIf the browser did not open, visit:\n\033[1mhttps://claude.ai/oauth/authorize?code=true&state=s1\033[0m\nPaste code here if prompted > '
    read code || exit 5
    [ "$code" = "good-code#s1" ] || { echo "Couldn't log in: That code wasn't accepted."; exit 1; }
  fi
  echo '{"loggedIn": true, "authMethod": "claude.ai", "email": "bob@example.org", "subscriptionType": "max"}' > "$d/account.json"
  exit 0
fi
exit 9
'''
ALICE = {"loggedIn": True, "authMethod": "claude.ai", "email": "alice@example.com", "subscriptionType": "pro"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dir = self.tmp / "claude-config"
        self.dir.mkdir()
        claude = self.tmp / "claude"
        claude.write_text(FAKE_CLAUDE)
        claude.chmod(0o755)
        self.cfg = {"CLAUDE": str(claude), "CLAUDE_CONFIG_DIR": str(self.dir)}
        self.env = {"PATH": "/usr/bin:/bin", "CLAUDE_CONFIG_DIR": str(self.dir)}

    def signed_in(self, who=ALICE):
        (self.dir / "account.json").write_text(json.dumps(who))


class Status(Base):
    def test_the_account_is_named_with_its_address_masked(self):
        self.signed_in()
        state = account.status(self.cfg, self.env)
        self.assertEqual(state, {"signed_in": True, "method": "claude.ai", "account": "a\u2026@example.com", "plan": "pro",
                                 "proxy": False})
        self.assertEqual(account.words(state), "I'm signed in as a\u2026@example.com (pro).")
        self.assertNotIn("alice", json.dumps(state))

    def test_signed_out_and_an_unreadable_answer_are_told_apart(self):
        self.assertEqual(account.words(account.status(self.cfg, self.env)), "I'm not signed in.")
        self.signed_in({"loggedIn": True, "authMethod": "claude.ai"})
        self.assertEqual(account.words(account.status(self.cfg, self.env)), "I'm signed in as an Anthropic account.")
        # What cannot be read is unknown, never "signed out".
        for bad in ("not json", "[]", '{"loggedIn": "yes"}'):
            (self.dir / "account.json").write_text(bad)
            state = account.status(self.cfg, self.env)
            self.assertEqual((state["signed_in"], account.words(state)), (None, "I could not read which account I'm using."), bad)
        (self.dir / "stub-status-fails").write_text("")
        self.assertIsNone(account.status(self.cfg, self.env)["signed_in"])
        missing = dict(self.cfg, CLAUDE=str(self.tmp / "no-such-claude"))
        self.assertIn("did not answer", account.status(missing, self.env)["detail"])
        self.assertEqual([account.masked(a) for a in ("bob@example.org", "b@example.org", "@x.org", "bob@", "bob", "", None)],
                         ["b\u2026@example.org", "\u2026@example.org", "", "", "", "", ""])

    def test_an_agent_behind_the_credential_proxy_says_the_proxy_decides_its_account(self):
        self.signed_in()
        state = account.status(self.cfg, dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"))
        self.assertEqual((state["proxy"], state["account"]), (True, "a\u2026@example.com"))
        self.assertEqual(account.words(state),
                         "My requests go through the credential proxy on this computer; its sign-in decides my account.")


class SignIn(Base):
    def test_a_sign_in_runs_claude_codes_own_login_in_the_agents_config_dir(self):
        self.signed_in()
        self.assertEqual(account.sign_in(self.cfg, self.env), (True, ""))
        self.assertEqual((self.dir / "stub-logins").read_text().split("\n")[0], "login auth login")
        self.assertEqual(account.status(self.cfg, self.env)["account"], "b\u2026@example.org")
        self.assertEqual(account.sign_in(self.cfg, self.env, console=True), (True, ""))
        self.assertIn("login auth login --console", (self.dir / "stub-logins").read_text())

    def test_a_sign_in_that_fails_times_out_or_cannot_run_says_why(self):
        (self.dir / "stub-login-fails").write_text("")
        self.assertEqual(account.sign_in(self.cfg, self.env), (False, "claude auth login ended with exit code 1"))
        slow = mock.Mock(side_effect=subprocess.TimeoutExpired("claude", 600))
        self.assertEqual(account.sign_in(self.cfg, self.env, run=slow), (False, "the sign-in was not finished in 10 minutes"))
        gone = mock.Mock(side_effect=OSError("no claude"))
        self.assertEqual(account.sign_in(self.cfg, self.env, run=gone), (False, "claude auth login did not run (OSError)"))
        # The sign-in is handed no terminal: it opens the browser itself.
        seen = {}
        account.sign_in(self.cfg, self.env, run=lambda argv, **kw: seen.update(kw, argv=argv) or types.SimpleNamespace(returncode=0))
        self.assertEqual((seen["stdin"], seen["env"], seen["timeout"]), (subprocess.DEVNULL, self.env, account.LOGIN_WAIT_S))

    def test_an_agent_with_no_config_dir_of_its_own_or_behind_the_proxy_is_never_signed_in_here(self):
        for cfg, env, why in (({"CLAUDE": self.cfg["CLAUDE"]}, self.env, account.SHARED),
                              (self.cfg, dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"), account.PROXIED)):
            with self.assertRaises(account.Refused) as refused:
                account.sign_in(cfg, env)
            self.assertEqual(str(refused.exception), why)
        self.assertFalse((self.dir / "stub-logins").exists())

    def test_a_dir_that_is_the_persons_own_or_another_agents_is_never_signed_in(self):
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        link = self.tmp / "link-to-personal"
        link.symlink_to(home / ".claude")
        with mock.patch.object(account.Path, "home", return_value=home):
            for own in (home / ".claude", link, str(home / ".claude") + "/"):
                with self.assertRaises(account.Refused) as refused:
                    account.sign_in(dict(self.cfg, CLAUDE_CONFIG_DIR=str(own)), self.env)
                self.assertEqual(str(refused.exception), account.PERSONAL, own)
            # The Sutando core's dir, in whichever workspace, reached directly or through a link.
            core = self.tmp / "workspace" / ".claude-sutando"
            core.mkdir(parents=True)
            to_core = self.tmp / "agent-dir"
            to_core.symlink_to(core)
            for own in (core, to_core):
                with self.assertRaises(account.Refused) as refused:
                    account.start(dict(self.cfg, CLAUDE_CONFIG_DIR=str(own)), self.env, self.tmp / "w")
                self.assertEqual(str(refused.exception), account.CORES, own)
            for call in (lambda: account.sign_in(self.cfg, self.env, others=["", str(self.dir) + "/"]),
                         lambda: account.start(self.cfg, self.env, self.tmp / "w", others=[str(self.dir)])):
                with self.assertRaises(account.Refused) as refused:
                    call()
                self.assertEqual(str(refused.exception), account.ANOTHER_AGENTS)
            self.assertEqual(account.sign_in(self.cfg, self.env, others=[str(self.tmp / "someone-elses")]), (True, ""))
        self.assertEqual((self.dir / "stub-logins").read_text().count("\n"), 1)
        self.assertFalse((self.tmp / "w").exists())


class TwoSteps(Base):
    """A sign-in by someone who is not at the computer: a link out, the page's code back in."""

    def setUp(self):
        super().setUp()
        (self.dir / "stub-wants-code").write_text("")
        self.wait = self.tmp / "account-sign-in"
        self.addCleanup(account.cancel, self.wait)

    def test_start_gives_the_link_and_the_right_code_signs_the_agent_in(self):
        link = account.start(self.cfg, self.env, self.wait)
        self.assertEqual(link, "https://claude.ai/oauth/authorize?code=true&state=s1")
        self.assertTrue(account.waiting(self.wait))
        self.assertEqual(account.give_code(self.wait, "  good-code#s1\n"), (True, ""))
        self.assertEqual(account.status(self.cfg, self.env)["account"], "b\u2026@example.org")
        # Nothing of the sign-in is left behind, the code least of all.
        self.assertFalse(self.wait.exists())
        self.assertEqual(account.give_code(self.wait, "good-code#s1"), (False, account.NOT_WAITING))

    def test_a_wrong_code_is_refused_in_claude_codes_words_and_ends_the_sign_in(self):
        account.start(self.cfg, self.env, self.wait)
        self.assertEqual(account.give_code(self.wait, "wrong-code#s1"), (False, account.REFUSED_CODE))
        self.assertFalse(account.waiting(self.wait))
        self.assertEqual(account.words(account.status(self.cfg, self.env)), "I'm not signed in.")
        # What is not a code at all never reaches the waiting sign-in.
        account.start(self.cfg, self.env, self.wait)
        for bad in ("", "short", "two words here", "x" * 3000, "caf\u00e9-code-12345"):
            self.assertIn("does not look like", account.give_code(self.wait, bad)[1], bad)
        self.assertTrue(account.waiting(self.wait))

    def test_a_code_checked_under_the_sign_ins_lock_goes_only_to_the_sign_in_it_was_checked_for(self):
        # Review of #6907 (Dot): which sign-in waits, its key and the handoff are one step under one lock.
        import threading
        account.start(self.cfg, self.env, self.wait)
        self.assertEqual(account.give_checked(self.wait, lambda: None), (False, ""), "the check gave no code")
        self.assertTrue(account.waiting(self.wait), "and the sign-in still waits")
        order, other = [], []

        def check():
            # A cancel (or a new sign-in) from elsewhere waits until this handoff is over.
            other.append(threading.Thread(target=lambda: (account.cancel(self.wait), order.append("cancelled"))))
            other[0].start()
            time.sleep(0.3)
            order.append("checked")
            return "  good-code#s1\n"
        self.assertEqual(account.give_checked(self.wait, check), (True, ""))
        other[0].join()
        self.assertEqual(order, ["checked", "cancelled"])
        self.assertEqual(account.status(self.cfg, self.env)["account"], "b\u2026@example.org")
        # What the check returns is still held to a code's shape, and anything else ends the sign-in.
        account.start(self.cfg, self.env, self.wait)
        self.assertIn("does not look like", account.give_checked(self.wait, lambda: "two words here")[1])
        self.assertFalse(account.waiting(self.wait))

    def test_a_failed_tap_ends_only_the_sign_in_it_looked_at_never_one_started_since(self):
        # Review of #6907 (Dot, 11-29): the bad-code path cancelled after the lock, so it could end a newer sign-in.
        import threading
        account.start(self.cfg, self.env, self.wait)
        first = json.loads((self.wait / "pids.json").read_text())
        newer, order = [], []

        def restart():
            account.start(self.cfg, self.env, self.wait)       # the owner taps "Add account…" again
            order.append("started")

        def check():
            newer.append(threading.Thread(target=restart))
            newer[0].start()
            time.sleep(0.3)
            order.append("ended")
            return account.END                                  # this tap's value did not open
        self.assertEqual(account.give_checked(self.wait, check), (False, ""))
        newer[0].join()
        self.assertEqual(order, ["ended", "started"], "the new sign-in waited for the old one's end")
        second = json.loads((self.wait / "pids.json").read_text())
        self.assertNotEqual(first["supervisor"], second["supervisor"])
        self.assertTrue(account.waiting(self.wait), "the sign-in started since is untouched")

    def test_what_belongs_to_a_sign_in_is_written_before_anyone_else_can_see_it(self):
        import threading
        seen, other = [], []

        def ready(link, d):
            other.append(threading.Thread(target=lambda: seen.append(account.cancel(self.wait))))
            other[0].start()
            time.sleep(0.3)
            self.assertEqual(seen, [], "a cancel waits for the sign-in's own files")
            (d / "card").write_text("nonce")
        self.assertTrue(account.start(self.cfg, self.env, self.wait, ready=ready).startswith("https://"))
        other[0].join()
        self.assertEqual(seen, [True])
        # A sign-in whose files cannot be made is ended before the lock is let go.
        def broken(link, d):
            raise account.Refused("no key")
        with self.assertRaises(account.Refused):
            account.start(self.cfg, self.env, self.wait, ready=broken)
        self.assertFalse(self.wait.exists())

    def test_what_an_ended_sign_in_left_behind_is_deleted(self):
        # A connector killed mid sign-in leaves its folder, key included: past its time is not the same as gone.
        self.assertFalse(account.sweep(self.wait, 600))
        account.start(self.cfg, self.env, self.wait)
        (self.wait / account.SEAL_FILE).write_bytes(b"k" * 32)
        self.assertFalse(account.sweep(self.wait, 600), "a sign-in still waiting, within its time, is left alone")
        self.assertTrue(account.waiting(self.wait))
        pids = json.loads((self.wait / "pids.json").read_text())
        old = time.time() - 601
        os.utime(self.wait / account.SEAL_FILE, (old, old))
        self.assertTrue(account.sweep(self.wait, 600), "past its time: ended and deleted")
        self.assertFalse(self.wait.exists())
        for _ in range(50):
            if not account.born(pids["claude"][0]):
                break
            time.sleep(0.1)
        self.assertEqual(account.born(pids["claude"][0]), "", "its process is ended too")
        # The process went away without anyone ending it (a restart of the Mac): the folder and key go.
        self.wait.mkdir(parents=True)
        (self.wait / account.SEAL_FILE).write_bytes(b"k" * 32)
        (self.wait / (account.SEAL_FILE + ".taken-1-abc")).write_bytes(b"k" * 32)
        self.assertTrue(account.sweep(self.wait, 600))
        self.assertFalse(self.wait.exists())

    def test_everything_a_phone_sign_in_leaves_in_state_is_state_the_launcher_starts_with(self):
        # Live 2026-11-30: the sign-in's 0-byte lock, left in state/, made the launcher refuse to start
        # ("state/account-sign-in.lock is not this adapter's state"): two agents stayed down.
        from ag2_sparrow import card_seal, task_lifecycle
        work = self.tmp / "work"
        work.mkdir()
        self.assertIsNone(task_lifecycle.prepare_work_dir(str(work)))
        wait = work / "state" / "account-sign-in"
        self.addCleanup(account.cancel, wait)

        def ready(link, d):
            card_seal.new_key(d / account.SEAL_FILE)
            (d / "card").write_text("nonce")
        account.start(self.cfg, self.env, wait, ready=ready)
        self.assertIsNone(task_lifecycle.prepare_work_dir(str(work)), "while a sign-in waits")
        # A key claimed and not yet destroyed (a connector killed mid-open) is inside that folder too.
        (wait / (account.SEAL_FILE + ".taken-1-0a1b2c")).write_bytes(b"k" * 32)
        self.assertIsNone(task_lifecycle.prepare_work_dir(str(work)))
        self.assertEqual(account.give_code(wait, "good-code#s1"), (True, ""))
        self.assertFalse(wait.exists())
        left = sorted(p.name for p in (work / "state").iterdir() if "sign-in" in p.name)
        self.assertEqual(left, ["account-sign-in.lock"], "what a finished sign-in leaves behind")
        self.assertIsNone(task_lifecycle.prepare_work_dir(str(work)), "after it has ended")
        # Each is held to its kind: the lock a plain file, the sign-in a plain folder.
        (work / "state" / "account-sign-in").write_text("")
        self.assertIn("not a plain directory", task_lifecycle.prepare_work_dir(str(work)))
        (work / "state" / "account-sign-in").unlink()
        (work / "state" / "account-sign-in.lock").unlink()
        (work / "state" / "account-sign-in.lock").mkdir()
        self.assertIn("not a plain file", task_lifecycle.prepare_work_dir(str(work)))
        (work / "state" / "account-sign-in.lock").rmdir()

    def test_a_second_start_replaces_the_first_and_cancel_ends_it(self):
        account.start(self.cfg, self.env, self.wait)
        first = json.loads((self.wait / "pids.json").read_text())
        account.start(self.cfg, self.env, self.wait)
        second = json.loads((self.wait / "pids.json").read_text())
        self.assertNotEqual(first["supervisor"], second["supervisor"])
        for _ in range(50):
            if not account.born(first["claude"][0]):
                break
            time.sleep(0.1)
        self.assertEqual(account.born(first["claude"][0]), "", "the first sign-in was ended")
        self.assertEqual((account.cancel(self.wait), account.cancel(self.wait), account.waiting(self.wait)), (True, False, False))

    def test_a_sign_in_that_gives_no_link_or_is_not_allowed_leaves_nothing_waiting(self):
        (self.dir / "stub-no-link").write_text("")
        with self.assertRaises(account.Refused) as refused:
            account.start(self.cfg, self.env, self.wait)
        self.assertIn("gave no link", str(refused.exception))
        self.assertFalse(self.wait.exists())
        for cfg, env, why in (({"CLAUDE": self.cfg["CLAUDE"]}, self.env, account.SHARED),
                              (self.cfg, dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"), account.PROXIED)):
            with self.assertRaises(account.Refused) as refused:
                account.start(cfg, env, self.wait)
            self.assertEqual(str(refused.exception), why)
        gone = mock.Mock(side_effect=OSError("no python"))
        with self.assertRaises(account.Refused) as refused:
            account.start(self.cfg, self.env, self.wait, popen=gone)
        self.assertIn("could not be started", str(refused.exception))
        self.assertFalse(self.wait.exists())

    def test_only_the_recorded_process_is_ever_ended(self):
        """A pid left in the record may since belong to something else: it is ended only while its start
        time is still the recorded one. A sign-in whose supervisor died is ended by the next cancel."""
        other = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(other.kill)
        self.wait.mkdir()
        (self.wait / "pids.json").write_text(json.dumps({"supervisor": [other.pid, "Mon Jan  1 00:00:00 2001"],
                                                         "claude": other.pid, "x": [os.getpid(), account.born(os.getpid())]}))
        self.assertFalse(account.waiting(self.wait))
        self.assertTrue(account.cancel(self.wait))
        time.sleep(0.2)
        self.assertIsNone(other.poll(), "a process that is not this sign-in's was left alone")
        account.start(self.cfg, self.env, self.wait)
        pids = json.loads((self.wait / "pids.json").read_text())
        os.kill(pids["supervisor"][0], 9)
        for _ in range(50):
            if not account.born(pids["supervisor"][0]):
                break
            time.sleep(0.1)
        self.assertTrue(account.born(pids["claude"][0]), "the sign-in outlived its supervisor")
        self.assertFalse(account.waiting(self.wait))
        account.cancel(self.wait)
        for _ in range(50):
            if not account.born(pids["claude"][0]):
                break
            time.sleep(0.1)
        self.assertEqual(account.born(pids["claude"][0]), "", "the orphaned sign-in was ended")

    def test_start_gives_no_link_before_the_sign_ins_processes_are_on_record(self):
        """A cancel right after `start` must find the sign-in to end it, so a link alone is not enough."""
        def link_only(argv, **kw):
            (self.wait / "out.log").write_text("visit:\nhttps://claude.ai/oauth/authorize?abc\n")
        with self.assertRaises(account.Refused) as refused:
            account.start(self.cfg, self.env, self.wait, popen=link_only, wait_s=0.6)
        self.assertIn("gave no link", str(refused.exception))
        self.assertFalse(self.wait.exists())

    def test_a_sign_in_at_this_computer_ends_one_that_was_waiting(self):
        account.start(self.cfg, self.env, self.wait)
        pids = json.loads((self.wait / "pids.json").read_text())
        (self.dir / "stub-wants-code").unlink()
        self.assertEqual(account.sign_in(self.cfg, self.env, state_dir=self.wait), (True, ""))
        self.assertFalse(self.wait.exists())
        for _ in range(50):
            if not account.born(pids["claude"][0]):
                break
            time.sleep(0.1)
        self.assertEqual(account.born(pids["claude"][0]), "")

    def test_two_starts_at_once_leave_one_whole_sign_in(self):
        import threading
        got = []

        def go():
            try:
                got.append(account.start(self.cfg, self.env, self.wait))
            except Exception as e:       # noqa: BLE001 - the test reports whatever a start raised
                got.append(e)
        threads = [threading.Thread(target=go) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(got, ["https://claude.ai/oauth/authorize?code=true&state=s1"] * 3)
        self.assertTrue(account.waiting(self.wait))
        self.assertEqual(account.give_code(self.wait, "good-code#s1"), (True, ""))

    def test_a_sign_in_nobody_finishes_is_ended_and_the_late_code_is_told_so(self):
        self.wait.mkdir()
        os.mkfifo(str(self.wait / "code"))
        (self.wait / "out.log").touch()
        (self.wait / account.SEAL_FILE).write_bytes(b"k" * 32)      # a card's key for this sign-in (card_seal)
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(account.supervise(str(self.wait), self.cfg["CLAUDE"], "claudeai", wait_s=0.5), 0)
        self.assertEqual(json.loads((self.wait / "result.json").read_text()), {"exit": "timeout"})
        self.assertFalse((self.wait / account.SEAL_FILE).exists(), "the key goes when the sign-in times out")
        self.assertEqual(account.give_code(self.wait, "good-code#s1"), (False, account.NOT_WAITING))
        self.assertFalse(self.wait.exists(), "a late code ends what was left, the key with it")
        self.wait.mkdir()
        (self.wait / account.SEAL_FILE).write_bytes(b"k" * 32)
        account.cancel(self.wait)
        self.assertFalse(self.wait.exists(), "and with the sign-in's folder")

    def test_the_command_runs_both_steps_and_takes_the_code_from_standard_input(self):
        cmd = Command("run_")
        cmd.cfg, cmd.env, cmd.dir = self.cfg, self.env, self.dir
        with mock.patch.object(cli, "config_dir", return_value=self.tmp):
            rc, out = cmd.run_("--start")
            self.assertEqual((rc, out["link"]), (0, "https://claude.ai/oauth/authorize?code=true&state=s1"))
            self.assertIn(out["link"], out["say"])
            with mock.patch.object(sys, "stdin", io.StringIO("good-code#s1\n")):
                rc, out = cmd.run_("--code")
            self.assertEqual((rc, out["changed"], out["account"]), (0, "account", "b\u2026@example.org"))
            with mock.patch.object(sys, "stdin", io.StringIO("good-code#s1\n")):
                rc, out = cmd.run_("--code")
            self.assertEqual((rc, out["detail"]), (1, account.NOT_WAITING))
            cmd.run_("--start")
            self.assertEqual(cmd.run_("--cancel"), (0, {"changed": "", "cancelled": True}))
            rc, out = cmd.run_("--start", env=dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"))
            self.assertEqual((rc, out["detail"]), (1, account.PROXIED))


class AtATerminalOnly(Base):
    """A sign-in starts or finishes only with a terminal on its input: a person, or the app's settings.
    An agent's shell has none, so no message can have it sign in or pass a link or a code through a chat."""

    def test_only_a_terminal_may_start_or_finish_a_sign_in(self):
        for tty, want in ((True, ""), (False, cli.NOT_AT_A_TERMINAL)):
            with mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: tty)):
                self.assertEqual(cli.sign_in_refused(), want)
        self.assertIn("Settings", cli.NOT_AT_A_TERMINAL)
        self.assertIn("never into a chat", cli.NOT_AT_A_TERMINAL)
        self.assertFalse(hasattr(inbox, "open_turns"), "no path reads whose turn it is: there is no agent path")

    def test_the_code_typed_at_a_terminal_is_not_echoed(self):
        with mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: True)), \
                mock.patch.object(cli.getpass, "getpass", return_value="good-code#s1") as hidden:
            self.assertEqual(cli.typed_code(), "good-code#s1")
        hidden.assert_called_once_with("")
        with mock.patch.object(cli.sys, "stdin", io.StringIO("piped-code\n")):
            self.assertEqual(cli.typed_code(), "piped-code\n")

    def test_the_command_refuses_a_sign_in_with_no_terminal_and_still_reads_and_cancels(self):
        cmd = Command("run_")
        cmd.cfg, cmd.env, cmd.dir = self.cfg, self.env, self.dir
        self.signed_in()
        with mock.patch.object(cli, "config_dir", return_value=self.tmp):
            for flag in ("--start", "--switch", "--code"):
                with mock.patch.object(sys, "stdin", io.StringIO("good-code#s1\n")):
                    rc, out = cmd.run_(flag, gate=cli.NOT_AT_A_TERMINAL)
                self.assertEqual((rc, out["changed"], out["detail"], out["account"]),
                                 (1, "", cli.NOT_AT_A_TERMINAL, "a\u2026@example.com"), flag)
            self.assertFalse((self.dir / "stub-logins").exists())
            self.assertEqual(cmd.run_(gate=cli.NOT_AT_A_TERMINAL)[0], 0)
            self.assertEqual(cmd.run_("--cancel", gate=cli.NOT_AT_A_TERMINAL), (0, {"changed": "", "cancelled": False}))
        for word in ("DM", "chat", "room"):
            self.assertNotIn(word, cli.START_SAY, "the words given with the link never ask for the code in a conversation")


class Command(Base):
    """`ag2-sparrow-claude-local account`, with the install's config stood in."""

    def run_(self, *argv, cfg=None, problem="", env=None, gate=""):
        """`gate` stands in for the owner-only check ('' lets the run through); None leaves the real one."""
        out = io.StringIO()
        gated = mock.patch.object(cli, "sign_in_refused", return_value=gate) if gate is not None else contextlib.nullcontext()
        with mock.patch.object(cli, "selected", return_value=cli.LOCAL), gated, \
                mock.patch.object(cli, "other_agents_dirs", return_value=[]), \
                mock.patch.object(cli, "load_config", return_value=(self.cfg if cfg is None else cfg, problem)), \
                mock.patch.object(cli, "account_env", return_value=dict(self.env if env is None else env)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["account", *argv])
        return rc, (json.loads(out.getvalue()) if out.getvalue() else None)

    def test_account_prints_the_account_and_changes_nothing(self):
        self.signed_in()
        rc, out = self.run_()
        self.assertEqual((rc, out), (0, {"changed": "", "signed_in": True, "method": "claude.ai", "account": "a\u2026@example.com",
                                         "plan": "pro", "proxy": False, "say": "I'm signed in as a\u2026@example.com (pro)."}))
        self.assertFalse((self.dir / "stub-logins").exists())

    def test_switch_signs_in_and_says_the_session_must_restart(self):
        self.signed_in()
        rc, out = self.run_("--switch")
        self.assertEqual((rc, out["changed"], out["account"]), (0, "account", "b\u2026@example.org"))
        self.assertIn("when it next starts", out["restart"])
        self.run_("--switch", "--console")
        self.assertIn("--console", (self.dir / "stub-logins").read_text())
        (self.dir / "stub-login-fails").write_text("")
        rc, out = self.run_("--switch")
        self.assertEqual((rc, out["changed"], out["detail"]), (1, "", "claude auth login ended with exit code 1"))

    def test_refusals_and_a_missing_install_change_nothing(self):
        rc, out = self.run_("--switch", cfg={"CLAUDE": self.cfg["CLAUDE"]})
        self.assertEqual((rc, out["changed"], out["detail"]), (1, "", account.SHARED))
        rc, out = self.run_("--switch", env=dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"))
        self.assertEqual((rc, out["changed"], out["detail"], out["proxy"]), (1, "", account.PROXIED, True))
        self.assertFalse((self.dir / "stub-logins").exists())
        self.assertEqual(self.run_(problem="no install"), (cli.EXIT_UNUSABLE, None))
        with mock.patch.object(cli, "selected", return_value=None):
            self.assertEqual(cli.main(["account"]), cli.EXIT_UNUSABLE)

    def test_the_sessions_environment_is_never_read_from_outside_and_a_terminal_says_what_it_cannot_tell(self):
        with mock.patch.object(cli, "child_env", return_value={"ANTHROPIC_BASE_URL": "http://own"}):
            self.assertEqual(cli.account_env(self.cfg, cli.LOCAL), {"ANTHROPIC_BASE_URL": "http://own"})
        self.assertNotIn("show-environment", Path(cli.__file__).read_text())
        self.signed_in()
        # The agent's own run: its environment is the session's, so no proxy address means no proxy.
        rc, out = self.run_("--switch")
        self.assertEqual((rc, out["proxy"], "note" in out), (0, False, False))
        # At a terminal the same absence says nothing of the session: reading and signing in still work,
        # the answer says it does not know, and a sign-in says what that may mean.
        with mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: True)):
            rc, out = self.run_()
            self.assertEqual((rc, out["proxy"], "note" in out), (0, None, False))
            rc, out = self.run_("--switch")
            self.assertEqual((rc, out["changed"], out["proxy"], out["note"]), (0, "account", None, cli.ROUTE_NOTE))
            rc, out = self.run_("--switch", env=dict(self.env, ANTHROPIC_BASE_URL="http://localhost:7846"))
            self.assertEqual((rc, out["detail"], out["proxy"]), (1, account.PROXIED, True))

    def test_the_dirs_of_the_other_installed_agents_are_found_from_their_configs(self):
        root = self.tmp / "config-root"
        (root / "agents" / "b").mkdir(parents=True)
        mine, theirs = root / "claude-local.conf", root / "agents" / "b" / "claude-local.conf"
        mine.write_text("CLAUDE_CONFIG_DIR=%s\n" % self.dir)
        theirs.write_text("CLAUDE_CONFIG_DIR=/their/dir\n")
        (root / "agents" / "empty.conf").write_text("OTHER=1\n")
        with mock.patch.object(cli.cm, "config_root", return_value=root), \
                mock.patch.object(cli, "config_path", return_value=mine):
            self.assertEqual(cli.other_agents_dirs(cli.LOCAL), ["/their/dir"])


if __name__ == "__main__":
    unittest.main()
