#!/usr/bin/env python3
"""Run the package-canonical claude-code connect suite under repository coverage."""
import os
import sys
import unittest
from pathlib import Path

if os.name == "nt":
    print("ok - package claude-code connect suite is covered by the Linux coverage job")
    raise SystemExit(0)

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tests"))
import test_claude_code_connect as suite  # noqa: E402

globals().update({name: case for name, case in vars(suite).items()
                  if isinstance(case, type) and issubclass(case, unittest.TestCase)})

if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
