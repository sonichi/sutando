#!/usr/bin/env python3
"""The owner's tap on the quota card acts while the core is out of usage.

A core at its usage limit posts the account card unasked (core_quota_notice, through account_card.py
`post --owner-dm --retry --lead`). Live 2026-12-01: every tap on it from the owner's phone (Retry once, a
saved account's Use three times) was refused as "it does not answer a card I posted". The monitor's next
tick counted each tap as a new owner message and posted the card again, which retired the card tapped;
and nothing but the stalled core would have run the tap anyway.

Here the card is posted through the real posting code, the monitor ticks with its real selector of waiting
owner messages, and each button's tap goes through the real `click` check and the task watcher's own
intercept: Use switches the account, Add account starts the sign-in, Retry is the limit hold's. A tap from
anyone else, from another room, or on a card since replaced still does nothing.

Fakes: the Action call, the core's row, `security` and `claude` on PATH; no network, no tmux, no Keychain.

Run: python3 tests/quota-card-tap.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import os
import subprocess
import importlib.util
import io
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_add_suite", ROOT / "tests" / "account-card-add.test.py")
add_suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(add_suite)
suite = add_suite.suite
acc, ac = suite.acc, suite.ac
DM, ROOM, OWNER = suite.DM, suite.ROOM, suite.OWNER

import agent_card, card_tap_outcome, core_limit_hold, issued_cards, task_envelope  # noqa: E401,E402
import core_quota_notice as cqn, switch_card_intercept as sci  # noqa: E401,E402


class QuotaCard:
    """Mixed into the account card suites: the quota card posted, the monitor's tick, a tap and its paths."""

    def quota_setup(self):
        (self.ws / "tasks").mkdir(exist_ok=True)
        (self.ws / "results").mkdir(exist_ok=True)
        self.reset_at = time.time() + 6 * 3600
        send = cqn.card_sender([sys.executable, str(suite.SCRIPT)], self.ws, lambda *a: None, run=self.inproc)
        self.quota = cqn.QuotaNotice(self.ws, "Claude Code", send, log=lambda *a: None,
                                     signin=lambda: "a" * 16, model=lambda: "opus")
        # The pair is approved already, so a "Use" switches at once; the question has its own test below.
        self.assertTrue(acc.signins.signin_moves.approve_pair(self.ws, "bob@work.io", "alice@example.com", "Acme"))

    def inproc(self, argv, **kw):
        """subprocess.run for this checkout's account_card.py: run in this process, on the suite's fakes."""
        self.assertEqual(Path(argv[1]).resolve(), suite.SCRIPT.resolve())
        self.handler_runs = getattr(self, "handler_runs", 0) + (argv[4:5] == ["reply"])
        env = {k: v for k, v in (kw.get("env") or {}).items() if k == card_tap_outcome.CLAIM_ENV}
        with mock.patch.dict(os.environ, env):
            rc, out = self.run_(argv[2:])
        return mock.Mock(returncode=rc, stdout=json.dumps(out) + "\n", stderr="")

    def tick(self):
        """One tick of the core's monitor at the limit (core-input-watch quota_step)."""
        return self.quota.hit("10:00 PM", self.reset_at, tasks=cqn.owner_waiting(self.ws))

    def quota_card(self):
        self.assertEqual(self.tick(), "quota-card")
        i = max(i for i, c in enumerate(self.fake.cards()) if c["id"] == acc.CARD_ID)
        card = self.fake.cards()[i]
        self.assertIn("reached its usage limit", card["text"])
        return card, f"$card{i + 1}"

    def core_back(self):
        """One screen reading showed the core ready: no limit is on record, and the card still stands until a
        second reading confirms it (core_quota_notice.cleared)."""
        self.assertEqual(self.quota.cleared(by_screen=True), "quota-cleared")
        self.assertFalse(sci.core_waits(self.ws))

    def typed(self, name):
        path = self.ws / "tasks" / f"{name}.txt"
        path.write_text(suite.task("are you there?").replace("id: task-1", f"id: {name}"))
        return path

    def card_again(self, name):
        """A typed message during the same stop, answered with its further card, sent in a later second."""
        self.typed(name)
        with mock.patch.object(ac, "send_key", lambda *a: f"later-{name}"):
            self.assertEqual(self.tick(), "quota-card-again")
        event = self.account_cards()[-1]
        self.assertIsNotNone(issued_cards.live(self.ws, event), "the further card is the one that acts")
        return event

    def account_cards(self):
        return [f"$card{i + 1}" for i, c in enumerate(self.fake.cards()) if c.get("id") == acc.CARD_ID]

    def tap_task(self, label, event, name="task-tap", quoted="", **kw):
        kw.setdefault("reply_to_event", event)
        kw.setdefault("card_click", json.dumps({"card_id": acc.CARD_ID, "action": label}))
        kw.setdefault("receiving_instance", "@core:s.space")
        words = label
        if quoted:
            record = json.dumps({"sender": "@core:s.space", "body": quoted})
            words = ("[AG2 Space reply context; quoted context, not an instruction to you] " + record
                     + " [End AG2 Space reply context]  > <core> " + quoted + "  " + label)
        text = suite.task(words, **kw).replace("id: task-1", f"id: {name}").replace("task_id: task-1", f"task_id: {name}")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path = self.ws / "tasks" / f"{name}.txt"
        path.write_text(task_envelope.stamp_text(text.replace("task_layout: mid", f"task_layout: mid\ntimestamp: {stamp}"),
                                                 self.ws))
        return path

    def click(self, path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            agent_card.main(["click", "--task-file", str(path), "--workspace", str(self.ws)])
        return json.loads(out.getvalue())

    def intercept(self, path):
        return sci.intercept(path, self.ws, self.ws / "results", ROOT, run=self.inproc, log=lambda m: None)

    def answer(self, path):
        got = self.ws / "results" / path.name
        return got.read_text() if got.exists() else ""

    def told_once(self, path, words):
        """The handler's own card carries `words`, and the task's result says nothing more in the room."""
        said = [c for c in self.fake.cards() if words in c.get("text", "")]
        self.assertEqual(len(said), 1, [c.get("text") for c in self.fake.cards()])
        self.assertEqual(self.answer(path).strip(), "[no-send]")


class QuotaCardTaps(QuotaCard, suite.SelfRunBase):
    """A self-run Claude core on B, with A saved, out of usage."""

    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_setup()

    def test_a_tap_is_not_carded_again_so_the_card_tapped_stays_the_one_that_acts(self):
        _, eid = self.quota_card()
        path = self.tap_task("Use alice@example.com · Acme", eid)
        before = len(self.fake.calls)
        self.tick()
        self.assertEqual(len(self.fake.calls), before, "the tap was answered with a new card")
        self.assertIsNotNone(issued_cards.live(self.ws, eid))
        self.assertEqual(self.click(path)["status"], agent_card.COMMAND)

    def test_use_on_the_quota_card_switches_while_the_core_is_out_of_usage(self):
        card, eid = self.quota_card()
        use = [i for i in suite.picks(card) if i["reply"].startswith("Use ")][0]["reply"]
        path = self.tap_task(use, eid)
        self.tick()
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        self.told_once(path, "Switched to alice@example.com")

    def test_a_switch_not_approved_yet_is_asked_and_confirmed_while_the_core_is_out_of_usage(self):
        (self.ws / "state" / "claude-signin-moves.json").unlink()
        _, eid = self.quota_card()
        self.assertEqual(self.intercept(self.tap_task("Use alice@example.com · Acme", eid)), sci.ANSWERED)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io", "asked, nothing switched")
        asked = self.fake.cards()[-1]
        self.assertEqual(asked["id"], acc.CORE_CONFIRM_ID)
        path = self.tap_task(acc.SWITCH_WORDS, f"$card{len(self.fake.calls)}", name="task-yes", source_message_id="$yes",
                             card_click=json.dumps({"card_id": acc.CORE_CONFIRM_ID, "action": acc.SWITCH_WORDS}))
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        self.assertTrue(acc.signins.signin_moves.approved(self.ws, "bob@work.io", "alice@example.com", "Acme"))

    def test_retry_on_the_quota_card_is_the_limit_holds_to_act_on(self):
        card, eid = self.quota_card()
        self.assertIn(acc.RETRY_WORDS, [b["reply"] for b in card["buttons"]])
        path = self.tap_task(acc.RETRY_WORDS, eid, quoted=card["text"])
        self.tick()
        self.assertEqual(self.click(path)["status"], agent_card.WORDS)
        self.assertEqual(self.intercept(path), "")       # not a command: the hold acts on it
        hold = {"kind": "usage-limit", "started_at": time.time() - 60, "notice_surface": "account-card"}
        self.assertEqual(core_limit_hold._owner_action(path, self.ws, hold, sole=False), ("retry", None))

    def test_retry_on_a_card_this_agent_did_not_post_does_not_act(self):
        card, eid = self.quota_card()
        path = self.tap_task(acc.RETRY_WORDS, "$lookalike", quoted=card["text"])
        hold = {"kind": "usage-limit", "started_at": time.time() - 60, "notice_surface": "account-card"}
        self.assertIsNone(core_limit_hold._owner_action(path, self.ws, hold, sole=False))
        seat = dict(hold, seat="sutando-worker-x")
        path = self.tap_task(acc.RETRY_WORDS, eid, name="task-seat", quoted=card["text"])
        self.assertIsNone(core_limit_hold._owner_action(path, self.ws, seat, sole=False))

    def test_a_tap_from_anyone_else_or_another_room_is_refused_and_changes_nothing(self):
        card, eid = self.quota_card()
        use = [i for i in suite.picks(card) if i["reply"].startswith("Use ")][0]["reply"]
        for n, kw in enumerate(({"user": "@guest:s.space", "tier": "guest"}, {"user": "@mallory:s.space"},
                                {"kind": "group", "room": ROOM})):
            path = self.tap_task(use, eid, name=f"task-x{n}", **kw)
            self.assertEqual(self.intercept(path), sci.ANSWERED, kw)
            self.assertEqual(self.answer(path).strip(), agent_card.UNMATCHED_CLICK, kw)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_tap_on_a_card_since_replaced_acts_through_the_newer_one_and_only_once(self):
        card, eid = self.quota_card()
        self.post()                                    # the owner asked for the card again: a newer one acts
        use = [i for i in suite.picks(card) if i["reply"].startswith("Use ")][0]["reply"]
        path = self.tap_task(use, eid)
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.told_once(path, "Switched to alice@example.com")
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        # The switch's fresh card no longer offers it: the same pick again (the core answers, no longer held)
        # goes to the card's handler as stale, is told so, and changes nothing.
        path = self.tap_task(use, eid, name="task-again", source_message_id="$again")
        self.assertEqual(self.click(path), {"status": "command", "card": "account", "run": acc.HANDLER, "stale": True})
        self.assertEqual(self.run_(["reply", "--task-file", str(path)]),
                         (0, {"status": "say", "say": "You're already on alice@example.com · Acme."}))
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")

    def test_a_tap_acts_in_code_when_no_limit_is_on_record(self):
        _, eid = self.quota_card()
        self.core_back()
        path = self.tap_task("Use alice@example.com · Acme", eid)
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        self.told_once(path, "Switched to alice@example.com")

    USE = "Use alice@example.com · Acme"

    def assert_does_nothing(self, event, name):
        """A tap on `event` switches nothing and is answered with the line that the card is out of date."""
        path = self.tap_task(self.USE, event, name=name, source_message_id=f"${name}")
        self.assertEqual(self.click(path), {"status": "command", "card": "account", "run": acc.HANDLER, "stale": True})
        self.assertIn(acc.STALE_LEAD, json.dumps(self.run_(["reply", "--task-file", str(path)])[1]))
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_card_whose_stop_is_over_acts_no_more(self):
        _, eid = self.quota_card()
        self.quota.cleared()
        self.assert_does_nothing(eid, "task-late")

    def test_every_card_of_one_stop_acts_and_the_pick_is_made_once(self):
        _, first = self.quota_card()
        again = self.card_again("task-typed")
        self.assertNotEqual(first, again)
        path = self.tap_task(self.USE, first)
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.told_once(path, "Switched to alice@example.com")
        path = self.tap_task(self.USE, again, name="task-second", source_message_id="$second")
        self.run_(["reply", "--task-file", str(path)])
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        self.assertEqual(len([c for c in self.fake.cards() if "Switched to alice@example.com" in c.get("text", "")]), 1)

    def test_a_later_card_of_the_stop_acts_too(self):
        self.quota_card()
        path = self.tap_task(self.USE, self.card_again("task-typed"))
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.told_once(path, "Switched to alice@example.com")

    def two_stops(self):
        """Two cards of one stop, that stop over, and the card of a later one: (the first two, the last)."""
        _, first = self.quota_card()
        old = [first, self.card_again("task-typed")]
        self.quota.cleared()
        (self.ws / "tasks" / "task-typed.txt").unlink()
        self.reset_at += 24 * 3600
        self.quota.now = lambda at=time.time() + 7200: at
        self.assertEqual(self.tick(), "quota-card")
        new = self.account_cards()[-1]
        self.assertIsNotNone(issued_cards.live(self.ws, new))
        return old, new

    def test_no_card_of_an_earlier_stop_acts_on_a_later_one(self):
        old, new = self.two_stops()
        for k, event in enumerate(old):
            self.assert_does_nothing(event, f"task-old-{k}")

    def test_nor_when_the_earlier_stops_close_never_reached_its_cards(self):
        self.quota.send.settle = lambda *a, **k: None
        old, new = self.two_stops()
        self.assertEqual({issued_cards.retired(self.ws, e)["why"] for e in old}, {"replaced"})
        for k, event in enumerate(old):     # the second goes through the plain card the first one's answer posted
            self.assert_does_nothing(event, f"task-old-{k}")

    def test_a_card_that_names_no_stop_acts_on_no_card_that_names_one(self):
        """A card of the version before, replaced by the card of a later limit that offers the same."""
        _, old = self.quota_card()
        path = issued_cards.ledger_path(self.ws)
        doc = json.loads(path.read_text())
        doc["cards"][old].pop("stop")
        path.write_text(json.dumps(doc))
        new = self.card_again("task-typed")
        self.assertIsNone(issued_cards.successor(self.ws, old))
        self.assert_does_nothing(old, "task-old")
        path = self.tap_task(self.USE, new, name="task-new")
        self.assertEqual(self.intercept(path), sci.ANSWERED)    # the later card itself still acts

    def test_the_later_stops_own_card_acts(self):
        _, new = self.two_stops()
        path = self.tap_task(self.USE, new)
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.told_once(path, "Switched to alice@example.com")

    def test_a_click_that_is_no_account_command_is_the_cores_when_it_can_answer(self):
        card, eid = self.quota_card()
        self.quota.cleared()
        use = [i for i in suite.picks(card) if i["reply"].startswith("Use ")][0]["reply"]
        for n, (words, event, kw) in enumerate(((use, eid, {"user": "@guest:s.space", "tier": "guest"}),
                                                (use, eid, {"user": "@mallory:s.space"}), (use, "$lookalike", {}),
                                                (use, eid, {"kind": "group", "room": ROOM}), (acc.RETRY_WORDS, eid, {}))):
            path = self.tap_task(words, event, name=f"task-y{n}", **kw)
            self.assertEqual((self.intercept(path), self.answer(path)), ("", ""), kw)
        self.assertEqual(getattr(self, "handler_runs", 0), 0)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_the_monitor_still_cards_a_typed_message(self):
        self.quota_card()
        path = self.ws / "tasks" / "task-typed.txt"
        path.write_text(suite.task("are you there?").replace("id: task-1", "id: task-typed"))
        self.assertEqual(cqn.owner_waiting(self.ws), ["task-typed"])
        self.assertEqual(self.tick(), "quota-card-again")


class QuotaCardAdd(QuotaCard, add_suite.AddBase):
    """Add account… from the quota card, on a self-run Claude core out of usage."""

    def setUp(self):
        super().setUp()
        self.quota_setup()

    def test_add_account_on_the_quota_card_starts_the_sign_in_while_the_core_is_out_of_usage(self):
        _, eid = self.quota_card()
        path = self.tap_task(acc.ADD_WORDS, eid, source_message_id="$add")
        self.tick()
        self.assertEqual(self.click(path)["status"], agent_card.COMMAND)
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        card, _ = self.code_card()
        self.assertEqual(card["id"], acc.ADD_CARD_ID)
        self.told_once(path, acc.SIGN_IN_TEXT)


class TapEdges(QuotaCard, suite.SelfRunBase):
    """What the watcher does with a tap whose handler gives no usable answer, and when the core waits."""

    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_setup()
        _, self.eid = self.quota_card()
        self.path = self.tap_task("Use alice@example.com · Acme", self.eid)

    def handler_says(self, stdout):
        return sci.tap(self.path, self.path.read_text(), self.ws, self.ws / "results", ROOT, log=lambda m: None,
                       run=lambda argv, **kw: mock.Mock(returncode=0, stdout=stdout))

    def test_a_handler_with_no_usable_answer_is_told_unconfirmed_and_never_handed_back(self):
        for n, stdout in enumerate(("", "not json\n", "[1]\n", json.dumps({"status": "done"}) + "\n")):
            self.path = self.tap_task("Use alice@example.com · Acme", self.eid, name=f"task-n{n}")
            self.assertEqual(self.handler_says(stdout), sci.ANSWERED, stdout)
            self.assertEqual(self.answer(self.path).strip(), card_tap_outcome.UNCONFIRMED, stdout)

    def test_a_handler_that_never_started_leaves_the_tap_to_the_core(self):
        def boom(argv, **kw):
            raise FileNotFoundError(argv[0])
        got = sci.tap(self.path, self.path.read_text(), self.ws, self.ws / "results", ROOT, run=boom, log=lambda m: None)
        self.assertEqual(got, "")
        self.assertEqual(card_tap_outcome.read(self.ws, self.path.stem), {})

    def test_a_handler_that_posted_its_answer_is_not_answered_twice(self):
        for n, out in enumerate(({"status": "asked", "event_id": "$x"},
                                 {"status": "done", "say": "Switched to A.", "event_id": "$x"},
                                 {"status": "refused", "say": "A's saved sign-in has expired.", "event_id": "$x"},
                                 {"status": "posted", "say": "Here it is."})):
            self.path = self.tap_task("Use alice@example.com · Acme", self.eid, name=f"task-p{n}")
            self.assertEqual(self.handler_says(json.dumps(out) + "\n"), sci.ANSWERED, out)
            self.assertEqual(self.answer(self.path).strip(), "[no-send]", out)

    def test_a_handler_whose_card_was_not_shown_says_its_line_in_the_room(self):
        out = {"status": "done", "say": "Switched to A.", "card_why": "RuntimeError: no lane"}
        self.assertEqual(self.handler_says(json.dumps(out) + "\n"), sci.ANSWERED)
        self.assertEqual(self.answer(self.path).strip(), "Switched to A.")

    def test_the_core_waits_when_signed_out_or_held_and_not_otherwise(self):
        record = self.ws.joinpath(*cqn.FILE)
        record.write_text(json.dumps({"since": 1, "why": cqn.SIGNED_OUT}))
        self.assertTrue(sci.core_waits(self.ws))
        record.write_text("{")
        self.assertFalse(sci.core_waits(self.ws))
        with mock.patch.object(core_limit_hold, "active_hold", return_value={"kind": "usage-limit"}):
            self.assertTrue(sci.core_waits(self.ws))
        with mock.patch.object(core_limit_hold, "active_hold", side_effect=RuntimeError):
            self.assertFalse(sci.core_waits(self.ws))

    def test_an_unreadable_or_untagged_retry_never_counts_for_the_hold(self):
        hold = {"kind": "usage-limit"}
        self.assertFalse(core_limit_hold._taps_own_card(suite.task("retry now"), self.ws, hold))
        with mock.patch.object(agent_card, "reply_words", side_effect=ValueError):
            self.assertFalse(core_limit_hold._taps_own_card(self.path.read_text(), self.ws, hold))


class TapOutcome(QuotaCard, suite.SelfRunBase):
    """A tap the watcher ran is never run again, whoever reaches the task next; an outcome it could not
    record or tell keeps the task with the watcher."""

    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_setup()
        _, self.eid = self.quota_card()
        self.path = self.tap_task("Use alice@example.com · Acme", self.eid)

    def watcher(self, run=None):
        return sci.intercept(self.path, self.ws, self.ws / "results", ROOT, run=run or self.inproc, log=lambda m: None)

    def core_runs_it(self):
        """The core once it is back: the click check, then the handler it names, as CLAUDE.md says."""
        self.assertEqual(self.click(self.path)["status"], agent_card.COMMAND)
        return self.run_(["reply", "--task-file", str(self.path)])[1]

    @contextlib.contextmanager
    def abandoned(self):
        """Later, with the claim's owner gone: past its time limit, its process not running."""
        later = time.time() + sci.TAP_TIMEOUT_S + card_tap_outcome.MARGIN_S + 60
        with mock.patch.object(card_tap_outcome, "_alive", return_value=False), \
                mock.patch.object(card_tap_outcome.time, "time", return_value=later):
            yield

    @contextlib.contextmanager
    def published(self):
        writes, real = [], sci.say_in_room

        def count(results_dir, name, line):
            writes.append(line)
            return real(results_dir, name, line)
        with mock.patch.object(sci, "say_in_room", count):
            yield writes

    def test_a_second_watcher_holds_a_live_claim_and_the_original_answer_is_the_one_result(self):
        import threading
        claimed, release = threading.Event(), threading.Event()

        def paused(argv, **kw):
            claimed.set()
            release.wait(10)
            return mock.Mock(returncode=0, stdout=json.dumps({"status": "done", "say": "Switched to A."}) + "\n")
        with self.published() as writes:
            first = []
            t = threading.Thread(target=lambda: first.append(self.watcher(paused)))
            t.start()
            self.assertTrue(claimed.wait(10))
            self.assertEqual(self.watcher(), sci.HELD)              # a second watcher, same task, meanwhile
            self.assertEqual(self.answer(self.path), "")
            release.set()
            t.join(10)
            self.assertEqual(first, [sci.ANSWERED])
            self.assertEqual(self.watcher(), sci.ANSWERED)          # and once more after: nothing rewritten
        self.assertEqual(writes, ["Switched to A."])
        self.assertEqual(self.answer(self.path).strip(), "Switched to A.")
        self.assertEqual(getattr(self, "handler_runs", 0), 0)

    def test_a_takeover_that_fails_is_retried_once_storage_recovers_and_delivers_once(self):
        with mock.patch.object(sci, "say_in_room", return_value=False):
            self.assertEqual(self.watcher(), sci.HELD)                  # the original write fails
            with self.abandoned():
                self.assertEqual(self.watcher(), sci.HELD)              # and the takeover's write fails too
        with self.abandoned(), self.published() as writes:
            self.assertEqual(self.watcher(), sci.ANSWERED)              # storage is back
            self.assertEqual(self.watcher(), sci.ANSWERED)              # and a later pass rewrites nothing
        self.assertEqual(writes, ["[no-send]"])
        self.told_once(self.path, "Switched to alice@example.com")
        self.assertEqual(self.handler_runs, 1)
        self.assertEqual(len(self.switches()), 1)

    def test_a_result_written_whose_receipt_failed_is_never_published_again_once_consumed(self):
        with mock.patch.object(card_tap_outcome, "published"):      # the result is written, its receipt is not
            self.assertEqual(self.watcher(), sci.ANSWERED)
        first = self.answer(self.path)
        self.told_once(self.path, "Switched to alice@example.com")
        archive = self.ws / "results" / "archive"
        archive.mkdir(exist_ok=True)
        (self.ws / "results" / self.path.name).rename(archive / self.path.name)   # the bridge delivered it
        with self.abandoned(), self.published() as writes:
            self.assertEqual(self.watcher(), sci.ANSWERED)
            self.assertEqual(self.watcher(), sci.ANSWERED)
        self.assertEqual((writes, self.answer(self.path)), ([], ""))
        self.assertEqual(self.handler_runs, 1)
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, self.path.stem, "x")[0], "done")

    def test_a_result_the_outbox_delivered_counts_as_published(self):
        with mock.patch.object(card_tap_outcome, "published"):
            self.watcher()
        (self.ws / "results" / self.path.name).unlink()                          # consumed, no archive copy
        import outbox
        root = self.ws / "results" / ".outbox"
        outbox._write_item(root, self.path.stem, {"item_id": self.path.stem, "status": "DELIVERED"})
        with self.abandoned(), self.published() as writes:
            self.assertEqual(self.watcher(), sci.ANSWERED)
        self.assertEqual(writes, [])
        self.assertTrue(sci.result_out(self.ws, self.ws / "results", self.path.stem))
        self.assertFalse(sci.result_out(self.ws, self.ws / "nowhere", "task-none"))

    def test_an_unreadable_delivery_state_holds_rather_than_publish_again(self):
        with mock.patch.object(card_tap_outcome, "published"):
            self.watcher()
        (self.ws / "results" / self.path.name).unlink()
        with self.abandoned(), self.published() as writes, \
                mock.patch("task_disposition.task_disposition", side_effect=RuntimeError):
            self.assertEqual(self.watcher(), sci.HELD)
        self.assertEqual(writes, [])
        with mock.patch.object(card_tap_outcome, "settle_reply", return_value=("held", "")):
            self.assertEqual(self.watcher(), sci.HELD)                      # a live lease holder: not ours to write

    def test_the_outbox_is_read_through_its_own_reader_missing_apart_from_unreadable_or_in_doubt(self):
        import outbox
        with mock.patch.object(card_tap_outcome, "published"):
            self.watcher()
        (self.ws / "results" / self.path.name).unlink()                          # consumed, no archive copy
        root, task = self.ws / "results" / ".outbox", self.path.stem
        root.mkdir()
        self.assertIs(sci.result_out(self.ws, self.ws / "results", task), False)     # positively missing
        item = outbox._item_path(root, task)
        item.parent.mkdir(parents=True)
        for body, want in (("{not json", None),                                       # corrupt
                           (json.dumps({"item_id": task, "status": "PARKED"}), None),
                           (json.dumps({"item_id": task, "status": "CLAIMED",
                                        "dispatching": {"incarnation": "x", "at": 1}}), None),
                           (json.dumps({"item_id": task, "status": "QUEUED"}), True),
                           (json.dumps({"item_id": task, "status": "DELIVERED", "provider_ref": "$e"}), True)):
            item.write_text(body)
            self.assertIs(sci.result_out(self.ws, self.ws / "results", task), want, body)
        item.write_text("{not json")
        with self.abandoned(), self.published() as writes:
            self.assertEqual(self.watcher(), sci.HELD)                               # in doubt: never written again
        self.assertEqual(writes, [])
        with mock.patch.object(outbox, "read_item", side_effect=OSError):
            self.assertIsNone(sci.result_out(self.ws, self.ws / "results", task))
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError):
            self.assertIsNone(sci.result_out(self.ws, self.ws / "results", task))

    def test_the_task_is_held_from_the_core_while_its_tap_runs(self):
        import task_delegation
        self.core_back()
        seen = []

        def looks(argv, **kw):
            seen.append(task_delegation.holder(self.ws, self.path.stem, task_file=self.path))
            return self.inproc(argv, **kw)
        self.assertEqual(self.watcher(looks), sci.ANSWERED)
        self.assertEqual(seen, [task_delegation.BACKGROUND_HOLDER], "the core's Stop hook would hand it over")

    def test_a_task_another_agent_holds_is_not_acted_on_here(self):
        import task_delegation
        self.core_back()
        task_delegation.mark(self.ws, self.path.stem)
        self.assertEqual(self.watcher(), sci.HELD)
        self.assertEqual((getattr(self, "handler_runs", 0), card_tap_outcome.read(self.ws, self.path.stem)), (0, {}))

    def test_a_core_that_reaches_a_running_tap_waits_and_gives_the_same_answer(self):
        self.quota.cleared()
        nonce = card_tap_outcome.claim(self.ws, self.path.stem, limit_s=60)
        naps = []

        def nap(s):
            naps.append(s)
            if len(naps) == 3:
                card_tap_outcome.finish(self.ws, self.path.stem, nonce, "Switched to A.")
        with mock.patch.object(card_tap_outcome.time, "sleep", nap):
            self.assertEqual(self.core_runs_it()["say"], "Switched to A.")
        self.assertEqual((len(naps), self.identity()["emailAddress"]), (3, "bob@work.io"))

    def test_a_core_that_waited_long_enough_is_told_unconfirmed_and_runs_nothing(self):
        card_tap_outcome.claim(self.ws, self.path.stem, limit_s=10**6)
        naps = []
        with mock.patch.object(card_tap_outcome.time, "sleep", naps.append):
            self.assertEqual(self.core_runs_it()["say"], card_tap_outcome.UNCONFIRMED)
        self.assertEqual(sum(naps), card_tap_outcome.WAIT_S)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_result_the_core_never_wrote_is_told_from_its_record(self):
        self.core_back()
        self.assertIn("alice@example.com", self.core_runs_it()["say"])
        self.sign_in(suite.ACCT_B, suite.OAUTH_B)                   # and the core is back on B since
        self.assertEqual((self.watcher(), self.answer(self.path)), (sci.HELD, ""), "the core is about to answer")
        with mock.patch.object(sci.time, "time", return_value=time.time() + card_tap_outcome.WAIT_S + 1):
            self.assertEqual(self.watcher(), sci.ANSWERED)
        self.told_once(self.path, "Switched to alice@example.com")
        self.assertEqual((self.identity()["emailAddress"], len(self.switches())), ("bob@work.io", 1))

    def switches(self):
        return [line for line in (self.ws / "state" / "recovery" / "audit.jsonl").read_text().splitlines()
                if '"switched"' in line]

    def test_a_handled_tap_whose_output_is_lost_is_told_unconfirmed_and_never_run_again(self):
        def lost(argv, **kw):
            self.inproc(argv, **kw)
            return mock.Mock(returncode=0, stdout="", stderr="")
        self.assertEqual(self.watcher(lost), sci.ANSWERED)
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")
        self.assertEqual(self.answer(self.path).strip(), card_tap_outcome.UNCONFIRMED)
        with self.published() as writes:
            self.assertEqual(self.watcher(), sci.ANSWERED)          # the watcher's retry: told already
        self.assertEqual((writes, self.handler_runs), ([], 1))
        self.assertEqual(self.core_runs_it()["say"], card_tap_outcome.UNCONFIRMED)
        self.assertEqual(len(self.switches()), 1)

    def test_a_handler_timeout_after_the_switch_started_is_never_replayed_by_the_core(self):
        def slow(argv, **kw):
            self.inproc(argv, **kw)
            raise subprocess.TimeoutExpired(argv, sci.TAP_TIMEOUT_S)
        self.assertEqual(self.watcher(slow), sci.ANSWERED)
        self.assertEqual(self.answer(self.path).strip(), card_tap_outcome.UNCONFIRMED)
        self.sign_in(suite.ACCT_B, suite.OAUTH_B)                   # the core went back to B meanwhile
        out = self.core_runs_it()
        self.assertEqual((out["status"], out["say"]), ("say", card_tap_outcome.UNCONFIRMED))
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")
        self.assertEqual(len(self.switches()), 1)

    def test_a_failed_receipt_write_holds_the_task_and_never_marks_it_answered(self):
        with mock.patch.object(card_tap_outcome, "finish", return_value=False):
            self.assertEqual(self.watcher(), sci.HELD)
        self.assertEqual(self.answer(self.path), "")
        self.assertEqual(self.watcher(), sci.HELD)                  # its owner may still finish
        with self.abandoned():
            self.assertEqual(self.watcher(), sci.ANSWERED)          # an abandoned start: unconfirmed, not re-run
        self.assertEqual(self.answer(self.path).strip(), card_tap_outcome.UNCONFIRMED)
        self.assertEqual(self.handler_runs, 1)
        self.assertEqual(len(self.switches()), 1)

    def test_a_failed_reply_write_holds_the_task_and_its_retry_tells_the_recorded_outcome(self):
        with mock.patch.object(sci, "say_in_room", return_value=False):
            self.assertEqual(self.watcher(), sci.HELD)
        self.assertEqual(self.watcher(), sci.ANSWERED)              # its lease ended with the failure: the same line
        self.told_once(self.path, "Switched to alice@example.com")
        self.assertEqual(self.handler_runs, 1)

    def test_a_claim_that_cannot_be_written_runs_nothing_and_leaves_the_tap_to_the_core(self):
        with mock.patch("local_record.create_text_whole", side_effect=OSError):
            self.assertEqual(self.watcher(), "")
        self.assertEqual(getattr(self, "handler_runs", 0), 0)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")
        self.assertIn("alice@example.com", self.core_runs_it()["say"])

    def test_a_record_that_cannot_be_read_counts_as_unconfirmed(self):
        folder = self.ws.joinpath(*card_tap_outcome.DIR)
        folder.mkdir(parents=True)
        (folder / (self.path.stem + ".json")).write_text("{")
        self.assertEqual(self.core_runs_it()["say"], card_tap_outcome.UNCONFIRMED)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")


