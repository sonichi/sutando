#!/usr/bin/env python3
"""Exercise both ends of the Sutando/Sparrow result handoff and the package suites."""
import ctypes
import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/ag2-sparrow"
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(PACKAGE)]

import result_publish
from delivery import readiness
from src import result_commit as core_commit, result_publish as core_publish
from src.delivery import readiness as core_ready
from ag2_sparrow import result_commit as bridge_commit, result_publish as bridge_publish, result_ready


def load_tests(loader, tests, pattern):
    # CI measures standalone suites under tests/ separately from Sparrow's publish gate.
    tests.addTests(loader.discover(str(PACKAGE / "tests"), pattern="test_latency_*.py"))
    return tests


class ResultInterop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "results" / "task-interop.txt"
        self.path.parent.mkdir()

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "native attribute backend")
    def test_source_and_package_agree_in_both_directions(self):
        try:
            with self.path.with_suffix(".probe").open("w+b") as probe:
                bridge_commit._set(probe.fileno(), b"probe")
                self.assertEqual(bridge_commit._get(probe.fileno()), b"probe")
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EPERM, errno.EACCES):
                raise
            self.skipTest(f"no extended attributes on this volume: {exc}")
        for publisher, reader in ((result_publish, result_ready), (bridge_publish, readiness),
                                  (core_publish, result_ready), (bridge_publish, core_ready)):
            with self.subTest(writer=publisher.__name__, reader=reader.__name__):
                publisher.publish_text(self.path, "  完成\n", mode=0o600)
                _, identity = reader.identity_of(self.path)
                with patch.object(reader, "_sleep") as hold, patch.object(reader, "SETTLE_SEC", 86400):
                    ready = reader.read_ready_result_with_identity(self.path)
                self.assertEqual((ready.body, ready.identity), ("完成", identity))
                hold.assert_not_called()

    def test_source_falls_back_when_metadata_is_unavailable(self):
        with patch.object(core_commit, "_set", side_effect=OSError(errno.ENOTSUP, "no attributes")):
            core_publish.publish_text(self.path, "message", mode=0o600)
        with patch.object(core_ready, "_sleep") as hold, patch.object(core_ready, "SETTLE_SEC", 86400):
            self.assertEqual(core_ready.read_ready_result(self.path), "message")
            hold.assert_called_once_with(0.05)

    def test_source_reader_opt_out_holds_even_for_sparrow_publication(self):
        bridge_publish.publish_text(self.path, "message", mode=0o600)
        with patch.dict(os.environ, {"SPARROW_ATOMIC_RESULTS": "off"}):
            with patch.object(readiness, "_sleep") as hold, patch.object(readiness, "SETTLE_SEC", 86400):
                self.assertEqual(readiness.read_ready_result(self.path), "message")
                hold.assert_called_once_with(0.05)

    @patch.object(sys, "platform", "darwin")
    @patch.object(ctypes, "get_errno", return_value=errno.EIO)
    @patch.object(ctypes, "CDLL")
    def test_darwin_attribute_round_trip_and_errors(self, load_lib, _get_errno):
        # Darwin adds position and options to both calls. Check binary lengths without a Mac host.
        tag = b"tag\0bytes"
        lib = load_lib.return_value

        def read(fd, name, buf, size, position, options):
            self.assertEqual((fd, name, position, options), (42, b"user.sparrow.commit.v1", 0, 0))
            self.assertGreaterEqual(size, len(tag))
            ctypes.memmove(buf, tag, len(tag))
            return len(tag)

        for module in (core_commit, bridge_commit):
            module._darwin.cache_clear()
            self.addCleanup(module._darwin.cache_clear)
            lib.fgetxattr.side_effect = read
            lib.fsetxattr.return_value = 0
            with self.subTest(module=module.__name__):
                module._set(42, tag)
                lib.fsetxattr.assert_called_with(42, b"user.sparrow.commit.v1", tag, len(tag), 0, 0)
                self.assertEqual(module._get(42), tag)
                self.assertIs(lib.fgetxattr.restype, ctypes.c_ssize_t)
                self.assertEqual(lib.fgetxattr.argtypes, lib.fsetxattr.argtypes)
                lib.fgetxattr.side_effect = None
                lib.fgetxattr.return_value = lib.fsetxattr.return_value = -1
                with self.assertRaises(OSError) as failure:
                    module._get(42)
                self.assertEqual(failure.exception.errno, errno.EIO)
                with self.assertRaises(OSError) as failure:
                    module._set(42, tag)
                self.assertEqual(failure.exception.errno, errno.EIO)


if __name__ == "__main__":
    unittest.main()
