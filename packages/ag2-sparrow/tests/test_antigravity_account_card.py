#!/usr/bin/env python3
"""Antigravity's account card (adapters/antigravity/agy_account.py) in the owner's DM: "Switch account" and "Use API key"
are done in the card on the computer that runs the agent (no code or key is ever taken in chat), "Stop using API key" removes the key, the turn
after a switch says which account agy now uses, and a quota error shows the card in the owner's DM once per limit.

Driven through the connector against tests/agy_stub_acp.py, with the Keychain faked, dummy codes and keys only.

Run:
    python3 -m pytest -q packages/ag2-sparrow/tests/test_antigravity_account_card.py
"""
import calendar
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
import _helpers  # noqa: E402,F401 - no test reaches the real Keychain
import test_antigravity_adapter as ta  # noqa: E402  (its hermetic env and Work)

from ag2_sparrow import account_request, account_switch, connector_cards, desktop_accounts, model_switch  # noqa: E402
from ag2_sparrow.adapters.antigravity import agy_account, agy_usage, antigravity_connector as gc, gemini_key as gk  # noqa: E402

CODE = "4/0A" + "d" * 40                # shaped like a Google sign-in code; not a real one
DUMMY_KEY = "AIza" + "D" * 35            # shaped like a Google API key; not a real one
AGENT = "@agy-bot:s.space"
DM = "!dm:s.space"


def setUpModule():
    ta.setUpModule()


def tearDownModule():
    ta.tearDownModule()


class AccountCardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = ta.Work(self.tmp.name)
        self.keychain = {"saved": False}
        self.cleared, self.logs = [], []
        self.connector = None
        patches = [
            mock.patch.object(gk, "key_saved", lambda agent_id, **kw: agent_id == AGENT and self.keychain["saved"]),
            mock.patch.object(gk, "clear_key", self.fake_clear),
            mock.patch.object(gk, "gemini_api_key_from_app", lambda agent_id="", **kw: ""),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def fake_clear(self, agent_id, **kw):
        self.cleared.append(agent_id)
        if self.keychain.get("broken"):
            return gk.FAILED
        was = self.keychain["saved"]
        self.keychain["saved"] = False
        return gk.REMOVED if was else gk.ABSENT

    def serve(self):
        """One task on one long-lived connector, its log kept."""
        a = self.w.args("--agent-id", AGENT)
        if self.connector is None:
            self.connector = gc.Connector(a)
        else:
            self.connector.args = a
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.connector.serve()
        self.logs.append(err.getvalue())
        return err.getvalue()

    def dm(self, tid, body, reply_to="", click="", tier="owner", collaborator=False, kind="dm"):
        lines = ["id: " + tid, "timestamp: 2026-11-22T00:00:00Z", "source: ag2space", "channel_id: " + DM,
                 "channel_kind: " + kind, "source_message_id: $m-" + tid, "user_id: @alice:s.space",
                 "access_tier: " + tier] + (["collaborator: true"] if collaborator else [])
        if reply_to:
            lines.append("reply_to_event: " + reply_to)
        if click:
            lines.append("card_click: " + json.dumps({"card_id": account_switch.CARD, "action": click}))
        (self.w.root / "tasks" / (tid + ".txt")).write_text("\n".join(lines + ["task: " + body]) + "\n",
                                                            encoding="utf-8")

    def posted(self, event="$card1"):
        sent = []
        connector_cards.Poster(Path(str(self.w.root) + ".bridge") / "state",
                               lambda p: sent.append(p) or {"ok": True, "event_id": event}, log=lambda line: None).sweep()
        return [s["extra_content"]["space.ag2.card"] for s in sent]

    def menu(self, ask="换账号", event="$card1"):
        self.dm("task-ask", ask)
        self.serve()
        self.assertEqual(self.w.result("task-ask"), account_switch.ANSWERED)
        (card,) = self.posted(event)
        return card

    def tap(self, tid, card, label, event="$card1", **kw):
        said = next(b["reply"] for b in card["buttons"] if b["label"] == label)
        self.dm(tid, said, reply_to=event, click=said, **kw)
        return self.serve()

    def prompts(self):
        return [r for r in self.w.records() if r.get("method") == "session/prompt"]

    def everything_written(self):
        """Every file the connector or the bridge queue holds, and every log line: where a secret must not be."""
        out = list(self.logs)
        for top in (self.w.root, Path(str(self.w.root) + ".bridge")):
            for p in top.rglob("*"):
                if p.is_file():
                    out.append(p.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(out)

    # ── A1 ──
    def test_asking_in_words_shows_the_card_with_switch_and_api_key(self):
        for n, ask in enumerate(("换账号", "switch account", "用 API key", "/account")):
            self.dm("task-%d" % n, ask)
            self.serve()
            (card,) = self.posted("$c%d" % n)
            self.assertEqual([b["label"] for b in card["buttons"]], ["Switch account", "Use API key"], ask)
        self.assertEqual(self.prompts(), [], "asking for the card never reaches agy")

    def test_asking_which_account_shows_the_card_and_a_card_that_cannot_be_built_is_said_once_in_words(self):
        for n, ask in enumerate(("agy account, can you see it?", "which account are you using?", "你用的哪个账号")):
            self.dm("task-w%d" % n, ask)
            self.serve()
            self.assertEqual(self.w.result("task-w%d" % n), account_switch.ANSWERED, ask)
            self.assertEqual(len(self.posted("$w%d" % n)), 1, ask)
        # The ask goes through the card desk, as every card's does: a card the rules refuse to build is
        # answered once in words, and the task is not failed or handed to agy.
        with mock.patch.object(agy_account.AgyAccount, "offer", side_effect=ValueError("a name the card rules refuse")):
            self.dm("task-refused", "which account are you using?")
            self.serve()
        self.assertIn("I could not show the account card", self.w.result("task-refused"))
        self.assertEqual(self.posted("$none"), [])
        # Another account is agy's to answer.
        self.dm("task-other", "create an account on github")
        self.serve()
        self.assertEqual(len(self.prompts()), 1, "only that one reached agy")

    def test_the_card_is_english_and_carries_the_marker_for_the_in_card_controls(self):
        card = self.menu()
        self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT})
        self.assertEqual(card["header"]["title"], "Antigravity account")
        self.assertTrue(card["text"].endswith(agy_account.BELOW), card["text"])
        self.assertEqual(agy_account.elsewhere("Antigravity"),
                         "Open this on the computer that runs Antigravity to switch account.")
        self.tap("task-key", card, "Use API key")
        (info,) = self.posted("$card2")
        self.assertNotIn("account_controls", info, "a notice is not the account card")
        for said in (card, info):
            self.assertFalse(re.search(r"[\u4e00-\u9fff]", json.dumps(said, ensure_ascii=False)), said)

    # ── A2 ──
    def test_switch_is_done_in_the_card_and_starts_nothing_here(self):
        card = self.menu()
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("nothing is run")):
            self.tap("task-switch", card, "Switch account")
        (info,) = self.posted("$card2")
        self.assertIn(agy_account.elsewhere(gc.NAME), info["text"])
        self.assertNotIn("Settings", info["text"])
        self.assertIn("Never send a sign-in code in this chat", info["text"])
        self.assertIn(agy_account.SHARED, info["text"])
        self.assertFalse(info.get("buttons"), "no input box and no link: no secret travels through the card")
        self.assertEqual(self.prompts(), [])

    def test_a_sign_in_code_sent_in_chat_is_never_taken_nor_passed_on(self):
        card = self.menu()
        self.tap("task-switch", card, "Switch account")
        self.posted("$card2")
        for n, body in enumerate((CODE, "http://localhost:51121/oauth2callback?state=s1&code=%s&scope=x" % CODE)):
            self.dm("task-code%d" % n, body)
            self.serve()
            self.assertIn("Please delete it from the chat", self.w.result("task-code%d" % n))
        self.assertEqual(self.prompts(), [], "the code never reaches agy")
        self.assertEqual(self.posted("$x"), [], "and nothing acts on it")
        self.assertNotIn(CODE, "\n".join(self.logs) + json.dumps(self.w.metrics()) + self.state_text())

    def state_text(self):
        return "\n".join(p.read_text(encoding="utf-8", errors="replace")
                         for p in (self.w.root / "state").rglob("*") if p.is_file())

    def test_the_turn_after_a_switch_says_which_account_agy_now_uses(self):
        (self.w.home / "account").write_text("alice@example.com")
        self.dm("task-1", "STUB:TEXT hi")
        self.serve()
        self.assertEqual(self.w.result("task-1"), "hello from agy-stub\n", "the first account seen is only kept")
        (self.w.home / "account").write_text("bob@example.com")
        self.dm("task-2", "STUB:TEXT hi")
        self.serve()
        self.assertTrue(self.w.result("task-2").startswith(gc.quoted("(Switched to the b…@example.com account.)").strip()))
        self.assertIn("hello from agy-stub", self.w.result("task-2"))
        self.dm("task-3", "STUB:TEXT hi")
        self.serve()
        self.assertEqual(self.w.result("task-3"), "hello from agy-stub\n")
        card = self.menu()
        self.assertIn("b…@example.com", card["text"])
        self.assertNotIn("bob@example.com", self.state_text())

    def test_a_tap_that_is_not_the_owners_changes_nothing(self):
        self.keychain["saved"] = True
        card = self.menu()
        self.tap("task-team", card, "Stop using API key", tier="team", collaborator=True)
        self.assertIn("couldn't match that button", self.w.result("task-team"))
        self.tap("task-guest", card, "Switch account", tier="guest")
        self.assertEqual((self.cleared, self.posted("$x")), ([], []))

    # ── A3 ──
    def test_api_key_is_entered_in_the_card_and_a_key_sent_here_is_never_passed_on(self):
        card = self.menu()
        self.tap("task-key", card, "Use API key")
        (info,) = self.posted("$card2")
        self.assertIn("Open this on the computer that runs Antigravity", info["text"])
        for n, body in enumerate(("my key " + DUMMY_KEY, "my key [REDACTED-Google API Key]")):
            self.dm("task-paste%d" % n, body)
            self.serve()
            self.assertIn("did not pass it to Antigravity", self.w.result("task-paste%d" % n))
        self.assertEqual(self.prompts(), [])
        self.assertNotIn(DUMMY_KEY, "\n".join(self.logs) + json.dumps(self.w.metrics()))

    def test_with_a_saved_key_stop_removes_only_this_agents_item(self):
        self.keychain["saved"] = True
        card = self.menu()
        self.assertIn("Gemini API key", card["text"])
        self.assertEqual([b["label"] for b in card["buttons"]], ["Switch account", "Use API key", "Stop using API key"])
        self.tap("task-stop", card, "Stop using API key")
        self.assertEqual(self.cleared, [AGENT])
        (done,) = self.posted("$card2")
        self.assertEqual(done["state"], "done")

    def test_a_keychain_failure_is_said_as_one_never_as_removed(self):
        self.keychain.update(saved=True, broken=True)
        card = self.menu()
        self.tap("task-stop", card, "Stop using API key")
        (said,) = self.posted("$card2")
        self.assertEqual(said["state"], "error")
        self.assertIn("could not delete the API key", said["text"])
        self.assertNotIn("Stopped using the API key", said["text"])
        self.assertEqual(self.w.metrics()[-1]["card"], "account-key-not-cleared")

    def test_stop_on_an_older_card_after_the_key_is_gone_changes_nothing_and_says_so(self):
        self.keychain["saved"] = True
        card = self.menu()
        self.tap("task-stop1", card, "Stop using API key")
        self.posted("$card2")
        self.tap("task-stop2", card, "Stop using API key")
        (said,) = self.posted("$card3")
        self.assertIn("has no saved API key", said["text"])
        self.assertNotIn("Stopped using the API key", said["text"])
        self.assertEqual(self.w.metrics()[-1]["card"], "account-key-absent")

    def test_the_switch_notice_is_said_only_in_the_owners_dm(self):
        (self.w.home / "account").write_text("alice@example.com")
        self.dm("task-1", "STUB:TEXT hi")
        self.serve()
        (self.w.home / "account").write_text("bob@example.com")
        self.dm("task-room", "STUB:TEXT hi", kind="room")
        self.serve()
        self.assertEqual(self.w.result("task-room"), "hello from agy-stub\n", "never in a room with other people")
        self.dm("task-collab", "STUB:TEXT hi", tier="team", collaborator=True)
        self.serve()
        self.assertNotIn("Switched to the", self.w.result("task-collab"))
        self.dm("task-dm", "STUB:TEXT hi")
        self.serve()
        self.assertIn("Switched to the b…@example.com account", self.w.result("task-dm"), "the DM is told once it is back there")
        self.assertEqual(self.posted("$x"), [], "and no card goes anywhere")

    # ── A4 ──
    def outbox(self):
        folder = Path(str(self.w.root) + ".bridge") / "state" / "agent-cards" / "outbox"
        return [json.loads(p.read_text()) for p in sorted(folder.iterdir())] if folder.is_dir() else []

    def test_a_quota_error_queues_an_account_card_to_the_owner_dm_on_each_message_and_before_any_card_asked_for(self):
        self.dm("task-q1", "STUB:QUOTA hi")
        self.serve()
        (queued,) = self.outbox()
        card = queued["card"]
        self.assertEqual((queued["room"], card["id"], card["state"]), (DM, account_switch.CARD, "pending"))
        self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT, "limit": True})
        self.assertEqual(card["text"], "Antigravity has reached its usage limit (it does not say when that resets), so "
                                       "I can't answer until then. Switch to another account or an API key to go on "
                                       "now. I'm using this computer's Google sign-in. Switch this agent's account or "
                                       "API key below.")
        self.assertEqual([b["label"] for b in card["buttons"]], ["Switch account", "Use API key"])
        self.assertEqual(self.w.result("task-q1"), gc.LIMITED_NO_SEND, "the card is the notice: no error line")
        self.dm("task-q2", "STUB:QUOTA again")
        self.serve()
        self.assertEqual([q["card"]["text"] for q in self.outbox()], [card["text"]] * 2, "each message, its card")
        self.assertEqual(self.w.result("task-q2"), gc.LIMITED_NO_SEND)
        self.assertEqual(len(self.posted("$q1")), 2)
        # Asked in a room: the card goes to the DM, the room gets no error line.
        self.dm("task-q3", "STUB:QUOTA and again", kind="room")
        self.serve()
        (there,) = self.outbox()
        self.assertNotIn("I'm using", there["card"]["text"], "in a room the card names no account")
        self.assertEqual(("account_controls" in there["card"], there["card"].get("buttons")), (False, None),
                         "and switches none")
        self.assertEqual(self.w.result("task-q3"), gc.LIMITED_NO_SEND)
        # The owner asks for a card while out: the limit's card answers first, with the same words.
        self.posted("$q3")
        for n, asked in enumerate(("/account", "/model", "what account are you using")):
            self.dm("task-a%d" % n, asked)
            self.serve()
            (shown,) = self.posted("$a%d" % n)
            self.assertEqual((shown["text"], shown["account_controls"]), (card["text"], card["account_controls"]), asked)

    # ── the owner asks agy about its own usage (agy_usage): answered here, never by the model ──
    ROWS = [{"name": "Gemini models", "window": "weekly", "used": 12, "resets": "Nov 28, 3:05 PM"},
            {"name": "Claude and GPT models", "window": "five hours", "used": 0}]

    def usage_ask(self, tid, said, reader=None, **kw):
        if self.connector is None:
            self.connector = gc.Connector(self.w.args("--agent-id", AGENT))
        if reader is not None:
            self.connector.usage_reader = reader
        prompts = len(self.prompts())
        out = self.connector.quota.says()
        self.dm(tid, said, **kw)
        self.serve()
        result = self.w.result(tid)
        if result == account_switch.ANSWERED and not out:
            # The owner's DM: the usage comes as the account card, led by it; what it says is returned.
            (card,) = self.posted("$" + tid)
            self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT})
            self.assertTrue(card["text"].endswith(" " + agy_account.BELOW), card["text"])
            self.usage_card = card
            result = gc.quoted(card["text"][:-len(agy_account.BELOW) - 1]) + "\n"
        return result, len(self.prompts()) - prompts

    def test_a_usage_ask_with_usage_left_is_answered_with_the_usage_as_read(self):
        for n, ask in enumerate(("how much usage do you have left?", "你还剩多少额度", "what's your usage",
                                 "我的 agy 用了多少", "agy 额度还剩多少？")):
            said, prompted = self.usage_ask("task-u%d" % n, ask, reader=lambda agent: {"rows": self.ROWS})
            self.assertEqual(said, gc.quoted("Antigravity's usage (this computer's Google sign-in):\n"
                                             "- Gemini models, weekly: 12% used (resets Nov 28, 3:05 PM)\n"
                                             "- Claude and GPT models, five hours: 0% used") + "\n", ask)
            self.assertEqual(prompted, 0, "never sent to agy")
            self.assertEqual(self.w.metrics()[-1]["card"], "usage")
        self.assertNotIn("limit", self.usage_card["account_controls"], "a usage card is not a limit notice")
        # The account named is the one the same read used, never the one a turn last saw (review of #6880).
        self.connector.accounts.keep(account="o…@example.com")
        said, _ = self.usage_ask("task-ud", "what's your usage")
        self.assertNotIn("o…@example.com", said, "a label kept from before is not this read's")
        said, _ = self.usage_ask("task-un", "what's your usage", reader=lambda a: {"rows": self.ROWS,
                                                                                   "account": "new@example.com"})
        self.assertIn("(this computer's Google sign-in, new@example.com):", said)
        # In a room the owner is only told to ask in the DM: no numbers, no account, and no read at all.
        reads = []
        said, prompted = self.usage_ask("task-ur", "what's your usage", kind="room",
                                        reader=lambda a: reads.append(a) or {"rows": self.ROWS})
        self.assertEqual((said, prompted, reads), (gc.quoted(agy_usage.ASK_IN_DM) + "\n", 0, []))
        self.assertNotIn("%", said)
        self.assertEqual(self.w.metrics()[-1]["card"], "usage-ask-in-dm")
        self.assertEqual(self.posted("$ur"), [], "and no card")

    def test_a_sign_in_agy_has_not_renewed_is_renewed_once_so_the_first_ask_is_answered(self):
        # Live test 11-27: the first ask after a long idle got "isn't available" (token_expired) until a "Hi".
        self.assertEqual(agy_usage.from_app({"provider": "antigravity", "status": "token_expired", "windows": []}),
                         {"rows": [], "account": "", "stale": True})
        answers = [{"rows": [], "stale": True}, {"rows": self.ROWS}]
        reads, renewed = [], []
        with mock.patch.object(gc.Connector, "renew_sign_in", lambda c: renewed.append(1) or True):
            said, prompted = self.usage_ask("task-s1", "你还剩多少额度",
                                            reader=lambda a: reads.append(a) or answers.pop(0))
        self.assertTrue(said.startswith(gc.quoted("Antigravity's usage (this computer's Google sign-in):")), said)
        self.assertEqual((len(reads), renewed, prompted), (2, [1], 0), "renewed once, read again, never prompted")
        # Not renewed: said so after the one read, never a 0.
        reads.clear()
        with mock.patch.object(gc.Connector, "renew_sign_in", lambda c: False):
            said, _ = self.usage_ask("task-s2", "你还剩多少额度",
                                     reader=lambda a: reads.append(a) or {"rows": [], "stale": True})
        self.assertEqual((said, len(reads)), (gc.quoted(agy_usage.UNAVAILABLE) + "\n", 1))
        # Renewed but still stale: one renewal per ask, no loop.
        reads.clear()
        with mock.patch.object(gc.Connector, "renew_sign_in", lambda c: True):
            said, _ = self.usage_ask("task-s3", "你还剩多少额度",
                                     reader=lambda a: reads.append(a) or {"rows": [], "stale": True})
        self.assertEqual((said, len(reads)), (gc.quoted(agy_usage.UNAVAILABLE) + "\n", 2))

    def test_renewing_the_sign_in_starts_agy_and_opens_a_session_with_no_prompt(self):
        calls = []

        class Fake:
            def __init__(self, argv, **kw):
                calls.append(("start", list(argv)))

            def initialize(self, timeout):
                calls.append(("initialize",))
                return {}

            def call(self, method, params, timeout):
                calls.append((method,))
                if fail:
                    raise OSError("agy went away")
                return {"sessionId": "s1"}

            def close(self, grace=5.0):
                calls.append(("close",))

        fail = False
        c = gc.Connector(self.w.args("--agent-id", AGENT), client_factory=Fake)
        self.assertTrue(c.renew_sign_in())
        self.assertEqual([k[0] for k in calls], ["start", "initialize", "session/new", "close"])
        calls.clear()
        fail = True
        self.assertFalse(c.renew_sign_in())
        self.assertEqual([k[0] for k in calls], ["start", "initialize", "session/new", "close"], "closed on failure too")

    def test_a_usage_that_cannot_be_read_is_said_so_and_never_shown_as_zero(self):
        # The desktop app does not answer (not running here): said so, and the request is taken back.
        with mock.patch.object(agy_usage, "WAIT_S", 0.3):
            said, prompted = self.usage_ask("task-u0", "how much usage do you have left?")
        self.assertFalse((self.w.root / "state" / agy_usage.REQUEST).exists())
        self.assertEqual((said, prompted), (gc.quoted(agy_usage.UNAVAILABLE) + "\n", 0))
        self.assertEqual(self.w.metrics()[-1]["card"], "usage-unavailable")

        def broken(agent):
            raise OSError("no answer")

        for n, reader in enumerate((broken, lambda a: {"rows": []}, lambda a: {"rows": [{"name": "Gemini models"}]},
                                    lambda a: {"rows": [{"name": "Gemini models", "used": "n/a"}]},
                                    lambda a: {"used": 0}, lambda a: self.ROWS)):
            said, _ = self.usage_ask("task-u%d" % (n + 1), "你还剩多少额度", reader=reader)
            self.assertEqual(said, gc.quoted(agy_usage.UNAVAILABLE) + "\n")
            self.assertNotIn("0%", said)
        said, _ = self.usage_ask("task-ur", "你还剩多少额度", kind="room")
        self.assertEqual(said, gc.quoted(agy_usage.ASK_IN_DM) + "\n", "a room is sent to the DM, readable or not")
        # On this agent's own API key the sign-in's usage is not its usage.
        self.keychain["saved"] = True
        said, _ = self.usage_ask("task-uk", "what's your usage", reader=lambda a: {"rows": self.ROWS})
        self.assertEqual(said, gc.quoted(agy_usage.ON_API_KEY) + "\n")

    def app_answers(self, usage, nonce=None, delay=0.3):
        """The desktop app's side (ag2space-cinny-desktop #1323's reader behind the request file): it takes the
        request and writes the provider entry for this agent as the result. Simulated data only."""
        state = self.w.root / "state"
        seen = {}

        def answer():
            request = state / agy_usage.REQUEST
            for _ in range(200):
                if request.exists():
                    break
                time.sleep(0.02)
            asked = json.loads(request.read_text())
            seen.update(asked, mode=oct(request.stat().st_mode & 0o777))
            request.unlink()
            time.sleep(delay)
            out = state / (agy_usage.RESULT + ".tmp")
            out.write_text(json.dumps({"v": 1, "nonce": nonce or asked["nonce"], "usage": usage}))
            os.chmod(out, 0o600)
            os.replace(out, state / agy_usage.RESULT)

        t = threading.Thread(target=answer, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        return seen

    APP_OK = {"provider": "antigravity", "status": "ok", "account_label": "sam@example.com", "error": None,
              "windows": [{"kind": "model:Gemini models:weekly_7d", "used_pct": 25, "resets_at": "2026-12-04T00:26:13Z"},
                          {"kind": "model:Claude and GPT models:weekly_7d", "used_pct": 0, "resets_at": None},
                          {"kind": "model:Claude and GPT models:session_5h", "used_pct": 60, "resets_at": None}]}

    def test_the_usage_is_asked_of_the_desktop_app_and_said_with_its_numbers(self):
        seen = self.app_answers(self.APP_OK)
        said, prompted = self.usage_ask("task-u", "你还剩多少额度")
        reset = agy_usage._when("2026-12-04T00:26:13Z")
        self.assertTrue(reset)
        self.assertEqual(said, gc.quoted("Antigravity's usage (this computer's Google sign-in, sam@example.com):\n"
                                         "- Gemini models, weekly: 25% used (resets " + reset + ")\n"
                                         "- Claude and GPT models, weekly: 0% used\n"
                                         "- Claude and GPT models, five-hour: 60% used") + "\n")
        self.assertEqual(prompted, 0)
        self.assertEqual((seen["v"], seen["agent"], seen["runtime"], seen["mode"]), (1, AGENT, "antigravity", "0o600"))
        self.assertRegex(seen["nonce"], r"^[0-9a-f]{32}$")
        self.assertFalse((self.w.root / "state" / agy_usage.RESULT).exists(), "the answer is read once")

    def test_after_a_switch_the_usage_is_named_with_the_account_the_app_just_read(self):
        # Review of #6880: the label is the app's, from the same read; a turn's last-seen account never names it.
        self.connector = gc.Connector(self.w.args("--agent-id", AGENT))
        self.connector.accounts.keep(account="o…@example.com")       # what a turn saw before the switch
        self.app_answers(dict(self.APP_OK, account_label="new@example.com"), delay=0)
        said, _ = self.usage_ask("task-s", "what's your usage")
        self.assertIn("(this computer's Google sign-in, new@example.com):", said)
        self.assertNotIn("o…@example.com", said)
        self.app_answers(dict(self.APP_OK, account_label=None), delay=0)
        said, _ = self.usage_ask("task-s2", "what's your usage")
        self.assertIn("(this computer's Google sign-in):", said, "no label in the answer: none named")

    def test_with_nothing_read_yet_the_app_reads_now_and_an_empty_answer_is_not_available(self):
        # Review of #6880, the usage cache empty: a cold app reads (slowly) and its numbers are said; an answer
        # with no window (nothing read, or throttled before any read) is "not available", never 0.
        self.app_answers(self.APP_OK, delay=1.0)
        said, _ = self.usage_ask("task-cold", "what's your usage")
        self.assertIn("Gemini models, weekly: 25% used", said)
        for n, usage in enumerate(({"provider": "antigravity", "status": "ok", "windows": []},
                                   {"provider": "antigravity", "status": "throttled", "windows": [],
                                    "account_label": "sam@example.com"})):
            self.app_answers(usage, delay=0)
            said, _ = self.usage_ask("task-empty%d" % n, "what's your usage")
            self.assertEqual(said, gc.quoted(agy_usage.UNAVAILABLE) + "\n")
        self.assertEqual(agy_usage.WAIT_S, 35.0, "the app's bound: a 2 s look plus three 10 s calls, and a margin")

    def test_an_app_answer_that_is_not_numbers_or_not_this_requests_is_not_available(self):
        for n, usage in enumerate(({"provider": "antigravity", "status": "token_expired", "windows": [],
                                    "error": "sign-in not renewed yet; use the agent once to see its usage"},
                                   {"provider": "antigravity", "status": "throttled", "windows": []},
                                   {"provider": "antigravity", "status": "ok", "windows": []},
                                   {"provider": "antigravity", "status": "ok",
                                    "windows": [{"kind": "model:Gemini models:weekly_7d", "used_pct": None}]},
                                   "not an object")):
            self.app_answers(usage, delay=0)
            said, _ = self.usage_ask("task-x%d" % n, "what's your usage")
            self.assertEqual(said, gc.quoted(agy_usage.UNAVAILABLE) + "\n", usage)
        # An answer to another request is never taken for this one's.
        self.app_answers(self.APP_OK, nonce="0" * 32, delay=0)
        with mock.patch.object(agy_usage, "WAIT_S", 0.5):
            said, _ = self.usage_ask("task-other", "what's your usage")
        self.assertEqual(said, gc.quoted(agy_usage.UNAVAILABLE) + "\n")

    def test_a_usage_ask_while_out_of_usage_gets_only_the_quota_card(self):
        self.dm("task-q1", "STUB:QUOTA hi")
        self.serve()
        (limit,) = self.posted("$q1")
        for n, ask in enumerate(("how much usage do you have left?", "你还剩多少额度")):
            said, prompted = self.usage_ask("task-u%d" % n, ask, reader=lambda a: {"rows": self.ROWS})
            self.assertEqual((said, prompted), (account_switch.ANSWERED, 0), ask)
            (shown,) = self.posted("$u%d" % n)
            self.assertEqual((shown["text"], shown["account_controls"]), (limit["text"], limit["account_controls"]))
            self.assertEqual(self.w.metrics()[-1]["card"], "quota-card-asked")
        # In a room: the limit's room line, no account named, no card.
        said, _ = self.usage_ask("task-ur", "what's your usage", kind="room")
        self.assertEqual(said, gc.quoted(self.connector.quota.says_in_room()) + "\n")
        self.assertIn("To switch account, message me in our direct message.", said)
        self.assertEqual(self.posted("$ur"), [])

    def test_usage_in_other_senses_goes_to_the_model_and_anyone_elses_ask_gets_no_numbers(self):
        for n, said in enumerate(("show CLI usage", "usage of this function", "what's the usage of X",
                                  "what is usage", "show usage", "how do you limit the output")):
            _, prompted = self.usage_ask("task-n%d" % n, said,
                                         reader=lambda a: {"rows": self.ROWS})
            self.assertEqual(prompted, 1, said)
            self.assertNotEqual(self.w.metrics()[-1].get("card"), "usage", said)
        reads = []
        said, prompted = self.usage_ask("task-c", "what's your usage", tier="team", collaborator=True, kind="room",
                                        reader=lambda a: reads.append(a) or {"rows": self.ROWS})
        self.assertEqual((prompted, reads), (0, []), "a collaborator's ask is never read, nor sent to the model")
        self.assertNotIn("%", said)
        self.assertEqual(self.w.metrics()[-1]["card"], "card-not-owner")

    def test_after_a_restart_at_the_limit_the_first_ask_gets_only_the_limits_card_and_a_switch_ends_it(self):
        # RC6 acceptance (Dots): the first "account", "model" or "/model" after the agent restarted, at the limit.
        self.dm("task-q1", "STUB:QUOTA hi")
        self.serve()
        (limit,) = self.posted("$q1")
        for n, ask in enumerate(("account", "model", "/model")):
            self.connector = None            # a restart: a new connector, reading what the last one kept
            self.dm("task-r%d" % n, ask)
            self.serve()
            (shown,) = self.posted("$r%d" % n)
            self.assertEqual((shown["text"], shown["account_controls"]), (limit["text"], limit["account_controls"]), ask)
        # The owner switched to this agent's own API key: the limit was the Google sign-in's, not this one's.
        self.keychain["saved"] = True
        self.connector = None
        self.dm("task-m", "/model")
        self.serve()
        self.assertNotIn("quota-card-asked", json.dumps(self.w.metrics()[-1]))
        self.assertEqual([c for c in self.posted("$m") if "usage limit" in c["text"]], [], "no limit card for it")
        self.dm("task-a", "account")
        self.serve()
        (card,) = self.posted("$a")
        self.assertNotIn("usage limit", card["text"])
        self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT})
        self.dm("task-t", "STUB:TEXT hi")
        self.serve()
        self.assertNotEqual(self.w.result("task-t"), gc.LIMITED_NO_SEND)
        self.assertEqual(self.posted("$t"), [], "a turn, and no card")

    def test_a_collaborator_who_asks_while_agy_is_at_its_limit_is_told_why_there_is_no_answer(self):
        # Review of #6713: once the owner's card was queued, anyone else who asked got no reply at all.
        self.dm("task-q1", "STUB:QUOTA hi")
        self.serve()
        self.posted("$q1")
        self.dm("task-c", "STUB:QUOTA a collaborator asks", tier="team", collaborator=True, kind="room")
        self.serve()
        self.assertEqual(self.w.result("task-c").strip(), gc.LIMITED_FOR_OTHERS)
        self.assertEqual(self.outbox(), [], "and no second card")

    def test_a_turn_that_answers_clears_the_limit_and_a_later_limit_is_a_new_card(self):
        self.dm("task-q1", "STUB:LIMIT429 hi")
        self.serve()
        (first,) = self.posted("$q1")
        self.assertIn("(resets 2h 10m)", first["text"], "the reset time in agy's own words")
        self.dm("task-ok", "STUB:TEXT hi")
        self.serve()
        self.dm("task-q2", "STUB:QUOTA hi")
        self.serve()
        self.assertEqual(len(self.posted("$q2")), 1, "the limit came back: a second card")

    def test_another_error_queues_no_card(self):
        self.dm("task-f", "STUB:FAIL hi")
        self.serve()
        self.assertEqual(self.outbox(), [])
        self.assertIn("internal error", self.w.result("task-f"))
        self.assertNotIn("usage limit", self.w.result("task-f"))

    def test_a_quota_error_with_no_owner_dm_seen_is_told_by_the_card_in_the_room_it_was_asked_in(self):
        self.dm("task-q", "STUB:QUOTA hi", kind="room")
        self.serve()
        (queued,) = self.outbox()
        self.assertIn("Antigravity has reached its usage limit", queued["card"]["text"])
        self.assertNotIn("I'm using", queued["card"]["text"])
        self.assertEqual(self.w.result("task-q"), gc.LIMITED_NO_SEND)

    # ── signed out: a card with the sign-in, not a line of words ──
    def test_signed_out_in_the_owner_dm_posts_the_sign_in_card_instead_of_the_error_line(self):
        (self.w.home / "signed-in").unlink()
        self.dm("task-so", "STUB:TEXT hi")
        self.serve()
        self.assertEqual(self.w.result("task-so"), account_switch.ANSWERED, "the card answers: no error line")
        (queued,) = self.outbox()
        card = queued["card"]
        self.assertEqual(queued["room"], DM)
        self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT, "signed_out": True})
        self.assertIn("not signed in on this computer", card["text"])
        self.assertIn("Sign in", card["text"])
        self.assertNotIn("agy acp --login", card["text"], "no terminal command in the card")
        self.assertIn("not signed in", queued["body"], "the one-line fallback for a client without cards")
        self.assertNotIn("session/prompt", self.w.methods())

    def test_signed_out_keeps_the_model_outcome_this_turn_settled_beside_the_card(self):
        # Review of #6802: the card's answer replaced the whole body, and the line saying a pick did not take was lost.
        (self.w.home / "signed-in").unlink()
        self.dm("task-so", "STUB:TEXT hi")
        with mock.patch.object(model_switch.ModelSwitch, "unsaid", lambda self: "Couldn't switch to Opus."):
            self.serve()
        said = self.w.result("task-so")
        self.assertIn("Couldn't switch to Opus.", said)
        self.assertNotIn("not signed in on this computer", said, "the error line still gives way to the card")
        self.assertFalse(said.startswith("[no-send]"), "the kept line is sent")
        self.assertEqual(len(self.outbox()), 1, "and the sign-in card is still queued")

    def test_signed_out_outside_the_owner_dm_keeps_the_words_and_queues_no_card(self):
        (self.w.home / "signed-in").unlink()
        self.dm("task-so", "STUB:TEXT hi", kind="room")
        self.serve()
        self.assertEqual(self.outbox(), [])
        self.assertIn("Antigravity is not signed in on this computer", self.w.result("task-so"))

    def test_signed_out_when_the_card_cannot_be_queued_keeps_the_words(self):
        (self.w.home / "signed-in").unlink()
        self.dm("task-so", "STUB:TEXT hi")
        with mock.patch.object(agy_account.AgyAccount, "post", lambda *a, **kw: False):
            self.serve()
        self.assertIn("Antigravity is not signed in on this computer", self.w.result("task-so"))

    def test_what_reads_as_signed_out(self):
        auth = gc.NOT_SIGNED_IN % "session/new: Authentication required"
        self.assertTrue(agy_account.signed_out_error("failed", auth))
        self.assertFalse(agy_account.signed_out_error("failed", "internal error"))
        self.assertFalse(agy_account.signed_out_error("completed", gc.NOT_SIGNED_IN % "x"))

    def test_what_reads_as_agys_quota_error(self):
        yes = (("failed", "", "session/prompt: RESOURCE_EXHAUSTED: Individual quota reached."),
               ("failed", "", "HTTP 429 Too Many Requests"), ("failed", "", "status: 429"),
               ("completed", "RESOURCE_EXHAUSTED: quota exceeded", "end_turn"),
               ("completed", "Error: HTTP 429 Too Many Requests", "end_turn"),
               ("completed", "You have exceeded your current quota.", "end_turn"),
               ("completed", "HTTP 429 Too Many Requests: quota for this project is used up.", "end_turn"),
               ("failed", "", "session/prompt: HTTP 429 Too Many Requests: retry in 2h"))
        # An ordinary answer that mentions a limit is the answer: it was replaced by the limit text, with a card.
        no = (("failed", "", "internal error"), ("completed", "Your quota exceeded talk: " + "x" * 500, "end_turn"),
              ("failed", "", "port 4290 refused"), ("completed", "", "end_turn"),
              ("completed", "Done. I added a retry for status 429 in fetch.py.", "end_turn"),
              ("completed", "The API returns RESOURCE_EXHAUSTED when the quota exceeded; I handle it.", "end_turn"),
              ("completed", "A 429 Too Many Requests means the quota is exceeded; back off.", "end_turn"),
              ("failed", "I retried after HTTP 429 Too Many Requests.", "internal error: stream reset"),
              # Review of #6713: an answer about the term, and another site's 429 in a failed turn's error.
              ("completed", "RESOURCE_EXHAUSTED is the gRPC code for a spent quota.", "end_turn"),
              ("completed", "429 Too Many Requests is what a server says when it throttles you.", "end_turn"),
              ("failed", "", "tool fetch returned HTTP 429 from example.com"),
              ("failed", "", "session/prompt: the page said quota exceeded"))
        self.assertEqual([agy_account.quota_error(*t) for t in yes], [True] * len(yes))
        self.assertEqual([agy_account.quota_error(*t) for t in no], [False] * len(no))


