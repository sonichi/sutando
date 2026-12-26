#!/usr/bin/env python3
"""The room ops skill runs without src/, with its own copy of write_outcome: the same tests, on that copy."""
import importlib.util
import sys
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "agent-room-ops"))
import write_outcome  # noqa: E402  the test file below then takes this one

spec = importlib.util.spec_from_file_location("write_outcome_tests", ROOT / "tests" / "write-outcome.test.py")
tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tests)
OutcomeTest = tests.OutcomeTest


class CopyTest(unittest.TestCase):
    def test_it_is_the_skills_own_copy(self):
        self.assertIs(tests.wo, write_outcome)
        self.assertEqual(Path(write_outcome.__file__).parent.name, "agent-room-ops")


if __name__ == "__main__":
    unittest.main()
