#!/usr/bin/env python3
"""A usage-limit card is one message per seat per limit episode.

A tap that does not end the episode (Refresh options, a refused or failed action, a menu
choice whose menu changed) puts the same card back to pending as a new revision, and the next
monitor tick rewrites it from the screen: the projector sends an edit of the one message, never
a second message. A tap on an earlier revision is refused. The episode ending still closes the
card and sends its one "Cleared" notice. No card offers a button that can only refuse.

Each test drives the real reply handler, executor, monitor steps and projector against a
temporary workspace; the sender records what would be posted.
"""
import importlib.util as u
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
spec = u.spec_from_file_location("core_recovery_actions_suite", REPO / "tests" / "core-recovery-actions.test.py")
S = u.module_from_spec(spec)
sys.modules[spec.name] = S
spec.loader.exec_module(S)

M, RA = S.M, S.RA
from hitl import recovery, renotify, tui_gate
from hitl.projector import NOTICE_FIELD, WIRE_FIELD, project_pass
from hitl.schema import STATUS_RESOLVED, HumanRequirement, StaleRequirementError
import core_limit_hold

OTHER_SESSION, OTHER_SEAT = "sutando-worker-0c1d2e3f", "worker Two (0c1d2e3f)"
IDLE = "❯ \n"
STEP_UP_WHY = ("This changes billing or the signed-in account, so it needs a confirmed sign-in step "
               "that is not available from here yet; nothing was changed.")


