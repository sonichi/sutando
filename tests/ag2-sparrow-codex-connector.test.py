#!/usr/bin/env python3
"""Run the package-canonical Codex adapter suite under repository coverage.

In CI it runs as three files; see tests/_helpers/suite_parts.py."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path

if os.name == "nt":
    print("ok - package codex-connector suite is covered by the Linux coverage job")
    raise SystemExit(0)

TARGET = (
    Path(__file__).resolve().parents[1]
    / "packages"
    / "ag2-sparrow"
    / "tests"
    / "test_codex_connector.py"
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers import suite_parts  # noqa: E402

_spec = importlib.util.spec_from_file_location("test_codex_connector", TARGET)
_suite = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _suite
_spec.loader.exec_module(_suite)
globals().update({n: v for n, v in vars(_suite).items() if isinstance(v, type) and issubclass(v, unittest.TestCase)})

if __name__ == "__main__":
    suite_parts.main(__file__)
