#!/usr/bin/env python3
"""A choice card's deadline: `expires_at` is optional on the builder and a whole second on the wire;
the projector's drive expires a card nobody answered by then, a later click is refused as expired,
and the edit that tells the room stays owed until a send of it is accepted."""

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "runtime-api"))

from ha_adapter import HumanActionAdapter  # noqa: E402
from hitl import cards  # noqa: E402

from hitl.manager import HitlManager, HitlStore  # noqa: E402

from hitl.projector import pending_ids, project_pass  # noqa: E402
from hitl.replies import REPLY_FIELD, HitlReplyHandler  # noqa: E402

from hitl.schema import (  # noqa: E402
    STATUS_EXPIRED, STATUS_IN_PROGRESS, STATUS_PENDING, WIRE_FIELD, ActionReply, StaleRequirementError,
)

OWNER, DM = "@owner:example.test", "!dm:example.test"
DEADLINE = 1_800_000_000

ACTIONS = [("yes", "Yes"), ("no", "No")]


def ask(**kw):
    return cards.choice_request("Move the sessions?", ACTIONS, "guard-1", {}, runtime="claude", **kw)


class BuilderDeadline(unittest.TestCase):
    def test_no_deadline_unless_the_producer_names_one(self):
        req = ask()
        self.assertIsNone(req.expires_at)
        self.assertNotIn("expires_at", req.to_wire())

    def test_a_deadline_is_a_whole_second_on_the_wire_and_never_earlier_than_asked(self):
        for given, wire in ((1_800_000_000, 1_800_000_000), (1_800_000_000.0, 1_800_000_000),
                            (1_800_000_000.25, 1_800_000_001)):
            with self.subTest(given=given):
                got = ask(expires_at=given).to_wire()["expires_at"]
                self.assertEqual((got, type(got)), (wire, int))

    def test_a_runtime_request_cards_deadline_is_a_whole_second_on_the_wire(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = HumanActionAdapter(tmp)
            for rid, given, wire in (("r1", 1_800_000_000.25, 1_800_000_001), ("r2", 1_800_000_000, 1_800_000_000),
                                     ("r3", None, None)):
                with self.subTest(given=given):
                    made = adapter.open_human_action({"requestId": rid, "expiresAt": given,
                                                      "params": {"action": "Sign the form"}})
                    req = adapter.manager.get(made)
                    got = req.to_wire()["expires_at"]
                    self.assertIs(type(got), int)
                    self.assertGreaterEqual(got, req.expires_at)
                    self.assertLess(got - req.expires_at, 1)
                    if wire is not None:
                        self.assertEqual(got, wire)

    def test_a_deadline_that_is_no_time_is_refused(self):
        for bad in (float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises((ValueError, OverflowError)):
                ask(expires_at=bad)

    def test_create_choice_stores_the_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            manager = HitlManager(HitlStore(Path(td) / "requirements"))
            made = cards.create_choice("Move the sessions?", ACTIONS, "guard-1", {}, runtime="claude",
                                       manager=manager, expires_at=1_800_000_000.5)
            self.assertEqual(manager.get(made.id).expires_at, 1_800_000_001.0)


class Store(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.ws = Path(self.td.name)
        self.manager = HitlManager(HitlStore(self.ws / "state" / "hitl" / "requirements"))
        self.sent, self.fails, self.now = [], [], DEADLINE - 3600.0

    def card(self, guard="guard-1", **kw):
        kw.setdefault("expires_at", DEADLINE)
        return self.manager.create(cards.choice_request("Move the sessions?", ACTIONS, guard, {},
                                                        runtime="claude", **kw))

    def send(self, payload):
        self.sent.append(payload)
        if self.fails and payload.get("op") == "edit":
            outcome = self.fails.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return {"ok": True, "event_id": f"$m{len(self.sent)}"}

    def drive(self, at):
        """One tick as the bridge runs it: what is owed, then the pass that sends it."""
        self.now = at
        clocks = {"clock": lambda: self.now, "monotonic": lambda: self.now}
        owed = pending_ids(self.manager, **clocks)
        if owed:
            try:
                project_pass(self.manager, self.send, DM, **clocks)
            except Exception:  # noqa: BLE001 - the bridge backs off on it and drives again
                pass
        return owed

    def status(self, req):
        return self.manager.get(req.id).status


class Sweep(Store):
    def test_a_card_nobody_answered_expires_at_its_deadline_and_the_room_is_told(self):
        req = self.card()
        self.drive(DEADLINE - 1)
        self.assertEqual((self.status(req), len(self.sent)), (STATUS_PENDING, 1))
        self.assertEqual(self.drive(DEADLINE), [req.id])
        wire = self.sent[-1]["extra_content"][WIRE_FIELD]
        self.assertEqual((wire["status"], wire["revision"], wire["expires_at"]), (STATUS_EXPIRED, 2, DEADLINE))
        self.assertEqual((self.sent[-1]["op"], self.sent[-1]["event_id"]), ("edit", "$m1"))
        self.assertEqual(self.drive(DEADLINE + 60), [], "told once")

    def test_only_a_pending_card_with_a_deadline_is_swept(self):
        plain = self.card("no-deadline", expires_at=None)
        clicked = self.card("clicked")
        self.manager.apply_action(ActionReply(hitl_id=clicked.id, expected_revision=1, action_id="yes",
                                              guard="clicked"), now=DEADLINE - 1)
        self.drive(DEADLINE + 86400)
        self.assertEqual((self.status(plain), self.status(clicked)), (STATUS_PENDING, STATUS_IN_PROGRESS))

    def test_a_card_that_was_never_posted_still_expires(self):
        req = self.card()
        self.assertEqual(self.drive(DEADLINE + 1), [req.id])
        self.assertEqual(self.status(req), STATUS_EXPIRED)

    def listings(self, at):
        """How often one `pending_ids` pass at `at` lists the store, and what it found owed."""
        self.now, store = at, self.manager.store
        with patch.object(store, "all", wraps=store.all) as listed, \
                patch.object(store, "entries", wraps=store.entries) as read:
            owed = pending_ids(self.manager, clock=lambda: self.now, monotonic=lambda: self.now)
        return listed.call_count + read.call_count, owed

    def test_one_pass_lists_the_store_once(self):
        reqs = [self.card(f"guard-{i}") for i in range(3)]
        self.drive(DEADLINE - 2)
        self.assertEqual(self.listings(DEADLINE - 1), (1, []), "nothing overdue")
        count, owed = self.listings(DEADLINE)
        self.assertEqual((count, sorted(owed)), (1, sorted(r.id for r in reqs)), "the pass that expires them")
        self.assertEqual({self.status(r) for r in reqs}, {STATUS_EXPIRED})

    def warnings_of(self, at):
        with self.assertLogs("hitl.store", level="WARNING") as logs:
            logging.getLogger("hitl.store").warning("marker")
            owed = self.drive(at)
        return [m for m in logs.output if "could not expire" in m], owed

    def test_a_card_that_cannot_be_saved_is_skipped_and_the_others_still_expire(self):
        bad, good = self.card("bad"), self.card("good")
        self.drive(DEADLINE - 1)
        store, save = self.manager.store, self.manager.store.save

        def full(req, *a, **kw):
            if req.id == bad.id:
                raise OSError(28, "No space left on device")
            return save(req, *a, **kw)
        with patch.object(store, "save", side_effect=full):
            said, owed = self.warnings_of(DEADLINE)
            self.assertEqual((owed, self.status(good), self.status(bad)), ([good.id], STATUS_EXPIRED, STATUS_PENDING))
            self.assertEqual((len(said), bad.id in said[0]), (1, True), said)
            self.assertEqual(self.warnings_of(DEADLINE + 1), ([], []), "warned once while it keeps failing")
        said, owed = self.warnings_of(DEADLINE + 2)
        self.assertEqual((said, owed, self.status(bad)), ([], [bad.id], STATUS_EXPIRED), "saved once it can be")
        with patch.object(store, "save", side_effect=full):
            late = self.card("bad-again", expires_at=DEADLINE + 3)
            bad = late
            self.assertEqual(len(self.warnings_of(DEADLINE + 3)[0]), 1, "a later failure is warned again")

    def test_a_stored_deadline_that_is_no_number_does_not_stop_the_other_cards(self):
        bad, good = self.card("bad"), self.card("good")
        path = next(p for p in self.manager.store.root.glob("hitl_*.json") if bad.id in p.name)
        raw = json.loads(path.read_text())
        raw["requirement"]["expires_at"] = "2027-01-15T12:00:00Z"
        path.write_text(json.dumps(raw))
        said, owed = self.warnings_of(DEADLINE)
        self.assertEqual((len(said), self.status(good)), (1, STATUS_EXPIRED))
        self.assertIn(good.id, owed)

    def test_a_card_answered_between_the_listing_and_the_lock_is_not_expired(self):
        req, store = self.card(), self.manager.store
        listed = store.all()
        self.manager.apply_action(ActionReply(hitl_id=req.id, expected_revision=1, action_id="yes",
                                              guard="guard-1"), now=DEADLINE - 1)
        self.assertEqual(self.manager.expire_overdue(DEADLINE + 5, listed), [])
        self.assertEqual(self.status(req), STATUS_IN_PROGRESS)


class LateClick(Store):
    def setUp(self):
        super().setUp()
        self.logs = []
        self.handler = HitlReplyHandler(self.manager, OWNER, workspace=self.ws, log=self.logs.append)

    def click(self, req, revision=1):
        return {"type": "message.created", "event_id": "$click", "actor_id": OWNER, "room_id": DM,
                "content": {"body": "Yes", REPLY_FIELD: {"hitl_id": req.id, "expected_revision": revision,
                                                         "action_id": "yes", "guard": req.guard}}}

    def test_a_click_after_the_deadline_is_refused_as_expired_before_any_sweep_ran(self):
        req = self.card(expires_at=1_000_000_000)   # long past on the real clock, and never swept
        self.handler.offer(self.click(req))
        self.assertEqual((self.handler.last_outcome, self.handler.last_reason),
                         ("rejected", f"{req.id} already expired"))
        done = self.manager.get(req.id)
        self.assertEqual((done.status, done.chosen_action, done.revision), (STATUS_EXPIRED, None, 2))
        self.assertEqual(self.drive(DEADLINE), [req.id], "the room is still owed the expired card")

    def test_a_click_after_the_sweep_is_refused_with_the_same_words(self):
        req = self.card()
        self.drive(DEADLINE)
        self.handler.offer(self.click(req))
        self.assertEqual((self.handler.last_outcome, self.handler.last_reason),
                         ("rejected", f"{req.id} already expired"))

    def test_the_deadline_itself_is_too_late_and_the_second_before_is_not(self):
        late, early = self.card("late"), self.card("early")
        with self.assertRaisesRegex(StaleRequirementError, "already expired"):
            self.manager.apply_action(ActionReply(hitl_id=late.id, expected_revision=1, action_id="yes",
                                                  guard="late"), now=DEADLINE)
        self.manager.apply_action(ActionReply(hitl_id=early.id, expected_revision=1, action_id="yes",
                                              guard="early"), now=DEADLINE - 1)
        self.assertEqual((self.status(late), self.status(early)), (STATUS_EXPIRED, STATUS_IN_PROGRESS))


def refused(code):
    err = OSError(f"HTTP {code}")
    err.code = code
    return err


class OwedUpdate(Store):
    def posted_and_due(self):
        req = self.card()
        self.drive(DEADLINE - 1)
        return req

    def state(self, req):
        """(status, the revision the room was shown, still in the live set)."""
        shown = self.manager.store.projection(req.id)["revision"]
        return self.status(req), shown, req.id in [r.id for r in self.manager.store.all()]

    def sent_again_and_settled(self, req, at):
        self.assertEqual(self.drive(at), [req.id], "still owed")
        last = self.sent[-1]
        self.assertEqual((last["op"], last["event_id"], last["extra_content"][WIRE_FIELD]["status"]),
                         ("edit", "$m1", STATUS_EXPIRED))
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 2, True))
        self.assertEqual(self.drive(at + 1), [])
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 2, False), "archived only once it was shown")

    def test_a_send_the_relay_did_not_accept_is_sent_again(self):
        req = self.posted_and_due()
        self.fails = [{"ok": False}]
        self.drive(DEADLINE)
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 1, True), "not recorded as shown, not archived")
        self.sent_again_and_settled(req, DEADLINE + 5)
        self.assertEqual([p["op"] for p in self.sent], ["message", "edit", "edit"])

    def test_a_send_that_raised_is_sent_again(self):
        req = self.posted_and_due()
        self.fails = [ConnectionError("relay down")]
        self.drive(DEADLINE)
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 1, True))
        self.sent_again_and_settled(req, DEADLINE + 5)

    def test_a_send_the_relay_refused_waits_its_backoff_and_is_sent_again(self):
        req = self.posted_and_due()
        self.card("another", expires_at=None)       # accepted in the same pass, so the refusal is the card's
        self.fails = [refused(400)]
        self.drive(DEADLINE)
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 1, True))
        self.assertEqual(self.manager.store.projection(req.id)["refusals"], 1)
        self.assertEqual(self.drive(DEADLINE + 5), [], "backing off")
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 1, True), "and kept while it does")
        self.sent_again_and_settled(req, DEADLINE + 60)

    def test_the_update_of_a_card_a_late_click_expired_is_owed_the_same_way(self):
        req = self.posted_and_due()
        with self.assertRaises(StaleRequirementError):
            self.manager.apply_action(ActionReply(hitl_id=req.id, expected_revision=1, action_id="yes",
                                                  guard=req.guard), now=DEADLINE + 1)
        self.fails = [{"ok": False}]
        self.drive(DEADLINE + 2)
        self.assertEqual(self.state(req), (STATUS_EXPIRED, 1, True))
        self.sent_again_and_settled(req, DEADLINE + 5)


if __name__ == "__main__":
    unittest.main()
