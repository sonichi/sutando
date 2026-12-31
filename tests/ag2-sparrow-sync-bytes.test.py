"""Exercise the sync tool against one temporary source and copy."""
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_TELEMETRY="0")
tool = Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tools" / "sync_from_src.py"


class Sync(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("sync_from_src", tool)
        self.sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.sync)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sync.REPO_ROOT = Path(tmp.name) / "雪"
        self.sync.REPO_ROOT.mkdir()
        self.sync.PKG_DIR = Path(tmp.name) / "pkg"
        self.sync.MAP = {"source.py": "copy.py"}
        self.src = self.sync.REPO_ROOT / "source.py"
        self.dst = self.sync.PKG_DIR / "copy.py"

    def invoke(self, *args):
        with patch.object(sys, "argv", ["sync", *args]), patch.object(sys, "stdout", io.StringIO()), \
                patch.object(sys, "stderr", io.StringIO()):
            return self.sync.main()

    def test_check_detects_newline_drift(self):
        self.src.write_bytes('name = "雪"\n'.encode())
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())
        self.assertEqual(self.invoke("--check"), 0)
        changed = self.src.read_bytes().replace(b"\n", b"\r\n")
        self.dst.write_bytes(changed)
        self.assertEqual(self.invoke("--check"), 1)
        self.assertEqual(self.dst.read_bytes(), changed)
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())

    def test_redirected_check_and_refresh(self):
        self.src.write_bytes(b"ok\n")
        for args, message in (([], "synced 1"), (["--check"], "in sync")):
            with self.subTest(args=args), io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as output, \
                    patch.object(sys, "stdout", output), patch.object(sys, "argv", ["sync", *args]):
                self.assertEqual(self.sync.main(), 0)
                output.flush()
                self.assertIn(message, output.buffer.getvalue().decode("ascii"))
        self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())

    def test_check_reports_drift_and_refresh_restores_mixed_endings(self):
        self.src.write_bytes(b"one\r\ntwo\n")
        self.dst.parent.mkdir()
        for bad in (b"one\ntwo\n", b"\xff"):
            with self.subTest(bad=bad):
                self.dst.write_bytes(bad)
                self.assertEqual(self.invoke("--check"), 1)
                self.assertEqual(self.dst.read_bytes(), bad)
                self.assertEqual(self.invoke(), 0)
                self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())
                self.assertEqual(self.invoke("--check"), 0)

    def test_malformed_source_does_not_replace_copy(self):
        self.src.write_bytes(b"\xff")
        self.dst.parent.mkdir()
        self.dst.write_bytes(b"old\n")
        with self.assertRaises(UnicodeDecodeError):
            self.invoke()
        self.assertEqual(self.dst.read_bytes(), b"old\n")
        self.src.write_bytes(b"fixed\r\nline\n")
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())


if __name__ == "__main__":
    unittest.main()
