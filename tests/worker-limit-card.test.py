#!/usr/bin/env python3
"""Workers stopped by the same usage limit reach the owner as ONE card.

Each worker's monitor raised its own card, so one limit on one account rang once per worker. Now the
workers' records stay their own and the owner reads one card made from them (src/worker_limit_card.py):
one per account and limited model, what to do first, edited in place as workers join and leave, and
closed with the last of them.
"""
import importlib.util as u
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
spec = u.spec_from_file_location("ciw_worker_limit", REPO / "src" / "core-input-watch.py")
M = u.module_from_spec(spec)
spec.loader.exec_module(M)

import limit_auto_switch
import recovery_actions as RA
import runtime_models
import worker_limit_card as wlc
from hitl import recovery, tui_gate
from hitl.manager import HitlManager, HitlStore
from hitl.projector import WIRE_FIELD, project
from hitl.replies import REPLY_FIELD, HitlReplyHandler
from hitl.schema import STATUS_RESOLVED

PICKER = (REPO / "tests/fixtures/claude-model-menu/2.1.353-120-columns.txt").read_text()
FABLE = "You've reached your Fable limit · resets 3am"
OPUS = "You've reached your Opus limit · resets 3am"
WEEKLY = "You've hit your weekly limit · resets 3am"
WORKING = "❯ task-9\n● Done: the summary is in the room.\n✻ Worked for 2m 14s · done 4:05 PM\n"


def session(n):
    return f"sutando-worker-{n:032x}"


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = pathlib.Path(td.name)
        self.sent, self.accounts = [], {}
        self.menu(PICKER)
        for target, name, new in ((limit_auto_switch, "card_order", lambda run: []),
                                  (M.core_limit_hold, "limit_account", lambda ws, seat=None: self.accounts.get(seat, "one"))):
            p = patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def menu(self, picker):
        self.reads = getattr(self, "reads", 0) + 1
        runtime_models.record(self.ws, "claude", runtime_models.free_models(picker) if picker else [], now=self.reads)

    def manager(self):
        return HitlManager(HitlStore(self.ws / "state" / "hitl" / "requirements"))  # fresh, as another monitor's

    def hits(self, n, name, said=FABLE):
        got = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", said, session(n),
                         seat=f"worker {name}", runtime="claude", workspace=self.ws)
        self.assertTrue(wlc.is_member(got), "the worker's own record is shown on the shared card")
        self.post()
        return got

    def works(self, n):
        M.verify_step(self.manager(), self.ws, session(n), False, state="busy", seat=session(n))
        M.resolve_escalations(self.manager(), session(n), pane=WORKING, runtime="claude", workspace=self.ws)
        self.post()

    def post(self):
        project(self.manager(), lambda p: (self.sent.append(p), {"ok": True, "event_id": f"$e{len(self.sent)}"})[1], "!room")

    def cards(self):
        return [r for r in self.manager().active() if r.subject.get("source") == wlc.SOURCE]

    def new_messages(self):
        return [p for p in self.sent if p.get("op") == "message"]


