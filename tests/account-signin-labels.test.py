#!/usr/bin/env python3
"""A saved sign-in has one name, built in one place (skills/account-switch/scripts/signin_labels.py).

- The rule: the email alone (or "email · organisation") for an email saved once, exactly as before;
  "email · organisation" for every sign-in of an email saved more than once; " #N" when names are still
  alike. No two ids share a name, and an organisation's id is never shown.
- Every place that names a saved sign-in reads that one name: the account menu, the sentence naming the
  account in use, the "Account" row, the "Forget" menu, `status`, a switch's outcome, a worker's card.
- An id is the store key, so a pick of one of two sign-ins under one email switches to exactly that one.

The Keychain, the Action call and the process launch are the account-card suite's fakes; no network.

Run: python3 tests/account-signin-labels.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import re
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)
del suite.ACCT_B["organizationName"]  # these tests are about a sign-in whose organisation is not known
acc, ac = suite.acc, suite.ac
labels, signins = acc.signin_labels, acc.signins

ORG_1, ORG_2 = "22222222-bbbb-4bbb-8bbb-222222222222", "55555555-eeee-4eee-8eee-555555555555"


def acct(email: str, org_id: str = ORG_1, org: str = "") -> dict:
    return {"accountUuid": "11111111-aaaa-4aaa-8aaa-111111111111", "emailAddress": email, "organizationUuid": org_id,
            **({"organizationName": org} if org else {})}


TEAM, OWN = acct("a@example.com", ORG_1, "Example Org"), acct("a@example.com", ORG_2, "a@example.com's Organization")
NAMELESS = acct("a@example.com", ORG_2)
OTHER = acct("b@example.com", ORG_1)


class Rule(unittest.TestCase):
    def test_one_sign_in_per_email_reads_as_before(self):
        own_b = acct("b@example.com", ORG_2, "b@example.com's Organization")
        self.assertEqual(labels.claude({"k1": TEAM, "k2": own_b}),
                         {"k1": "a@example.com · Example Org", "k2": "b@example.com"})
        self.assertEqual(labels.claude({"k1": OTHER}), {"k1": "b@example.com"})
        self.assertEqual(labels.claude({"k1": {"accountUuid": "u", "organizationUuid": "o"}}), {"k1": "Claude account"})

    def test_an_email_saved_twice_names_the_organisation_on_each(self):
        self.assertEqual(labels.claude({"k1": TEAM, "k2": OWN, "k3": OTHER}),
                         {"k1": "a@example.com · Example Org", "k2": "a@example.com · a@example.com's Organization",
                          "k3": "b@example.com"})

    def test_a_missing_organisation_name_still_reads_apart_and_never_as_an_id(self):
        got = labels.claude({"k1": TEAM, "k2": NAMELESS})
        self.assertEqual(got, {"k1": "a@example.com · Example Org", "k2": "a@example.com"})
        both = labels.claude({"k2": NAMELESS, "k1": acct("a@example.com", ORG_1)})
        self.assertEqual(both, {"k1": "a@example.com #1", "k2": "a@example.com #2"})
        same_name = labels.claude({"k1": TEAM, "k2": dict(TEAM, organizationUuid=ORG_2)})
        self.assertEqual(same_name, {"k1": "a@example.com · Example Org #1", "k2": "a@example.com · Example Org #2"})
        for shown in (got, both, same_name):
            self.assertNotIn("2222", json.dumps(shown))
            self.assertNotIn("5555", json.dumps(shown))

    def test_no_two_ids_ever_share_a_name(self):
        got = labels.unique({"k1": "x", "k2": "x", "k3": "x #1", "k4": "y"})
        self.assertEqual(len(set(got.values())), 4, got)
        self.assertEqual((got["k3"], got["k4"]), ("x #1", "y"))
        self.assertEqual(labels.unique({}), {})

    def test_the_number_is_found_at_the_end_only(self):
        self.assertEqual([labels.number_of(n) for n in ("a@example.com #12", "a@example.com", "#1 a@example.com")],
                         [" #12", "", ""])


class OnePlace(unittest.TestCase):
    """No second copy of the rule: the store and the card take their names from signin_labels."""

    def test_the_store_and_the_card_delegate(self):
        self.assertIs(signins.label_of, labels.one)
        scripts = ROOT / "skills" / "account-switch" / "scripts"
        for name in ("account_card.py", "claude_signins.py", "codex_signins.py", "limit_switch.py", "claude_add.py"):
            text = (scripts / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"""f["'][^"'\n]* #\{""", text), f"{name} numbers names itself")
            self.assertNotIn("'s Organization", text, f"{name} decides when an organisation is named")
        with mock.patch.object(labels, "unique", side_effect=lambda names: {k: "named by the rule" for k in names}):
            self.assertEqual(acc.shown_names([{"key": "k1", "label": "a@example.com (plus)"}]), {"k1": "named by the rule"})


class TwoOrganisations(suite.SelfRunBase):
    """One email signed in to two organisations, and a third account: in use is the team organisation."""

    def setUp(self):
        super().setUp()
        self.own = dict(suite.ACCT_A, organizationUuid=ORG_2, organizationName="alice@example.com's Organization")
        self.oauth_own = {"accessToken": suite.SECRET_C, "refreshToken": suite.SECRET_C + "-r",
                          "expiresAt": suite.FAR + 2, "scopes": ["user:inference"]}
        self.post()                                                        # A (Acme) saved
        self.sign_in(self.own, self.oauth_own)
        self.post()                                                        # A (own organisation) saved
        self.sign_in(suite.ACCT_B, suite.OAUTH_B)
        self.post()                                                        # B saved
        self.sign_in(suite.ACCT_A, suite.OAUTH_A)                          # back on A (Acme)
        self.auth_follows_folder = True
        self.ka, self.kown, self.kb = (signins.account_digest(a) for a in (suite.ACCT_A, self.own, suite.ACCT_B))
        self.team_name, self.own_name = "alice@example.com · Acme", "alice@example.com · alice@example.com's Organization"

    def card(self):
        self.post()
        return self.fake.cards()[-1]

    def test_the_menu_has_a_line_per_sign_in_and_marks_the_one_in_use(self):
        card = self.card()
        menu = suite.account_menu(card)
        self.assertEqual([(i["label"], i.get("disabled", False)) for i in menu],
                         [(self.team_name + " (current)", True), (self.own_name, False), ("bob@work.io", False),
                          ("Add account…", False), ("Add API key…", False)])
        self.assertEqual(len({i["label"] for i in menu}), len(menu))
        self.assertEqual([i["command"] for i in menu[1:3]],
                         [f"card:account:core:{self.kown}", f"card:account:core:{self.kb}"])
        self.assertEqual(len({i["reply"] for i in menu}), len(menu), "two items share the words a tap sends")

    def test_every_place_on_the_card_gives_a_sign_in_the_same_name(self):
        card = self.card()
        rows = card["groups"][0]["rows"]
        self.assertIn(f"I'm using {self.team_name}.", card["text"])
        self.assertEqual(rows[0]["subtitle"], self.team_name)
        self.assertEqual((rows[2]["title"], rows[2]["subtitle"]), ("Saved", "3 on this computer"))
        self.assertEqual([i["label"] for i in rows[2]["actions"][0]["items"]],
                         ["Forget " + self.own_name, "Forget bob@work.io"])
        rc, out = self.run_(["status"])
        self.assertEqual(rc, 0)
        self.assertEqual({s["key"]: (s["label"], s["current"]) for s in out["saved"]},
                         {self.ka: (self.team_name, True), self.kown: (self.own_name, False),
                          self.kb: ("bob@work.io", False)})
        self.assertEqual(out["words"], f"I'm using {self.team_name}.")

    def test_a_pick_switches_to_exactly_the_sign_in_it_names(self):
        self.post()
        rc, out = self.tap("Use " + self.own_name, event=f"$card{len(self.fake.calls)}", source_message_id="$t1")
        self.assertEqual((rc, out["say"]), (0, f"Switched to {self.own_name}. Sessions follow on their next request."))
        self.assertEqual((self.live_oauth(), self.identity()), (self.oauth_own, self.own))
        card = self.fake.cards()[-1]
        self.assertEqual(suite.account_menu(card)[0]["label"], self.own_name + " (current)")
        self.assertIn(self.team_name, [i["label"] for i in suite.picks(card)])
        rc, out = self.tap("Use " + self.team_name, event=f"$card{len(self.fake.calls)}", source_message_id="$t2")
        self.assertEqual((rc, out["say"]), (0, f"Switched to {self.team_name}. Sessions follow on their next request."))
        self.assertEqual((self.live_oauth(), self.identity()), (suite.OAUTH_A, suite.ACCT_A))

    def test_a_sign_in_that_no_longer_works_is_named_the_same_in_the_note(self):
        data = json.loads((self.ws / "state" / "claude-signins.json").read_text())
        data["accounts"][self.kown]["dead"] = True
        (self.ws / "state" / "claude-signins.json").write_text(json.dumps(data))
        card = self.card()
        self.assertIn(acc.DEAD_NOTE.format(names=ac.md_escape(self.own_name), its="its"), card["text"])
        self.assertIn(self.own_name + acc.DEAD_TAG, [i["label"] for i in suite.account_menu(card)])


class Numbered(suite.SelfRunBase):
    """Two sign-ins under one email whose organisations have no name: numbered, the same number everywhere."""

    def setUp(self):
        super().setUp()
        self.first = suite.ACCT_B
        self.second = dict(suite.ACCT_B, organizationUuid="88888888-ffff-4fff-8fff-888888888888")
        self.sign_in(self.first, suite.OAUTH_B)
        self.post()
        self.sign_in(self.second, suite.OAUTH_A)
        self.auth_follows_folder = True
        self.k1, self.k2 = sorted(signins.account_digest(a) for a in (self.first, self.second))
        self.mine = signins.account_digest(self.second)
        self.name = {self.k1: "bob@work.io #1", self.k2: "bob@work.io #2"}

    def test_the_sentence_the_row_the_menus_and_status_use_the_numbered_name(self):
        self.post()
        card = self.fake.cards()[-1]
        mine, other = self.name[self.mine], self.name[self.k1 if self.mine == self.k2 else self.k2]
        self.assertIn(f"I'm using {ac.md_escape(mine)}.", card["text"])
        rows = card["groups"][0]["rows"]
        self.assertEqual(rows[0]["subtitle"], mine)
        self.assertEqual([i["label"] for i in suite.account_menu(card)[:2]], [mine + " (current)", other])
        self.assertIn("Forget " + other, [i["label"] for i in rows[2]["actions"][0]["items"]])
        rc, out = self.run_(["status"])
        self.assertEqual({s["key"]: s["label"] for s in out["saved"] if s["key"] in self.name}, self.name)
        self.assertNotIn("8888", json.dumps(card) + json.dumps(out))

    def test_a_switch_says_the_numbered_name(self):
        self.post()
        other = self.k1 if self.mine == self.k2 else self.k2
        rc, out = self.tap("Use " + self.name[other], event=f"$card{len(self.fake.calls)}", source_message_id="$t1")
        self.assertEqual((rc, out["say"]),
                         (0, f"Switched to {self.name[other]}. Sessions follow on their next request."))
        self.assertEqual(self.identity(), self.first)

    def test_a_cut_keeps_the_number(self):
        long_ = "x" * 90 + "@example.com #2"
        self.assertTrue(acc._fit(long_, labels.number_of(long_), acc.CURRENT_TAG).endswith(" #2" + acc.CURRENT_TAG))


class WorkerMenu(suite.SelfRunBase):
    def test_a_workers_menu_names_two_alike_sign_ins_apart(self):
        others = [{"key": "a" * 16, "label": "a@example.com"}, {"key": "b" * 16, "label": "a@example.com"}]
        cur = {"runtime": "claude", "signed_in": True, "shown": "b@example.com", "key": "c" * 16}
        with mock.patch.object(acc, "worker_shares", lambda ws: True), \
                mock.patch.object(acc, "worker_switches", lambda ws: True):
            _, card = acc.worker_card(self.ws, cur, others)
        items = card["groups"][0]["rows"][0]["actions"][0]["items"][1:]
        self.assertEqual([(i["label"], i["reply"]) for i in items],
                         [("a@example.com #1", "Use a@example.com #1"), ("a@example.com #2", "Use a@example.com #2")])
        self.assertEqual([i["command"] for i in items],
                         [f"card:account:core:switch-ask.{'a' * 16}", f"card:account:core:switch-ask.{'b' * 16}"])


class CodexSameEmail(suite.Base):
    """A Codex core: its saved copies keep an email only, so two workspaces under one email are numbered."""

    def test_two_saved_under_one_email_are_two_numbered_lines_with_their_own_ids(self):
        second = suite.auth("alice@example.com", "team", "acct-other", suite.SECRET_C)
        self.signed_in(suite.B)
        self.keep(suite.A)
        self.keep(second)
        keys = sorted(acc.identity(t)[0] for t in (suite.A, second))
        rc, out = self.post()
        self.assertEqual((rc, out["status"]), (0, "posted"))
        menu = suite.account_menu(self.fake.cards()[-1])
        self.assertEqual([i["label"] for i in menu[:3]],
                         ["bob@work.io (current)", "alice@example.com #1", "alice@example.com #2"])
        self.assertEqual(sorted(ac.parse_reply(i["command"]).verb for i in menu[1:3]), keys)
        self.assertEqual({ac.parse_reply(i["command"]).verb: i["label"] for i in menu[1:3]},
                         {keys[0]: "alice@example.com #1", keys[1]: "alice@example.com #2"})
        rc, out = self.run_(["status"])
        self.assertEqual(sorted(s["label"] for s in out["saved"]),
                         ["alice@example.com #1", "alice@example.com #2", "bob@work.io"])

    def test_one_saved_per_email_reads_as_before(self):
        self.signed_in(suite.A)
        self.keep(suite.B)
        self.post()
        self.assertEqual([i["label"] for i in suite.account_menu(self.fake.cards()[-1])],
                         ["alice@example.com (current)", "bob@work.io", "Add account…", "Add API key…"])


def cli(module, argv):
    """(exit code, the one JSON object) of a store's command line, as the desktop app calls it."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = module.main(argv)
    return rc, json.loads(out.getvalue())


class ListForTheDesktop(TwoOrganisations):
    """`claude_signins.py list`: what the desktop app's account menu reads."""

    def test_two_organisations_under_one_email_are_two_entries_with_their_own_names_and_ids(self):
        rc, out = cli(signins, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "list"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, {"ok": True, "current": self.ka, "saved": [
            {"key": self.ka, "label": self.team_name, "current": True, "dead": False,
             "email": "alice@example.com"},
            {"key": self.kown, "label": self.own_name, "current": False, "dead": False,
             "email": "alice@example.com"},
            {"key": self.kb, "label": "bob@work.io", "current": False, "dead": False,
             "email": "bob@work.io"}]})
        self.assertEqual(len({s["label"] for s in out["saved"]}), len({s["key"] for s in out["saved"]}))


class ListNumbered(Numbered):
    def test_sign_ins_no_name_tells_apart_are_numbered_in_the_list_too(self):
        self.post()
        rc, out = cli(signins, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "list"])
        self.assertEqual({s["key"]: s["label"] for s in out["saved"]}, self.name)


