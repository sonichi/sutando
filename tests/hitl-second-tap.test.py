#!/usr/bin/env python3
"""One card, one decision: a homeserver that lost its keys can show a card twice, and a person can press twice. Only
the tap that was taken may wake the agent, again only when it is that very tap delivered again after a stop."""
import importlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
REPO = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="hitl-second-tap-"))
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow"),
                str(REPO / "skills" / "pending-questions" / "scripts")]
from ag2_sparrow._dirs import set_dirs  # noqa: E402

set_dirs(task_dir=TMP / "tasks", result_dir=TMP / "results", state_dir=TMP / "state")
gw, projector, replies, manager, schema, clicks = map(importlib.import_module, (
    "ag2_sparrow.remote_gateway_bridge", "ag2_sparrow.hitl.projector", "ag2_sparrow.hitl.replies",
    "hitl.manager", "hitl.schema", "pending_questions_clicks"))
HitlManager, HitlStore, default_store = manager.HitlManager, manager.HitlStore, manager.default_store
Action, ActionReply, HumanRequirement = schema.Action, schema.ActionReply, schema.HumanRequirement

OWNER, DM = "@owner:ag2.space", "!dm:ag2.space"
WOKEN, QUIET, CHOSEN = "woken", "duplicate", "rejected:You already chose Yes on this card."