class OneCardPerCause(Base):
    def test_four_workers_at_one_limit_are_one_card_and_one_alert(self):
        for n, name in enumerate(("Ada", "Ben", "Cleo", "Dan"), 1):
            self.hits(n, name)
        [card] = self.cards()
        self.assertEqual(card.title, "4 workers are at the Fable limit")
        self.assertIn("Ada, Ben, Cleo and Dan can't continue until ", card.message)
        self.assertEqual(len(self.new_messages()), 1, "a worker that joins edits the card, it does not ring again")
        self.assertIn("4 workers are at the Fable limit", str(self.sent[-1]))

    def test_one_worker_is_named_in_the_title(self):
        self.hits(1, "Ada")
        self.assertEqual(self.cards()[0].title, "Ada is at the Fable limit")

    def test_a_worker_that_works_again_leaves_and_the_last_one_closes_it(self):
        for n, name in enumerate(("Ada", "Ben", "Cleo"), 1):
            self.hits(n, name)
        [card] = self.cards()
        self.works(1)
        [left] = self.cards()
        self.assertEqual((left.id, left.title), (card.id, "2 workers are at the Fable limit"))
        self.assertNotIn("Ada", left.message)
        self.works(2)
        self.works(3)
        self.assertEqual(self.cards(), [])
        self.assertEqual([r.id for r in self.manager().active()], [])
        self.assertEqual(self.manager().get(card.id).status, STATUS_RESOLVED)
        self.hits(1, "Ada")
        self.assertNotEqual(self.cards()[0].id, card.id, "a limit after that is a new card")

    def test_a_last_worker_that_is_gone_closes_it_without_word_of_work(self):
        for ends in (("cancel", "cancel"), ("resolve", "cancel"), ("cancel", "resolve")):
            with self.subTest(ends=ends):
                self.sent.clear()
                for n, name in enumerate(("Ada", "Ben"), 1):
                    self.hits(n, name)
                [card] = self.cards()
                for n, how in enumerate(ends, 1):
                    own = next(r for r in self.manager().active() if r.subject.get("session") == session(n))
                    getattr(self.manager(), how)(own.id)
                    wlc.sync(self.manager())
                    self.post()
                self.post()
                self.assertEqual(self.manager().get(card.id).status, "cancelled" if ends[-1] == "cancel" else "resolved")
                self.assertEqual("has continued its work" in str(self.sent), ends[-1] == "resolve")

    def test_another_model_or_another_account_is_another_card(self):
        self.accounts[session(3)] = "two"
        self.hits(1, "Ada")
        self.hits(2, "Ben", OPUS)
        self.hits(3, "Cleo")
        self.assertEqual(sorted(c.title for c in self.cards()),
                         ["Ada is at the Fable limit", "Ben is at the Opus limit", "Cleo is at the Fable limit"])

    def test_a_screen_that_repaints_changes_nothing(self):
        self.hits(1, "Ada")
        [card] = self.cards()
        for said in (FABLE, FABLE + "\n❯ task-2", FABLE):
            self.hits(1, "Ada", said)
        self.assertEqual([(c.id, c.revision) for c in self.cards()], [(card.id, card.revision)])
        self.assertEqual(wlc.sync(self.manager()), [])

    def test_a_screen_that_says_less_keeps_what_is_known(self):
        self.accounts[session(1)] = ""      # an unread account: the screen is read again on every tick
        self.hits(1, "Ada", "You've reached your Fable limit")
        self.assertIn("I can't read when it ends.", self.cards()[0].message)
        self.hits(1, "Ada", FABLE)
        self.assertIn("until ", self.cards()[0].message)
        [card] = self.cards()
        self.hits(1, "Ada", "You've hit your usage limit")
        self.assertEqual([(c.id, c.title, c.message) for c in self.cards()], [(card.id, card.title, card.message)])

    def test_monitors_that_see_it_at_once_make_one_card(self):
        go, ts = threading.Barrier(6), []

        def one(n):
            m = self.manager()
            go.wait()
            M.escalate(m, "blocked-human", "d", "turn-rejected", FABLE, session(n), seat=f"worker W{n}",
                       runtime="claude", workspace=self.ws)
        for n in range(1, 7):
            ts.append(threading.Thread(target=one, args=(n,)))
            ts[-1].start()
        for t in ts:
            t.join(60)
        [card] = self.cards()
        self.assertEqual(card.title, "6 workers are at the Fable limit")


class WhatItRecommends(Base):
    def test_a_model_limit_recommends_the_model_the_automatic_switch_would_take(self):
        self.hits(1, "Ada")
        row = limit_auto_switch.pick(self.ws, "claude", None, "Fable")
        self.assertTrue(self.cards()[0].message.startswith(f"I recommend switching to {row['label']}, "))

    def test_a_list_read_later_is_what_it_recommends_from(self):
        self.menu(None)
        self.hits(1, "Ada")
        self.menu(PICKER)
        self.hits(1, "Ada")
        self.assertIn("I recommend switching to ", self.cards()[0].message)
        self.assertEqual(len(self.new_messages()), 1)

    def test_a_limit_on_every_model_recommends_waiting(self):
        self.hits(1, "Ada", WEEKLY)
        [card] = self.cards()
        self.assertTrue(card.message.startswith(wlc.WAIT_EVERY), card.message)
        self.assertEqual(card.title, "Ada is at the usage limit")

    def test_no_other_model_known_recommends_waiting(self):
        self.menu(None)
        self.hits(1, "Ada")
        self.assertTrue(self.cards()[0].message.startswith(wlc.WAIT + "\n"), self.cards()[0].message)


