"""HITL v1 schema + manager contract tests.

The discriminating cases are the stale gates: an action carrying yesterday's
revision or a repainted interaction's guard must raise, never execute.
"""

import sys
import tempfile
import json
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hitl.manager import HitlManager, HitlStore  # noqa: E402
from hitl.schema import (  # noqa: E402
    Action,
    ActionReply,
    HumanRequirement,
    MalformedActionError,
    StaleRequirementError,
    WIRE_FIELD,
    validate_action,
)


def make_req(**kw):
    defaults = dict(
        kind="auth",
        runtime="claude",
        message="Claude Code needs to sign in again",
        guard="screen-hash-abc",
        actions=[Action(id="reauth", kind="authenticate", label="Re-authenticate")],
    )
    defaults.update(kw)
    return HumanRequirement(**defaults)


def reply_for(req, action_id="reauth", **kw):
    defaults = dict(
        hitl_id=req.id, expected_revision=req.revision, action_id=action_id, guard=req.guard
    )
    defaults.update(kw)
    return ActionReply(**defaults)


class SchemaTests(unittest.TestCase):
    def test_wire_shape(self):
        req = make_req(title="t", device={"id": "d1", "name": "the owner's laptop"})
        w = req.to_wire()
        self.assertEqual(w["kind"], "auth")
        self.assertEqual(w["status"], "pending")
        self.assertEqual(w["revision"], 1)
        self.assertEqual(w["guard"], "screen-hash-abc")
        self.assertEqual(w["actions"][0], {"id": "reauth", "kind": "authenticate", "label": "Re-authenticate"})
        self.assertEqual(w["device"]["name"], "the owner's laptop")
        self.assertEqual(WIRE_FIELD, "space.ag2.hitl")

    def test_the_wire_subject_carries_only_the_card_fields(self):
        req = make_req(subject={"tool": "Bash", "input": "ls", "options": ["a", "b"],
                                "choices": {"a": "do a"}, "ask_id": "ask-1",
                                "claim": {"token": "t0k", "state": "handed", "handed_at": 1.5,
                                          "lease": {"observed_at": 1.5, "elapsed": 0.25}},
                                "claude-local": {"stall_token": "s"}, "session": "sess",
                                "driven_at": 2.5, "option_for_action": {"a": 1}})
        self.assertEqual(req.to_wire()["subject"], {"tool": "Bash", "input": "ls", "options": ["a", "b"],
                                                    "choices": {"a": "do a"}})
        self.assertIn("claim", req.subject, "the local record keeps every field")

    def test_the_wire_says_what_came_of_the_answer(self):
        """The card's result line (owner's PM 2026-11-24: neither client showed one)."""
        from hitl.schema import STATUS_EXPIRED, STATUS_IN_PROGRESS, STATUS_RESOLVED
        r = make_req()
        self.assertNotIn("outcome", r.to_wire(), "nobody answered: no result line")
        r.chosen_action = "allow"
        r.status = STATUS_IN_PROGRESS
        self.assertEqual(r.to_wire()["outcome"], {"state": "running"})
        r.subject = {**(r.subject or {}), "driven_at": 1, "driven_settled": 2}
        r.status = STATUS_RESOLVED
        self.assertEqual(r.to_wire()["outcome"], {"state": "done"}, "sent, and the runtime carried on")
        r.subject.pop("driven_settled")
        self.assertEqual(r.to_wire()["outcome"], {"state": "closed"},
                         "sent, but nobody saw the runtime carry on: neutral, never success")
        r.status, r.subject = STATUS_EXPIRED, {**r.subject, "driver_note": "The answer did not take.  Open the terminal to finish it."}
        self.assertEqual(r.to_wire()["outcome"],
                         {"state": "failed", "text": "The answer did not take. Open the terminal to finish it."})
        r.decided_by = "policy"
        self.assertNotIn("outcome", r.to_wire(), "a policy answer is never a card")

    def test_what_the_human_submitted_is_never_the_result_line(self):
        """`answer` holds the human's submitted payload (manager.apply_action); an expiry must not
        publish it as if a driver had said it."""
        from hitl.schema import STATUS_EXPIRED
        r = make_req()
        r.chosen_action, r.status = "allow", STATUS_EXPIRED
        r.answer = {"note": "my token is hunter2", "text": "also private"}
        self.assertNotIn("hunter2", json.dumps(r.to_wire()))
        r.subject = {**(r.subject or {}), "driven_at": 1}
        wire = r.to_wire()
        self.assertEqual(wire["outcome"], {"state": "closed"})
        self.assertNotIn("hunter2", json.dumps(wire))

    def test_an_ordinary_answered_card_carries_no_closing_outcome(self):
        """A card no terminal driver handles (a question, an approval, a sign-in) closes as it always
        has: its status says how, and no `outcome` is sent. The clients show `closed` as "Closed
        without verification", which is a driver's word, never an ordinary card's."""
        from hitl.schema import (STATUS_CANCELLED, STATUS_EXPIRED, STATUS_IN_PROGRESS, STATUS_PENDING,
                                 STATUS_RESOLVED)
        r = make_req()
        base = r.to_wire()
        self.assertEqual(sorted(base), ["actions", "guard", "id", "kind", "message", "revision", "runtime", "status"])
        self.assertEqual(base["status"], STATUS_PENDING)
        r.chosen_action, r.status = "reauth", STATUS_IN_PROGRESS
        self.assertEqual(r.to_wire(), {**base, "status": "in_progress", "outcome": {"state": "running"}})
        for status in (STATUS_RESOLVED, STATUS_EXPIRED, STATUS_CANCELLED):
            r.status = status
            self.assertEqual(r.to_wire(), {**base, "status": status}, "the wire of before `outcome` existed")
        # What the human submitted, and a driver note nobody could have written here, change nothing.
        r.status, r.answer = STATUS_RESOLVED, {"note": "typed by the human"}
        self.assertEqual(r.to_wire(), {**base, "status": "resolved"})

    def test_every_outcome_the_wire_can_carry(self):
        """The whole table, as the web and iOS clients read it: `state` is one of four words, `text`
        comes only with `failed`, and nothing else is ever in `outcome`."""
        from hitl.schema import (STATUS_CANCELLED, STATUS_EXPIRED, STATUS_IN_PROGRESS, STATUS_PENDING,
                                 STATUS_RESOLVED)
        driven, settled, note = {"driven_at": 1}, {"driven_at": 1, "driven_settled": 2}, {"driver_note": "It did not take."}
        table = [
            # status, answered, subject, decided_by -> outcome
            (STATUS_PENDING, False, {}, None, None),
            (STATUS_PENDING, True, driven, None, None),
            (STATUS_IN_PROGRESS, True, {}, None, {"state": "running"}),
            (STATUS_IN_PROGRESS, True, driven, None, {"state": "running"}),
            (STATUS_RESOLVED, True, settled, None, {"state": "done"}),
            (STATUS_RESOLVED, True, driven, None, {"state": "closed"}),
            (STATUS_RESOLVED, True, {}, None, None),
            (STATUS_RESOLVED, False, settled, None, None),
            (STATUS_EXPIRED, True, {**driven, **note}, None, {"state": "failed", "text": "It did not take."}),
            (STATUS_EXPIRED, True, note, None, {"state": "failed", "text": "It did not take."}),
            (STATUS_EXPIRED, True, {**driven, "driver_note": "  "}, None, {"state": "closed"}),
            (STATUS_EXPIRED, True, driven, None, {"state": "closed"}),
            (STATUS_EXPIRED, True, {}, None, None),
            (STATUS_CANCELLED, True, driven, None, {"state": "closed"}),
            (STATUS_CANCELLED, True, {}, None, None),
            (STATUS_RESOLVED, True, settled, "policy", None),
        ]
        seen = set()
        for status, answered, subject, decided_by, want in table:
            r = make_req(subject=dict(subject))
            r.status, r.chosen_action, r.decided_by = status, ("reauth" if answered else None), decided_by
            wire = r.to_wire()
            self.assertEqual(wire.get("outcome"), want, (status, answered, subject, decided_by))
            self.assertNotIn("driven_at", json.dumps(wire), "the driver's bookkeeping stays on the host")
            self.assertNotIn("driver_note", json.dumps(wire))
            seen.add((want or {}).get("state"))
        self.assertEqual(seen, {None, "running", "done", "failed", "closed"})
        long = make_req(subject={"driver_note": "x" * 500})
        long.status, long.chosen_action = STATUS_EXPIRED, "reauth"
        self.assertEqual(long.to_wire()["outcome"], {"state": "failed", "text": "x" * 200})

    def test_a_subject_with_no_card_field_leaves_no_subject_on_the_wire(self):
        self.assertNotIn("subject", make_req(subject={"claim": {"token": "t"}}).to_wire())

    def test_every_card_names_the_host_at_the_wire(self):
        # The auth card (detector.auth_requirement) takes its device from a caller that
        # knows only the session; the wire is where every card gets the machine.
        import hitl.schema as SCHEMA
        from hitl.detector import auth_requirement
        with mock.patch.object(SCHEMA, "device_host", return_value="Chis-MacBook-Pro"):
            w = auth_requirement("g1", {"id": "sutando-core", "name": "sutando-core"}).to_wire()
            self.assertEqual(w["device"], {"id": "sutando-core", "name": "sutando-core", "host": "Chis-MacBook-Pro"})
            kept = make_req(device={"id": "d1", "name": "n", "host": "Other-Mac"}).to_wire()["device"]
            self.assertEqual(kept["host"], "Other-Mac")  # a producer's own value is never overwritten
            self.assertNotIn("device", make_req(device=None).to_wire())  # no device, no invented one
        with mock.patch.object(SCHEMA, "device_host", return_value=""):
            self.assertNotIn("host", make_req(device={"id": "d1"}).to_wire()["device"])  # unknown: no key, not ""
        calls = []
        def once():
            calls.append(1)
            return "Chis-MacBook-Pro" if len(calls) == 1 else ""
        with mock.patch.object(SCHEMA, "device_host", side_effect=once):
            self.assertEqual(make_req(device={"id": "d1"}).to_wire()["device"].get("host"), "Chis-MacBook-Pro")
        self.assertEqual(len(calls), 1)

    def test_unknown_kind_coerces(self):
        self.assertEqual(make_req(kind="martian").kind, "unknown")

    def test_valid_action_passes(self):
        req = make_req()
        action = validate_action(req, reply_for(req))
        self.assertEqual(action.id, "reauth")

    def test_stale_revision_rejected(self):
        req = make_req()
        old = reply_for(req)
        req.refresh_guard("screen-hash-xyz")  # repaint: revision bumps too
        with self.assertRaises(StaleRequirementError):
            validate_action(req, old)

    def test_stale_guard_rejected_even_at_matching_revision(self):
        # The two layers are independent: hand-craft a reply that matches the
        # current revision but carries the old interaction's guard.
        req = make_req()
        bad = reply_for(req, guard="some-older-guard")
        with self.assertRaises(StaleRequirementError):
            validate_action(req, bad)

    def test_terminal_rejects_actions(self):
        req = make_req()
        req.transition("resolved")
        with self.assertRaises(StaleRequirementError):
            validate_action(req, reply_for(req))

    def test_unknown_action_id(self):
        req = make_req()
        with self.assertRaises(MalformedActionError):
            validate_action(req, reply_for(req, action_id="nope"))

    def test_lifecycle_transitions(self):
        req = make_req()
        req.transition("in_progress")
        self.assertEqual(req.revision, 2)
        req.transition("resolved")
        self.assertEqual(req.revision, 3)
        with self.assertRaises(StaleRequirementError):
            req.transition("pending")

    def test_pending_may_resolve_directly(self):
        req = make_req()
        req.transition("resolved")  # probe cleared it, no click ever came
        self.assertTrue(req.terminal)

    def test_the_third_layer_pins_a_reply_to_the_requirements_room(self):
        """When the requirement names a room, a reply from any other room is stale."""
        req = make_req(room="!owner-dm:ag2.space")
        reply = reply_for(req)
        with self.assertRaises(StaleRequirementError) as e:
            validate_action(req, reply)
        self.assertIn("another room", str(e.exception))
        reply.room = "!other:ag2.space"
        with self.assertRaises(StaleRequirementError):
            validate_action(req, reply)
        reply.room = "!owner-dm:ag2.space"
        self.assertEqual(validate_action(req, reply).id, "reauth")
        anywhere = make_req()
        self.assertEqual(anywhere.room, "", "a requirement with no room takes a reply from anywhere")
        self.assertEqual(validate_action(anywhere, reply_for(anywhere, room="!x:y")).id, "reauth")
        wire = ActionReply.from_wire({"hitl_id": req.id, "expected_revision": 1, "action_id": "reauth",
                                      "guard": req.guard, "room": "!owner-dm:ag2.space", "sender": "@chi:ag2.space"})
        self.assertEqual((wire.room, wire.sender), ("!owner-dm:ag2.space", "@chi:ag2.space"))
        bare = ActionReply.from_wire({"hitl_id": req.id, "expected_revision": 1, "action_id": "reauth", "guard": "g"})
        self.assertEqual((bare.room, bare.sender), ("", ""))

    def test_action_reply_from_wire_rejects_garbage(self):
        with self.assertRaises(MalformedActionError):
            ActionReply.from_wire({"hitl_id": "x"})


