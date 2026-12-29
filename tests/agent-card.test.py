#!/usr/bin/env python3
"""Agent panel cards (src/agent_card.py): the builders, the client's checks, the sender and card replies.

- `build` returns a one-line body and a card the checks accept; a card a client would not draw raises.
- `problem` matches the web client: unknown fields allowed, required keys, http(s) links without
  credentials (avatar links mxc:// only), the client's size limits, and where each kind may sit: a menu
  only in row actions, `connect` in buttons and row actions, `connect_picker` in buttons and the footer.
- The status pill is `header.status.label` (40 characters at most); a done card carries no shuffle, and
  `shape` is never sent for an mxid or seed avatar.
- `send_card` posts through the injected Action call (`room.message.send` with `extra_content`) and returns
  the event id; a private card goes only to the owner's checked DM. `update_card` posts a new card as a
  reply to the old one, since no Action carries a card in an edit.
- A reply button sends a readable sentence and keeps its `card:<kind>:<target>:<verb>[:confirmed]` command in
  this agent's record of the card (issued_cards), with the room, the connection and the handler script.
- `click_verdict` is the one decision on a task: `command` or `owner_words` for the click of the owner of
  that connection, in that room and their DM, in reply to that card's event, with a text it offered;
  `forged_or_stale_click` for every other click, for a click header that is present but unusable (blank,
  whitespace, wrong type, missing key, bad JSON, oversize) and for a card command's text sent without a
  click, which nothing acts on (the handlers print one fixed refusal). Without a click, the owner's other
  words in reply to their card are `owner_words`; the rest is `not_a_card`, ordinary chat.
- A newer card with the same id in the same room replaces the older record; `settle` forgets one.

Run: python3 tests/agent-card.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import agent_card as ac  # noqa: E402
import issued_cards  # noqa: E402

DM, ROOM, OWNER = "!dm:s.space", "!shared:s.space", "@owner:s.space"


def a_card(**kw):
    kw.setdefault("title", "Pylon")
    kw.setdefault("body", "Pylon needs you.")
    return ac.build("worker-approval:w1:s.space", kw.pop("state", "pending"), **kw)


class FakeActions:
    def __init__(self, answer=None):
        self.calls, self.answer = [], answer

    def execute(self, action, arguments, *, operation_id="", room_id=""):
        self.calls.append((action, arguments, operation_id, room_id))
        return self.answer if self.answer is not None else {"result": {"event_id": f"$ev{len(self.calls)}"}}


class Build(unittest.TestCase):
    def test_a_built_card_carries_the_contract_keys(self):
        body, card = a_card(subtitle="Worker", avatar_=ac.avatar(seed="pylon"), text="Approve it.",
                            buttons=[ac.button("Approve →", "url", style="primary", url="https://s.space/x")],
                            expires_at_ms=1794445920000, note="Works for 15 minutes.", note_tone="dim")
        self.assertEqual(body, "Pylon needs you.")
        self.assertEqual((card["kind"], card["v"], card["state"]), ("agent_panel", 1, "pending"))
        self.assertEqual(card["header"], {"title": "Pylon", "subtitle": "Worker", "avatar": {"seed": "pylon"}})
        self.assertEqual(card["buttons"][0]["kind"], "url")
        self.assertIsNone(ac.problem(card))

    def test_an_open_room_button_takes_a_room_whose_id_names_no_server(self):
        room = "!Synth3tic_v12-RoomId0123456789abcdefABCDEFg"  # synthetic
        _, card = a_card(buttons=[ac.button("Open", "open_room", room_id=room)])
        self.assertEqual(card["buttons"][0]["room_id"], room)
        card["buttons"][0]["room_id"] = room[:-1]
        self.assertIn("needs a room_id", ac.problem(card), "an id that was cut opens nothing")

    def test_the_status_pill_is_a_short_label_and_a_done_card_has_no_shuffle(self):
        _, card = a_card(state="done", status="Approved", shuffle_reply="Try another avatar")
        self.assertEqual(card["header"], {"title": "Pylon", "status": {"label": "Approved"}})
        _, card = a_card(shuffle_reply="Try another avatar")
        self.assertEqual(card["header"]["shuffle"], {"reply": "Try another avatar"})
        self.assertNotIn("status", card["header"])
        with self.assertRaises(ac.CardError):
            a_card(status="x" * 41)

    def test_shape_is_sent_only_for_avatars_the_card_may_shape(self):
        self.assertEqual(ac.avatar(mxid="@a:s.space", shape="square"), {"mxid": "@a:s.space"})
        self.assertEqual(ac.avatar(seed="pylon", shape="square"), {"seed": "pylon"})
        for key in ("url", "initial", "app"):
            value = {"url": "mxc://s.space/abc", "initial": "P", "app": "gmail"}[key]
            self.assertEqual(ac.avatar(**{key: value}, shape="round"), {key: value, "shape": "round"})
        with self.assertRaises(ac.CardError):
            ac.avatar(shape="round")

    def test_connect_and_picker_buttons_carry_their_contract_keys(self):
        self.assertEqual(ac.button("Reconnect Gmail", "connect", toolkit="gmail", for_=OWNER),
                         {"label": "Reconnect Gmail", "kind": "connect", "toolkit": "gmail", "for": OWNER})
        self.assertEqual(ac.button("+ Connect an app", "connect_picker", suggest=["notion", "linear", "notion"]),
                         {"label": "+ Connect an app", "kind": "connect_picker", "suggest": ["notion", "linear"]})
        self.assertEqual(ac.button("+ Connect an app", "connect_picker"),
                         {"label": "+ Connect an app", "kind": "connect_picker"})

    def test_a_card_a_client_would_not_draw_is_refused_at_build(self):
        with self.assertRaises(ac.CardError):
            a_card(buttons=[ac.button("Open", "url", url="javascript:alert(1)")])
        with self.assertRaises(ac.CardError):
            a_card(state="maybe")
        with self.assertRaises(ac.CardError):
            a_card(body="two\nlines")

    def test_the_fallback_body_labels_a_link_and_drops_bare_urls(self):
        line = ac.body_line("Approve it at https://s.space/api/connect-page?code=U-1 now", link_label="Approve",
                            url="https://s.space/api/connect-page?code=U-1")
        self.assertEqual(line, "Approve it at now [Approve](https://s.space/api/connect-page?code=U-1)")

    def test_a_hostile_name_in_the_fallback_body_stays_literal(self):
        evil = "x](http://evil) [y*_`\\"
        line = ac.body_line(f"Approve agent {evil} for {evil}:", link_label=f"Approve {evil}",
                            url="https://s.space/api/connect-page?code=U-1")
        self.assertTrue(line.endswith("](https://s.space/api/connect-page?code=U-1)"))
        links = re.findall(r"\[((?:\\.|[^\]\\])*)\]\(([^)\s]*)\)", line)
        self.assertEqual([t for _, t in links], ["https://s.space/api/connect-page?code=U-1"])
        self.assertNotIn("code=", line[:line.rindex("](")])
        self.assertEqual(ac.md_escape("a]b\nc"), "a\\]b c")

    def test_a_reply_payload_round_trips(self):
        text = ac.reply("connections", "s_dspace", "disconnect", confirmed=True)
        self.assertEqual(text, "card:connections:s_dspace:disconnect:confirmed")
        self.assertEqual(ac.parse_reply(text), ac.Reply("connections", "s_dspace", "disconnect", True))
        self.assertEqual(ac.parse_reply(ac.reply("connections", "", "reconnect")).target, "")
        for bad in ("card:a:b", "card:a:b:c:yes", "card:a b:c:d", "hello", "card:a:b:c d"):
            self.assertIsNone(ac.parse_reply(bad), bad)
        with self.assertRaises(ac.CardError):
            ac.reply("a:b", "c", "d")


class Check(unittest.TestCase):
    def setUp(self):
        self.card = a_card()[1]

    def test_unknown_fields_are_allowed(self):
        self.assertIsNone(ac.problem({**self.card, "sparkle": True, "header": {**self.card["header"], "x": 1}}))

    def test_required_keys(self):
        for key in ("kind", "v", "id", "header"):
            broken = {k: v for k, v in self.card.items() if k != key}
            self.assertIsNotNone(ac.problem(broken), key)
        self.assertIsNotNone(ac.problem({**self.card, "header": {"subtitle": "no title"}}))
        self.assertIsNotNone(ac.problem({**self.card, "v": 2}))

    def test_only_http_links_without_credentials(self):
        for url in ("ftp://x", "file:///etc/passwd", "javascript:x", "//s.space", "https://u:p@s.space/x",
                    "https://u@s.space", "https://s.space/a b"):
            self.assertIsNotNone(ac.problem({**self.card, "buttons": [{"label": "x", "kind": "url", "url": url}]}))
            self.assertIsNotNone(ac.problem({**self.card, "header": {"title": "t", "avatar": {"url": url}}}))
        self.assertIsNone(ac.problem({**self.card, "buttons": [{"label": "x", "kind": "url", "url": "http://a.b"}]}))

    def test_an_avatar_link_is_mxc_only_and_an_app_is_a_slug(self):
        for url, ok in (("mxc://s.space/abc", True), ("https://a.b/x.png", False), ("http://a.b/x.png", False),
                        ("mxc:///abc", False)):
            self.assertEqual(ac.problem({**self.card, "header": {"title": "t", "avatar": {"url": url}}}) is None, ok)
        for app, ok in (("gmail", True), ("google_calendar", True), ("Gmail", False), ("g-mail", False)):
            self.assertEqual(ac.problem({**self.card, "header": {"title": "t", "avatar": {"app": app}}}) is None, ok)

    def test_state_and_note_tone_may_be_left_out(self):
        self.assertIsNone(ac.problem({k: v for k, v in self.card.items() if k != "state"}))

    def test_actions_need_their_target(self):
        for b in ({"label": "x", "kind": "reply"}, {"label": "x", "kind": "open_dm"},
                  {"label": "x", "kind": "open_room"}, {"kind": "reply", "reply": "r"},
                  {"label": "x", "kind": "teleport"}, {"label": "x", "kind": "reply", "reply": "r", "disabled": "no"}):
            self.assertIsNotNone(ac.problem({**self.card, "buttons": [b]}), b)

    def test_connect_sits_in_buttons_and_row_actions_only(self):
        good = ac.button("Reconnect Gmail", "connect", toolkit="gmail")
        rows = lambda a: [{"label": "g", "rows": [{"title": "Gmail", "actions": [a]}]}]
        menu = lambda a: {"label": "⋯", "kind": "menu", "items": [a]}
        for ok in ({**self.card, "buttons": [good]}, {**self.card, "groups": rows(good)},
                   {**self.card, "buttons": [{**good, "for": OWNER, "confirm": "ignored"}]}):
            self.assertIsNone(ac.problem(ok))
        self.assertIn("connect belongs only in buttons and row actions",
                      ac.problem({**self.card, "groups": rows(menu(good))}))
        self.assertIn("connect belongs only", ac.problem({**self.card, "footer_link": good}))
        for toolkit in (None, "", "Gmail", "g-mail", "x" * 65, 7):
            b = {"label": "Reconnect", "kind": "connect", **({"toolkit": toolkit} if toolkit is not None else {})}
            self.assertIn("toolkit is not an app slug", ac.problem({**self.card, "buttons": [b]}), toolkit)
        for who in ("owner", "@owner", 7, "@" + "o" * 255 + ":s.space"):
            self.assertIn("for is not a user id", ac.problem({**self.card, "buttons": [{**good, "for": who}]}))

    def test_a_picker_sits_in_buttons_and_the_footer_only(self):
        good = ac.button("+ Connect an app", "connect_picker", suggest=["notion", "linear"])
        bare = {"label": "+ Connect an app", "kind": "connect_picker"}
        rows = lambda a: [{"label": "g", "rows": [{"title": "t", "actions": [a]}]}]
        for ok in ({**self.card, "buttons": [good]}, {**self.card, "footer_link": good},
                   {**self.card, "buttons": [bare]}, {**self.card, "buttons": [{**good, "for": OWNER}]},
                   {**self.card, "buttons": [{**bare, "suggest": ["a"] * 8}]}):
            self.assertIsNone(ac.problem(ok))
        self.assertIn("connect_picker belongs only in buttons and the footer link",
                      ac.problem({**self.card, "groups": rows(good)}))
        self.assertIn("connect_picker belongs only", ac.problem(
            {**self.card, "groups": rows({"label": "⋯", "kind": "menu", "items": [good]})}))
        for suggest in ("notion", ["Notion"], [7], ["a"] * 9):
            self.assertIn("suggest must be at most 8 app slugs",
                          ac.problem({**self.card, "buttons": [{**bare, "suggest": suggest}]}), suggest)
        self.assertIn("for is not a user id", ac.problem({**self.card, "footer_link": {**bare, "for": "me"}}))

    def test_neither_connect_kind_is_a_reply_this_agent_must_remember(self):
        card = {**self.card, "buttons": [ac.button("Reconnect Gmail", "connect", toolkit="gmail"),
                                         ac.button("+ Connect an app", "connect_picker")]}
        self.assertEqual(issued_cards.offered(card), {})

    def test_a_menu_is_for_row_actions_only_and_never_nests(self):
        menu = {"label": "⋯", "kind": "menu", "items": [{"label": "y", "kind": "reply", "reply": "r"}]}
        self.assertIsNotNone(ac.problem({**self.card, "buttons": [menu]}))
        self.assertIsNotNone(ac.problem({**self.card, "footer_link": menu}))
        rows = lambda m: [{"label": "g", "rows": [{"title": "t", "actions": [m]}]}]
        self.assertIsNone(ac.problem({**self.card, "groups": rows(menu)}))
        self.assertIsNotNone(ac.problem({**self.card, "groups": rows({**menu, "items": [menu]})}))
        self.assertIsNotNone(ac.problem({**self.card, "groups": rows({**menu, "items": []})}))
        self.assertIsNotNone(ac.problem({**self.card, "groups": rows({**menu, "items": menu["items"] * 9})}))

    def test_the_input_name_and_pattern(self):
        good = {"name": "agent_id", "value": "pylon", "pattern": "^[a-z]+$"}
        self.assertIsNone(ac.problem({**self.card, "input": good}))
        for bad in ({**good, "name": "agent-id"}, {**good, "name": "1x"}, {**good, "pattern": "(["},
                    {**good, "value": "x" * 201}, {**good, "pattern": "a" * 301}):
            self.assertIsNotNone(ac.problem({**self.card, "input": bad}), bad)

    def test_a_sealed_input_names_its_algorithm_and_a_p256_key_in_both_copies(self):
        # Option B (owner 11-28): src/agent_card.py and the sparrow copy check the seal alike.
        sys.path.insert(0, str(ROOT / "packages" / "ag2-sparrow"))
        from ag2_sparrow import agent_card as sparrow
        key = "B" + "A" * 86
        good = {"name": "code", "seal": {"alg": "p256-hkdf-aesgcm-v1", "key": key}}
        for mod in (ac, sparrow):
            self.assertEqual(mod.SEAL_ALG, "p256-hkdf-aesgcm-v1")
            self.assertIsNone(mod.problem({**self.card, "input": good}), mod)
            for bad in ({**good, "seal": "x"}, {**good, "seal": {"alg": "ecdh-p256-a256gcm", "key": key}},
                        {**good, "seal": {"alg": "p256-hkdf-aesgcm-v1", "key": "A" * 87}},
                        {**good, "seal": {"alg": "p256-hkdf-aesgcm-v1", "key": key[:-1]}},
                        {**good, "seal": {"alg": "p256-hkdf-aesgcm-v1", "key": key, "x": 1}}):
                self.assertIn("input.seal must be", mod.problem({**self.card, "input": bad}), (mod, bad))
            self.assertEqual(mod.problem({**self.card, "input": {**good, "value": "filled"}}),
                             "input.value must be empty on a sealed input")

    def test_the_client_limits(self):
        c = self.card
        reply = {"label": "x", "kind": "reply", "reply": "r"}
        row = {"title": "t"}
        over = [{**c, "id": "x" * 201}, {**c, "header": {"title": "x" * 121}},
                {**c, "header": {"title": "t", "subtitle": "x" * 301}}, {**c, "text": "x" * 4001},
                {**c, "header": {"title": "t", "badges": [{"label": "b"}] * 9}},
                {**c, "fields": [{"label": "f", "value": "v"}] * 13}, {**c, "buttons": [reply] * 7},
                {**c, "groups": [{"label": "g", "rows": [row]}] * 11},
                {**c, "groups": [{"label": "g", "rows": [row] * 51}] * 2},
                {**c, "groups": [{"label": "g", "rows": [{"title": "t", "actions": [reply] * 5}]}]},
                {**c, "buttons": [{**reply, "reply": "x" * 1001}]}]
        for card in over:
            self.assertIsNotNone(ac.problem(card))
        at = [{**c, "id": "x" * 200}, {**c, "header": {"title": "x" * 120}}, {**c, "text": "x" * 4000},
              {**c, "buttons": [reply] * 6}, {**c, "groups": [{"label": "g", "rows": [row] * 50}] * 2},
              {**c, "buttons": [{**reply, "reply": "x" * 1000}]}]
        for card in at:
            self.assertIsNone(ac.problem(card))

    def test_the_client_s_text_bounds(self):
        c, h = self.card, self.card["header"]
        reply = {"label": "x", "kind": "reply", "reply": "r"}
        row = lambda **kw: {**c, "groups": [{"label": "g", "rows": [{"title": "t", **kw}]}]}
        cases = [
            ({**c, "header": {**h, "status": {"label": "x" * 41}}}, "status needs a label"),
            ({**c, "header": {**h, "status": {"label": " "}}}, "status needs a label"),
            ({**c, "header": {**h, "status": "Approved"}}, "status needs a label"),
            ({**c, "header": {**h, "subtitle": ""}}, "header.subtitle must be"),
            ({**c, "header": {**h, "badges": [{"label": "x" * 41}]}}, "badges[0] needs a label"),
            ({**c, "header": {**h, "avatar": {"mxid": "pylon"}}}, "mxid is not a user id"),
            ({**c, "header": {**h, "avatar": "pylon"}}, "avatar needs one of"),
            ({**c, "header": {**h, "avatar": {"seed": "x" * 129}}}, "seed must be"),
            ({**c, "header": {**h, "avatar": {"initial": "x" * 9}}}, "initial must be"),
            ({**c, "header": {**h, "avatar": {"url": "mxc://s.space/" + "x" * 512}}}, "must be an mxc:// link"),
            ({**c, "text": " "}, "text must be"),
            ({**c, "fields": [{"label": "f", "value": ""}]}, "fields[0] needs"),
            ({**c, "fields": [{"label": "x" * 61, "value": "v"}]}, "fields[0] needs"),
            ({**c, "fields": [{"label": "f", "value": "x" * 301}]}, "fields[0] needs"),
            ({**c, "groups": [{"label": "g", "rows": []}]}, "groups[0] needs rows"),
            ({**c, "groups": [{"label": "x" * 81, "rows": [{"title": "t"}]}]}, "groups[0].label must be"),
            (row(tag="x" * 41), "tag must be"), (row(subtitle="x" * 301), "subtitle must be"),
            (row(title="x" * 121), "needs a title"),
            ({**c, "buttons": [{**reply, "label": "x" * 81}]}, "needs a label"),
            ({**c, "buttons": [{**reply, "confirm": "x" * 301}]}, "confirm must be"),
            ({**c, "buttons": [{"label": "x", "kind": "url", "url": "https://s.space/x", "uses_input": "yes"}]},
             "uses_input must be true or false"),
            ({**c, "buttons": [{"label": "x", "kind": "url", "url": "https://s.space/" + "x" * 4096}]}, "not an http(s) link"),
            ({**c, "buttons": [{"label": "x", "kind": "open_dm", "user_id": "pylon"}]}, "needs a user_id"),
            ({**c, "buttons": [{"label": "x", "kind": "open_room", "room_id": "#room:s.space"}]}, "needs a room_id"),
            ({**c, "input": {"name": "a", "label": "x" * 201}}, "input.label must be"),
            ({**c, "input": {"name": "a", "prefix": "x" * 61}}, "input.prefix must be"),
            ({**c, "input": {"name": "a", "hint": ""}}, "input.hint must be"),
            ({**c, "input": {"name": "a", "value": 3}}, "input.value"),
            ({**c, "note": "x" * 601}, "note must be"),
            ({**c, "expires_at": 0}, "expires_at must be milliseconds"),
            ({**c, "expires_at": 2 ** 53}, "expires_at must be milliseconds"),
            ({**c, "v": True}, "kind must be"),
        ]
        for card, why in cases:
            self.assertIn(why, ac.problem(card) or "", card)
        fine = [{**c, "header": {**h, "status": {"label": "x" * 40}, "subtitle": None}}, {**c, "state": None},
                {**c, "note": "x" * 600, "note_tone": None, "text": None, "input": {"name": "a"}},
                {**c, "groups": [{"rows": [{"title": "t", "tag": "x" * 40, "state": None, "avatar": None}]}]},
                {**c, "buttons": [{**reply, "label": "x" * 80, "confirm": "x" * 300, "style": None}]},
                {**c, "header": {**h, "avatar": {"mxid": "@a:s.space", "shape": "square"}}}]
        for card in fine:
            self.assertIsNone(ac.problem(card), card)

    def test_groups_rows_and_avatars(self):
        good = ac.group("Chat apps", [ac.row("Discord", state="off", avatar_=ac.avatar(app="discord", shape="square"),
                                             actions=[ac.button("⋯", "menu", items=[
                                                 ac.button("Disconnect", "reply", reply="card:a:b:c:confirmed",
                                                           confirm="Disconnect Discord?")])])])
        self.assertIsNone(ac.problem({**self.card, "groups": [good]}))
        self.assertIsNotNone(ac.problem({**self.card, "groups": [{"label": "x", "rows": [{"state": "on"}]}]}))
        self.assertIsNotNone(ac.problem({**self.card, "groups": [{"label": "x", "rows": [
            {"title": "t", "avatar": {"shape": "round"}}]}]}))

    def test_each_other_shape_the_client_refuses_is_named(self):
        c, h = self.card, self.card["header"]
        reply = {"label": "x", "kind": "reply", "reply": "r"}
        cases = [
            ("not an object", "the card is not an object"),
            ({**c, "header": {**h, "avatar": {"seed": "s", "shape": "oval"}}}, "shape must be round or square"),
            ({**c, "header": {**h, "avatar": {"url": "mxc://[::1"}}}, "must be an mxc:// link"),
            ({**c, "buttons": [{**reply, "style": "loud"}]}, "style must be primary or secondary"),
            ({**c, "buttons": "x"}, "buttons must be a list"),
            ({**c, "header": {**h, "badges": [{"label": "b", "state": "maybe"}]}}, "badges[0] needs a label"),
            ({**c, "header": {**h, "shuffle": {"reply": ""}}}, "shuffle needs a reply"),
            ({**c, "fields": [{"label": "f", "value": 3}]}, "fields[0] needs a label and a value"),
            ({**c, "groups": [{"label": "g"}]}, "groups[0] needs rows"),
            ({**c, "groups": [{"label": "g", "rows": [{"title": "t", "state": "lit"}]}]}, "state must be one of"),
            ({**c, "note_tone": "loud"}, "note_tone must be dim, warn or ok"),
            ({**c, "expires_at": True}, "expires_at must be milliseconds"),
        ]
        for card, why in cases:
            self.assertIn(why, ac.problem(card) or "", card)

    def test_the_builders_refuse_an_empty_avatar_and_mark_an_input_button(self):
        with self.assertRaises(ac.CardError):
            ac.avatar()
        self.assertTrue(ac.button("Save", "reply", reply="card:a:b:c", uses_input=True)["uses_input"])
        self.assertIsNone(ac.parse_reply("card:a#b:c:d"))
        ok = {"access_tier": "owner", "user_id": "not-an-mxid", "channel_kind": "dm"}
        self.assertEqual(ac.owner_may_act(ok), "the reply names no sender")


class Send(unittest.TestCase):
    def test_send_posts_the_card_as_extra_content_and_returns_the_event(self):
        body, card = a_card()
        fake = FakeActions()
        eid = ac.send_card(fake.execute, DM, body, card, operation_id="op-1", reply_to="$ask")
        self.assertEqual(eid, "$ev1")
        action, args, op, room = fake.calls[0]
        self.assertEqual((action, op, room), ("room.message.send", "op-1", DM))
        self.assertEqual(args, {"body": body, "extra_content": {"space.ag2.card": card}, "reply_to": "$ask"})
        ac.send_card(fake.execute, DM, body, card, operation_id="op-2", thread_root="$root")
        self.assertEqual(fake.calls[1][1]["thread_root"], "$root")

    def test_send_key_names_an_answer_by_its_message_and_anything_else_by_the_second(self):
        key = ac.send_key(DM, "$ask", lambda: 1.0)
        self.assertEqual(key, ac.send_key(DM, "$ask", lambda: 99.0), "a retry of one answer: one id")
        self.assertEqual(len({key, ac.send_key(DM, "$other", lambda: 1.0), ac.send_key(ROOM, "$ask", lambda: 1.0)}), 3)
        self.assertEqual((ac.send_key(DM, "", lambda: 7.9), ac.send_key(DM, "", lambda: 8.0)), ("7", "8"))

    def test_a_private_card_goes_only_to_the_owner_dm(self):
        body, card = a_card()
        fake = FakeActions()
        for owner_dm in ("", DM):
            with self.assertRaises(ac.CardPrivacyError):
                ac.send_card(fake.execute, ROOM, body, card, operation_id="op", owner_dm=owner_dm)
        self.assertEqual(fake.calls, [])
        self.assertEqual(ac.send_card(fake.execute, DM, body, card, operation_id="op", owner_dm=DM), "$ev1")

    def test_a_refused_or_held_send_raises(self):
        body, card = a_card()
        for answer in ({"is_error": True, "code": "FORBIDDEN"}, {"status": "pending_approval", "approval_id": "a"},
                       {"result": {}}):
            with self.assertRaises(ac.CardError):
                ac.send_card(FakeActions(answer).execute, DM, body, card, operation_id="op")

    def test_a_bad_card_is_never_sent(self):
        fake = FakeActions()
        with self.assertRaises(ac.CardError):
            ac.send_card(fake.execute, DM, "b", {"kind": "agent_panel"}, operation_id="op")
        with self.assertRaises(ac.CardError):
            ac.send_card(fake.execute, DM, "b", a_card()[1], operation_id="")
        self.assertEqual(fake.calls, [])

    def test_an_update_posts_a_new_card_in_reply_to_the_old_one(self):
        self.assertFalse(ac.EDIT_CARRIES_CARD)
        body, card = a_card(state="done")
        fake = FakeActions()
        eid = ac.update_card(fake.execute, DM, "$old", body, card, operation_id="op-done", owner_dm=DM)
        self.assertEqual(eid, "$ev1")
        self.assertEqual(fake.calls[0][1]["reply_to"], "$old")
        self.assertEqual(fake.calls[0][1]["extra_content"]["space.ag2.card"]["state"], "done")


def task(said: str, **headers) -> str:
    h = {"source": "ag2space", "channel_id": DM, "channel_kind": "dm", "user_id": OWNER, "access_tier": "owner",
         **headers}
    lines = ["id: task-1", "task_layout: mid", f"task: {said}"] + [f"{k}: {v}" for k, v in h.items() if v is not None]
    return "\n".join(lines) + "\n"


class Replies(unittest.TestCase):
    def test_the_words_are_the_sender_s_own(self):
        headers, said = ac.reply_words(task("Get a new link for Pylon"))
        self.assertEqual((said, headers["user_id"]), ("Get a new link for Pylon", OWNER))

    def test_a_reply_quote_in_front_is_stripped(self):
        text = task('[s.space reply context;] {"sender": "@a:s.space", "body": "Card"} [End s.space reply context] '
                    "Get a new link for Pylon")
        self.assertEqual(ac.reply_words(text)[1], "Get a new link for Pylon")

    def test_a_command_parses_only_whole(self):
        self.assertEqual(ac.parse_reply("card:worker-approval:w1:resend"), ac.Reply("worker-approval", "w1", "resend", False))
        self.assertEqual(ac.parse_reply("card:connections:-:x:confirmed").payload, "card:connections:-:x:confirmed")
        for text in ("Add pylon to a room", "please card:worker-approval:w1:resend", "card:a:b", "card:a:b:c:d"):
            self.assertIsNone(ac.parse_reply(text), text)

    def test_a_command_rides_only_on_a_reply_button(self):
        with self.assertRaises(ac.CardError):
            ac.button("Go", "reply", reply="Go", command="not a command")
        card = a_card()[1]
        self.assertIsNotNone(ac.problem({**card, "buttons": [{"label": "x", "kind": "url", "url": "https://a.b",
                                                               "command": "card:a:b:c"}]}))
        self.assertIsNotNone(ac.problem({**card, "buttons": [{"label": "x", "kind": "reply", "reply": "x",
                                                               "command": "x"}]}))

    def test_the_click_header_is_read_only_whole(self):
        good = '{"card_id":"c1","action":"Go"}'
        self.assertEqual(ac.card_click({"card_click": good}), {"card_id": "c1", "action": "Go"})
        for bad in ("", "{broken", "[]", '{"card_id":"c1"}', '{"card_id":"","action":"Go"}',
                    json.dumps({"card_id": "c" * 201, "action": "Go"}), json.dumps({"card_id": "c", "action": "G" * 1001})):
            self.assertIsNone(ac.card_click({"card_click": bad}), bad)

    def test_only_the_owner_in_their_dm_may_act(self):
        ok = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm"}
        self.assertIsNone(ac.owner_may_act(ok, OWNER))
        self.assertIsNotNone(ac.owner_may_act({**ok, "access_tier": "team"}, OWNER))
        self.assertIsNotNone(ac.owner_may_act({**ok, "access_tier": ""}, OWNER))
        self.assertIsNotNone(ac.owner_may_act({**ok, "collaborator": "true"}, OWNER))
        self.assertIsNotNone(ac.owner_may_act({**ok, "user_id": "@other:s.space"}, OWNER))
        self.assertIsNotNone(ac.owner_may_act({**ok, "channel_kind": "room"}, OWNER))
        self.assertIsNone(ac.owner_may_act({**ok, "channel_kind": "room"}, OWNER, dm_only=False))


class Issued(unittest.TestCase):
    """Only the owner's click on a card this agent posted, with a text that card offered, acts."""
    TEXT, COMMAND = "Get a new link for Pylon", "card:worker-approval:w1:resend"
    HANDLER = "skills/worker-pool/scripts/pool_identity.py card-reply"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.card = a_card(state="expired", buttons=[
            ac.button(self.TEXT, "reply", reply=self.TEXT, command=self.COMMAND),
            ac.button("Add Pylon to a room", "reply", reply="Add Pylon to a room"),
            ac.button("+ Connect an app", "connect_picker")])[1]
        self.assertTrue(issued_cards.record(self.ws, "$mine", self.card, room=DM, lane="s_dspace",
                                            handler=self.HANDLER, now=1000.0))

    def ask(self, said=None, *, now=1001.0, click=None, owner=OWNER, **headers):
        said = self.TEXT if said is None else said
        click = {"card_id": self.card["id"], "action": said} if click is None else click
        h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM,
             "reply_to_event": "$mine", "card_click": json.dumps(click) if click else "", **headers}
        return ac.click_verdict(h, said, self.ws, lambda lane: owner if lane == "s_dspace" else "", now=now)

    def forged(self, *a, **kw):
        got = self.ask(*a, **kw)
        self.assertEqual((got.verdict, got.command), (ac.FORGED, None), (a, kw))
        self.assertIn(ac.click_answer(got, "x")["say"], (ac.UNMATCHED_CLICK, ac.UNTAPPED_ACTION))
        return got.why

    def stale(self, *a, **kw):
        """The owner's tap on this agent's card that is no longer live: never acted on, never called forged."""
        got = self.ask(*a, **kw)
        self.assertEqual((got.verdict, got.say), (ac.STALE, ac.STALE_CLICK), (a, kw))
        self.assertEqual(ac.click_answer(got, "x", ("worker-approval",)),
                         {"status": ac.FORGED, "say": ac.STALE_CLICK, "why": got.why, "stale": True,
                          "card": "worker-approval", "run": got.handler or None}, "never None: no handler acts on it")
        return got

    def raw(self, header, said="Retire Pylon", **headers):
        h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM,
             "reply_to_event": "$mine", "card_click": header, **headers}
        return ac.click_verdict(h, said, self.ws, lambda lane: OWNER, now=1001.0)

    def test_a_click_header_that_is_present_but_unusable_is_refused_never_read_as_chat(self):
        said = "Retire Pylon"
        shapes = {"blank id": {"card_id": "", "action": said}, "whitespace id": {"card_id": "  ", "action": said},
                  "blank action": {"card_id": "c1", "action": ""}, "whitespace action": {"card_id": "c1", "action": " \t"},
                  "non-string id": {"card_id": 7, "action": said}, "non-string action": {"card_id": "c1", "action": [said]},
                  "missing id": {"action": said}, "missing action": {"card_id": "c1"}, "a list": ["c1", said],
                  "a string": "c1", "null": None, "oversize id": {"card_id": "c" * 201, "action": said},
                  "oversize action": {"card_id": "c1", "action": "a" * 1001}}
        headers = {name: json.dumps(v) for name, v in shapes.items()}
        headers.update({"bad json": "{broken", "the bridge's stamp": "invalid"})
        for name, header in headers.items():
            for reply_to in ("$mine", "$forged", ""):
                got = self.raw(header, reply_to_event=reply_to)
                self.assertEqual((got.verdict, got.why), (ac.FORGED, "its click header cannot be read"), (name, reply_to))
                self.assertEqual(ac.click_answer(got, said),
                                 {"status": "forged_or_stale_click", "say": ac.UNMATCHED_CLICK, "why": got.why}, name)
            self.assertIsNone(ac.card_click({"card_click": header}), name)
            self.assertTrue(ac.click_tagged({"card_click": header}), name)
        for absent in ({}, {"card_click": ""}, {"card_click": "  "}):
            self.assertFalse(ac.click_tagged(absent))
        self.assertEqual(self.raw("", reply_to_event="").verdict, ac.NOT_A_CARD)

    def test_the_owner_s_click_on_this_agent_s_card_is_its_command(self):
        got = self.ask()
        self.assertEqual(got, ac.Click(ac.COMMAND, ac.Reply("worker-approval", "w1", "resend", False), "", self.HANDLER,
                                       "s_dspace"))
        self.assertIsNone(ac.click_answer(got, self.TEXT, ("worker-approval",)))
        self.assertEqual(ac.click_answer(got, self.TEXT, ("workers",)),
                         {"status": "other_card", "card": "worker-approval", "run": self.HANDLER})

    def test_the_hidden_line_of_a_sealed_tap_is_never_an_ordinary_button_s_words(self):
        click = {"card_id": self.card["id"], "action": self.TEXT}
        self.assertIn("another action", self.forged(self.TEXT + ac.SEALED_LINE_SUFFIX, click=click))
        self.assertIn("another action",
                      self.forged(self.TEXT + ac.SEALED_LINE_SUFFIX, click=dict(click, input_ref="0" * 32)))

    def test_a_tap_that_hands_over_a_sealed_input_shows_its_label_as_hidden_and_is_its_command(self):
        submit, cancel = "Submit code", "Cancel"
        seal = {"alg": ac.SEAL_ALG, "key": "B" + "A" * 86}
        card = ac.build("core-account-add", "pending", title="Add account", body="Sign in.",
                        input_={"name": "code", "label": "Sign-in code", "seal": seal},
                        buttons=[ac.button(submit, "reply", reply=submit, uses_input=True,
                                           command="card:account:core:code.0123456789abcdef"),
                                 ac.button(cancel, "reply", reply=cancel,
                                           command="card:account:core:cancel.0123456789abcdef")])[1]
        self.assertEqual(issued_cards.sealed_offers(card), [submit])
        self.assertTrue(issued_cards.record(self.ws, "$add", card, room=DM, lane="s_dspace", now=1000.0))
        tap = {"card_id": "core-account-add", "action": submit}
        hidden = submit + ac.SEALED_LINE_SUFFIX
        for c in (tap, dict(tap, input_ref="0" * 32)):
            got = self.ask(hidden, click=c, reply_to_event="$add")
            self.assertEqual((got.verdict, got.command), (ac.COMMAND, ac.parse_reply("card:account:core:code.0123456789abcdef")))
        self.assertEqual(self.ask(hidden, click={}, reply_to_event="$add"), ac.Click(ac.WORDS), "typed, it runs nothing")
        self.assertIn("another action", self.forged(cancel + ac.SEALED_LINE_SUFFIX, reply_to_event="$add",
                                                    click={"card_id": "core-account-add", "action": cancel}))
        self.assertIn("another action", self.forged(submit + ": shown", reply_to_event="$add", click=tap))
        self.forged(hidden, click=tap, reply_to_event="$add", user_id="@member:s.space")
        self.forged(hidden, click={"card_id": self.card["id"], "action": submit}, reply_to_event="$add")
        # A card whose box carries no seal hands nothing over: its line stays a mismatch.
        plain = {**card, "id": "core-account-add-plain", "input": {"name": "code", "label": "Sign-in code"}}
        self.assertEqual(issued_cards.sealed_offers(plain), [])
        issued_cards.record(self.ws, "$plain", plain, room=DM, lane="s_dspace", now=1000.0)
        self.assertIn("another action", self.forged(hidden, reply_to_event="$plain",
                                                    click={"card_id": "core-account-add-plain", "action": submit}))

    def test_a_click_on_plain_words_or_a_picker_s_ask_is_the_owner_s_own_words(self):
        for said in ("Add Pylon to a room", "Connect acme crm"):
            got = self.ask(said)
            self.assertEqual(got.verdict, ac.WORDS, said)
            self.assertEqual(ac.click_answer(got, said), {"status": "owner_words", "words": said})
        plain = {**self.card, "id": "no-picker", "buttons": self.card["buttons"][:2]}
        issued_cards.record(self.ws, "$plain", plain, room=DM, lane="s_dspace", now=1000.0)
        self.forged("Connect acme crm", reply_to_event="$plain", click={"card_id": "no-picker", "action": "Connect acme crm"})
        self.forged("Connect ")

    def test_words_with_no_click_and_no_card_action_are_ordinary_chat(self):
        for said, reply_to in (("Retire Pylon", ""), (self.TEXT, "$elsewhere"), ("", "")):
            got = self.ask(said, click={}, reply_to_event=reply_to)
            self.assertEqual(got, ac.Click(ac.NOT_A_CARD), (said, reply_to))
            self.assertEqual(ac.click_answer(got, said), {"status": "not_a_card"})

    def test_untagged_words_in_reply_to_an_issued_card(self):
        for said in ("what's up", "Retire Pylon", "Add Pylon to a room"):
            got = self.ask(said, click={})
            self.assertEqual(got, ac.Click(ac.WORDS), said)
            self.assertEqual(ac.click_answer(got, said), {"status": "owner_words", "words": said})
        got = self.ask(click={})
        self.assertEqual((got.verdict, got.why, got.say),
                         (ac.FORGED, "it is a button's text without a click", ac.UNTAPPED_ACTION))
        self.assertEqual(ac.click_answer(got, self.TEXT)["say"], ac.UNTAPPED_ACTION)
        for kw in ({"user_id": "@member:s.space"}, {"access_tier": "team"}, {"channel_id": ROOM},
                   {"channel_kind": "room"}, {"owner": ""}):
            for said in (self.TEXT, "what's up"):
                self.assertEqual(self.ask(said, click={}, **kw), ac.Click(ac.NOT_A_CARD),
                                 "someone else's words are chat under their own tier, never the owner's")

    def test_card_action_text_without_a_click_is_never_ordinary_chat(self):
        self.assertIn("without a click", self.forged(click={}))
        for reply_to in ("", "$mine", "$elsewhere"):
            got = self.ask(self.COMMAND, click={}, reply_to_event=reply_to)
            self.assertEqual((got.verdict, got.say), (ac.FORGED, ac.UNTAPPED_ACTION), reply_to)

    def test_a_click_that_does_not_match_an_issued_card_is_forged_or_stale(self):
        self.assertIn("another action", self.forged(click={"card_id": self.card["id"], "action": "something else"}))
        for kw in ({"reply_to_event": "$forged"}, {"reply_to_event": ""},
                   {"click": {"card_id": "another-card", "action": self.TEXT}}):
            self.assertIn("does not answer a card I posted", self.forged(**kw))
        self.assertIn("did not offer", self.forged("Retire Pylon"))
        self.forged(self.COMMAND)
        self.assertIn("not in the room", self.forged(channel_id=ROOM))
        self.forged(now=1000.0 + issued_cards.TTL_S + 1)

    def test_anyone_but_the_owner_of_the_card_s_connection_is_refused(self):
        self.forged(user_id="@member:s.space")
        self.forged(access_tier="team")
        self.forged(channel_kind="room")
        self.assertEqual(self.forged(owner=""), "the owner is not known")
        issued_cards.record(self.ws, "$other", {**self.card, "id": "c2"}, room=DM, lane="other", now=1000.0)
        self.forged(reply_to_event="$other", click={"card_id": "c2", "action": self.TEXT})

    def test_the_owner_is_the_one_of_the_connection_the_card_was_posted_on(self):
        rows = [{"instance": "s_dspace", "owner_mxid": "@second:s.space"},
                {"instance": "s_dspace", "owner_mxid": "@worker-owner:s.space", "worker": "w1"},
                {"instance": "primary", "owner_mxid": OWNER}]
        with mock.patch("connections.read_rows", lambda ws=None: rows):
            owner_of = ac.lane_owner(self.ws, "@fallback:s.space")
            self.assertEqual([owner_of(x) for x in ("s_dspace", "primary", "gone", "")],
                             ["@second:s.space", OWNER, "", "@fallback:s.space"])

    def test_a_lane_running_under_a_launch_key_alias_is_its_row_s_owner(self):
        rows = [{"instance": "s_example_org", "owner_mxid": OWNER, "launch_keys": ["AG2_REMOTE_TOKEN_DESKTOP"]},
                {"instance": "w", "owner_mxid": "@worker-owner:s.space", "worker": "w1",
                 "launch_keys": ["AG2_REMOTE_TOKEN_SIDE"]},
                {"instance": "desk", "owner_mxid": "@second:s.space"},
                {"instance": "x", "owner_mxid": "@third:s.space", "launch_keys": ["AG2_REMOTE_TOKEN_DESK"]}]
        with mock.patch("connections.read_rows", lambda ws=None: rows):
            owner_of = ac.lane_owner(self.ws)
            self.assertEqual([owner_of(x) for x in ("desktop", "s_example_org", "side", "desk", "")],
                             [OWNER, OWNER, "", "@second:s.space", ""], "a row's own instance wins over an alias")

    def test_a_card_with_no_lane_is_the_legacy_connection_s_owner(self):
        # A core on the env (legacy) connection has `instance: ""`, and its cards record no lane:
        # a tap on one must reach that row's owner, also through `agent_card.py click` (no default).
        rows = [{"instance": "", "owner_mxid": OWNER},
                {"instance": "", "owner_mxid": "@worker-owner:s.space", "worker": "w1"},
                {"instance": "s-space-1", "owner_mxid": "@other:s.space", "worker": "w2"}]
        with mock.patch("connections.read_rows", lambda ws=None: rows):
            self.assertEqual(ac.lane_owner(self.ws)(""), OWNER)
            self.assertEqual(ac.lane_owner(self.ws, "@fallback:s.space")(""), OWNER)
            # A worker's own card (its model card) is recorded on its exact lane, and only that lane is its.
            self.assertEqual(ac.lane_owner(self.ws, "@fallback:s.space")("s-space-1"), "@other:s.space")
            self.assertEqual(ac.lane_owner(self.ws, "@fallback:s.space")("s-space-2"), "", "no row, no owner")
        with mock.patch.dict(sys.modules, {"connections": None}):
            self.assertEqual(ac.lane_owner(self.ws, "@fallback:s.space")(""), "@fallback:s.space")
            self.assertEqual(ac.lane_owner(self.ws, "@fallback:s.space")("s_dspace"), "")

    def test_a_newer_card_with_the_same_id_replaces_the_older_record(self):
        done = a_card(state="done")[1]
        self.assertFalse(issued_cards.record(self.ws, "$done", done, room=DM, now=1002.0))
        self.stale(now=1003.0)
        self.assertTrue(issued_cards.record(self.ws, "$a", self.card, room=DM, lane="s_dspace", now=1004.0))
        self.assertTrue(issued_cards.record(self.ws, "$b", self.card, room=ROOM, lane="s_dspace", now=1004.0))
        self.assertEqual(sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"]), ["$a", "$b"])
        self.assertTrue(issued_cards.settle(self.ws, "$a"))
        self.assertFalse(issued_cards.settle(self.ws, "$a"))
        self.stale(reply_to_event="$a", now=1005.0)

    def test_a_tap_on_a_replaced_card_acts_through_the_card_that_replaced_it(self):
        want = ac.Click(ac.COMMAND, ac.Reply("worker-approval", "w1", "resend", False), "", self.HANDLER, "s_dspace")
        for n, event in enumerate(("$newer", "$newest"), start=1):  # the same card posted again, twice
            self.assertTrue(issued_cards.record(self.ws, event, self.card, room=DM, lane="s_dspace",
                                                handler=self.HANDLER, now=1000.0 + n))
        self.assertIsNone(issued_cards.live(self.ws, "$mine", now=1003.0))
        self.assertEqual(issued_cards.successor(self.ws, "$mine", now=1003.0)[0], "$newest")
        self.assertEqual(self.ask(now=1003.0), want)
        self.assertEqual(self.ask("Add Pylon to a room", now=1003.0).verdict, ac.WORDS)
        # Forgery protection is that of a live card: the owner, in the card's room and DM, with words it offered.
        for kw in ({"user_id": "@member:s.space"}, {"access_tier": "team"}, {"channel_kind": "room"},
                   {"channel_id": ROOM}, {"owner": ""}, {"click": {"card_id": "another-card", "action": self.TEXT}}):
            self.forged(now=1003.0, **kw)
        self.assertIn("does not answer", self.forged("Retire Pylon", now=1003.0))
        # A newer card that gives the text another command, or none at all: the tap is stale, never acted on.
        other = a_card(state="expired", buttons=[ac.button(self.TEXT, "reply", reply=self.TEXT,
                                                           command="card:worker-approval:w2:resend")])[1]
        issued_cards.record(self.ws, "$other", other, room=DM, lane="s_dspace", handler=self.HANDLER, now=1004.0)
        self.assertEqual(self.stale(now=1005.0).command, want.command, "the stale tap names what it asked")
        self.assertEqual(self.ask(reply_to_event="$other", now=1005.0).command.target, "w2")

    def test_either_acknowledgement_order_keeps_the_same_replacement_record(self):
        ledgers = {}
        for order in (("$old", "$new"), ("$new", "$old")):
            issued_cards.ledger_path(self.ws).unlink()
            issued_at = {"$old": 1001.0, "$new": 1002.0}
            for event in order:  # the platform acknowledged the two sends in this order
                issued_cards.record(self.ws, event, self.card, room=DM, lane="s_dspace", handler=self.HANDLER,
                                    now=1003.0, issued_at=issued_at[event])
            ledger = json.loads(issued_cards.ledger_path(self.ws).read_text())
            ledgers[order] = ledger
            self.assertEqual(issued_cards.successor(self.ws, "$old", now=1004.0)[0], "$new", order)
            self.assertEqual(self.ask(reply_to_event="$old", now=1004.0).verdict, ac.COMMAND, order)
        self.assertEqual(ledgers[("$new", "$old")], ledgers[("$old", "$new")])
        self.assertEqual(sorted(ledgers[("$old", "$new")]["retired"]["$old"]),
                         ["by", "card_id", "expires_at", "handler", "lane", "offers", "picker", "room", "why"])

    def test_a_card_replaced_by_one_on_another_connection_never_acts_through_it(self):
        # The replacing card's connection has another owner, whose check the old card's tap never passed.
        issued_cards.record(self.ws, "$elsewhere", self.card, room=DM, lane="other", handler=self.HANDLER, now=1001.0)
        self.assertEqual(issued_cards.successor(self.ws, "$mine", now=1002.0)[0], "$elsewhere")
        self.stale(now=1002.0)

    def test_a_replayed_event_replaces_nothing_and_a_settled_one_stays_settled(self):
        cards = lambda: sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"])
        issued_cards.record(self.ws, "$a", self.card, room=DM, now=1000.0)
        issued_cards.record(self.ws, "$b", self.card, room=DM, now=1001.0)
        self.assertEqual(cards(), ["$b"])
        # The platform hands back the superseded $a for a retried send: a no-op, $b keeps acting.
        self.assertFalse(issued_cards.record(self.ws, "$a", self.card, room=DM, now=1002.0))
        self.assertEqual(cards(), ["$b"])
        self.forged(reply_to_event="$a", now=1002.5)  # a tap on the superseded card is refused as stale
        # A live card handed back again stays, and replaces nothing.
        self.assertTrue(issued_cards.record(self.ws, "$b", self.card, room=DM, now=1003.0))
        self.assertEqual(cards(), ["$b"])
        # A settled card handed back again stays settled, and the superseded $a still cannot come back.
        self.assertTrue(issued_cards.settle(self.ws, "$b"))
        self.assertFalse(issued_cards.record(self.ws, "$b", self.card, room=DM, now=1004.0))
        self.assertFalse(issued_cards.record(self.ws, "$a", self.card, room=DM, now=1004.0))
        self.assertEqual(cards(), [])
        # A card whose first record never landed (a replay of an event this ledger never saw) is recorded.
        self.assertTrue(issued_cards.record(self.ws, "$c", self.card, room=DM, now=1005.0))
        self.assertEqual(cards(), ["$c"])
        self.assertTrue(issued_cards.record(self.ws, "$c", self.card, room=DM, now=1006.0))
        self.assertEqual(cards(), ["$c"])

    def test_an_edit_replaces_what_its_event_shows_even_after_that_event_was_settled(self):
        cards = lambda: sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"])
        done = a_card(state="done")[1]
        issued_cards.record(self.ws, "$a", self.card, room=DM, now=1000.0)
        # Edited to a card with no buttons: the buttons it replaced stop acting, and a replay cannot revive them.
        self.assertFalse(issued_cards.record(self.ws, "$a", done, room=DM, now=1001.0, edited=True))
        self.assertEqual(cards(), [])
        self.forged(reply_to_event="$a", now=1001.5)
        self.assertFalse(issued_cards.record(self.ws, "$a", self.card, room=DM, now=1002.0), "a replay is no edit")
        self.assertFalse(issued_cards.record(self.ws, "$a", done, room=DM, now=1002.5, edited=True))
        self.assertTrue(issued_cards.issued(self.ws, "$a", DM, now=1002.6), "edited twice, it is still this room's card")
        # Edited again, to a card with buttons: they act at that same event.
        self.assertTrue(issued_cards.record(self.ws, "$a", self.card, room=DM, now=1003.0, edited=True))
        self.assertEqual(cards(), ["$a"])
        self.assertIsNotNone(issued_cards.live(self.ws, "$a", now=1004.0))
        # The ledger knows the events it posted, live or retired, and no other.
        issued_cards.record(self.ws, "$b", self.card, room=DM, now=1005.0)
        self.assertEqual([issued_cards.issued(self.ws, e, now=1006.0) for e in ("$a", "$b", "$other", "")],
                         [True, True, False, False])
        self.assertEqual([issued_cards.issued(self.ws, e, ROOM, now=1006.0) for e in ("$a", "$b")], [False, False],
                         "a card posted in one room is not this agent's card in another")
        # A record that names no room (a ledger written before rooms were kept) vouches for no room.
        issued_cards.record(self.ws, "$c", self.card, now=1007.0)
        self.assertEqual((issued_cards.issued(self.ws, "$c", now=1008.0), issued_cards.issued(self.ws, "$c", DM, now=1008.0)),
                         (True, False))

    def test_a_card_meant_before_a_live_one_of_its_id_is_retired_not_recorded(self):
        cards = lambda: sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"])
        first = issued_cards.intend(self.ws, "op-a", now=1000.0)
        second = issued_cards.intend(self.ws, "op-b", now=1000.0)  # same clock tick: still after the first
        self.assertEqual(issued_cards.intend(self.ws, "op-a", now=1009.0), first, "a retry keeps its first time")
        self.assertLess(first, second)
        self.assertTrue(issued_cards.record(self.ws, "$b", self.card, room=DM, now=1001.0, issued_at=second))
        # $a's first record was lost; its replay arrives later but was meant earlier: $b stays the card.
        self.assertFalse(issued_cards.record(self.ws, "$a", self.card, room=DM, now=1002.0, issued_at=first))
        self.assertEqual(cards(), ["$b"])
        self.assertIsNotNone(json.loads(issued_cards.ledger_path(self.ws).read_text())["intents"].get("op-a"))

    def test_a_retired_id_outlives_its_short_lived_card(self):
        # A confirm card lives 10 minutes; its retirement must outlast that, or a later replay revives it.
        cards = lambda: sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"])
        issued_cards.record(self.ws, "$yes", self.card, room=DM, now=1000.0, ttl_s=600)
        self.assertTrue(issued_cards.settle(self.ws, "$yes", now=1001.0))
        self.assertFalse(issued_cards.record(self.ws, "$yes", self.card, room=DM, now=1605.0, ttl_s=600))
        self.assertIsNone(issued_cards.live(self.ws, "$yes", now=1606.0), "settled past its TTL stays settled")
        # Replaced: A at 0, B at 540, a retry of A at 660 must leave B the live card.
        issued_cards.record(self.ws, "$A", {**self.card, "id": "cf"}, room=DM, now=2000.0, ttl_s=600)
        issued_cards.record(self.ws, "$B", {**self.card, "id": "cf"}, room=DM, now=2540.0, ttl_s=600)
        self.assertFalse(issued_cards.record(self.ws, "$A", {**self.card, "id": "cf"}, room=DM, now=2660.0, ttl_s=600))
        self.assertIsNotNone(issued_cards.live(self.ws, "$B", now=2661.0))
        self.assertIsNone(issued_cards.live(self.ws, "$A", now=2661.0))
        self.assertEqual(cards(), ["$B"])

    def test_retired_ids_and_intents_are_not_trimmed_with_the_live_cards(self):
        with mock.patch.object(issued_cards, "MAX_CARDS", 2):
            for i in range(4):
                issued_cards.intend(self.ws, f"op{i}", now=1000.0 + i)
                issued_cards.record(self.ws, f"$r{i}", self.card, room=DM, now=1000.0 + i)
            doc = json.loads(issued_cards.ledger_path(self.ws).read_text())
            self.assertLessEqual({"$r0", "$r1", "$r2"}, set(doc["retired"]), "live cap of 2 evicts no retired id")
            self.assertEqual(len(doc["intents"]), 4)
            self.assertFalse(issued_cards.record(self.ws, "$r0", self.card, room=DM, now=1010.0))
        with mock.patch.object(issued_cards, "MAX_RETIRED", 2):
            issued_cards.record(self.ws, "$r9", self.card, room=DM, now=1011.0)
            self.assertEqual(len(json.loads(issued_cards.ledger_path(self.ws).read_text())["retired"]), 2)

    def test_a_record_expires_and_the_ledger_keeps_only_live_cards(self):
        self.assertLessEqual(issued_cards.TTL_S, 3 * 86400)
        issued_cards.record(self.ws, "$later", {**self.card, "id": "later"}, now=1000.0 + issued_cards.TTL_S + 1)
        kept = json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"]
        self.assertEqual(list(kept), ["$later"])
        issued_cards.ledger_path(self.ws).unlink()
        with mock.patch.object(issued_cards, "MAX_CARDS", 2):
            for i in range(3):
                issued_cards.record(self.ws, f"$n{i}", {**self.card, "id": f"c{i}"}, now=2000.0 + i)
        self.assertEqual(sorted(json.loads(issued_cards.ledger_path(self.ws).read_text())["cards"]), ["$n1", "$n2"])

    def test_every_unambiguous_reply_is_recorded_with_its_command_or_as_plain_words(self):
        cmd = lambda text, c: ac.button(text, "reply", reply=text, command=c)
        card = a_card(shuffle_reply="Shuffle", buttons=[cmd("Pause Pylon", "card:workers:w1:pause"),
                      cmd("Pause Quill", "card:workers:w2:pause"), cmd("Pause Quill", "card:workers:w3:pause"),
                      ac.button("+ New worker", "reply", reply="create a worker"),
                      ac.button("Open", "url", url="https://s.space/x")],
                      footer_link=cmd("Restart Pylon", "card:workers:w1:restart"),
                      groups=[ac.group("g", [ac.row("t", actions=[ac.button("⋯", "menu", items=[
                          cmd("Retire Pylon", "card:workers:w1:retire")])])])])[1]
        self.assertEqual(issued_cards.offered(card), {"Pause Pylon": "card:workers:w1:pause",
                                                      "Restart Pylon": "card:workers:w1:restart",
                                                      "Retire Pylon": "card:workers:w1:retire",
                                                      "create a worker": "", "Shuffle": ""})
        self.assertFalse(issued_cards.record(self.ws, "$plain", a_card()[1]))
        self.assertFalse(issued_cards.record(self.ws, "not-an-event", card))
        self.assertFalse(issued_cards.has_picker(card))

    def test_an_unreadable_ledger_holds_no_card(self):
        issued_cards.ledger_path(self.ws).write_text("{broken")
        self.forged()
        issued_cards.ledger_path(self.ws).write_text(json.dumps({"cards": []}))
        self.assertIsNone(issued_cards.live(self.ws, "$mine"))
        issued_cards.ledger_path(self.ws).write_text(json.dumps({"cards": {"$mine": {
            "card_id": self.card["id"], "offers": [self.TEXT], "expires_at": 1e18}}}))
        self.assertIsNone(issued_cards.live(self.ws, "$mine"))
        issued_cards.ledger_path(self.ws).write_text(json.dumps({"cards": {"$mine": {
            "card_id": self.card["id"], "offers": {self.TEXT: "not a command"}, "room": DM, "lane": "s_dspace",
            "expires_at": 1e18}}}))
        self.assertEqual(self.forged(), "its command is unreadable")

    def test_the_cli_records_a_posted_message_payload(self):
        def run(stdin, *argv):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out):
                rc = issued_cards.main(["record", "--workspace", str(self.ws), *argv])
            return rc, json.loads(out.getvalue())
        message = json.dumps({"body": "b", "extra_content": {"space.ag2.card": {**self.card, "id": "cli"}}})
        self.assertEqual(run(message, "--event-id", "$cli", "--room", DM, "--lane", "s_dspace", "--handler", "h"),
                         (0, {"recorded": True}))
        entry = issued_cards.live(self.ws, "$cli")
        self.assertEqual((entry["room"], entry["lane"], entry["handler"], entry["offers"][self.TEXT]),
                         (DM, "s_dspace", "h", self.COMMAND))
        self.assertEqual(run("{}", "--event-id", "$x"), (1, {"recorded": False}))
        self.assertEqual(run("nope", "--event-id", "$x")[0], 2)


