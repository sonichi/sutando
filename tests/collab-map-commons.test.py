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
    {"id": "r4", "cells": {"name": cell("No Route Yet"), "p1": cell("noroute"), "p2": cell("o1", "person"),
                           "p8": cell("@noroute:example.org")}},
    {"id": "r5", "cells": {"name": cell("Rui's agent"), "p1": cell("rui-agent"), "p2": cell("o2", "agent"),
                           "p8": cell("@agent-rui:example.org"), "p4": cell("!triage:example.org")}},
]


class Fake:
    """Answers room-ops `action read|execute` like the real command's JSON."""

    def __init__(self, rows=ROWS, page=2, fail=False, conflicts=0, deny=False, version=7):
        self.rows, self.page, self.fail, self.conflicts, self.calls = rows, page, fail, conflicts, []
        self.deny, self.version = deny, version

    def __call__(self, argv, **_):
        verb, room, action = argv[3], argv[4], argv[5]
        args = json.loads(argv[argv.index("--args") + 1])
        self.calls.append((verb, room, action, args, argv[argv.index("--args") + 2:]))
        if self.deny:
            out = {"ok": False, "state": "refused", "code": "FORBIDDEN", "reason": "not a member"}
        elif self.fail:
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
            self.version = (self.version or 0) + 1
            out = {"ok": False, "state": "refused", "code": "VERSION_CONFLICT", "reason": "changed"}
        else:
            out = {"ok": True, "state": "done", "result": {"rows": [args.get("row", "new")], "link": None}}
        return types.SimpleNamespace(stdout=json.dumps(out), returncode=0)


