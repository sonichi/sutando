"""One long suite as several test files, so that none of them comes near the time limit for one file.

Part `i` of `n` is every n-th test, in the loader's own order. What the suite holds decides the parts, so a new
test is in exactly one of them without anybody listing it. Every part has a test file of its own:

    run_part("packages/x/tests/test_y.py", 2, 2)     # that suite's second half, as its own __main__
"""
from __future__ import annotations

import runpy
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _each(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _each(test)
        else:
            yield test


def part_of(i: int, n: int):
    """A module's `load_tests` that keeps part `i` of `n`, counted from 1."""
    if not 1 <= i <= n:
        raise ValueError(f"no part {i} of {n}")
    return lambda _loader, tests, _pattern: unittest.TestSuite(list(_each(tests))[i - 1::n])


def run_part(target: str, i: int, n: int) -> None:
    runpy.run_path(str(REPO / target), init_globals={"load_tests": part_of(i, n)}, run_name="__main__")
