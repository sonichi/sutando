"""Run one long unittest suite as several files, so CI can place the parts on different legs.

`<suite>.test.py` ends with `suite_parts.main(__file__)`; each sibling `<suite>-part<N>.test.py`
(N from 2) is the two-line file that calls the same. The part count is the number of files on
disk, and every test goes to exactly one part, so adding or removing a part file can't drop a test.
Outside CI the base file runs the whole suite and a part file runs nothing and says so, so a local
run of every discovered file also runs each test once. A test named on the command line always runs.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import unittest
from pathlib import Path


def parts_of(base: Path) -> "list[Path]":
    """The base suite, then its part files in number order; a gap in the numbers is an error."""
    found = {}
    for path in base.parent.glob(base.name[:-len(".test.py")] + "-part*.test.py"):
        match = re.fullmatch(r".*-part([1-9][0-9]*)\.test\.py", path.name)
        if not match:
            raise SystemExit(f"{path.name}: a part file is named -part<N>.test.py")
        found[int(match.group(1))] = path
    if sorted(found) != list(range(2, len(found) + 2)):
        raise SystemExit(f"{base.name}: part files must be numbered 2..{len(found) + 1}, found {sorted(found)}")
    return [base] + [found[n] for n in sorted(found)]


def _flat(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _flat(test)
        else:
            yield test


class PartLoader(unittest.TestLoader):
    """Loads the module's tests whose place in name order falls on this part."""

    def __init__(self, index: int, count: int):
        super().__init__()
        self.index, self.count = index, count

    def loadTestsFromModule(self, module, *args, **kwargs):
        whole = super().loadTestsFromModule(module, *args, **kwargs)
        tests = sorted(_flat(whole), key=lambda t: t.id().split(".")[-2:])
        # A module's own load_tests may run its tests side by side: each part does too.
        return type(whole)(tests[self.index::self.count])


def main(file: str) -> None:
    path = Path(file).resolve()
    base = path.with_name(re.sub(r"-part[0-9]+(?=\.test\.py$)", "", path.name))
    files = parts_of(base)
    in_ci = bool(os.environ.get("CI"))
    if path == base:
        module = "__main__"
        loader = PartLoader(0, len(files)) if in_ci else unittest.defaultTestLoader
    else:
        if not in_ci and all(arg.startswith("-") for arg in sys.argv[1:]):
            print(f"{path.name}: nothing to run outside CI; {base.name} runs the whole suite")
            return
        # "suite_": a suite is often named after the module it tests, which it must not stand in for.
        spec = importlib.util.spec_from_file_location("suite_" + re.sub(r"\W", "_", base.name[:-len(".test.py")]), base)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        loader = PartLoader(files.index(path), len(files))
    unittest.main(module=module, testLoader=loader)
