#!/usr/bin/env python3
"""The app checkout's `workspace` entry is a directory junction on Windows. Here it is a real one on
Windows and an emulated one elsewhere; the durable workspace behind it must keep every file."""
import contextlib
import errno
import io
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import workspace_layout as wl  # noqa: E402

TAG = 0xA0000003


class Junction(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = Path(folder.name).resolve()
        self.root = app / "engine" / "sutando"
        self.root.mkdir(parents=True)
        self.durable, self.other = app / "workspace", app / "other"
        for place in (self.durable, self.other):
            place.mkdir()
            (place / ".gitkeep").write_text("")
        self.ws = self.root / "workspace"
        if os.name != "nt":
            self._emulate()
        import _winapi
        self.api = _winapi

    def _emulate(self):
        """A symlink that only `lstat` and `rmdir` can tell from a folder, as with a junction."""
        made = set()
        lstat, is_symlink = Path.lstat, Path.is_symlink

        def create(target, entry):
            if os.path.lexists(entry):
                raise FileExistsError(entry)
            os.symlink(target, entry, target_is_directory=True)
            made.add(entry)

        def rmdir(path):
            if str(path) in made:
                made.remove(str(path))
                return os.unlink(path)
            return os.rmdir(path)

        def entry_stat(path):
            real = lstat(path)
            return types.SimpleNamespace(st_mode=real.st_mode, st_reparse_tag=TAG if str(path) in made else 0)

        fake_os = types.SimpleNamespace(**vars(os))
        fake_os.name, fake_os.rmdir = "nt", rmdir
        for patch in (mock.patch.dict(sys.modules, _winapi=types.SimpleNamespace(CreateJunction=create)),
                      mock.patch.object(wl, "os", fake_os), mock.patch.object(Path, "lstat", entry_stat),
                      mock.patch.object(stat, "IO_REPARSE_TAG_MOUNT_POINT", TAG, create=True),
                      mock.patch.object(Path, "is_symlink", lambda p: str(p) not in made and is_symlink(p))):
            patch.start()
            self.addCleanup(patch.stop)

    def link(self, target):
        self.api.CreateJunction(str(target), str(self.ws))

    def ensure(self, action):
        report = wl.ensure_workspace_layout(self.root)
        self.assertEqual(report["action"], action, report)
        for place in (self.durable, self.other):
            self.assertTrue((place / ".gitkeep").exists(), f"lost a file in {place}")
        return report

    def healed(self, action):
        self.ensure(action)
        self.assertTrue(wl.is_junction(self.ws))
        self.assertEqual(wl.inspect_layout(self.root)["state"], "ok")

    def test_a_healthy_junction_is_ok_and_left_alone(self):
        (self.durable / "task.txt").write_text("keep")
        self.link(self.durable)
        with mock.patch.object(self.api, "CreateJunction", side_effect=AssertionError("made again")):
            self.ensure("none")
        self.assertEqual((self.ws / "task.txt").read_text(), "keep")

    def test_an_almost_empty_workspace_behind_a_junction_is_not_an_empty_folder(self):
        self.link(self.durable)
        self.assertEqual(wl.inspect_layout(self.root)["state"], "ok")

    def test_a_missing_entry_becomes_a_junction(self):
        self.healed("healed-missing")

    def test_a_junction_to_another_place_is_relinked(self):
        self.link(self.other)
        self.healed("healed-wrong-target")

    def test_a_junction_to_nowhere_is_relinked(self):
        gone = self.root.parent / "gone"
        gone.mkdir()
        self.link(gone)
        gone.rmdir()
        self.healed("healed-dangling")

    def test_a_folder_with_files_is_left_alone(self):
        self.ws.mkdir()
        (self.ws / "stray.txt").write_text("x")
        self.ensure("left-broken")
        self.assertTrue((self.ws / "stray.txt").exists())

    def test_a_workspace_that_is_itself_a_junction_is_not_a_target(self):
        real = self.durable.rename(self.durable.with_name("real"))
        self.api.CreateJunction(str(real), str(self.durable))
        self.assertIsNone(wl.app_workspace_target(self.root))

    def test_a_half_made_junction_leaves_no_folder_behind(self):
        def half(target, entry):
            os.mkdir(entry)
            raise PermissionError("no reparse point")

        with mock.patch.object(self.api, "CreateJunction", half):
            self.assertIn("no reparse point", self.ensure("heal-failed")["detail"])
        self.assertFalse(os.path.lexists(self.ws))
        self.healed("healed-missing")

    def test_a_faster_starter_counts_only_when_its_link_is_right(self):
        create = self.api.CreateJunction
        for winner, action in ((self.other, "heal-failed"), (self.durable, "healed-missing")):
            def raced(target, entry):
                create(str(winner), entry)
                raise FileExistsError(entry)

            with self.subTest(winner=winner.name), mock.patch.object(self.api, "CreateJunction", raced):
                self.ensure(action)
            wl.os.rmdir(self.ws)

    def test_a_link_made_during_the_repair_is_kept_with_everything_behind_it(self):
        seen = wl.inspect_layout(self.root)
        self.assertEqual(seen["state"], "missing")
        self.link(self.durable)
        with mock.patch.object(wl, "inspect_layout", return_value=seen), \
                mock.patch.object(wl.os, "rmdir", side_effect=AssertionError("removed")):
            self.ensure("healed-missing")
        self.assertEqual(self.ws.resolve(), self.durable)

    def said_at_start(self):
        """What `workspace_layout.py --ensure`, which startup.sh runs, prints when it refuses."""
        out = io.StringIO()
        with mock.patch.object(wl, "_repo_root", return_value=self.root), contextlib.redirect_stderr(out):
            self.assertEqual(wl.main(["workspace_layout.py", "--ensure"]), 2)
        self.assertIn("Services can't start", out.getvalue())
        return out.getvalue()

    def test_a_link_whose_target_can_t_be_read_is_left_alone(self):
        self.link(self.durable)
        resolve = Path.resolve

        def denied(path, strict=False):
            if path == self.ws and strict:
                raise PermissionError("denied")
            return resolve(path, strict)

        with mock.patch.object(Path, "resolve", denied):
            self.assertIn("denied", self.ensure("left-broken")["detail"])
            said = self.said_at_start()
        self.assertIn(f"the target of the link {self.ws} can't be read: restore access to that folder "
                      "or remove the link, then start again", said)
        self.assertEqual(wl.inspect_layout(self.root)["state"], "ok")

    def test_a_link_that_leads_nowhere_for_sure_is_relinked(self):
        resolve = Path.resolve
        invalid_name = OSError(errno.EINVAL, "invalid name")
        invalid_name.winerror = 123
        # A circle, before Python 3.13 and since; then a target Windows can't parse.
        for error in (RuntimeError("loop"), OSError(errno.ELOOP, "loop"), invalid_name):
            self.link(self.other)
            circle = [error]

            def loop(path, strict=False):
                if path == self.ws and strict and circle:
                    raise circle.pop()
                return resolve(path, strict)

            with self.subTest(error=type(error).__name__), mock.patch.object(Path, "resolve", loop):
                self.ensure("healed-dangling")
            self.assertEqual(wl.inspect_layout(self.root)["state"], "ok")
            wl.os.rmdir(self.ws)

    def test_a_workspace_that_vanishes_during_the_repair_is_not_reported_as_healed(self):
        create = self.api.CreateJunction

        def gone(target, entry):
            create(target, entry)
            (self.durable / ".gitkeep").unlink()
            self.durable.rmdir()

        with mock.patch.object(self.api, "CreateJunction", gone):
            self.assertEqual(wl.ensure_workspace_layout(self.root)["action"], "heal-failed")

    def test_an_unreadable_entry_is_never_taken_for_a_folder(self):
        self.link(self.durable)
        read = Path.lstat

        def busy(path):
            if path == self.ws:
                raise PermissionError("busy")
            return read(path)

        with mock.patch.object(Path, "lstat", busy):
            self.assertIn("busy", self.ensure("left-broken")["detail"])
            self.assertIn(f"restore access to {self.ws}, then start again", self.said_at_start())
        self.assertEqual(wl.inspect_layout(self.root)["state"], "ok")


if __name__ == "__main__":
    unittest.main()
