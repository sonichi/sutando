#!/usr/bin/env python3
"""Adding a Google account to a local Antigravity agent from any device (adapters/antigravity/agy_account.py,
agy_signin.py): the card asks first, the app keeps the account in use, agy's own sign-in runs here, and its code
comes only through the card's sealed box.

Driven through the connector with a stand-in for `agy acp --login`; dummy codes and addresses only.

Run:
    python3 -m pytest -q packages/ag2-sparrow/tests/test_antigravity_add_account.py
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the imports below: the connector reaches the agent's token file (the room tools' exchange).
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_antigravity_account_card as tc  # noqa: E402  (its hermetic env, Work and card helpers)

from ag2_sparrow import account_request, account_switch, card_input, card_seal, connector_cards, desktop_accounts  # noqa: E402
from ag2_sparrow.adapters.antigravity import agy_account, agy_signin  # noqa: E402

ALICE, BOB = "alice@example.com", "bob@example.org"
LINK = "https://accounts.google.com/o/oauth2/auth?client_id=stand-in"
GOOD = "4/0Agood-code-000000000000"          # shaped like a Google sign-in code; not a real one
# What `agy acp --login` does, as the desktop's own tests stand in for it: a link, then the code on one line.
STAND_IN = ("echo 'Open this link in a browser to log in with Google:'; echo '  %s'; read -r code; "
            "if [ \"$code\" = '%s' ]; then echo 'Authentication successful!'; exit 0; fi; echo 'Sign-in failed'; exit 2"
            % (LINK, GOOD))


def setUpModule():
    tc.setUpModule()


def tearDownModule():
    tc.tearDownModule()


class AddAccountTest(unittest.TestCase):
    setUp, tearDown, fake_clear = tc.AccountCardTest.setUp, tc.AccountCardTest.tearDown, tc.AccountCardTest.fake_clear
    serve, dm = tc.AccountCardTest.serve, tc.AccountCardTest.dm
    asks = 0

    @property
    def state(self):
        path = self.w.root / "state"
        path.mkdir(exist_ok=True)
        return path

    def app(self, *emails, keep=True, script=STAND_IN):
        """The app's list of `emails`, its marker in the agent's state folder, and the stand-in for agy's sign-in."""
        data = Path(self.tmp.name) / "app-data"
        (data / "accounts").mkdir(parents=True, exist_ok=True)
        (data / "accounts" / "agy-signin.json").write_text(json.dumps({"emails": list(emails)}))
        marker = dict({"v": 2, "runtimes": ["antigravity"], "at": int(time.time())}, **({"keep": ["antigravity"]} if keep else {}))
        (self.state / account_request.CONSUMER).write_text(json.dumps(marker))
        for patch in (mock.patch.object(desktop_accounts, "app_data_dirs", lambda *a, **k: [data]),
                      mock.patch.object(agy_signin, "login_argv", lambda argv: ["/bin/sh", "-c", script])):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(lambda: self.connector and self.connector.accounts.end_sign_in())

    def posted(self, event):
        sent = []
        connector_cards.Poster(Path(str(self.w.root) + ".bridge") / "state",
                               lambda p: sent.append(p) or {"ok": True, "event_id": event}, log=lambda line: None).sweep()
        return [c for c in (s["extra_content"]["space.ag2.card"] for s in sent) if c.get("id") != connector_cards.POINTER_CARD]

    def tap(self, tid, said, event, card_id=account_switch.CARD, **click):
        """A tap on the card at `event`: its reply `said`, as the bridge passes the click on."""
        lines = ["id: " + tid, "timestamp: 2026-11-29T00:00:00Z", "source: ag2space", "channel_id: " + tc.DM,
                 "channel_kind: dm", "source_message_id: $m-" + tid, "user_id: @alice:s.space", "access_tier: owner",
                 "reply_to_event: " + event,
                 "card_click: " + json.dumps(dict({"card_id": card_id, "action": said}, **click)), "task: " + said]
        (self.w.root / "tasks" / (tid + ".txt")).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.serve()
        return self.w.result(tid)

    def request(self):
        path = self.state / account_request.REQUEST
        return json.loads(path.read_text()) if path.exists() else None

    def answer(self, **body):
        """The app claims the waiting request and answers it; an ordinary message lets the connector look."""
        nonce = self.request()["nonce"]
        (self.state / account_request.REQUEST).unlink()
        (self.state / (account_request.RESULT % nonce)).write_text(json.dumps(dict({"v": 2, "nonce": nonce}, **body)))
        self.asks += 1
        self.dm("task-hello%d" % self.asks, "hello")
        self.serve()

    def confirm(self):
        """/account, "Add account…", then its yes: the keep request the app would read."""
        self.dm("task-ask", "/account")
        self.serve()
        (card,) = self.posted("$card1")
        add = next(i for i in account_switch.menu_items(card) if i["label"] == account_switch.ADD_ITEM)
        self.assertEqual(add["command"], "card:account:agent:add")
        self.tap("task-add", add["reply"], "$card1")
        (asking,) = self.posted("$card2")
        self.assertEqual(asking["text"], agy_account.ADD_CONFIRM)
        self.assertIn("every Antigravity agent on this Mac", asking["text"])
        self.assertIn("switch back", asking["text"])
        self.assertEqual([b["label"] for b in asking["buttons"]], [agy_account.ADD_OK_LABEL, agy_account.KEEP_LABEL])
        self.assertIsNone(self.request(), "nothing is asked of the app, and nothing runs, before the yes")
        self.assertIsNone(self.connector.accounts.login)
        self.tap("task-addok", agy_account.ADD_OK_LABEL, "$card2")
        (keeping,) = self.posted("$card3")
        self.assertEqual(keeping["text"], agy_account.ADD_KEEPING)
        return self.request()

    def sign_in_card(self):
        """Through to the card with the page and the sealed box."""
        self.confirm()
        self.answer(ok=True, label=ALICE, verified=False)
        (card,) = [c for c in self.posted("$card4") if c.get("input")]
        return card

    def submit(self, tid, card, value, event="$card3"):
        """"Submit code" with `value` typed: kept one-time by the bridge, only its reference in the task. The
        sign-in card stands in place of the "saving…" card, at that card's event."""
        button = next(b for b in card["buttons"] if b.get("uses_input"))
        click = {"card_id": card["id"], "action": button["reply"]}
        ref = card_input.put(Path(str(self.w.root) + ".bridge") / "state", {"code": value}, click)
        return self.tap(tid, button["reply"], event, card_id=card["id"], input_ref=ref), click

    def sealed(self, card, code):
        button = next(b for b in card["buttons"] if b.get("uses_input"))
        return card_seal.seal(card["input"]["seal"]["key"], code, card_seal.binding(card["id"], button["reply"]))

    def everything_written(self):
        out = list(self.logs)
        for top in (self.w.root, Path(str(self.w.root) + ".bridge")):
            out += [p.read_text(encoding="utf-8", errors="replace") for p in top.rglob("*") if p.is_file()]
        return "\n".join(out)

    def test_add_account_asks_first_then_has_the_app_keep_the_account_in_use(self):
        self.app(ALICE)
        asked = self.confirm()
        self.assertEqual((asked["v"], asked["op"], asked["key"]), (3, "keep", account_request.NO_KEY))
        self.assertIsNone(self.connector.accounts.login, "the sign-in waits for the app's answer")

    def test_the_sign_in_card_has_googles_page_and_a_box_sealed_for_this_sign_in(self):
        self.app(ALICE)
        card = self.sign_in_card()
        self.assertEqual(card["text"], agy_account.ADD_TEXT)
        self.assertIn("The box is encrypted", card["text"])
        self.assertEqual([(b["kind"], b["label"]) for b in card["buttons"]],
                         [("url", "Open sign-in page"), ("reply", "Submit code")])
        self.assertEqual(card["buttons"][0]["url"], LINK)
        self.assertEqual(card["input"]["seal"]["alg"], card_seal.ALG)
        nonce = self.connector.accounts.login["nonce"]
        self.assertEqual(card["buttons"][1]["command"], "card:account:agent:code." + nonce)
        self.assertEqual(oct((self.state / agy_account.SEAL_FILE).stat().st_mode & 0o777), "0o600")
        self.assertTrue(self.connector.accounts.login["run"].alive())

    def test_the_sealed_code_signs_in_and_the_app_is_asked_to_list_the_new_account(self):
        self.app(ALICE)
        card = self.sign_in_card()
        out, _ = self.submit("task-code", card, self.sealed(card, GOOD))
        self.assertEqual(out, account_switch.ANSWERED)
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.ADD_DONE])
        self.assertIsNone(self.connector.accounts.login)
        self.assertFalse((self.state / agy_account.SEAL_FILE).exists(), "the key opened one value, then went")
        after = self.request()
        self.assertEqual((after["op"], self.connector.accounts.switch_waiting()["stage"]), ("keep", "after"))
        self.answer(ok=True, label=BOB, verified=False)
        self.assertIn(agy_account.ADDED % BOB, [c["text"] for c in self.posted("$card6")])
        self.assertEqual(self.connector.accounts.record()["account"], account_switch.masked(BOB))
        self.assertNotIn(GOOD, self.everything_written(), "the code is in no file, card or log")

    def test_a_code_from_an_earlier_sign_ins_card_is_dropped_and_the_waiting_one_left_alone(self):
        self.app(ALICE)
        card = self.sign_in_card()
        run = self.connector.accounts.login["run"]
        with mock.patch.dict(self.connector.accounts.login, {"nonce": "0123456789abcdef"}):
            self.submit("task-old", card, self.sealed(card, GOOD))
        self.assertIn(agy_account.ADD_STALE, [c["text"] for c in self.posted("$card5")])
        self.assertTrue(run.alive())
        self.assertIsNone(self.request())

    def test_a_code_typed_in_plain_never_reaches_agy_and_ends_the_sign_in(self):
        self.app(ALICE)
        card = self.sign_in_card()
        run = self.connector.accounts.login["run"]
        self.submit("task-plain", card, GOOD)
        self.assertIn(agy_account.ADD_UNSEALED, [c["text"] for c in self.posted("$card5")])
        self.assertFalse(run.alive())
        self.assertIsNone(self.connector.accounts.login)
        self.assertIsNone(self.request(), "no account was added, so the app is asked nothing")
        # A box left empty asks for the code, and the task says so in words.
        self.tearDown()
        self.setUp()
        self.asks = 0
        self.app(ALICE)
        card = self.sign_in_card()
        out, _ = self.submit("task-empty", card, "  ")
        self.assertIn(agy_account.ADD_NO_CODE, out)
        self.assertTrue(self.connector.accounts.login["run"].alive())

    # ── review of #6952: one change at a time on this Mac, and one sign-in per keep ──
    @property
    def data(self):
        return Path(self.tmp.name) / "app-data"

    def lose_posts(self):
        """While `tried.losing`, a keep card's delivery answer is lost; returns what was tried and how many
        sign-ins were started."""
        acc = self.connector.accounts
        class Tried(list):
            losing = True
        tried, started, post, signin = Tried(), [], acc.post, acc.signin

        def lossy(room, built, key="", edit="", below=False):
            if key.startswith("agy-keep"):
                tried.append((key, json.dumps(built[1], sort_keys=True)))
                if tried.losing:
                    return False
            return post(room, built, key=key, edit=edit, below=below)

        def counted(*a, **k):
            started.append(1)
            return signin(*a, **k)
        acc.post, acc.signin = lossy, counted
        return tried, started

    def add_reply(self):
        (card,) = self.posted("$card1")
        return next(i for i in account_switch.menu_items(card) if i["label"] == account_switch.ADD_ITEM)["reply"]

    def look(self):
        self.asks += 1
        self.dm("task-look%d" % self.asks, "hello")
        self.serve()

    def test_a_card_whose_delivery_answer_was_lost_is_sent_again_and_the_sign_in_is_not_restarted(self):
        self.app(ALICE)
        self.confirm()
        tried, started = self.lose_posts()
        self.answer(ok=True, label=ALICE, verified=False)
        acc = self.connector.accounts
        run, nonce = acc.login["run"], acc.login["nonce"]
        self.assertTrue(acc.switch_waiting().get("started"), "the receipt is kept until its card is delivered")
        self.look()
        lost = len(tried)
        self.assertGreaterEqual(lost, 2)
        tried.losing = False
        self.look()
        self.assertEqual(len(started), 1, "one sign-in, however often its card is sent")
        self.assertEqual(len(tried), lost + 1)
        self.assertEqual(len(set(tried)), 1, "the same card under the same delivery key every time")
        self.assertTrue(tried[0][0].startswith("agy-keep:"))
        self.assertIs(acc.login["run"], run)
        self.assertEqual(acc.login["nonce"], nonce)
        self.assertTrue(run.alive())
        self.assertEqual(acc.switch_waiting(), {}, "delivered: the keep is over")
        (card,) = [c for c in self.posted("$card4") if c.get("input")]
        # And that one card's box still signs in.
        self.submit("task-code", card, self.sealed(card, GOOD))
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.ADD_DONE])

    def test_a_sign_in_that_ended_before_its_card_arrived_is_said_once_and_needs_a_new_tap(self):
        for how in ("out of time", "restarted"):
            self.app(ALICE)
            self.confirm()
            tried, started = self.lose_posts()
            self.answer(ok=True, label=ALICE, verified=False)
            acc = self.connector.accounts
            run = acc.login["run"]
            if how == "out of time":
                run.started -= agy_signin.WAIT_S + 1
            else:                                   # the connector came back with nothing in memory
                acc.end_sign_in()
                acc.held = None
            tried.losing = False
            self.look()
            self.look()
            self.assertTrue(tried[-1][0].startswith("agy-keep-ended:"), "its own delivery key: " + how)
            self.assertEqual(len(started), 1, how)
            self.assertFalse(run.alive(), how)
            self.assertIsNone(acc.login, how)
            self.assertEqual([c["text"] for c in self.posted("$card4")], [agy_account.ADD_EXPIRED], how)
            self.assertEqual(acc.switch_waiting(), {}, how)
            self.assertIsNone(self.request(), how)
            self.assertIsNone(acc.change, "the Mac-wide lock is let go: " + how)
            self.tearDown()
            self.setUp()
            self.asks = 0

    def test_while_one_agent_changes_the_account_another_on_this_mac_is_told_to_wait(self):
        self.app(ALICE)
        other = desktop_accounts.agy_change_lock([self.data])      # another agent's connector, mid change
        self.assertIsNotNone(other)
        self.dm("task-ask", "/account")
        self.serve()
        self.tap("task-add", self.add_reply(), "$card1")
        self.posted("$card2")
        self.tap("task-addok", agy_account.ADD_OK_LABEL, "$card2")
        self.assertEqual([c["text"] for c in self.posted("$card3")][-1:], [agy_account.ADD_ELSEWHERE])
        self.assertIsNone(self.request(), "nothing is asked of the app")
        self.assertIsNone(self.connector.accounts.login)
        os.close(other)

    def test_the_lock_is_held_from_the_yes_to_the_new_accounts_listing(self):
        self.app(ALICE)
        card = self.sign_in_card()
        self.assertIsNone(desktop_accounts.agy_change_lock([self.data]), "held while the sign-in waits")
        self.submit("task-code", card, self.sealed(card, GOOD))
        self.assertIsNone(desktop_accounts.agy_change_lock([self.data]), "and while the app lists the new account")
        self.answer(ok=True, label=BOB, verified=False)
        lock = self.data / "accounts" / desktop_accounts.AGY_CHANGE_LOCK
        self.assertEqual(lock.read_text(), "", "the holder's name is cleared when the lock is let go")
        free = desktop_accounts.agy_change_lock([self.data], "@next:s.example")
        self.assertIsNotNone(free, "let go once the change is over")
        self.assertEqual(json.loads(lock.read_text()), {"agent": "@next:s.example"})
        desktop_accounts.agy_change_unlock(free)
        self.assertEqual(lock.read_text(), "")
        desktop_accounts.agy_change_unlock(free)        # a descriptor already closed is not an error
        with self.assertRaises(OSError):
            desktop_accounts.agy_change_lock([self.data / "nowhere"])

    def test_a_key_a_killed_connector_left_behind_is_deleted_on_the_next_look(self):
        self.app(ALICE)
        self.dm("task-ask", "/account")
        self.serve()
        left = self.state / agy_account.SEAL_FILE
        left.write_bytes(b"k" * 32)                 # as a connector killed mid sign-in leaves it
        claim = self.state / (agy_account.SEAL_FILE + ".taken-4242-0a1b2c3d4e5f")
        claim.write_bytes(b"k" * 32)                # and one killed between claiming the key and reading it
        other = self.state / "agy-sign-in.sealed-note"
        other.write_text("not a key")
        (self.state / account_request.CONSUMER).touch()
        self.look()
        self.assertFalse(left.exists())
        self.assertFalse(claim.exists(), "a claimed key opens the sealed code as well: it goes too")
        self.assertTrue(other.exists(), "nothing else is touched")
        # A sign-in that is running keeps its key.
        self.tearDown()
        self.setUp()
        self.asks = 0
        self.app(ALICE)
        self.sign_in_card()
        self.look()
        self.assertTrue((self.state / agy_account.SEAL_FILE).exists())

    def test_a_switch_is_refused_while_this_agents_own_add_account_waits_for_its_code(self):
        # Review of #6952: the keep's receipt is consumed, the Add card waits, and a switch could still be queued.
        self.app(ALICE, BOB)
        self.sign_in_card()
        acc = self.connector.accounts
        self.assertIsNone(self.request())
        self.assertTrue(acc.login["run"].alive())
        key = next(k for k, e in desktop_accounts.agy_saved([self.data]).items() if e == BOB)
        said = []
        with mock.patch.object(acc, "offered", lambda *a: True), \
                mock.patch.object(acc, "say", lambda room, built, result_file, edit="": said.append(built[1]["text"])):
            out = acc.switch_all(key, {"channel_id": tc.DM}, "unused")
        self.assertEqual((out, said), ("account-busy", [agy_account.SWITCH_BUSY]))
        self.assertIsNone(self.request(), "no switch request is written")
        self.assertEqual(acc.switch_waiting(), {})
        self.assertTrue(acc.login["run"].alive(), "and the sign-in still waits")

    def test_the_lock_names_the_agent_that_holds_it(self):
        self.app(ALICE)
        self.sign_in_card()
        lock = self.data / "accounts" / desktop_accounts.AGY_CHANGE_LOCK
        # The keep was answered and its card shown: the sign-in waits, and no request is delegated now.
        self.assertEqual(json.loads(lock.read_text()), {"agent": self.connector.accounts.agent_id})

    def test_the_lock_names_only_the_one_request_this_hold_of_it_delegates(self):
        # Review of #6952: the app's permission is tied to this hold of the lock, not to the agent's name.
        self.app(ALICE)
        asked = self.confirm()
        lock = self.data / "accounts" / desktop_accounts.AGY_CHANGE_LOCK
        acc = self.connector.accounts
        self.assertEqual(json.loads(lock.read_text()), {"agent": acc.agent_id, "nonce": asked["nonce"]})
        self.answer(ok=True, label=ALICE, verified=False)
        self.assertEqual(json.loads(lock.read_text()), {"agent": acc.agent_id}, "answered: nothing is delegated")
        card = next(c for c in self.posted("$card4") if c.get("input"))
        self.submit("task-code", card, self.sealed(card, GOOD))
        after = self.request()
        self.assertEqual(json.loads(lock.read_text()), {"agent": acc.agent_id, "nonce": after["nonce"]})
        self.assertNotEqual(after["nonce"], asked["nonce"], "each request has its own")
        self.answer(ok=True, label=BOB, verified=False)
        self.assertEqual(lock.read_text(), "", "let go: neither a name nor a request is left")
        # Not holding the lock, naming a request writes nothing.
        acc.delegate("11111111-1111-4111-8111-111111111111")
        self.assertEqual(lock.read_text(), "")

    def test_without_a_lock_nothing_is_started(self):
        self.app(ALICE)
        self.dm("task-ask", "/account")
        self.serve()
        self.tap("task-add", self.add_reply(), "$card1")
        self.posted("$card2")
        with mock.patch.object(desktop_accounts, "agy_change_lock", side_effect=OSError("read-only")):
            self.tap("task-addok", agy_account.ADD_OK_LABEL, "$card2")
        self.assertEqual([c["text"] for c in self.posted("$card3")][-1:], [agy_account.ADD_NOT_STARTED % agy_account.ADD_NO_LOCK])
        self.assertIsNone(self.request())

    def test_an_account_changed_on_the_computer_during_the_sign_in_ends_it_before_agy_gets_the_code(self):
        self.app(ALICE)
        card = self.sign_in_card()
        run = self.connector.accounts.login["run"]
        # The app switched agy's sign-in (its list's `active_at` moves) while the owner was on Google's page.
        (self.data / "accounts" / "agy-signin.json").write_text(json.dumps({"emails": [ALICE, BOB], "active_at": 1234.5}))
        given = []
        with mock.patch.object(type(run), "give", lambda self_, code, **k: given.append(code) or True):
            self.submit("task-code", card, self.sealed(card, GOOD))
        self.assertEqual(given, [], "agy was never given the code, so it replaced nothing")
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.ADD_CHANGED])
        self.assertFalse(run.alive())
        self.assertIsNone(self.request(), "and the app is not asked to list anything")
        free = desktop_accounts.agy_change_lock([self.data])
        self.assertIsNotNone(free)
        os.close(free)

    def test_a_sign_in_agy_refuses_changes_nothing(self):
        self.app(ALICE)
        card = self.sign_in_card()
        self.submit("task-bad", card, self.sealed(card, "4/0Awrong-code-00000000"))
        self.assertIn(agy_account.ADD_FAILED, [c["text"] for c in self.posted("$card5")])
        self.assertIsNone(self.connector.accounts.login)
        self.assertIsNone(self.request())

    def test_without_an_app_that_keeps_the_account_in_use_nothing_is_started(self):
        self.app(ALICE, keep=False)
        self.dm("task-ask", "/account")
        self.serve()
        (card,) = self.posted("$card1")
        add = next(i for i in account_switch.menu_items(card) if i["label"] == account_switch.ADD_ITEM)
        self.assertEqual(add["command"], "card:account:agent:switch", "the sign-in is on the computer, as before")
        # The app could not keep it: no sign-in, and said so.
        self.tearDown()
        self.setUp()
        self.asks = 0
        self.app(ALICE)
        self.confirm()
        self.answer(ok=False, error="could not update the Keychain")
        self.assertIn(agy_account.ADD_NOT_KEPT % "could not update the Keychain", [c["text"] for c in self.posted("$card4")])
        self.assertIsNone(self.connector.accounts.login)
        # Nobody picked the request up: taken back.
        self.tearDown()
        self.setUp()
        self.asks = 0
        self.app(ALICE)
        self.confirm()
        accounts = self.connector.accounts
        self.assertEqual(accounts.tick(now=time.time() + agy_account.SWITCH_UNCLAIMED_S + 1), agy_account.ADD_UNCLAIMED)
        self.assertIsNone(self.request())
        self.assertIsNone(accounts.login)

    def test_a_page_that_is_not_googles_or_a_sign_in_nobody_finishes_is_ended(self):
        self.app(ALICE, script="echo 'https://accounts.google.com.evil.example/o/oauth2/auth?x=1 '; sleep 30")
        with mock.patch.object(agy_signin, "LINK_WAIT_S", 1.0):
            self.confirm()
            self.answer(ok=True, label=ALICE, verified=False)
        texts = [c["text"] for c in self.posted("$card4")]
        self.assertTrue(any("gave no Google sign-in page" in t for t in texts), texts)
        self.assertIsNone(self.connector.accounts.login)
        self.assertFalse((self.state / agy_account.SEAL_FILE).exists())
        # In time, then not: the sign-in is ended and said so once.
        self.tearDown()
        self.setUp()
        self.asks = 0
        self.app(ALICE)
        self.sign_in_card()
        accounts = self.connector.accounts
        run = accounts.login["run"]
        run.started -= agy_signin.WAIT_S + 5
        accounts.tick()
        self.assertFalse(run.alive())
        self.assertIsNone(accounts.login)
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.ADD_EXPIRED])
        accounts.tick()
        self.assertEqual(self.posted("$card6"), [])

    def test_the_stand_in_runner_takes_only_googles_page_and_one_line_codes(self):
        for link, ok in (("https://accounts.google.com/o/oauth2/auth?a=1", True),
                         ("http://accounts.google.com/o/oauth2/auth", False),
                         ("https://accounts.google.com.evil.example/o/oauth2/x", False),
                         ("https://user@accounts.google.com/o/oauth2/x", False),
                         ("https://accounts.google.com:8443/o/oauth2/x", False),
                         ("https://accounts.google.com/other", False), ("https://[bad", False)):
            self.assertIs(agy_signin.page_ok(link), ok, link)
        self.assertEqual(agy_signin.login_argv(["/x/agy", "acp", "--stdio"]), ["/x/agy", "acp", "--login"])
        for argv in ([], ["/x/agy"], ["/x/agy", "chat"], None):
            with self.assertRaises(agy_signin.Refused):
                agy_signin.login_argv(argv)
        with self.assertRaises(agy_signin.Refused):
            agy_signin.SignIn(["/nonexistent/agy", "acp", "--login"])
        run = agy_signin.SignIn(["/bin/sh", "-c", STAND_IN])
        self.assertFalse(run.give("two words"), "never typed: a code is one line with no spaces")
        self.assertFalse(run.alive())
        run.end()       # twice is safe
        self.assertFalse(agy_signin.SignIn(["/bin/sh", "-c", STAND_IN]).give("4/0Aé"))


