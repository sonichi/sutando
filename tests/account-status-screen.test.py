#!/usr/bin/env python3
"""The account card as an AccountStatus screen (skills/account-switch/scripts/account_status.py), beside the panel.

- Off, or on any card the component has no field for, the message and the ledger are what they always were.
- On, the screen offers what the panel offers, and the ledger's card id and buttons come from the screen, so a
  tap acts and is refused as before, with or without the panel.
- The edit that closes a card closes the screen its message showed, whatever the setting says by then.

Run: python3 tests/account-status-screen.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)
acc, ac = suite.acc, suite.ac
status, ledger = acc.account_status, acc.issued_cards
import sutando_config  # noqa: E402

KEY, PANEL, OWNER, DM = status.FIELD, ac.CARD_KEY, suite.OWNER, suite.DM
MARKS = {"stop_account": "sacc_0123456789ab", "stop_model": "fable"}


def button(**kw):
    return ac.button(kw.pop("label", "Go"), kw.pop("kind", "reply"), **{"reply": "go", **kw})


def panel(**kw):
    return ac.build(acc.CARD_ID, "info", title="Account", body="Account", **{"text": "Pick one.", **kw})[1]


def root(surface):
    return surface["messages"][0]["createSurface"]["components"][0]


class Screen(unittest.TestCase):
    def of(self, card, **kw):
        return status.of_card(card, "account_menu_1", OWNER, **kw)

    def test_it_says_what_the_panel_says(self):
        choose = ac.row("Account", subtitle="Ana", actions=[ac.button("Change", "menu", items=[
            button(label="Ana (current)", reply="In use: Ana", disabled=True),
            button(label="Team", reply="Use Team", command=ac.reply("account", "core", "a" * 16), confirm="Switch?")])])
        got = self.of(panel(groups=[{"rows": [choose]}], note="No codes here.", buttons=[
            button(label="Retry", reply="retry now", style="secondary"),
            button(label="Add", reply="Add account", style="primary"), button(label="Key", reply="Add key", style="primary")]))
        self.assertEqual(got, {"version": 1, "surface_id": "account_menu_1", "for": OWNER, "messages": [{
            "version": "1.0", "createSurface": {"surfaceId": "account_menu_1", "catalogId": "space.ag2.agent-surfaces.v1",
                                                "components": [{
                "id": "root", "component": "AccountStatus", "cardId": acc.CARD_ID, "title": "Account", "text": "Pick one.",
                "rows": [{"title": "Account", "value": "Ana", "choices": [
                    {"label": "Ana (current)", "disabled": True},
                    {"label": "Team", "reply": "Use Team", "command": f"card:account:core:{'a' * 16}", "confirm": "Switch?"}]}],
                "buttons": [{"label": "Retry", "reply": "retry now"}, {"label": "Add", "reply": "Add account", "primary": True},
                            {"label": "Key", "reply": "Add key"}],
                "note": "No codes here."}]}}]})

    def test_a_row_without_a_value_has_no_value_field(self):
        """The catalog refuses an empty value, as on a signed-out card's "Account" row."""
        for row in ({"title": "Account"}, {"title": "Account", "subtitle": ""}):
            self.assertEqual(root(self.of({**panel(), "groups": [{"rows": [row]}]}))["rows"], [{"title": "Account", "choices": []}])

    def test_a_card_it_has_no_field_for_is_no_screen(self):
        self.assertIsNotNone(self.of(panel(buttons=[button()])))
        for name, card in {
                "a link": panel(buttons=[ac.button("Open", "url", url="https://example.test")]),
                "another kind of button": {**panel(), "buttons": [{**button(), "kind": "connect"}]},
                "an expiry": panel(expires_at_ms=1),
                "a status": panel(status="Switching"),
                "a tagged row": panel(groups=[{"rows": [ac.row("Account", tag="new")]}]),
                "a named group": panel(groups=[{"label": "More", "rows": [ac.row("Account")]}]),
                "sealed input": panel(buttons=[button(uses_input=True)], input_={
                    "name": "code", "label": "Code", "seal": {"alg": ac.SEAL_ALG, "key": "B" + "a" * 86}}),
                "no text": {k: v for k, v in panel().items() if k != "text"}}.items():
            with self.subTest(name):
                self.assertIsNone(self.of(card))
        for owner in ("", "ana", "@" + "a" * 255):
            self.assertIsNone(status.of_card(panel(), "account_menu_1", owner), "nobody to show it to")
        self.assertIsNone(status.of_card(panel(), "a" * 121, OWNER))
        row = ac.row("R", actions=[button(reply="é" * 900) for _ in range(4)])
        self.assertIsNone(self.of({**panel(), "groups": [{"rows": [row] * 10}]}), "over 64 KiB")
        self.assertIsNotNone(self.of({**panel(), "groups": [{"rows": [row] * 8}]}), "under it")

    def holds(self, most, card):
        """`card(n)`, with n characters or items, is a screen up to `most` and the old card alone past it."""
        self.assertIsNotNone(self.of(card(most)))
        self.assertIsNone(self.of(card(most + 1)))

    def one(self, **kw):
        """A panel with one row and one choice, and `kw` changed in the choice."""
        return {**panel(), "groups": [{"rows": [{"title": "Account", "actions": [{**button(), **kw}]}]}]}

    def test_the_card_id_holds_200_characters(self):
        self.holds(200, lambda n: {**panel(), "id": "x" * n})

    def test_the_title_holds_120_characters(self):
        self.holds(120, lambda n: {**panel(), "header": {"title": "x" * n}})

    def test_the_text_holds_1000_characters(self):
        self.holds(1000, lambda n: {**panel(), "text": "x" * n})

    def test_the_note_holds_1000_characters(self):
        self.holds(1000, lambda n: {**panel(), "note": "x" * n})

    def test_a_card_holds_10_rows(self):
        self.holds(10, lambda n: {**panel(), "groups": [{"rows": [{"title": "Account"}] * n}]})

    def test_the_rows_of_all_groups_count_together(self):
        self.holds(10, lambda n: {**panel(), "groups": [{"rows": [{"title": "Account"}] * 9}, {"rows": [{"title": "Account"}] * (n - 9)}]})

    def test_a_card_holds_10_buttons(self):
        self.holds(10, lambda n: {**panel(), "buttons": [button()] * n})

    def test_a_row_title_holds_120_characters(self):
        self.holds(120, lambda n: {**panel(), "groups": [{"rows": [{"title": "x" * n}]}]})

    def test_a_row_value_holds_300_characters(self):
        self.holds(300, lambda n: {**panel(), "groups": [{"rows": [{"title": "Account", "subtitle": "x" * n}]}]})

    def test_a_row_holds_24_choices(self):
        self.holds(24, lambda n: {**panel(), "groups": [{"rows": [{"title": "Account", "actions": [
            {"label": "Change", "kind": "menu", "items": [button()] * n}]}]}]})

    def test_a_label_holds_120_characters(self):
        self.holds(120, lambda n: self.one(label="x" * n))

    def test_a_reply_holds_1000_characters(self):
        self.holds(1000, lambda n: self.one(reply="x" * n))

    def test_a_command_holds_200_characters(self):
        self.holds(200, lambda n: self.one(command="x" * n))

    def test_a_confirm_question_holds_300_characters(self):
        self.holds(300, lambda n: self.one(confirm="x" * n))

    def test_a_button_has_the_limits_of_a_choice(self):
        for key, most in {"label": 120, "reply": 1000, "command": 200, "confirm": 300}.items():
            with self.subTest(key):
                self.holds(most, lambda n: {**panel(), "buttons": [{**button(), key: "x" * n}]})

    def test_a_stop_holds_64_characters_a_field(self):
        for key in ("stop_id", "stop_account", "stop_model"):
            with self.subTest(key):
                self.assertIsNotNone(self.of(panel(), stop={"stop_id": "stop_a", key: "x" * 64}))
                self.assertIsNone(self.of(panel(), stop={"stop_id": "stop_a", key: "x" * 65}))

    def test_an_empty_text_is_no_screen(self):
        row = {"title": "", "actions": [button()]}
        for name, card in {"card id": {**panel(), "id": ""}, "title": {**panel(), "header": {"title": ""}},
                           "text": {**panel(), "text": ""}, "label": self.one(label=""),
                           "row title": {**panel(), "groups": [{"rows": [row]}]}}.items():
            with self.subTest(name):
                self.assertIsNone(self.of(card))

    def test_the_panel_may_be_left_out_of_the_record(self):
        """What the ledger keeps comes from the screen alone, but for the choices a panel marks not tappable."""
        card = panel(buttons=[button(label="Retry", reply="retry now"), button(label="Now", reply="in use", disabled=True)])
        screen = self.of(card)
        self.assertEqual(ledger.offered(status.offers(screen, card)), ledger.offered(card))
        self.assertEqual(ledger.offered(status.offers(screen)), {"retry now": ""})
        self.assertEqual(status.offers(screen)["id"], acc.CARD_ID)