def _is_dir_fd(fd):
    import os as _os
    import stat as _stat
    return _stat.S_ISDIR(_os.fstat(fd).st_mode)


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = HitlManager(HitlStore(Path(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_persist_roundtrip(self):
        req = self.mgr.create(make_req())
        loaded = self.mgr.get(req.id)
        self.assertEqual(loaded.guard, "screen-hash-abc")
        self.assertEqual(loaded.actions[0].kind, "authenticate")

    def test_dedup_same_runtime_kind_refreshes_guard(self):
        a = self.mgr.create(make_req(guard="g1"))
        b = self.mgr.create(make_req(guard="g2"))
        self.assertEqual(a.id, b.id)  # no duplicate card
        self.assertEqual(self.mgr.get(a.id).guard, "g2")
        self.assertEqual(self.mgr.get(a.id).revision, 2)  # old cards went stale

    def test_dedup_is_per_device_so_two_sessions_stay_two_cards(self):
        a = self.mgr.create(make_req(guard="g1", device={"id": "core-1"}))
        b = self.mgr.create(make_req(guard="g1", device={"id": "core-2"}))
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(len(self.mgr.active()), 2)

    def test_apply_action_marks_in_progress(self):
        req = self.mgr.create(make_req())
        action = self.mgr.apply_action(reply_for(req))
        self.assertEqual(action.kind, "authenticate")
        self.assertEqual(self.mgr.get(req.id).status, "in_progress")
        self.assertEqual(self.mgr.get(req.id).chosen_action, "reauth")

    def test_apply_action_runs_the_patch_after_the_reload_inside_the_one_save(self):
        """`patch(req)` runs after the reload and before the sole save, so what it sets lands
        in the same write as the acceptance; the production save count is exactly one."""
        req = self.mgr.create(make_req(kind="choice"))
        saves = []
        real = HitlStore.save

        def counting(store, r, projection=None):
            saves.append((r.id, r.status, dict(r.subject)))
            return real(store, r, projection)
        seen = []

        def patch(r):
            seen.append((r.status, r.chosen_action, r.revision))
            r.subject["claude-local"] = {"effect_phase": "STOPPING", "stall_token": "t1"}
        with mock.patch.object(HitlStore, "save", counting):
            action = self.mgr.apply_action(reply_for(req), patch=patch)
        self.assertEqual(action.id, "reauth")
        self.assertEqual(seen, [("in_progress", "reauth", 2)], "the patch sees the accepted, reloaded requirement")
        self.assertEqual(saves, [(req.id, "in_progress", {"claude-local": {"effect_phase": "STOPPING",
                                                                            "stall_token": "t1"}})],
                         "exactly one save, carrying the patch")
        stored = self.mgr.get(req.id)
        self.assertEqual((stored.status, stored.chosen_action, stored.subject["claude-local"]["effect_phase"]),
                         ("in_progress", "reauth", "STOPPING"))
        stale = self.mgr.create(make_req(kind="choice", guard="g2"))
        with self.assertRaises(StaleRequirementError):
            self.mgr.apply_action(reply_for(stale, expected_revision=9), patch=lambda r: r.subject.update(never="written"))
        self.assertNotIn("never", self.mgr.get(stale.id).subject, "a refused action runs no patch")

    @unittest.skipIf(sys.platform == "win32", "a directory cannot be opened for fsync on Windows")
    def test_save_fsyncs_the_store_directory_after_the_replace_and_raises_when_it_fails(self):
        """The record is durable, or the caller hears that it may not be."""
        req = make_req()
        import os as _os
        real_fsync, real_replace = _os.fsync, _os.replace
        order = []
        with mock.patch.object(_os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1]), \
                mock.patch.object(_os, "fsync", lambda fd: (order.append("dir" if _is_dir_fd(fd) else "file"),
                                                            real_fsync(fd))[1]):
            self.mgr.store.save(req)
        self.assertEqual(order, ["file", "replace", "dir"], "file fsync, replace, then the directory fsync")
        real = _os.fsync
        with mock.patch.object(_os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "fsync failed"))
                               if _is_dir_fd(fd) else real(fd)):
            with self.assertRaises(OSError):
                self.mgr.store.save(req)
        self.assertIsNotNone(self.mgr.store.load(req.id), "the replace stood; only its durability is in doubt")

    def test_save_replaces_with_write_through_where_a_directory_cannot_be_opened(self):
        """Windows: the record is durable through the replace itself, or the caller hears that it is not."""
        from hitl import manager
        import os as _os
        req = make_req()
        real_fsync, synced, moves = _os.fsync, [], []
        with mock.patch.object(manager, "_DIR_FSYNC", False), \
                mock.patch.object(manager, "_replace_write_through",
                                  lambda src, dst: (moves.append((Path(src).parent, dst)), _os.replace(src, dst))[1]), \
                mock.patch.object(_os, "fsync", lambda fd: (synced.append(_is_dir_fd(fd)), real_fsync(fd))[1]):
            self.mgr.store.save(req)
        root = Path(self.tmp.name)
        self.assertEqual(moves, [(root, str(root / f"{req.id}.json"))], "one write-through replace onto the record")
        self.assertEqual(synced, [False], "the record file is synced first; no directory handle is asked for")
        self.assertEqual(self.mgr.store.load(req.id).status, "pending")
        req.status = "in_progress"
        with mock.patch.object(manager, "_DIR_FSYNC", False), \
                mock.patch.object(manager, "_replace_write_through", side_effect=OSError(5, "not written through")):
            with self.assertRaises(OSError):
                self.mgr.store.save(req)
        self.assertEqual(self.mgr.store.load(req.id).status, "pending", "a refused replace leaves the old record")
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".tmp-")], [], "and no temp file")

    def test_an_action_is_returned_only_after_its_acceptance_is_saved(self):
        """apply_action hands the driver nothing when the save is refused, on either replace path."""
        from hitl import manager
        for dir_fsync, replace in ((True, "hitl.manager.os.replace"), (False, "hitl.manager._replace_write_through")):
            req = self.mgr.create(make_req(guard=f"g-{dir_fsync}"))
            with mock.patch.object(manager, "_DIR_FSYNC", dir_fsync), \
                    mock.patch(replace, side_effect=OSError(5, "not written")):
                with self.assertRaises(OSError):
                    self.mgr.apply_action(reply_for(req))
            stored = self.mgr.get(req.id)
            self.assertEqual((stored.status, stored.chosen_action), ("pending", None), replace)

    def test_the_write_through_replace_asks_windows_for_both_flags_and_raises_on_refusal(self):
        from hitl import manager
        import ctypes
        calls = []
        kernel = mock.Mock()
        kernel.MoveFileExW.side_effect = lambda src, dst, flags: (calls.append((src, dst, flags)), 1)[1]
        with mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True):
            manager._replace_write_through("a.tmp", "a.json")
        self.assertEqual(calls, [("a.tmp", "a.json", 0x9)], "replace existing, and write through")
        kernel.MoveFileExW.side_effect = lambda src, dst, flags: 0
        with mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True), \
                mock.patch.object(ctypes, "get_last_error", return_value=5, create=True), \
                mock.patch.object(ctypes, "WinError", lambda code: PermissionError(code, "refused"), create=True):
            with self.assertRaises(PermissionError):
                manager._replace_write_through("a.tmp", "a.json")

    @unittest.skipUnless(sys.platform == "win32", "calls the Windows kernel")
    def test_the_write_through_replace_on_a_real_windows_folder(self):
        from hitl import manager
        root = Path(self.tmp.name) / "it's a folder"
        root.mkdir()
        (root / "new.tmp").write_text("new", encoding="utf-8")
        (root / "record.json").write_text("old", encoding="utf-8")
        manager._replace_write_through(str(root / "new.tmp"), str(root / "record.json"))
        self.assertEqual((root / "record.json").read_text(encoding="utf-8"), "new")
        self.assertFalse((root / "new.tmp").exists())
        with self.assertRaises(FileNotFoundError):
            manager._replace_write_through(str(root / "gone.tmp"), str(root / "record.json"))
        self.assertEqual((root / "record.json").read_text(encoding="utf-8"), "new", "a refused replace changes nothing")

    def test_apply_action_stale_leaves_state_untouched(self):
        req = self.mgr.create(make_req())
        with self.assertRaises(StaleRequirementError):
            self.mgr.apply_action(reply_for(req, expected_revision=99))
        self.assertEqual(self.mgr.get(req.id).status, "pending")

    def test_resolve_returns_blocked_tasks(self):
        req = self.mgr.create(make_req())
        self.mgr.link_blocked_task(req.id, "task-123")
        self.mgr.link_blocked_task(req.id, "task-123")  # idempotent
        self.mgr.link_blocked_task(req.id, "task-456")
        resumed = self.mgr.resolve(req.id)
        self.assertEqual(resumed, ["task-123", "task-456"])
        self.assertEqual(self.mgr.resolve(req.id), [])  # second resolve: no-op

    def test_projection_ledger_idempotent(self):
        req = self.mgr.create(make_req())
        self.assertTrue(self.mgr.needs_projection(req.id))
        self.mgr.record_projection(req.id, 1, "$event1")
        self.assertFalse(self.mgr.needs_projection(req.id))
        # A retry of an old revision changes nothing.
        self.mgr.record_projection(req.id, 1, "$event-dup")
        self.assertEqual(self.mgr.projection_target(req.id), "$event1")
        # A transition re-opens the need; the EDIT target stays the CREATE event.
        self.mgr.resolve(req.id)
        self.assertTrue(self.mgr.needs_projection(req.id))
        self.mgr.record_projection(req.id, self.mgr.get(req.id).revision, None)
        self.assertEqual(self.mgr.projection_target(req.id), "$event1")
        self.assertFalse(self.mgr.needs_projection(req.id))




