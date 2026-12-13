#!/usr/bin/env python3
"""skills/commitments: the owner's deferred asks are kept until done, and every answer to an
owner message records whether it made one.

Covers the store round trip (add/list/done/drop) and concurrent writers through the production
writer, each trigger kind with an injected gh/clock/room reader/workspace/HTTP probe, `due` messaging a
holder once (overlapping passes, a pass that died mid-send) and surfacing an overdue row once,
private-source rows keeping their quote and link out of the room, rows held while the room is unreachable, and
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
from contextlib import redirect_stderr, redirect_stdout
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


def hooks(env=None, room=None, notified=None, surfaced=None, outcome="sent", ws=None, wall=None):
    def send(log):
        return lambda rec, room: (log.append(rec["id"]) if log is not None else None) or outcome
    return commitments.Hooks(
        env=env or triggers.Env(run=lambda argv, timeout=60: (1, ""), now=lambda: T0, read_room=lambda r: [],
                                workspace=lambda: ws),
        room=room or FakeRoom(), host=lambda: "host-a", notify_holder=send(notified),
        surface_owner=send(surfaced), wall=wall or (lambda: 1000.0))


FIRE = "check:file_exists flags/fire"
HOLD = "check:file_exists flags/hold"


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

    def add(self, trigger="pr:acme/widget#42:deployed", *extra, h=None, shared=True):
        if shared:
            (self.ws / "tasks" / "task-chat-1.txt").write_text("id: task-chat-1\nchannel_id: !agents:hs\ntask: hi\n")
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
                     "reply:general/someone", "check:", "check:true", "check:file_exists /etc/hosts",
                     "check:file_exists ../x", "check:url_status https://example.test 200",
                     "check:rm -rf /"):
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
                                "--trigger", "time:2027-01-01T00:00:00Z"], env=env, stdout=subprocess.DEVNULL,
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

    def test_check_predicates(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            self.assertFalse(self.fired("check:file_exists out/report.md", workspace=lambda: ws))
            (ws / "out").mkdir()
            (ws / "out" / "report.md").write_text("x")
            self.assertTrue(self.fired("check:file_exists out/report.md", workspace=lambda: ws))


class Due(_Ws):
    def env(self):
        return triggers.Env(now=lambda: T0, workspace=lambda: self.ws)

    def fire_flag(self):
        (self.ws / "flags").mkdir(exist_ok=True)
        (self.ws / "flags" / "fire").write_text("x")

    def test_fired_row_turns_due_and_its_holder_is_told_once(self):
        a, b = self.add(FIRE), self.add(HOLD)
        self.fire_flag()
        notified = []
        for _ in range(3):
            out = commitments.due(self.ws, hooks(env=self.env(), notified=notified))
        self.assertEqual(notified, [a])
        self.assertEqual([r["id"] for r in out["due"]], [a])
        self.assertEqual((self.rec(a)["status"], self.rec(b)["status"]), ("due", "open"))
        self.assertTrue(self.rec(a)["fired_at"])

    def test_a_not_sent_message_is_retried(self):
        a = self.add(FIRE)
        self.fire_flag()
        commitments.due(self.ws, hooks(env=self.env(), outcome="not_sent"))
        notified = []
        commitments.due(self.ws, hooks(env=self.env(), notified=notified))
        self.assertEqual(notified, [a])

    def test_two_overlapping_passes_send_once(self):
        a = self.add(FIRE)
        self.fire_flag()
        sends = []

        def first(rec, room):
            sends.append(("first", rec["id"]))
            commitments.due(self.ws, hooks(env=self.env(), notified=inner))
            return "sent"
        inner = []
        h = hooks(env=self.env())
        h.notify_holder = first
        commitments.due(self.ws, h)
        self.assertEqual((sends, inner), ([("first", a)], []))
        self.assertTrue(self.rec(a)["notified_at"])

    def test_a_pass_that_died_after_sending_is_not_repeated(self):
        a = self.add(FIRE)
        self.fire_flag()
        sends = []

        def crash(rec, room):
            sends.append(rec["id"])
            raise KeyboardInterrupt("killed after the send")
        h = hooks(env=self.env())
        h.notify_holder = crash
        with self.assertRaises(KeyboardInterrupt):
            commitments.due(self.ws, h)
        for wall in (1000.0 + 60, 1000.0 + commitments.LEASE_SEC + 1, 1000.0 + 10 * commitments.LEASE_SEC):
            out = commitments.due(self.ws, hooks(env=self.env(), notified=sends, wall=lambda w=wall: w))
        self.assertEqual(sends, [a])
        self.assertTrue(self.rec(a)["notified_at_uncertain"])
        self.assertEqual([r["id"] for r in out["due"]], [a])

    def test_a_restart_after_a_recorded_send_does_not_repeat(self):
        a = self.add(FIRE)
        self.fire_flag()
        sends = []
        commitments.due(self.ws, hooks(env=self.env(), notified=sends))
        commitments.due(self.ws, hooks(env=self.env(), notified=sends, wall=lambda: 1e9))
        self.assertEqual(sends, [a])

    def test_a_row_closed_between_the_scan_and_the_claim_is_not_sent(self):
        a, b = self.add(FIRE), self.add(FIRE)
        late1 = self.add(HOLD, "--deadline", (T0 - timedelta(hours=1)).isoformat())
        late2 = self.add(HOLD, "--deadline", (T0 - timedelta(hours=1)).isoformat())
        self.fire_flag()
        notified, surfaced = [], []

        def notify(rec, room):
            notified.append(rec["id"])
            store.close(self.ws, b, "done")
            return "sent"

        def surface(rec, room):
            surfaced.append(rec["id"])
            store.close(self.ws, late2, "dropped", "called off")
            return "sent"
        h = hooks(env=self.env())
        h.notify_holder, h.surface_owner = notify, surface
        commitments.due(self.ws, h)
        self.assertEqual((notified, surfaced), ([a], [late1]))
        self.assertFalse(self.rec(b).get("notified_at"))
        self.assertFalse(self.rec(late2).get("surfaced_at"))

    def test_overdue_is_surfaced_to_the_owner_once(self):
        late = self.add(HOLD, "--deadline", (T0 - timedelta(hours=1)).isoformat())
        self.add(HOLD, "--deadline", (T0 + timedelta(hours=1)).isoformat())
        done = self.add(HOLD, "--deadline", (T0 - timedelta(hours=1)).isoformat())
        self.cli("done", done)
        surfaced = []
        for _ in range(3):
            commitments.due(self.ws, hooks(env=self.env(), surfaced=surfaced))
        self.assertEqual(surfaced, [late])

    def test_cli_prints_holder_and_action(self):
        a = self.add(FIRE)
        self.fire_flag()
        rc, out = self.cli("due", h=hooks(env=self.env()))
        self.assertEqual((rc, out), (0, f"{a}\t@agent:hs\tshare it with the three testers\n"))


class Privacy(_Ws):
    def sent(self, room):
        return json.dumps(room.rows)

    def test_a_private_source_files_only_shareable_fields(self):
        room = FakeRoom()
        (self.ws / "tasks" / "task-chat-1.txt").write_text("id: task-chat-1\nchannel_id: !dm:hs\ntask: hi\n")
        a = self.add(FIRE, "--summary", "share a feature with testers once it ships", "--link",
                     "https://chat.example/m/1", h=hooks(room=room), shared=False)
        self.assertEqual(self.rec(a)["source_audience"], "room:!dm:hs")
        sent = self.sent(room)
        for secret in ("once it's live, share it with the three testers", "https://chat.example/m/1",
                       "the three testers\""):
            self.assertNotIn(secret, sent)
        row = room.rows[store.row_id(a)]
        self.assertEqual(row["name"], "share a feature with testers once it ships")
        self.assertNotIn("quote", row)
        self.assertNotIn("link", row)
        self.assertNotIn("trigger", row)
        self.assertEqual(row["trigger_kind"], "check")

    def test_a_private_source_without_a_summary_stays_local(self):
        room = FakeRoom()
        a = self.add(FIRE, "--link", "https://chat.example/m/1", h=hooks(room=room), shared=False)
        self.assertEqual(self.rec(a)["source_audience"], "private")
        self.assertEqual(room.rows, {})
        self.cli("done", a, h=hooks(room=room))
        self.assertEqual(room.rows, {})

    def test_the_holder_message_for_a_private_row_names_no_action(self):
        a = self.add(FIRE, "--summary", "a shareable line", shared=False)
        rec = self.rec(a)
        self.assertEqual(commitments.describe(rec, "!agents:hs"), "a shareable line")
        self.assertNotIn("testers", commitments.describe(rec, "!agents:hs"))

    def test_a_row_from_the_commitments_room_is_filed_whole(self):
        room = FakeRoom()
        a = self.add(FIRE, "--link", "https://chat.example/m/1", h=hooks(room=room))
        row = room.rows[store.row_id(a)]
        self.assertEqual((row["quote"], row["link"]), (ADD[3], "https://chat.example/m/1"))

    def test_a_supplied_origin_cannot_widen_the_audience(self):
        room = FakeRoom()
        (self.ws / "tasks" / "task-chat-1.txt").write_text("id: task-chat-1\nchannel_id: !dm:hs\ntask: hi\n")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.cli("add", *ADD, "--trigger", FIRE, "--source-room", "!agents:hs", h=hooks(room=room))
        with self.assertRaises(TypeError):
            store.add(self.ws, asked_by="o", quote="q", holder="h", trigger=FIRE, action="x",
                      from_task="task-chat-1", source_room="!agents:hs")
        a = self.add(FIRE, "--link", "https://chat.example/m/1", h=hooks(room=room), shared=False)
        self.assertEqual(self.rec(a)["source_audience"], "room:!dm:hs")
        self.assertEqual(room.rows, {})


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
        self.assertIn("is not true", self.check(p, "x\ncommitment: none\n")[0])
        b = self.add()
        self.assertIn(f"not named: {b}", self.check(p, f"x\ncommitment: {a}\n")[0])
        self.assertEqual(self.check(p, f"x\ncommitment: {a}\ncommitment: {b}\n"), ("", "x\n"))
        self.assertIn("not recorded from this task", self.check(self.task("task-2"), f"x\ncommitment: {a}\n")[0])
        self.assertIn("not recorded from this task", self.check(p, f"x\ncommitment: {a}\ncommitment: {b}\ncommitment: cm-00000000\n")[0])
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