class PartsTest(unittest.TestCase):
    def test_carries_secret_finds_codes_keys_and_markers_only(self):
        for said in (CODE, "here " + CODE, "http://localhost:1/cb?code=4/0Ab12345&state=x", "k " + DUMMY_KEY,
                     "[REDACTED-Google API Key]"):
            self.assertTrue(agy_account.carries_secret(said), said)
        for said in ("hello there", "4/5 of the tests pass", "http://example.com/no-code", "switch account",
                     # Review of #6713: these were refused, so the sender got no answer.
                     "https://github.com/login/device?code=ABCD-1234", "https://example.com/cb?code=abcdefgh12345678",
                     "see docs/4/introduction_to_the_new_api_design.md", "v4/0123456789012345678901234567"):
            self.assertFalse(agy_account.carries_secret(said), said)
        # Review of #6803: a code that ends a sentence, and the encoded form outside an http(s) address.
        for said in ("https://x.test/cb?state=s&code=4%2F0A" + "d" * 30, "code: %s." % CODE, "it is %s. Thanks" % CODE,
                     "code=4%2F0A" + "d" * 30, "localhost:8085/?code=4%2F0A" + "d" * 30, "state=s&code=4/0Ab12345"):
            self.assertTrue(agy_account.carries_secret(said), said)
        self.assertFalse(agy_account.carries_secret("see docs/4/0_introduction_to_the_new_api.md and barcode=4/0abcdef"))

    def test_signed_in_as_reads_only_this_processes_log(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "acp-server-1-42.log").write_text("x\nI1 server_oauth.go:221] applyAuthResult: email=bob@example.com, "
                                                       "authMethod=consumer, quotaProject=\n")
            Path(d, "acp-server-1-43.log").write_text("applyAuthResult: email=eve@example.com, authMethod=consumer\n")
            self.assertEqual(agy_account.signed_in_as(d, 42), "b…@example.com")
            self.assertEqual(agy_account.signed_in_as(d, 44), "")
            # A newer log of the same pid that names no account: the older one is another process's.
            Path(d, "acp-server-2-42.log").write_text("started\n")
            self.assertEqual(agy_account.signed_in_as(d, 42), "")
            self.assertEqual(agy_account.signed_in_as(os.path.join(d, "none"), 42), "")

    def test_a_usage_ask_is_read_by_intent_not_keyword(self):
        for ask in ("你还剩多少额度", "how much usage do you have left?", "what's your usage", "我的 agy 用了多少",
                    "How much quota is left?", "agy usage?", "你的用量", "check your usage limits please",
                    "还有多少额度", "Antigravity, how much quota do you have left"):
            self.assertTrue(agy_usage.asks(ask), ask)
        for said in ("show CLI usage", "usage of this function", "what's the usage of X", "what is usage", "show usage",
                     "how do you limit the output", "我的额度", "/usage", "", None, "what's your usage " + "x" * 80,
                     "which model are you using", "explain the usage limits of the Gemini API"):
            self.assertFalse(agy_usage.asks(said), said)

    def test_the_apps_usage_entry_is_read_as_rows(self):
        rows = agy_usage.rows_from_app(AccountCardTest.APP_OK)
        self.assertEqual(agy_usage.from_app(AccountCardTest.APP_OK)["account"], "sam@example.com")
        self.assertEqual(agy_usage.from_app(dict(AccountCardTest.APP_OK, account_label=None))["account"], "")
        self.assertIsNone(agy_usage.from_app({"status": "ok", "windows": [], "account_label": "sam@example.com"}))
        self.assertEqual([(r["name"], r["window"], r["used"]) for r in rows],
                         [("Gemini models", "weekly", 25), ("Claude and GPT models", "weekly", 0),
                          ("Claude and GPT models", "five-hour", 60)])
        self.assertEqual(agy_usage._when("2026-11-27T03:00:00Z"), gc.quota_notice.reset_from_epoch(calendar.timegm((2026, 11, 27, 3, 0, 0, 0, 0, 0))))
        for bad in (None, "", "2026-11-27", "2026-11-27T03:00:00+01:00"):
            self.assertEqual(agy_usage._when(bad), "")
        for usage in (None, {}, {"status": "error", "windows": AccountCardTest.APP_OK["windows"]},
                      {"status": "ok", "windows": [{"kind": "other", "used_pct": 3}]}):
            self.assertIsNone(agy_usage.rows_from_app(usage), usage)
        with tempfile.TemporaryDirectory() as d:     # an app that never answers: None after the wait, nothing left
            self.assertIsNone(agy_usage.read(d, AGENT, wait_s=0.05, sleep=lambda s: None))
            self.assertEqual(os.listdir(d), [])
            os.chmod(d, 0o500)                       # a state dir the request cannot be written in
            try:
                self.assertIsNone(agy_usage.read(d, AGENT, wait_s=0))
            finally:
                os.chmod(d, 0o700)

    def test_asks_for_card_only_for_short_asks(self):
        for ask in ("换账号", "帮我切换账号", "Switch account.", "use an API key", "/account",
                    "agy account, can you see it?", "which account are you using?", "你用的哪个账号"):
            self.assertTrue(agy_account.asks_for_card(ask), ask)
        self.assertFalse(agy_account.asks_for_card("write a script that can switch account for my users"))
        self.assertFalse(agy_account.asks_for_card("create an account on github"))

    def test_key_saved_asks_for_attributes_only_and_clear_names_this_agents_item(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0 if argv[1] == "delete-generic-password" else 44, "", "")
        self.assertFalse(gk.key_saved(AGENT, run=run, platform="darwin", environ={}))
        self.assertEqual(gk.clear_key(AGENT, run=run, platform="darwin"), gk.REMOVED)
        for argv in calls:
            self.assertNotIn("-w", argv)
            self.assertEqual(argv[argv.index("-s") + 1], gk.agent_service(AGENT))

    def test_clear_key_reports_each_failure_as_a_failure(self):
        def answers(delete, find=44):
            return lambda argv, **kw: subprocess.CompletedProcess(argv, delete if argv[1].startswith("delete") else find, "", "")

        def boom(argv, **kw):
            raise OSError("no security")
        self.assertEqual(gk.clear_key(AGENT, run=answers(44), platform="darwin"), gk.ABSENT)
        self.assertEqual(gk.clear_key(AGENT, run=answers(1), platform="darwin"), gk.FAILED)
        self.assertEqual(gk.clear_key(AGENT, run=answers(0, find=0), platform="darwin"), gk.FAILED, "still there")
        self.assertEqual(gk.clear_key(AGENT, run=boom, platform="darwin"), gk.FAILED)
        self.assertEqual(gk.clear_key(AGENT, run=answers(0), platform="linux"), gk.FAILED)
        self.assertEqual(gk.clear_key("", run=answers(0), platform="darwin"), gk.FAILED)