class OneMessage(S.Base):
    def setUp(self):
        super().setUp()
        self.sent = []

    def sender(self, payload):
        self.sent.append(payload)
        return {"ok": True, "event_id": f"$m{len(self.sent)}"}

    def project(self):
        project_pass(self.mgr, self.sender, S.DM)

    def cards(self, hitl_id=None):
        """(op, target event) of each card send, in order; `hitl_id` narrows to one card."""
        return [(p["op"], p.get("event_id")) for p in self.sent
                if WIRE_FIELD in p["extra_content"]
                and hitl_id in (None, p["extra_content"][WIRE_FIELD]["id"])]

    def wire(self, i=-1):
        return [p["extra_content"][WIRE_FIELD] for p in self.sent if WIRE_FIELD in p["extra_content"]][i]

    def seat_target(self, session=S.SEAT_SESSION, seat=S.SEAT, **kw):
        return RA.Target(self.ws, S.SOCK, session, seat=seat, send_key=lambda k: self.keys.append(k) or True, **kw)

    def tick(self, session=S.SEAT_SESSION, seat=S.SEAT, kind="selection", prompt=S.LIMIT_MENU, target=None,
             runner=None, now=None):
        """One monitor tick at a limit screen, in the monitor's order: run the taps, drive a menu
        choice, raise (or find) the episode's card."""
        done = RA.run_pending(self.mgr, target or self.seat_target(session, seat), runner=runner or S.Run(),
                              now=now, follow_ups=[])
        M.drive_escalations(self.mgr, session, prompt, "blocked-human", lambda k: self.keys.append(k) or True)
        card = M.escalate(self.mgr, "blocked-human", f"awaiting user: {kind}", kind, prompt, session,
                          seat=seat, runtime="claude", workspace=self.ws)
        return card, done

    def tap(self, card, aid, payload=None):
        cur = self.mgr.get(card.id)
        self.handler.offer({"type": "message.created", "event_id": "$tap", "actor_id": S.OWNER, "room_id": S.DM,
                            "content": {S.REPLY_FIELD: payload or self.payload(cur, aid)}})
        return self.handler.last_outcome

    def add_button(self, card, aid):
        """A card posted before `aid` was withheld still carries its button."""
        with self.mgr.store.locked():
            cur = self.mgr.get(card.id)
            cur.actions = [tui_gate.recovery_action(aid)] + cur.actions
            cur.revision += 1
            self.mgr.store.save(cur)

    def test_refresh_tapped_n_times_is_one_message_and_n_edits(self):
        card, _ = self.tick()
        self.project()
        self.assertEqual(self.cards(), [("message", None)])
        revisions = [self.mgr.get(card.id).revision]
        for n in range(1, 5):
            self.assertEqual(self.tap(card, "refresh_options"), "applied")
            again, [receipt] = self.tick()
            self.project()
            self.assertEqual((receipt["outcome"], again.id, again.status), ("done", card.id, "pending"))
            self.assertEqual(self.cards(), [("message", None)] + [("edit", "$m1")] * n)
            revisions.append(again.revision)
        self.assertEqual(revisions, sorted(set(revisions)), "each tap is answered on a newer revision")
        self.assertEqual([r.id for r in self.mgr.store.all()], [card.id], "no second card was minted")
        wire = self.wire()
        self.assertEqual((wire["id"], wire["status"]), (card.id, "pending"))
        self.assertIn("refresh_options", [a["id"] for a in wire["actions"]], "the edit carries live controls")
        said = "Reading the current options again; this card shows what the screen offers now."
        self.assertEqual(wire["message"].count(said), 1, "the tap's line is shown once, not once per tap")
        self.assertNotIn("new card", wire["message"])
        self.assertNotIn("receipt", wire.get("subject", {}), "an open card shows no closing outcome")
        self.assertEqual(len(self.audit()), 4, "every tap keeps its audit line")

    def test_a_refresh_gives_the_same_message_the_options_the_screen_shows_now(self):
        card, _ = self.tick()
        self.project()
        self.assertIn("opt1", [a.id for a in card.actions])
        self.tap(card, "refresh_options")
        again, _ = self.tick(kind="usage-limit", prompt=S.LIMIT)  # the menu left; the limit banner stands
        self.project()
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1")])
        self.assertEqual([a["id"] for a in self.wire()["actions"]], ["refresh_options", "open_terminal"])
        self.assertEqual(again.subject["options"], [], "the card's own record of the screen moved with it")
        self.assertNotIn(RA.REREAD, again.subject)

    def test_a_refused_action_edits_the_same_message_with_the_reason(self):
        card, _ = self.tick()
        self.add_button(card, "add_account")
        self.project()
        self.assertEqual(self.tap(card, "add_account"), "applied")
        again, [receipt] = self.tick()
        self.project()
        self.assertEqual((receipt["outcome"], receipt["reason"]), ("refused", STEP_UP_WHY))
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1")])
        wire = self.wire()
        self.assertEqual((wire["id"], wire["status"]), (card.id, "pending"))
        self.assertTrue(wire["message"].endswith(STEP_UP_WHY), "the reason is on the card")
        self.assertNotIn("add_account", [a["id"] for a in wire["actions"]], "the refusing button is gone")
        self.assertEqual(recovery.read_receipt(self.ws, card.id)["outcome"], "refused", "the receipt stays")
        # The same card takes the next tap, and that tap gets its own answer.
        self.assertEqual(self.tap(again, "refresh_options"), "applied")
        _, [second] = self.tick()
        self.project()
        self.assertEqual(second["outcome"], "done")
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1"), ("edit", "$m1")])
        self.assertNotIn(STEP_UP_WHY, self.wire()["message"], "an older tap's reason does not pile up")

    def test_a_failed_action_edits_the_same_message_with_the_reason(self):
        now = time.time()
        core_limit_hold._write_hold(self.ws, {"status": "held", "kind": "usage-limit", "until": now + 3600,
                                              "started_at": now - 60, "set_at": now - 60,
                                              "source": core_limit_hold.PANE_SOURCE}, S.SEAT_SESSION)
        dead = RA.Target(self.ws, S.SOCK, S.SEAT_SESSION, seat=S.SEAT, retry_cmd=["pool", "retry", "w1"])
        screen = dict(kind="turn-rejected", prompt=S.FABLE_REFUSED)
        card, _ = self.tick(**screen)
        self.project()
        self.assertEqual(self.tap(card, "retry_now"), "applied")
        again, [receipt] = self.tick(target=dead, runner=S.Run(rc=1), now=now, **screen)
        self.project()
        self.assertEqual(receipt["outcome"], "failed")
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1")])
        wire = self.wire()
        self.assertEqual((wire["id"], wire["status"]), (card.id, "pending"))
        self.assertTrue(wire["message"].endswith("The worker did not restart, so it is still paused. "
                                                 "If it is still blocked, this card shows what you can do now."))
        self.assertIn("retry_now", [a["id"] for a in wire["actions"]])

    def test_a_tap_on_an_earlier_revision_is_refused(self):
        card, _ = self.tick()
        self.project()
        first = self.payload(self.mgr.get(card.id), "refresh_options")
        self.assertEqual(self.tap(card, "refresh_options"), "applied")
        tapped = self.payload(self.mgr.get(card.id), "refresh_options")
        again, _ = self.tick()
        self.project()
        for old in (first, tapped):
            self.assertEqual(self.tap(card, "refresh_options", payload=old), "rejected")
        d = recovery.actions_dir(self.ws)
        self.assertEqual(list(d.glob("*.json")), [], "an old revision's tap is never handed to the executor")
        _, done = self.tick()
        self.assertEqual(done, [], "and nothing runs for it")
        kept = self.mgr.get(card.id)
        self.assertEqual((kept.status, kept.chosen_action), ("pending", None))
        self.assertEqual(self.tap(kept, "refresh_options"), "applied", "the current revision still takes a tap")

    def test_a_replayed_hand_off_of_an_answered_tap_never_runs_again(self):
        screen = dict(kind="turn-rejected", prompt=S.FABLE_REFUSED)
        card, _ = self.tick(**screen)
        self.project()
        self.tap(card, "retry_now")
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        body = path.read_text()
        owed = []
        RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual(owed, [RA.CONTINUE], "the tap itself ran")
        later = time.time() + RA.VERIFY_S + 1
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.SEAT_SESSION, blocked=True, now=later), [card.id])
        self.assertEqual(self.mgr.get(card.id).status, "pending", "still blocked: the card asks again")
        path.write_text(body)
        owed = []
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("stale", []), "the old tap is answered and never run")
        kept, _ = self.tick(**screen)
        self.assertEqual((kept.id, kept.status), (card.id, "pending"))
        # The stale answer is not the next tap's receipt: that tap runs.
        self.assertEqual(self.tap(kept, "retry_now"), "applied")
        owed = []
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("done", [RA.CONTINUE]))

    def test_the_episode_ending_still_closes_the_card_and_tells_it_once(self):
        card, _ = self.tick()
        self.project()
        self.tap(card, "refresh_options")
        self.tick()
        self.project()
        self.assertEqual(M.resolve_escalations(self.mgr, S.SEAT_SESSION, IDLE, "claude", workspace=self.ws), [card.id])
        self.project()
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1"), ("edit", "$m1")])
        self.assertEqual(self.wire()["status"], STATUS_RESOLVED)
        notices = [p for p in self.sent if NOTICE_FIELD in p["extra_content"]]
        self.assertEqual([p["extra_content"][NOTICE_FIELD]["notice"] for p in notices], [renotify.RECOVERY])
        self.assertIn("✓ Cleared", notices[0]["body"])
        self.assertIn("✓ Resolved", self.sent[-2]["body"])
        fresh, _ = self.tick()
        self.assertNotEqual(fresh.id, card.id, "the next limit episode is a new card")

    def test_a_limit_that_still_stands_keeps_the_card_open(self):
        card, _ = self.tick()
        self.tap(card, "refresh_options")
        self.tick()
        self.assertEqual(M.resolve_escalations(self.mgr, S.SEAT_SESSION, S.LIMIT, "claude", workspace=self.ws), [])
        self.assertEqual(self.mgr.get(card.id).status, "pending")

    def test_two_seats_at_a_limit_are_two_messages_one_each(self):
        seats = ((S.SEAT_SESSION, S.SEAT), (OTHER_SESSION, OTHER_SEAT))
        cards = [self.tick(session, seat)[0] for session, seat in seats]
        self.project()
        events = {self.sent[i]["extra_content"][WIRE_FIELD]["id"]: f"$m{i + 1}" for i in range(2)}
        for _ in range(3):
            for (session, seat), card in zip(seats, cards):
                self.assertEqual(self.tap(card, "refresh_options"), "applied")
            for (session, seat), card in zip(seats, cards):
                self.assertEqual(self.tick(session, seat)[0].id, card.id)
            self.project()
        for card in cards:
            self.assertEqual(self.cards(card.id), [("message", None)] + [("edit", events[card.id])] * 3)
        self.assertEqual(len(self.mgr.store.all()), 2)

    def test_a_menu_choice_whose_menu_changed_edits_the_same_message(self):
        card, _ = self.tick()
        self.project()
        self.assertEqual(self.tap(card, "opt1"), "applied")
        again, _ = self.tick(kind="usage-limit", prompt=S.LIMIT)  # the menu left before the key was typed
        self.project()
        self.assertEqual(self.keys, [], "nothing is typed at a screen the tap was not made on")
        self.assertEqual((again.id, again.status), (card.id, "pending"))
        self.assertEqual(self.cards(), [("message", None), ("edit", "$m1")])
        self.assertTrue(self.wire()["message"].endswith(tui_gate.STALE_NOTE))
        self.assertNotIn("driver_note", again.subject)

    def test_a_card_that_is_not_a_limit_card_is_still_replaced(self):
        req = self.card(kind="unknown", prompt=S.UNKNOWN)
        self.assertFalse(RA.ask_again(self.mgr, req.id, "no"))
        self.click(req, "refresh_options")
        [receipt] = self.run_pending(S.Run())
        closed = self.mgr.get(req.id)
        self.assertEqual((receipt["outcome"], closed.status), ("done", STATUS_RESOLVED))
        self.assertTrue(closed.message.endswith(RA.REFRESHING))
        self.assertFalse(RA.ask_again(self.mgr, req.id), "a closed card is never reopened")
        self.assertFalse(RA.ask_again(self.mgr, "hitl_gone"))