class Setting(unittest.TestCase):
    def test_only_true_turns_it_on(self):
        for cards, on in (({"account_status": True}, True), ({"account_status": False}, False), ({"account_status": "true"}, False),
                          ({"account_status": 1}, False), ({"account_status": ""}, False), ({}, False), (None, False), ([], False)):
            with self.subTest(cards=cards), mock.patch.object(sutando_config, "load_config", return_value={"cards": cards}):
                self.assertIs(sutando_config.resolve_account_status(), on)
        with mock.patch.object(sutando_config, "load_config", side_effect=RuntimeError("unreadable")):
            self.assertFalse(sutando_config.resolve_account_status())
        with mock.patch.object(sutando_config, "load_config", return_value={}):
            self.assertFalse(sutando_config.resolve_account_status())


class Sent(suite.Base):
    RUNTIME = "codex"

    def setUp(self):
        super().setUp()
        self.signed_in(suite.A)
        self.keep(suite.B)
        self.turn(True)

    def turn(self, on):
        patch = mock.patch.object(acc, "resolve_account_status", lambda: on)
        patch.start()
        self.addCleanup(patch.stop)

    def content(self, n=-1):
        return self.fake.calls[n][1]["extra_content"]

    def record(self, event="$card1"):
        return ledger.live(self.ws, event)

    def limit(self, *more, stop="stop_a"):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "Sutando has reached its usage limit", "--stop", stop,
                             "--stop-account", MARKS["stop_account"], "--stop-model", "fable", *more])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        return out["event_id"]

    def test_off_sends_and_records_what_it_always_did(self):
        self.turn(False)
        self.post()
        self.assertEqual(set(self.content()), {PANEL})
        self.assertNotIn("surface", self.record())

    def test_on_sends_both_and_records_the_same_buttons(self):
        self.turn(False)
        self.post()
        before = self.record()
        self.turn(True)
        self.post()
        now, screen = self.record("$card2"), self.content()[KEY]
        self.assertEqual(self.content()[PANEL], self.content(0)[PANEL])
        self.assertRegex(screen["surface_id"], r"^account_menu_[0-9a-f]{12}$")
        self.assertEqual((now["card_id"], now["offers"]), (before["card_id"], before["offers"]))
        self.assertEqual(now["surface"], {"id": screen["surface_id"], "for": OWNER})
        self.assertNotIn("metadata", screen["messages"][0]["createSurface"])

    def test_the_record_is_read_from_the_screen(self):
        real = status.of_card

        def renamed(*a, **kw):
            got = real(*a, **kw)
            root(got)["cardId"], root(got)["buttons"] = "another-id", [{"label": "Go", "reply": "go"}]
            return got
        with mock.patch.object(status, "of_card", renamed):
            self.post()
        self.assertEqual(self.record()["card_id"], "another-id")
        self.assertIn("go", self.record()["offers"])

    def test_a_tap_acts_with_the_cards_id_and_no_other(self):
        self.post()
        use = next(c["reply"] for r in root(self.content()[KEY])["rows"] for c in r["choices"] if c.get("reply", "").startswith("Use "))
        for wrong in (self.content()[KEY]["surface_id"], "made-up", "", "core-model-switch"):
            rc, out = self.tap(use, card_id=wrong)
            self.assertNotEqual((rc, out["status"]), (0, "started"), wrong)
        self.assertEqual((len(self.fake.calls), self.launch.calls), (1, []), "nothing was sent or started")
        rc, out = self.tap(use, card_id=root(self.content()[KEY])["cardId"])
        self.assertEqual((rc, out["status"]), (0, "started"))
        self.assertEqual(set(self.content()), {PANEL}, "the Switching notice stays a panel")

    def test_a_stop_is_named_on_its_screen(self):
        self.limit()
        screen = self.content()[KEY]
        self.assertEqual(screen["surface_id"], "account_stop_a")
        self.assertEqual(screen["messages"][0]["createSurface"]["metadata"],
                         {"extensions": {"space_ag2_stop": {"v": 1, "stop_id": "stop_a", **MARKS}}})

    def closed(self, edit, panel_card):
        got = edit["extra_content"]
        self.assertEqual(got[PANEL], panel_card)
        self.assertEqual((got[KEY]["surface_id"], got[KEY]["closed"], got[KEY]["for"]), ("account_stop_a", True, OWNER))
        self.assertEqual({k for k in root(got[KEY])}, {"id", "component", "cardId", "title", "text"}, "nothing left to tap")
        self.assertEqual(got[KEY]["messages"][0]["createSurface"]["metadata"]["extensions"]["space_ag2_stop"],
                         {"v": 1, "stop_id": "stop_a", **MARKS})

    def test_the_closing_edit_closes_the_screen_too(self):
        from hitl import projector
        from hitl.manager import HitlManager, HitlStore, default_store
        for item in (True, False):
            with self.subTest(item=item):
                self.setUp()
                event = self.limit(*([] if item else ["--no-item"]))
                self.turn(False)        # switched off meanwhile: the message still shows a screen
                self.assertEqual(self.run_(["settle", "--stop", "stop_a", "--event", event])[0], 0)
                sent = []
                projector.project_pass(HitlManager(HitlStore(default_store(self.ws))),
                                       lambda p: sent.append(p) or {"ok": True, "event_id": event}, DM)
                self.closed(sent[0] if item else self.fake.calls[-1][1], acc.over_card(False)[1])

    def test_a_replaced_card_closes_its_own_screen(self):
        event = self.limit("--no-item")
        self.post()
        self.assertIsNone(self.record(event))
        self.assertEqual(self.run_(["settle", "--stop", "stop_a", "--event", event])[0], 0)
        self.closed(self.fake.calls[-1][1], acc.over_card(False)[1])

    def test_a_card_sent_without_a_screen_closes_without_one(self):
        self.turn(False)
        event = self.limit("--no-item")
        self.turn(True)
        self.assertEqual(self.run_(["settle", "--stop", "stop_a", "--event", event])[0], 0)
        self.assertEqual(set(self.content()), {PANEL})

    def test_a_card_past_a_limit_goes_out_as_the_old_card(self):
        with mock.patch.dict(status.ROW, {"choices": 0}):
            self.post()
        self.assertEqual(set(self.content()), {PANEL})
        self.assertTrue(self.record()["offers"])

    def test_a_card_that_is_no_screen_goes_out_as_before(self):
        with mock.patch.object(status, "of_card", return_value=None):
            self.post()
        self.assertEqual(set(self.content()), {PANEL})
        self.assertTrue(self.record()["offers"])


if __name__ == "__main__":
    unittest.main()
