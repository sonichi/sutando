#!/usr/bin/env python3
"""The shared Collaboration map: the Commons database is read first, the host rosters only behind it.

The room transport is faked at the subprocess boundary (the room-ops command), so these run with
no credential and no network and pin what each Action is sent.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "collaboration-intelligence" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import collab_map as cm  # noqa: E402

ON = {cm.ROOM_KEY: "!map:example.org", cm.DB_KEY: "db:dmap"}
OFF = {}
PROPS = [{"id": "name", "name": "Name"}, {"id": "p1", "name": "Key"}, {"id": "p2", "name": "Kind"},
         {"id": "p3", "name": "Notify via"}, {"id": "p4", "name": "Reachable in"},
         {"id": "p5", "name": "GitHub"}, {"id": "p6", "name": "Caveat"}, {"id": "p7", "name": "Mentions"},
         {"id": "p8", "name": "Matrix ID"}, {"id": "p9", "name": "Code-owner approval"}]


def cell(v, display=None):
    return {"value": v, "display": v if display is None else display, "truncated": False}


ROWS = [
    {"id": "r1", "cells": {"name": cell("Rui Wang"), "p1": cell("rui, john-the-dev"),
                           "p2": cell("o1", "person"), "p3": cell("@agent-rui:example.org"),
                           "p4": cell("!triage:example.org"), "p5": cell("john-the-dev"),
                           "p6": cell("shared login: check the sign-off line"),
                           "p8": cell("@rui:example.org"), "p9": cell(True, "")}},
    {"id": "r2", "cells": {"name": cell("Bounced Bot"), "p1": cell("bb"), "p2": cell("o2", "agent"),
                           "p8": cell("@bb.agent:example.org"), "p4": cell("!triage:example.org"),
                           "p7": cell("o9", "bounced")}},
    {"id": "r3", "cells": {"name": cell("Quiet Person"), "p1": cell("quiet"), "p2": cell("o1", "person"),
                           "p3": cell("do not route: owner asked")}},
]


class Fake:
    """Answers room-ops `action read|execute` like the real command's JSON."""

    def __init__(self, rows=ROWS, page=2, fail=False, conflicts=0):
        self.rows, self.page, self.fail, self.conflicts, self.calls = rows, page, fail, conflicts, []
        self.version = 7

    def __call__(self, argv, **_):
        verb, room, action = argv[3], argv[4], argv[5]
        args = json.loads(argv[argv.index("--args") + 1])
        self.calls.append((verb, room, action, args, argv[argv.index("--args") + 2:]))
        if self.fail:
            out = {"ok": False, "state": "failed", "reason": "unreachable"}
        elif action == cm.QUERY:
            start = int(args.get("cursor") or 0)
            chunk = self.rows[start:start + self.page]
            more = start + self.page < len(self.rows)
            out = {"ok": True, "state": "done", "result": {
                "version": self.version, "database": {"id": "dmap", "props": PROPS},
                "props_truncated": False, "rows": chunk, "more": more,
                "next_cursor": str(start + self.page) if more else None}}
        elif self.conflicts:
            self.conflicts -= 1
            self.version += 1
            out = {"ok": False, "state": "refused", "code": "VERSION_CONFLICT", "reason": "changed"}
        else:
            out = {"ok": True, "state": "done", "result": {"rows": [args.get("row", "new")], "link": None}}
        return types.SimpleNamespace(stdout=json.dumps(out), returncode=0)


class Read(unittest.TestCase):
    def test_pages_and_maps_columns_by_name(self):
        rows, version = cm.fetch(Path("/nonexistent"), "!map:example.org", "dmap", Fake())
        self.assertEqual(version, 7)
        self.assertEqual([r["_row"] for r in rows], ["r1", "r2", "r3"])
        self.assertEqual(rows[0]["Kind"], "person")
        self.assertIs(rows[0]["Code-owner approval"], True)

    def test_roster_shape(self):
        roster = cm.to_roster(cm.fetch(Path("/x"), "!m:e", "d", Fake())[0])
        rui = roster["rui"]
        self.assertEqual((rui["stand"], rui["room"], rui["human"], rui["gh"]),
                         ("@agent-rui:example.org", "!triage:example.org", "@rui:example.org", "john-the-dev"))
        self.assertEqual(rui["identity_caveat"], "shared login: check the sign-off line")
        self.assertTrue(rui["code_owner_approval"])
        self.assertEqual(roster["john-the-dev"]["same_actor_as"], "rui")
        # An agent row with no Notify via is addressed at its own Matrix id.
        self.assertEqual(roster["bb"]["stand"], "@bb.agent:example.org")
        self.assertIs(roster["bb"]["allowlisted"], False)
        self.assertEqual(roster["quiet"]["refusal_basis"], "owner asked")
        self.assertNotIn("stand", roster["quiet"])

    def test_unavailable_is_raised_not_empty(self):
        with self.assertRaises(cm.MapUnavailable):
            cm.fetch(Path("/x"), "!m:e", "d", Fake(fail=True))