class Reread(S.Base):
    def test_only_a_kept_pending_card_is_rewritten(self):
        card = self.card()
        fresh = HumanRequirement(kind="core-blocked", runtime="claude", message="now", guard=card.guard)
        self.assertIs(RA.reread_card(self.mgr, card, card), card, "the card just created is already current")
        self.assertIs(RA.reread_card(self.mgr, None, fresh), None)
        self.assertIs(RA.reread_card(self.mgr, card, fresh), card, "a card no tap reopened is left alone")
        self.click(card, "refresh_options")
        self.run_pending(S.Run())
        kept = self.mgr.get(card.id)
        self.assertIn(RA.REREAD, kept.subject)
        self.click(kept, "restart_core")  # tapped again before the tick: the tap's card is not rewritten
        tapped = RA.reread_card(self.mgr, kept, fresh)
        self.assertEqual((tapped.status, tapped.message), ("in_progress", self.mgr.get(card.id).message))
        self.assertNotEqual(tapped.message, "now")

    def test_a_kept_card_with_nothing_said_takes_the_screens_text_alone(self):
        card = self.card()
        self.assertTrue(RA.ask_again(self.mgr, card.id))
        fresh = HumanRequirement(kind="core-blocked", runtime="claude", message="now", guard=card.guard)
        self.assertEqual(RA.reread_card(self.mgr, self.mgr.get(card.id), fresh).message, "now")
        self.assertEqual(RA.kept_words(None), "")

    def test_reopen_refuses_a_closed_card(self):
        card = self.card()
        self.mgr.resolve(card.id)
        self.assertIsNone(self.mgr.reopen(card.id))
        self.assertIsNone(self.mgr.reopen("hitl_gone"))
        with self.assertRaises(StaleRequirementError):
            self.mgr.get(card.id).reopen()

    def test_a_tap_naming_no_card_is_answered_by_its_receipt_alone(self):
        self.assertFalse(RA._answered(self.mgr, self.ws, {"hitl_id": "hitl_gone"}))
        recovery.write_receipt(self.ws, recovery.receipt("hitl_gone", "inc", "retry_now", "stale", "x", 1))
        self.assertTrue(RA._answered(self.mgr, self.ws, {"hitl_id": "hitl_gone"}))