class EdgeBranchTests(unittest.TestCase):
    """The guard branches the happy paths never touch — each one is what
    stands between a missing/terminal/corrupt record and a wrong action."""

    def test_transition_with_guard_swaps_it(self):
        req = make_req()
        req.transition("in_progress", guard="g-new")
        self.assertEqual(req.guard, "g-new")

    def test_refresh_guard_on_terminal_raises(self):
        req = make_req()
        req.transition("resolved")
        with self.assertRaises(StaleRequirementError):
            req.refresh_guard("g2")

    def test_action_for_wrong_requirement_id(self):
        req = make_req()
        with self.assertRaises(MalformedActionError):
            validate_action(req, reply_for(req, hitl_id="hitl_other"))


class ManagerEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        from hitl.manager import HitlStore

        self.store = HitlStore(Path(self.tmp.name))
        self.mgr = HitlManager(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_missing_returns_none(self):
        self.assertIsNone(self.mgr.get("hitl_nope"))

    def test_all_skips_corrupt_file(self):
        self.mgr.create(make_req())
        (Path(self.tmp.name) / "hitl_corrupt.json").write_text("{not json")
        (Path(self.tmp.name) / "hitl_nokey.json").write_text("{}")
        self.assertEqual(len(self.store.all()), 1)

    def test_apply_action_on_missing_requirement(self):
        with self.assertRaises(MalformedActionError):
            self.mgr.apply_action(
                ActionReply(hitl_id="hitl_ghost", expected_revision=1, action_id="x", guard="")
            )

    def test_cancel_and_expire_paths(self):
        a = self.mgr.create(make_req())
        self.assertEqual(self.mgr.cancel(a.id), [])
        self.assertEqual(self.mgr.get(a.id).status, "cancelled")
        b = self.mgr.create(make_req(kind="billing"))
        self.mgr.link_blocked_task(b.id, "t1")
        self.assertEqual(self.mgr.expire(b.id), ["t1"])
        self.assertEqual(self.mgr.get(b.id).status, "expired")

    def test_terminate_missing_and_already_terminal(self):
        self.assertEqual(self.mgr.resolve("hitl_ghost"), [])
        req = self.mgr.create(make_req())
        self.mgr.resolve(req.id)
        self.assertEqual(self.mgr.cancel(req.id), [])  # terminal stays terminal

    def test_link_blocked_task_on_missing_requirement_is_noop(self):
        self.mgr.link_blocked_task("hitl_ghost", "t1")  # must not raise

    def test_projection_ops_on_missing_requirement(self):
        self.assertFalse(self.mgr.needs_projection("hitl_ghost"))
        self.mgr.record_projection("hitl_ghost", 1, "$e")  # must not raise


class DefaultRunnerTest(unittest.TestCase):
    def test_default_runner_runs_a_real_command(self):
        from hitl.detector import _default_runner

        rc, out = _default_runner(
            [sys.executable, "-c", "print('hitl-runner-probe')"])
        self.assertEqual(rc, 0)
        self.assertIn("hitl-runner-probe", out)


class DefaultPathsTest(unittest.TestCase):
    def test_no_workspace_resolves_through_the_repo_resolver_imported_at_the_call(self):
        """The resolver is imported only when no workspace is given, so a vendored copy never needs it."""
        import types
        from hitl import manager, replies
        ws = Path(tempfile.mkdtemp(prefix="hitl-ws-"))
        fake = types.ModuleType("workspace_default")
        fake.resolve_workspace = lambda *a, **kw: ws
        with mock.patch.dict(sys.modules, {"workspace_default": fake}):
            self.assertEqual(manager.default_store(), ws / "state" / "hitl" / "requirements")
            self.assertEqual(replies.actions_dir(), ws / "state" / "hitl" / "actions")
        self.assertEqual(manager.default_store(ws / "x"), ws / "x" / "state" / "hitl" / "requirements")


if __name__ == "__main__":
    unittest.main()