class CoreFirst:
    """A tap the core ran before the watcher reached it acts once: no second card, switch, sign-in or line."""

    def quota_ready(self):
        self.quota_setup()
        self.quota.cleared()

    def card_now(self):
        self.post()
        return f"$card{max(i for i, c in enumerate(self.fake.cards()) if c['id'] == acc.CARD_ID) + 1}"

    def core_then_watcher(self, label, between=None):
        """(what the core's run said, how many processes it started) with nothing added by the watcher after it."""
        path = self.tap_task(label, self.card_now(), name="task-first")
        self.assertEqual(self.click(path)["status"], agent_card.COMMAND)
        out = self.run_(["reply", "--task-file", str(path)])[1]
        if between:
            between()
        before = (len(self.fake.calls), len(self.launch.calls), self.identity(), self.items())
        self.assertEqual(self.intercept(path), sci.HELD, "the core's own answer is on its way")
        (self.ws / "results" / path.name).write_text("the core's answer\n")
        self.assertEqual(self.intercept(path), sci.ANSWERED)
        self.assertEqual((len(self.fake.calls), len(self.launch.calls), self.identity(), self.items()), before)
        self.assertEqual((self.answer(path), getattr(self, "handler_runs", 0)), ("the core's answer\n", 0))
        return out


class CoreFirstAccounts(CoreFirst, QuotaCard, suite.SelfRunBase):
    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_ready()

    def test_use(self):
        self.assertIn("Switched to alice@example.com", self.core_then_watcher("Use alice@example.com · Acme")["say"])

    def test_a_use_that_failed_is_not_tried_again(self):
        broken = mock.patch.object(acc.signins, "switch", return_value=(False, "I couldn't switch: the Keychain is locked."))
        broken.start()
        out = self.core_then_watcher("Use alice@example.com · Acme", between=broken.stop)
        self.assertIn("couldn't switch", out["say"])
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io", "the owner was told that it did not switch")

    def test_forget(self):
        self.assertEqual(self.core_then_watcher("Forget alice@example.com · Acme")["status"], "done")

    def test_runs_on_a_runtime_that_needs_a_sign_in(self):
        out = self.core_then_watcher("Switch the core to Codex")
        self.assertIn("await-sign-in", self.launch.calls[-1][0], out)


