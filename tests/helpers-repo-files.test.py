#!/usr/bin/env python3
"""tests/_helpers/repo_files.py: a scan sees the repository's files, not what git ignores.

Run: python3 tests/helpers-repo-files.test.py
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

from _helpers.repo_files import repo_files  # noqa: E402


class RepoFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.write(".gitignore", "build/\n")
        self.write("src/kept.py")
        self.write("src/gone.py")
        self.write("docs/other.md")
        self.git("add", "-A")
        (self.repo / "src/gone.py").unlink()
        self.write("src/new é.py")
        self.write("src/build/copy.py")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, name, text=""):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_tracked_and_new_files_without_ignored_or_deleted_ones(self):
        self.assertEqual(repo_files(self.repo, "src"), [self.repo / "src/kept.py", self.repo / "src/new é.py"])

    def test_several_roots(self):
        names = [str(p.relative_to(self.repo)) for p in repo_files(self.repo, "src", "docs")]
        self.assertEqual(names, ["docs/other.md", "src/kept.py", "src/new é.py"])

    def test_a_folder_that_is_no_repository_is_an_error_not_an_empty_scan(self):
        with tempfile.TemporaryDirectory() as td, self.assertRaises(subprocess.CalledProcessError):
            repo_files(Path(td), "src")


if __name__ == "__main__":
    unittest.main()