class CodexStore(suite.Base):
    """The Codex store keeps an email per sign-in: two workspaces of one email are numbered wherever it names them."""

    def setUp(self):
        super().setUp()
        self.xs = acc.codex_signins
        self.second = suite.auth("alice@example.com", "team", "acct-other", suite.SECRET_C)
        for text in (suite.A, self.second, suite.B):
            self.xs.save_current(self.ws, text)
        self.k1, self.k2 = sorted(self.xs.identity(t)[0] for t in (suite.A, self.second))
        self.kb = self.xs.identity(suite.B)[0]

    def test_the_list_the_desktop_reads_has_no_two_names_alike(self):
        self.signed_in(suite.B)
        rc, out = cli(self.xs, ["--workspace", str(self.ws), "list", "--auth-file", str(self.home / "auth.json")])
        self.assertEqual(rc, 0)
        self.assertEqual(out, {"ok": True, "saved": [
            {"key": self.k1, "label": "alice@example.com #1", "current": False},
            {"key": self.k2, "label": "alice@example.com #2", "current": False},
            {"key": self.kb, "label": "bob@work.io", "current": True}]})

    def test_use_and_forget_say_the_numbered_name_and_act_on_that_id(self):
        self.signed_in(suite.B)
        ok, words = self.xs.use_saved(self.ws, self.k2, self.home, homes=[])
        self.assertEqual((ok, words), (True, "Switched to alice@example.com #2."))
        self.assertEqual(self.xs.identity(self.live())[0], self.k2)
        ok, words = self.xs.forget(self.ws, self.k1, current_key=self.k2)
        self.assertEqual((ok, words), (True, "Forgot alice@example.com #1. It is no longer saved on this computer."))
        self.assertEqual([s["label"] for s in self.xs.saved(self.ws)], ["alice@example.com", "bob@work.io"])
        self.assertEqual(self.xs._index(self.ws)[self.k2]["label"], "alice@example.com", "a number is never kept")

    def test_one_saved_per_email_is_listed_as_before(self):
        self.xs.forget(self.ws, self.k2)
        self.assertEqual(self.xs.saved(self.ws, self.kb),
                         [{"key": self.k1, "label": "alice@example.com", "current": False},
                          {"key": self.kb, "label": "bob@work.io", "current": True}])