class RefusalsAndFailures(AddAccountTest):
    """Each way the add can be refused, or a step of it fail, says so and leaves nothing half-done."""

    def ready(self):
        self.app(ALICE, BOB)
        self.dm("task-ask", "/account")
        self.serve()
        acc = self.connector.accounts
        said, logged = [], []
        acc.say = lambda room, built, result_file, edit="": said.append(built[1]["text"])
        acc.publish = lambda result_file, body: said.append(body.strip())
        acc.log = lambda *words: logged.append(" ".join(str(w) for w in words))
        return acc, said, logged

    SENT = {"channel_id": tc.DM, "access_tier": "owner", "user_id": "@alice:s.space", "channel_kind": "dm"}

    def test_add_account_refuses_before_anything_is_asked_of_the_app(self):
        acc, said, logged = self.ready()
        with mock.patch.object(acc, "offered", lambda *a: False):
            self.assertEqual(acc.add_account(agy_account.ADD, self.SENT, "r"), "account-unknown")
        with mock.patch.object(acc, "offered", lambda *a: True), mock.patch.object(acc, "adds", lambda: False):
            self.assertEqual(acc.add_account(agy_account.ADD_OK, self.SENT, "r"), "account-switch-where")
            self.assertIn("Never send a sign-in code in this chat", said[-1])
        with mock.patch.object(acc, "offered", lambda *a: True), mock.patch.object(acc, "busy", lambda: True):
            self.assertEqual(acc.add_account(agy_account.ADD_OK, self.SENT, "r"), "account-busy")
            self.assertEqual(said[-1], agy_account.SWITCH_BUSY)
        # The request for the app cannot be written: said, and the Mac-wide lock is let go again.
        with mock.patch.object(acc, "offered", lambda *a: True), \
                mock.patch.object(account_request, "write_keep", side_effect=OSError("disk full")):
            self.assertEqual(acc.add_account(agy_account.ADD_OK, self.SENT, "r"), "account-not-asked")
        self.assertIn("the request for the app could not be written", said[-1])
        self.assertIn("keep request not written: OSError", logged)
        self.assertIsNone(acc.change)
        self.assertIsNone(self.request())
        # An agent whose Antigravity command is not one a sign-in can be run with: not offered.
        with mock.patch.object(agy_signin, "login_argv", side_effect=agy_signin.Refused("not agy")):
            self.assertFalse(acc.adds())
        # A marker that cannot be read: the item is not offered at all.
        with mock.patch.object(account_request, "consumer_keeps", side_effect=RuntimeError("unreadable")):
            self.assertFalse(acc.adds())
        self.assertIn("add account not checked: RuntimeError", logged)
        (self.state / account_request.CONSUMER).write_text("{not json")
        self.assertFalse(account_request.consumer_keeps(self.state, "antigravity"))
        # A code from anyone but the owner in their own DM is not a tap on this card.
        self.assertEqual(acc.code_tapped("code.0123456789abcdef", {"channel_id": tc.DM, "access_tier": "guest"}, "r"),
                         "account-unknown")

    def test_a_switch_waits_while_another_agent_changes_the_account(self):
        acc, said, _ = self.ready()
        key = next(k for k, e in desktop_accounts.agy_saved([self.data]).items() if e == BOB)
        other = desktop_accounts.agy_change_lock([self.data], "@other:s.example")
        with mock.patch.object(acc, "offered", lambda *a: True):
            self.assertEqual(acc.switch_all(key, self.SENT, "r"), "account-busy")
        self.assertEqual(said[-1], agy_account.ADD_ELSEWHERE)
        self.assertIsNone(self.request())
        desktop_accounts.agy_change_unlock(other)

    def test_the_lock_helpers_fail_closed(self):
        acc, _, logged = self.ready()
        self.assertEqual(acc.hold_change(), "")
        self.assertEqual(acc.hold_change(), "", "held already: the same hold")
        with mock.patch.object(desktop_accounts, "agy_change_delegate", side_effect=OSError("read-only")):
            acc.keep_switch({})
        self.assertIn("lock not updated: OSError", logged)
        acc.settle()
        self.assertIsNone(acc.change)
        with mock.patch.object(desktop_accounts, "agy_switch_marker", side_effect=RuntimeError("unreadable")):
            self.assertEqual(acc.switch_mark(), "?", "an unreadable list is its own answer, never 'unchanged'")
        import fcntl
        with mock.patch.object(fcntl, "flock", side_effect=OSError("not supported")), self.assertRaises(OSError):
            desktop_accounts.agy_change_lock([self.data])
        with mock.patch.object(os, "pwrite", side_effect=OSError("disk full")), self.assertRaises(OSError):
            desktop_accounts.agy_change_lock([self.data], "@a:s.example")
        free = desktop_accounts.agy_change_lock([self.data])
        self.assertIsNotNone(free, "neither failure left the lock held")
        desktop_accounts.agy_change_unlock(free)

    def test_the_apps_answer_to_a_keep_is_said_for_each_way_it_can_end(self):
        acc, _, _ = self.ready()
        posted = []
        acc.post = lambda room, built, key="", edit="", below=False: posted.append(built[1]["text"]) or True
        nonce = "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f"
        result = self.state / (account_request.RESULT % nonce)
        # After the sign-in, the app answers without naming an account: said as not yet confirmed.
        result.write_text(json.dumps({"v": 2, "nonce": nonce, "ok": True, "label": "", "verified": False}))
        rec = {"nonce": nonce, "op": "keep", "stage": "after", "room": tc.DM, "edit": "", "at": time.time()}
        self.assertEqual(acc.keep_tick(rec, time.time()), agy_account.ADDED_UNLISTED)
        # Claimed by the app and never answered: given up on, before a sign-in and after one.
        for stage, text in (("before", agy_account.ADD_UNCLAIMED), ("after", agy_account.ADDED_UNLISTED)):
            claimed = self.state / (account_request.CLAIMED % nonce)
            claimed.write_text("{}")
            rec = {"nonce": nonce, "op": "keep", "stage": stage, "room": tc.DM, "edit": "", "at": 0.0}
            self.assertEqual(acc.keep_tick(rec, agy_account.SWITCH_GIVE_UP_S + 1.0), text)
            self.assertFalse(claimed.exists(), "its claim no longer holds later requests back")

    def test_a_sign_in_whose_key_or_record_cannot_be_written(self):
        acc, _, logged = self.ready()
        ended = []

        class Run:
            link = LINK

            def alive(self):
                return not ended

            def expired(self):
                return False

            def end(self):
                ended.append(1)
        acc.signin = lambda argv, env=None: Run()
        with mock.patch.object(card_seal, "new_key", side_effect=OSError("read-only")):
            built = acc.start_sign_in(tc.DM)
        self.assertIn("this sign-in's key could not be made", built[1]["text"])
        self.assertEqual(ended, [1], "the sign-in that was started is ended")
        self.assertIsNone(acc.login)
        self.assertIn("sign-in key not made: OSError", logged)
        # The card is made, but that a sign-in was started cannot be recorded: still one sign-in, and said in the log.
        ended.clear()
        rec = {"nonce": "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f", "op": "keep", "stage": "before", "room": tc.DM}
        with mock.patch.object(acc, "keep_switch", side_effect=OSError("read-only")):
            card = acc.sign_in_card(rec, tc.DM)
        self.assertTrue(card[1].get("input"))
        self.assertIn("sign-in start not recorded: OSError", logged)
        self.assertIs(acc.sign_in_card(rec, tc.DM), card, "sent again as it is")
        acc.end_sign_in()

    def test_the_runner_ends_cleanly_whatever_the_process_does(self):
        agy_signin._own_terminal()      # outside a new session it is refused, and that is not an error
        # A process that exits without a page, and one that closes its terminal: no sign-in, nothing left.
        for script in ("exit 3", "exec 0<&- 1>&- 2>&-; sleep 1"):
            with self.assertRaises(agy_signin.Refused):
                agy_signin.SignIn(["/bin/sh", "-c", script], link_wait_s=3)
        gone = agy_signin.SignIn(["/bin/sh", "-c", STAND_IN])
        os.close(gone.master)           # its terminal is gone: read as closed, never as "nothing yet"
        self.assertIsNone(gone._read(0.1))
        with self.assertRaises(agy_signin.Refused):
            gone._read_link(1.0)
        gone.master = None
        gone.end()
        run = agy_signin.SignIn(["/bin/sh", "-c", STAND_IN])
        with mock.patch.object(os, "write", side_effect=OSError("closed")):
            self.assertFalse(run.give(GOOD), "a terminal that cannot be written is no sign-in")
        self.assertFalse(run.alive())

        class Stuck:
            """A process that ignores every signal and whose calls fail."""
            def poll(self):
                return None

            def terminate(self):
                raise OSError("gone")

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("agy", timeout)

            def kill(self):
                raise OSError("gone")
        left = agy_signin.SignIn.__new__(agy_signin.SignIn)
        left.proc, left.master = Stuck(), os.open(os.devnull, os.O_RDONLY)
        os.close(left.master)           # closed under it: the close fails, and that is not an error either
        left.end()
        self.assertIsNone(left.master)