ALICE, BOB = "alice@example.com", "bob@example.org"


class SavedAccountsTest(unittest.TestCase):
    """The desktop's remembered Google accounts on the card (the phone's switch): a pick is confirmed as a
    switch of every Antigravity agent on the Mac before the app is asked, and the app's receipt ends it."""
    setUp, tearDown, fake_clear = AccountCardTest.setUp, AccountCardTest.tearDown, AccountCardTest.fake_clear
    serve, dm, tap = AccountCardTest.serve, AccountCardTest.dm, AccountCardTest.tap
    asks = 0

    def posted(self, event="$card1"):
        """The cards posted, without the "Answered below" a tapped card becomes."""
        return [c for c in AccountCardTest.posted(self, event) if c.get("id") != connector_cards.POINTER_CARD]

    def menu(self, event="$card1"):
        self.asks += 1
        self.dm("task-ask%d" % self.asks, "/account")
        self.serve()
        (card,) = self.posted(event)
        return card

    @property
    def state(self):
        path = self.w.root / "state"
        path.mkdir(exist_ok=True)
        return path

    def app(self, *emails, watched=True, **more):
        """The app's data folder with its list of `emails`, and (watched) its marker in the agent's folder."""
        data = Path(self.tmp.name) / "app-data"
        (data / "accounts").mkdir(parents=True, exist_ok=True)
        (data / "accounts" / "agy-signin.json").write_text(json.dumps(dict({"emails": list(emails)}, **more)))
        p = mock.patch.object(desktop_accounts, "app_data_dirs", lambda *a, **k: [data])
        p.start()
        self.addCleanup(p.stop)
        if watched:
            (self.state / account_request.CONSUMER).write_text(json.dumps({"v": 2, "runtimes": ["antigravity"], "at": int(time.time())}))
        return data

    def pick(self, tid, card, email, event):
        said = next(i["reply"] for i in account_switch.menu_items(card) if i["label"].endswith(email))
        self.dm(tid, said, reply_to=event, click=said)
        self.serve()

    def request(self):
        path = self.state / account_request.REQUEST
        return json.loads(path.read_text()) if path.exists() else None

    def confirm(self):
        """Ask, pick Bob, and tap "Switch all agents": the request the app would read."""
        card = self.menu(event="$card1")
        self.pick("task-pick", card, BOB, "$card1")
        (confirm,) = self.posted("$card2")
        self.tap("task-all", confirm, agy_account.ALL_LABEL, event="$card2")
        (waiting,) = self.posted("$card3")
        return confirm, waiting, self.request()

    def answer(self, nonce, **body):
        (self.state / (account_request.RESULT % nonce)).write_text(json.dumps(dict({"v": 2, "nonce": nonce}, **body)))
        self.dm("task-hello-" + nonce[:4], "hello")
        self.serve()

    def test_the_card_lists_the_remembered_accounts_and_says_a_switch_moves_every_agent(self):
        self.app(BOB, ALICE)
        card = self.menu()
        self.assertEqual([i["label"] for i in account_switch.menu_items(card)], [ALICE, BOB, account_switch.ADD_ITEM])
        self.assertEqual([b["label"] for b in card["buttons"]], ["Use API key"])
        self.assertIn(agy_account.SHARED, card["text"])
        self.assertEqual(card["account_controls"], {"runtime": "antigravity", "agent": AGENT})

    def test_without_the_apps_marker_or_with_no_account_the_card_stays_as_it_was(self):
        self.app(BOB, watched=False)
        card = self.menu(event="$card1")
        self.assertEqual([b["label"] for b in card["buttons"]], ["Switch account", "Use API key"])
        self.assertEqual(account_switch.menu_items(card), [])
        (self.state / account_request.CONSUMER).write_text(json.dumps({"v": 2, "runtimes": ["claude", "codex"], "at": int(time.time())}))
        self.assertEqual(account_switch.menu_items(self.menu(event="$card2")), [], "another runtime's marker")
        self.app()
        self.assertEqual(account_switch.menu_items(self.menu(event="$card3")), [], "nothing remembered")

    def test_a_pick_asks_first_and_only_switch_all_writes_the_request(self):
        self.app(BOB, ALICE)
        card = self.menu(event="$card1")
        self.pick("task-pick", card, BOB, "$card1")
        (confirm,) = self.posted("$card2")
        self.assertEqual(confirm["text"], agy_account.CONFIRM % BOB)
        self.assertIn("every Antigravity agent on this Mac", confirm["text"])
        self.assertEqual([b["label"] for b in confirm["buttons"]], [agy_account.ALL_LABEL, agy_account.KEEP_LABEL])
        self.assertIsNone(self.request(), "a pick alone asks nothing of the app")
        self.tap("task-all", confirm, agy_account.ALL_LABEL, event="$card2")
        (waiting,) = self.posted("$card3")
        self.assertEqual(waiting["text"], agy_account.SWITCH_ASKED % BOB)
        asked = self.request()
        self.assertEqual((asked["v"], asked["key"]), (2, desktop_accounts.saved_key(BOB)))
        self.assertTrue(account_request.NONCE_RE.fullmatch(asked["nonce"]))
        self.assertEqual(os.stat(self.state / account_request.REQUEST).st_mode & 0o777, 0o600)

    def test_cancel_changes_nothing(self):
        self.app(BOB, ALICE)
        card = self.menu(event="$card1")
        self.pick("task-pick", card, BOB, "$card1")
        (confirm,) = self.posted("$card2")
        self.tap("task-keep", confirm, agy_account.KEEP_LABEL, event="$card2")
        (kept,) = self.posted("$card3")
        self.assertTrue(kept["text"].startswith(agy_account.KEPT), kept["text"])
        self.assertIsNone(self.request())

    def test_the_apps_receipt_ends_the_switch_and_names_the_account(self):
        self.app(BOB, ALICE)
        _, _, asked = self.confirm()
        (self.state / account_request.REQUEST).unlink()        # the app claimed and answered it
        self.answer(asked["nonce"], ok=True, label=BOB, verified=False)
        told = [c for c in self.posted("$card4") if c["header"]["title"] == "Antigravity account"]
        self.assertEqual([c["text"] for c in told], [agy_account.SWITCHED % BOB])
        self.assertFalse((self.state / (account_request.RESULT % asked["nonce"])).exists())
        self.assertEqual(self.connector.accounts.switch_waiting(), {})
        self.assertEqual(self.connector.accounts.record()["account"], account_switch.masked(BOB))

    def test_a_refusal_is_said_with_the_apps_reason(self):
        self.app(BOB, ALICE)
        _, _, asked = self.confirm()
        (self.state / account_request.REQUEST).unlink()
        self.answer(asked["nonce"], ok=False, error="sign in to this account once to switch to it")
        told = [c["text"] for c in self.posted("$card4") if c["header"]["title"] == "Antigravity account"]
        self.assertEqual(told, [agy_account.SWITCH_REFUSED % (BOB, "sign in to this account once to switch to it")])

    def test_a_request_no_app_picked_up_is_taken_back(self):
        self.app(BOB, ALICE)
        _, _, asked = self.confirm()
        accounts = self.connector.accounts
        self.assertEqual(accounts.tick(now=time.time() + 30), "", "still waiting")
        self.assertEqual(accounts.tick(now=time.time() + agy_account.SWITCH_UNCLAIMED_S + 1), agy_account.SWITCH_UNCLAIMED)
        self.assertIsNone(self.request(), "withdrawn: a late app cannot switch after the card said nothing changed")
        self.assertEqual(accounts.switch_waiting(), {})

    def test_a_switch_that_was_never_offered_or_is_no_longer_listed_asks_nothing(self):
        data = self.app(BOB, ALICE)
        card = self.menu(event="$card1")
        key = desktop_accounts.saved_key(BOB)
        forged = "card:account:agent:%s%s" % (agy_account.ALL, key)
        self.dm("task-forged", forged, reply_to="$card1", click=forged)     # the menu never offered "all-<key>"
        self.serve()
        self.assertIsNone(self.request())
        self.assertNotIn(agy_account.SWITCH_ASKED % BOB, [c["text"] for c in self.posted("$card9")])
        card = self.menu(event="$card5")
        self.pick("task-pick", card, BOB, "$card5")
        (confirm,) = self.posted("$card2")
        (data / "accounts" / "agy-signin.json").write_text(json.dumps({"emails": [ALICE]}))   # removed meanwhile
        self.tap("task-all", confirm, agy_account.ALL_LABEL, event="$card2")
        self.assertIn(agy_account.NOT_SAVED, [c["text"] for c in self.posted("$card3")])
        self.assertIsNone(self.request())

    def test_one_switch_at_a_time(self):
        self.app(BOB, ALICE)
        self.confirm()
        card = self.menu(event="$card5")
        self.pick("task-pick2", card, ALICE, "$card5")
        (confirm,) = self.posted("$card6")
        self.tap("task-all2", confirm, agy_account.ALL_LABEL, event="$card6")
        self.assertIn(agy_account.SWITCH_BUSY, [c["text"] for c in self.posted("$card7")])
        self.assertEqual(self.request()["key"], desktop_accounts.saved_key(BOB), "the first request stays")

    def test_what_cannot_be_read_or_written_fails_closed(self):
        data = self.app(BOB, ALICE)
        accounts = agy_account.AgyAccount(str(self.state), None, "Antigravity", AGENT, None, None, lambda *a: None,
                                          marker=lambda: "saved v=1", root=str(self.w.root), app_dirs=[data])
        boom = mock.Mock(side_effect=OSError("unreadable"))
        with mock.patch.object(desktop_accounts, "agy_saved", boom), mock.patch.object(desktop_accounts, "agy_switch_marker", boom):
            self.assertIsNone(accounts.listed(), "no list: the card keeps its Switch account button")
            self.assertEqual(accounts.auth_marker(), "saved v=1")
        (data / "accounts" / "agy-signin.json").write_text("not json")
        self.assertEqual(desktop_accounts.agy_saved([data]), {})
        # A request that cannot be written is said so, and nothing waits.
        (data / "accounts" / "agy-signin.json").write_text(json.dumps({"emails": [BOB, ALICE]}))
        card = self.menu(event="$card1")
        self.pick("task-pick", card, BOB, "$card1")
        (confirm,) = self.posted("$card2")
        with mock.patch.object(account_request, "write_request", side_effect=OSError("read-only")):
            self.tap("task-all", confirm, agy_account.ALL_LABEL, event="$card2")
        self.assertIn("could not be written", self.posted("$card3")[0]["text"])
        self.assertEqual(self.connector.accounts.switch_waiting(), {})

    def test_a_tap_from_a_room_or_for_an_account_since_removed_asks_nothing(self):
        data = self.app(BOB, ALICE)
        card = self.menu(event="$card1")
        accounts, key = self.connector.accounts, desktop_accounts.saved_key(BOB)
        owner = {"channel_id": DM, "channel_kind": "dm", "user_id": "@alice:s.space", "access_tier": "owner",
                 "reply_to_event": "$card1"}
        out = self.w.root / "results" / "direct.txt"
        self.assertFalse(accounts.offered(dict(owner, access_tier="guest"), key), "only the owner")
        self.assertEqual(accounts.pick(key, dict(owner, access_tier="guest"), str(out)), "account-unknown")
        self.assertEqual(accounts.switch_all("not-a-key", owner, str(out)), "account-unknown")
        (data / "accounts" / "agy-signin.json").write_text(json.dumps({"emails": [ALICE]}))
        self.pick("task-gone", card, BOB, "$card1")
        self.assertEqual([c["text"] for c in self.posted("$card2")], [agy_account.NOT_SAVED])
        self.assertIsNone(self.request())

    def test_an_answer_that_cannot_be_read_or_never_comes_is_said_as_unknown(self):
        self.app(BOB, ALICE)
        _, _, asked = self.confirm()
        accounts, nonce = self.connector.accounts, asked["nonce"]
        (self.state / account_request.REQUEST).rename(self.state / (account_request.CLAIMED % nonce))   # claimed
        self.assertEqual(accounts.tick(now=time.time() + agy_account.SWITCH_UNCLAIMED_S + 1), "", "the app has it")
        with mock.patch.object(accounts, "post", return_value=False):
            self.assertEqual(accounts.tick(now=time.time() + agy_account.SWITCH_GIVE_UP_S + 1), "", "told on a later look")
        (self.state / (account_request.CLAIMED % nonce)).write_text("{}")
        self.assertEqual(accounts.tick(now=time.time() + agy_account.SWITCH_GIVE_UP_S + 1), agy_account.SWITCH_UNTOLD % BOB)
        self.assertFalse((self.state / (account_request.CLAIMED % nonce)).exists(), "it no longer holds later picks back")
        # A receipt that says the app restarted mid-switch.
        accounts.keep_switch({"nonce": nonce, "email": BOB, "room": DM, "edit": "", "at": time.time()})
        (self.state / (account_request.RESULT % nonce)).write_text(json.dumps(
            {"v": 2, "nonce": nonce, "ok": False, "unknown": True, "error": "the app restarted during the switch"}))
        self.assertEqual(accounts.tick(), agy_account.SWITCH_RESTARTED)

    def test_the_list_is_keyed_as_the_app_keys_it_and_the_marker_moves_with_a_switch(self):
        data = self.app("Bob@Example.org", "not an address", 7)
        self.assertEqual(desktop_accounts.agy_saved([data]), {desktop_accounts.saved_key(BOB): "Bob@Example.org"})
        self.assertEqual(desktop_accounts.agy_saved([Path(self.tmp.name) / "none"]), {})
        accounts = agy_account.AgyAccount(self.tmp.name, None, "Antigravity", AGENT, None, None, lambda *a: None,
                                          marker=lambda: "saved v=1", app_dirs=[data])
        self.assertEqual(accounts.auth_marker(), "saved v=1", "no switch yet: the key's marker alone")
        self.app(BOB, active=BOB, active_at=1795000000.5)
        self.assertEqual(accounts.auth_marker(), "saved v=1|1795000000.5")
        accounts.marker = lambda: None
        self.assertIsNone(accounts.auth_marker(), "a key that could not be told is never a change")


if __name__ == "__main__":
    unittest.main()
