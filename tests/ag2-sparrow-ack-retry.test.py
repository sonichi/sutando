#!/usr/bin/env python3
"""Run the package-canonical ack suite (packages/ag2-sparrow/tests/test_ack_retry.py) under
repository coverage, which reads only tests/*.test.py.
Run: python3 tests/ag2-sparrow-ack-retry.test.py
"""

from __future__ import annotations

import os
import runpy
from pathlib import Path

if os.name == "nt":
    print("ok - the package ack suite is covered by the Linux coverage job")
    raise SystemExit(0)

TARGET = (Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tests"
          / "test_ack_retry.py")

try:
    runpy.run_path(str(TARGET), run_name="__main__")
except SystemExit as exc:
    raise SystemExit(exc.code)
raise SystemExit(0)