class RemoveAccount(unittest.TestCase):
    """Removing a remembered Google account from the card: asked first, said for every Antigravity agent on
    the Mac, only what the card said is asked of the app, and only what the app answers is said."""
    setUp, tearDown, fake_clear = tc.AccountCardTest.setUp, tc.AccountCardTest.tearDown, tc.AccountCardTest.fake_clear
    serve, dm = tc.AccountCardTest.serve, tc.AccountCardTest.dm
    app, posted, tap, request, answer = (AddAccountTest.app, AddAccountTest.posted, AddAccountTest.tap,
                                         AddAccountTest.request, AddAccountTest.answer)
    state, data = AddAccountTest.state, AddAccountTest.data
    asks = 0

    def removes(self, on=True):
        marker = {"v": 2, "runtimes": ["antigravity"], "keep": ["antigravity"], "at": int(time.time())}
        (self.state / account_request.CONSUMER).write_text(json.dumps(dict(marker, remove=["antigravity"]) if on else marker))

    def card(self, in_use=""):
        """/account with the app removing accounts; `in_use`: the account agy last answered with."""
        self.dm("task-ask", "/account")
        self.serve()
        self.posted("$warm")
        if in_use:
            self.connector.accounts.keep(account=account_switch.masked(in_use))
        self.dm("task-ask2", "/account")
        self.serve()
        (card,) = self.posted("$card1")
        return card

    def asked_to_remove(self, email, in_use=""):
        self.app(ALICE, BOB)
        self.removes()
        card = self.card(in_use)
        self.assertEqual(account_switch.menu_items(card)[-1]["label"], account_switch.REMOVE_ITEM)
        self.tap("task-rm", account_switch.REMOVE_WORDS, "$card1")
        (which,) = self.posted("$card2")
        self.assertEqual(which["text"], agy_account.REMOVE_WHICH)
        self.tap("task-rm-one", account_switch.remove_words(email), "$card2")
        (confirm,) = self.posted("$card3")
        self.assertEqual([b["label"] for b in confirm["buttons"]], ["Remove", "Cancel"])
        self.assertIsNone(self.request(), "nothing is asked of the app before Remove")
        return confirm

    def removal(self):
        self.tap("task-rm-ok", "Remove", "$card3")
        (waiting,) = self.posted("$card4")
        self.assertIn("Removing", waiting["text"])
        return self.request()

    def test_the_menu_offers_remove_only_where_the_app_removes_antigravity_accounts(self):
        self.app(ALICE, BOB)
        self.removes(on=False)
        self.assertNotIn(account_switch.REMOVE_ITEM, [i["label"] for i in account_switch.menu_items(self.card())])
        acc = self.connector.accounts
        self.removes()
        self.assertTrue(acc.removes())
        with mock.patch.object(account_request, "consumer_removes", side_effect=RuntimeError("unreadable")):
            self.assertFalse(acc.removes(), "a marker that cannot be checked offers nothing")

    def test_removing_an_account_not_in_use_only_forgets_it(self):
        confirm = self.asked_to_remove(BOB, in_use=ALICE)
        self.assertIn("It is not the account in use", confirm["text"])
        req = self.removal()
        self.assertEqual((req["v"], req["op"], req["key"], req["then"]), (3, "remove", desktop_accounts.saved_key(BOB.lower()), None))
        self.assertNotIn("signs_out", req)
        lock = self.data / "accounts" / desktop_accounts.AGY_CHANGE_LOCK
        self.assertEqual(json.loads(lock.read_text())["nonce"], req["nonce"], "the one request the lock delegates")
        self.answer(ok=True, label=BOB, verified=False)
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.REMOVED % BOB])
        self.assertEqual(lock.read_text(), "", "and the lock is let go")
        self.assertEqual(self.connector.accounts.record()["account"], account_switch.masked(ALICE), "still on Alice")

    def test_removing_the_account_in_use_says_every_agent_moves_and_asks(self):
        confirm = self.asked_to_remove(ALICE, in_use=ALICE)
        self.assertEqual(confirm["text"], agy_account.REMOVE_MOVES % (ALICE, BOB))
        self.assertIn("Every Antigravity agent on this Mac", confirm["text"])
        req = self.removal()
        self.assertEqual((req["key"], req["then"]), (desktop_accounts.saved_key(ALICE.lower()), desktop_accounts.saved_key(BOB.lower())))
        self.answer(ok=True, label=ALICE, verified=False)
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.REMOVED_MOVED % (ALICE, BOB)])
        self.assertEqual(self.connector.accounts.record()["account"], account_switch.masked(BOB))

    def test_removing_the_only_account_in_use_says_every_agent_is_signed_out(self):
        self.app(ALICE)
        self.removes()
        self.card(ALICE)
        self.tap("task-rm", account_switch.REMOVE_WORDS, "$card1")
        self.posted("$card2")
        self.tap("task-rm-one", account_switch.remove_words(ALICE), "$card2")
        (confirm,) = self.posted("$card3")
        self.assertEqual(confirm["text"], agy_account.REMOVE_STOPS % ALICE)
        req = self.removal()
        self.assertEqual((req["then"], req["signs_out"]), (None, True))
        self.answer(ok=True, label=ALICE, verified=False)
        self.assertEqual([c["text"] for c in self.posted("$card5")], [agy_account.REMOVED_STOPPED % ALICE])
        self.assertEqual(self.connector.accounts.record()["account"], "")

    def test_cancel_and_a_changed_account_ask_nothing_of_the_app(self):
        self.asked_to_remove(BOB, in_use=ALICE)
        self.tap("task-keep", "Cancel", "$card3")
        self.assertIn(agy_account.REMOVE_KEPT.split("%")[0].strip(), self.posted("$card4")[0]["text"])
        self.assertIsNone(self.request())
        # The card said "not in use"; it is the one in use by the time of "Remove".
        self.tearDown()
        self.setUp()
        self.asked_to_remove(BOB, in_use=ALICE)
        self.connector.accounts.keep(account=account_switch.masked(BOB))
        self.tap("task-rm-ok", "Remove", "$card3")
        self.assertEqual([c["text"] for c in self.posted("$card4")], [agy_account.REMOVE_CHANGED])
        self.assertIsNone(self.request())

    def test_what_the_app_answers_is_said_and_a_refusal_claims_nothing(self):
        self.asked_to_remove(BOB, in_use=ALICE)
        self.removal()
        self.answer(ok=False, error="the account in use changed since that card; nothing was removed.")
        (said,) = self.posted("$card5")
        self.assertEqual(said["text"], agy_account.REMOVE_REFUSED % (BOB, "the account in use changed since that card; nothing was removed"))
        self.assertNotIn("Removed", said["text"])
        acc = self.connector.accounts
        posted = []
        acc.post = lambda room, built, key="", edit="", below=False: posted.append(built[1]["text"]) or True
        nonce = "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f"
        rec = {"nonce": nonce, "email": BOB, "room": tc.DM, "edit": "", "at": 0.0, "remove": "other", "then": ""}
        (self.state / (account_request.RESULT % nonce)).write_text(json.dumps({"v": 2, "nonce": nonce, "unknown": True}))
        self.assertEqual(acc.remove_tick(rec, 1.0), agy_account.REMOVE_UNTOLD % BOB)
        # Claimed and never answered: given up on, its claim no longer holding later requests back.
        claimed = self.state / (account_request.CLAIMED % nonce)
        claimed.write_text("{}")
        self.assertEqual(acc.remove_tick(rec, agy_account.SWITCH_GIVE_UP_S + 1.0), agy_account.REMOVE_UNTOLD % BOB)
        self.assertFalse(claimed.exists())
        # Never picked up: withdrawn and said, nothing removed.
        account_request.write_removal(self.state, desktop_accounts.saved_key(BOB.lower()), None, nonce, 0.0)
        self.assertEqual(acc.remove_tick(rec, agy_account.SWITCH_UNCLAIMED_S + 1.0), agy_account.REMOVE_UNCLAIMED)
        self.assertIsNone(self.request())
        self.assertEqual(acc.remove_tick(dict(rec, at=time.time()), time.time()), "", "still waiting: nothing is said")

    def test_a_removal_waits_for_other_changes_and_a_request_that_cannot_be_written_is_said(self):
        self.asked_to_remove(BOB, in_use=ALICE)
        other = desktop_accounts.agy_change_lock([self.data], "@other:s.example")
        self.tap("task-rm-ok", "Remove", "$card3")
        self.assertEqual([c["text"] for c in self.posted("$card4")], [agy_account.ADD_ELSEWHERE])
        self.assertIsNone(self.request())
        desktop_accounts.agy_change_unlock(other)
        acc = self.connector.accounts
        said = []
        acc.say = lambda room, built, result_file, edit="": said.append(built[1]["text"])
        acc.publish = lambda result_file, body: said.append(body.strip())
        sent = {"channel_id": tc.DM}
        ok = account_switch.RM_OK + desktop_accounts.saved_key(BOB.lower())
        with mock.patch.object(acc, "offered", lambda *a: True):
            with mock.patch.object(acc, "busy", lambda: True):
                self.assertEqual(acc.remove_saved(ok, sent, "r"), "account-busy")
            with mock.patch.object(account_request, "write_request", side_effect=OSError("disk full")):
                self.assertEqual(acc.remove_saved(ok, sent, "r"), "account-not-asked")
            self.assertIn("could not be written", said[-1])
            self.assertIsNone(acc.change, "the lock is let go")
            self.assertEqual(acc.remove_saved(account_switch.RM_OK + "0" * 16, sent, "r"), "account-not-saved")
            self.removes(on=False)
            self.assertEqual(acc.remove_saved(account_switch.REMOVE, sent, "r"), "account-remove-none")
        self.assertEqual(acc.remove_saved(account_switch.REMOVE, sent, "r"), "account-unknown", "not a card of this agent's")


if __name__ == "__main__":
    unittest.main()
