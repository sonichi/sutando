#!/usr/bin/env python3
"""Kill owned writers at current owner seams, then replay through the real writers.

This evaluates process death, not power loss, daemon restart, or backend delivery.
The parking wrappers depend on the current projection, ack, and index owner seams.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import signal
import sys
import tempfile
import traceback
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_TIMEOUT = 15
_TASK = "task-process-recovery"
_BASE = 1700000000
_ROOM = "!room-process-fixture:example.invalid"
_ACTOR = "@actor-process-fixture:example.invalid"
_TASK_META = {"id": _TASK, "from": _ACTOR, "text": "Exercise process recovery",
              "event": "$event-process-fixture"}
_PIDS = [f"{_TASK}:{suffix}" for suffix in ("0:1", "1:2", "1:3", "1:4", "2:5", "2:6", "2:7")]


def _trace(bus):
    return [
        bus.LifecycleTransition(_TASK, "QUEUED", from_phase="RECEIVED", generation=0,
                                ts=_BASE + 1, message_event_id=_TASK_META["event"], room=_ROOM,
                                sender=_ACTOR, text=_TASK_META["text"], worker="synthetic-worker"),
        bus.RuntimeEvent(_TASK, "S1", 1, "RuntimeStarted", ts=_BASE + 2),
        bus.RuntimeEvent(_TASK, "S1", 2, "Working", text="Read synthetic fixture", ts=_BASE + 3),
        bus.RuntimeEvent(_TASK, "S1", 3, "InteractionRequired", text="Choose synthetic option", ts=_BASE + 4),
        bus.RuntimeEvent(_TASK, "S1", 4, "ToolStarted", text="Run synthetic tool", ts=_BASE + 5),
        bus.LifecycleTransition(_TASK, "COMPLETED", from_phase="RUNNING", generation=2,
                                reason="Synthetic trace complete", ts=_BASE + 6),
    ]


def _noise(rows, workspace):
    rows.append("Unrelated rotation fixture", kind="notice", room=None, workspace=workspace,
                live_rows=1, ts=_BASE + 5.5)


class _ProtocolError(BaseException):
    pass


def _writer(workspace, home, connection, start, seam, rotate):
    try:
        isolate_os_environ(home=home)
        import activity_bus as bus
        import activity_rows as rows

        workspace = Path(workspace)
        target = _PIDS[-1] if seam == "index" else _PIDS[4]

        def park(pid):
            connection.send(("parked", seam, pid))
            if not connection.poll(_TIMEOUT):
                raise _ProtocolError("parent did not kill the parked writer within the deadline")
            raise _ProtocolError("parked writer must be killed, never resumed")

        real_project = bus.ActivityStore._default_project
        real_ack = rows._ack
        real_save = rows._save_index

        def project(store, row):
            if seam == "projection" and row["pid"] == target:
                park(row["pid"])
            return real_project(store, row)

        def ack(ws, task_id, pid):
            if seam == "ack" and pid == target:
                park(pid)
            return real_ack(ws, task_id, pid)

        def save_index(path, index):
            if seam == "index" and _TASK not in index:
                park(target)
            result = real_save(path, index)
            if seam == "indexed" and index.get(_TASK, {}).get("applied", {}).get("2") == 5:
                park(target)
            return result

        with mock.patch.object(bus.ActivityStore, "_default_project", project), \
                mock.patch.object(rows, "_ack", ack), mock.patch.object(rows, "_save_index", save_index):
            store = bus.ActivityStore(workspace)
            for index, event in enumerate(_trace(bus)):
                if index >= start:
                    store.apply(event)
                    if rotate and index == 4:
                        _noise(rows, workspace)
        connection.send(("finished",))
    except BaseException:
        connection.send(("error", traceback.format_exc()))
        raise
    finally:
        connection.close()


def _json_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class ProcessDeathRecovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="activity-process-recovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        isolate_os_environ(home=self.home)
        import activity_rows
        import file_lock

        self.rows = activity_rows
        self.locks = file_lock
        self.context = multiprocessing.get_context("spawn")

    @contextmanager
    def _process(self, workspace, start=0, seam=None, rotate=False):
        parent, child = self.context.Pipe()
        process = self.context.Process(target=_writer,
                                       args=(str(workspace), str(self.home), child, start, seam, rotate))
        try:
            try:
                process.start()
            finally:
                child.close()
            yield process, parent
        finally:
            child.close()
            try:
                if process.pid is not None:
                    if process.is_alive():
                        process.kill()
                    process.join(_TIMEOUT)
                    self.assertFalse(process.is_alive(), "owned child was not reaped")
                process.close()
            finally:
                parent.close()

    def _message(self, connection, expected):
        self.assertTrue(connection.poll(_TIMEOUT), f"timed out waiting for {expected!r}")
        try:
            message = connection.recv()
        except EOFError:
            self.fail(f"writer exited before {expected!r}")
        self.assertEqual(message, expected)

    def _run(self, workspace, start=0, rotate=False):
        with self._process(workspace, start=start, rotate=rotate) as (process, connection):
            self._message(connection, ("finished",))
            process.join(_TIMEOUT)
            self.assertFalse(process.is_alive(), "writer did not exit after finishing")
            self.assertEqual(process.exitcode, 0)

    def _snapshot(self, workspace):
        return json.loads((workspace / "state" / "activity" / f"{_TASK}.json").read_text(encoding="utf-8"))

    def _history(self, workspace):
        paths = [self.rows.log_path(workspace)] + sorted((workspace / "state").glob("agent-activity.archive*.jsonl"))
        records = [record for path in paths for record in _json_lines(path)]
        return sorted(records, key=lambda record: (record["ts"], record.get("pid", ""), record["line"]))

    def _acknowledged(self, workspace):
        path = self.rows.acks_dir(workspace) / _TASK
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else None

    def _disk(self, workspace):
        return {"snapshot": self._snapshot(workspace), "rows": self._history(workspace),
                "summaries": _json_lines(self.rows.summaries_path(workspace)),
                "index": json.loads(self.rows.index_path(workspace).read_text(encoding="utf-8")),
                "acks": self._acknowledged(workspace)}

    def _assert_lock(self, path, available):
        with open(path, "a+b") as handle:
            acquired = self.locks.try_lock_fd(handle.fileno())
            try:
                self.assertEqual(acquired, available, str(path))
            finally:
                if acquired:
                    self.locks.unlock_fd(handle.fileno())

    def _assert_locks(self, workspace, task_available, writer_available):
        self._assert_lock(workspace / "state" / "activity" / f".{_TASK}.lock", task_available)
        self._assert_lock(self.rows.log_path(workspace).with_suffix(".lock"), writer_available)

    def _assert_boundary(self, workspace, seam):
        disk = self._disk(workspace)
        snapshot = disk["snapshot"]
        terminal = seam == "index"
        self.assertEqual((snapshot["phase"], snapshot["generation"], snapshot["emitted"], snapshot["seq"]),
                         ("COMPLETED" if terminal else "RUNNING", 2, 7 if terminal else 6, 4))
        self.assertEqual(snapshot["sessions"], {"S1": 4})
        self.assertEqual([row["pid"] for row in snapshot["pending"]], _PIDS[6:] if terminal else _PIDS[4:6])
        self.assertEqual([row.get("attempts", 0) for row in snapshot["pending"]], [1] if terminal else [1, 0])
        count = {"projection": 4, "ack": 5, "indexed": 5, "index": 7}[seam]
        self.assertEqual([row["pid"] for row in disk["rows"]], _PIDS[:count])
        index = disk["index"][_TASK]
        indexed = seam == "indexed"
        self.assertEqual(index["rows"], 6 if terminal else 5 if indexed else 4)
        applied = {"0": 1, "1": 4}
        if terminal or indexed:
            applied["2"] = 6 if terminal else 5
        self.assertEqual(index["applied"], applied)
        self.assertEqual(disk["acks"], None if terminal else _PIDS[:5 if indexed else 4])
        self.assertEqual(disk["summaries"], [self._expected_summary()] if terminal else [])
        self._assert_locks(workspace, task_available=False, writer_available=seam == "projection")

    def _expected_summary(self):
        return {"ts": _BASE + 6, "started": float(_BASE + 1), "rows": 7, "days": ["2023-11-14"],
                "line": "Synthetic trace complete", "task": _TASK_META, "room": _ROOM, "pid": _PIDS[-1]}

    def _assert_complete(self, workspace, rotated):
        disk = self._disk(workspace)
        snapshot = disk["snapshot"]
        self.assertEqual((snapshot["phase"], snapshot["generation"], snapshot["emitted"], snapshot["seq"],
                          snapshot["pending"], snapshot["telemetry"]), ("COMPLETED", 2, 7, 4, [], 0))
        task_rows = [row for row in disk["rows"] if row.get("task", {}).get("id") == _TASK]
        self.assertEqual([row["pid"] for row in task_rows], _PIDS)
        self.assertEqual([(row["kind"], row["line"]) for row in task_rows],
                         [("notice", "queued"), ("processing", "picked up"), ("working", "Read synthetic fixture"),
                          ("notice", "waiting for you"), ("processing", "picked up"),
                          ("working", "Run synthetic tool"), ("done", "Synthetic trace complete")])
        self.assertTrue(all(row["task"] == _TASK_META and row["room"] == _ROOM for row in task_rows))
        self.assertEqual(len(disk["rows"]), 8 if rotated else 7)
        self.assertEqual(disk["summaries"], [self._expected_summary()])
        self.assertEqual(disk["index"], {})
        self.assertIsNone(disk["acks"])
        return disk

    def _exercise(self, seam, target_index, rotate=False):
        reference, candidate = self.root / "reference", self.root / "candidate"
        self._run(reference, rotate=rotate)
        expected = self._assert_complete(reference, rotated=rotate)
        target = _PIDS[-1] if seam == "index" else _PIDS[4]
        with self._process(candidate, seam=seam) as (process, connection):
            self._message(connection, ("parked", seam, target))
            self.assertTrue(process.is_alive())
            self._assert_boundary(candidate, seam)
            self.assertTrue(process.is_alive(), "writer left its park before the kill")
            process.kill()
            process.join(_TIMEOUT)
            self.assertFalse(process.is_alive(), "killed writer was not reaped")
            if os.name == "posix":
                self.assertEqual(process.exitcode, -signal.SIGKILL)
            else:
                self.assertNotEqual(process.exitcode, 0)
        self._assert_locks(candidate, task_available=True, writer_available=True)
        if rotate:
            _noise(self.rows, candidate)
            self.assertNotIn(target, [row.get("pid") for row in _json_lines(self.rows.log_path(candidate))])
            archived = [row for path in (candidate / "state").glob("agent-activity.archive*.jsonl")
                        for row in _json_lines(path)]
            self.assertEqual([row["pid"] for row in archived], _PIDS[:5])
            self.assertEqual(target in self._acknowledged(candidate), seam == "indexed")
        self._run(candidate, start=target_index)
        self.assertEqual(self._assert_complete(candidate, rotated=rotate), expected)
        before = {str(path.relative_to(candidate)): path.read_bytes() for path in candidate.rglob("*") if path.is_file()}
        self._run(candidate, start=target_index)
        after = {str(path.relative_to(candidate)): path.read_bytes() for path in candidate.rglob("*") if path.is_file()}
        self.assertEqual(after, before, "fresh suffix replay changed the recovered workspace")
        self.assertEqual(self._disk(candidate), expected)

    def test_kill_after_pending_snapshot_before_projection_recovers_once(self):
        self._exercise("projection", target_index=4)

    def test_kill_after_append_before_ack_recovers_from_archive(self):
        self._exercise("ack", target_index=4, rotate=True)

    def test_kill_after_append_before_ack_recovers_from_live_log(self):
        self._exercise("ack", target_index=4)

    def test_kill_after_index_save_before_dequeue_recovers_from_live_log(self):
        self._exercise("indexed", target_index=4)

    def test_kill_after_index_save_before_dequeue_recovers_after_rotation(self):
        self._exercise("indexed", target_index=4, rotate=True)

    def test_kill_after_summary_and_ack_close_before_index_recovers_once(self):
        self._exercise("index", target_index=5)


if __name__ == "__main__":
    unittest.main()
