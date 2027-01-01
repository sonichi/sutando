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
import json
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
import worker_limit_card

OTHER_SESSION, OTHER_SEAT = "sutando-worker-0c1d2e3f", "worker Two (0c1d2e3f)"
IDLE = "❯ \n"
STEP_UP_WHY = ("This changes billing or the signed-in account, so it needs a confirmed sign-in step "
               "that is not available from here yet; nothing was changed.")


class Harness(S.Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        # A worker's own card, as it is shown when the shared one (worker-limit-card.test.py) can't be.
        own = mock.patch.object(worker_limit_card, "raise_member", lambda m, ws, req, *a: m.create(req))
        own.start()
        self.addCleanup(own.stop)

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


class OneMessage(Harness):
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
        self.assertEqual([a["id"] for a in self.wire()["actions"] if not a["id"].startswith("switch_model:")],
                         ["refresh_options", "open_terminal"])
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
        before = self.mgr.get(card.id)
        for with_receipt in (True, False):
            if not with_receipt:
                recovery.receipts_dir(self.ws).joinpath(f"{card.id}.json").unlink()
            path.write_text(body)
            owed = []
            done = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
            self.assertEqual(owed, [], "the old tap is never run again")
            self.assertEqual(len(done), 0 if with_receipt else 1)
            after = self.mgr.get(card.id)
            self.assertEqual((after.status, after.revision, after.message),
                             (before.status, before.revision, before.message), "and it changes nothing on the card")
        self.assertIsNone(recovery.read_receipt(self.ws, card.id), "nor does it write the card's receipt")
        kept, _ = self.tick(**screen)
        self.assertEqual((kept.id, kept.status), (card.id, "pending"))
        # The next tap is its own tap: it runs.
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


class TapIdentity(Harness):
    """A kept card takes the same button more than once, so a hand-off is run and answered as the
    tap it is (the card revision it answered), never as whichever tap the card is on now."""

    SCREEN = dict(kind="turn-rejected", prompt=S.FABLE_REFUSED)

    def lost_then_tapped_again(self, aid, keep_receipt=True):
        """Tap 1's hand-off goes missing and its card asks again; the owner taps the same button.
        Returns (card, tap 1's hand-off, tap 2's hand-off); neither file is in place."""
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.assertEqual(self.tap(card, aid), "applied")
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        first = path.read_text()
        path.unlink()
        later = time.time() + RA.ORPHAN_CLICK_S + 5
        _, [orphaned] = self.tick(now=later, **self.SCREEN)
        self.assertEqual(orphaned["outcome"], "failed")
        self.assertEqual(self.mgr.get(card.id).status, "pending", "the card asks again")
        if not keep_receipt:
            recovery.receipts_dir(self.ws).joinpath(f"{card.id}.json").unlink()
        self.assertEqual(self.tap(card, aid), "applied")
        second = path.read_text()
        path.unlink()
        self.path = path
        return card, first, second

    def land(self, body, owed=None):
        self.path.write_text(body)
        return RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(),
                              follow_ups=owed if owed is not None else [])

    def test_a_late_hand_off_of_the_first_refresh_is_ignored_and_the_second_runs_once(self):
        for keep_receipt in (True, False):
            with self.subTest(first_taps_receipt_on_disk=keep_receipt):
                for r in self.mgr.active():
                    self.mgr.cancel(r.id)
                card, first, second = self.lost_then_tapped_again("refresh_options", keep_receipt)
                running = self.mgr.get(card.id)
                done_before = [a for a in self.audit() if a["outcome"] == "done"]
                late = self.land(first)
                self.assertNotIn("done", [r["outcome"] for r in late], "the first tap ran in place of the second")
                now = self.mgr.get(card.id)
                self.assertEqual((now.status, now.chosen_action, now.accepted_revision, now.revision, now.message),
                                 ("in_progress", "refresh_options", running.accepted_revision, running.revision,
                                  running.message), "the second tap is still the card's tap, untouched")
                [receipt] = self.land(second)
                self.assertEqual(receipt["outcome"], "done", "the second tap was dropped as already answered")
                self.assertEqual(len([a for a in self.audit() if a["outcome"] == "done"]), len(done_before) + 1)
                self.assertEqual(recovery.read_receipt(self.ws, card.id)["outcome"], "done")
                shown, _ = self.tick(**self.SCREEN)
                self.assertEqual((shown.id, shown.status), (card.id, "pending"))
                self.assertTrue(shown.message.endswith(
                    "Reading the current options again; this card shows what the screen offers now."),
                    "the second tap's outcome is the one shown")
                self.assertNotIn("did not reach", shown.message)

    def test_a_late_hand_off_of_the_first_retry_never_runs_and_the_second_runs_once(self):
        for keep_receipt in (True, False):
            with self.subTest(first_taps_receipt_on_disk=keep_receipt):
                for r in self.mgr.active():
                    self.mgr.cancel(r.id)
                card, first, second = self.lost_then_tapped_again("retry_now", keep_receipt)
                owed = []
                self.land(first, owed)
                self.assertEqual(owed, [], "the first tap's retry ran")
                self.land(second, owed)
                self.assertEqual(owed, [RA.CONTINUE], "the second tap's retry runs exactly once")
                self.land(first, owed)
                self.land(second, owed)
                self.assertEqual(owed, [RA.CONTINUE], "and neither hand-off ever runs it again")
                self.assertEqual(recovery.read_receipt(self.ws, card.id)["outcome"], "done")
                self.assertIn("Retrying", self.mgr.get(card.id).message.rsplit("\n\n", 1)[-1])

    def forget_the_accepted_revision(self, card):
        """A reply handler still on the old code, or an old-code save, leaves the card without it."""
        with self.mgr.store.locked():
            cur = self.mgr.get(card.id)
            cur.accepted_revision = None
            self.mgr.store.save(cur)

    def test_with_no_recorded_revision_an_earlier_tap_is_still_refused_and_never_run(self):
        for keep_receipt in (True, False):
            with self.subTest(first_taps_receipt_on_disk=keep_receipt):
                for r in self.mgr.active():
                    self.mgr.cancel(r.id)
                card, first, second = self.lost_then_tapped_again("retry_now", keep_receipt)
                self.forget_the_accepted_revision(card)
                on = self.mgr.get(card.id)
                owed = []
                late = self.land(first, owed)
                self.assertEqual(owed, [], "the earlier tap's retry ran")
                self.assertNotIn("done", [r["outcome"] for r in late])
                now = self.mgr.get(card.id)
                self.assertEqual((now.status, now.revision, now.message), (on.status, on.revision, on.message))
                [receipt] = self.land(second, owed)
                self.assertEqual((receipt["outcome"], owed), ("done", [RA.CONTINUE]))
                self.assertFalse(RA._awaiting(self.ws, self.mgr.get(card.id)), "its receipt is the card's tap's")
                for body in (first, second, first):
                    self.land(body, owed)
                self.assertEqual(owed, [RA.CONTINUE], "never run twice")
                self.assertEqual(recovery.read_receipt(self.ws, card.id)["outcome"], "done")

    def test_a_hand_off_at_another_revision_never_runs_while_the_card_is_on_its_tap(self):
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.tap(card, "retry_now")
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        real = path.read_text()
        accepted = self.mgr.get(card.id)
        for other in (accepted.accepted_revision - 1, accepted.accepted_revision + 1):
            path.write_text(json.dumps({**json.loads(real), "expected_revision": other}))
            owed = []
            [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
            self.assertEqual((receipt["outcome"], owed), ("stale", []))
            self.assertIsNone(recovery.read_receipt(self.ws, card.id), "it never writes the running tap's receipt")
            now = self.mgr.get(card.id)
            self.assertEqual((now.status, now.revision, now.message),
                             (accepted.status, accepted.revision, accepted.message))
        path.write_text(real)
        owed = []
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("done", [RA.CONTINUE]))

    def test_a_hand_off_naming_no_revision_is_not_the_cards_tap(self):
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.tap(card, "retry_now")
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        real = json.loads(path.read_text())
        self.assertIsInstance(real["expected_revision"], int, "the reply handler always names it")
        path.write_text(json.dumps({k: v for k, v in real.items() if k != "expected_revision"}))
        owed = []
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("stale", []))

    def test_an_outcome_for_a_tap_the_card_has_left_is_not_written_on_it(self):
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.tap(card, "retry_now")
        was = self.mgr.get(card.id)
        self.assertTrue(RA.ask_again(self.mgr, card.id))
        self.tap(card, "retry_now")
        on = self.mgr.get(card.id)
        self.assertNotEqual(on.accepted_revision, was.accepted_revision)
        RA._answer_card(self.mgr, was, "an older tap's line", "failed", time.time())
        after = self.mgr.get(card.id)
        self.assertEqual((after.revision, after.message), (on.revision, on.message))

    def test_a_hand_off_nobody_tapped_is_said_once_on_the_open_card_and_the_next_tap_runs(self):
        card, _ = self.tick(**self.SCREEN)
        self.project()
        before = self.mgr.get(card.id)
        recovery.write_action(self.ws, S.ActionReply(hitl_id=card.id, expected_revision=before.revision,
                                                     action_id="retry_now", guard=before.guard), S.OWNER, S.DM)
        owed = []
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        after = self.mgr.get(card.id)
        self.assertEqual((receipt["outcome"], owed, after.status), ("stale", [], "pending"))
        self.assertEqual(after.revision, before.revision + 1, "one new revision, not two")
        self.assertEqual(after.message.count(receipt["reason"]), 1)
        self.assertEqual(self.tap(after, "retry_now"), "applied")
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("done", [RA.CONTINUE]))

    def test_a_wait_choice_tapped_again_is_typed_once(self):
        card, _ = self.tick()
        self.project()
        first = self.payload(self.mgr.get(card.id), "opt1")
        self.assertEqual(self.tap(card, "opt1"), "applied")
        self.tick(kind="usage-limit", prompt=S.LIMIT)  # the menu left: nothing typed, the card asks again
        self.assertEqual(self.keys, [])
        self.assertEqual(self.tap(card, "refresh_options"), "applied")
        again, _ = self.tick()                         # the menu is back, and the card reads it
        self.assertEqual(self.tap(again, "opt1"), "applied")
        self.tick()
        self.assertEqual(self.keys, ["Enter"], "the choice is typed for the second tap")
        self.assertEqual(self.tap(card, "opt1", payload=first), "rejected", "the first tap delivered again")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.keys, ["Enter"], "and never typed twice")


