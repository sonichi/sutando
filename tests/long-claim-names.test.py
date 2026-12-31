"""A sent reply is archived, and a stranded claim recovered, where the claim's path is longer than
the 260 characters Windows takes by default."""
import errno
import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_TELEMETRY="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import at_fd
import file_lock
import task_lifecycle
import undelivered_quarantine
from delivery import disposal, readiness

STEM = "task-" + "a" * 32 + "~task-" + "b" * 18
_rename = os.rename


def _short_enough(*paths):
    """Refuse a path as Windows does without long-path support, whatever this machine allows."""
    for path in paths:
        text = os.fspath(path) if not isinstance(path, int) else ""
        if os.name == "nt" and not text.startswith("\\\\?\\") and len(os.path.abspath(text or ".")) >= 260:
            raise FileNotFoundError(2, "The system cannot find the path specified", text)


def _limited(operation):
    def checked(*paths, **kwargs):
        _short_enough(*paths)
        return operation(*paths, **kwargs)
    return checked


class LongClaimNamesTest(unittest.TestCase):
    def test_a_maximum_run_id_leaves_room_for_a_recoverable_restore_intent(self):
        stem = "task-" + "a" * 121 + "~~999999"
        g = self.generation._replace(ino=2**128 - 1, mtime_ns=2**63 + 1)
        with mock.patch.object(disposal, "os", _windows_os()), \
                mock.patch.object(disposal, "self_token", return_value=(42, 2**60)), \
                mock.patch.object(disposal.time, "time", return_value=1700000000):
            name, restore = disposal._claim_name(stem, g)
            self.assertLessEqual(len(name + restore), 255)
            for suffix in ("", restore):
                path = self.results / (name + suffix)
                self.assertEqual(disposal.parse_claim(path), disposal.Claim(
                    path, stem, 42, 2**60, 1700000000, g.ino, g.mtime_ns, g.digest, bool(suffix)))
            self.assertIsNone(disposal.parse_claim(self.results / name[:-1]))
            self.assertEqual(disposal._claim_name("task-a", g)[1], ".restore")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.results = root / ("d" * max(1, 100 - len(str(root)))) / "results"
        self.results.mkdir(parents=True)
        self.reply = self.results / f"{STEM}.txt"
        self.reply.write_text("an answer", encoding="utf-8")
        self.generation = readiness.identity_of(self.reply)[1]
        self.lines = []
        for patch in (mock.patch.object(os, "rename", _limited(os.rename)),
                      mock.patch.object(os, "stat", _limited(os.stat)),
                      mock.patch.object(disposal, "open_movable", _limited(disposal.open_movable))):
            patch.start()
            self.addCleanup(patch.stop)

    def _claim(self, digest=None):
        g = self.generation
        name = disposal._NAME.format(stem=STEM, pid=os.getpid(), start=1, acquired=int(time.time()), ino=g.ino,
                                     mtime=g.mtime_ns, digest=digest or g.digest, nonce="ab12cd34")
        self.assertGreater(len(str(self.results / name)), 260)
        return disposal._claim_at_any_length(self.results / name)

    def _retire(self):
        return disposal.retire_generation(self.results, self.reply, self.generation, self.lines.append,
                                          self.results / "archive", [f"{STEM}-1.txt"])

    def test_a_sent_reply_is_archived(self):
        disposal.pin(self.results, STEM)
        done = self._retire()
        self.assertIs(done.outcome, disposal.Retirement.PLACED)
        self.assertFalse(self.reply.exists())
        self.assertEqual((self.results / "archive" / f"{STEM}-1.txt").read_text(encoding="utf-8"), "an answer")
        self.assertFalse(disposal.pin_path(self.results, STEM).exists())

    @unittest.skipIf(disposal._cannot_put_back(), "no rename here that refuses a taken name")
    def test_a_newer_reply_stays_live(self):
        self.reply.write_text("a newer answer", encoding="utf-8")
        with mock.patch.object(disposal, "open_movable", wraps=disposal.open_movable) as opened:
            done = self._retire()
        opened.assert_called_once()
        self.assertIs(done.outcome, disposal.Retirement.REPLACEMENT_LIVE)
        self.assertEqual(self.reply.read_text(encoding="utf-8"), "a newer answer")
        self.assertEqual(disposal.find_claims(self.results), [])

    def test_a_missing_path_error_while_the_reply_is_still_there(self):
        def refused(src, dst):
            raise FileNotFoundError(2, "The system cannot find the path specified", os.fspath(src))
        with mock.patch.object(os, "rename", refused):
            done = self._retire()
        if os.name == "nt":
            self.assertIs(done.outcome, disposal.Retirement.FAILED)
            self.assertIn("cannot find the path", done.cause)
        else:
            self.assertIs(done.outcome, disposal.Retirement.REPLACEMENT_LIVE)
        self.assertEqual(self.reply.read_text(encoding="utf-8"), "an answer")

        self.reply.unlink()
        done = self._retire()
        self.assertIs(done.outcome, disposal.Retirement.SOURCE_GONE)

    def test_a_stranded_claim_is_recovered(self):
        _rename(self.reply, self._claim())
        disposal.recover_abandoned_claims(self.results, self.lines.append)
        self.assertEqual(disposal.find_claims(self.results), [])
        self.assertEqual(len(undelivered_quarantine.find_quarantined(self.results, STEM)), 1)

    @unittest.skipIf(disposal._cannot_put_back(), "no rename here that refuses a taken name")
    def test_a_claim_of_other_bytes_goes_back_to_its_name(self):
        _rename(self.reply, self._claim(digest=hashlib.sha256(b"other").hexdigest()))
        disposal.recover_abandoned_claims(self.results, self.lines.append)
        self.assertEqual(self.reply.read_text(encoding="utf-8"), "an answer")

    def test_a_claim_this_process_is_moving_is_left_alone(self):
        claim = self._claim()
        _rename(self.reply, claim)
        self.addCleanup(claim.unlink, missing_ok=True)
        disposal.ACTIVE_CLAIMS.add(str(claim))
        self.addCleanup(disposal.ACTIVE_CLAIMS.discard, str(claim))
        self.assertTrue(disposal.owner_holds(self.results / claim.name))
        disposal.recover_abandoned_claims(self.results, self.lines.append)
        self.assertEqual(disposal.find_claims(self.results), [claim])