class Sources(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.legacy = [("host-a", self.ws / "legacy.json")]

    def tearDown(self):
        self.tmp.cleanup()

    def test_off_returns_legacy_unchanged(self):
        self.assertEqual(cm.roster_sources(self.ws, self.legacy, environ=OFF, runner=Fake()), self.legacy)

    def test_reachable_map_is_the_only_source(self):
        src = cm.roster_sources(self.ws, self.legacy, environ=ON, runner=Fake())
        self.assertEqual([label for label, _ in src], ["commons"])
        cached = json.loads(src[0][1].read_text())
        self.assertEqual(cached["_map"]["database"], "dmap")
        self.assertIn("rui", cached)

    def test_unreachable_uses_cache_then_legacy(self):
        cm.roster_sources(self.ws, self.legacy, environ=ON, runner=Fake())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            src = cm.roster_sources(self.ws, self.legacy, environ=ON, runner=Fake(fail=True))
        self.assertEqual([label for label, _ in src], ["commons-cache", "host-a"])
        self.assertIn("collaboration map unreachable", err.getvalue())

    def test_unreachable_without_cache_is_legacy(self):
        with contextlib.redirect_stderr(io.StringIO()):
            src = cm.roster_sources(self.ws, self.legacy, environ=ON, runner=Fake(fail=True))
        self.assertEqual(src, self.legacy)


class NotifyGates(unittest.TestCase):
    """notify_reviewers keeps its gates and prints the Caveat when the map is the roster."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("_nr_map", SCRIPTS / "notify_reviewers.py")
        self.nr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.nr)
        self.roster = cm.to_roster(cm.fetch(Path("/x"), "!m:e", "d", Fake())[0])

    def resolve(self, names):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            targets, rc = self.nr.resolve(names, self.roster)
        return targets, rc, err.getvalue()

    def test_caveat_printed_before_target(self):
        targets, rc, err = self.resolve(["rui"])
        self.assertEqual((rc, [t["stand"] for t in targets]), (0, ["@agent-rui:example.org"]))
        self.assertIn("IDENTITY CAVEAT 'rui': shared login", err)

    def test_alias_is_the_same_reviewer(self):
        targets, _, err = self.resolve(["rui", "john-the-dev"])
        self.assertEqual(len(targets), 1)
        self.assertIn("DUPLICATE 'john-the-dev'", err)

    def test_bounced_unknown_and_refusal_still_refused(self):
        self.assertEqual(self.resolve(["bb"])[1], 4)
        self.assertEqual(self.resolve(["nobody"])[1], 2)
        _, rc, err = self.resolve(["quiet"])
        self.assertEqual(rc, 3)
        self.assertIn("roster says: owner asked", err)


class Write(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def mutations(self, fake):
        return [c for c in fake.calls if c[2] == cm.MUTATE]

    def test_update_sends_only_named_cells_with_version(self):
        fake = Fake()
        cm.record(self.ws, "john-the-dev", {"Mentions": "works"}, no_task=True, environ=ON, runner=fake)
        (verb, room, _, args, extra), = self.mutations(fake)
        self.assertEqual((verb, room, extra), ("execute", "!map:example.org", ["--no-task"]))
        self.assertEqual(args, {"database": "dmap", "op": "update", "row": "r1",
                                "values": {"Mentions": "works"}, "if_version": 7})

    def test_version_conflict_rereads_and_retries_once(self):
        fake = Fake(conflicts=1)
        cm.record(self.ws, "rui", {"Observed": "2026-12-14"}, no_task=True, environ=ON, runner=fake)
        sent = self.mutations(fake)
        self.assertEqual([a["if_version"] for _, _, _, a, _ in sent], [7, 8])

    def test_refuses_bad_columns_and_missing_requester(self):
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Name": "x"}, no_task=True, environ=ON, runner=Fake())
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Kind": "robot"}, no_task=True, environ=ON, runner=Fake())
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Mentions": "works"}, environ=ON, runner=Fake())

    def test_unknown_key_adds_only_when_asked(self):
        with self.assertRaises(LookupError):
            cm.record(self.ws, "new-one", {"GitHub": "n1"}, no_task=True, environ=ON, runner=Fake())
        fake = Fake()
        cm.record(self.ws, "new-one", {"GitHub": "n1"}, no_task=True, add_name="New One", environ=ON, runner=fake)
        self.assertEqual(self.mutations(fake)[0][3]["rows"], [{"Name": "New One", "Key": "new-one", "GitHub": "n1"}])


class Observe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        (self.ws / "tasks").mkdir()
        self.task = self.ws / "tasks" / "task-1.txt"
        self.task.write_text("x")
        self.saved = sys.modules.get("task_envelope")

    def tearDown(self):
        if self.saved is not None:
            sys.modules["task_envelope"] = self.saved
        else:
            sys.modules.pop("task_envelope", None)
        self.tmp.cleanup()

    def envelope(self, verdict, headers):
        sys.modules["task_envelope"] = types.SimpleNamespace(
            verify_text=lambda *_: {"verdict": verdict},
            attested_task_headers=lambda *_: types.SimpleNamespace(headers=headers))

    def test_trusted_agent_list_corrects_kind(self):
        self.envelope("verified", {"room_agent_members": "@bb.agent:example.org, @rui:example.org",
                                   "room_members": "@rui:example.org, @bb.agent:example.org"})
        fake = Fake()
        done = cm.observe(self.ws, self.task, environ=ON, runner=fake)
        self.assertEqual(done, ["rui: Kind person -> agent"])
        self.assertEqual(self.mutations_values(fake), [{"Kind": "agent"}])

    def test_unverified_envelope_changes_nothing(self):
        self.envelope("unsigned", {"room_agent_members": "@rui:example.org"})
        fake = Fake()
        out = cm.observe(self.ws, self.task, environ=ON, runner=fake)
        self.assertIn("not verified", out[0])
        self.assertEqual(fake.calls, [])

    def test_truncated_members_prove_no_one_is_a_person(self):
        self.envelope("verified", {"room_agent_members": "",
                                   "room_members": "@bb.agent:example.org (+3 more)"})
        fake = Fake()
        self.assertEqual(cm.observe(self.ws, self.task, environ=ON, runner=fake), [])

    @staticmethod
    def mutations_values(fake):
        return [c[3]["values"] for c in fake.calls if c[2] == cm.MUTATE]


if __name__ == "__main__":
    unittest.main()
