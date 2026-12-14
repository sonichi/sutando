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

    def sources(self, fake, purpose="send", env=ON, allow_cached=True):
        """Opted in by default, so the cache rules below are tested where a cache can answer at all."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            src = cm.roster_sources(self.ws, self.legacy, purpose=purpose, environ=env, runner=fake,
                                    allow_cached=allow_cached)
        return src, err.getvalue()

    def test_send_refuses_a_cached_only_map_by_default(self):
        self.sources(Fake())
        with self.assertRaises(cm.MapRefused) as ctx:
            self.sources(Fake(fail=True), allow_cached=False)
        self.assertIn("pass the explicit opt-in", str(ctx.exception))

    def test_send_opt_in_answers_from_the_cache_and_says_when(self):
        self.sources(Fake())
        src, _ = self.sources(Fake(fail=True))
        self.assertEqual([label for label, _ in src], ["commons-cache"])
        self.assertRegex(cm.cached_at(src), r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(cm.cached_at(self.sources(Fake())[0]), "")

    def test_lookup_answers_from_the_cache_without_opt_in(self):
        self.sources(Fake())
        src, _ = self.sources(Fake(fail=True), purpose="lookup", allow_cached=False)
        self.assertEqual([label for label, _ in src], ["commons-cache"])

    def test_cached_at_of_an_unreadable_cache(self):
        bad = self.ws / "bad.json"
        bad.write_text("x")
        self.assertEqual(cm.cached_at([("commons-cache", bad)]), "an unknown time")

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
        # In memory: no scratch file is left for anyone to clean up.
        self.assertEqual([label for label, _ in src], ["commons"])
        self.assertIsInstance(src[0][1], dict)
        self.assertEqual(src[0][1]["rui"]["refusal_basis"], "withdrawn")
        self.assertEqual(self.resolve(src, ["rui"])[1], 3)
        self.assertIn("could not be saved", err)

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


class Edges(unittest.TestCase):
    """The remaining branches: malformed answers, CLI, and both readers' refusal paths."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def answer(self, result):
        return lambda argv, **_: types.SimpleNamespace(stdout=json.dumps({"ok": True, "state": "done", "result": result}))

    def test_fetch_refuses_paged_columns_and_endless_rows(self):
        with self.assertRaises(cm.MapUnavailable):
            cm.fetch(self.ws, "!m:e", "d", self.answer({"props_truncated": True}))
        endless = self.answer({"version": 1, "database": {"props": PROPS}, "rows": ["junk"],
                               "more": True, "next_cursor": "1"})
        from unittest import mock
        with mock.patch.object(cm, "MAX_PAGES", 2), self.assertRaises(cm.MapUnavailable):
            cm.fetch(self.ws, "!m:e", "d", endless)

    def test_keys_fall_back_to_the_name(self):
        self.assertEqual(cm.keys_of({"Name": "Ada Lovelace"}), ["ada-lovelace"])
        self.assertEqual(cm.keys_of({}), [])

    def test_discord_room_and_id(self):
        r = cm.to_roster([{"Name": "D", "Key": "d", "Kind": "agent", "Reachable in": "123", "Discord": "456"}])
        self.assertEqual((r["d"]["home_channel"], r["d"]["discord_id"]), ("123", "456"))

    def test_max_age_ignores_a_malformed_value(self):
        self.assertEqual(cm.max_age_hours({cm.MAX_AGE_KEY: "soon"}), cm.DEFAULT_MAX_AGE_HOURS)
        self.assertEqual(cm.max_age_hours({cm.MAX_AGE_KEY: "2"}), 2.0)

    def test_unreadable_cache_is_absent(self):
        p = cm.cache_path(self.ws, "!m:e", "d", "core")
        p.parent.mkdir(parents=True)
        p.write_text("not json")
        self.assertEqual(cm.valid_cache(self.ws, "!m:e", "d", "core", 24)[1], "the cached read is unreadable")

    def test_record_refusals(self):
        with self.assertRaises(cm.MapUnavailable):
            cm.record(self.ws, "rui", {"Mentions": "works"}, no_task=True, environ=OFF, runner=Fake())
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Kind": "robot"}, no_task=True, environ=ON, runner=Fake(),
                      _kind_from_observe=True)
        with self.assertRaises(ValueError):
            cm.record(self.ws, "rui", {"Mentions": "maybe"}, no_task=True, environ=ON, runner=Fake())
        dup = Fake(rows=ROWS + [dict(ROWS[1], id="r9")])
        with self.assertRaises(LookupError):
            cm.record(self.ws, "bb", {"Mentions": "works"}, no_task=True, environ=ON, runner=dup)
        with self.assertRaises(cm.MapUnavailable):
            cm.record(self.ws, "rui", {"Mentions": "works"}, no_task=True, environ=ON, runner=Fake(conflicts=2))

    def test_record_checkbox_text_and_a_refused_write(self):
        fake = Fake()
        cm.record(self.ws, "rui", {"Code-owner approval": "yes"}, no_task=True, environ=ON, runner=fake)
        self.assertIs([c for c in fake.calls if c[2] == cm.MUTATE][0][3]["values"]["Code-owner approval"], True)

        def denied_write(argv, **kw):
            if cm.MUTATE in argv:
                return types.SimpleNamespace(stdout=json.dumps({"ok": False, "state": "refused", "code": "FORBIDDEN"}))
            return Fake()(argv, **kw)
        with self.assertRaises(cm.MapDenied):
            cm.record(self.ws, "rui", {"Mentions": "works"}, no_task=True, environ=ON, runner=denied_write)

    def test_a_landed_write_survives_a_failed_cache_refresh(self):
        reads = []

        def flaky(argv, **kw):
            if cm.QUERY in argv:
                reads.append(1)
                if len(reads) > 3:
                    return types.SimpleNamespace(stdout=json.dumps({"ok": False, "state": "failed", "reason": "timeout"}))
            return Fake()(argv, **kw)
        res = cm.record(self.ws, "rui", {"Mentions": "works"}, no_task=True, environ=ON, runner=flaky)
        self.assertEqual(res["rows"], ["r1"])

    def test_observe_without_agent_list_or_map(self):
        task = self.ws / "task-1.txt"
        task.write_text("x")
        saved = sys.modules.get("task_envelope")
        sys.modules["task_envelope"] = types.SimpleNamespace(
            verify_text=lambda *_: {"verdict": "verified"},
            attested_task_headers=lambda *_: types.SimpleNamespace(headers={"room_agent_members": "@a.agent:e.org"}))
        try:
            self.assertIn("the map is off", cm.observe(self.ws, task, environ=OFF, runner=Fake())[0])
            sys.modules["task_envelope"].attested_task_headers = lambda *_: types.SimpleNamespace(headers={})
            self.assertIn("no room_agent_members", cm.observe(self.ws, task, environ=ON, runner=Fake())[0])
        finally:
            if saved is not None:
                sys.modules["task_envelope"] = saved
            else:
                sys.modules.pop("task_envelope", None)

    def test_cli(self):
        import os
        from unittest import mock

        real, fake = cm._action, Fake()

        def run(argv, env):
            out, err = io.StringIO(), io.StringIO()
            clean = {k: v for k, v in os.environ.items() if k not in (cm.ROOM_KEY, cm.DB_KEY)}
            with mock.patch.object(cm, "_workspace", return_value=self.ws), \
                    mock.patch.dict(os.environ, {**clean, **env}, clear=True), \
                    mock.patch.object(cm, "_action", lambda w, v, r, a, args, _runner, extra=(): real(
                        w, v, r, a, args, fake, extra)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cm.main(argv)
            return rc, out.getvalue(), err.getvalue()
        self.assertIn("the map is off", run(["show"], OFF)[1])
        self.assertIn("rui, john-the-dev", run(["show"], ON)[1])
        self.assertEqual(json.loads(run(["show", "--json"], ON)[1])["version"], 7)
        rc, out, _ = run(["record", "rui", "--set", "Mentions=works", "--no-task"], ON)
        self.assertEqual((rc, json.loads(out)["rows"]), (0, ["r1"]))
        rc, _, err = run(["record", "rui", "--set", "Name=x", "--no-task"], ON)
        self.assertEqual(rc, 1)
        self.assertIn("not a writable column", err)
        task = self.ws / "task-1.txt"
        task.write_text("x")
        with mock.patch.object(cm, "observe", return_value=["done line"]):
            self.assertIn("done line", run(["observe", "--task-file", str(task)], ON)[1])
        self.assertTrue(str(cm._workspace()))


class Readers(unittest.TestCase):
    """lookup.py and notify_reviewers.py refuse, and print the caveat, through the map."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, name):
        spec = importlib.util.spec_from_file_location(f"_{name}_r", SCRIPTS / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_notify_reviewers_sends_nothing_when_the_map_refuses(self):
        from unittest import mock
        nr = self.load("notify_reviewers")
        boom = mock.Mock(side_effect=cm.MapRefused("unreachable and no cache"))
        with mock.patch.dict("os.environ", {}, clear=False), mock.patch.object(nr, "roster_paths", return_value=[]), \
                mock.patch.object(cm, "roster_sources", boom):
            import os
            os.environ.pop("SUTANDO_SCI_ROSTER", None)
            with self.assertRaises(SystemExit) as ctx:
                nr.load_roster()
        self.assertIn("Nothing was sent (opt-in: --allow-cached-map)", str(ctx.exception))

    def cached_and_live(self):
        cache = self.ws / "c.json"
        cache.write_text(json.dumps({"_map": {"fetched_at": "2026-12-14T00:00:00+00:00"},
                                     "rui": {"stand": "@cached-agent:e.org", "room": "!r:e.org"}}))
        live = {"rui": {"stand": "@live-agent:e.org", "room": "!r:e.org"}}
        return [("commons-cache", cache)], [("commons", live)]

    def test_notify_reviewers_records_a_cached_route(self):
        import os
        from unittest import mock
        nr = self.load("notify_reviewers")
        cached, _ = self.cached_and_live()
        with mock.patch.object(nr, "roster_paths", return_value=[]), \
                mock.patch.object(cm, "roster_sources", return_value=cached) as rs:
            os.environ.pop("SUTANDO_SCI_ROSTER", None)
            bound = nr.bind_roster(True)
        self.assertIs(rs.call_args.kwargs["allow_cached"], True)
        self.assertEqual(bound.cached_at, "2026-12-14T00:00:00+00:00")
        with mock.patch.object(nr, "ledger_path", return_value=self.ws / "asks.jsonl"):
            nr.record_asks("https://github.com/o/r/pull/1", "rui", map_cached_at=bound.cached_at)
        row = json.loads((self.ws / "asks.jsonl").read_text())
        self.assertEqual(row["map_cached_at"], "2026-12-14T00:00:00+00:00")

    def test_a_later_live_read_never_relabels_cache_picked_targets(self):
        """Exact-head review probe: one send binds its roster once; a live read mid-flow
        can neither drop the cached label nor swap the targets under the gates."""
        import os
        from unittest import mock
        nr = self.load("notify_reviewers")
        cached, live = self.cached_and_live()
        out = io.StringIO()
        argv = ["notify_reviewers.py", "--reviewers", "rui", "--message", "please review",
                "--no-repo", "test", "--allow-cached-map"]
        with mock.patch.object(nr, "roster_paths", return_value=[]), \
                mock.patch.object(cm, "roster_sources", side_effect=[cached, live, live, live]) as rs, \
                mock.patch.object(nr, "ledger_path", return_value=self.ws / "asks.jsonl"), \
                mock.patch.object(nr, "_correlation", return_value=None), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            os.environ.pop("SUTANDO_SCI_ROSTER", None)
            nr.main()
        plan = out.getvalue()
        self.assertEqual(rs.call_count, 1)
        self.assertIn("@cached-agent:e.org", plan)
        self.assertNotIn("@live-agent:e.org", plan)
        self.assertIn("cached collaboration-map read of 2026-12-14T00:00:00+00:00", plan)

    def test_lookup_reports_a_refusal_and_prints_the_caveat(self):
        from unittest import mock
        lk = self.load("lookup")
        d = self.ws / "data" / "collaboration-intelligence"
        d.mkdir(parents=True)
        err = io.StringIO()
        with mock.patch.object(cm, "roster_sources", mock.Mock(side_effect=cm.MapRefused("denied"))), \
                contextlib.redirect_stderr(err):
            self.assertEqual(lk.load_roster(d), [])
        self.assertIn("collaboration map: denied", err.getvalue())
        roster = d / "reviewer-stands.json"
        roster.write_text(json.dumps({"rui": {"github": "john-the-dev", "stand": "@a.agent:e.org",
                                              "identity_caveat": "shared login"}}))
        out = io.StringIO()
        with mock.patch.object(lk, "store", return_value=d), mock.patch.object(sys, "argv", ["lookup", "rui"]), \
                mock.patch.object(cm, "roster_sources", lambda ws, paths, **_: paths), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            lk.main()
        self.assertIn("CAVEAT: shared login", out.getvalue())
        cache = self.ws / "c.json"
        cache.write_text(json.dumps({"_map": {"fetched_at": "2026-12-14T00:00:00+00:00"}, "rui": {}}))
        out = io.StringIO()
        with mock.patch.object(cm, "roster_sources", return_value=[("commons-cache", cache)]), \
                contextlib.redirect_stdout(out):
            lk.load_roster(d)
        self.assertIn("CACHED MAP READ from 2026-12-14T00:00:00+00:00", out.getvalue())


if __name__ == "__main__":
    unittest.main()
