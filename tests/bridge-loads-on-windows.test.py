#!/usr/bin/env python3
"""The gateway bridge loads where Python has no fcntl and no directory descriptors, and what needs them refuses there."""
from __future__ import annotations

import contextlib
import errno
import os
import signal
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

from ag2_sparrow import (bounded_file_read, connect_common as cm, deleted_binding, delivery_destination,  # noqa: E402
                         gateway_instance, task_attempts, task_hold, team_result_guard)
from ag2_sparrow.delivery_core.contract import Defer  # noqa: E402

# The core loads its own copy of these two files from src/.
sys.path.insert(0, str(REPO / "src"))
import bounded_file_read as src_file_read  # noqa: E402
from policy.egress import result as src_result_guard  # noqa: E402

TID = "task-1"
# On a POSIX system, takes away what Windows lacks before anything of ours is imported.
LIKE_WINDOWS = """
import os, signal, subprocess, sys, types
if os.name != "nt":
    sys.modules["fcntl"] = None
    sys.modules["msvcrt"] = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=lambda *a: None)
    for owner, names in ((os, ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "fchmod")), (signal, ("SIGURG", "SIGCHLD"))):
        for name in names:
            delattr(owner, name)
"""


class without:
    """`owner` without `name`, as on Windows; nothing to do where it isn't there."""

    def __init__(self, owner, name):
        self.owner, self.name = owner, name

    def __enter__(self):
        self.had, self.value = hasattr(self.owner, self.name), getattr(self.owner, self.name, None)
        if self.had:
            delattr(self.owner, self.name)

    def __exit__(self, *exc):
        if self.had:
            setattr(self.owner, self.name, self.value)


def lock_now(fd):
    cm.fcntl.flock(fd, cm.fcntl.LOCK_EX | cm.fcntl.LOCK_NB)


@contextlib.contextmanager
def holding(path):
    """Another holder of the lock file at `path`."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock_now(fd)
        yield
    finally:
        os.close(fd)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) \
            else tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class Loads(Base):
    def test_turn_publication_and_close_preserve_read_only_links(self):
        import agent_turn
        from ag2_sparrow import agent_turn as packaged

        for turns in (agent_turn, packaged):
            with self.subTest(module=turns.__name__):
                state = self.dir / turns.__name__
                ctx = turns.build_turn_context(task_id="task-1", execution_generation=1, state_dir=state)
                path = turns.write_turn_context(state, ctx)
                with self.assertRaises(FileExistsError):
                    turns.write_turn_context(state, dict(ctx, room_id="other"))
                self.assertEqual(list(path.parent.iterdir()), [path])
                self.assertEqual(turns.read_turn_context(path), ctx)
                alias = state / "retained.json"
                os.link(path, alias)
                if os.name == "nt" and hasattr(os, "fchmod"):
                    self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
                    with self.assertRaises(PermissionError):
                        path.open("r+").close()
                self.assertTrue(turns.close_turn(state, ctx["turn_id"]))
                self.assertTrue(turns.is_closed(state, ctx["turn_id"]))
                self.assertFalse(path.exists())
                self.assertEqual(turns.read_turn_context(alias), ctx)
                if os.name == "nt" and hasattr(os, "fchmod"):
                    self.assertTrue(alias.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)

    def load(self, code):
        env = hermetic_env(self.dir, SUTANDO_WORKSPACE=self.dir / "ws", SUTANDO_TEST_MODE="1")
        done = subprocess.run([sys.executable, "-c", LIKE_WINDOWS + code], env=env, cwd=str(self.dir),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout.strip()[-6:]), (0, "loaded"), done.stderr[-2000:])

    def test_as_the_package_module(self):
        self.load(f"sys.path.insert(0, {str(REPO / 'packages' / 'ag2-sparrow')!r})\n"
                  "import ag2_sparrow.remote_gateway_bridge as b\nassert callable(b.main)\nprint('loaded')")

    def test_its_private_records_are_written_and_leave_nothing_behind(self):
        self.load(f"sys.path.insert(0, {str(REPO / 'packages' / 'ag2-sparrow')!r})\n"
                  "import json, ag2_sparrow.remote_gateway_bridge as b\n"
                  "record = b._STATE / 'private' / 'record.json'\nb._atomic_private_json(record, {'a': 1})\n"
                  "b._backup_tier_map_to_disk({'@a:x': 'team'})\n"
                  "assert json.loads(record.read_text()) == {'a': 1}, record\n"
                  "assert json.loads(b._TIER_MAP_BACKUP_FILE.read_text()) == {'@a:x': 'team'}\n"
                  "held = record.with_name('held.json')\n"
                  "assert b.task_attempts.write_if_absent(held, 'x', mode=0o600) is True and held.read_text() == 'x'\n"
                  "turn = b.task_attempts.agent_turn.write_turn_context(b._STATE, {'turn_id': 'turn-1'})\n"
                  "assert json.loads(turn.read_text())['turn_id'] == 'turn-1'\n"
                  "left = [n for p in (record, b._TIER_MAP_BACKUP_FILE) for n in os.listdir(p.parent) if n.endswith('.tmp')]\n"
                  "assert not left, left\nprint('loaded')")

    def test_a_running_seat_is_seen_and_a_run_can_be_stopped(self):
        self.load(f"sys.path.insert(0, {str(REPO / 'packages' / 'ag2-sparrow')!r})\n"
                  "import signal, ag2_sparrow.remote_gateway_bridge as b, ag2_sparrow.connect_common as cm\n"
                  "from ag2_sparrow.file_lock import FLOCK\nfrom pathlib import Path\n"
                  "lock = Path('taking.lock')\nassert b._seat_lock_held(lock) is False\n"
                  "fd = os.open(lock, os.O_RDWR | os.O_CREAT)\nassert b._seat_lock_held(lock) is False\n"
                  "FLOCK.flock(fd, FLOCK.LOCK_EX | FLOCK.LOCK_NB)\nassert b._seat_lock_held(lock) is (os.name == 'nt')\n"
                  "state = {}\nbefore = cm.stop_handlers(state)\n"
                  "assert set(before) == {signal.SIGTERM, signal.SIGINT} and state['installed'], before\n"
                  "class Child:\n    wait = staticmethod(lambda: 0)\n"
                  "assert cm.run_launchd([], popen=lambda argv: Child()) == cm.launchd_exit(0)\nprint('loaded')")

    def load_core(self, check):
        self.load("import importlib.util\n"
                  f"spec = importlib.util.spec_from_file_location('bridge', {str(REPO / 'src' / 'remote-gateway-bridge.py')!r})\n"
                  "b = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(b)\n"
                  + check + "\nprint('loaded')")

    def test_as_the_file_the_core_starts(self):
        self.load_core("assert callable(b.main)")

    def test_worker_holder_reads_delivery_sentinels_without_posix_locks(self):
        self.load_core("""