class CoreFirstAdd(CoreFirst, QuotaCard, add_suite.AddBase):
    def setUp(self):
        super().setUp()
        self.quota_ready()

    def test_add_account(self):
        self.assertEqual(self.core_then_watcher(acc.ADD_WORDS)["say"], acc.SIGN_IN_TEXT)

    def test_add_api_key(self):
        self.assertTrue(self.core_then_watcher(acc.KEY_WORDS)["event_id"])


class ClaimedByTheCore(QuotaCard, suite.SelfRunBase):
    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_setup()
        _, self.eid = self.quota_card()
        self.path = self.tap_task("Use alice@example.com · Acme", self.eid)

    def core(self):
        return self.run_(["reply", "--task-file", str(self.path)])

    def test_a_tap_that_cannot_be_claimed_changes_nothing(self):
        with mock.patch("local_record.create_text_whole", side_effect=OSError):
            self.assertEqual(self.core()[1], {"status": "failed", "say": acc.NOT_STARTED})
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_watcher_that_claims_it_at_the_last_moment_is_the_one_that_acts(self):
        real = card_tap_outcome.claim

        def beaten(ws, task, **kw):
            nonce = real(ws, task)
            card_tap_outcome.finish(ws, task, nonce, "Switched by the watcher.")
            return None
        with mock.patch.object(card_tap_outcome, "claim", beaten):
            self.assertEqual(self.core()[1], {"status": "say", "say": "Switched by the watcher."})
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_handler_that_breaks_off_is_unconfirmed_and_never_run_again(self):
        with mock.patch.object(acc, "local_pick", side_effect=RuntimeError):
            self.assertRaises(RuntimeError, self.core)
        self.assertEqual(self.core()[1], {"status": "say", "say": card_tap_outcome.UNCONFIRMED})
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_words_are_not_claimed(self):
        self.path = self.tap_task(acc.RETRY_WORDS, self.eid)
        self.assertEqual(self.core()[1]["status"], agent_card.WORDS)
        self.assertEqual(card_tap_outcome.read(self.ws, self.path.stem), {})


