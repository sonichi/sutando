#!/usr/bin/env python3
"""Run the package-canonical Hatch hook-fetch suite (packages/ag2-sparrow/tests/test_hatch_hook_fetch.py)
under repository coverage, which reads only tests/*.test.py.
Run: python3 tests/ag2-sparrow-hatch-hook-fetch.test.py
"""

from __future__ import annotations

import os
import runpy
from pathlib import Path

if os.name == "nt":
    print("ok - the package hook-fetch suite is covered by the Linux coverage job")
    raise SystemExit(0)

TARGET = (Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow" / "tests"
          / "test_hatch_hook_fetch.py")

try:
    runpy.run_path(str(TARGET), run_name="__main__")
except SystemExit as exc:
    raise SystemExit(exc.code)
raise SystemExit(0)
