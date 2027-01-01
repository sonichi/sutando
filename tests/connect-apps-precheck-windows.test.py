"""connect-precheck on Windows: which workspace a task path written in a tool input names.

Native tools write `C:\\ws\\tasks\\…` or `C:/ws/tasks/…`, Git Bash `/c/ws/tasks/…`. Each names exactly
the workspace on that drive; a path with no drive names none, and the configured one answers."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "skills" / "connect-apps" / "hooks" / "connect-precheck.py"

spec = importlib.util.spec_from_file_location("connect_precheck", str(SCRIPT))
cp = importlib.util.module_from_spec(spec)
sys.modules["connect_precheck"] = cp
spec.loader.exec_module(cp)


class Spellings(unittest.TestCase):
    def named(self, path):
        blob = json.dumps({"command": f"cat {path}"}, ensure_ascii=False)
        found = cp.task_file_pattern("nt").findall(blob)
        self.assertEqual([tid for _, tid in found], ["task-abc123"], path)
        return cp.windows_workspace(found[0][0])

    def test_every_spelling_keeps_its_drive(self):
        for path, workspace in ((r"D:\ws\tasks\task-abc123.txt", "D:/ws/"), ("D:/ws/tasks/task-abc123.txt", "D:/ws/"),
                                ("/d/ws/tasks/task-abc123.txt", "d:/ws/"), (r"D:\a/ws\tasks/task-abc123.txt", "D:/a/ws/"),
                                (r"D:\tasks\task-abc123.txt", "D:/"),
                                (r"C:\Users\Jane Doe\ws\tasks\task-abc123.txt", "C:/Users/Jane Doe/ws/"),
                                ("C:/x.txt C:/Users/Jane Doe/ws/tasks/task-abc123.txt", "C:/Users/Jane Doe/ws/")):
            with self.subTest(path):
                self.assertEqual(self.named(path), workspace)

    def test_a_path_without_a_drive_names_no_workspace(self):
        for path in ("tasks/task-abc123.txt", r"tasks\task-abc123.txt", "/ws/tasks/task-abc123.txt"):
            with self.subTest(path):
                self.assertIsNone(self.named(path))

    def test_the_workspace_is_the_one_the_path_names(self):
        with mock.patch.object(cp.os, "name", "nt"), mock.patch.object(cp, "Path", PureWindowsPath):
            self.assertEqual(cp.workspace_for(r"D:\Jane Doe\ws\tasks\task-abc123.txt"), PureWindowsPath("D:/Jane Doe/ws"))

    def test_the_end_of_a_path_that_can_t_be_read_is_not_taken_for_a_bare_one(self):
        for path in (r"C:\Users\O'Neil\ws\tasks\task-abc123.txt", "/c/Users/Jane Doe/ws/tasks/task-abc123.txt"):
            self.assertEqual(cp.task_file_pattern("nt").findall(json.dumps(path)), [], path)

    def test_an_archived_task_is_never_matched(self):
        self.assertEqual(cp.task_file_pattern("nt").findall(r"D:\ws\tasks\archive\task-abc123.txt"), [])


@unittest.skipUnless(os.name == "nt", "Windows path spellings")
class WindowsTaskPaths(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp()).resolve()
        (self.ws / "tasks").mkdir()
        (self.ws / "tasks" / "task-abc123.txt").write_text("task: hello\n")
        self.configured = Path(tempfile.mkdtemp()).resolve()
        fake = mock.MagicMock()
        fake.resolve_workspace.return_value = str(self.configured)
        patch = mock.patch.dict(sys.modules, {"workspace_default": fake})
        patch.start()
        self.addCleanup(patch.stop)

    def written(self, text):
        """What task_refs hands workspace_for for a tool input holding `text`."""
        refs = cp.task_refs(json.dumps({"command": f"cat {text}"}, ensure_ascii=False))
        self.assertEqual([tid for _, tid in refs], ["task-abc123"], text)
        return refs[0][0]

    def test_a_path_on_a_drive_names_its_own_workspace(self):
        posix = self.ws.as_posix()
        for path in (str(self.ws / "tasks" / "task-abc123.txt"), f"{posix}/tasks/task-abc123.txt",
                     f"/{posix[0].lower()}{posix[2:]}/tasks/task-abc123.txt"):
            # Handed over directly: the temp directory may hold a space, which ends a match.
            self.assertEqual(cp.workspace_for(path), self.ws)

    def test_a_path_on_another_drive_never_reads_this_one(self):
        self.assertEqual(cp.workspace_for(self.written("Q:/nowhere/ws/tasks/task-abc123.txt")), Path("Q:/nowhere/ws"))

    def test_a_path_without_a_drive_uses_the_configured_workspace(self):
        self.assertEqual(cp.workspace_for(self.written("tasks/task-abc123.txt")), self.configured)


if __name__ == "__main__":
    unittest.main()
