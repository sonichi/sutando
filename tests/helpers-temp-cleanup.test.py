#!/usr/bin/env python3
"""A test process that imports _helpers leaves no temp folder behind, and removes nobody else's."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import temp_cleanup

TESTS = Path(__file__).resolve().parent
SHORT = "/tmp" if os.path.isdir("/tmp") else None


class TempCleanup(unittest.TestCase):
    def left(self, body: str, before: str = "", code: int = 0, **env: str) -> "list[str]":
        """What a process running `body` leaves in a temp folder of its own."""
        with tempfile.TemporaryDirectory(dir=SHORT) as d:
            source = f"import os, sys, tempfile\n{before}\nsys.path.insert(0, {str(TESTS)!r})\nimport _helpers\n{body}"
            r = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "TMPDIR": d, "TEMP": d, "TMP": d, **env})
            self.assertEqual((r.returncode, r.stderr), (code, ""))
            return sorted(os.listdir(d))

    def test_folders_go_with_what_is_in_them(self):
        self.assertEqual(self.left(
            "d = tempfile.mkdtemp()\nopen(os.path.join(d, 'f'), 'w').close()\n"
            "from tempfile import mkdtemp\nmkdtemp(prefix='named-')"), [])

    def test_folders_go_after_a_failed_test_too(self):
        self.assertEqual(self.left("tempfile.mkdtemp()\nsys.exit(1)", code=1), [])

    def test_the_shared_environment_leaves_nothing(self):
        self.assertEqual(self.left("from _helpers.hermetic_env import isolate_os_environ\nisolate_os_environ()"), [])

    def test_a_folder_made_before_the_import_stays(self):
        self.assertEqual(self.left("pass", before="tempfile.mkdtemp(prefix='theirs-', suffix='-x')")[0][:7], "theirs-")

    def test_what_a_link_points_to_stays(self):
        before = "p = os.path.join(tempfile.gettempdir(), 'outside')\nos.mkdir(p)\nopen(os.path.join(p, 'kept'), 'w').close()"
        self.assertEqual(self.left("os.symlink(p, os.path.join(tempfile.mkdtemp(), 'link'))\n"
                                   "import atexit\natexit._run_exitfuncs()\nassert os.listdir(p) == ['kept']", before=before),
                         ["outside"])

    @unittest.skipIf(os.name == "nt", "Windows does not rename over a folder")
    def test_a_folder_that_took_the_place_of_one_stays(self):
        body = ("d = tempfile.mkdtemp(dir=os.path.dirname(p))\nos.rename(p, d)\n"
                "assert os.listdir(d) == ['kept']")
        before = "p = os.path.join(tempfile.gettempdir(), 'older')\nos.mkdir(p)\nopen(os.path.join(p, 'kept'), 'w').close()"
        self.assertEqual(len(self.left(body, before=before)), 1)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_a_forked_child_leaves_its_parents_folders(self):
        self.assertEqual(self.left(
            "d = tempfile.mkdtemp()\npid = os.fork()\nif pid == 0:\n    sys.exit(0)\n"
            "os.waitpid(pid, 0)\nassert os.path.isdir(d)"), [])

    @unittest.skipIf(os.name == "nt", "a shell, and rights Windows does not have")
    def test_what_a_child_leaves_goes_too(self):
        for name, child in (("one that ends", "['bash', '-c', 'mkdir \"$TMPDIR/theirs\"; exit 3']"),
                            ("one that is killed", "['bash', '-c', 'mkdir \"$TMPDIR/theirs\"; kill -9 $$']"),
                            ("a folder nobody may enter", "['bash', '-c', 'mkdir -p \"$TMPDIR/a/b/c\"; chmod 0 \"$TMPDIR/a/b\" \"$TMPDIR/a\"']")):
            with self.subTest(name):
                self.assertEqual(self.left(f"import subprocess\nsubprocess.run({child})\nassert os.listdir(tempfile.gettempdir())"), [])

    def test_a_child_that_is_a_test_process_too_uses_its_parents_folder_and_leaves_it(self):
        child = f"import os, sys, tempfile; sys.path.insert(0, {str(TESTS)!r}); import _helpers; tempfile.mkdtemp(); print(tempfile.gettempdir())"
        self.assertEqual(self.left("import subprocess\nmine = tempfile.mkdtemp()\n"
                                   f"said = subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True).stdout.strip()\n"
                                   "assert said == tempfile.gettempdir() and os.listdir(said) == [os.path.basename(mine)], said"), [])

    def test_a_child_stays_in_the_folder_its_parent_gives_it(self):
        child = f"import sys, tempfile; sys.path.insert(0, {str(TESTS)!r}); import _helpers; print(tempfile.gettempdir())"
        self.assertEqual(self.left("import subprocess\nd = os.path.join(tempfile.mkdtemp(), 'x' * 40)\nos.mkdir(d)\n"
                                   f"said = subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True, "
                                   "env={**os.environ, 'TMPDIR': d}).stdout.strip()\nassert said == d, said"), [])

    @unittest.skipUnless(SHORT, "needs /tmp")
    def test_a_long_temp_path_is_not_made_longer(self):
        body = "d = tempfile.gettempdir()\nassert os.path.dirname(d) == '/tmp' and os.environ['TMPDIR'] == d, d\nprint(d)"
        with tempfile.TemporaryDirectory(dir=SHORT) as d:
            deep = os.path.join(d, "x" * 40)
            os.mkdir(deep)
            source = f"import os, sys, tempfile\nsys.path.insert(0, {str(TESTS)!r})\nimport _helpers\n{body}"
            r = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "TMPDIR": deep})
            self.assertEqual((r.returncode, r.stderr, os.listdir(deep)), (0, "", []))
        self.assertFalse(os.path.exists(r.stdout.strip()), "it goes too")

    @unittest.skipUnless(SHORT, "needs /tmp")
    def test_a_long_temp_path_is_used_where_tmp_is_not_allowed(self):
        before = ("d = os.path.join(tempfile.gettempdir(), 'x' * 40)\nos.mkdir(d)\ntempfile.tempdir = d\nreal = os.mkdir\n"
                  "def mkdir(path, *a, **k):\n    if os.path.dirname(path) == '/tmp': raise PermissionError(path)\n"
                  "    return real(path, *a, **k)\nos.mkdir = mkdir")
        self.assertEqual(self.left("assert os.path.dirname(tempfile.gettempdir()) == d\nassert os.listdir(d)", before=before),
                         ["x" * 40])

    @unittest.skipUnless(SHORT, "needs /tmp")
    def test_a_folder_asked_for_without_a_mark_never_holds_it_wherever_the_mark_would_come_from(self):
        spells = "tempfile._RandomNameSequence.__next__ = lambda self: 'ab_zq_ab'"  # the worst names tempfile can draw
        body = ("from _helpers.temp_cleanup import folder_without\nassert 'zq' in tempfile.mkdtemp()\n"
                "d = folder_without('zq', 'box-')\nassert os.path.isdir(d) and 'zq' not in d, d\nprint(d)")
        source = f"import os, sys, tempfile\n{spells}\nsys.path.insert(0, {str(TESTS)!r})\nimport _helpers\n{body}"
        r = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertFalse(os.path.exists(r.stdout.strip()), "it goes too")
        self.assertEqual(self.left("from _helpers.temp_cleanup import folder_without\nd = folder_without('zq', 'box-')\n"
                                   "assert os.path.dirname(d) == tempfile.gettempdir()"), [])
        for mark in ("12", "box", ""):
            with self.assertRaises(ValueError):
                temp_cleanup.folder_without(mark, "box-")

    def test_they_can_be_kept_for_a_look(self):
        self.assertEqual(len(self.left("tempfile.mkdtemp()", SUTANDO_TEST_KEEP_TEMP="1")), 1)


if __name__ == "__main__":
    unittest.main()
