#!/usr/bin/env python3
"""A card stores whom it was raised for when it is created, and never afterwards.

The card manager copies each connection's verified agent, owner, owner DM and owner spell from
the stamps in the state directory its store sits under, only from a stamp that is fresh, onto
the new card's record. Drives the canonical `src/hitl` manager against a real store.

Run: python3 tests/hitl-card-recipients.test.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from hitl import manager as hm  # noqa: E402
from hitl import schema as hs  # noqa: E402

STAMP = {"agent": "@agent:example.invalid", "owner": "@owner:example.invalid", "room": "!dm:example.invalid",
         "since": 5.0}


class CardRecipients(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp()) / "state"
        self.root = self.state / "hitl" / "requirements"
        self.manager = hm.HitlManager(hm.HitlStore(self.root))

    def _stamp(self, name="owner-verified.json", **changes):
        (self.state / name).write_text(json.dumps({**STAMP, "at": time.time(), **changes}))

    def _raise(self, guard="g1"):
        return self.manager.create(hs.HumanRequirement(
            kind="choice", runtime="claude", message="answer me", guard=guard,
            actions=[hs.Action(id="ok", kind="answer", label="OK")]))

    def test_a_new_card_stores_every_fresh_verification_and_keeps_it(self):
        self._stamp()
        self._stamp("owner-verified.lane.json", agent="@lane-agent:example.invalid", since=7)
        req = self._raise()
        stored = self.manager.store.recipients(req.id)
        self.assertEqual(stored, [STAMP, {**STAMP, "agent": "@lane-agent:example.invalid", "since": 7}])
        self._stamp(owner="@another:example.invalid")
        self.manager.store.raised_for(req.id, [{"agent": "x"}])
        self.manager.store.save(req, self.manager.store.projection(req.id))
        self.assertEqual(self.manager.store.recipients(req.id), stored, "a later save rewrites nothing")
        self.assertEqual(self._raise().id, req.id, "the same interaction is the same card")
        self.assertEqual(self.manager.store.recipients(req.id), stored)

    def test_no_fresh_verification_names_nobody(self):
        self.assertEqual(self.manager.store.recipients(self._raise("none").id), [])
        self._stamp(at=time.time() - hm.VERIFIED_OWNER_MAX_AGE_S - 5)
        self.assertEqual(self.manager.store.recipients(self._raise("stale").id), [])
        self._stamp(at=time.time() + 60)
        self.assertEqual(hm.creation_recipients(self.root), [], "a stamp from the future is not fresh")

    def test_a_malformed_verification_names_nobody(self):
        for text in ("{not json", "[]", json.dumps({**STAMP, "room": "", "at": time.time()}),
                     json.dumps({**STAMP, "at": "now"}), json.dumps({**STAMP, "at": time.time(), "since": True})):
            (self.state / "owner-verified.json").write_text(text)
            self.assertEqual(hm.creation_recipients(self.root), [], text)

    def test_a_record_written_before_recipients_were_kept_reads_as_none(self):
        req = self._raise()
        path = self.root / f"{req.id}.json"
        raw = json.loads(path.read_text())
        del raw["recipients"]
        path.write_text(json.dumps(raw))
        self.assertIsNone(self.manager.store.recipients(req.id))
        self._stamp()
        self.manager.store.save(req, self.manager.store.projection(req.id))
        self.assertIsNone(self.manager.store.recipients(req.id), "an old record is never given one later")


if __name__ == "__main__":
    unittest.main(verbosity=2)
