#!/usr/bin/env python3
"""Workers signed out of the same account reach the owner as ONE card (src/worker_sign_in_card.py):
what to do first, every worker named once, edited in place, closed with the last one signed in again."""
import importlib.util as u
import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "worker-pool" / "scripts")]


def load(name, path):
    spec = u.spec_from_file_location(name, REPO / path)
    mod = u.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = load("ciw_worker_sign_in", "src/core-input-watch.py")
import worker_limit_card as wlc
import worker_sign_in_card as wsc
from hitl.manager import HitlManager, HitlStore
from hitl.projector import project
from hitl.schema import STATUS_RESOLVED, ActionReply

FOOTER = "────────\n❯ \n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
REFUSED = "❯ /startup\n  ⎿  Login expired · Please run /login\n✻ Worked for 0s\n"
WORKED = "❯ /startup\n● Done: the summary is in the room.\n✻ Worked for 2m 14s · done 12:55 PM\n"
FABLE = "You've reached your Fable limit · resets 3am"


def session(n):
    return f"sutando-worker-{n:032x}"


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = pathlib.Path(td.name)
        self.sent, self.accounts = [], {}
        p = patch.object(M.core_limit_hold, "limit_account", lambda ws, seat=None: self.accounts.get(seat, "one"))
        p.start()
        self.addCleanup(p.stop)

    def manager(self):
        return HitlManager(HitlStore(self.ws / "state" / "hitl" / "requirements"))  # fresh, as another monitor's

    def out(self, n, name, runtime="claude"):
        state, detail, prompt, kind = M.compose_state(REFUSED + FOOTER, "idle", True)
        self.assertEqual(state, "logged-out")
        got = M.escalate(self.manager(), state, detail, kind, prompt, session(n), seat=f"worker {name}",
                         runtime=runtime, workspace=self.ws)
        self.post()
        return got

    def pane(self, n, text):
        M.resolve_escalations(self.manager(), session(n), pane=text, runtime="claude", workspace=self.ws)
        self.post()

    def works(self, n):
        self.pane(n, REFUSED + WORKED + FOOTER)

    def post(self, now=None):
        project(self.manager(), lambda p: (self.sent.append(p), {"ok": True, "event_id": f"$e{len(self.sent)}"})[1],
                "!room", **({"clock": lambda: now} if now else {}))

    def cards(self):
        return [r for r in self.manager().active() if r.subject.get("source") == wsc.SOURCE]

    def rung(self):
        return [p for p in self.sent if p.get("op") == "message"]


class OneCardPerAccount(Base):
    def test_four_workers_are_one_card_and_one_alert_that_says_what_to_do_first(self):
        for n, name in enumerate(("Ada", "Ben", "Cleo", "Dan"), 1):
            self.assertTrue(wsc.is_member(self.out(n, name)))
        [card] = self.cards()
        self.assertEqual(card.title, "4 workers are signed out")
        self.assertEqual(card.message.split("\n\n"), [
            "I recommend signing in again, so work can go on.",
            "Ada, Ben, Cleo and Dan can't continue until then.",
            "Open Ada's terminal, type /login and follow the steps.",
            "Anyone still signed out after that stays on this card."])
        self.assertEqual(len(self.rung()), 1)

    def test_one_worker_is_named_and_its_terminal_is_the_only_button(self):
        self.out(1, "Ada")
        [card] = self.cards()
        self.assertEqual((card.title, len(card.message.split("\n\n"))), ("Ada is signed out", 3))
        self.assertEqual([(a.kind, a.label) for a in card.actions], [("open_terminal", "Open Ada's terminal")])
        self.assertEqual(card.device, {"id": session(1), "name": "Ada"})

    def test_it_closes_only_with_the_last_worker_signed_in_and_moves_on_to_the_next_terminal(self):
        for n, name in enumerate(("Ada", "Ben"), 1):
            self.out(n, name)
        [card] = self.cards()
        self.assertIn(wsc.THE_REST, card.message)
        self.works(1)
        [left] = self.cards()
        self.assertEqual((left.id, left.title, left.device["id"]), (card.id, "Ben is signed out", session(2)))
        self.assertNotIn("Ada", left.message + left.actions[0].label)
        self.works(2)
        self.assertEqual(self.manager().active(), [])
        self.assertEqual(self.manager().get(card.id).status, STATUS_RESOLVED)
        self.assertEqual([p["body"] for p in self.rung()[1:]], ["✓ Signed in (Ben) — Sutando has continued its work."])
        self.out(1, "Ada")
        self.assertNotEqual(self.cards()[0].id, card.id, "a sign-out after that is a new card")

    def test_a_screen_without_proof_of_a_sign_in_keeps_the_worker_on_it(self):
        self.out(1, "Ada")
        for text in ("", FOOTER, REFUSED + "❯ try again\n" + FOOTER):
            self.pane(1, text)
            self.assertEqual(len(self.cards()), 1, text)

    def test_another_account_or_runtime_is_another_card(self):
        self.accounts[session(2)] = "two"
        self.out(1, "Ada")
        self.out(2, "Ben")
        self.out(3, "Cleo", runtime="codex")
        self.assertEqual(sorted(c.title for c in self.cards()),
                         ["Ada is signed out", "Ben is signed out", "Cleo is signed out"])
        codex = next(c for c in self.cards() if c.runtime == "codex")
        self.assertIn("Open Cleo's terminal, run codex login and follow the steps.", codex.message)

    def test_workers_whose_account_cannot_be_read_are_not_put_together(self):
        self.accounts.update({session(1): None, session(2): None})
        self.out(1, "Ada")
        self.out(2, "Ben")
        self.assertEqual(len(self.cards()), 2)
        self.accounts.clear()
        self.out(1, "Ada")
        self.out(2, "Ben")
        self.assertEqual([c.title for c in self.cards()], ["2 workers are signed out"], "read later: one card")

    def test_a_folder_signed_in_elsewhere_meanwhile_does_not_move_the_worker(self):
        self.out(1, "Ada")
        [card] = self.cards()
        self.accounts[session(1)] = "two"
        self.out(1, "Ada")
        M.escalate(self.manager(), "blocked-human", "d", "login", "Select login method:\n❯ 1. Claude account\n  2. Console",
                   session(1), seat="worker Ada", runtime="claude", workspace=self.ws)
        self.assertEqual([(c.id, c.revision) for c in self.cards()], [(card.id, card.revision)], "nor does its login menu")

    def test_a_limit_and_a_sign_out_are_two_cards_and_neither_touches_the_other(self):
        self.out(1, "Ada")
        M.escalate(self.manager(), "blocked-human", "d", "turn-rejected", FABLE, session(2), seat="worker Ben",
                   runtime="claude", workspace=self.ws)
        for _ in range(2):
            wlc.sync(self.manager())
            wsc.sync(self.manager())
        self.assertEqual(sorted(r.title for r in self.manager().active() if r.subject.get("source") in (wsc.SOURCE, wlc.SOURCE)),
                         ["Ada is signed out", "Ben is at the Fable limit"])

    def test_the_core_keeps_its_own_card(self):
        state, detail, prompt, kind = M.compose_state(REFUSED + FOOTER, "idle", True)
        got = M.escalate(self.manager(), state, detail, kind, prompt, "sutando-core", runtime="claude", workspace=self.ws)
        self.assertEqual((got.kind, wsc.is_member(got), self.cards()), ("auth", False, []))

    def test_only_the_shared_card_is_ever_reminded_of(self):
        self.out(1, "Ada")
        self.out(2, "Ben")
        self.sent.clear()
        self.post(now=time.time() + 86400)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("2 workers are signed out", str(self.sent))

    def test_a_tap_that_reached_the_store_leaves_the_card_waiting(self):
        self.out(1, "Ada")
        [card] = self.cards()
        self.manager().apply_action(ActionReply(hitl_id=card.id, expected_revision=card.revision, action_id="open_terminal",
                                                guard=card.guard, room=card.room, event_id="$t"))
        self.out(2, "Ben")
        self.assertEqual([(c.status, c.title) for c in self.cards()], [("pending", "2 workers are signed out")])

    def test_when_the_shared_card_fails_the_worker_has_its_own(self):
        with patch.object(wsc, "sync", side_effect=OSError("disk")):
            got = self.out(1, "Ada")
        self.assertFalse(wsc.is_member(got))
        self.assertEqual(len(self.rung()), 1)

    def test_a_card_posted_before_this_stays_the_workers_own_until_it_closes(self):
        with patch.object(wsc, "raise_member", lambda manager, ws, req, name: manager.create(req)):
            old = self.out(1, "Ada")
        with patch.object(wlc, "_on_its_own", side_effect=AssertionError("a plain case, not a failure")):
            self.assertEqual(self.out(1, "Ada").id, old.id)
        self.assertEqual(self.cards(), [])
        self.works(1)
        self.assertEqual(self.manager().active(), [])