ORG_3 = "99999999-aaaa-4aaa-8aaa-999999999999"


def token(tag: str, n: int) -> dict:
    return {"accessToken": f"tok-SECRET-{tag}", "refreshToken": f"tok-SECRET-{tag}-r", "expiresAt": suite.FAR + n,
            "scopes": ["user:inference"]}


class Bracketed(suite.WorkerBase):
    """Organisations whose own names end in brackets, under one email: each name is shown whole, in every place."""

    def setUp(self):
        super().setUp()                                                    # on B, A (Acme) saved
        self.eu = dict(suite.ACCT_A, organizationUuid=ORG_2, organizationName="Acme (EU)")
        self.us = dict(suite.ACCT_A, organizationUuid=ORG_3, organizationName="Acme (US)")
        self.sign_in(self.eu, token("eu", 3))
        self.post()
        self.sign_in(self.us, token("us", 4))                              # in use: Acme (US)
        self.auth_follows_folder = True
        self.keu, self.kus = signins.account_digest(self.eu), signins.account_digest(self.us)
        self.n_eu, self.n_us = "alice@example.com · Acme (EU)", "alice@example.com · Acme (US)"

    def test_the_core_card_status_and_the_list_show_each_name_whole(self):
        self.post()
        card = self.fake.cards()[-1]
        rows = card["groups"][0]["rows"]
        self.assertEqual([i["label"] for i in suite.account_menu(card)[:4]],
                         [self.n_us + " (current)", "alice@example.com · Acme", self.n_eu, "bob@work.io"])
        self.assertIn(f"I'm using {ac.md_escape(self.n_us)}.", card["text"])
        self.assertEqual(rows[0]["subtitle"], self.n_us)
        self.assertEqual([i["label"] for i in rows[2]["actions"][0]["items"]],
                         ["Forget alice@example.com · Acme", "Forget " + self.n_eu, "Forget bob@work.io"])
        rc, out = self.run_(["status"])
        self.assertEqual({s["key"]: s["label"] for s in out["saved"] if s["key"] in (self.keu, self.kus)},
                         {self.keu: self.n_eu, self.kus: self.n_us})
        rc, listed = cli(signins, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "list"])
        self.assertEqual({s["key"]: s["label"] for s in listed["saved"] if s["key"] in (self.keu, self.kus)},
                         {self.keu: self.n_eu, self.kus: self.n_us})
        self.assertEqual(signins.label_for(self.ws, self.kus, self.us), self.n_us, "the limit switch's line")

    def test_a_pick_and_its_outcome_name_the_bracketed_organisation(self):
        self.post()
        rc, out = suite.SelfRunBase.tap(self, "Use " + self.n_eu, event=f"$card{len(self.fake.calls)}",
                                        source_message_id="$t1")
        self.assertEqual((rc, out["say"]), (0, f"Switched to {self.n_eu}. Sessions follow on their next request."))
        self.assertEqual(self.identity(), self.eu)

    def test_a_workers_card_and_its_confirmation_show_the_same_whole_names(self):
        self.post()                                                        # the core saves the sign-in in use
        card, eid = self.card()
        items = card["groups"][0]["rows"][0]["actions"][0]["items"]
        self.assertEqual([i["label"] for i in items],
                         [self.n_us + " (current)", "alice@example.com · Acme", self.n_eu, "bob@work.io"])
        rc, out = self.tap("Use " + self.n_eu, eid)
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        self.assertTrue(out["say"].startswith(acc.WORKER_ASK.format(label=self.n_eu)), out["say"])
        self.assertIn(f"workers included, will continue on {self.n_eu}. ", out["say"], "whole in what it approves too")
        self.assertIn(self.n_eu, self.fake.cards()[-1]["text"])