class Stopped(BaseException):
    """The monitor going down mid-step."""


class ReceiptNamesItsTap(Harness):
    """The receipt and the tap it answers are one atomic file, so a monitor that stops right after
    saving it finds, on restart, a completed action: not run again, not turned into a failure."""

    SCREEN = dict(kind="turn-rejected", prompt=S.FABLE_REFUSED)

    def stop_after_the_receipt_is_saved(self, aid, owed):
        """Run the pending tap with the monitor stopping as soon as its receipt file is written."""
        real = recovery.write_receipt

        def write_then_stop(workspace, body):
            real(workspace, body)
            raise Stopped()
        with mock.patch.object(recovery, "write_receipt", write_then_stop), self.assertRaises(Stopped):
            RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)

    def second_tap(self, aid):
        """A kept card whose first tap (Refresh options) was answered, tapped again with `aid`."""
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.tap(card, "refresh_options")
        card, [first] = self.tick(**self.SCREEN)
        self.assertEqual(first["outcome"], "done")
        if aid not in [a.id for a in card.actions]:
            self.add_button(card, aid)
        self.assertEqual(self.tap(card, aid), "applied")
        return self.mgr.get(card.id)

    def test_a_stop_after_the_receipt_is_saved_leaves_a_done_action_done_once(self):
        card = self.second_tap("retry_now")
        owed = []
        self.stop_after_the_receipt_is_saved("retry_now", owed)
        self.assertEqual(owed, [RA.CONTINUE], "the action ran before the stop")
        saved = recovery.read_receipt(self.ws, card.id)
        self.assertEqual((saved["outcome"], saved["action_id"], saved[recovery.TAP_REVISION]),
                         ("done", "retry_now", card.accepted_revision), "one file names the outcome and its tap")
        self.assertEqual(len(list(recovery.actions_dir(self.ws).glob(f"*{RA.CLAIM_SUFFIX}"))), 1)
        for _ in range(3):  # the monitor comes back, tick after tick
            self.assertEqual(RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed), [],
                             "a completed action was reported again")
        self.assertEqual(owed, [RA.CONTINUE], "never run again")
        self.assertEqual(recovery.read_receipt(self.ws, card.id), saved, "its receipt is not replaced")
        self.assertEqual([a["outcome"] for a in self.audit() if a["action_id"] == "retry_now"], [],
                         "the stop came before the audit line; nothing reports a failure after it")
        shown = self.mgr.get(card.id)
        self.assertEqual(shown.message.count(RA.DONE_BEFORE_STOP), 1, "the card says what happened, once")
        self.assertNotIn("interrupted while doing this", shown.message)
        self.assertEqual((shown.status, shown.subject["receipt"]["outcome"]), ("in_progress", "done"))
        self.assertEqual(list(recovery.actions_dir(self.ws).iterdir()), [])

    def test_a_stop_after_a_refusal_is_saved_shows_the_refusal_on_the_same_card(self):
        card = self.second_tap("add_account")
        self.stop_after_the_receipt_is_saved("add_account", [])
        self.assertEqual(RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=[]), [])
        shown = self.mgr.get(card.id)
        self.assertEqual((shown.status, recovery.read_receipt(self.ws, card.id)["outcome"]), ("pending", "refused"))
        self.assertTrue(shown.message.endswith(STEP_UP_WHY))

    def test_a_receipt_in_the_older_format_still_reads(self):
        fixture = json.loads((S.CONTRACTS / "receipt.json").read_text())
        self.assertNotIn(recovery.TAP_REVISION, fixture)
        self.assertNotIn(recovery.TAP_REVISION, recovery.receipt("h", "i", "retry_now", "done", None, 1))
        self.assertNotIn(recovery.TAP_REVISION, recovery.receipt("h", "i", "retry_now", "done", None, 1, None, True))
        card, _ = self.tick(**self.SCREEN)
        self.project()
        self.tap(card, "retry_now")
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        data = json.loads(path.read_text())
        recovery.write_receipt(self.ws, {**fixture, "hitl_id": card.id, "action_id": "retry_now"})
        on = self.mgr.get(card.id)
        self.assertEqual(recovery.read_receipt(self.ws, card.id)["outcome"], "done")
        self.assertTrue(RA._answered(self.mgr, self.ws, data), "as before: the card's receipt answers its tap")
        self.assertFalse(RA._awaiting(self.ws, on))
        owed = []
        self.assertEqual(RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed), [])
        self.assertEqual(owed, [], "an answered tap is not run")
        # Once the card has asked again, a receipt that names no tap cannot be the new tap's.
        self.assertTrue(RA.ask_again(self.mgr, card.id))
        self.tap(card, "retry_now")
        self.assertTrue(RA._awaiting(self.ws, self.mgr.get(card.id)))
        [receipt] = RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), follow_ups=owed)
        self.assertEqual((receipt["outcome"], owed), ("done", [RA.CONTINUE]))

    def test_a_hand_off_naming_no_revision_leaves_the_field_out_and_survives_a_stop(self):
        card = self.second_tap("retry_now")  # the card has asked again once already
        with self.mgr.store.locked():        # a reply handler on older code records no revision
            cur = self.mgr.get(card.id)
            cur.accepted_revision = None
            self.mgr.store.save(cur)
        [path] = list(recovery.actions_dir(self.ws).glob("*.json"))
        path.write_text(json.dumps({k: v for k, v in json.loads(path.read_text()).items()
                                    if k != "expected_revision"}))
        later = time.time() + 5
        real = recovery.write_receipt

        def write_then_stop(workspace, body):
            real(workspace, body)
            raise Stopped()
        owed = []
        with mock.patch.object(recovery, "write_receipt", write_then_stop), self.assertRaises(Stopped):
            RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), now=later, follow_ups=owed)
        saved = recovery.read_receipt(self.ws, card.id)
        self.assertEqual((saved["outcome"], owed), ("done", [RA.CONTINUE]))
        self.assertNotIn(recovery.TAP_REVISION, saved, "no revision named: the field is left out, never 0")
        for _ in range(2):
            self.assertEqual(RA.run_pending(self.mgr, self.seat_target(), runner=S.Run(), now=later + 1,
                                            follow_ups=owed), [], "the saved outcome was reported as a failure")
        self.assertEqual(recovery.read_receipt(self.ws, card.id), saved, "the outcome is not overwritten")
        self.assertEqual(owed, [RA.CONTINUE])
        shown = self.mgr.get(card.id)
        self.assertEqual(shown.message.count(RA.DONE_BEFORE_STOP), 1)
        self.assertNotIn("interrupted while doing this", shown.message)

    def test_a_leftover_claim_is_only_shown_on_the_tap_it_belongs_to(self):
        card = self.second_tap("retry_now")
        target = self.seat_target()
        gone = {"hitl_id": "hitl_gone", "action_id": "retry_now"}
        RA._show_receipt(self.mgr, target, gone, time.time())  # no such card: nothing to show
        data = {"hitl_id": card.id, "action_id": "retry_now", "expected_revision": card.accepted_revision}
        RA._show_receipt(self.mgr, target, data, time.time())  # the first tap's receipt is not this tap's
        self.assertEqual(self.mgr.get(card.id).message, card.message)


