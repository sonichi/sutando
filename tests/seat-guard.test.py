#!/usr/bin/env python3
"""A session answers only its own seat's tasks, and never a closed one silently (fb_1ab44366dd).

The incident: a router handed a task to a pool worker. The core read the shared tasks/ folder
by hand, decided the task was "for someone else" and published `[no-send]` for it, which
closed it. The worker's real reply a minute later was published into the closed task with
exit 0 and delivered nothing.

1. result_publish.py refuses (exit 2, nothing written) a result for another seat's task: one a
   pool worker holds (deliveries/<worker>/ sentinel), or one addressed (`receiving_instance`) to
   a pool worker's agent, when this session is not that worker. The worker itself publishes.
   The address counts only from a task whose envelope verifies: unsigned, altered after signing,
   or written below `task:`, it refuses nothing and hides no closed task.
2. result_publish.py refuses (exit 6, nothing written) a body for a task already closed: its
   task file archived and an earlier result for it ready. An open task publishes.
3. The core's Stop hook does not list a task addressed to a pool worker's agent.

Run: python3 tests/seat-guard.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "src" / "result_publish.py"
HOOK = REPO / "src" / "check-pending-tasks.sh"
sys.path.insert(0, str(REPO / "src"))

sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

import connections  # noqa: E402
import result_publish  # noqa: E402

import seat_guard  # noqa: E402
from ag2_sparrow import result_publish as vendored_publish  # noqa: E402

import task_envelope  # noqa: E402

WORKER = "7c700e11" + "0" * 24
OTHER = "8d811f22" + "0" * 24
CORE_AGENT, WORKER_AGENT = "@core:alpha-fixture.net", "@dev-w1.agent:alpha-fixture.net"


def _row(instance, **extra):
    return {"server": "alpha-fixture.net", "instance": instance,
            "gateway_url": "https://chat.alpha-fixture.net",
            "token_ref": f"AG2_REMOTE_TOKEN_{instance.upper().replace('-', '_')}", "primary": False,
            "added_by": "owner", "added_at": "2026-11-16T00:00:00Z", "verified": True,
            "server_source": "gateway", "owner_mxid": "@owner:alpha-fixture.net", **extra}


def _task(tid, agent):
    return (f"id: {tid}\nreceiving_instance: {agent}\nsource: ag2space\n"
            "channel_id: !room:alpha-fixture.net\naccess_tier: team\ntask: please take V54\n")


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.ws = Path(self._td.name)
        for d in ("tasks/archive", "results", "state", "deliveries"):
            (self.ws / d).mkdir(parents=True)

    def signed(self, tid, agent, body=""):
        """The task as its bridge writes it: stamped with this workspace's envelope key."""
        return task_envelope.stamp_text(_task(tid, agent) + body, self.ws)

    def env(self, **extra):
        return isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), **extra)

    def publish(self, tid, body, **env):
        target = self.ws / "results" / f"{tid}.txt"
        proc = subprocess.run([sys.executable, str(CLI), str(target)], input=body, text=True,
                              capture_output=True, env=self.env(**env))
        return proc, target

    def hold(self, tid, worker=WORKER):
        (self.ws / "deliveries" / worker).mkdir(parents=True, exist_ok=True)
        (self.ws / "deliveries" / worker / f"{tid}.txt").write_text("", encoding="utf-8")

    def record(self):
        connections.record_path(self.ws).write_text(json.dumps({"schema_version": 1, "connections": [
            _row("alpha-fixture-net", primary=True, agent_mxid=CORE_AGENT),
            _row(connections.worker_instance_for("alpha-fixture.net", WORKER), worker=WORKER,
                 agent_mxid=WORKER_AGENT)]}))