class ALimitIsNeverSilent(Base):
    def test_when_the_shared_card_fails_the_worker_shows_its_own(self):
        with patch.object(wlc, "_card", side_effect=RuntimeError("broken")):
            got = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, session(1),
                             seat="worker Ada", runtime="claude", workspace=self.ws)
        self.assertFalse(wlc.is_member(got))
        self.post()
        self.assertEqual(len(self.new_messages()), 1)
        self.assertIn(got.id, str(self.sent[0]))

    def test_a_shared_card_that_fails_does_not_stop_the_sessions_own_taps(self):
        with patch.object(wlc, "step", side_effect=RuntimeError("broken")), \
                patch.object(RA, "run_pending", return_value=[]) as ran:
            M.recovery_step(self.manager(), self.ws, "/s", session(1), "claude", "worker Ada")
        self.assertEqual(ran.call_count, 1)

    def test_a_card_from_before_stays_that_workers_own_until_it_closes(self):
        with patch.object(wlc, "raise_member", lambda m, ws, req, *a: m.create(req)):
            old = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, session(1),
                             seat="worker Ada", runtime="claude", workspace=self.ws)
        got = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, session(1),
                         seat="worker Ada", runtime="claude", workspace=self.ws)
        self.assertEqual((got.id, wlc.is_member(got), self.cards()), (old.id, False, []))
        RA.ask_again(self.manager(), old.id, "It asks again.")      # a tap that did not end the limit
        got = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, session(1),
                         seat="worker Ada", runtime="claude", workspace=self.ws)
        self.assertEqual((got.id, wlc.is_member(got), self.cards()), (old.id, False, []), "a posted card never hides")

    def test_the_cores_own_limit_card_is_unchanged(self):
        got = M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, "sutando-core",
                         runtime="claude", workspace=self.ws)
        self.assertTrue(tui_gate.limit_card(got))
        self.assertFalse(wlc.is_member(got))
        self.assertEqual(self.cards(), [])