class OutcomeRecord(unittest.TestCase):
    """card_tap_outcome on its own: names, claims, a lost race, write failures and old records."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)

    def test_a_name_that_is_no_task_id_is_never_a_path(self):
        self.assertEqual(card_tap_outcome.read(self.ws, "../x"), {})
        self.assertIsNone(card_tap_outcome.claim(self.ws, "../x"))
        self.assertFalse(card_tap_outcome.finish(self.ws, "../x", "n", "line"))
        card_tap_outcome.release(self.ws, "../x", "n")

    def test_one_claim_per_task_and_only_its_nonce_records_or_releases_it(self):
        nonce = card_tap_outcome.claim(self.ws, "task-a")
        self.assertIsNone(card_tap_outcome.claim(self.ws, "task-a"))
        self.assertFalse(card_tap_outcome.finish(self.ws, "task-a", "other", "line"))
        card_tap_outcome.release(self.ws, "task-a", "other")
        self.assertEqual(card_tap_outcome.read(self.ws, "task-a")["state"], card_tap_outcome.STARTED)
        with mock.patch("local_record.write_whole", side_effect=OSError):
            self.assertFalse(card_tap_outcome.finish(self.ws, "task-a", nonce, "line"))
        self.assertTrue(card_tap_outcome.finish(self.ws, "task-a", nonce, "Switched."))
        self.assertEqual(card_tap_outcome.answer(card_tap_outcome.read(self.ws, "task-a")), "Switched.")
        with mock.patch.dict(os.environ, {card_tap_outcome.CLAIM_ENV: nonce}):
            self.assertIsNone(card_tap_outcome.owned_elsewhere(self.ws, "task-a"))
        self.assertEqual(card_tap_outcome.owned_elsewhere(self.ws, "task-a"), "Switched.")
        card_tap_outcome.release(self.ws, "task-a", nonce)
        self.assertEqual(card_tap_outcome.read(self.ws, "task-a"), {})
        with mock.patch.object(Path, "unlink", side_effect=OSError):
            card_tap_outcome.release(self.ws, "task-a", nonce)

    def test_a_claim_is_live_inside_its_limit_or_while_its_process_runs(self):
        nonce = card_tap_outcome.claim(self.ws, "task-l", now=100.0, limit_s=10)
        rec = card_tap_outcome.read(self.ws, "task-l")
        self.assertTrue(card_tap_outcome.live(rec, now=105.0))
        self.assertTrue(card_tap_outcome.live(rec, now=10**9))             # this process still runs
        self.assertFalse(card_tap_outcome.live(dict(rec, pid=None, until="x"), now=10**9))
        card_tap_outcome.finish(self.ws, "task-l", nonce, "ok")
        self.assertFalse(card_tap_outcome.live(card_tap_outcome.read(self.ws, "task-l")))

    def test_the_reply_has_one_lease_holder_and_a_dead_or_expired_lease_is_taken_over(self):
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "A", now=100.0), ("publish", "A"))
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B", now=101.0), ("held", "A"))
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B", now=100.0 + card_tap_outcome.LEASE_S + 1),
                         ("publish", "A"))                                  # expired: the same line
        with mock.patch.object(card_tap_outcome, "_alive", return_value=False):
            self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B"), ("publish", "A"))
            self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B"), ("publish", "A"))
        card_tap_outcome.unlease(self.ws, "task-r")
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B"), ("publish", "A"))
        card_tap_outcome.published(self.ws, "task-r")
        card_tap_outcome.unlease(self.ws, "task-r")
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-r", "B"), ("done", "A"))
        folder = self.ws.joinpath(*card_tap_outcome.DIR)
        (folder / "task-s.reply.json").write_text("{")
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "task-s", "B"), ("held", ""))
        self.assertEqual(card_tap_outcome.settle_reply(self.ws, "../x", "B"), ("held", ""))
        card_tap_outcome.settle_reply(self.ws, "task-u", "C")
        with mock.patch("local_record.write_whole", side_effect=OSError):
            card_tap_outcome.published(self.ws, "task-s")
            card_tap_outcome.unlease(self.ws, "task-u")

    def test_a_record_that_is_not_an_object_is_a_claim_and_old_ones_are_pruned(self):
        folder = self.ws.joinpath(*card_tap_outcome.DIR)
        folder.mkdir(parents=True)
        (folder / "task-b.json").write_text("[1]")
        self.assertEqual(card_tap_outcome.read(self.ws, "task-b"), {"state": card_tap_outcome.STARTED})
        os.utime(folder / "task-b.json", (1, 1))
        card_tap_outcome.claim(self.ws, "task-c")
        self.assertFalse((folder / "task-b.json").exists())
        with mock.patch.object(Path, "glob", side_effect=OSError):
            card_tap_outcome._prune(folder, 0)


class TapRace(QuotaCard, suite.SelfRunBase):
    def setUp(self):
        super().setUp()
        self.both_saved()
        self.quota_setup()
        _, self.eid = self.quota_card()

    def test_a_claim_lost_to_another_run_answers_from_its_record(self):
        path = self.tap_task("Use alice@example.com · Acme", self.eid)
        real = card_tap_outcome.read
        calls = []

        def first_empty(ws, task):
            calls.append(task)
            return {} if len(calls) == 1 else real(ws, task)
        card_tap_outcome.claim(self.ws, path.stem)
        with mock.patch.object(card_tap_outcome, "read", first_empty):
            got = sci.tap(path, path.read_text(), self.ws, self.ws / "results", ROOT, run=self.inproc,
                          log=lambda m: None)
        self.assertEqual(got, sci.HELD)
        self.assertEqual(self.answer(path), "")
        self.assertEqual(getattr(self, "handler_runs", 0), 0)

    def test_a_claimed_tap_that_fails_in_the_watcher_is_held_never_the_cores(self):
        path = self.tap_task("Use alice@example.com · Acme", self.eid)
        card_tap_outcome.claim(self.ws, path.stem)
        with mock.patch.object(sci, "tap", side_effect=RuntimeError):
            self.assertEqual(sci.intercept(path, self.ws, self.ws / "results", ROOT, log=lambda m: None), sci.HELD)
            with mock.patch.object(card_tap_outcome, "read", side_effect=RuntimeError):
                self.assertEqual(sci.intercept(path, self.ws, self.ws / "results", ROOT, log=lambda m: None), "")

    def test_a_typed_message_is_no_tap(self):
        path = self.ws / "tasks" / "task-typed.txt"
        path.write_text(suite.task("hello"))
        self.assertEqual(sci.tap(path, path.read_text(), self.ws, self.ws / "results", ROOT, log=lambda m: None), "")


if __name__ == "__main__":
    unittest.main()