class PlatformTaps(unittest.TestCase):
    """A card the platform posts as this agent and draws itself is in no record: a declared family's tap
    is the owner's own words when everything about it holds, and forged or stale otherwise."""
    CARD_ID = "onboarding-agents:gs-3f9a1c0e2b7d"
    FAMILY = {"card_id_prefix": "onboarding-agents:", "taps": {"continue": "Continue", "later": "I'll do the rest later"}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.taps = ac.tap_families([("guided-setup", [self.FAMILY])])

    def ask(self, said="Continue", action="continue", *, card_id=None, owner=OWNER, taps=None, **headers):
        h = {"id": "task-s_dspace~t1", "access_tier": "owner", "user_id": OWNER, "channel_kind": "dm",
             "channel_id": DM, "reply_to_event": "$agents", "reply_to_me": "True",
             "card_click": json.dumps({"card_id": card_id or self.CARD_ID, "action": action}), **headers}
        h = {k: v for k, v in h.items() if v is not None}
        return ac.click_verdict(h, said, self.ws, lambda lane: owner if lane == "s_dspace" else "",
                                platform_taps=self.taps if taps is None else taps)

    def forged(self, *a, **kw):
        got = self.ask(*a, **kw)
        self.assertEqual((got.verdict, got.command), (ac.FORGED, None), (a, kw))
        self.assertEqual(ac.click_answer(got, "x")["say"], ac.UNMATCHED_CLICK, (a, kw))
        return got.why

    def test_the_owner_s_tap_is_their_own_words_never_a_command(self):
        for action, words in self.FAMILY["taps"].items():
            got = self.ask(words, action)
            self.assertEqual(got, ac.Click(ac.WORDS), action)
            self.assertEqual(ac.click_answer(got, words), {"status": "owner_words", "words": words})
        self.assertEqual(self.ask(reply_to_me="true").verdict, ac.WORDS, "the broker's string form too")

    def test_undeclared_the_tap_is_refused_as_before(self):
        self.assertIn("another action", self.forged(taps={}))

    def test_another_family_or_an_id_that_is_not_plain_is_not_this_family(self):
        for card_id in ("onboarding-room:gs-3f9a1c0e2b7d", "onboarding-agents:", "onboarding-agents:a b",
                        "onboarding-agents:a:b", "xonboarding-agents:gs-1", "Onboarding-agents:gs-1"):
            self.forged(card_id=card_id)

    def test_an_action_outside_the_map_or_other_words_are_refused(self):
        for said, action in (("Continue", "Continue"), ("Continue", "skip"), ("I'll do the rest later", "continue"),
                             ("continue", "continue"), ("Continue please", "continue"), ("", "continue")):
            self.assertIn("another action than the words", self.forged(said, action), (said, action))

    def test_it_must_answer_a_message_the_broker_says_this_agent_sent(self):
        for kw in ({"reply_to_me": "False"}, {"reply_to_me": None}, {"reply_to_me": "yes"},
                   {"reply_to_event": ""}, {"reply_to_event": None}, {"reply_to_event": "agents"}):
            self.assertEqual(self.forged(**kw), "it does not answer a message I sent", kw)

    def test_only_the_owner_of_this_connection_in_their_dm_may_tap(self):
        for kw in ({"user_id": "@member:s.space"}, {"access_tier": "team"}, {"access_tier": None},
                   {"collaborator": "true"}, {"channel_kind": "room"}, {"channel_kind": None}):
            self.forged(**kw)
        self.assertEqual(self.forged(owner=""), "the owner is not known")
        self.assertEqual(self.forged(id="task-other~t1"), "the owner is not known", "another connection's owner")

    def test_a_declaration_is_kept_only_whole_and_unambiguous(self):
        f = self.FAMILY
        bad = [{**f, "card_id_prefix": "onboarding-agents"}, {**f, "card_id_prefix": "Onboarding:"},
               {**f, "card_id_prefix": "a:b:"}, {**f, "taps": {}}, {**f, "taps": {"Continue": "Continue"}},
               {**f, "taps": {"go": "two\nlines"}}, {**f, "taps": {"go": " Go"}}, {**f, "taps": {"go": ""}},
               {**f, "taps": {"go": "card:workers:w1:pause"}}, {**f, "taps": {f"a{i}": "x" for i in range(7)}},
               {**f, "taps": {"go": 7}}, {"taps": f["taps"]}, "onboarding-agents:"]
        for family in bad:
            self.assertEqual(ac.tap_families([("s", [family])]), {}, family)
        self.assertEqual(ac.tap_families([("s", f)]), {}, "the field is a list of families")
        self.assertEqual(ac.tap_families([("a", [f]), ("b", [f])]), {"onboarding-agents:": f["taps"]})
        other = {**f, "taps": {"continue": "Go on"}}
        self.assertEqual(ac.tap_families([("a", [f]), ("b", [other])]), {}, "two maps for one prefix: none")
        self.assertEqual(ac.tap_families(None), {})

    def test_a_card_this_agent_posted_settled_replaced_or_expired_is_never_a_platform_card(self):
        def offer(event, now=1000.0):
            card = ac.build("onboarding-agents:mine", "pending", title="t", body="b", buttons=[
                ac.button("Continue", "reply", reply="Continue", command="card:worker-approval:w1:resend")])[1]
            issued_cards.record(self.ws, event, card, room=DM, lane="s_dspace", now=now)

        def tap(event, now, action="continue"):
            h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM, "reply_to_me": "true",
                 "id": "task-s_dspace~t1", "reply_to_event": event,
                 "card_click": json.dumps({"card_id": "onboarding-agents:mine", "action": action})}
            return ac.click_verdict(h, "Continue", self.ws, lambda lane: OWNER, now=now, platform_taps=self.taps)

        self.assertEqual(tap("$fresh", 1001.0).verdict, ac.WORDS, "an event the ledger never saw: the platform's")
        offer("$settled")
        self.assertTrue(issued_cards.settle(self.ws, "$settled", now=1001.0))
        offer("$replaced", now=1000.0)
        offer("$newer", now=1002.0)
        offer("$expired", now=1003.0)
        later = 1003.0 + issued_cards.TTL_S + 1
        for event, now in (("$settled", 1004.0), ("$replaced", 1004.0), ("$expired", later)):
            self.assertTrue(issued_cards.known(self.ws, event, now=now), event)
            self.assertIsNone(issued_cards.live(self.ws, event, now=now), event)
            self.assertEqual(tap(event, now).verdict, ac.FORGED, event)
        self.assertEqual([issued_cards.known(self.ws, e, now=1004.0) for e in ("$newer", "$fresh", "")],
                         [True, False, False])
        # Its own button's tap on a replaced or finished card: acted through the newer card, or out of date.
        self.assertEqual(tap("$replaced", 1004.0, "Continue").verdict, ac.COMMAND)
        self.assertEqual(tap("$settled", 1004.0, "Continue").verdict, ac.STALE)

    def test_a_card_this_agent_recorded_keeps_its_own_rules_whatever_its_id(self):
        text, command = "Get a new link for Pylon", "card:worker-approval:w1:resend"
        card = ac.build("onboarding-agents:mine", "pending", title="t", body="b",
                        buttons=[ac.button(text, "reply", reply=text, command=command)])[1]
        issued_cards.record(self.ws, "$agents", card, room=DM, lane="s_dspace", now=1000.0)
        h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM, "reply_to_me": "true",
             "id": "task-s_dspace~t1", "reply_to_event": "$agents"}
        ours = dict(h, card_click=json.dumps({"card_id": card["id"], "action": text}))
        got = ac.click_verdict(ours, text, self.ws, lambda lane: OWNER, now=1001.0, platform_taps=self.taps)
        self.assertEqual(got.verdict, ac.COMMAND, "its own command, not the family's words")
        plain = "onboarding-agents:w1"
        self.assertEqual(ac.click_verdict(dict(h, card_click=json.dumps({"card_id": plain, "action": "continue"})),
                                          "Continue", self.ws, lambda lane: OWNER, now=1001.0,
                                          platform_taps=self.taps).verdict,
                         ac.FORGED, "a family's click on an event this agent recorded is that record's to judge")


