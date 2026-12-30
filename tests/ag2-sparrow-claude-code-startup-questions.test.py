#!/usr/bin/env python3
"""Run the claude-code adapter suite's startup-question tests (folder trust, Chrome) under repository coverage."""
import os
import sys
import unittest
from pathlib import Path

if os.name == "nt":
    print("ok - package claude-code startup questions are covered by the Linux coverage job")
    raise SystemExit(0)

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tests"))
import test_claude_code_adapter as suite  # noqa: E402


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(map(loader.loadTestsFromTestCase, (suite.FolderTrust, suite.ChromeQuestionCard)))


if __name__ == "__main__":
    unittest.main()
