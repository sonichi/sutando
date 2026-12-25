#!/usr/bin/env python3
"""A suite that is split over several test files: each test runs in exactly one of them, and every part has its file."""
import re
import unittest
from pathlib import Path

from _helpers.parts import part_of

TESTS = Path(__file__).resolve().parent


class Sample(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
    def test_c(self): pass


class Another(unittest.TestCase):
    def test_d(self): pass
    def test_e(self): pass


class Parts(unittest.TestCase):
    def test_every_test_is_in_exactly_one_part(self):
        loader = unittest.TestLoader()
        whole = unittest.TestSuite([loader.loadTestsFromTestCase(Sample), unittest.TestSuite([loader.loadTestsFromTestCase(Another)])])
        for n in (1, 2, 3, 7):
            got = [t.id().rsplit(".", 1)[1] for i in range(1, n + 1) for t in part_of(i, n)(loader, whole, None)]
            self.assertEqual(sorted(got), ["test_a", "test_b", "test_c", "test_d", "test_e"], n)
        for i, n in ((0, 2), (3, 2)):
            with self.assertRaises(ValueError):
                part_of(i, n)

    def test_every_part_has_its_file(self):
        parts: "dict[str, list[tuple[int, int]]]" = {}
        for path in sorted(TESTS.glob("*.test.py")):
            text = path.read_text(encoding="utf-8")
            for target, i, n in re.findall(r'^run_part\("([^"]+)", (\d+), (\d+)\)', text, re.M):
                parts.setdefault(target, []).append((int(i), int(n)))
            for i, n in re.findall(r'^load_tests = globals\(\)\.get\("load_tests"\) or part_of\((\d+), (\d+)\)', text, re.M):
                parts.setdefault(f"tests/{path.name}", []).append((int(i), int(n)))
        self.assertGreaterEqual(len(parts), 2)
        for target, held in parts.items():
            self.assertTrue((TESTS.parent / target).is_file(), target)
            n = held[0][1]
            self.assertEqual(sorted(held), [(i, n) for i in range(1, n + 1)], target)


if __name__ == "__main__":
    unittest.main()
