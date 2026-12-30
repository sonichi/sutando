"""Verify the bytes between successive log records."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import atomic_replace
import correlation_log as log


def windows_os():
    windows = SimpleNamespace(**vars(os))
    windows.name, windows.pread = "nt", None
    return windows


class Append(unittest.TestCase):
    def test_binary_append_without_pread_starts_a_new_line_after_a_torn_record(self):
        binary = getattr(os, "O_BINARY", 1 << 29)

        def binary_open(path, flags, mode):
            self.assertTrue(flags & binary)
            if os.name != "nt":
                flags &= ~binary
            return os.open(path, flags, mode)

        windows = windows_os()
        windows.open, windows.O_BINARY = binary_open, binary
        with tempfile.TemporaryDirectory() as tmp, patch.object(log, "os", windows):
            path = Path(tmp) / log.LOG_NAME
            path.write_bytes(b"old\r\npart")
            log._append(path, b"one\n")
            log._append(path, b"two\n")
            self.assertEqual(path.read_bytes(), b"old\r\npart\none\ntwo\n")
            record = log.record("handoff_closed", {"handoff_id": "ho_000000000001", "outcome": "done"}, path=path)
            self.assertIsNotNone(record)
            self.assertEqual(log.read(path=path), [record])

    def test_record_after_full_and_partial_lines(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(log, "os", windows_os()):
            path = Path(tmp) / log.LOG_NAME
            for prefix in (b"", b"{}\n", b"partial", b"{}\r\n", b"\x1a"):
                with self.subTest(prefix=prefix):
                    path.write_bytes(prefix)
                    before = prefix + (b"\n" if prefix and not prefix.endswith(b"\n") else b"")
                    for n in (1, 2):
                        rec = log.record("handoff_closed", {"handoff_id": f"ho_{n:012x}", "outcome": "done"}, path=path)
                        self.assertIsNotNone(rec)
                        before += (json.dumps(rec, separators=(",", ":")) + "\n").encode()
                        self.assertEqual(path.read_bytes(), before)

    def test_a_file_held_for_a_moment_loses_no_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / log.LOG_NAME
            path.write_bytes(b"{}\n")
            for name in ("open", "replace"):
                held, real = [], getattr(os, name)

                def busy(target, *args, **kwargs):
                    if Path(target) == path and len(held) < 3:
                        held.append(target)
                        raise PermissionError("held")
                    return real(target, *args, **kwargs)

                windows = windows_os()
                setattr(windows, name, busy)
                shared = SimpleNamespace(name="nt", replace=windows.replace)
                before = path.read_bytes()
                with self.subTest(held=name), patch.object(log, "os", windows), patch.object(log, "MAX_BYTES", 1), \
                        patch.object(atomic_replace, "os", shared), patch.object(atomic_replace.time, "sleep"):
                    rec = log.record("handoff_closed", {"handoff_id": "ho_000000000001", "outcome": "done"}, path=path)
                    self.assertIsNotNone(rec)
                    self.assertEqual(len(held), 3)
                    self.assertEqual(json.loads(path.read_bytes()), rec)
                    self.assertEqual(path.with_name(log.LOG_NAME + ".1").read_bytes(), before)

    def test_failed_append_restores_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(log, "os", windows_os()):
            path = Path(tmp) / log.LOG_NAME
            path.write_bytes(b"partial")
            write = os.write

            def interrupted(fd, data):
                if data.startswith(b"\n"):
                    return write(fd, data[:1])
                raise OSError("interrupted")

            with patch.object(log.os, "write", interrupted), self.assertRaisesRegex(OSError, "interrupted"):
                log._append(path, b"next\n")
            self.assertEqual(path.read_bytes(), b"partial")
            path.unlink()


if __name__ == "__main__":
    unittest.main()
