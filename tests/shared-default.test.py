#!/usr/bin/env python3
"""The core's saved default model, put back after a worker in the core's folder is switched
(skills/model-switch/scripts/shared_default.py).

- restore puts the snapshotted `model` back only when the key names the model just switched to;
  another writer's value since is left alone (OTHER), an unchanged key is UNCHANGED.
- A folder that saved no default is left with none; every other key and the file's mode are kept.
- An unreadable file is FAILED (exit 1), never a guess.

Run: python3 tests/shared-default.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("shared_default", ROOT / "skills" / "model-switch" / "scripts" / "shared_default.py")
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)


class Restore(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name) / "settings.json"
        self.write({"model": "opus", "permissions": {"allow": ["Bash"]}})
        os.chmod(self.path, 0o600)

    def write(self, data):
        self.path.write_text(json.dumps(data))

    def read(self):
        return json.loads(self.path.read_text())

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = sd.main(list(argv))
        return rc, out.getvalue().strip()

    def test_the_workers_save_is_put_back_and_nothing_else_changes(self):
        snap = sd.snapshot(self.path)
        self.assertEqual(snap, {"has": True, "model": "opus"})
        self.write({"model": "sonnet", "permissions": {"allow": ["Bash"]}, "apiKeyHelper": "x"})
        os.chmod(self.path, 0o600)
        self.assertEqual(sd.restore(self.path, snap, "sonnet"), "RESTORED")
        self.assertEqual(self.read(), {"model": "opus", "permissions": {"allow": ["Bash"]}, "apiKeyHelper": "x"})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_unchanged_and_another_writers_value_are_left(self):
        snap = sd.snapshot(self.path)
        self.assertEqual(sd.restore(self.path, snap, "sonnet"), "UNCHANGED")
        self.write({"model": "haiku"})
        self.assertEqual(sd.restore(self.path, snap, "sonnet"), "OTHER haiku")
        self.assertEqual(self.read(), {"model": "haiku"})

    def test_no_saved_default_stays_none(self):
        self.write({"permissions": {}})
        snap = sd.snapshot(self.path)
        self.assertEqual(snap, {"has": False, "model": None})
        self.write({"permissions": {}, "model": "sonnet"})
        self.assertEqual(sd.restore(self.path, snap, "sonnet"), "RESTORED")
        self.assertEqual(self.read(), {"permissions": {}})
        self.write({"permissions": {}})
        self.assertEqual(sd.restore(self.path, snap, "sonnet"), "UNCHANGED")

    def test_the_command_line(self):
        rc, snap = self.cli("snapshot", "--settings", str(self.path))
        self.assertEqual((rc, json.loads(snap)), (0, {"has": True, "model": "opus"}))
        self.write({"model": "fable"})
        self.assertEqual(self.cli("restore", "--settings", str(self.path), "--snapshot", snap, "--switched", "fable"),
                         (0, "RESTORED"))
        self.path.write_text("not json")
        rc, said = self.cli("restore", "--settings", str(self.path), "--snapshot", snap, "--switched", "fable")
        self.assertEqual(rc, 1)
        self.assertTrue(said.startswith("FAILED"))
        rc, said = self.cli("restore", "--settings", str(self.path), "--snapshot", "[]", "--switched", "fable")
        self.assertEqual(rc, 1)

    def test_an_unrelated_edit_between_read_and_rename_is_kept_and_the_model_restored(self):
        snap = sd.snapshot(self.path)
        self.write({"model": "sonnet", "permissions": {"allow": ["Bash"]}})
        real, calls = sd._read_bytes, []

        def edited_after_first_read(path):
            raw = real(path)
            calls.append(raw)
            if len(calls) == 1:     # another writer (Claude Code) saves a key of its own right now
                self.write({"model": "sonnet", "permissions": {"allow": ["Bash"]}, "apiKeyHelper": "k"})
            return raw
        with unittest.mock.patch.object(sd, "_read_bytes", edited_after_first_read):
            self.assertEqual(sd.restore(self.path, snap, "sonnet"), "RESTORED")
        self.assertEqual(self.read(), {"model": "opus", "permissions": {"allow": ["Bash"]}, "apiKeyHelper": "k"})
        self.assertEqual(len(calls), 4, "read, re-check (changed), fresh read, re-check")

    def test_a_file_that_never_stops_changing_is_refused_not_overwritten(self):
        snap = sd.snapshot(self.path)
        self.write({"model": "sonnet"})
        real, n = sd._read_bytes, [0]

        def always_edited(path):
            raw = real(path)
            n[0] += 1
            self.write({"model": "sonnet", "tick": n[0]})
            return raw
        with unittest.mock.patch.object(sd, "_read_bytes", always_edited):
            with self.assertRaises(sd.Raced):
                sd.restore(self.path, snap, "sonnet")
        self.assertEqual(self.read()["model"], "sonnet")
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["settings.json"])

    def test_a_settings_file_that_is_no_object_or_cannot_be_written_fails_and_leaves_no_temp(self):
        self.path.write_text("[]")
        with self.assertRaises(ValueError):
            sd.snapshot(self.path)
        self.write({"model": "sonnet"})
        with unittest.mock.patch.object(sd.os, "replace", side_effect=OSError("read-only")):
            with self.assertRaises(OSError):
                sd.restore(self.path, {"has": True, "model": "opus"}, "sonnet")
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["settings.json"])
        self.assertEqual(self.read(), {"model": "sonnet"})


if __name__ == "__main__":
    unittest.main()