from ack_overlap import overlap_veto
from unittest.mock import patch

ws = b.WS
tid = 'task-1761300000000'
holder = b._ag2space_worker_holder
assert holder(ws, tid) is None
assert overlap_veto(ws, tid, holder) is None
folder = ws / 'deliveries' / 'worker1'
folder.mkdir(parents=True)
for suffix in ('.txt', '.accepted', '.claimed'):
    sentinel = folder / (tid + suffix)
    sentinel.touch()
    assert holder(ws, tid) == 'worker1', suffix
    assert 'worker1' in overlap_veto(ws, tid, holder), suffix
    sentinel.unlink()
with patch('worker_delivery._sentinel_present', side_effect=PermissionError):
    assert 'PermissionError' in overlap_veto(ws, tid, holder)
""")


class HoldsRefuse(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(task_hold, "_DIR_FDS", False)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_hold_is_refused_and_leaves_no_directory(self):
        with self.assertRaises(task_hold.HoldsUnavailable):
            task_hold.place(self.dir, TID)
        self.assertEqual(os.listdir(self.dir), [])

    def test_nothing_is_held_where_no_hold_was_ever_placed(self):
        self.assertIsNone(task_hold.read(self.dir, TID))
        self.assertIsNone(task_hold.read_checked(self.dir, TID))
        self.assertIsNone(task_hold.line_veto(self.dir, TID, task_hold.WAIT_TS))

    def test_holds_that_cannot_be_read_are_never_taken_for_none(self):
        (self.dir / task_hold.HOLD_DIR).mkdir()
        for read in (task_hold.read, task_hold.read_checked, task_hold.read_ask):
            with self.subTest(read.__name__), self.assertRaises(task_hold.HoldsUnavailable):
                read(self.dir, TID)
        self.assertTrue(task_hold.notice_marked(self.dir, TID))

    def test_a_line_about_a_task_that_may_be_held_is_kept_not_sent(self):
        (self.dir / task_hold.HOLD_DIR).mkdir()
        for ts in (0, *task_hold.STILL_OPEN):
            self.assertIsInstance(task_hold.line_veto(self.dir, TID, ts), Defer)


class SavedServe(Base):
    def test_a_copy_already_saved_is_flushed_on_a_handle_each_system_accepts(self):
        saved = self.dir / "serve.json"
        saved.write_bytes(b"{}\r\n")
        task_attempts.make_durable(saved)
        self.assertEqual(saved.read_bytes(), b"{}\r\n")
        for system, mode in (("nt", "r+b"), ("posix", "rb")):
            fake = types.SimpleNamespace(**{**vars(os), "name": system, "fsync": mock.Mock()})
            with self.subTest(system), mock.patch.object(task_attempts, "os", fake), \
                    mock.patch.object(task_attempts, "open", side_effect=open, create=True) as opened:
                task_attempts.make_durable(saved)
            opened.assert_called_once_with(saved, mode)
            fake.fsync.assert_called_once()
        saved.unlink()
        with self.assertRaises(FileNotFoundError):
            task_attempts.make_durable(saved)
        self.assertEqual(os.listdir(self.dir), [])


class ReadsWithoutNofollow(Base):
    reader = bounded_file_read

    def setUp(self):
        super().setUp()
        for name in ("O_NOFOLLOW", "O_NONBLOCK"):
            gone = without(os, name)
            gone.__enter__()
            self.addCleanup(gone.__exit__)
        self.file = self.dir / "a"
        self.file.write_bytes(b"one\r\ntwo\x1athree")

    def read(self, path):
        return self.reader.read_regular_bytes(str(path), follow=False)

    def test_the_bytes_come_back_as_they_are(self):
        self.assertEqual(self.read(self.file), (b"one\r\ntwo\x1athree", ""))
        self.assertEqual(self.read(self.dir / "absent"), (None, ""))

    def test_a_link_is_refused(self):
        try:
            os.symlink(self.file, self.dir / "link")
        except OSError as e:
            self.skipTest(f"no right to make a link here: {e}")
        self.assertEqual(self.read(self.dir / "link"), (None, "a symlink"))

    def test_a_reparse_point_is_refused(self):
        with mock.patch.object(self.reader, "_is_link", return_value=True):
            self.assertEqual(self.read(self.file), (None, "a symlink"))

    def test_a_file_swapped_between_the_look_and_the_open_is_refused(self):
        other = self.dir / "b"
        other.write_bytes(b"other")
        real = os.open
        with mock.patch.object(os, "open", lambda path, *a, **k: real(str(other), *a, **k)):
            data, why = self.read(self.file)
        self.assertIsNone(data)
        self.assertTrue(self.reader.unreadable(why), why)


class SrcReadsWithoutNofollow(ReadsWithoutNofollow):
    reader = src_file_read


class SendingRefuses(Base):
    def test_one_sender_at_a_time(self):
        with delivery_destination.send_lock(self.dir):
            with self.assertRaises(delivery_destination.SendLockUnavailable):
                with delivery_destination.send_lock(self.dir, 0.0):
                    self.fail("two senders at once")
        with delivery_destination.send_lock(self.dir, 0.0):
            pass

    def test_a_send_lock_that_cannot_be_asked_for_is_not_taken(self):
        with mock.patch.object(delivery_destination.fcntl, "flock", side_effect=OSError(errno.EIO, "disk")):
            with self.assertRaises(delivery_destination.SendLockUnavailable):
                with delivery_destination.send_lock(self.dir, 0.0):
                    self.fail("sent without the lock")

    def test_a_file_that_cannot_be_confined_to_its_task_is_not_opened(self):
        (self.dir / "a.txt").write_text("x", encoding="utf-8")
        root = os.path.realpath(self.dir)
        for guard in (team_result_guard, src_result_guard):
            with self.subTest(guard.__name__):
                with without(os, "O_DIRECTORY"), self.assertRaises(OSError) as raised:
                    guard.open_confined_attachment(os.path.join(root, "a.txt"), root)
                self.assertEqual(raised.exception.errno, errno.ENOTSUP)

    def test_an_install_key_whose_owner_cannot_be_checked_is_neither_made_nor_used(self):
        with mock.patch.object(gateway_instance, "binding_key_path", return_value=self.dir / "keys" / "binding.key"), \
                without(os, "geteuid"):
            self.assertEqual(gateway_instance.binding_digest("@a:x", "https://gw.example", create=True), "")
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_deleted_agents_lines_are_not_copied_where_others_may_read_them(self):
        path = str(self.dir / "env")
        with without(os, "O_NOFOLLOW"), self.assertRaises(OSError):
            deleted_binding._append_sidecar(path, "x=1\n")
        self.assertEqual(os.listdir(self.dir), [])


class ConnectHelpers(Base):
    def test_a_lock_another_holder_has_is_refused(self):
        path = str(self.dir / "lock")
        first, second = (os.open(path, os.O_RDWR | os.O_CREAT, 0o600) for _ in range(2))
        try:
            lock_now(first)
            self.assertTrue(cm._lock_busy(path))
            with self.assertRaises(BlockingIOError):
                lock_now(second)
        finally:
            os.close(first)
            os.close(second)
        self.assertFalse(cm._lock_busy(path))

    def test_every_lock_is_refused_while_held_and_free_after(self):
        shape = mock.Mock(agent="", job="job", command="install")
        shape.name = "job"
        with mock.patch.object(cm, "config_root", return_value=self.dir), \
                mock.patch.multiple(cm, OP_WAIT_S=0.0, FENCE_WAIT_S=0.0):
            fence = cm.agent_fence("a")
            for lock, path in ((cm.operation_lock(shape), cm.oplock_path(shape)), (fence, fence.path)):
                with self.subTest(path.name):
                    with holding(path), self.assertRaises(cm.Busy):
                        lock.__enter__()
                    with lock:
                        self.assertTrue(cm._lock_busy(path))

    @unittest.skipUnless(hasattr(os, "geteuid"), "the agent lock is refused outright here")
    def test_the_agent_lock_and_the_launcher_wait_for_each_other(self):
        root = self.dir / "root"
        with holding(cm.agent_lock_path(root)):
            with self.assertRaises(cm.Busy):
                cm.agent_lock(root, 0.0).__enter__()
            self.assertIsNone(cm.launch_admission(root, wait_s=0.0)[0])
        with cm.agent_lock(root, 0.0):
            self.assertTrue(cm.agent_lock_busy(root))
        fd, why = cm.launch_admission(root, wait_s=0.0)
        self.assertEqual(why, "")
        os.close(fd)

    @unittest.skipUnless(task_hold._DIR_FDS, "needs a directory descriptor")
    def test_one_writer_of_a_seat_at_a_time(self):
        seat = os.open(self.dir, cm._DIR_OPEN)
        self.addCleanup(os.close, seat)
        with mock.patch.object(cm, "SEAT_WAIT_S", 0.0):
            with cm.seat_lock(seat), self.assertRaises(OSError) as raised:
                cm.seat_lock(seat).__enter__()
        self.assertEqual(raised.exception.errno, errno.EBUSY)

    @unittest.skipIf(task_hold._DIR_FDS, "only where a directory cannot be opened")
    def test_a_seat_directory_is_refused(self):
        with self.assertRaises(OSError):
            os.open(self.dir, cm._DIR_OPEN)

    def test_only_signals_that_exist_are_handled_and_each_is_put_back(self):
        kept = {sig: signal.getsignal(sig) for sig in cm._STOP_SIGNALS}
        self.assertNotIn(None, kept)
        before = cm.stop_handlers({})
        for sig, handler in before.items():
            signal.signal(sig, handler)
        self.assertEqual({sig: before[sig] for sig in kept}, kept)
        self.assertEqual(cm.run_launchd([], popen=lambda argv: mock.Mock(wait=lambda: 0)), cm.launchd_exit(0))
        self.assertEqual({sig: signal.getsignal(sig) for sig in kept}, kept)

    def test_a_run_is_never_signalled_where_the_signal_does_not_exist(self):
        with mock.patch.object(os, "kill", side_effect=AssertionError("signalled")):
            self.assertIn("cannot be asked", cm._signal_exact(os.getpid(), "any", None))
        self.assertEqual(cm.RETIRE_SIGNAL, getattr(signal, "SIGURG", None))

    def test_the_agent_lock_refuses_where_its_directory_cannot_be_checked(self):
        with without(os, "geteuid"), self.assertRaises(OSError) as raised:
            cm._open_agent_lock(self.dir / "locks" / "agent.lock")
        self.assertEqual(raised.exception.errno, errno.ENOTSUP)
        self.assertEqual(os.listdir(self.dir), [])

    @unittest.skipUnless(task_hold._DIR_FDS, "needs a real hold directory")
    def test_a_hold_is_placed_once_and_released(self):
        token = task_hold.place(self.dir, TID)
        self.assertTrue(token)
        self.assertIsNone(task_hold.place(self.dir, TID))
        self.assertEqual(task_hold.read(self.dir, TID)["token"], token)
        self.assertTrue(task_hold.release(self.dir, TID, token))
        self.assertIsNone(task_hold.read(self.dir, TID))

    @unittest.skipUnless(task_hold._DIR_FDS, "needs a real hold directory")
    def test_a_card_in_use_is_waited_for_then_refused(self):
        with task_hold.ask_lock(self.dir, TID):
            with self.assertRaises(TimeoutError):
                with task_hold.ask_lock(self.dir, TID, 0.1):
                    self.fail("two writers of one card")
        with task_hold.ask_lock(self.dir, TID, 0.0):
            pass


if __name__ == "__main__":
    unittest.main()
