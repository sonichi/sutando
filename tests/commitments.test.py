#!/usr/bin/env python3
"""skills/commitments: the owner's deferred asks are kept until done, and every answer to an
owner message records whether it made one.

Covers the store round trip (add/list/done/drop) and concurrent writers through the production
writer, each trigger kind with an injected gh/clock/command/room reader, `due` messaging a holder
once and surfacing an overdue row to the owner once, rows held while the room is unreachable, and
the result gate refusing and allowing through src/result_publish.py.

Run: python3 tests/commitments.test.py
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "commitments" / "scripts"
CLI = SCRIPTS / "commitments.py"
PUBLISH = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(SCRIPTS))

import commitments  # noqa: E402
import commitments_gate as gate  # noqa: E402

import commitments_store as store  # noqa: E402
import commitments_triggers as triggers  # noqa: E402

import result_publish  # noqa: E402

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
ADD = ["--asked-by", "@owner:hs", "--quote", "once it's live, share it with the three testers",
       "--holder", "@agent:hs", "--do", "share it with the three testers", "--from", "task-chat-1"]


class FakeRoom:
    def __init__(self, up=True):
        self.up, self.rows = up, {}

    def __call__(self, ws):
        return (self, "!agents:hs") if self.up else (None, "room offline")

    def add_row(self, schema, row, cells, body):
        if row in self.rows:
            return {"created": False}
        self.rows[row] = dict(cells)
        return {"created": True}

    def set_cells(self, schema, row, cells):
        self.rows[row].update(cells)


def hooks(env=None, room=None, notified=None, surfaced=None, reach=True):
    return commitments.Hooks(
        env=env or triggers.Env(run=lambda argv, timeout=60: (1, ""), now=lambda: T0, read_room=lambda r: []),
        room=room or FakeRoom(), host=lambda: "host-a",
        notify_holder=lambda rec, room: (notified.append(rec["id"]) if notified is not None else None) or reach,
        surface_owner=lambda rec: (surfaced.append(rec["id"]) if surfaced is not None else None) or reach)


class _Ws(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = Path(self._td.name)
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir()

    def tearDown(self):
        self._td.cleanup()

    def cli(self, *argv, h=None):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = commitments.main(list(argv), workspace=self.ws, hooks=h or hooks())
        return rc, out.getvalue()

    def add(self, trigger="pr:acme/widget#42:deployed", *extra, h=None):
        rc, out = self.cli("add", *ADD, "--trigger", trigger, *extra, h=h)
        self.assertEqual(rc, 0)
        return out.strip()

    def rec(self, cid):
        return next(r for r in store.read(self.ws) if r["id"] == cid)


class RoundTrip(_Ws):
    def test_add_list_done_drop(self):
        room = FakeRoom()
        a = self.add(h=hooks(room=room))
        self.assertRegex(a, r"^cm-[0-9a-f]{8}$")
        r = self.rec(a)
        for k in store.FIELDS:
            self.assertIn(k, r)
        self.assertEqual((r["status"], r["trigger_kind"], r["holder"], r["from_task"]),
                         ("open", "pr", "@agent:hs", "task-chat-1"))
        self.assertEqual(room.rows[store.row_id(a)]["status"], "open")
        b = self.add("time:2026-12-24T09:00:00+00:00")
        self.assertIn(a, self.cli("list", "--holder", "@agent:hs")[1])
        self.assertEqual(self.cli("list", "--holder", "@other:hs")[1], "")
        self.assertEqual(self.cli("done", a, h=hooks(room=room))[0], 0)
        self.assertEqual(room.rows[store.row_id(a)]["status"], "done")
        self.assertEqual(self.cli("drop", b, "--reason", "owner called it off")[0], 0)
        self.assertEqual((self.rec(a)["status"], self.rec(b)["status"]), ("done", "dropped"))
        self.assertTrue(self.rec(a)["done_at"])
        self.assertEqual(self.cli("list")[1], "")
        self.assertEqual(len(self.cli("list", "--all")[1].splitlines()), 2)

    def test_bad_input_writes_nothing(self):
        for trig in ("when it ships", "pr:acme/widget#42:live", "time:tomorrow", "time:2026-12-24T09:00",
                     "reply:general/someone", "check:"):
            self.assertEqual(self.cli("add", *ADD, "--trigger", trig)[0], 2, trig)
        self.assertEqual(self.cli("done", "cm-00000000")[0], 2)
        self.assertEqual(store.read(self.ws), [])

    def test_room_down_holds_rows_and_due_files_them(self):
        a = self.add(h=hooks(room=FakeRoom(up=False)))
        self.assertLess(self.rec(a)["synced_rev"], self.rec(a)["rev"])
        room = FakeRoom()
        out = commitments.due(self.ws, hooks(room=room))
        self.assertEqual(out["filed"], [a])
        self.assertIn(store.row_id(a), room.rows)
        self.assertEqual(self.rec(a)["synced_rev"], self.rec(a)["rev"])


class Concurrency(_Ws):
    def test_threads_through_the_production_writer(self):
        errs = []

        def go(i):
            try:
                store.add(self.ws, asked_by="o", quote="q", holder="h", trigger=f"time:2027-01-0{i % 9 + 1}T00:00:00Z",
                          action=f"a{i}", from_task="t")
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=go, args=(i,)) for i in range(40)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        recs = store.read(self.ws)
        self.assertEqual(sorted(r["action"] for r in recs), sorted(f"a{i}" for i in range(40)))
        self.assertEqual(len({r["id"] for r in recs}), 40)

    def test_processes_through_the_cli(self):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws))
        ps = [subprocess.Popen([sys.executable, str(CLI), "add", *ADD[:-4], "--do", f"p{i}", "--from", "t",
                                "--trigger", "check:true"], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL) for i in range(10)]
        self.assertEqual([p.wait(timeout=120) for p in ps], [0] * 10)
        self.assertEqual(sorted(r["action"] for r in store.read(self.ws)), sorted(f"p{i}" for i in range(10)))


class Triggers(unittest.TestCase):
    CREATED = "2026-12-01T00:00:00+00:00"

    def fired(self, spec, **env):
        return triggers.fired(triggers.parse(spec), self.CREATED, triggers.Env(**env))

    def gh(self, pr, runs=None):
        def run(argv, timeout=60):
            if argv[:3] == ["gh", "pr", "view"]:
                return 0, json.dumps(pr)
            if argv[:3] == ["gh", "run", "list"]:
                self.assertIn("abc123", argv)
                return 0, json.dumps(runs or [])
            return 1, ""
        return run

    def test_pr_merged_and_deployed(self):
        merged = {"mergedAt": "2026-12-02T00:00:00Z", "mergeCommit": {"oid": "abc123"}}
        self.assertFalse(self.fired("pr:acme/widget#42:merged", run=self.gh({"mergedAt": None})))
        self.assertTrue(self.fired("pr:acme/widget#42:merged", run=self.gh(merged)))
        self.assertFalse(self.fired("pr:acme/widget#42:deployed", run=self.gh(merged, [
            {"workflowName": "Deploy prod", "conclusion": "failure"}, {"workflowName": "CI", "conclusion": "success"}])))
        self.assertTrue(self.fired("pr:acme/widget#42:deployed", run=self.gh(merged, [
            {"workflowName": "Deploy prod", "conclusion": "success"}])))
        self.assertFalse(self.fired("pr:acme/widget#42:deployed:Release", run=self.gh(merged, [
            {"workflowName": "Deploy prod", "conclusion": "success"}])))
        with self.assertRaises(RuntimeError):
            self.fired("pr:acme/widget#42:merged", run=lambda argv, timeout=60: (1, ""))

    def test_time(self):
        spec = "time:2026-12-24T09:00:00+00:00"
        self.assertFalse(self.fired(spec, now=lambda: datetime(2026, 12, 24, 8, 59, tzinfo=timezone.utc)))
        self.assertTrue(self.fired(spec, now=lambda: datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)))

    def test_reply(self):
        after = int(datetime(2026, 12, 2, tzinfo=timezone.utc).timestamp() * 1000)
        before = int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp() * 1000)
        msgs = [{"sender": "@sam:hs", "ts": before}, {"sender": "@kim:hs", "ts": after, "in_reply_to": "$q1"}]
        rd = lambda room: msgs  # noqa: E731
        self.assertFalse(self.fired("reply:!room:hs/@sam:hs", read_room=rd))
        self.assertTrue(self.fired("reply:!room:hs/@kim:hs", read_room=rd))
        self.assertTrue(self.fired("reply:!room:hs/$q1", read_room=rd))
        self.assertFalse(self.fired("reply:!room:hs/$q2", read_room=rd))

    def test_check(self):
        seen = []
        self.assertTrue(self.fired("check:test -f /x", run=lambda argv, timeout=60: seen.append(argv) or (0, "")))
        self.assertEqual(seen, [["bash", "-c", "test -f /x"]])
        self.assertFalse(self.fired("check:false", run=lambda argv, timeout=60: (1, "")))


class Due(_Ws):
    def test_fired_row_turns_due_and_its_holder_is_told_once(self):
        a = self.add("check:true")
        b = self.add("check:false")
        notified = []
        env = triggers.Env(run=lambda argv, timeout=60: (0 if argv[-1] == "true" else 1, ""), now=lambda: T0)
        for _ in range(3):
            out = commitments.due(self.ws, hooks(env=env, notified=notified))
        self.assertEqual(notified, [a])
        self.assertEqual([r["id"] for r in out["due"]], [a])
        self.assertEqual((self.rec(a)["status"], self.rec(b)["status"]), ("due", "open"))
        self.assertTrue(self.rec(a)["fired_at"])

    def test_an_unreached_holder_is_retried(self):
        a = self.add("check:true")
        env = triggers.Env(run=lambda argv, timeout=60: (0, ""), now=lambda: T0)
        commitments.due(self.ws, hooks(env=env, reach=False))
        notified = []
        commitments.due(self.ws, hooks(env=env, notified=notified))
        self.assertEqual(notified, [a])

    def test_overdue_is_surfaced_to_the_owner_once(self):
        late = self.add("check:false", "--deadline", (T0 - timedelta(hours=1)).isoformat())
        self.add("check:false", "--deadline", (T0 + timedelta(hours=1)).isoformat())
        done = self.add("check:false", "--deadline", (T0 - timedelta(hours=1)).isoformat())
        self.cli("done", done)
        surfaced = []
        for _ in range(3):
            commitments.due(self.ws, hooks(surfaced=surfaced))
        self.assertEqual(surfaced, [late])

    def test_cli_prints_holder_and_action(self):
        a = self.add("check:true")
        env = triggers.Env(run=lambda argv, timeout=60: (0, ""), now=lambda: T0)
        rc, out = self.cli("due", h=hooks(env=env))
        self.assertEqual((rc, out), (0, f"{a}\t@agent:hs\tshare it with the three testers\n"))


class Gate(_Ws):
    OWNER = "id: {tid}\nsource: ag2space\nchannel_id: !dm:hs\naccess_tier: owner\ntask: hi\n"

    def task(self, tid, template=None):
        (self.ws / "tasks" / f"{tid}.txt").write_text((template or self.OWNER).format(tid=tid))
        return self.ws / "results" / f"{tid}.txt"

    def check(self, path, body):
        return gate.check(path, body, workspace=self.ws)

    def test_owner_message_needs_a_decision(self):
        p = self.task("task-1")
        refusal, _ = self.check(p, "Sure, will do.\n")
        self.assertIn("commitment: none", refusal)
        self.assertEqual(self.check(p, "Sure.\ncommitment: none\n"), ("", "Sure.\n"))

    def test_an_id_must_be_recorded_from_this_task(self):
        p = self.task("task-chat-1")
        a = self.add()
        self.assertEqual(self.check(p, f"Will share it once live.\ncommitment: {a}\n"), ("", "Will share it once live.\n"))
        self.assertIn("not a commitment recorded", self.check(self.task("task-2"), f"x\ncommitment: {a}\n")[0])
        self.assertIn("not a commitment recorded", self.check(p, "x\ncommitment: cm-00000000\n")[0])
        self.assertIn("beside", self.check(p, f"x\ncommitment: none\ncommitment: {a}\n")[0])

    def test_structured_exemptions(self):
        body = "hello\n"
        self.assertEqual(self.check(self.task("task-3", "id: {tid}\naccess_tier: team\ntask: hi\n"), body), ("", body))
        self.assertEqual(self.check(self.task("task-4", "id: {tid}\nsource: cron\ntask: hi\n"), body), ("", body))
        self.assertEqual(self.check(self.task("task-5", "id: {tid}\nhitl_click: true\ntask: hi\n"), body), ("", body))
        self.assertEqual(self.check(self.ws / "results" / "proactive-1.txt", body), ("", body))
        self.assertEqual(self.check(self.ws / "results" / "task-nofile.txt", body), ("", body))
        self.assertEqual(self.check(self.task("task-6"), "[deduped: task-7]\n"), ("", "[deduped: task-7]\n"))


class PublishThroughTheGate(_Ws):
    OWNER, task = Gate.OWNER, Gate.task

    def publish(self, path, body, *flags):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws))
        return subprocess.run([sys.executable, str(PUBLISH), *flags, str(path)], input=body, text=True,
                              capture_output=True, env=env)

    def test_refused_then_published_with_the_marker_removed(self):
        path = self.task("task-10")
        proc = self.publish(path, "Done.\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertFalse(path.exists())
        proc = self.publish(path, "Done.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), "Done.\n")

    def test_unrelated_results_unchanged(self):
        proc = self.publish(self.ws / "results" / "proactive-9.txt", "FYI: CI is green.\n")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual((self.ws / "results" / "proactive-9.txt").read_text(), "FYI: CI is green.\n")

    def test_a_gate_that_cannot_run_holds_the_body(self):
        broken = self.ws / "broken_gate.py"
        broken.write_text("def check(path, text):\n    raise RuntimeError('boom')\n")
        path = self.ws / "results" / "proactive-8.txt"
        proc = self.publish(path, "x\n", "--result-gate", str(broken))
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_UNAVAILABLE, proc.stderr)
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
