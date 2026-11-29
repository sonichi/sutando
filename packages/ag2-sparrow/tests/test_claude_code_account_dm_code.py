#!/usr/bin/env python3
"""Owner 11-28: the sign-in code pasted as a plain message in the owner's DM with the agent (dm_code), beside
the sealed card box. The bridge takes it out of the message before anything is written; the account card
hands it to the waiting sign-in. Only the owner, only in a room of exactly the agent and the owner, only one
line shaped like the code, only while that sign-in waits, only once. Stub CLI only: no real Claude runs."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude_code_account_remote_switch import AGENT, CODE, SignInBase  # noqa: E402
from test_claude_code_account_card import DM, OWNER  # noqa: E402

from ag2_sparrow import card_input, detached_login, dm_code  # noqa: E402
from ag2_sparrow.adapters.claude_code import account as accounts, account_card as ac  # noqa: E402

PAIR = "room_members: %s, %s\nroom_member_count: 2\n" % (AGENT, OWNER)
GROUP = "room_members: %s, %s, @guest:s.space\nroom_member_count: 3\n" % (AGENT, OWNER)


def message(body=CODE, **kw):
    """A served task as the bridge has it before writing: the owner's message in their DM with the agent."""
    t = {"task": body, "channel_id": DM, "user_id": OWNER, "channel_kind": "dm",
         "room_members": "%s, %s" % (AGENT, OWNER), "room_member_count": "2"}
    t.update(kw)
    return t