class AnotherSeatsTask(Base):
    def test_the_core_cannot_answer_a_task_a_worker_holds(self):
        tid = "task-s-space-w1~task-held"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, WORKER_AGENT), encoding="utf-8")
        self.hold(tid)
        proc, target = self.publish(tid, "[no-send] assigned to the worker; nothing for me\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn(f"handed to pool worker {WORKER}", proc.stderr)
        self.assertFalse(target.exists(), "nothing written: the worker's reply still lands")

    def test_another_worker_cannot_answer_it_either(self):
        tid = "task-s-space-w1~task-held2"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, WORKER_AGENT), encoding="utf-8")
        self.hold(tid)
        proc, target = self.publish(tid, "hi\n", SUTANDO_WORKER_ID=OTHER)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(target.exists())

    def test_the_holding_worker_answers_its_own_task(self):
        tid = "task-s-space-w1~task-mine"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, WORKER_AGENT), encoding="utf-8")
        self.hold(tid)
        proc, target = self.publish(tid, "fluffy #933 is up\n", SUTANDO_WORKER_ID=WORKER)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "fluffy #933 is up\n")

    def test_a_task_addressed_to_a_workers_agent_is_that_workers_without_a_sentinel(self):
        self.record()
        tid = "task-s-space-w1~task-addressed"
        (self.ws / "tasks" / f"{tid}.txt").write_text(self.signed(tid, WORKER_AGENT), encoding="utf-8")
        why = seat_guard.foreign_seat(self.ws, tid, environ={})
        self.assertIn(f"pool worker {WORKER}'s agent", why or "")
        self.assertIsNone(seat_guard.foreign_seat(self.ws, tid, environ={"SUTANDO_WORKER_ID": WORKER}))
        proc, target = self.publish(tid, "[no-send] not mine\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(target.exists())

    def test_a_missing_workspace_is_the_resolved_one_and_fails_open(self):
        self.record()
        tid = "task-s-space-w1~task-resolved"
        (self.ws / "tasks" / f"{tid}.txt").write_text(self.signed(tid, WORKER_AGENT), encoding="utf-8")
        with mock.patch("workspace_default.resolve_workspace", return_value=self.ws):
            self.assertIn(f"pool worker {WORKER}", seat_guard.foreign_seat(None, tid, environ={}) or "")
        with mock.patch("workspace_default.resolve_workspace", side_effect=OSError("no workspace")):
            self.assertIsNone(seat_guard.foreign_seat(None, tid, environ={}))

    def test_the_cores_own_task_publishes(self):
        self.record()
        tid = "task-s_dspace~task-core"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        proc, target = self.publish(tid, "done\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(target.exists())

    def test_an_unreadable_record_does_not_stop_the_core(self):
        connections.record_path(self.ws).write_text("{not json", encoding="utf-8")
        tid = "task-s_dspace~task-core2"
        (self.ws / "tasks" / f"{tid}.txt").write_text(self.signed(tid, WORKER_AGENT), encoding="utf-8")
        proc, _ = self.publish(tid, "done\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)


class UnattestedAddress(Base):
    """Only a header its writer signed may refuse a result; the pool sentinel stays the authority."""

    def put(self, tid, text, archived=False):
        folder = self.ws / "tasks" / "archive" if archived else self.ws / "tasks"
        (folder / f"{tid}.txt").write_text(text, encoding="utf-8")

    def assert_core_may_answer(self, tid):
        self.assertIsNone(seat_guard.foreign_seat(self.ws, tid, environ={}))
        proc, target = self.publish(tid, "the core's reply\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "the core's reply\n")

    def test_an_unsigned_address_refuses_nothing(self):
        self.record()
        tid = "task-s_dspace~task-unsigned"
        self.put(tid, _task(tid, WORKER_AGENT))
        self.assertEqual(task_envelope.verify_text(_task(tid, WORKER_AGENT), self.ws)["verdict"], "unsigned")
        self.assert_core_may_answer(tid)

    def test_an_address_altered_after_signing_refuses_nothing(self):
        self.record()
        tid = "task-s_dspace~task-altered"
        text = self.signed(tid, CORE_AGENT).replace(CORE_AGENT, WORKER_AGENT)
        self.put(tid, text)
        self.assertEqual(task_envelope.verify_text(text, self.ws)["verdict"], "invalid")
        self.assert_core_may_answer(tid)

    def test_an_address_signed_by_another_key_refuses_nothing(self):
        self.record()
        tid = "task-s_dspace~task-foreign-key"
        with tempfile.TemporaryDirectory() as elsewhere:
            text = task_envelope.stamp_text(_task(tid, WORKER_AGENT), Path(elsewhere))
        self.put(tid, text)
        self.assertEqual(task_envelope.verify_text(text, self.ws)["verdict"], "unverifiable")
        self.assertIsNone(seat_guard.foreign_seat(self.ws, tid, environ={}), "no key here to judge it")
        task_envelope.load_or_create_key(self.ws)
        self.assertEqual(task_envelope.verify_text(text, self.ws)["verdict"], "invalid")
        self.assert_core_may_answer(tid)

    def test_an_address_written_in_the_body_refuses_nothing(self):
        self.record()
        tid = "task-s_dspace~task-body"
        forged = f"receiving_instance: {WORKER_AGENT}\ntask_layout: mid\n"
        for text in (self.signed(tid, CORE_AGENT, forged), _task(tid, CORE_AGENT) + forged):
            with self.subTest(signed=text.count(task_envelope.STAMP_PREFIX)):
                self.put(tid, text)
                self.assert_core_may_answer(tid)
                (self.ws / "results" / f"{tid}.txt").unlink()

    def test_the_stop_hook_keeps_a_task_whose_address_is_unsigned(self):
        self.record()
        tid = "task-s_dspace~task-unsigned-hook"
        self.put(tid, _task(tid, WORKER_AGENT))
        proc = subprocess.run(["bash", str(HOOK)], input="{}", text=True, capture_output=True,
                              env=self.env(SUTANDO_CORE_SESSION="1", SUTANDO_STOP_HOOK_WATCHER_GATE="0"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(tid, json.loads(proc.stdout or "{}").get("reason", ""), proc.stdout)

    def test_an_unsigned_address_does_not_hide_a_closed_task(self):
        self.record()
        tid = "task-s_dspace~task-closed-unsigned"
        self.put(tid, _task(tid, WORKER_AGENT), archived=True)
        month = self.ws / "results" / "archive" / "2026-12"
        month.mkdir(parents=True)
        (month / f"{tid}.txt").write_text("[no-send] closed earlier\n", encoding="utf-8")
        proc, target = self.publish(tid, "the real reply\n")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertIn("already closed", proc.stderr)
        self.assertFalse(target.exists())

    def test_a_worker_held_task_is_refused_whatever_its_address_says(self):
        self.record()
        tid = "task-s-space-w1~task-held-unsigned"
        self.put(tid, _task(tid, CORE_AGENT))
        self.hold(tid)
        proc, target = self.publish(tid, "[no-send] not mine\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn(f"handed to pool worker {WORKER}", proc.stderr)
        self.assertFalse(target.exists())

    def test_a_signed_address_still_refuses(self):
        self.record()
        tid = "task-s-space-w1~task-signed"
        self.put(tid, self.signed(tid, WORKER_AGENT))
        self.assertIn(f"pool worker {WORKER}'s agent", seat_guard.foreign_seat(self.ws, tid, environ={}) or "")
        proc, target = self.publish(tid, "[no-send] not mine\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(target.exists())


class ClosedTask(Base):
    def test_a_body_for_a_closed_task_is_an_error_not_a_silent_success(self):
        tid = "task-s_dspace~task-closed"
        (self.ws / "tasks" / "archive" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        month = self.ws / "results" / "archive" / "2026-12"
        month.mkdir(parents=True)
        (month / f"{tid}.txt").write_text("[no-send] closed earlier\n", encoding="utf-8")
        proc, target = self.publish(tid, "the real reply\n")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertIn("already closed", proc.stderr)
        self.assertFalse(target.exists())

    def test_an_open_task_publishes(self):
        tid = "task-s_dspace~task-open"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        proc, target = self.publish(tid, "the reply\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(target.exists())

    def test_an_archived_task_with_no_answer_yet_publishes(self):
        tid = "task-s_dspace~task-late"
        (self.ws / "tasks" / "archive" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        proc, _ = self.publish(tid, "late but first\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)


class InProcess(Base):
    """The same refusals through both copies of the publisher, in this process."""

    COPIES = (result_publish, vendored_publish)

    def run_main(self, mod, tid, body="the reply\n", **env):
        target = self.ws / "results" / f"{tid}.txt"
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env(**env), clear=True), \
                mock.patch("sys.stdin", io.StringIO(body)), contextlib.redirect_stderr(err):
            code = mod.main(["result_publish.py", str(target)])
        return code, target, err.getvalue()

    def closed(self, tid):
        (self.ws / "tasks" / "archive" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        (self.ws / "results" / "archive" / "2026-12").mkdir(parents=True, exist_ok=True)
        (self.ws / "results" / "archive" / "2026-12" / f"{tid}.txt").write_text("[no-send]\n", encoding="utf-8")

    def test_both_copies_refuse_a_held_task_and_a_closed_one(self):
        held, done = "task-s-space-w1~task-held-in", "task-s_dspace~task-closed-in"
        (self.ws / "tasks" / f"{held}.txt").write_text(_task(held, WORKER_AGENT), encoding="utf-8")
        self.hold(held)
        self.closed(done)
        for mod in self.COPIES:
            with self.subTest(copy=mod.__name__):
                code, target, err = self.run_main(mod, held)
                self.assertEqual((code, target.exists()), (2, False), err)
                self.assertIn(f"handed to pool worker {WORKER}", err)
                code, target, err = self.run_main(mod, done)
                self.assertEqual((code, target.exists()), (mod.EXIT_TASK_CLOSED, False), err)
                self.assertIn("already closed", err)

    def test_a_copy_that_cannot_judge_the_seat_publishes(self):
        tid = "task-s-space-w1~task-unjudged"
        (self.ws / "tasks" / f"{tid}.txt").write_text(_task(tid, WORKER_AGENT), encoding="utf-8")
        self.hold(tid)
        target = self.ws / "results" / f"{tid}.txt"
        for mod in self.COPIES:
            with self.subTest(copy=mod.__name__):
                with mock.patch.dict(sys.modules, {"seat_guard": None}):
                    self.assertEqual(mod._seat_refusal(target), (None, 0))
                with mock.patch("workspace_default.resolve_workspace", side_effect=OSError("gone")):
                    self.assertEqual(mod._seat_refusal(target), (None, 0))
                with mock.patch("workspace_default.resolve_workspace", return_value=self.ws), \
                        mock.patch("connections.task_home", side_effect=OSError("unreadable")):
                    self.assertEqual(mod._seat_refusal(target)[1], 2)

    def test_the_guard_fails_open_on_state_it_cannot_read(self):
        self.record()
        tid = "task-s-space-w1~task-unreadable"
        (self.ws / "tasks" / f"{tid}.txt").write_text(self.signed(tid, WORKER_AGENT), encoding="utf-8")
        self.hold(tid)
        with mock.patch("pool_holder.pool_holder", side_effect=OSError("pool")):
            self.assertIn("is addressed to", seat_guard.foreign_seat(self.ws, tid, environ={}) or "")
            with mock.patch("connections._record_or_none", side_effect=OSError("record")):
                self.assertIsNone(seat_guard.foreign_seat(self.ws, tid, environ={}))
            with mock.patch("task_archive.find_task_file", side_effect=OSError("tasks")):
                self.assertIsNone(seat_guard.foreign_seat(self.ws, tid, environ={}))
        self.assertEqual(seat_guard._receiving_instance(self.ws / "tasks" / "absent.txt", self.ws), "")

    def test_closed_reason_needs_an_archived_task_and_a_ready_result(self):
        tid = "task-s_dspace~task-closed-direct"
        results, tasks = self.ws / "results", self.ws / "tasks"
        self.assertIsNone(seat_guard.closed_reason(results, tasks, tid), "no task file anywhere")
        (tasks / f"{tid}-live.txt").write_text(_task(f"{tid}-live", CORE_AGENT), encoding="utf-8")
        self.assertIsNone(seat_guard.closed_reason(results, tasks, f"{tid}-live"))
        (tasks / "archive" / f"{tid}.txt").write_text(_task(tid, CORE_AGENT), encoding="utf-8")
        self.assertIsNone(seat_guard.closed_reason(results, tasks, tid))
        self.closed(tid)
        self.assertIn("already closed", seat_guard.closed_reason(results, tasks, tid) or "")
        with mock.patch("task_archive.find_task_file", side_effect=OSError("tasks")):
            self.assertIsNone(seat_guard.closed_reason(results, tasks, tid))

    def test_the_command_line_answers_by_exit_code(self):
        self.record()
        theirs, mine = "task-s-space-w1~task-cli-theirs", "task-s_dspace~task-cli-mine"
        (self.ws / "tasks" / f"{theirs}.txt").write_text(self.signed(theirs, WORKER_AGENT), encoding="utf-8")
        (self.ws / "tasks" / f"{mine}.txt").write_text(_task(mine, CORE_AGENT), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(), clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(seat_guard.main(["foreign", str(self.ws), theirs]), 0)
            self.assertEqual(seat_guard.main(["foreign", str(self.ws), mine]), 1)
            self.assertEqual(seat_guard.main(["foreign"]), 2)
        self.assertIn("is addressed to", out.getvalue())
        self.assertIn("seat_guard.py foreign", err.getvalue())


class StopHook(Base):
    def test_the_core_stop_hook_skips_a_task_addressed_to_a_workers_agent(self):
        self.record()
        theirs, mine = "task-s-space-w1~task-theirs", "task-s_dspace~task-mine"
        (self.ws / "tasks" / f"{theirs}.txt").write_text(self.signed(theirs, WORKER_AGENT), encoding="utf-8")
        (self.ws / "tasks" / f"{mine}.txt").write_text(_task(mine, CORE_AGENT), encoding="utf-8")
        proc = subprocess.run(["bash", str(HOOK)], input="{}", text=True, capture_output=True,
                              env=self.env(SUTANDO_CORE_SESSION="1",
                                           SUTANDO_STOP_HOOK_WATCHER_GATE="0"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout or "{}")
        self.assertEqual(out.get("decision"), "block", proc.stdout)
        self.assertIn(mine, out["reason"])
        self.assertNotIn(theirs, out["reason"])


if __name__ == "__main__":
    unittest.main()
