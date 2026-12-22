#!/usr/bin/env python3
"""Every test of a suite split by tests/_helpers/suite_parts.py runs in exactly one part.

Drives real files: a base suite and its part files in a temp folder, run as CI and as a person
would run them. Run: python3 tests/suite-parts.test.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parent / "_helpers" / "suite_parts.py"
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

    def test_outside_ci_the_base_file_runs_everything(self):
        (self.dir / "big-part2.test.py").write_text(PART)
        self.assertEqual(sorted(self.run_file("big.test.py", ci=False)[1]), ALL)

    def test_a_named_test_runs_whichever_part_holds_it(self):
        (self.dir / "big-part2.test.py").write_text(PART)
        for name in ("A.test_a0", "A.test_a1"):
            self.assertEqual(self.run_file("big.test.py", name)[1], [name.split(".")[1]])

    def test_a_gap_in_the_part_numbers_stops_every_part(self):
        (self.dir / "big-part3.test.py").write_text(PART)
        for name in ("big.test.py", "big-part3.test.py"):
            rc, ran, err = self.run_file(name)
            self.assertNotEqual(rc, 0)
            self.assertEqual(ran, [])
            self.assertIn("numbered 2..2", err)


if __name__ == "__main__":
    unittest.main()