def _windows_os():
    win = SimpleNamespace(**vars(os))
    win.name = "nt"
    win.O_BINARY = getattr(os, "O_BINARY", 0x8000)
    win.O_NOFOLLOW = 0
    return win


class WindowsClaimsTest(unittest.TestCase):
    def test_drive_and_network_claims_keep_one_extended_prefix_through_recovery(self):
        win = _windows_os()
        win.path = SimpleNamespace(abspath=os.fspath)
        name = "x" * 220
        with mock.patch.object(disposal, "os", win), mock.patch.object(disposal, "Path", PureWindowsPath):
            for root, extended in [(r"X:\results", r"\\?\X:\results"),
                                   (r"\\host\share\results", r"\\?\UNC\host\share\results")]:
                path = PureWindowsPath(root, "d" * 80, name)
                claim = disposal._claim_at_any_length(path)
                self.assertEqual(claim, PureWindowsPath(extended, "d" * 80, name))
                self.assertEqual(disposal._claim_at_any_length(claim), claim)

    def test_failed_move_is_retryable_only_for_the_same_reply(self):
        win = _windows_os()
        win.rename = mock.Mock(side_effect=FileNotFoundError("claim path too long"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(disposal, "os", win):
            root = Path(tmp)
            reply = root / "task-a.txt"
            reply.write_bytes(b"sent")
            generation = readiness.identity_of(reply)[1]
            done = disposal.retire_generation(root, reply, generation, self.fail, root / "archive", [reply.name])
            self.assertIs(done.outcome, disposal.Retirement.FAILED)
            self.assertIn("claim path too long", done.cause)
            self.assertEqual(readiness.identity_of(reply)[1], generation)
            reply.write_bytes(b"a new reply")
            done = disposal.retire_generation(root, reply, generation, self.fail, root / "archive", [reply.name])
            self.assertIs(done.outcome, disposal.Retirement.REPLACEMENT_LIVE)
            self.assertEqual(reply.read_bytes(), b"a new reply")
            self.assertFalse(disposal.ACTIVE_CLAIMS)

    @unittest.skipIf(os.name == "nt", "the native lock test covers systems with symlink support")
    def test_a_link_is_refused_even_without_nofollow(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(disposal, "os", _windows_os()):
            root = Path(tmp)
            target = root / "elsewhere"
            target.write_bytes(b"untouched")
            (root / disposal.LOCK_NAME).symlink_to(target)
            with self.assertRaises(OSError) as error:
                with disposal.locked(root):
                    self.fail("entered with a linked lock")
            self.assertEqual(error.exception.errno, errno.ELOOP)
            self.assertEqual(target.read_bytes(), b"untouched")

    @unittest.skipIf(os.name == "nt", "the native archive test uses the real Windows handles")
    def test_windows_reader_allows_a_move_and_preserves_the_bytes_it_verified(self):
        api = mock.Mock(GENERIC_READ=0x80000000, OPEN_EXISTING=3)
        api.CreateFile.side_effect = lambda name, *args: os.open(name, os.O_RDONLY)
        crt = mock.Mock()
        crt.open_osfhandle.side_effect = lambda handle, mode: handle
        win = _windows_os()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, _winapi=api), \
                mock.patch.object(file_lock, "msvcrt", crt, create=True), mock.patch.object(file_lock, "os", win), \
                mock.patch.object(readiness, "os", win):
            root = Path(tmp)
            reply = root / "task-a.txt"
            raw = b"first\r\nsecond\r\n"
            reply.write_bytes(raw)
            sent = readiness.read_ready_result_with_identity(reply)
            self.assertEqual(sent.body, "first\r\nsecond")
            self.assertEqual(sent.identity.digest, hashlib.sha256(raw).hexdigest())
            archive = root / "archive"
            done = disposal.retire_generation(root, reply, sent.identity, mock.Mock(), archive, [reply.name])
            self.assertIs(done.outcome, disposal.Retirement.PLACED, done.cause)
            self.assertEqual((archive / reply.name).read_bytes(), raw)
            api.CreateFile.assert_called_once_with(mock.ANY, api.GENERIC_READ, 0x7, 0, api.OPEN_EXISTING, 0x00200000, 0)
            self.assertEqual(crt.open_osfhandle.call_args.args[1], os.O_RDONLY | win.O_BINARY)
            api.CloseHandle.assert_not_called()

    def test_failed_conversion_releases_the_handle_and_preserves_the_error(self):
        api, crt = mock.Mock(), mock.Mock()
        win = _windows_os()
        crt.open_osfhandle.side_effect = OSError(errno.EMFILE, "out of descriptors")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, _winapi=api), \
                mock.patch.object(file_lock, "msvcrt", crt, create=True), mock.patch.object(file_lock, "os", win):
            with self.assertRaises(OSError) as error:
                file_lock.open_movable(Path(tmp) / "claim")
            self.assertEqual(error.exception.errno, errno.EMFILE)
            api.CloseHandle.assert_called_once_with(api.CreateFile.return_value)


class SettlementTest(unittest.TestCase):
    def test_windows_reopen_reads_from_zero_under_the_writers_lock(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(at_fd, "NATIVE", False):
            path = Path(tmp) / "settled-ids"
            path.write_bytes(b"task-first\n" + b"task-middle\n" * 90000 + b"task-last\n")
            with mock.patch.object(file_lock, "lock_fd", side_effect=lambda fd: os.lseek(fd, 1 << 20, 0)) as lock:
                ids = task_lifecycle.SettledIds(path)
            lock.assert_called_once()
            self.assertEqual(ids.ids, {"task-first", "task-middle", "task-last"})

    def test_windows_reopen_counts_only_ids_flushed_on_a_writable_handle(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(at_fd, "NATIVE", False):
            path = Path(tmp) / "settled-ids"
            record = f"{STEM}\n".encode()
            ledger = None
            sync = os.fsync

            def flush(fd):
                self.assertEqual(fd, ledger.fileno())
                if not ledger.writable():
                    raise PermissionError("read-only handle")
                sync(fd)

            def reopen(name, mode):
                nonlocal ledger
                if denied and "+" in mode:
                    raise denied
                ledger = open(name, mode)
                return ledger

            for denied, tail in ((None, b""), (PermissionError(), b""), (OSError(errno.EROFS, "read-only"), b"task-torn")):
                path.write_bytes(record + tail)
                with self.subTest(denied=denied), mock.patch.object(task_lifecycle, "fsync_dir"), \
                        mock.patch.object(task_lifecycle, "open", reopen, create=True), \
                        mock.patch.object(os, "fsync", side_effect=flush) as fsync:
                    ids = task_lifecycle.SettledIds(path)
                    self.assertEqual(ids.ids, {STEM})
                    self.assertEqual(ids.durable, set() if denied else {STEM})
                    self.assertEqual(fsync.call_count, 0 if denied else 1)
                    if not denied:
                        fsync.side_effect = OSError(errno.EIO, "flush failed")
                        self.assertFalse(task_lifecycle.SettledIds(path).durable)
                    self.assertEqual(path.read_bytes(), record + tail)

    @unittest.skipUnless(hasattr(os, "pread"), "native positional reads")
    def test_native_ledger_read_leaves_the_cursor_at_the_append_position(self):
        with tempfile.TemporaryFile() as ledger:
            ledger.write(b"task-old\n")
            ledger.flush()
            fd = ledger.fileno()
            self.assertEqual(at_fd.pread(fd, 4, 0), b"task")
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), len(b"task-old\n"))

    def test_positional_read_handles_short_reads_and_stops_at_eof(self):
        read = os.read
        with tempfile.TemporaryFile() as ledger, mock.patch.object(at_fd, "NATIVE", False):
            ledger.write(b"ab\r\ncdef")
            ledger.flush()
            with mock.patch.object(os, "read", side_effect=lambda fd, n: read(fd, min(2, n))):
                self.assertEqual(at_fd.pread(ledger.fileno(), 5, 2), b"\r\ncde")
                self.assertEqual(at_fd.pread(ledger.fileno(), 20, 4), b"cdef")

    def test_restart_repairs_only_the_incomplete_id_and_never_appends_twice(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(at_fd, "NATIVE", False), \
                mock.patch.object(os, "pread", side_effect=AssertionError, create=True):
            ledger = Path(tmp) / "settled-ids"
            ledger.write_bytes(b"task-old\ntask-torn")
            read = at_fd.pread
            write = os.write

            def while_locked(operation, *args):
                with open(ledger, "r+b") as other:
                    self.assertFalse(file_lock.try_lock_fd(other.fileno()))
                return operation(*args)

            with mock.patch.object(at_fd, "pread", side_effect=lambda *a: while_locked(read, *a)), \
                    mock.patch.object(os, "write", side_effect=lambda *a: while_locked(write, *a)) as append:
                ids = task_lifecycle.SettledIds(ledger)
                self.assertEqual(ledger.read_bytes(), b"task-old\n")
                second = task_lifecycle.SettledIds(ledger)
                ids.add(STEM)
                second.add(STEM)
                append.assert_called_once()
            self.assertIn(STEM, ids.durable)
            again = task_lifecycle.SettledIds(ledger)
            again.add(STEM)
            self.assertEqual(ledger.read_bytes(), f"task-old\n{STEM}\n".encode())


if __name__ == "__main__":
    unittest.main()