class ChoiceRow(unittest.TestCase):
    def test_a_choice_row_is_its_value_and_one_change_menu_the_one_in_use_marked(self):
        items = [ac.current_item("Codex", "Switch to Codex", ac.reply("runtime", "core", "codex")),
                 ac.button("Claude Code", "reply", reply="Switch to Claude Code")]
        row = ac.choice_row("Runs on", "Codex", items)
        self.assertEqual(row, {"title": "Runs on", "subtitle": "Codex", "actions": [
            {"label": "Change", "kind": "menu", "items": [
                {"label": "Codex (current)", "kind": "reply", "reply": "Switch to Codex",
                 "command": "card:runtime:core:codex", "disabled": True},
                {"label": "Claude Code", "kind": "reply", "reply": "Switch to Claude Code"}]}]})
        _, card = a_card(groups=[{"rows": [row]}])
        self.assertIsNone(ac.problem(card))

    def test_an_unknown_value_is_left_out_and_a_long_one_keeps_its_mark(self):
        long = ac.current_item("x" * 200, "Use it")
        self.assertEqual(len(long["label"]), ac.LIMITS["label"])
        self.assertTrue(long["label"].endswith(" (current)"))
        self.assertNotIn("command", long)
        row = ac.choice_row("Account", "", [long])
        self.assertNotIn("subtitle", row)
        _, card = a_card(groups=[{"rows": [row]}])
        self.assertIsNone(ac.problem(card))