class SecondTap(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"SPARROW_HA_OWNER": OWNER})
        env.start()
        self.addCleanup(env.stop)
        gw._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
        self.mgr, self.said = HitlManager(HitlStore(default_store(TMP))), []

    def card(self, **kw):
        """A card the server shows twice: the first post landed, its answer was cut, its key was forgotten."""
        req = self.mgr.create(HumanRequirement(**{
            "kind": "choice", "runtime": "x", "message": "Do it?", "guard": os.urandom(4).hex(),
            "device": {"id": os.urandom(3).hex(), "name": "d"}, "turn_on_action": True,
            "actions": [Action(id="yes", kind="confirmation", label="Yes"),
                        Action(id="no", kind="confirmation", label="No")], **kw}))
        shown, now = [], [1000.0]

        def send(payload):
            wire = (payload.get("extra_content") or {}).get("space.ag2.hitl") or {}
            if wire.get("id") != req.id or payload["op"] != "message":
                return {"ok": True, "event_id": "$other"}
            shown.append(wire)
            if len(shown) == 1:
                raise urllib.error.URLError(TimeoutError("cut"))
            return {"ok": True, "event_id": f"$second-{req.id}"}
        for _ in range(3):
            try:
                projector.project_pass(self.mgr, send, DM, clock=lambda: now[0])
            except urllib.error.URLError:
                pass
            now[0] += 700
        self.assertEqual([w["id"] for w in shown], [req.id, req.id])
        return req, shown

    def tap(self, wire, action="yes", words=None, event=None):
        task = {"id": f"task-{os.urandom(4).hex()}", "source_message_id": event or f"$tap-{os.urandom(6).hex()}",
                "channel_id": DM, "user_id": OWNER, "access_tier": "owner", "task": action,
                "hitl_action": {"hitl_id": wire["id"], "expected_revision": wire["revision"], "action_id": action,
                                "guard": wire["guard"], **({"answer": words} if words else {})}}
        out = gw._handle_hitl_action(task)
        if out is False:
            self.said.append(task["task"])
            return WOKEN
        return out

    def test_the_same_button_on_both_copies_or_twice_on_one_wakes_the_agent_once(self):
        for copies in ((0, 1), (0, 0), (1, 0), (0, 1, 1, 0)):
            with self.subTest(copies=copies):
                _req, shown = self.card()
                got = [self.tap(shown[c]) for c in copies]
                self.assertEqual(got, [WOKEN] + [QUIET] * (len(copies) - 1))

    def test_another_button_is_told_what_was_chosen(self):
        req, (one, two) = self.card()
        self.assertEqual([self.tap(one), self.tap(two, "no")], [WOKEN, CHOSEN])
        self.assertEqual(self.mgr.get(req.id).chosen_action, "yes")

    def test_a_stop_before_the_wake_up_still_wakes_the_agent_for_that_very_tap(self):
        _req, (one, two) = self.card()
        self.assertEqual(self.tap(one, event="$the-tap"), WOKEN)     # taken; then the process stops, no task written
        self.assertEqual(self.tap(two), QUIET)
        self.assertEqual(self.tap(one, event="$the-tap"), WOKEN)
        self.assertEqual(self.tap(one), QUIET)

    def test_a_typed_reply_delivered_again_after_a_stop_wakes_the_agent_too(self):
        req, _shown = self.card()
        reply = {"id": "task-typed", "source_message_id": "$typed", "channel_id": DM, "user_id": OWNER,
                 "access_tier": "owner", "task": "Yes", "reply_to_event": f"$second-{req.id}"}
        for _ in range(2):
            task = dict(reply)
            self.assertIs(gw._handle_hitl_action(task), False)
            self.assertEqual(task.get("hitl_click"), "true")
        self.assertEqual(self.mgr.get(req.id).accepted_event, "$typed")

    def test_a_card_that_kept_no_event_id_goes_by_the_revision_as_before(self):
        req, (one, two) = self.card()
        self.mgr.apply_action(ActionReply(hitl_id=req.id, expected_revision=1, action_id="yes", guard=req.guard))
        self.assertEqual([self.tap(one), self.tap(two)], [WOKEN, WOKEN])

    def test_a_record_written_by_an_older_engine_still_loads(self):
        req, (one, _two) = self.card()
        path = self.mgr.store._path(req.id)
        doc = json.loads(path.read_text())
        for part in (doc, doc.get("requirement")):
            if isinstance(part, dict):
                part.pop("accepted_event", None)
        path.write_text(json.dumps(doc))
        self.assertEqual(self.mgr.get(req.id).accepted_event, "")
        self.assertEqual(self.tap(one), WOKEN)

    def test_the_event_id_never_comes_from_the_payload_and_never_goes_out(self):
        req, (one, _two) = self.card()
        self.assertEqual(ActionReply.from_wire({"hitl_id": "h", "expected_revision": 1, "action_id": "yes",
                                                "event_id": "$forged"}).event_id, "")
        self.tap(one, event="$private")
        self.assertNotIn("$private", json.dumps(self.mgr.get(req.id).to_wire()))

    def test_a_card_that_asks_again_takes_a_new_tap(self):
        req, (one, _two) = self.card()
        self.tap(one)
        again = self.mgr.reopen(req.id)
        self.assertEqual(again.accepted_event, "")
        self.assertEqual(self.tap(again.to_wire()), WOKEN)
        self.assertTrue(str(self.tap(one)).startswith("rejected:"))

    def test_the_same_words_reach_the_agent_once_and_other_words_as_before(self):
        for kw in ({"turn_on_action": False, "subject": {"session": "s1"}}, {"turn_on_action": True}):
            with self.subTest(**kw):
                self.said.clear()
                _req, (one, two) = self.card(**kw)
                got = [self.tap(one, words="use the big one"), self.tap(two, words=" use the big one "),
                       self.tap(two, "no", words="use the big one"), self.tap(two, words="no, wait")]
                self.assertEqual(got, [WOKEN, QUIET, CHOSEN, WOKEN])
                self.assertEqual(sum("use the big one" in s for s in self.said), 1)
                self.assertIn("no, wait", self.said[-1])

    def test_a_correction_of_capitals_only_is_answered(self):
        for kw in ({"turn_on_action": False, "subject": {"session": "s1"}}, {"turn_on_action": True}):
            for copies in ((0, 0), (0, 1)):
                with self.subTest(copies=copies, **kw):
                    self.said.clear()
                    _req, shown = self.card(**kw)
                    first, second = (shown[c] for c in copies)
                    first_words = "use branch ReleaseA"
                    got = [self.tap(first, words=first_words, event=f"$first-{first['id']}"),
                           self.tap(second, words=first_words),
                           self.tap(first, words=first_words, event=f"$first-{first['id']}"),
                           self.tap(second, words="use branch releasea")]
                    self.assertEqual(got, [WOKEN, QUIET, WOKEN, WOKEN])
                    self.assertIn("use branch releasea", self.said[-1])

    def test_words_taken_before_a_stop_are_delivered_again_for_that_very_tap(self):
        _req, (one, two) = self.card(turn_on_action=False, subject={"session": "s1"})
        got = [self.tap(one, words="go on", event="$w"), self.tap(two, words="go on"),
               self.tap(one, words="go on", event="$w")]
        self.assertEqual(got, [WOKEN, QUIET, WOKEN])

    def test_two_taps_at_the_same_moment(self):
        for _ in range(10):
            _req, shown = self.card()
            out, start = [], threading.Barrier(2)

            def press(wire, got=out, gate=start):
                gate.wait()
                got.append(self.tap(wire))
            threads = [threading.Thread(target=press, args=(w,)) for w in shown]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(out), [QUIET, WOKEN])

    def test_a_keystroke_is_handed_over_once(self):
        _req, (one, two) = self.card(turn_on_action=False, actions=[Action(id="yes", kind="tui_select", label="Yes")])
        with mock.patch.object(replies, "write_driver_action", side_effect=replies.write_driver_action) as hand_off:
            self.assertEqual([self.tap(one), self.tap(two)], ["applied", QUIET])
        self.assertEqual(hand_off.call_count, 1)

    def test_a_pending_question_s_choice_is_handed_over_once(self):
        ask = os.urandom(4).hex()
        _req, (one, two) = self.card(runtime=clicks.CARD_RUNTIME, guard=ask,
                                     subject={"ask_id": ask, "choices": {"yes": "merge"}, "asker": "core"})
        handed = []
        for wire in (one, two):
            woken = self.tap(wire)
            got = clicks.clicks(TMP, lambda *_a: (clicks.CLOSED, "ok"), self.mgr)
            handed.append((woken, sum(e["actionable"] for e in got)))
        self.assertEqual(handed, [(WOKEN, 1), (QUIET, 0)])


if __name__ == "__main__":
    unittest.main()
