#!/usr/bin/env python3
"""Adding a Google account to a local Antigravity agent from any device (adapters/antigravity/agy_account.py,
agy_signin.py): the card asks first, the app keeps the account in use, agy's own sign-in runs here, and its code
comes only through the card's sealed box.

Driven through the connector with a stand-in for `agy acp --login`; dummy codes and addresses only.

Run:
    python3 -m pytest -q packages/ag2-sparrow/tests/test_antigravity_add_account.py
"""
import json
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


if __name__ == "__main__":
    unittest.main()