class Dispatch(Issued):
    """`agent_card.py click`: the one place a task is matched to a card, for every card."""

    def run_click(self, said, *, click=None, **headers):
        click = {"card_id": self.card["id"], "action": said} if click is None else click
        h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM,
             "reply_to_event": "$mine", **headers}
        path = self.ws / "task.txt"
        path.write_text("\n".join(["id: task-1", "task_layout: mid"] + [f"{k}: {v}" for k, v in h.items()]
                                  + ([f"card_click: {json.dumps(click)}"] if click else [])
                                  + [f"task: {said}", "source: ag2space"]) + "\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch("connections.read_rows", lambda ws=None: [{"instance": "s_dspace", "owner_mxid": OWNER}]), \
                mock.patch.object(issued_cards.time, "time", lambda: 1001.0):
            rc = ac.main(["click", "--task-file", str(path), "--workspace", str(self.ws)])
        return rc, json.loads(out.getvalue())

    def test_each_verdict_is_one_json_line(self):
        self.assertEqual(self.run_click(self.TEXT),
                         (0, {"status": "command", "card": "worker-approval", "run": self.HANDLER}))
        self.assertEqual(self.run_click("Add Pylon to a room"),
                         (0, {"status": "owner_words", "words": "Add Pylon to a room"}))
        self.assertEqual(self.run_click("good morning", click={}), (0, {"status": "owner_words", "words": "good morning"}))
        self.assertEqual(self.run_click("good morning", click={}, reply_to_event=""), (0, {"status": "not_a_card"}))
        rc, out = self.run_click(self.TEXT, click={})
        self.assertEqual((rc, out["status"], out["say"]), (1, "forged_or_stale_click", ac.UNTAPPED_ACTION))
        rc, out = self.run_click("Retire Pylon", click={"card_id": "  ", "action": "Retire Pylon"})
        self.assertEqual((rc, out["status"], out["say"]), (1, "forged_or_stale_click", ac.UNMATCHED_CLICK))
        rc, out = self.run_click("Retire Pylon")
        self.assertEqual((rc, out["status"], out["say"]), (1, "forged_or_stale_click", ac.UNMATCHED_CLICK))
        rc, out = self.run_click(self.TEXT, user_id="@member:s.space")
        self.assertEqual((rc, out["status"]), (1, "forged_or_stale_click"))

    def test_a_tap_on_a_card_posted_on_the_legacy_connection_is_its_command(self):
        # 2026-11-22 VM: a Codex core on the env connection (instance "") posted the model card with
        # lane ""; the owner's tap came back "I couldn't match that button" (owner not known).
        issued_cards.record(self.ws, "$legacy", {**self.card, "id": "legacy"}, room=DM, lane="",
                            handler=self.HANDLER, now=1000.0)
        out = io.StringIO()
        path = self.ws / "task.txt"
        h = {"access_tier": "owner", "user_id": OWNER, "channel_kind": "dm", "channel_id": DM,
             "reply_to_event": "$legacy"}
        path.write_text("\n".join(["id: task-1", "task_layout: mid"] + [f"{k}: {v}" for k, v in h.items()]
                                  + [f"card_click: {json.dumps({'card_id': 'legacy', 'action': self.TEXT})}",
                                     f"task: {self.TEXT}", "source: ag2space"]) + "\n")
        with contextlib.redirect_stdout(out), \
                mock.patch("connections.read_rows", lambda ws=None: [{"instance": "", "owner_mxid": OWNER}]), \
                mock.patch.object(issued_cards.time, "time", lambda: 1001.0):
            rc = ac.main(["click", "--task-file", str(path), "--workspace", str(self.ws)])
        self.assertEqual((rc, json.loads(out.getvalue())),
                         (0, {"status": "command", "card": "worker-approval", "run": self.HANDLER}))

    def test_a_handler_that_is_not_a_skill_script_is_not_printed(self):
        issued_cards.record(self.ws, "$odd", {**self.card, "id": "odd"}, room=DM, lane="s_dspace",
                            handler="rm -rf / ; skills/x/scripts/y.py", now=1000.0)
        rc, out = self.run_click(self.TEXT, reply_to_event="$odd", click={"card_id": "odd", "action": self.TEXT})
        self.assertEqual((rc, out), (0, {"status": "command", "card": "worker-approval", "run": None}))

    def test_a_stale_tap_goes_to_its_card_s_handler_or_gets_the_out_of_date_line(self):
        # The card's handler answers it (with a fresh card); it is told it is stale, and no handler acts on it.
        self.assertTrue(issued_cards.settle(self.ws, "$mine", now=1000.5))
        self.assertEqual(self.run_click(self.TEXT),
                         (0, {"status": "command", "card": "worker-approval", "run": self.HANDLER, "stale": True}))
        issued_cards.record(self.ws, "$bare", {**self.card, "id": "bare"}, room=DM, lane="s_dspace", now=1000.0)
        issued_cards.settle(self.ws, "$bare", now=1000.5)
        rc, out = self.run_click(self.TEXT, reply_to_event="$bare", click={"card_id": "bare", "action": self.TEXT})
        self.assertEqual((rc, out["status"], out["say"]), (1, "forged_or_stale_click", ac.STALE_CLICK))

    def test_an_unreadable_task_and_the_default_workspace(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("workspace_default.resolve_workspace", lambda: str(self.ws)):
            rc = ac.main(["click", "--task-file", str(self.ws / "absent.txt")])
        self.assertEqual((rc, json.loads(out.getvalue())["status"]), (2, "refused"))


if __name__ == "__main__":
    unittest.main()