class DmCode(SignInBase):

    def setUp(self):
        super().setUp()
        # A real, harmless process stands for the sign-in's supervisor: dm_code checks it as account.waiting does.
        self.sleeper = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.sleeper.wait)
        self.addCleanup(self.sleeper.kill)

    def live(self):
        """The started sign-in, as Claude Code's start leaves it: its supervisor recorded and running."""
        pid = self.sleeper.pid
        (self.sign_in_dir() / "pids.json").write_text(json.dumps({"supervisor": [pid, detached_login.born(pid)]}))

    def bridge_takes(self, task, key="b1", tier=("owner", False)):
        return dm_code.intercept(self.bridge, task, key, lambda: AGENT, lambda: tier)

    def claim_logged(self, tid):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = self.claim(tid)
        return out, err.getvalue()

    def in_dm(self):
        card = self.started_card(extra=PAIR)
        self.live()
        return card

    def test_the_owners_code_in_their_dm_signs_in_and_is_in_no_log_or_record(self):
        card = self.in_dm()
        self.assertEqual(card["text"], ac.SIGN_IN_TEXT_DM)
        wait = self.bridge / dm_code.WAIT_FILE
        self.assertEqual(oct(wait.stat().st_mode & 0o777), "0o600")
        t = message()
        self.assertTrue(self.bridge_takes(t))
        self.assertRegex(t["task"], dm_code.PASTED_RE)
        out, logged = self.claim_logged(self.task("task-pasted", t["task"], extra=PAIR))
        self.assertIn("(account-signed-in)", out["refused"])
        self.assertEqual(self.given, [CODE])
        self.assertIn("Signed in.", self.queued()[-1]["card"]["text"])
        self.assertNotIn(CODE, json.dumps(out) + logged + json.dumps(self.queued()))
        found = [p for p in Path(self.home).rglob("*") if p.is_file() and CODE.encode() in p.read_bytes()]
        self.assertEqual(found, [], "the code is in no task, result, log, record or store file")
        # Once consumed, the owner's next code-shaped message is an ordinary one.
        again = message()
        self.assertFalse(self.bridge_takes(again, key="b2"))
        self.assertEqual(again["task"], CODE)

    def test_without_a_seal_key_the_owners_dm_still_signs_in_by_message(self):
        """An install with no `cryptography` (the app's offline venv): no code box, the DM message works."""
        self.posted()
        with mock.patch.object(ac.card_seal, "new_key", side_effect=ImportError("no cryptography")):
            rc, out = self.tap("task-nokey-dm", ac.ADD_LABEL, extra=PAIR)
        self.assertIn("(account-signin-started)", out["refused"])
        card = self.queued()[-1]["card"]
        self.assertEqual(card["text"], ac.SIGN_IN_TEXT_DM_ONLY)
        self.assertNotIn("input", card)
        self.live()
        self.clear_outbox()
        t = message()
        self.assertTrue(self.bridge_takes(t))
        out, _ = self.claim_logged(self.task("task-pasted-nokey", t["task"], extra=PAIR))
        self.assertIn("(account-signed-in)", out["refused"])
        self.assertEqual(self.given, [CODE])

    def test_a_redelivery_of_the_taken_message_is_replaced_alike(self):
        self.in_dm()
        first, again = message(), message()
        self.assertTrue(self.bridge_takes(first))
        self.assertTrue(self.bridge_takes(again))
        self.assertEqual(first["task"], again["task"])

    def test_the_card_offers_the_dm_only_in_the_owners_dm_with_the_agent(self):
        for tid, extra in (("task-g", GROUP), ("task-n", ""),
                           ("task-c", "room_members: %s, %s\nroom_member_count: 3\n" % (AGENT, OWNER))):
            shutil.rmtree(self.sign_in_dir(), ignore_errors=True)     # as Claude Code's start ends the last one
            card = self.started_card(tid, extra=extra)
            self.assertEqual(card["text"], ac.SIGN_IN_TEXT, tid)
            self.assertNotIn("next message", card["text"], tid)
            self.assertFalse((self.bridge / dm_code.WAIT_FILE).exists(), tid)
        self.posted()
        rc, out = self.tap("task-r", ac.ADD_LABEL, extra=PAIR, kind="room")      # a room: no sign-in at all
        self.assertNotIn("signin-started", out["refused"])
        self.assertFalse((self.bridge / dm_code.WAIT_FILE).exists())
        shutil.rmtree(self.sign_in_dir(), ignore_errors=True)
        self.assertEqual(self.in_dm()["text"], ac.SIGN_IN_TEXT_DM)

    def test_refused_cases_stay_ordinary_messages(self):
        self.in_dm()
        other_agent = message(room_members="@other:s.space, %s" % OWNER)
        cases = {
            "group room": (message(room_members="%s, %s, @guest:s.space" % (AGENT, OWNER), room_member_count="3"), {}),
            "capped roster": (message(room_members="%s (+1 more)" % AGENT), {}),
            "no roster": ({k: v for k, v in message().items() if k != "room_members"}, {}),
            "not a dm": (message(channel_kind="room"), {}),
            "another room": (message(channel_id="!other:s.space"), {}),
            "another agent's dm": (other_agent, {}),
            "not the owner": (message(user_id="@guest:s.space"), {}),
            "team tier": (message(), {"tier": ("team", False)}),
            "collaborator": (message(), {"tier": ("owner", True)}),
            "multi-line": (message(CODE + "\nand more"), {}),
            "not code-shaped": (message("thanks, signing in now"), {}),
            "no state half": (message("abcdEFGH1234"), {}),
            "a reply": (message(reply_to_event="$x"), {}),
            "in a thread": (message(thread_root="$t"), {}),
        }
        for why, (t, kw) in cases.items():
            body = t["task"]
            self.assertFalse(self.bridge_takes(t, **kw), why)
            self.assertEqual(t["task"], body, why)
        self.assertTrue((self.bridge / dm_code.WAIT_FILE).exists(), "the wait is still there for the real code")
        # The card leaves an ordinary message to the session.
        out, _ = self.claim_logged(self.task("task-chat", CODE, extra=PAIR))
        self.assertNotIn("refused", out)
        self.assertEqual(self.given, [])

    def test_no_sign_in_waiting_takes_nothing(self):
        t = message()
        self.assertFalse(self.bridge_takes(t), "never armed")
        self.in_dm()
        (self.sign_in_dir() / "pids.json").unlink()
        self.assertFalse(self.bridge_takes(t), "supervisor gone")
        self.live()
        (self.sign_in_dir() / "card").write_text("0123456789abcdef")
        self.assertFalse(self.bridge_takes(t), "another sign-in is the one waiting")
        (self.sign_in_dir() / "card").unlink()
        self.assertFalse(self.bridge_takes(t), "no card nonce")
        (self.sign_in_dir() / "result.json").write_text("{}")
        self.assertFalse(self.bridge_takes(t), "ended")
        self.assertEqual(t["task"], CODE)
        self.assertFalse(dm_code.intercept(self.bridge, message(), "b", lambda: "", lambda: ("owner", False)))
        (self.bridge / dm_code.WAIT_FILE).write_text("[]")
        self.assertFalse(self.bridge_takes(message()))
        (self.bridge / dm_code.WAIT_FILE).write_text(json.dumps({"agent": AGENT, "room": DM, "owner": OWNER}))
        self.assertFalse(self.bridge_takes(message()), "a wait naming no sign-in")

    def test_a_pasted_code_the_card_cannot_take_is_dropped_and_said_stale(self):
        self.in_dm()
        t = message()
        self.assertTrue(self.bridge_takes(t))
        (self.sign_in_dir() / "card").write_text("0123456789abcdef")      # a newer sign-in waits now
        out, _ = self.claim_logged(self.task("task-stale", t["task"], extra=PAIR))
        self.assertIn("(account-signin-stale)", out["refused"])
        self.assertIn(ac.STALE_CODE, self.queued()[-1]["card"]["text"])
        self.assertEqual((self.given, list(self.store().iterdir())), ([], []))

    def test_a_pasted_reference_outside_the_owner_dm_is_never_used(self):
        self.in_dm()
        t = message()
        self.assertTrue(self.bridge_takes(t))
        out, _ = self.claim_logged(self.task("task-grp", t["task"], extra=GROUP))
        self.assertIn("(account-signin-stale)", out["refused"])
        self.assertEqual((self.given, list(self.store().iterdir())), ([], []), "taken and dropped")

    def test_a_store_that_cannot_keep_the_code_still_writes_it_nowhere(self):
        self.in_dm()
        t = message()
        with mock.patch.object(card_input, "put", side_effect=OSError("disk full")), \
                mock.patch.object(dm_code, "_write", side_effect=OSError("disk full")):
            self.assertTrue(self.bridge_takes(t))
        self.assertEqual(t["task"], dm_code.PASTED % ("0" * 32))
        self.assertFalse((self.bridge / dm_code.WAIT_FILE).exists())
        (self.bridge / dm_code.WAIT_FILE).write_text(json.dumps({"taken": "b1", "ref": "../x"}))
        again = message()
        self.assertTrue(self.bridge_takes(again))
        self.assertEqual(again["task"], dm_code.PASTED % ("0" * 32))

    def test_a_wait_that_cannot_be_kept_leaves_the_card_without_the_dm_offer(self):
        with mock.patch.object(dm_code, "arm", side_effect=OSError("read-only")):
            card = self.started_card(extra=PAIR)
        self.assertEqual(card["text"], ac.SIGN_IN_TEXT)

    def test_the_code_shape(self):
        self.assertTrue(dm_code.looks_like_code("  %s  " % CODE))
        for bad in (None, 7, "", CODE + "\r", "a" * 1024 + "#" + "b" * 1024, "has space#xxxxxxxxxx"):
            self.assertFalse(dm_code.looks_like_code(bad), repr(bad)[:40])
        self.assertTrue(accounts.CODE_RE.fullmatch(CODE), "a code-shaped message is one account.CODE_RE takes")
        self.assertEqual(dm_code.members([AGENT, " " + OWNER]), {AGENT, OWNER})
        self.assertIsNone(dm_code.members(None))
        self.assertIsNone(dm_code.take(self.bridge, "hello", "n"))
        self.assertFalse(dm_code.owner_dm(message(user_id=AGENT, room_members=AGENT), AGENT, "owner", False))
        dm_code.disarm(self.bridge)     # none there: no error


if __name__ == "__main__":
    unittest.main()