class ThreeAlike(suite.WorkerBase):
    """Three sign-ins of one email with unnamed organisations, one of them in use: a view that leaves the one
    in use out still shows the other two under the numbers the whole list gives them."""

    def setUp(self):
        super().setUp()                                                    # on B (unnamed organisation), A saved
        self.b2 = dict(suite.ACCT_B, organizationUuid=ORG_2)
        self.b3 = dict(suite.ACCT_B, organizationUuid=ORG_3)
        self.sign_in(self.b2, token("b2", 3))
        self.post()
        self.sign_in(self.b3, token("b3", 4))
        self.auth_follows_folder = True
        self.post()
        keys = sorted(signins.account_digest(a) for a in (suite.ACCT_B, self.b2, self.b3))
        self.name = {k: f"bob@work.io #{n}" for n, k in enumerate(keys, 1)}
        self.mine = signins.account_digest(self.b3)
        self.rest = [k for k in keys if k != self.mine]

    def test_the_workers_menu_keeps_the_numbers_of_the_whole_list(self):
        core = self.fake.cards()[-1]
        self.assertEqual([i["label"] for i in suite.account_menu(core)[:4]],
                         [self.name[self.mine] + " (current)", "alice@example.com · Acme"]
                         + [self.name[k] for k in self.rest])
        card, eid = self.card()
        items = card["groups"][0]["rows"][0]["actions"][0]["items"]
        self.assertEqual(items[0]["label"], self.name[self.mine] + " (current)")
        got = {ac.parse_reply(i["command"]).verb.split(".")[1]: i["label"] for i in items[1:] if i.get("command")}
        self.assertEqual({k: got[k] for k in self.rest}, {k: self.name[k] for k in self.rest})
        self.assertEqual({i["reply"] for i in items[2:4]}, {"Use " + self.name[k] for k in self.rest})
        rc, out = self.tap("Use " + self.name[self.rest[0]], eid)
        ask = acc.WORKER_ASK.format(label=self.name[self.rest[0]])
        self.assertEqual((rc, out["say"][:len(ask)]), (0, ask))
        self.assertIn(f"in use now, {self.name[self.mine]}, and the one you picked, {self.name[self.rest[0]]},", out["say"])
        self.assertEqual(self.open_asks()[suite.WID]["key"], self.rest[0])

    def test_names_are_numbered_over_the_whole_list_not_the_part_shown(self):
        every = [{"key": k, "label": "a@example.com"} for k in ("a" * 16, "b" * 16, "c" * 16)]
        names = acc.shown_names(every)
        cur = {"runtime": "claude", "signed_in": True, "shown": names["a" * 16], "key": "a" * 16}
        with mock.patch.object(acc, "worker_shares", lambda ws: True), \
                mock.patch.object(acc, "worker_switches", lambda ws: True):
            _, card = acc.worker_card(self.ws, cur, every[1:], names=names)
        items = card["groups"][0]["rows"][0]["actions"][0]["items"]
        self.assertEqual([i["label"] for i in items],
                         ["a@example.com #1 (current)", "a@example.com #2", "a@example.com #3"])


class CodexThreeAlike(suite.Base):
    def test_the_two_not_in_use_keep_the_numbers_of_the_whole_list(self):
        texts = [suite.A, suite.auth("alice@example.com", "team", "acct-two", suite.SECRET_B),
                 suite.auth("alice@example.com", "team", "acct-three", suite.SECRET_C)]
        for text in texts:
            self.keep(text)
        keys = sorted(acc.identity(t)[0] for t in texts)
        name = {k: f"alice@example.com #{n}" for n, k in enumerate(keys, 1)}
        mine = acc.identity(texts[1])[0]
        self.signed_in(texts[1])
        rc, out = self.post()
        self.assertEqual((rc, out["status"]), (0, "posted"))
        menu = suite.account_menu(self.fake.cards()[-1])
        self.assertEqual(menu[0]["label"], name[mine] + " (current)")
        self.assertEqual({ac.parse_reply(i["command"]).verb: i["label"] for i in menu[1:3]},
                         {k: name[k] for k in keys if k != mine})
        other = next(k for k in keys if k != mine)
        rc, out = self.tap("Use " + name[other], event=out["event_id"])
        self.assertIn(f"Switching the core to {name[other]}.", out["say"])


if __name__ == "__main__":
    unittest.main()
