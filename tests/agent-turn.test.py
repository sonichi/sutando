#!/usr/bin/env python3
"""Turn context file and the 3-outcome turn gate (src/agent_turn.py)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _helpers  # noqa: F401  (removes this run's temp folders)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import agent_turn as at  # noqa: E402


def _ctx(state, task="tsk_A", gen=1, room="!a:ag2.space"):
    return at.build_turn_context(task_id=task, execution_generation=gen, room_id=room,
                                 agent_mxid="@agent:ag2.space", state_dir=state)


def _journal(state, *records):
    with open(at.room_actions_path(state), "a") as fh:
        for r in records:
            fh.write(json.dumps({"ts": 1.0, **r}) + "\n")


def _intent(turn, seq, status="working", action="room.message.send"):
    return {"record_type": at.INTENT, "turn_id": turn, "seq": seq,
            "operation_id": f"op_{turn}_{seq}", "action": action,
            "requested_task_status": status}


def _outcome(turn, seq, op_status="succeeded", phase="working", terminal=False,
             requested="working", blockers=0):
    return {"record_type": at.OUTCOME, "turn_id": turn, "seq": seq,
            "operation_id": f"op_{turn}_{seq}", "operation_status": op_status,
            "requested_task_status": requested, "applied_execution_phase": phase,
            "applied_terminal": terminal, "active_blocker_count": blockers}


class TurnContext(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def test_immutable_turn_context_file(self):
        ctx = _ctx(self.state)
        path = at.write_turn_context(self.state, ctx)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
        self.assertEqual(at.read_turn_context(path), ctx)
        self.assertIsInstance(ctx["issued_at"], float, "epoch seconds")
        env = at.child_env(path, base={})
        self.assertEqual(env[at.TURN_CONTEXT_ENV], str(path.resolve()))
        with self.assertRaises(FileExistsError):
            at.write_turn_context(self.state, {**ctx, "room_id": "!other:ag2.space"})
        self.assertEqual(at.read_turn_context(path)["room_id"], "!a:ag2.space")
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name], "no temp left behind")

    def test_concurrent_turns_in_different_rooms_never_overwrite(self):
        paths, errors = {}, []

        def run(i):
            try:
                c = _ctx(self.state, task=f"tsk_{i}", room=f"!r{i}:ag2.space")
                paths[i] = at.write_turn_context(self.state, c)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=run, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for i, p in paths.items():
            self.assertEqual(at.read_turn_context(p)["room_id"], f"!r{i}:ag2.space")

    def test_turn_id_shape_and_validation(self):
        tid = at.new_turn_id("tsk_A", 3, now_ms=1761500000000)
        self.assertRegex(tid, r"^tsk_A_g3_[0-9A-Z]{26}$")
        self.assertLess(at.new_turn_id("t", 1, 1), at.new_turn_id("t", 1, 2), "ulid sorts by time")
        for bad in ("../x", "a/b", ""):
            with self.assertRaises(ValueError):
                at.new_turn_id(bad, 1)
        with self.assertRaises(ValueError):
            at.new_turn_id("t", 0)

    def test_proxy_resolves_newest_open_turn_and_close_fences_only_its_own(self):
        old = at.write_turn_context(self.state, {**_ctx(self.state, gen=1)})
        new_ctx = _ctx(self.state, gen=2)
        new = at.write_turn_context(self.state, new_ctx)
        other = at.write_turn_context(self.state, _ctx(self.state, task="tsk_B"))
        self.assertEqual(at.open_turn_for_task(self.state, "tsk_A"), new)
        at.close_turn(self.state, new_ctx["turn_id"])
        self.assertTrue(at.is_closed(self.state, new_ctx["turn_id"]))
        self.assertFalse(new.exists())
        self.assertTrue(old.exists() and other.exists())
        self.assertEqual(at.open_turn_for_task(self.state, "tsk_A"), old)
        self.assertIsNone(at.open_turn_for_task(self.state, "../etc"))
        self.assertEqual(sorted(at.open_turns(self.state)), sorted([old, other]))

    def test_newest_open_turn_is_by_created_at_not_name(self):
        def mk(gen, ms):
            return at.write_turn_context(self.state, at.build_turn_context(
                task_id="tsk_N", execution_generation=gen, state_dir=self.state, now_ms=ms))
        mk(9, 2000)
        g10 = mk(10, 3000)
        self.assertEqual(at.open_turn_for_task(self.state, "tsk_N"), g10, "g10 sorts before g9 by name")


class Edges(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def test_turn_paths_refuse_a_traversal(self):
        with self.assertRaises(ValueError):
            at.is_closed(self.state, "../x")

    def test_a_vanished_temp_file_or_an_unsyncable_directory_does_not_fail_the_write(self):
        real_unlink = os.unlink

        def unlink(path, *a, **k):
            if ".tsk_A_g1_" in str(path):
                real_unlink(path)
                raise FileNotFoundError(path)
            return real_unlink(path, *a, **k)
        with mock.patch.object(at.os, "unlink", unlink):
            self.assertTrue(at.write_turn_context(self.state, _ctx(self.state)).exists())
        at._fsync_dir(self.state / "missing")
        with mock.patch.object(at.os, "fsync", side_effect=OSError("no")):
            at._fsync_dir(self.state)

    def test_unreadable_closed_and_foreign_turn_files_are_never_bound(self):
        self.assertIsNone(at.read_turn_context(self.state / "nope.json"))
        ctx = _ctx(self.state)
        path = at.write_turn_context(self.state, ctx)
        (self.state / "turns" / f"{ctx['turn_id']}.closed").touch()
        self.assertIsNone(at.open_turn_for_task(self.state, "tsk_A"), "closed but not yet unlinked")
        forged = self.state / "turns" / f"tsk_A_g2_{'A' * 26}.json"
        forged.write_text(json.dumps({"turn_id": forged.stem, "task_id": "tsk_B", "created_at_ms": 9}))
        self.assertIsNone(at.open_turn_for_task(self.state, "tsk_A"), "names task A, says task B")
        at.close_turn(self.state, ctx["turn_id"])
        at.close_turn(self.state, ctx["turn_id"])
        self.assertFalse(path.exists())

    def test_a_turn_closed_once_closes_again_without_error(self):
        ctx = _ctx(self.state)
        path = at.write_turn_context(self.state, ctx)
        self.assertTrue(at.close_turn(self.state, ctx["turn_id"]))
        closed = self.state / "turns" / f"{ctx['turn_id']}.closed"
        self.assertEqual(stat.S_IMODE(closed.stat().st_mode), 0o400)
        path.write_text(json.dumps(ctx))                    # its turn file left by an interrupted close
        self.assertTrue(at.close_turn(self.state, ctx["turn_id"]), "a second close is no error")
        self.assertFalse(path.exists(), "and it still drops the turn file")
        self.assertTrue(at.is_closed(self.state, ctx["turn_id"]))

    def test_a_dangling_closed_entry_is_no_fence_and_keeps_the_turn_file(self):
        ctx = _ctx(self.state)
        path = at.write_turn_context(self.state, ctx)
        closed = self.state / "turns" / f"{ctx['turn_id']}.closed"
        closed.symlink_to(self.state / "missing-fence")
        with self.assertRaises(OSError):
            at.close_turn(self.state, ctx["turn_id"])
        self.assertTrue(path.exists(), "its turn file stays, so the close is retried")
        self.assertFalse(at.is_closed(self.state, ctx["turn_id"]), "and nothing reads it as fenced")

    def test_odd_journal_lines_and_outcome_shapes(self):
        turn = _ctx(self.state)["turn_id"]
        at.room_actions_path(self.state).write_text(
            "[1, 2]\n" + json.dumps({**_intent(turn, "x", status="done")}) + "\n"
            + json.dumps({"record_type": at.OUTCOME, "turn_id": turn, "seq": "x",
                          "operation_id": f"op_{turn}_x", "operation_status": "succeeded",
                          "applied_execution_phase": "responded"}) + "\n")
        v = at.classify_turn(at.read_turn_records(self.state, turn))
        self.assertEqual(v.outcome, at.TERMINAL_CONFIRMED, "a phase alone says terminal")


class WindowsTurnRemoval(unittest.TestCase):
    """Exercise refusal paths even on runners without Win32."""

    def setUp(self):
        import ctypes
        self.seen = SimpleNamespace(st_mode=stat.S_IFREG, st_dev=1, st_ino=2,
                                    st_file_attributes=stat.FILE_ATTRIBUTE_READONLY)
        self.win, self.crt = mock.Mock(), mock.Mock()
        self.win.CreateFile.return_value = 42
        self.crt.open_osfhandle.return_value = 7
        api = mock.Mock(wraps=ctypes)
        api.WinDLL = mock.Mock()
        api.get_last_error = mock.Mock(return_value=5)
        api.WinError = mock.Mock(return_value=PermissionError("access denied"))
        self.dispose = api.WinDLL.return_value.SetFileInformationByHandle
        self.fs = mock.Mock(wraps=os, name="filesystem")
        self.fs.name, self.fs.path = "nt", os.path
        self.fs.lstat.return_value = self.fs.fstat.return_value = self.seen
        self.fs.close, self.fs.unlink = mock.Mock(), mock.Mock()
        modules = mock.patch.dict(sys.modules, _winapi=self.win, msvcrt=self.crt, ctypes=api)
        platform = mock.patch.object(at, "os", self.fs)
        modules.start()
        self.addCleanup(modules.stop)
        platform.start()
        self.addCleanup(platform.stop)

    def test_disposes_the_checked_handle_without_chmod(self):
        at._unlink_context("turn.json")
        self.fs.fstat.assert_called_once_with(7)
        handle, info, data, size = self.dispose.call_args.args
        self.assertEqual((handle, info, data._obj.value, size), (42, 21, 0x13, 4))
        self.fs.close.assert_called_once_with(7)
        self.fs.chmod.assert_not_called()
        self.fs.unlink.assert_not_called()

    def test_substitution_or_reparse_point_refuses_removal(self):
        reparse = stat.FILE_ATTRIBUTE_READONLY | stat.FILE_ATTRIBUTE_REPARSE_POINT
        changes = (dict(st_ino=3), dict(st_file_attributes=reparse), dict(st_file_attributes=0))
        for change in changes:
            with self.subTest(change=change), self.assertRaises(OSError):
                self.fs.fstat.return_value = SimpleNamespace(**{**vars(self.seen), **change})
                at._unlink_context("temp", self.seen)
        self.dispose.assert_not_called()
        self.fs.unlink.assert_not_called()
        self.assertEqual(self.fs.close.call_count, len(changes))

    def test_denied_removal_propagates_and_invalid_descriptor_releases_handle(self):
        self.dispose.return_value = 0
        with self.assertRaises(PermissionError):
            at._unlink_context("temp", self.seen)
        self.crt.open_osfhandle.side_effect = OSError("no descriptor")
        with self.assertRaisesRegex(OSError, "no descriptor"):
            at._unlink_context("turn.json")
        self.fs.close.assert_called_once_with(7)
        self.win.CloseHandle.assert_called_once_with(42)
        self.fs.chmod.assert_not_called()
        self.fs.unlink.assert_not_called()


class CloseUnderJournalLock(unittest.TestCase):
    """The .closed marker is written under the proxy's room-actions.jsonl.lock."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.ctx = _ctx(self.state)
        at.write_turn_context(self.state, self.ctx)
        self.lock = self.state / (at.ROOM_ACTIONS_NAME + ".lock")

    def hold(self, pid):
        self.lock.write_text(f"{pid} proxytoken {int(time.time() * 1000)}")

    def test_a_close_takes_and_releases_the_lock(self):
        seen = []
        real_open = os.open

        def spy(path, flags, *a):
            if str(path).endswith(".closed"):
                seen.append(self.lock.read_text().split()[0])
            return real_open(path, flags, *a)
        with mock.patch.object(at.os, "open", spy):
            self.assertTrue(at.close_turn(self.state, self.ctx["turn_id"]))
        self.assertEqual(seen, [str(os.getpid())], "the marker is written while this process holds the lock")
        self.assertFalse(self.lock.exists())
        self.assertTrue(at.is_closed(self.state, self.ctx["turn_id"]))

    def test_a_live_holder_is_waited_on_and_the_marker_lands_after_its_release(self):
        self.hold(os.getpid())
        done = threading.Event()
        threading.Thread(target=lambda: (at.close_turn(self.state, self.ctx["turn_id"]), done.set()),
                         daemon=True).start()
        time.sleep(0.3)
        self.assertFalse(at.is_closed(self.state, self.ctx["turn_id"]), "no close inside the proxy's section")
        self.lock.unlink()
        self.assertTrue(done.wait(2))
        self.assertTrue(at.is_closed(self.state, self.ctx["turn_id"]))

    def test_a_live_holder_past_the_wait_changes_nothing_and_a_later_close_lands(self):
        self.hold(os.getpid())
        start = time.monotonic()
        with mock.patch.object(at, "JOURNAL_LOCK_WAIT_S", 0.2):
            self.assertFalse(at.close_turn(self.state, self.ctx["turn_id"]))
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertFalse(at.is_closed(self.state, self.ctx["turn_id"]), "never closed outside the lock")
        self.assertTrue(at._turn_path(self.state, self.ctx["turn_id"], ".json").exists(), "the retry record")
        self.assertIn("proxytoken", self.lock.read_text(), "a live holder's lock is never broken")
        self.lock.unlink()
        self.assertTrue(at.close_turn(self.state, self.ctx["turn_id"]))
        self.assertTrue(at.is_closed(self.state, self.ctx["turn_id"]))

    def test_lock_edges(self):
        with mock.patch.object(at.os, "kill", side_effect=PermissionError):
            self.assertTrue(at._pid_alive(1), "another user's live process is alive")
        at._unlink_if_holding(self.lock, "1 t 2")          # already gone
        self.hold(4242)
        at._unlink_if_holding(self.lock, "1 t 2")
        self.assertTrue(self.lock.exists(), "another holder's lock stays")
        at._release_journal_lock(None)
        self.lock.unlink()
        self.lock.mkdir()                                   # unreadable: waited on, never broken
        with mock.patch.object(at, "JOURNAL_LOCK_WAIT_S", 0.05):
            self.assertIsNone(at._take_journal_lock(self.state))
        self.lock.rmdir()
        real_open, calls = os.open, []

        def vanishing(path, flags, *a):              # released between the O_EXCL refusal and the read
            calls.append(path)
            if len(calls) == 1:
                raise FileExistsError(path)
            return real_open(path, flags, *a)
        with mock.patch.object(at.os, "open", vanishing):
            held = at._take_journal_lock(self.state)
        self.assertIsNotNone(held)
        at._release_journal_lock(held)
        self.assertFalse(self.lock.exists())

    def test_the_default_wait_is_two_seconds(self):
        self.assertEqual(at.JOURNAL_LOCK_WAIT_S, 2.0)

    def test_a_dead_holder_is_broken(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        self.hold(proc.pid)
        self.assertTrue(at.close_turn(self.state, self.ctx["turn_id"]))
        self.assertFalse(self.lock.exists())

    def test_a_half_written_lock_is_waited_on_not_broken(self):
        self.lock.write_text("")
        with mock.patch.object(at, "JOURNAL_LOCK_WAIT_S", 0.1):
            self.assertFalse(at.close_turn(self.state, self.ctx["turn_id"]))
        self.assertTrue(self.lock.exists())
        self.assertFalse(at.is_closed(self.state, self.ctx["turn_id"]))


class TurnGate(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.turn = _ctx(self.state)["turn_id"]

    def _verdict(self, stdout="the answer", **kw):
        return at.classify_turn(at.read_turn_records(self.state, self.turn), stdout=stdout, **kw)

    def test_case1_text_only_turn_may_send_stdout(self):
        _journal(self.state, _intent("someone_else_g1_X", 1))
        v = self._verdict(server_operation_count=0)
        self.assertEqual((v.outcome, v.may_send_stdout, v.intent_count),
                         (at.INCOMPLETE_OR_ERROR, True, 0))
        self.assertFalse(self._verdict(stdout="  \n", server_operation_count=0).may_send_stdout)

    def test_case1_needs_core_api_to_confirm_zero_operations(self):
        self.assertFalse(self._verdict().may_send_stdout, "unknown server count")
        self.assertFalse(self._verdict(server_operation_count=1).may_send_stdout)

    def test_an_unbound_intent_since_the_turn_began_blocks_case1(self):
        unbound = {**_intent(self.turn, 1), "turn_id": None}
        _journal(self.state, {**unbound, "ts": 100.0})
        recs = at.read_turn_records(self.state, self.turn, issued_at=200.0)
        self.assertTrue(at.classify_turn(recs, stdout="x", server_operation_count=0).may_send_stdout,
                        "an unbound intent from before the turn does not count")
        _journal(self.state, {**unbound, "ts": 300.0})
        recs = at.read_turn_records(self.state, self.turn, issued_at=200.0)
        self.assertFalse(at.classify_turn(recs, stdout="x", server_operation_count=0).may_send_stdout)

    def test_turn_gate_suppresses_stdout_when_dispatch_intent_exists(self):
        _journal(self.state, _intent(self.turn, 1))
        records = at.read_turn_records(self.state, self.turn)
        self.assertEqual(len(at.unmatched_intents(records)), 1)
        v = at.classify_turn(records, stdout="the answer")
        self.assertEqual((v.outcome, v.may_send_stdout), (at.INCOMPLETE_OR_ERROR, False))
        _journal(self.state, _outcome(self.turn, 1))
        v = self._verdict()
        self.assertEqual((v.outcome, v.may_send_stdout), (at.INCOMPLETE_OR_ERROR, False))
        _journal(self.state, _intent(self.turn, 2, status="done"),
                 _outcome(self.turn, 2, op_status="failed", requested="done"))
        self.assertFalse(self._verdict().may_send_stdout)

    def test_terminal_confirmed_never_sends_stdout(self):
        _journal(self.state, _intent(self.turn, 1, status="done"),
                 _outcome(self.turn, 1, phase="responded", terminal=True, requested="done"))
        v = self._verdict()
        self.assertEqual((v.outcome, v.may_send_stdout), (at.TERMINAL_CONFIRMED, False))

    def test_turn_gate_durably_suspended_on_waiting_input_and_202(self):
        _journal(self.state, _intent(self.turn, 1, action="room.question.ask"),
                 _outcome(self.turn, 1, phase="waiting_input", blockers=1))
        v = self._verdict()
        self.assertEqual((v.outcome, v.may_send_stdout), (at.DURABLY_SUSPENDED, False))

        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        _journal(state, _intent(turn, 1, status="done"),
                 _outcome(turn, 1, op_status="accepted", requested="done"))
        v = at.classify_turn(at.read_turn_records(state, turn), stdout="x")
        self.assertEqual((v.outcome, v.may_send_stdout), (at.DURABLY_SUSPENDED, False))

    def test_a_resolved_blocker_is_not_a_suspension(self):
        _journal(self.state, _intent(self.turn, 1, action="room.question.ask"),
                 _outcome(self.turn, 1, phase="waiting_input", blockers=1),
                 _intent(self.turn, 2), _outcome(self.turn, 2, phase="working"))
        self.assertEqual(self._verdict().outcome, at.INCOMPLETE_OR_ERROR)
        _journal(self.state, _intent(self.turn, 3), _outcome(self.turn, 3, phase="working"))
        v = self._verdict(server_state={"terminal": False, "execution_phase": "waiting_input",
                                        "active_blocker_count": 1})
        self.assertEqual(v.outcome, at.DURABLY_SUSPENDED, "the task row is authoritative")

    def test_reconciled_outcome_fills_an_unmatched_intent(self):
        _journal(self.state, _intent(self.turn, 1, status="done"))
        records = at.read_turn_records(self.state, self.turn)
        rec = {"operation_id": f"op_{self.turn}_1", "operation_status": "succeeded",
               "applied_execution_phase": "responded", "applied_terminal": True}
        self.assertEqual(at.classify_turn(records, reconciled=[rec]).outcome, at.TERMINAL_CONFIRMED)
        unknown = {**rec, "operation_status": "dispatched_unknown", "applied_terminal": False}
        v = at.classify_turn(records, stdout="x", reconciled=[unknown])
        self.assertEqual((v.outcome, v.may_send_stdout), (at.INCOMPLETE_OR_ERROR, False))

    def test_unreadable_journal_or_closed_task_fails_closed(self):
        at.room_actions_path(self.state).mkdir()
        v = self._verdict()
        self.assertEqual((v.outcome, v.may_send_stdout), (at.INCOMPLETE_OR_ERROR, False))
        os.rmdir(at.room_actions_path(self.state))
        v = self._verdict(server_state={"terminal": True, "execution_phase": "cancelled"})
        self.assertFalse(v.may_send_stdout)

    def test_rotated_journal_is_read(self):
        rotated = at.room_actions_path(self.state).with_name(at.ROOM_ACTIONS_NAME + ".1")
        rotated.write_text(json.dumps(_intent(self.turn, 1)) + "\nnot json\n")
        self.assertFalse(self._verdict().may_send_stdout)

    def test_legacy_effective_task_status_outcome(self):
        _journal(self.state, _intent(self.turn, 1, status="done"),
                 {"record_type": at.OUTCOME, "turn_id": self.turn, "seq": 1,
                  "operation_id": f"op_{self.turn}_1", "operation_status": "succeeded",
                  "effective_task_status": "done"})
        self.assertEqual(self._verdict().outcome, at.TERMINAL_CONFIRMED)



class AnsweredInJournal(unittest.TestCase):
    """A succeeded answer is True, a failed one False; anything that cannot be told is None."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp())

    def answer(self, tid, op, status=None):
        recs = [{"record_type": at.INTENT, "task_id": tid, "operation_id": op, "action": "room.question.answer",
                 "question_id": "rq"}]
        if status:
            recs.append({"record_type": at.OUTCOME, "task_id": tid, "operation_id": op, "operation_status": status})
        _journal(self.state, *recs)

    def test_each_outcome_reads_as_answered_not_answered_or_unknown(self):
        self.assertFalse(at.answered_in_journal(self.state, "tsk_A", "rq"), "no journal: not answered")
        self.answer("tsk_A", "op1", "failed")
        self.assertFalse(at.answered_in_journal(self.state, "tsk_A", "rq"))
        self.answer("tsk_B", "op2")
        self.assertIsNone(at.answered_in_journal(self.state, "tsk_B", "rq"), "sent, outcome unknown")
        self.answer("tsk_C", "op3", "succeeded")
        self.assertTrue(at.answered_in_journal(self.state, "tsk_C", "rq"))
        _journal(self.state, {"record_type": at.INTENT, "task_id": "tsk_D", "operation_id": "op4",
                              "action": "room.message.send"})
        self.assertFalse(at.answered_in_journal(self.state, "tsk_D", "rq"), "another action is not an answer")

    def test_an_answer_counts_only_for_the_question_it_names(self):
        def sent(tid, op, status, **q):
            _journal(self.state, {"record_type": at.INTENT, "task_id": tid, "operation_id": op,
                                  "action": "room.question.answer", **q},
                     {"record_type": at.OUTCOME, "task_id": tid, "operation_id": op, "operation_status": status})
        sent("tsk_Q", "q1", "succeeded", question_id="rq_other")
        self.assertIs(at.answered_in_journal(self.state, "tsk_Q", "rq"), False, "another question's answer")
        self.assertIs(at.answered_in_journal(self.state, "tsk_Q", "rq_other"), True)
        sent("tsk_Q", "q2", "succeeded", arguments={"question_id": "rq_args"})
        self.assertIs(at.answered_in_journal(self.state, "tsk_Q", "rq_args"), True, "named in its arguments")
        sent("tsk_L", "l1", "succeeded")
        self.assertIsNone(at.answered_in_journal(self.state, "tsk_L", "rq"), "a legacy answer naming no question")
        sent("tsk_M", "m1", "failed")
        self.assertIs(at.answered_in_journal(self.state, "tsk_M", "rq"), False, "a failed one is no answer at all")

    def test_a_rotation_mid_read_never_loses_an_answer(self):
        self.answer("tsk_R", "r1", "succeeded")
        live = at.room_actions_path(self.state)
        real, rotations = Path.read_text, []

        def rotating(path, *a, **k):
            if path == live and len(rotations) < self.rotate_times:
                rotations.append(1)
                os.replace(live, live.with_name(live.name + ".1"))
                live.write_text("")
            return real(path, *a, **k)
        self.rotate_times = 1
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=rotating):
            self.assertIs(at.answered_in_journal(self.state, "tsk_R", "rq"), True, "re-read once the files hold still")
        self.rotate_times = at.JOURNAL_SNAPSHOT_TRIES + 1
        rotations.clear()
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=rotating):
            self.assertIsNone(at.answered_in_journal(self.state, "tsk_R", "rq"), "never still: cannot be told")

    def test_an_answer_seen_in_the_rotated_file_survives_a_rotation_that_drops_it(self):
        self.answer("tsk_K", "k1", "succeeded")
        live = at.room_actions_path(self.state)
        os.replace(live, live.with_name(live.name + ".1"))     # the answer is in .1
        live.write_text("")
        real, done = Path.read_text, []

        def rotating(path, *a, **k):
            out = real(path, *a, **k)
            if path == live and not done:              # after .1 was read: rotate again, dropping it
                done.append(1)
                os.replace(live, live.with_name(live.name + ".1"))
                live.write_text("")
            return out
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=rotating):
            self.assertIs(at.answered_in_journal(self.state, "tsk_K", "rq"), True, "what an earlier read saw is kept")

    def test_disagreeing_question_ids_or_odd_shapes_read_as_unknown_never_raise(self):
        _journal(self.state, {"record_type": at.INTENT, "task_id": "tsk_D", "operation_id": "d1",
                              "action": "room.question.answer", "question_id": "rq",
                              "arguments": {"question_id": "rq_other"}},
                 {"record_type": at.OUTCOME, "task_id": "tsk_D", "operation_id": "d1", "operation_status": "succeeded"})
        self.assertIsNone(at.answered_in_journal(self.state, "tsk_D", "rq"), "it may have answered either")
        self.assertIs(at.answer_question_id({"question_id": "rq", "arguments": {"question_id": "rq"}}), "rq")
        for i, (op, status) in enumerate((("e1", ["failed"]), ("e2", {"s": 1}), (["e3"], "failed"), ({"x": 1}, "succeeded"))):
            with self.subTest(op=op, status=status):
                tid = f"tsk_E{i}"
                _journal(self.state, {"record_type": at.INTENT, "task_id": tid, "operation_id": op,
                                      "action": "room.question.answer", "question_id": "rq"},
                         {"record_type": at.OUTCOME, "task_id": tid, "operation_id": op, "operation_status": status})
                self.assertIsNone(at.answered_in_journal(self.state, tid, "rq"))

    def test_only_a_definite_failure_reads_as_not_answered(self):
        for i, status in enumerate(("dispatched_unknown", "accepted", "running", "timeout", "", None, 7)):
            with self.subTest(status=status):
                tid = f"tsk_S{i}"
                _journal(self.state, {"record_type": at.INTENT, "task_id": tid, "operation_id": f"s{i}",
                                      "action": "room.question.answer", "question_id": "rq"},
                         {"record_type": at.OUTCOME, "task_id": tid, "operation_id": f"s{i}",
                          "operation_status": status})
                self.assertIsNone(at.answered_in_journal(self.state, tid, "rq"), "its answer may have been applied")
        self.answer("tsk_F", "f1", "failed")
        self.assertIs(at.answered_in_journal(self.state, "tsk_F", "rq"), False)

    def test_a_damaged_or_unreadable_journal_is_unknown_only_for_the_task_it_names(self):
        path = at.room_actions_path(self.state)
        path.write_text('{"task_id": "tsk_A", "record\n\n{"task_id": "tsk_Z"}\n')
        self.assertIsNone(at.answered_in_journal(self.state, "tsk_A", "rq"))
        self.assertFalse(at.answered_in_journal(self.state, "tsk_B", "rq"), "another task's damage is not its")
        path.write_text('{"task_id": "tsk_A", "record_type": "dispatch_intent"}\n{"task_id": "tsk_A", "parti')
        self.assertIsNone(at.answered_in_journal(self.state, "tsk_A", "rq"), "an append in progress may be its answer")
        self.assertFalse(at.answered_in_journal(self.state, "tsk_B", "rq"), "a fresh partial line of another task is not")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
            self.assertIsNone(at.answered_in_journal(self.state, "tsk_A", "rq"))


class ResultFileDecision(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.turn = _ctx(self.state)["turn_id"]

    def _decide(self, body="final answer", **kw):
        return at.result_file_decision(at.read_turn_records(self.state, self.turn), body, **kw)

    def test_a_deliberate_result_after_progress_messages_is_posted(self):
        _journal(self.state, {**_intent(self.turn, 1), "body_sha256": at.body_sha256("on it")},
                 _outcome(self.turn, 1))
        d = self._decide()
        self.assertEqual((d.action, d.fields), (at.POST, {"status": "completed"}))

    def test_a_result_already_sent_as_a_room_message_is_not_resent(self):
        for outcome in ([_outcome(self.turn, 1)], [_outcome(self.turn, 1, op_status="dispatched_unknown")], []):
            with self.subTest(outcome=outcome):
                state = Path(tempfile.mkdtemp())
                turn = _ctx(state)["turn_id"]
                _journal(state, {**_intent(turn, 1), "body_sha256": at.body_sha256(" final answer\n")},
                         *[{**o, "turn_id": turn, "operation_id": f"op_{turn}_1"} for o in outcome])
                d = at.result_file_decision(at.read_turn_records(state, turn), "final answer")
                self.assertEqual(d.fields, {"status": "completed", "no_send": True})

    def test_terminal_turn_or_closed_task_settles_without_posting(self):
        _journal(self.state, _intent(self.turn, 1, status="done"),
                 _outcome(self.turn, 1, phase="responded", terminal=True, requested="done"))
        self.assertEqual(self._decide().action, at.SETTLE)
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        d = at.result_file_decision(at.read_turn_records(state, turn), "x",
                                    server_state={"terminal": True, "execution_phase": "cancelled"})
        self.assertEqual(d.action, at.SETTLE)

    def test_a_suspended_turn_is_never_posted_as_completed(self):
        cases = [dict(phase="waiting_input", blockers=1), dict(phase="input_ready", blockers=0),
                 dict(phase="working", blockers=2), dict(phase="waiting_input", blockers=0)]
        for case in cases:
            with self.subTest(**case):
                state = Path(tempfile.mkdtemp())
                turn = _ctx(state)["turn_id"]
                _journal(state, _intent(turn, 1, action="room.question.ask"), _outcome(turn, 1, **case))
                for body, no_send in (("I asked the owner", False), ("", True)):
                    d = at.result_file_decision(at.read_turn_records(state, turn), body, no_send=no_send)
                    self.assertEqual((d.action, d.fields), (at.POST, {"status": "waiting_input", "no_send": True}))

    def test_a_turn_closed_terminally_through_mcp_skips_the_result_file(self):
        for phase in ("responded", "suppressed", "consolidated"):
            with self.subTest(phase=phase):
                state = Path(tempfile.mkdtemp())
                turn = _ctx(state)["turn_id"]
                _journal(state, _intent(turn, 1, status="done"),
                         _outcome(turn, 1, phase=phase, terminal=True, requested="done"))
                d = at.result_file_decision(at.read_turn_records(state, turn), "final answer")
                self.assertEqual((d.action, d.fields), (at.SETTLE, {}))

    def test_a_lost_or_unknown_ask_outcome_is_never_posted_as_the_reply(self):
        for outcome in (None, "dispatched_unknown"):
            with self.subTest(outcome=outcome):
                state = Path(tempfile.mkdtemp())
                turn = _ctx(state)["turn_id"]
                recs = [_intent(turn, 1, action="room.question.ask")]
                if outcome:
                    recs.append(_outcome(turn, 1, op_status=outcome))
                _journal(state, *recs)
                d = at.result_file_decision(at.read_turn_records(state, turn), "I asked which colour")
                self.assertEqual((d.action, d.fields), (at.POST, {"status": "waiting_input", "no_send": True}))
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        _journal(state, _intent(turn, 1, action="room.question.ask"))
        failed = {"operation_id": f"op_{turn}_1", "operation_status": "failed", "turn_id": turn, "seq": 1}
        self.assertEqual(at.result_file_decision(at.read_turn_records(state, turn), "I asked",
                                                 reconciled=[failed]).fields,
                         {"status": "failed", "no_send": True}, "the ask failed: 'I asked' is never the reply")
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        _journal(state, _intent(turn, 1, action="room.question.ask"), _outcome(turn, 1, op_status="failed"))
        self.assertEqual(at.result_file_decision(at.read_turn_records(state, turn), "I asked").fields,
                         {"status": "failed", "no_send": True}, "a failed ask in the journal itself")
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        _journal(state, _intent(turn, 1), _outcome(turn, 1, op_status="dispatched_unknown"))
        self.assertEqual(at.result_file_decision(at.read_turn_records(state, turn), "the answer").fields,
                         {"status": "completed"}, "a lost message send is not a question")

    def test_an_outcome_whose_task_the_ledger_does_not_know_is_unknown_not_terminal_or_suspended(self):
        def unknown(turn, seq, action="room.message.send", status="done"):
            return {"record_type": at.OUTCOME, "turn_id": turn, "seq": seq, "action": action,
                    "operation_id": f"op_{turn}_{seq}", "operation_status": "succeeded",
                    "requested_task_status": status, "task": None, "applied_execution_phase": None,
                    "applied_terminal": None, "active_blocker_count": None, "blocker_id": None,
                    "effective_task_status": "done"}
        for action in ("room.message.send", "room.question.ask"):
            with self.subTest(action=action):
                state = Path(tempfile.mkdtemp())
                turn = _ctx(state)["turn_id"]
                _journal(state, _intent(turn, 1, status="done", action=action), unknown(turn, 1, action))
                recs = at.read_turn_records(state, turn)
                self.assertEqual(at.classify_turn(recs).outcome, at.INCOMPLETE_OR_ERROR)
                d = at.result_file_decision(recs, "final answer")
                self.assertEqual((d.action, d.fields), (at.POST, {"status": "completed"}),
                                 "no skip, no waiting_input: the result file is posted")
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        _journal(state, {**_intent(turn, 1, status="done"), "body_sha256": at.body_sha256("final answer")},
                 unknown(turn, 1))
        d = at.result_file_decision(at.read_turn_records(state, turn), "final answer")
        self.assertEqual(d.fields, {"status": "completed", "no_send": True}, "the dedupe still applies")

    def test_a_corrupt_journal_line_is_unreadable_not_absent(self):
        valid = {**_intent(self.turn, 1), "body_sha256": at.body_sha256("final answer")}
        line = json.dumps({"ts": 1.0, **valid})
        path = at.room_actions_path(self.state)
        path.write_text(line + "\n")
        self.assertEqual(self._decide().fields, {"status": "completed", "no_send": True})
        path.write_text(line[:-2] + "\n")
        d = self._decide()
        self.assertEqual(d.fields, {"status": "failed", "no_send": True}, "never read as no send")
        path.write_text(line[:-2] + "\n" + json.dumps({"ts": 1.0, **_intent("other_g1_X", 1)}) + "\n")
        self.assertEqual(self._decide().fields, {"status": "failed", "no_send": True}, "mid-file too")

    def test_a_reply_sent_under_an_earlier_generation_is_not_sent_again(self):
        g1 = _ctx(self.state, gen=1)["turn_id"]
        g2 = _ctx(self.state, gen=2)["turn_id"]
        _journal(self.state, {**_intent(g1, 1), "body_sha256": at.body_sha256("final answer")},
                 {**_intent("tsk_B_g1_X", 1), "body_sha256": at.body_sha256("other answer")})
        records = at.read_turn_records(self.state, g2, task_id="tsk_A")
        self.assertEqual(at.result_file_decision(records, "final answer").fields,
                         {"status": "completed", "no_send": True})
        self.assertEqual(at.result_file_decision(records, "a new answer").fields, {"status": "completed"})
        other = at.read_turn_records(self.state, "tsk_B_g2_Y", task_id="tsk_B")
        self.assertEqual(at.result_file_decision(other, "final answer").fields, {"status": "completed"},
                         "another task's send never counts")

    def test_an_earlier_generations_failed_send_does_not_silence_the_new_reply(self):
        g1 = _ctx(self.state, gen=1)["turn_id"]
        g2 = _ctx(self.state, gen=2)["turn_id"]
        sent = {**_intent(g1, 1), "body_sha256": at.body_sha256("final answer")}
        for status, silenced in (("failed", False), ("rejected", False), ("succeeded", True),
                                 ("dispatched_unknown", True), (None, True)):
            with self.subTest(status=status):
                at.room_actions_path(self.state).unlink(missing_ok=True)
                _journal(self.state, sent, *([_outcome(g1, 1, op_status=status)] if status else []))
                d = at.result_file_decision(at.read_turn_records(self.state, g2, task_id="tsk_A"), "final answer")
                self.assertEqual(d.fields, {"status": "completed", "no_send": True} if silenced
                                 else {"status": "completed"})

    def test_a_stale_torn_line_with_no_turn_is_skipped_not_a_crash(self):
        path = at.room_actions_path(self.state)
        path.write_text('{"record_type": "dispatch_intent", "turn_id": "other_g1_X", "task_id": "oth\n')
        old = time.time() - at.PARTIAL_LINE_GRACE_S - 5
        os.utime(path, (old, old))
        recs = at.read_turn_records(self.state, None, None, task_id="tsk_A")
        self.assertTrue(recs.readable, "no turn of its own: another task's torn line is skipped")
        path.write_text('{"record_type": "dispatch_intent", "task_id": "tsk_A", "x\n')
        os.utime(path, (old, old))
        self.assertFalse(at.read_turn_records(self.state, None, None, task_id="tsk_A").readable)

    def test_another_tasks_torn_line_is_skipped(self):
        torn = json.dumps({"ts": 1.0, **_intent("other_g1_X", 1), "task_id": "other"})[:-2]
        valid = json.dumps({"ts": 1.0, **_intent(self.turn, 1), "body_sha256": at.body_sha256("final answer")})
        path = at.room_actions_path(self.state)
        path.write_text(torn + "\n" + valid + "\n")
        old = time.time() - at.PARTIAL_LINE_GRACE_S - 5
        os.utime(path, (old, old))
        self.assertEqual(self._decide().fields, {"status": "completed", "no_send": True},
                         "one task's torn append never fails every other task")
        self.assertTrue(at.read_turn_records(self.state, self.turn).readable)
        path.write_text(json.dumps({"ts": 1.0, "task_id": "tsk_A", "record_type": at.INTENT})[:-3] + "\n" + valid + "\n")
        self.assertFalse(at.read_turn_records(self.state, self.turn, task_id="tsk_A").readable,
                         "a torn line naming this task still fails it closed")

    def test_an_append_in_progress_defers_and_a_stale_one_is_corruption(self):
        path = at.room_actions_path(self.state)
        path.write_text(json.dumps({"ts": 1.0, **_intent(self.turn, 1)})[:-2])
        d = self._decide()
        self.assertEqual((d.action, d.fields), (at.DEFER, {}), "the proxy may still be writing it")
        self.assertFalse(at.classify_turn(at.read_turn_records(self.state, self.turn), stdout="x",
                                          server_operation_count=0).may_send_stdout)
        old = time.time() - at.PARTIAL_LINE_GRACE_S - 5
        os.utime(path, (old, old))
        self.assertEqual(self._decide().fields, {"status": "failed", "no_send": True})

    def test_unbound_records_naming_the_task_belong_to_its_turn(self):
        def unbound(rec, ts=300.0):
            return {**rec, "turn_id": None, "task_id": "tsk_A", "ts": ts}
        _journal(self.state, unbound({**_intent(self.turn, 1), "body_sha256": at.body_sha256("final answer")}))
        recs = at.read_turn_records(self.state, self.turn, issued_at=200.0, task_id="tsk_A")
        self.assertEqual((len(recs.intents), recs.unbound_intents), (1, ()))
        self.assertEqual(at.result_file_decision(recs, "final answer").fields,
                         {"status": "completed", "no_send": True})
        _journal(self.state, unbound(_outcome(self.turn, 1, phase="responded", terminal=True, requested="done")))
        recs = at.read_turn_records(self.state, self.turn, issued_at=200.0, task_id="tsk_A")
        self.assertEqual(at.result_file_decision(recs, "final answer").action, at.SETTLE)
        self.assertEqual(at.read_turn_records(self.state, self.turn, issued_at=400.0, task_id="tsk_A").intents,
                         [], "records from before the window are not this turn's")
        other = at.read_turn_records(self.state, self.turn, issued_at=200.0, task_id="tsk_B")
        self.assertEqual((other.intents, len(other.unbound_intents)), ([], 1))

    def test_suspended_no_send_and_unreadable(self):
        _journal(self.state, _intent(self.turn, 1, action="room.question.ask"),
                 _outcome(self.turn, 1, phase="waiting_input", blockers=1))
        self.assertEqual(self._decide().fields, {"status": "waiting_input", "no_send": True})
        state = Path(tempfile.mkdtemp())
        turn = _ctx(state)["turn_id"]
        recs = at.read_turn_records(state, turn)
        self.assertEqual(at.result_file_decision(recs, "", no_send=True).fields,
                         {"status": "no_action_needed"})
        at.room_actions_path(state).mkdir()
        self.assertEqual(at.result_file_decision(at.read_turn_records(state, turn), "x").fields,
                         {"status": "failed", "no_send": True})



class AnswerOutcomes(unittest.TestCase):
    """An answer to another task's question never rules this task's turn."""

    def recs(self, *outcomes, action="room.question.answer"):
        intents = [{"record_type": at.INTENT, "turn_id": "t", "seq": o["seq"],
                    "operation_id": o["operation_id"], "action": action} for o in outcomes]
        return at.TurnRecords(intents, list(outcomes), True, (), False)

    def test_another_tasks_input_ready_does_not_suspend_this_one(self):
        other = {**_outcome("t", 1, phase="input_ready"), "task_id": "tsk_asker"}
        v = at.classify_turn(self.recs(other), stdout="ok", task_id="tsk_me")
        self.assertNotEqual(v.outcome, at.DURABLY_SUSPENDED)
        d = at.result_file_decision(self.recs(other), "Answered blue.", task_id="tsk_me")
        self.assertEqual((d.action, d.fields), (at.POST, {"status": "completed"}))

    def test_an_answer_outcome_tagged_with_this_task_still_never_rules_it(self):
        # The proxy tags the record with the caller's task, while the applied state is the asker's.
        for applied in ({"phase": "input_ready"}, {"phase": "completed", "terminal": True}):
            with self.subTest(applied=applied):
                ans = {**_outcome("t", 1, **applied), "task_id": "tsk_me", "action": "room.question.answer"}
                v = at.classify_turn(self.recs(ans), stdout="ok", task_id="tsk_me")
                self.assertNotIn(v.outcome, (at.DURABLY_SUSPENDED, at.TERMINAL_CONFIRMED))
                d = at.result_file_decision(self.recs(ans), "Answered blue.", task_id="tsk_me")
                self.assertEqual((d.action, d.fields), (at.POST, {"status": "completed"}))

    def test_an_answer_outcome_without_its_own_action_field_still_never_rules_it(self):
        # The action may sit on the intent only; the outcome is matched to it by operation_id.
        ans = {**_outcome("t", 1, phase="input_ready"), "task_id": "tsk_me"}
        self.assertNotIn("action", ans)
        v = at.classify_turn(self.recs(ans), stdout="ok", task_id="tsk_me")
        self.assertNotEqual(v.outcome, at.DURABLY_SUSPENDED)
        d = at.result_file_decision(self.recs(ans), "Answered blue.", task_id="tsk_me")
        self.assertEqual((d.action, d.fields), (at.POST, {"status": "completed"}))

    def test_its_own_ask_still_suspends_it(self):
        own = {**_outcome("t", 1, phase="input_ready"), "task_id": "tsk_me"}
        ask = "room.question.ask"
        self.assertEqual(at.classify_turn(self.recs(own, action=ask), task_id="tsk_me").outcome,
                         at.DURABLY_SUSPENDED)
        untagged = _outcome("t", 1, phase="input_ready")
        self.assertEqual(at.classify_turn(self.recs(untagged, action=ask), task_id="tsk_me").outcome,
                         at.DURABLY_SUSPENDED, "an outcome without a task_id is the turn's own")

    def test_another_tasks_terminal_or_reconciled_outcome_does_not_settle_this_one(self):
        other = {**_outcome("t", 1, phase="completed", terminal=True), "task_id": "tsk_asker"}
        self.assertNotEqual(at.classify_turn(self.recs(other), task_id="tsk_me").outcome, at.TERMINAL_CONFIRMED)
        rec = {**_outcome("t", 2, phase="input_ready"), "task_id": "tsk_asker"}
        v = at.classify_turn(self.recs(), reconciled=[rec], task_id="tsk_me")
        self.assertNotEqual(v.outcome, at.DURABLY_SUSPENDED)

if __name__ == "__main__":
    unittest.main()