class Read(unittest.TestCase):
    def test_pages_and_maps_columns_by_name(self):
        rows, version = cm.fetch(Path("/nonexistent"), "!map:example.org", "dmap", Fake())
        self.assertEqual(version, 7)
        self.assertEqual([r["_row"] for r in rows], ["r1", "r2", "r3", "r4", "r5"])
        self.assertEqual(rows[0]["Kind"], "person")
        self.assertIs(rows[0]["Code-owner approval"], True)

    def test_roster_shape(self):
        roster = cm.to_roster(cm.fetch(Path("/x"), "!m:e", "d", Fake())[0])
        rui = roster["rui"]
        self.assertEqual((rui["stand"], rui["room"], rui["human"], rui["gh"]),
                         ("@agent-rui:example.org", "!triage:example.org", "@rui:example.org", "john-the-dev"))
        self.assertEqual(rui["identity_caveat"], "shared login: check the sign-off line")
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
        self.legacy_file = self.ws / "legacy.json"
        # A host roster that would grant more than the map: a route for a refused person and a
        # key the map no longer has.
        self.legacy_file.write_text(json.dumps({
            "quiet": {"stand": "@quiet-agent:example.org", "room": "!triage:example.org"},
            "noroute": {"stand": "@noroute-agent:example.org", "room": "!triage:example.org"},
            "gone": {"stand": "@gone-agent:example.org", "room": "!triage:example.org"}}))
        self.legacy = [("host-a", self.legacy_file)]

    def tearDown(self):
        self.tmp.cleanup()

    def sources(self, fake, purpose="send", env=ON):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            src = cm.roster_sources(self.ws, self.legacy, purpose=purpose, environ=env, runner=fake)
        return src, err.getvalue()

    def resolve(self, src, names):
        spec = importlib.util.spec_from_file_location("_nr_src", SCRIPTS / "notify_reviewers.py")
        nr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(nr)
        from roster_union import roster_union
        with contextlib.redirect_stderr(io.StringIO()):
            return nr.resolve(names, roster_union(src, nr.SUPPORTED_ROUTES))

    def test_off_returns_legacy_unchanged(self):
        self.assertEqual(self.sources(Fake(), env=OFF)[0], self.legacy)

    def test_reachable_map_is_the_only_source(self):
        src, _ = self.sources(Fake())
        self.assertEqual([label for label, _ in src], ["commons"])
        cached = json.loads(src[0][1].read_text())
        self.assertEqual((cached["_map"]["room"], cached["_map"]["database"], cached["_map"]["actor"]),
                         ("!map:example.org", "dmap", "core"))
        self.assertIn("rui", cached)

    def test_outage_uses_only_the_cache_never_the_host_rosters(self):
        self.sources(Fake())
        src, err = self.sources(Fake(fail=True))
        self.assertEqual([label for label, _ in src], ["commons-cache"])
        self.assertIn("answering from this host's cached read", err)

    def test_outage_keeps_a_map_refusal_a_refusal(self):
        """Probe 1a: a person row with no route stays refused (3) during an outage."""
        up, _ = self.sources(Fake())
        self.assertEqual(self.resolve(up, ["noroute"])[1], 3)
        self.assertEqual(self.resolve(self.sources(Fake(fail=True))[0], ["noroute"])[1], 3)
        self.assertEqual(self.resolve(self.sources(Fake(fail=True))[0], ["quiet"])[1], 3)

    def test_outage_keeps_a_dropped_key_unknown(self):
        """Probe 1b: a key the map does not have stays unknown (2) during an outage."""
        self.sources(Fake())
        self.assertEqual(self.resolve(self.sources(Fake(fail=True))[0], ["gone"])[1], 2)

    def test_fresh_read_answers_when_its_cache_cannot_be_saved(self):
        self.sources(Fake())
        fresh = [dict(ROWS[0], cells={**ROWS[0]["cells"], "p3": cell("do not route: withdrawn")})] + ROWS[1:]
        from unittest import mock
        with mock.patch.object(cm, "write_cache", side_effect=OSError("disk full")):
            src, err = self.sources(Fake(rows=fresh))
        self.assertEqual([label for label, _ in src], ["commons"])
        self.assertEqual(json.loads(src[0][1].read_text())["rui"]["refusal_basis"], "withdrawn")
        self.assertIn("could not be saved", err)
        src[0][1].unlink()

    def test_outage_without_cache_refuses_a_send(self):
        with self.assertRaises(cm.MapRefused):
            self.sources(Fake(fail=True))

    def test_outage_without_cache_lookup_shows_legacy_unverified(self):
        src, err = self.sources(Fake(fail=True), purpose="lookup")
        self.assertEqual(src, self.legacy)
        self.assertIn("UNVERIFIED", err)

    def test_access_denial_never_uses_the_cache(self):
        self.sources(Fake())
        with self.assertRaises(cm.MapRefused) as ctx:
            self.sources(Fake(deny=True), purpose="lookup")
        self.assertIn("refused this agent", str(ctx.exception))

    def test_unknown_failure_is_a_refusal_not_an_outage(self):
        """Re-review minor: a failure that is not a known outage (a deleted database) keeps the cache shut."""
        self.sources(Fake())
        def deleted(argv, **_):
            return types.SimpleNamespace(stdout=json.dumps(
                {"ok": False, "state": "failed", "code": "DATABASE_NOT_FOUND", "reason": "no such database"}))
        with self.assertRaises(cm.MapRefused):
            self.sources(deleted, purpose="lookup")

    def test_switched_map_never_answers_from_the_old_cache(self):
        """Probe 2: the old map's cache is not this map's."""
        self.sources(Fake())
        with self.assertRaises(cm.MapRefused):
            self.sources(Fake(fail=True), env={**ON, cm.DB_KEY: "db:dother"})

    def test_other_agent_never_answers_from_this_agents_cache(self):
        self.sources(Fake())
        with self.assertRaises(cm.MapRefused):
            self.sources(Fake(fail=True), env={**ON, cm.WORKER_ENV: "worker-2"})

    def test_cache_past_its_age_limit_is_absent(self):
        self.sources(Fake())
        p = cm.cache_path(self.ws, "!map:example.org", "dmap", "core")
        data = json.loads(p.read_text())
        data["_map"]["fetched_at"] = "2020-01-01T00:00:00+00:00"
        p.write_text(json.dumps(data))
        with self.assertRaises(cm.MapRefused) as ctx:
            self.sources(Fake(fail=True))
        self.assertIn("old (limit 24h)", str(ctx.exception))

    def test_tampered_cache_naming_another_map_is_absent(self):
        self.sources(Fake())
        p = cm.cache_path(self.ws, "!map:example.org", "dmap", "core")
        data = json.loads(p.read_text())
        data["_map"]["database"] = "dother"
        p.write_text(json.dumps(data))
        with self.assertRaises(cm.MapRefused):
            self.sources(Fake(fail=True))


