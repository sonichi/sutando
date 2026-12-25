#!/usr/bin/env python3
"""Run the package-canonical codex-local connect suite under repository coverage, part 2 of 2."""
import os

from _helpers.parts import run_part

if os.name == "nt":
    print("ok - package codex-local connect suite is covered by the Linux coverage job")
    raise SystemExit(0)

run_part("packages/ag2-sparrow/tests/test_codex_local_connect.py", 2, 2)
