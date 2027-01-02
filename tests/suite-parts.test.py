#!/usr/bin/env python3
"""Every test of a suite split by tests/_helpers/suite_parts.py runs in exactly one part.

Drives real files: a base suite and its part files in a temp folder, run as CI and as a person
would run them; then checks every split suite in this repository. Run: python3 tests/suite-parts.test.py
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import suite_parts

TESTS = Path(__file__).resolve().parent
HELPER = TESTS / "_helpers" / "suite_parts.py"
PART = "from _helpers import suite_parts\nif __name__ == '__main__':\n    suite_parts.main(__file__)\n"
BASE = ("import unittest\nclass A(unittest.TestCase):\n    pass\nclass B(unittest.TestCase):\n    pass\n"
        "for i in range(4):\n    setattr(A, f'test_a{i}', lambda self: None)\n"
        "for i in range(3):\n    setattr(B, f'test_b{i}', lambda self: None)\n" + PART)
ALL = sorted([f"test_a{i}" for i in range(4)] + [f"test_b{i}" for i in range(3)])


class SuiteParts(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "_helpers").mkdir()
        shutil.copy(HELPER, self.dir / "_helpers" / "suite_parts.py")
        (self.dir / "big.test.py").write_text(BASE)

    def run_file(self, name, *args, ci=True):
        env = {k: v for k, v in os.environ.items() if k != "CI"}
        got = subprocess.run([sys.executable, str(self.dir / name), "-v", *args], capture_output=True, text=True,
                             env={**env, **({"CI": "true"} if ci else {})})
        return got.returncode, re.findall(r"^(test_\w+)", got.stderr, re.M), got.stderr

    def ran_in_ci(self):
        got = [self.run_file(p.name) for p in sorted(self.dir.glob("*.test.py"))]
        self.assertEqual({rc for rc, _, _ in got}, {0}, got)
        return [tests for _, tests, _ in got]

    def test_each_test_runs_in_exactly_one_part_for_any_number_of_files(self):
        for last in (1, 2, 3):
            if last > 1:
                (self.dir / f"big-part{last}.test.py").write_text(PART)
            with self.subTest(files=last):
                parts = self.ran_in_ci()
                self.assertEqual(sorted(sum(parts, [])), ALL)
                self.assertTrue(all(parts), parts)

    def test_a_part_does_not_stand_in_for_the_module_its_suite_is_named_after(self):
        (self.dir / "big.py").write_text("SIZE = 1\n")
        (self.dir / "big.test.py").write_text("from big import SIZE\n" + BASE)
        (self.dir / "big-part2.test.py").write_text(PART)
        self.assertEqual(sorted(sum(self.ran_in_ci(), [])), ALL)

    def test_outside_ci_running_every_file_runs_each_test_once(self):
        for last in (2, 3):
            (self.dir / f"big-part{last}.test.py").write_text(PART)
        got = {p.name: self.run_file(p.name, ci=False) for p in sorted(self.dir.glob("*.test.py"))}
        self.assertEqual({rc for rc, _, _ in got.values()}, {0}, got)
        self.assertEqual(sorted(sum((ran for _, ran, _ in got.values()), [])), ALL)
        self.assertEqual(sorted(got["big.test.py"][1]), ALL, "the base file alone runs the whole suite")

    def test_a_named_test_runs_from_any_file(self):
        (self.dir / "big-part2.test.py").write_text(PART)
        for name in ("A.test_a0", "A.test_a1"):
            for file in ("big.test.py", "big-part2.test.py"):
                for ci in (True, False):
                    self.assertEqual(self.run_file(file, name, ci=ci)[1], [name.split(".")[1]], (file, ci))

    def test_each_part_keeps_the_suite_class_of_the_module(self):
        (self.dir / "big.test.py").write_text(
            "import unittest\nclass Side(unittest.TestSuite):\n    def run(self, result, debug=False):\n"
            "        print('side by side')\n        return super().run(result, debug)\n"
            "def load_tests(loader, tests, pattern):\n    return Side(tests)\n" + BASE)
        (self.dir / "big-part2.test.py").write_text(PART)
        for name in ("big.test.py", "big-part2.test.py"):
            got = subprocess.run([sys.executable, str(self.dir / name)], capture_output=True, text=True,
                                 env={**os.environ, "CI": "true"})
            self.assertEqual((got.returncode, got.stdout), (0, "side by side\n"), got.stderr)
        self.assertEqual(sorted(sum(self.ran_in_ci(), [])), ALL)

    def test_a_gap_in_the_part_numbers_stops_every_part(self):
        (self.dir / "big-part3.test.py").write_text(PART)
        for name in ("big.test.py", "big-part3.test.py"):
            rc, ran, err = self.run_file(name)
            self.assertNotEqual(rc, 0)
            self.assertEqual(ran, [])
            self.assertIn("numbered 2..2", err)


class SplitSuitesInThisRepo(unittest.TestCase):
    def test_the_parts_of_each_split_suite_hold_every_test_once(self):
        bases = sorted({p.with_name(re.sub(r"-part[0-9]+(?=\.test\.py$)", "", p.name))
                        for p in TESTS.rglob("*-part[0-9]*.test.py")})
        self.assertTrue(bases, "no split suite left: drop this helper")
        for base in bases:
            with self.subTest(suite=base.name):
                spec = importlib.util.spec_from_file_location("split_suite", base)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                every = [t.id() for t in suite_parts._flat(unittest.defaultTestLoader.loadTestsFromModule(module))]
                files = suite_parts.parts_of(base)
                parts = [t.id() for i in range(len(files))
                         for t in suite_parts._flat(suite_parts.PartLoader(i, len(files)).loadTestsFromModule(module))]
                self.assertEqual(sorted(parts), sorted(every))
                self.assertEqual(len(set(every)), len(every))
                for file in files:
                    self.assertIn("suite_parts.main(__file__)", file.read_text(), file.name)


if __name__ == "__main__":
    unittest.main()