class RowShape(unittest.TestCase):
    def row(self, **cells):
        return {"_row": "x", "Name": "N", "Key": "k", **cells}

    def test_person_notify_via_own_id_is_refused(self):
        """Probe 3: a person's own id in Notify via must not become a route."""
        r = cm.to_roster([self.row(Kind="person", **{"Matrix ID": "@p:e.org", "Notify via": "@p:e.org"})])
        self.assertNotIn("stand", r["k"])
        self.assertIn("not a map row with Kind agent", r["k"]["refusal_basis"])

    def test_person_notify_via_another_person_is_refused(self):
        rows = [self.row(Kind="person", **{"Matrix ID": "@p:e.org", "Notify via": "@q:e.org"}),
                {"_row": "y", "Name": "Q", "Key": "q", "Kind": "person", "Matrix ID": "@q:e.org"}]
        self.assertNotIn("stand", cm.to_roster(rows)["k"])

    def test_person_notify_via_unknown_id_is_refused(self):
        """Re-review probe a: a human with no row in the map is not a route."""
        r = cm.to_roster([self.row(Kind="person", **{"Matrix ID": "@p:e.org", "Notify via": "@stranger:e.org"})])
        self.assertNotIn("stand", r["k"])

    def test_notify_via_a_row_with_no_kind_is_refused(self):
        """Re-review probe b: a target row whose Kind is unset is not an agent."""
        rows = [self.row(Kind="person", **{"Matrix ID": "@p:e.org", "Notify via": "@x:e.org"}),
                {"_row": "y", "Name": "X", "Key": "x", "Matrix ID": "@x:e.org"}]
        self.assertNotIn("stand", cm.to_roster(rows)["k"])

    def test_agent_row_notify_via_a_person_is_refused(self):
        """Re-review probe c: an agent row cannot route to a person either."""
        rows = [self.row(Kind="agent", **{"Matrix ID": "@a.agent:e.org", "Notify via": "@p:e.org"}),
                {"_row": "y", "Name": "P", "Key": "p", "Kind": "person", "Matrix ID": "@p:e.org"}]
        self.assertNotIn("stand", cm.to_roster(rows)["k"])

    def test_agent_row_notify_via_an_unknown_id_is_refused(self):
        r = cm.to_roster([self.row(Kind="agent", **{"Matrix ID": "@a.agent:e.org", "Notify via": "@b.agent:e.org"})])
        self.assertNotIn("stand", r["k"])

    def test_person_routes_through_an_agent_row(self):
        rows = [self.row(Kind="person", **{"Matrix ID": "@p:e.org", "Notify via": "@a.agent:e.org"}),
                {"_row": "y", "Name": "A", "Key": "a", "Kind": "agent", "Matrix ID": "@a.agent:e.org"}]
        self.assertEqual(cm.to_roster(rows)["k"]["stand"], "@a.agent:e.org")

    def test_keys_that_differ_only_in_case_are_one_key(self):
        rows = [self.row(Key="Rui", Kind="agent", **{"Matrix ID": "@a1.agent:e.org"}),
                {"_row": "y", "Name": "O", "Key": "rui", "Kind": "agent", "Matrix ID": "@a2.agent:e.org"}]
        r = cm.to_roster(rows)
        self.assertEqual(list(r), ["rui"])
        self.assertIn("claimed by 2 map rows", r["rui"]["refusal_basis"])

    def test_duplicate_key_refuses_instead_of_last_wins(self):
        """Probe 5: two rows claiming one key refuse."""
        rows = [self.row(Kind="agent", **{"Matrix ID": "@a1.agent:e.org"}),
                {"_row": "y", "Name": "Other", "Key": "z, k", "Kind": "agent", "Matrix ID": "@a2.agent:e.org"}]
        r = cm.to_roster(rows)
        self.assertNotIn("stand", r["k"])
        self.assertIn("claimed by 2 map rows", r["k"]["refusal_basis"])
        self.assertEqual(r["z"]["stand"], "@a2.agent:e.org")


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
            cm.record(self.ws, "rui", {"Kind": "agent"}, no_task=True, environ=ON, runner=Fake())
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Mentions": "works"}, environ=ON, runner=Fake())

    def test_record_matches_a_key_that_differs_only_in_case(self):
        fake = Fake()
        cm.record(self.ws, "JOHN-the-Dev", {"Mentions": "works"}, no_task=True, environ=ON, runner=fake)
        self.assertEqual(self.mutations(fake)[0][3]["row"], "r1")

    def test_unversioned_read_sends_no_write(self):
        """Probe 4: no database version means no execute call at all."""
        fake = Fake(version=None)
        with self.assertRaises(cm.MapUnavailable):
            cm.record(self.ws, "rui", {"Mentions": "works"}, no_task=True, environ=ON, runner=fake)
        self.assertEqual(self.mutations(fake), [])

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

    def test_kind_is_not_written_to_a_reassigned_row(self):
        """A row whose Matrix ID changed between the classification read and the write is left alone."""
        self.envelope("verified", {"room_agent_members": "@rui:example.org", "room_members": "@rui:example.org"})
        fake = Fake()
        reads = []
        real = fake.__call__

        def shifting(argv, **kw):
            if cm.QUERY in argv:
                reads.append(1)
                if len(reads) > 1:
                    fake.rows = [dict(ROWS[0], cells={**ROWS[0]["cells"], "p8": cell("@someone-else:example.org")})] + ROWS[1:]
            return real(argv, **kw)
        with self.assertRaises(LookupError):
            cm.observe(self.ws, self.task, environ=ON, runner=shifting)
        self.assertEqual(self.mutations_values(fake), [])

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
