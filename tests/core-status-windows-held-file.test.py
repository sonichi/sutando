"""Exercise the actual status writer with a reader holding the previous snapshot."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

source = Path(__file__).resolve().parents[1] / "src" / "workspace_default.py"
spec = importlib.util.spec_from_file_location("status_writer", source)
writer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(writer)


class StatusPublication(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = Path(folder.name)
        self.target = self.publish("running")

    def publish(self, status):
        return writer.write_status("core-status.json", {"status": status}, workspace=self.workspace)

    def check_snapshot(self, status):
        self.assertEqual(json.loads(self.target.read_text(encoding="utf-8")), {"status": status})
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_reader_releases_after_first_failure(self):
        replace = os.replace
        with self.target.open("rb") as reader:
            def release_after_attempt(tmp, target):
                try:
                    replace(tmp, target)
                except PermissionError:
                    reader.close()
                    raise

            with patch.object(os, "replace", side_effect=release_after_attempt) as swap:
                self.assertEqual(self.publish("idle"), self.target)
                self.assertGreater(swap.call_count, 1)
        self.check_snapshot("idle")

    def test_permanent_error_preserves_old_record_and_removes_temporary_file(self):
        failure = PermissionError("held")
        with patch.object(writer, "Path", type(self.target)), patch.object(os, "name", "nt"), \
                patch.object(os, "replace", side_effect=failure) as swap, patch("time.sleep"):
            with self.assertRaises(PermissionError) as raised:
                self.publish("idle")
            self.assertIs(raised.exception, failure)
            self.assertGreater(swap.call_count, 1)
        self.check_snapshot("running")

    def test_windows_publication_retries_the_same_complete_snapshot(self):
        replace = os.replace
        attempts = []

        def held_once(tmp, target):
            attempts.append(tmp)
            if len(attempts) == 1:
                self.assertEqual(json.loads(target.read_bytes()), {"status": "running"})
                self.assertEqual(json.loads(tmp.read_bytes()), {"status": "idle"})
                raise PermissionError("held")
            replace(tmp, target)

        with patch.object(writer, "Path", type(self.target)), patch.object(os, "name", "nt"), \
                patch.object(os, "replace", side_effect=held_once):
            self.publish("idle")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.check_snapshot("idle")

    def test_a_newer_record_that_landed_during_the_wait_is_kept(self):
        real = os.replace
        for age, kept in ((60, "newer"), (-60, "idle")):
            tried = []

            def held(tmp, target):
                tried.append(tmp)
                if len(tried) == 1:
                    target.write_text('{"status": "newer"}', encoding="utf-8")
                    when = tmp.stat().st_mtime + age
                    os.utime(target, (when, when))
                    raise PermissionError("held")
                real(tmp, target)

            with self.subTest(age=age), patch.object(writer, "Path", type(self.target)), \
                    patch.object(os, "name", "nt"), patch("time.sleep"), patch.object(os, "replace", side_effect=held):
                self.publish("idle")
            self.check_snapshot(kept)

    def test_the_caller_is_told_when_a_newer_record_was_kept(self):
        shared = writer._shared_retry()
        tmp = self.target.with_name("draft")
        for lands, wrote in ((True, False), (False, True)):
            tmp.write_text('{"status": "idle"}', encoding="utf-8")
            when = tmp.stat().st_mtime + 60

            def wait(_seconds, lands=lands):
                if lands:
                    self.target.write_text('{"status": "newer"}', encoding="utf-8")
                    os.utime(self.target, (when, when))
            real, tried = os.replace, []

            def held_once(src, dst):
                tried.append(src)
                if len(tried) == 1:
                    raise PermissionError("held")
                real(src, dst)
            with self.subTest(lands=lands), patch.object(os, "name", "nt"), patch("time.sleep", side_effect=wait), \
                    patch.object(os, "replace", side_effect=held_once):
                self.assertIs(shared.replace_snapshot(tmp, self.target, keep_newer=True), wrote)
            self.assertEqual(tmp.exists(), not wrote)

    def test_a_record_dated_in_the_future_does_not_block_a_held_write(self):
        when = self.target.stat().st_mtime + 9999
        os.utime(self.target, (when, when))
        real, tried = os.replace, []

        def held_once(tmp, target):
            tried.append(tmp)
            if len(tried) == 1:
                raise PermissionError("held")
            real(tmp, target)

        with patch.object(writer, "Path", type(self.target)), patch.object(os, "name", "nt"), patch("time.sleep"), \
                patch.object(os, "replace", side_effect=held_once):
            self.publish("idle")
        self.check_snapshot("idle")

    def test_every_status_file_is_retried_and_another_error_is_not(self):
        for name in ("task-queue.json", "other.json"):
            with patch.object(writer, "Path", type(self.target)), \
                    patch.object(os, "name", "nt"), patch("time.sleep"), \
                    patch.object(os, "replace", side_effect=[PermissionError, OSError("second")]) as swap:
                with self.assertRaisesRegex(OSError, "second"):
                    writer.write_status(name, {}, workspace=self.workspace)
                self.assertEqual(swap.call_count, 2)

    def test_cleanup_error_preserves_the_publication_failure(self):
        failure = OSError("publication")
        windows = Mock(wraps=os)
        windows.name = "nt"
        windows.unlink.side_effect = PermissionError
        with patch.object(writer, "os", windows), patch.object(os, "replace", side_effect=failure):
            with self.assertRaises(OSError) as raised:
                self.publish("idle")
        self.assertIs(raised.exception, failure)
        windows.unlink.assert_called_once()
        self.assertEqual(json.loads(self.target.read_text(encoding="utf-8")), {"status": "running"})
        if os.name != "nt":
            with patch.object(os, "replace", side_effect=failure), \
                    patch.object(os, "unlink", side_effect=PermissionError("cleanup")):
                with self.assertRaisesRegex(PermissionError, "cleanup"):
                    self.publish("idle")


if __name__ == "__main__":
    unittest.main()