class DetachedRestartAfterAStop(S.Base):
    """A restart finishes in a detached child, so its receipt is only "started": it carries what is
    still to be checked (`pending`). A monitor that stops right after saving it keeps checking the
    child on restart and ends the card on the child's real result, never on "done" by default."""

    def started_then_stopped(self):
        card = self.card()
        self.click(card, "restart_core")
        real = recovery.write_receipt

        def write_then_stop(workspace, body):
            real(workspace, body)
            raise Stopped()
        with mock.patch.object(recovery, "write_receipt", write_then_stop), self.assertRaises(Stopped):
            self.run_pending(S.Run())
        saved = recovery.read_receipt(self.ws, card.id)
        self.assertEqual((saved["outcome"], saved["recovery"]["state"]), ("done", "starting"))
        self.assertEqual(saved[recovery.PENDING]["detached"], self.spawned.key(), "the receipt says: started only")
        return card

    def back_up(self, card):
        """The monitor's first tick after the stop: nothing is run or reported again."""
        self.assertEqual(self.run_pending(S.Run()), [])
        self.assertEqual(len(self.spawned.calls), 1, "the restart was started again")
        shown = self.mgr.get(card.id)
        self.assertEqual(shown.message.count(RA.STARTED_BEFORE_STOP), 1)
        self.assertNotIn("receipt", shown.subject, "a restart whose child has not answered is not shown as done")
        self.assertEqual(shown.subject["verify"]["detached"], self.spawned.key(), "the child is still checked")
        self.assertNotIn(RA.DONE_BEFORE_STOP, shown.message)
        return shown

    def test_the_child_fails_and_the_card_ends_on_that_failure_once(self):
        card = self.started_then_stopped()
        self.answer(S.detached_action.FAILED, rc=1)
        self.back_up(card)
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=True), [card.id])
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=True), [], "said once")
        ended = self.mgr.get(card.id)
        self.assertEqual(ended.message.count("The restart did not complete (exit 1)."), 1)
        self.assertEqual(ended.status, "pending", "the same limit card, open for the next tap")
        self.assertNotIn("✓ Done.", S.fallback_body(ended))
        final = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(final["outcome"], "failed")
        self.assertNotIn(recovery.PENDING, final)
        self.assertEqual(len(self.spawned.calls), 1, "never run again")
        self.assertEqual(self.click(ended, "restart_core"), "applied", "and the owner can tap again")

    def test_the_child_succeeds_and_the_card_says_so_once(self):
        card = self.started_then_stopped()
        self.answer(S.detached_action.DONE)
        self.back_up(card)
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=False, state="running"), [card.id])
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=False, state="running"), [])
        ended = self.mgr.get(card.id)
        self.assertEqual(ended.subject["receipt"]["outcome"], "done")
        self.assertEqual(ended.message.count(RA.WORKING_AGAIN) + ended.message.count(RA.RESUMED), 1)
        final = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(final["outcome"], "done")
        self.assertNotIn(recovery.PENDING, final, "the result is known: the receipt is final")
        self.assertEqual(len(self.spawned.calls), 1)

    def test_the_child_never_answers_and_the_card_ends_on_that_once(self):
        card = self.started_then_stopped()
        self.back_up(card)
        late = time.time() + S.detached_action.DEADLINE_S + 5
        self.assertEqual(S.detached_action.status(self.ws, self.spawned.key(), late).state,
                         S.detached_action.EXPIRED)
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=True, now=late), [card.id])
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=True, now=late + 30), [], "said once")
        self.assertEqual(self.run_pending(S.Run(), now=late + 31), [])
        ended = self.mgr.get(card.id)
        self.assertEqual(ended.message.count("I couldn't confirm the core came back within"), 1)
        self.assertEqual(ended.status, "pending", "the same limit card, open for the next tap")
        self.assertNotIn("✓ Done.", S.fallback_body(ended))
        final = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(final["outcome"], "failed")
        self.assertNotIn(recovery.PENDING, final)
        self.assertEqual(len(self.spawned.calls), 1, "never run again")

    def test_while_the_child_runs_the_card_stays_provisional(self):
        card = self.started_then_stopped()
        self.back_up(card)
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.CORE, blocked=True), [])
        self.assertNotIn("receipt", self.mgr.get(card.id).subject)
        self.assertIn(recovery.PENDING, recovery.read_receipt(self.ws, card.id))

    def test_the_pending_receipt_is_the_contracts_optional_case(self):
        fixture = json.loads((S.CONTRACTS / "receipt.pending.json").read_text())
        legacy = json.loads((S.CONTRACTS / "receipt.json").read_text())
        self.assertEqual(sorted(set(fixture) - set(legacy)), [recovery.PENDING, recovery.TAP_REVISION],
                         "only optional fields are added")
        card = self.started_then_stopped()
        saved = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(sorted(saved), sorted(fixture))
        self.assertEqual(sorted(saved[recovery.PENDING]), sorted(fixture[recovery.PENDING]))
        self.assertEqual((saved["action_id"], saved["outcome"], saved["recovery"]),
                         (fixture["action_id"], fixture["outcome"], fixture["recovery"]))
        self.assertNotIn(recovery.PENDING, recovery.receipt("h", "i", "restart_core", "failed", "x", 1, None, 3,
                                                            {"detached": "k"}), "only a done receipt is pending")

    def test_a_worker_woken_by_escape_keeps_its_owed_restart_through_a_stop(self):
        now = time.time()
        S.core_limit_hold._write_hold(self.ws, {"status": "held", "kind": "usage-limit", "until": now + 3600,
                                                "started_at": now - 60, "set_at": now - 60,
                                                "source": S.core_limit_hold.PANE_SOURCE}, S.SEAT_SESSION)
        card = self.card(kind="turn-rejected", prompt=S.FABLE_REFUSED, seat=S.SEAT)
        self.click(card, "retry_now")
        target = RA.Target(self.ws, S.SOCK, S.SEAT_SESSION, seat=S.SEAT, retry_cmd=["pool", "retry", "w1"],
                           send_key=lambda k: True)
        real = recovery.write_receipt

        def write_then_stop(workspace, body):
            real(workspace, body)
            raise Stopped()
        with mock.patch.object(recovery, "write_receipt", write_then_stop), self.assertRaises(Stopped):
            RA.run_pending(self.mgr, target, runner=S.Run(), now=now, follow_ups=[])
        self.assertIn("fallback", recovery.read_receipt(self.ws, card.id)[recovery.PENDING])
        self.assertEqual(RA.run_pending(self.mgr, target, runner=S.Run(), now=now + 1, follow_ups=[]), [])
        run = S.Run()
        self.assertEqual(RA.verify_step(self.mgr, self.ws, S.SEAT_SESSION, blocked=True, now=now + RA.VERIFY_S + 2,
                                        target=target, runner=run), [card.id])
        self.assertEqual(run.calls[0][0], ["pool", "retry", "w1"], "still blocked: the owed restart ran, once")
        pending = recovery.read_receipt(self.ws, card.id)[recovery.PENDING]
        self.assertEqual(sorted(pending), ["detached", "reinstate"])
        S.detached_action.report(self.ws, pending["detached"], S.detached_action.DONE)
        RA.verify_step(self.mgr, self.ws, S.SEAT_SESSION, blocked=False, now=now + RA.VERIFY_S + 3,
                       target=target, runner=run)
        self.assertIn(RA.WORKING_AGAIN, self.mgr.get(card.id).message)
        self.assertNotIn(recovery.PENDING, recovery.read_receipt(self.ws, card.id))
        self.assertEqual(len(run.calls), 1)


