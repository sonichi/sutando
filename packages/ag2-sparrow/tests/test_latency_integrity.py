"""Check result readiness by generation and hold count, independent of CPU or disk speed."""
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gateway, _ = isolate_then_import()
from ag2_sparrow import result_commit, result_publish, result_ready  # noqa: E402

ATTR = "user.sparrow.commit.v1"
OPT = "SPARROW_ATOMIC_RESULTS"


class ResultIntegrityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "results" / "task-local.txt"
        self.path.parent.mkdir()
        # Treat all new files as young even if CI suspends the test between publish and read.
        age = patch.object(result_ready, "SETTLE_SEC", 86400)
        sleep = patch.object(result_ready, "_sleep")
        age.start()
        self.addCleanup(age.stop)
        self.hold = sleep.start()
        self.addCleanup(sleep.stop)

    def publish(self, text):
        result_publish.publish_text(self.path, text, mode=0o600)

    def read(self):
        return result_ready.read_ready_result_with_identity(self.path)

    def require_xattrs(self):
        if sys.platform not in ("darwin", "linux"):
            self.skipTest("platform has no commit attribute backend")
        probe = self.path.with_suffix(".probe")
        try:
            with probe.open("w+b") as f:
                result_commit._set(f.fileno(), b"probe")
                self.assertEqual(result_commit._get(f.fileno()), b"probe")
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EPERM, errno.EACCES):
                raise
            self.skipTest(f"filesystem does not support commit attributes: {exc}")

    def marker(self):
        with self.path.open("rb") as f:
            return result_commit._get(f.fileno())

    def set_marker(self, value):
        with self.path.open("r+b") as f:
            result_commit._set(f.fileno(), value)

    def assert_held(self, body):
        self.hold.reset_mock()
        self.assertEqual(self.read().body, body)
        self.hold.assert_called_once_with(0.05)

    def test_atomic_publication_repeated_reads_have_no_hold(self):
        self.require_xattrs()
        text = "  完整的回复 👍\n"
        self.publish(text)
        self.assertTrue(self.marker())
        if hasattr(os, "getxattr"):
            self.assertEqual(os.getxattr(self.path, ATTR), self.marker())
        ready = self.read()
        self.assertEqual(ready.body, text.strip())
        self.assertEqual(ready.identity.digest, hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(self.read(), ready)
        self.assertEqual(gateway._live_source(self.path, ready.identity), text.strip())
        self.hold.assert_not_called()

    def test_hint_is_attached_before_rename_only_for_live_task_results(self):
        self.require_xattrs()
        staged = result_publish.stage_text(self.path, "new", mode=0o600)
        self.assertFalse(self.path.exists())
        with staged.open("rb") as f:
            tag = result_commit._get(f.fileno())
        result_publish.publish_staged(staged, self.path)
        self.assertEqual(self.marker(), tag)
        for path in (self.path.with_name("proactive-other.txt"), self.path.parent.parent / self.path.name):
            result_publish.publish_text(path, "other", mode=0o600)
            self.hold.reset_mock()
            self.assertEqual(result_ready.read_ready_result_with_identity(path).body, "other")
            self.hold.assert_called_once_with(0.05)

    def test_nonatomic_prefix_growing_during_hold_is_never_ready(self):
        with self.path.open("wb") as f:
            f.write(b"first")
            f.flush()

            def append(_):
                f.write(b" second")
                f.flush()

            self.hold.side_effect = append
            self.assertIsNone(self.read())
            self.hold.assert_called_once_with(0.05)
        self.hold.side_effect = None
        self.assert_held("first second")

    def test_missing_blank_and_partial_utf8_stay_unready(self):
        self.assertIsNone(self.read())
        for text in ("", " \n\t"):
            self.publish(text)
            self.assertIsNone(self.read())
        self.path.write_bytes(b"incomplete \xe2\x82")
        self.assertIsNone(self.read())
        self.publish("[no-send]\n")
        self.assertEqual(self.read().body, "[no-send]")

    def test_bad_or_cleared_marker_falls_back_to_hold(self):
        self.require_xattrs()
        self.publish("original")
        self.set_marker(b"forged")
        self.assert_held("original")
        if hasattr(os, "removexattr"):
            os.removexattr(self.path, ATTR)
        else:
            self.set_marker(b"")
        self.assert_held("original")

    def test_same_inode_and_mtime_but_different_body_invalidates_marker(self):
        self.require_xattrs()
        self.publish("first")
        before, marker = self.path.stat(), self.marker()
        self.path.write_bytes(b"other")
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.set_marker(marker)
        self.assertEqual(self.path.stat().st_ino, before.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assert_held("other")

    def test_different_mtime_with_same_inode_and_bytes_invalidates_marker(self):
        self.require_xattrs()
        self.publish("same")
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns - 2_000_000_000))
        self.assert_held("same")

    def replace_identical(self, marker=None):
        old = self.path.stat()
        new = self.path.with_suffix(".replacement")
        new.write_bytes(self.path.read_bytes())
        os.utime(new, ns=(old.st_atime_ns, old.st_mtime_ns))
        if marker is not None:
            with new.open("r+b") as f:
                result_commit._set(f.fileno(), marker)
        os.replace(new, self.path)
        self.assertNotEqual(self.path.stat().st_ino, old.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, old.st_mtime_ns)

    def test_copied_marker_on_an_identical_new_inode_is_stale(self):
        self.require_xattrs()
        self.publish("same")
        original = self.read()
        self.replace_identical(self.marker())
        self.assert_held("same")
        self.assertIsNone(gateway._live_source(self.path, original.identity))

    def test_replaced_during_hold_even_with_same_shape_is_not_ready(self):
        self.path.write_bytes(b"same")
        self.hold.side_effect = lambda _: self.replace_identical()
        self.assertIsNone(self.read())
        self.hold.assert_called_once_with(0.05)

    def test_replacement_while_validating_marker_is_not_ready(self):
        self.require_xattrs()
        self.publish("same")
        get = result_commit._get

        def replace_during_get(fd):
            tag = get(fd)
            self.replace_identical()
            return tag

        with patch.object(result_commit, "_get", side_effect=replace_during_get):
            self.assertIsNone(self.read())
        self.assert_held("same")

    def test_duplicate_publications_are_distinct_gateway_generations(self):
        self.publish("reply")
        first = self.read()
        self.publish("reply")
        second = self.read()
        self.assertNotEqual(first.identity, second.identity)
        self.assertEqual(first.body, second.body)
        self.assertIsNone(gateway._live_source(self.path, first.identity))
        self.assertEqual(gateway._live_source(self.path, second.identity), "reply")

    def test_publisher_or_reader_opt_out_preserves_hold(self):
        with patch.dict(os.environ, {OPT: "off"}):
            self.publish("writer disabled")
        self.assert_held("writer disabled")
        self.publish("reader disabled")
        with patch.dict(os.environ, {OPT: "off"}):
            self.assert_held("reader disabled")

    def test_unsupported_filesystem_preserves_hold(self):
        with patch.object(result_commit, "_set", side_effect=OSError("no xattrs")):
            self.publish("no metadata")
        self.assert_held("no metadata")
        self.publish("unreadable metadata")
        with patch.object(result_commit, "_get", side_effect=OSError("no xattrs")):
            self.assert_held("unreadable metadata")

    def test_concurrent_alternating_replacements_never_publish_prefixes(self):
        bodies = ["甲" * 32768 + "-first", "乙" * 32768 + "-other"]
        hashes = {body: hashlib.sha256((body + "\n").encode()).hexdigest() for body in bodies}
        barrier = threading.Barrier(2, timeout=10)
        self.publish(bodies[1] + "\n")

        def publish_rounds():
            for body in bodies * 8:
                barrier.wait()
                self.publish(body + "\n")
                barrier.wait()

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(publish_rounds)
            try:
                for expected in bodies * 8:
                    barrier.wait()
                    snapshot = self.read()
                    barrier.wait()
                    if snapshot:
                        self.assertIn(snapshot.body, hashes)
                        self.assertEqual(snapshot.identity.digest, hashes[snapshot.body])
                    self.assertEqual(self.read().body, expected)
                writer.result()
            finally:
                barrier.abort()


if __name__ == "__main__":
    unittest.main()
