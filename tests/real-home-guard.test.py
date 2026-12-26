#!/usr/bin/env python3
"""scripts/real_home_guard.py, and the home of its own that hermetic_env gives a test and its children.

Run: python3 tests/real-home-guard.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import hermetic_env, isolate_os_environ, isolated_child_env

isolate_os_environ()

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("real_home_guard", REPO / "scripts" / "real_home_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


class Guard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.list = Path(tmp.name) / "home", str(Path(tmp.name) / "names.json")
        (self.home / ".local/state/ag2-sparrow/locks/old").mkdir(parents=True)

    def run_guard(self, *argv):
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            return guard.main(list(argv), home=str(self.home)), said.getvalue()

    def after(self, change=lambda home: None):
        self.assertEqual(self.run_guard("before", self.list)[0], 0)
        change(self.home)
        return self.run_guard("after", self.list)

    def test_nothing_new_passes_also_without_any_of_the_folders(self):
        self.assertEqual(self.after(), (0, ""))
        self.home = self.home / "none"
        self.assertEqual(self.after(), (0, ""))

    def test_a_new_name_in_each_folder_fails_and_is_named(self):
        for name in (".local/state/ag2-sparrow/locks/new", ".config/ag2-sparrow/state/locks/x.lock", ".ag2-sparrow"):
            with self.subTest(name):
                rc, said = self.after(lambda home: (home / name).mkdir(parents=True))
                self.assertEqual(rc, 1, said)
                self.assertIn(f"  ~/{name}\n", said)

    def test_a_link_is_named_and_not_followed(self):
        rc, said = self.after(lambda home: (home / ".ag2-sparrow").symlink_to(home / ".local"))
        self.assertEqual((rc, said.count("  ~/")), (1, 1), said)

    def test_what_changed_or_went_or_lies_elsewhere_is_not_its_business(self):
        def change(home):
            (home / ".local/state/ag2-sparrow/locks/old").rmdir()
            (home / ".config/other").mkdir(parents=True)
        self.assertEqual(self.after(change), (0, ""))

    def test_many_are_counted_and_the_first_shown(self):
        rc, said = self.after(lambda home: [(home / f".local/state/ag2-sparrow/locks/n{i:02}").mkdir() for i in range(25)])
        self.assertIn("25 new", said)
        self.assertEqual((rc, said.count("  ~/")), (1, guard.SHOWN))
        self.assertIn("... and 5 more", said)

    def test_a_wrong_call_is_refused(self):
        self.assertEqual(self.run_guard("before")[0], 2)

    def test_both_runs_of_the_package_tests_in_ci_use_it(self):
        for name in ("packages/ag2-sparrow/tools/publish_gate.sh", ".github/workflows/ci.yml"):
            text = (REPO / name).read_text()
            lane = text.index("bash scripts/parallel-suite-lane.sh \"$WORKERS\"")
            self.assertTrue(-1 < text.find("real_home_guard.py before") < lane < text.find("real_home_guard.py after"), name)


@unittest.skipIf(os.name == "nt", "Windows has no user database")
class OwnHome(unittest.TestCase):
    ASK = "import os, pwd; print(pwd.getpwuid(os.geteuid()).pw_dir)"

    def child(self, env, *flags):
        done = subprocess.run([sys.executable, *flags, "-c", self.ASK], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout.strip()

    def test_this_process_and_its_children_share_one_and_no_home_variable_moves_it(self):
        import pwd
        mine = pwd.getpwuid(os.geteuid()).pw_dir
        self.assertTrue(os.path.basename(mine).startswith("passwd-home-"), mine)
        self.assertEqual(self.child(dict(os.environ)), mine)
        for env in (hermetic_env("/elsewhere"), isolated_child_env(PYTHONPATH="/a"), hermetic_env(PYTHONPATH="/a")):
            self.assertEqual(self.child(env), mine)

    def test_a_child_without_the_variables_would_get_the_real_one(self):
        # Why the guard is needed as well: -I ignores PYTHONPATH.
        import pwd
        self.assertNotEqual(self.child(dict(os.environ), "-I"), pwd.getpwuid(os.geteuid()).pw_dir)

    def test_another_users_entry_is_left_alone(self):
        import pwd
        if os.geteuid() != 0:
            self.assertFalse(os.path.basename(pwd.getpwuid(0).pw_dir).startswith("passwd-home-"))

    def test_the_interpreters_own_sitecustomize_still_runs(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "sitecustomize.py").write_text("import os\nos.environ['THEIRS'] = 'ran'\n")
            env = hermetic_env(PYTHONPATH="")
            env["PYTHONPATH"] += os.pathsep + d
            done = subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('THEIRS'))"], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual((done.stdout.strip(), done.stderr), ("ran", ""))


if __name__ == "__main__":
    unittest.main()