class EscapeWithARestartOwed(S.Base):
    """A held worker's Retry now presses Escape and owes the pool's restart if the seat stays
    blocked. Until the seat clears or that restart answers, the result is pending: the disk
    receipt says so and the card shows no receipt, by the same rule (RA._pending)."""

    RETRY = ["pool", "retry", "w1"]

    def escaped(self, stop=False):
        self.now = time.time()
        S.core_limit_hold._write_hold(self.ws, {"status": "held", "kind": "usage-limit", "until": self.now + 3600,
                                                "started_at": self.now - 60, "set_at": self.now - 60,
                                                "source": S.core_limit_hold.PANE_SOURCE}, S.SEAT_SESSION)
        card = self.card(kind="turn-rejected", prompt=S.FABLE_REFUSED, seat=S.SEAT)
        self.click(card, "retry_now")
        self.seat = RA.Target(self.ws, S.SOCK, S.SEAT_SESSION, seat=S.SEAT, retry_cmd=self.RETRY,
                              send_key=lambda k: self.keys.append(k) or True)
        if stop:
            real = recovery.write_receipt

            def write_then_stop(workspace, body):
                real(workspace, body)
                raise Stopped()
            with mock.patch.object(recovery, "write_receipt", write_then_stop), self.assertRaises(Stopped):
                RA.run_pending(self.mgr, self.seat, runner=S.Run(), now=self.now, follow_ups=[])
            self.assertEqual(RA.run_pending(self.mgr, self.seat, runner=S.Run(), now=self.now + 1, follow_ups=[]),
                             [], "the monitor is back: nothing is run or reported again")
        else:
            [receipt] = RA.run_pending(self.mgr, self.seat, runner=S.Run(), now=self.now, follow_ups=[])
            self.assertEqual(receipt["outcome"], "done")
        self.assertEqual(self.keys, ["Escape"], "Escape is sent once")
        self.provisional(card)
        run = S.Run()
        self.assertEqual(self.verify(run, blocked=True, after=5), [], "the seat has a minute to clear")
        self.assertEqual(run.calls, [])
        self.provisional(card)
        return card

    def provisional(self, card):
        shown = self.mgr.get(card.id)
        self.assertNotIn("receipt", shown.subject, "the card shows done while the restart is still owed")
        self.assertNotIn("receipt", shown.to_wire().get("subject", {}))
        self.assertEqual(shown.status, "in_progress")
        self.assertIn("fallback", recovery.read_receipt(self.ws, card.id)[recovery.PENDING])
        self.assertTrue(RA._pending(shown.subject["verify"]), "one rule says so for both")

    def verify(self, run, blocked, after):
        return RA.verify_step(self.mgr, self.ws, S.SEAT_SESSION, blocked=blocked, now=self.now + after,
                              target=self.seat, runner=run)

    def cleared(self, card):
        run = S.Run()
        self.assertEqual(self.verify(run, blocked=False, after=20), [card.id])
        self.assertEqual(self.verify(run, blocked=False, after=25), [], "said once")
        shown = self.mgr.get(card.id)
        self.assertEqual(shown.subject["receipt"]["outcome"], "done")
        self.assertEqual(shown.message.count(RA.WORKING_AGAIN), 1)
        final = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(final["outcome"], "done")
        self.assertNotIn(recovery.PENDING, final)
        self.assertEqual((run.calls, self.keys), ([], ["Escape"]), "no restart, and Escape is not sent again")

    def restart_fails(self, card):
        run = S.Run(rc=1)
        self.assertEqual(self.verify(run, blocked=True, after=RA.VERIFY_S + 2), [card.id])
        self.assertEqual(self.verify(run, blocked=True, after=RA.VERIFY_S + 9), [], "said once")
        shown = self.mgr.get(card.id)
        self.assertEqual(shown.message.count("The worker did not restart, so it is still paused."), 1)
        self.assertEqual(shown.status, "pending", "the same limit card, open for the next tap")
        self.assertNotEqual((shown.subject.get("receipt") or {}).get("outcome"), "done")
        final = recovery.read_receipt(self.ws, card.id)
        self.assertEqual(final["outcome"], "failed")
        self.assertNotIn(recovery.PENDING, final)
        self.assertEqual((len(run.calls), self.keys), (1, ["Escape"]), "the owed restart ran once")
        self.assertIsNotNone(S.core_limit_hold.active_hold(self.ws, self.now + RA.VERIFY_S + 10, S.SEAT_SESSION))

    def test_the_seat_clears_and_the_card_says_done_once(self):
        self.cleared(self.escaped())

    def test_the_owed_restart_fails_and_the_card_says_failed_once(self):
        self.restart_fails(self.escaped())

    def test_after_a_stop_the_seat_clears_and_the_card_says_done_once(self):
        self.cleared(self.escaped(stop=True))

    def test_after_a_stop_the_owed_restart_fails_and_the_card_says_failed_once(self):
        self.restart_fails(self.escaped(stop=True))

    def test_the_owed_restart_succeeds_and_only_then_is_the_card_done(self):
        card = self.escaped()
        run = S.Run()
        self.assertEqual(self.verify(run, blocked=True, after=RA.VERIFY_S + 2), [card.id])
        shown = self.mgr.get(card.id)
        self.assertNotIn("receipt", shown.subject, "restarting: still no result")
        pending = recovery.read_receipt(self.ws, card.id)[recovery.PENDING]
        self.assertTrue(RA._pending(shown.subject["verify"]) and RA._pending(pending))
        S.detached_action.report(self.ws, pending["detached"], S.detached_action.DONE)
        self.verify(run, blocked=False, after=RA.VERIFY_S + 5)
        shown = self.mgr.get(card.id)
        self.assertEqual((shown.subject["receipt"]["outcome"], shown.message.count(RA.WORKING_AGAIN)), ("done", 1))
        self.assertNotIn(recovery.PENDING, recovery.read_receipt(self.ws, card.id))
        self.assertEqual(len(run.calls), 1)

    def test_the_card_and_the_receipt_agree_on_pending_for_every_action(self):
        """Whatever a tap's check is, the card shows a receipt exactly when the disk receipt is final."""
        checks = (None, {}, {"waiting": ["t1"], "turn": True}, {"detached": "k", "what": "the core"},
                  {"fallback": "k", "gate": "g"}, {"detached": "k", "reinstate": "s"})
        for check in checks:
            for outcome in ("done", "failed", "refused", "stale"):
                with self.subTest(check=check, outcome=outcome):
                    for r in self.mgr.active():
                        self.mgr.cancel(r.id)
                    card = self.card(kind="unknown", prompt=S.UNKNOWN)
                    self.click(card, "restart_core")
                    on = self.mgr.get(card.id)
                    RA._answer_card(self.mgr, on, "line", outcome, time.time(), check)
                    disk = recovery.receipt(card.id, "i", "restart_core", outcome, None, 1, None, 1,
                                            RA._pending(check) if outcome == "done" else None)
                    self.assertEqual("receipt" in self.mgr.get(card.id).subject, recovery.PENDING not in disk)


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
                        self.assertFalse(seat and verb in recovery.CORE_ONLY)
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
        self.assertEqual((again.id, [i for i in self.offered(again) if not i.startswith("switch_model:")]),
                         (card.id, [recovery.REFRESH_OPTIONS]))


if __name__ == "__main__":
    unittest.main()
