#!/usr/bin/env python3
"""A limit redelivery reaches its own seat only, even when a folder switch races the routing commit.

`redeliver` samples the worker's folder state, then queues its wake through pool_ask and the real
pool_router. A switch that begins between the two must not hand the wake to the core: nothing is
published, the release stays owed, and once the switch settles the next tick wakes the seat itself
(its own inbox when it moved, its shared sentinel when the switch was abandoned).

Only the pane and supervision observations are stubbed; pool_ask, pool_router and connections run.

Run: python3 tests/skills/worker-pool/pool-redeliver-folder-switch.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO / "skills/worker-pool/scripts"), str(REPO / "src"), str(REPO / "packages/ag2-sparrow")]

import connections as C  # noqa: E402
import pool_remedy as rem  # noqa: E402

pa = rem._sibling("pool_ask")
pr, rt, sup, wi, ps, wc, pd = pa.pr, pa.rt, rem.sup, rem.wi, rem.ps, rem.wc, rem.pd
RELEASED = 5000.0
CORE_AGENT, WORKER_AGENT = "@core:srv.example", "@alpha-agent:srv.example"


def row(instance, **extra):
    return {"server": "srv.example", "instance": instance, "gateway_url": "https://chat.srv.example",
            "token_ref": f"AG2_REMOTE_TOKEN_{instance.upper().replace('-', '_')}", "primary": False,
            "added_by": "owner", "added_at": "2026-11-16T00:00:00Z", "verified": True,
            "server_source": "gateway", **extra}


class SwitchRace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "tasks").mkdir()
        self.wid = wi.new_worker_id()
        wi.create_worker(self.ws, runtime="claude", cwd=str(self.ws), host="h",
                         session_id="11111111-1111-4111-8111-111111111111",
                         tmux_socket="/recorded/app/run/tmux.sock", worker_id=self.wid)
        pr.register_worker(self.ws, self.wid, "alpha")
        self.record("")
        env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                           if k not in ("SUTANDO_INSTANCE_ID", "WORKER_POOL_SSPACE_HANDOFF")},
                              clear=True)
        env.start()
        self.addCleanup(env.stop)
        for target, kw in ((sup, dict(limit_released_at=lambda ws, w: RELEASED, is_paused=lambda ws, w: False,
                                      supervised_workers=lambda ws: {self.wid},
                                      work_outstanding=lambda ws, w: True,
                                      _open_tmux=lambda ws, w: ("/sock", "sess"),
                                      classify_pane_text=lambda *a, **k: ps.PANE_IDLE)),
                           (wc, dict(worker_runtime=lambda ws, w: "claude", capture=self.capture))):
            for name, fn in kw.items():
                p = mock.patch.object(target, name, side_effect=fn)
                p.start()
                self.addCleanup(p.stop)
        self.switch_on_capture = None

    def record(self, state):
        extra = {"dirs": state} if state else {}
        path = C.record_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": 1, "connections": [
            dict(row("srv-example", agent_mxid=CORE_AGENT), primary=True),
            row("srv-example-alpha", worker=self.wid, agent_mxid=WORKER_AGENT, **extra)]}))

    def capture(self, socket, session, runner):
        # After redeliver sampled the folder state, before its routing commit.
        if self.switch_on_capture:
            self.record(self.switch_on_capture)
            self.switch_on_capture = None
        return "❯ \n"

    def tick(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return rem.redeliver(self.ws, REPO, self.wid)

    def wake(self):
        return rem.redeliver_task_id(self.wid, RELEASED)

    def assert_core_never_got_it(self):
        tid = self.wake()
        self.assertFalse((self.ws / "tasks" / f"{tid}.txt").exists(), "the wake was published to the shared inbox")
        self.assertEqual(rt.holders(self.ws, tid), [], "a recipient other than the seat holds the wake")
        self.assertIsNone(pd.find(self.ws, pr.CORE, tid))

    def test_a_switch_racing_the_commit_leaves_nothing_for_the_core(self):
        self.switch_on_capture = "migrating"
        out = self.tick()
        self.assertEqual(out["outcome"], "folders-switching")
        self.assert_core_never_got_it()
        self.assertEqual(self.tick()["outcome"], "folders-switching")
        self.assert_core_never_got_it()

    def test_the_next_tick_after_the_switch_settles_wakes_the_seat_in_its_own_inbox(self):
        self.switch_on_capture = "migrating"
        self.tick()
        self.record("own")
        out = self.tick()
        self.assertEqual(out["outcome"], "redelivered")
        self.assertTrue((C.worker_dirs(self.wid, self.ws)[0] / f"{self.wake()}.txt").is_file())
        self.assert_core_never_got_it()

    def test_an_abandoned_switch_wakes_the_seat_through_its_shared_sentinel(self):
        self.switch_on_capture = "committing"
        self.assertEqual(self.tick()["outcome"], "folders-switching")
        self.record("")
        out = self.tick()
        self.assertEqual(out["outcome"], "redelivered")
        self.assertEqual(rt.holders(self.ws, self.wake()), [self.wid])
        self.assertTrue((self.ws / "tasks" / f"{self.wake()}.txt").is_file())
        self.assertEqual(self.tick().get("already"), True)

    def test_without_a_race_the_seat_is_woken_once(self):
        out = self.tick()
        self.assertEqual((out["outcome"], rt.holders(self.ws, self.wake())), ("redelivered", [self.wid]))


    def test_a_target_only_ask_publishes_nothing_it_did_not_deliver(self):
        with mock.patch.object(rt, "route", side_effect=rt.RouterRefused("roster unreadable")), \
                self.assertRaises(rt.RouterRefused):
            pa.wake(self.ws, self.wid, "x", task_id="task-staged1")
        self.assertEqual(sorted(p.name for p in (self.ws / "tasks").iterdir()), [], "a staged copy was left behind")
        with mock.patch.object(rt, "route", return_value={"delivered": [], "already": []}):
            out = pa.wake(self.ws, self.wid, "x", task_id="task-staged2")
        self.assertEqual((out["reached"], out["why"]), (False, "not-delivered"))
        self.assertEqual(sorted(p.name for p in (self.ws / "tasks").iterdir()), [], "an undelivered wake was published")
        with self.assertRaises(ValueError):
            pa.wake(self.ws, pr.CORE, "x", task_id="task-staged3")
        with self.assertRaises(ValueError):
            pa.wake(self.ws, self.wid, "x", task_id="not/a/task")
        with self.assertRaises(ValueError):
            pa.ask(self.ws, self.wid, "x", allow_handoff=False, task_id="not/a/task")
        self.record("own")
        with mock.patch.object(C, "worker_dirs", return_value=None):
            out = pa.wake(self.ws, self.wid, "x", task_id="task-staged4")
        self.assertEqual((out["reached"], out["why"]), (False, "own-folders-unreadable"))

    def test_the_router_hands_a_target_only_task_to_nobody_else(self):
        self.record("migrating")
        staged = self.ws / "tasks" / ".task-t1.txt.tmp"
        staged.write_text("id: task-t1\ntask: x\n")
        task = {"id": "task-t1", "source": "pool-ask", "requested_worker": self.wid}
        with contextlib.redirect_stderr(io.StringIO()):
            out = rt.route(self.ws, task, payload=staged, target_only=True)
        self.assertEqual((out["targets"], out["delivered"], out["redirected"]), ([], [], [self.wid]))
        unknown = {**task, "id": "task-t2", "requested_worker": "nobody"}
        with contextlib.redirect_stderr(io.StringIO()):
            out = rt.route(self.ws, unknown, payload=staged, target_only=True)
        self.assertEqual((out["targets"], out["delivered"]), ([], []))
        self.assertEqual(rt.holders(self.ws, "task-t1") + rt.holders(self.ws, "task-t2"), [])


    def migrate(self):
        import pool_route_handler as prh
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(prh.migrate_dirs(str(self.ws), self.wid), 0)
        return json.loads(out.getvalue())

    def test_a_switch_after_publication_moves_the_pending_wake_with_its_seat(self):
        self.assertEqual(self.tick()["outcome"], "redelivered")
        tid = self.wake()
        self.assertTrue(pd.find(self.ws, self.wid, tid).name.endswith(pd.PENDING_SUFFIX), "not still pending")
        other = self.ws / "tasks" / "task-ordinary1.txt"
        other.write_text(f"id: task-ordinary1\nrequested_worker: {self.wid}\ntask: x\n")
        rt.route(self.ws, {"id": "task-ordinary1", "source": "room", "requested_worker": self.wid})
        self.record("migrating")
        moved = self.migrate()
        self.assertEqual((moved["moved"], moved["returned"]), ([tid], ["task-ordinary1"]))
        self.record("own")
        self.assert_core_never_got_it()
        self.assertTrue((C.worker_dirs(self.wid, self.ws)[0] / f"{tid}.txt").is_file())
        self.assertEqual(self.tick()["outcome"], "redelivered")
        self.assert_core_never_got_it()

    def test_only_headers_above_task_mark_a_task_target_only(self):
        f = self.ws / "probe.txt"
        f.write_text(f"id: task-x\ntask: x\ntarget_only: {self.wid}\n")
        self.assertFalse(pd.target_only_for(f, self.wid))
        f.write_text(f"id: task-x\ntarget_only: {self.wid}\ntask: x\n")
        self.assertEqual((pd.target_only_for(f, self.wid), pd.target_only_for(f, "other")), (True, False))
        f.write_text("id: task-x\n")
        self.assertFalse(pd.target_only_for(f, self.wid))
        self.assertFalse(pd.target_only_for(self.ws / "absent.txt", self.wid))


    def test_a_switch_between_staging_and_publication_waits_for_the_wake(self):
        import threading
        real_route, migrated, started = rt.route, {}, []

        def migrate():
            self.record("migrating")
            own = C.worker_target_dirs(self.wid, self.ws)
            migrated.update(pd.migrate_to_own_dirs(
                self.ws, self.wid, own[0], lambda t: C.task_home(t, self.ws)["worker"] == self.wid))

        def staged_then_switch(*a, **k):
            out = real_route(*a, **k)
            if k.get("payload") is not None and not started:
                # The sentinel is committed and the canonical file is not yet published: the switch starts here.
                started.append(threading.Thread(target=migrate))
                started[0].start()
                started[0].join(0.5)
            return out

        with mock.patch.object(rt, "route", side_effect=staged_then_switch):
            first = self.tick()
        started[0].join(10)
        self.assertFalse(started[0].is_alive(), "the switch never finished")
        tid = self.wake()
        self.assertEqual((first["outcome"], migrated.get("moved"), migrated.get("returned")),
                         ("redelivered", [tid], []))
        self.record("own")
        self.assert_core_never_got_it()
        self.assertTrue((C.worker_dirs(self.wid, self.ws)[0] / f"{tid}.txt").is_file())

    def inbox(self, state):
        """(tasks, results) the seat works from: its own folders or the shared ones."""
        dirs = C.worker_dirs(self.wid, self.ws) if state == "own" else (self.ws / "tasks", self.ws / "results")
        for d in dirs:
            (Path(d) / "archive").mkdir(parents=True, exist_ok=True)
        return Path(dirs[0]), Path(dirs[1])

    def published(self):
        """Counts every wake task written, by wrapping the one place that composes it."""
        wrote, real = [], pa.compose
        p = mock.patch.object(pa, "compose", side_effect=lambda *a, **k: wrote.append(a[0]) or real(*a, **k))
        p.start()
        self.addCleanup(p.stop)
        return wrote

    def finish(self, state):
        """The seat answers the wake and its files are archived, as after a normal turn."""
        tasks, results = self.inbox(state)
        name = f"{self.wake()}.txt"
        (results / "archive" / name).write_text("[no-send]\n")
        os.replace(tasks / name, tasks / "archive" / name)

    def test_overlapping_sweeps_publish_one_wake(self):
        import threading
        for state in ("", "own"):
            with self.subTest(folders=state or "shared"):
                self.setUp()
                self.record(state)
                self.inbox(state)
                wrote, both, outs = self.published(), threading.Barrier(2, timeout=10), []

                def meet(*a, **k):
                    both.wait()              # each sweep has passed its first checks; neither has written
                    return ps.PANE_IDLE

                with mock.patch.object(sup, "classify_pane_text", side_effect=meet):
                    sweeps = [threading.Thread(target=lambda: outs.append(rem.redeliver(self.ws, REPO, self.wid)))
                              for _ in range(2)]
                    for t in sweeps:
                        t.start()
                    for t in sweeps:
                        t.join(20)
                self.assertEqual([o["outcome"] for o in outs], ["redelivered"] * 2)
                self.assertEqual(sorted(bool(o.get("already")) for o in outs), [False, True])
                self.assertEqual(wrote, [self.wake()])

    def test_a_wake_already_handled_is_not_written_again(self):
        for state in ("", "own"):
            for when in ("after a restart", "between the checks and the write"):
                with self.subTest(folders=state or "shared", when=when):
                    self.setUp()
                    self.record(state)
                    self.inbox(state)
                    wrote = self.published()
                    if when == "after a restart":        # the release was never recorded as served
                        self.assertEqual(self.tick()["outcome"], "redelivered")
                        self.finish(state)
                        out = self.tick()
                    else:
                        def other_sweep(*a, **k):
                            sup.classify_pane_text.side_effect = lambda *a, **k: ps.PANE_IDLE
                            self.assertEqual(self.tick()["outcome"], "redelivered")
                            self.finish(state)
                            return ps.PANE_IDLE
                        with mock.patch.object(sup, "classify_pane_text", side_effect=other_sweep):
                            out = self.tick()
                    self.assertEqual((out["outcome"], out.get("already")), ("redelivered", True))
                    self.assertEqual(wrote, [self.wake()])
                    self.assertFalse((self.inbox(state)[0] / f"{self.wake()}.txt").exists())

    def test_work_finished_before_the_write_sends_no_wake(self):
        wrote, owed = self.published(), iter((True, False))
        with mock.patch.object(sup, "work_outstanding", side_effect=lambda ws, w: next(owed)):
            self.assertEqual(self.tick()["outcome"], "no-work-or-paused")
        self.assertEqual(wrote, [])
        self.assertEqual(rt.holders(self.ws, self.wake()), [])

    def test_a_wake_that_died_before_publication_is_published_by_the_retry(self):
        with mock.patch.object(pa.os, "replace", side_effect=OSError("killed")):
            self.assertEqual(self.tick()["outcome"], "delivery-failed")
        self.assertFalse((self.ws / "tasks" / f"{self.wake()}.txt").exists())
        self.assertEqual(self.tick()["outcome"], "redelivered")
        self.assertTrue((self.ws / "tasks" / f"{self.wake()}.txt").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