class NoDeadButtons(S.Base):
    """Every recovery button a card offers can do its work in the state that raised the card:
    none maps to an action that only ever refuses."""

    RETRY = ["pool", "retry", "w1"]

    def shapes(self):
        """(name, how to raise the card, seat or None, runtime)."""
        hold = {"status": "held", "kind": "usage-limit", "model": "opus", "until": time.time() + 3600,
                "started_at": time.time() - 60, "set_at": time.time() - 60}

        def paused():
            core_limit_hold._write_hold(self.ws, hold)
            return RA.hold_card_step(self.mgr, self.ws, S.CORE, "claude")

        def core_limit(**kw):
            core_limit_hold._write_hold(self.ws, dict(hold, source=core_limit_hold.PANE_SOURCE))
            return self.card(**kw)

        return (
            ("core limit banner", core_limit, None, "claude"),
            ("core limit menu", lambda: core_limit(kind="selection", prompt=S.LIMIT_MENU), None, "claude"),
            ("core refused turn", lambda: self.card(kind="turn-rejected", prompt=S.FABLE_REFUSED), None, "claude"),
            ("core unread prompt", lambda: self.card(kind="unknown", prompt=S.UNKNOWN), None, "claude"),
            ("core on codex", lambda: self.card(runtime="codex"), None, "codex"),
            ("core paused", paused, None, "claude"),
            ("seat limit banner", lambda: self.card(seat=S.SEAT), S.SEAT, "claude"),
            ("seat limit menu", lambda: self.card(kind="selection", prompt=S.LIMIT_MENU, seat=S.SEAT), S.SEAT, "claude"),
            ("seat refused turn", lambda: self.card(kind="turn-rejected", prompt=S.FABLE_REFUSED, seat=S.SEAT),
             S.SEAT, "claude"),
        )

    def offered(self, card):
        return [a.id for a in card.actions if recovery.is_recovery(a.id)]

    def test_no_offered_button_is_one_the_executor_always_refuses(self):
        seen = set()
        with mock.patch.object(RA.shutil, "which", return_value="/usr/bin/codex"):  # the other runtime is offered
            for name, raise_card, seat, runtime in self.shapes():
                for aid in self.offered(raise_card()):
                    with self.subTest(card=name, button=aid):
                        verb = recovery.parse(aid)[0]
                        self.assertFalse(verb in RA.STEP_UP and verb not in RA.STEP_UP_READY)
                        self.assertFalse(seat and (verb in recovery.CORE_ONLY or verb == recovery.SWITCH_MODEL))
                        card = raise_card()  # a fresh card and state for each button
                        self.click(card, aid)
                        target = RA.Target(self.ws, S.SOCK, S.SEAT_SESSION if seat else S.CORE, seat=seat,
                                           send_key=lambda k: True, retry_cmd=self.RETRY if seat else None)
                        [receipt] = RA.run_pending(self.mgr, target, runner=S.Run(), follow_ups=[])
                        self.assertNotEqual(receipt["outcome"], "refused", receipt["reason"])
                        seen.add(verb)
                        for r in self.mgr.active():
                            self.mgr.cancel(r.id)
                        core_limit_hold.clear(self.ws, time.time(), by="test", mirror=False)
        self.assertEqual(seen, {recovery.RETRY_NOW, recovery.SWITCH_MODEL, recovery.SWITCH_RUNTIME,
                                recovery.REFRESH_OPTIONS, recovery.RESTART_CORE},
                         "every kind of button a card offers was tapped")

    def test_a_rewritten_card_offers_no_such_button_either(self):
        card = self.card(seat=S.SEAT)
        with self.mgr.store.locked():
            cur = self.mgr.get(card.id)
            cur.actions = [tui_gate.recovery_action(recovery.ADD_ACCOUNT)] + cur.actions
            self.mgr.store.save(cur)
        self.click(self.mgr.get(card.id), recovery.ADD_ACCOUNT)
        RA.run_pending(self.mgr, RA.Target(self.ws, S.SOCK, S.SEAT_SESSION, seat=S.SEAT), runner=S.Run())
        again = self.card(seat=S.SEAT, fresh=False)
        self.assertEqual((again.id, self.offered(again)), (card.id, [recovery.REFRESH_OPTIONS]))


if __name__ == "__main__":
    unittest.main()
