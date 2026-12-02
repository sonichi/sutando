#!/usr/bin/env python3
"""Run the package Hatch suite's auto-close cases under repository coverage.

The whole Hatch adapter suite runs in the ag2-sparrow publish gate; this runs only its
CloseUnanswered cases from tests/, so the coverage job measures the keepawake auto-close.
Run: python3 tests/ag2-sparrow-hatch-close-unanswered.test.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path

if os.name == "nt":
    print("ok - the Hatch auto-close cases are covered by the Linux coverage job")
    raise SystemExit(0)

TARGET = (Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tests"
          / "test_hatch_adapter.py")
_spec = importlib.util.spec_from_file_location("hatch_adapter_suite", TARGET)
_suite = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _suite
_spec.loader.exec_module(_suite)


if __name__ == "__main__":
    tests = unittest.defaultTestLoader.loadTestsFromTestCase(_suite.CloseUnanswered)
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    raise SystemExit(0 if result.wasSuccessful() else 1)