class WithTheSweep(Base):
    def setUp(self):
        super().setUp()
        self.wc = load("pwc_worker_sign_in", "skills/worker-pool/scripts/pool_wedge_cards.py")

    def sweep(self, n, routed=False, text=REFUSED + FOOTER):
        wid = f"{n:032x}"
        with patch.object(self.wc.sup, "_open_tmux", return_value=("/sock", session(n))), \
                patch.object(self.wc, "worker_runtime", return_value="claude"), \
                patch.object(self.wc, "capture", return_value=text), \
                patch.object(self.wc, "seat_label", return_value=f"worker Ada ({wid})"):
            self.assertEqual(self.wc.raise_card(self.ws, wid, self.wc.ps.CARD_LOGIN, manager=self.manager(),
                                                routed=lambda *a: routed)["outcome"], "carded")

    def test_the_sweeps_and_the_monitors_records_name_the_worker_once(self):
        self.out(1, "Ada")
        self.sweep(1)
        self.assertEqual([c.title for c in self.cards()], ["Ada is signed out"])
        self.wc.resolve_cleared(self.ws, {f"{1:032x}"}, manager=self.manager())
        self.assertEqual(len(self.cards()), 1, "the monitor has no proof of a sign-in yet")
        self.works(1)
        self.assertEqual(self.manager().active(), [])

    def test_a_card_with_the_proxys_own_button_stays_the_workers(self):
        self.sweep(1, routed=True, text="  API Error: 500 internal server error\n" + REFUSED + FOOTER)
        [own] = self.manager().active()
        self.assertEqual((wsc.is_member(own), own.actions[0].id), (False, self.wc.PROXY_ACTION))

    def test_a_worker_that_is_gone_and_owes_nothing_leaves_the_card(self):
        self.out(1, "Ada")
        self.out(2, "Ben")
        with patch.object(self.wc, "nothing_left", lambda ws, req, runner=None: self.wc.card_worker(req) == f"{1:032x}"):
            self.wc.resolve_cleared(self.ws, set(), manager=self.manager())
        self.assertEqual([c.title for c in self.cards()], ["Ben is signed out"])
        with patch.object(self.wc, "nothing_left", lambda ws, req, runner=None: self.wc.card_worker(req) == f"{2:032x}"):
            self.wc.resolve_cleared(self.ws, set(), manager=self.manager())
        self.post()
        self.post()
        self.assertEqual(self.manager().active(), [])
        self.assertNotIn("Signed in (", str(self.sent), "it is gone, not signed in")


if __name__ == "__main__":
    unittest.main()