class OneTapForAll(Base):
    """The real reply handler, each worker's own executor, and the projector on one store."""

    def setUp(self):
        super().setUp()
        self.runs, self.rc = [], {}
        self.switch = "switch_model:" + limit_auto_switch.pick(self.ws, "claude", None, "Fable")["key"]

    def tap(self, aid=None, n=0, **more):
        [card] = self.cards()
        self.handler = HitlReplyHandler(self.manager(), "@o:x", workspace=self.ws, log=lambda m: None)
        self.handler.offer({"type": "message.created", "event_id": f"$tap{n}", "actor_id": "@o:x", "room_id": "!room",
                            "content": {REPLY_FIELD: {"hitl_id": card.id, "expected_revision": card.revision,
                                                      "action_id": aid or self.switch, "guard": card.guard, **more}}})
        return self.handler.last_outcome

    def monitor(self, n):
        """Worker `n`'s monitor tick: the shared step, then its own taps, as recovery_step does."""
        m = self.manager()
        wlc.step(m, self.ws)

        def runner(argv, **kw):
            self.runs.append(argv[argv.index("--session") + 1])
            return M.subprocess.CompletedProcess(argv, self.rc.get(n, 0), "", "")
        out = RA.run_pending(m, RA.Target(self.ws, "/s", session(n), seat=session(n), send_key=lambda k: True), runner=runner)
        self.post()
        return out

    def four(self):
        for n, name in enumerate(("Ada", "Ben", "Cleo", "Dan"), 1):
            self.hits(n, name)

    def test_the_recommended_switch_is_the_first_button_and_waiting_is_offered(self):
        self.four()
        labels = [a.label for a in self.cards()[0].actions]
        self.assertRegex(labels[0], r"^Switch all 4 to \S+")
        self.assertRegex(labels[1], r"^Wait until ")
        self.assertNotIn("Open terminal", " ".join(labels), "no one terminal is all four")
        self.assertTrue(all(a in {x["id"] for x in self.sent[-1]["extra_content"][WIRE_FIELD]["actions"]}
                            for a in (self.switch, "wait")))

    def test_the_recommended_model_is_first_wherever_the_list_has_it(self):
        last = runtime_models.offer(self.ws, "claude", None, "fable")[-1]
        with patch.object(limit_auto_switch, "pick", lambda *a, **k: last):
            self.four()
        [card] = self.cards()
        self.assertEqual(card.actions[0].id, f"switch_model:{last['key']}")
        self.assertIn(f"switching to {last['label']},", card.message)

    def test_one_worker_keeps_the_buttons_of_its_own_card(self):
        got = self.hits(1, "Ada")
        self.assertEqual({a.id for a in self.cards()[0].actions} - {"wait"}, {a.id for a in got.actions})

    def test_one_worker_reads_how_to_go_on_sooner_as_its_own_card_says_it(self):
        got = self.hits(1, "Ada")
        [card] = self.cards()
        said = card.message.split("\n\n")[-1]
        self.assertIn("To keep working now, tap a model below", said)
        self.assertIn(said, got.message, "the same words as on the worker's own card")
        self.hits(2, "Ben")
        self.assertNotIn("To keep working now", self.cards()[0].message)

    def test_one_worker_without_buttons_reads_about_credits_and_another_account(self):
        got = self.hits(1, "Ada")
        with self.manager().store.locked():
            got.actions = []
            self.manager().store.save(got)
        wlc.sync(self.manager())
        said = self.cards()[0].message
        self.assertIn("extra credits, /login to switch to another account", said)

    def test_a_limit_on_every_model_offers_waiting_first(self):
        self.hits(1, "Ada", WEEKLY)
        self.assertEqual(self.cards()[0].actions[0].id, "wait")

    def test_one_press_switches_all_each_by_its_own_monitor_once(self):
        self.four()
        [card] = self.cards()
        self.assertEqual(self.tap(), "applied")
        for _ in range(2):
            for n in range(1, 5):
                self.monitor(n)
        self.assertEqual(sorted(self.runs), [session(n) for n in range(1, 5)])
        self.assertEqual(list(recovery.actions_dir(self.ws).glob("*.json")), [], "every hand-off was taken")
        self.assertEqual(self.cards()[0].status, "in_progress", "their screens have not shown it yet")
        for n in range(1, 5):
            self.works(n)
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.manager().get(card.id).status, STATUS_RESOLVED)
        [_, cleared] = [p["body"] for p in self.new_messages()]
        self.assertTrue(cleared.startswith("✓ Cleared — 4 workers"), "one notice for all of them")

    def test_one_that_fails_stays_with_its_reason_and_can_be_tried_again(self):
        self.four()
        [card] = self.cards()
        self.rc[2] = 7
        self.tap()
        for n in range(1, 5):
            self.monitor(n)
        for n in (1, 3, 4):
            self.works(n)
        self.monitor(2)
        [left] = self.cards()
        self.assertEqual((left.id, left.status, left.title), (card.id, "pending", "Ben is at the Fable limit"))
        self.assertIn("3 switched.\n\nBen is still blocked: ", left.message)
        why = recovery.read_receipt(self.ws, next(r.id for r in self.manager().active() if wlc.is_member(r)))["reason"]
        self.assertTrue(why and why in left.message, left.message)
        self.rc.clear()
        self.assertEqual(self.tap(n=1), "applied")
        self.monitor(2)
        self.works(2)
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.runs.count(session(2)), 2)

    def test_a_worker_that_joins_during_a_switch_is_not_switched_by_it(self):
        self.hits(1, "Ada")
        self.tap()
        self.monitor(1)
        self.hits(2, "Ben")
        self.monitor(2)
        self.works(1)
        self.monitor(2)
        self.assertEqual(self.runs, [session(1)])
        self.assertEqual(self.cards()[0].title, "Ben is at the Fable limit")

    def test_waiting_is_taken_once_and_switching_stays_open(self):
        self.four()
        self.assertEqual(self.tap("wait"), "applied")
        self.monitor(1)
        [card] = self.cards()
        self.assertTrue(card.message.startswith(wlc.OK_WAITING))
        self.assertEqual((card.actions[0].id, "wait" in [a.id for a in card.actions]), (self.switch, False))
        self.assertEqual(self.runs, [])

    def test_a_tap_whose_hand_off_never_came_asks_again(self):
        self.four()
        self.tap()
        [card] = self.cards()
        (recovery.actions_dir(self.ws) / f"{card.id}.json").unlink()
        wlc.step(self.manager(), self.ws)
        self.assertEqual(self.cards()[0].status, "in_progress", "the file is written just after the tap is taken")
        wlc.step(self.manager(), self.ws, now=card.updated_at + RA.ORPHAN_CLICK_S + 1)
        self.assertIn(wlc.NOT_TAKEN, self.cards()[0].message)
        self.assertEqual(self.runs, [])

    def test_a_worker_whose_monitor_is_gone_does_not_keep_the_buttons_away(self):
        self.four()
        self.tap()
        self.monitor(1)
        [card] = self.cards()
        wlc.step(self.manager(), self.ws, now=card.updated_at + wlc.HANDED_S + 1)
        self.assertEqual(self.cards()[0].status, "pending")
        self.tap(n=1)       # every worker is still on the first tap, so nobody takes this one
        for _ in range(2):
            wlc.step(self.manager(), self.ws)
        self.assertEqual(self.cards()[0].status, "pending")
        self.assertIn(wlc.NOT_TAKEN, self.cards()[0].message)

    def test_a_new_read_of_the_model_list_renews_the_buttons(self):
        self.four()
        self.menu(PICKER)
        for n, name in enumerate(("Ada", "Ben", "Cleo", "Dan"), 1):
            self.hits(n, name)
        fresh = "switch_model:" + limit_auto_switch.pick(self.ws, "claude", None, "Fable")["key"]
        self.assertNotEqual(fresh, self.switch)
        self.assertEqual(self.cards()[0].actions[0].id, fresh)
        self.tap(fresh)
        self.monitor(1)
        self.assertEqual(self.runs, [session(1)])

    def test_words_typed_with_a_tap_reach_the_agent(self):
        self.four()
        self.tap(answer="but leave Ben on Fable")
        self.assertIn("but leave Ben on Fable", self.handler.last_words or "")


if __name__ == "__main__":
    unittest.main()
