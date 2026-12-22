#!/usr/bin/env python3
"""Combined coverage keeps each file under its own path, whatever order the data arrives in.

`scripts/` holds shims with the same names as tools in skills/review-preflight/scripts/. Combining
relative paths, coverage.py makes up a `*/scripts` -> `scripts` rule from the first file it sees,
which records the tool's lines under the shim. The [paths] section of .coveragerc prevents it.

Run: python3 tests/coverage-path-identity.test.py
"""
import configparser
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL, SHIM = "skills/review-preflight/scripts/ci-triage.py", "scripts/ci-triage.py"


@unittest.skipUnless(importlib.util.find_spec("coverage"), "needs coverage.py")
class PathIdentity(unittest.TestCase):
    def combined(self, first: str, second: str, rcfile: Path) -> dict:
        """{file: executed lines} after combining two data files, `first` read before `second`."""
        import coverage

        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copy(rcfile, root / ".coveragerc")
        for rel in (TOOL, SHIM):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("a = 1\nb = 2\nc = 3\n")
        for tag, rel in (("a", first), ("b", second)):
            data = coverage.CoverageData(str(root / f".coverage.{tag}"))
            data.add_lines({rel: {1} if rel == SHIM else {2, 3}})
            data.write()
        # By full path: a suite run under coverage inherits COVERAGE_RCFILE, which beats a plain ".coveragerc".
        rc = f"--rcfile={root / '.coveragerc'}"
        for args in (["combine", rc, "--quiet", ".coverage.a", ".coverage.b"], ["json", rc, "--quiet", "-o", "out.json"]):
            subprocess.run([sys.executable, "-m", "coverage", *args], cwd=root, check=True, capture_output=True)
        files = json.loads((root / "out.json").read_text())["files"]
        return {name: f["executed_lines"] for name, f in files.items() if f["executed_lines"]}

    def test_same_named_files_keep_their_own_lines_in_both_orders(self):
        self.assertTrue((REPO / TOOL).exists() and (REPO / SHIM).exists(), "the pair this pins has moved")
        for order in ((SHIM, TOOL), (TOOL, SHIM)):
            with self.subTest(order=order):
                self.assertEqual(self.combined(*order, REPO / ".coveragerc"), {TOOL: [2, 3], SHIM: [1]})

    def test_control_without_the_paths_section_the_order_decides(self):
        rc = configparser.ConfigParser()
        rc.read(REPO / ".coveragerc")
        rc.remove_section("paths")
        bare = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bare)
        with open(bare / ".coveragerc", "w") as fh:
            rc.write(fh)
        self.assertEqual(self.combined(SHIM, TOOL, bare / ".coveragerc"), {SHIM: [1, 2, 3]})

    def test_every_source_root_maps_to_itself(self):
        rc = configparser.ConfigParser()
        rc.read(REPO / ".coveragerc")
        roots = {ln.split("/")[0] for ln in rc["run"]["source"].split()}
        self.assertEqual({k: v.split() for k, v in rc["paths"].items()}, {r: [r, f"{r}/"] for r in roots})


if __name__ == "__main__":
    unittest.main()
