#!/usr/bin/env python3
"""`review-pr.sh <N>` reads the repo it was asked for: a bare number is this checkout's own repo.

Measured 2026-09-04: a peer asked for a review of sutando-skills#657 and
sonichi/sutando#657 is a real MERGED PR with an unrelated title, so running the
bare form from this checkout reviews the wrong object and reports it clean. The
number is not the identity; the repo plus the number is.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "src" / "sandbox" / "review-pr.sh"

# A `gh` stand-in that records argv and gives no PR, so the script exits before codex.
FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GH_ARGV_LOG"
[ "$1" = repo ] && echo '{"url": "https://github.com/own/checkout"}'
exit 0
"""


def run(args):
    d = tempfile.mkdtemp()
    bindir = pathlib.Path(d) / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    log = pathlib.Path(d) / "argv.log"
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["GH_ARGV_LOG"] = str(log)
    p = subprocess.run(["bash", str(SCRIPT), *args],
                       capture_output=True, text=True, env=env, cwd=d)
    return p, (log.read_text() if log.exists() else "")


class CrossRepo(unittest.TestCase):
    def test_qualified_ref_passes_the_repo_to_gh(self):
        _, argv = run(["sonichi/sutando-skills#657"])
        self.assertIn("-R github.com/sonichi/sutando-skills 657", argv)

    def test_repo_flag_passes_the_repo_to_gh(self):
        _, argv = run(["657", "--repo", "sonichi/sutando-skills"])
        self.assertIn("-R github.com/sonichi/sutando-skills 657", argv)

    def test_bare_number_is_this_checkouts_repo(self):
        # run() starts the script in an unrelated folder.
        _, argv = run(["1754"])
        self.assertIn("pr view -R github.com/own/checkout 1754", argv)

    def test_a_non_numeric_pr_is_refused_rather_than_passed_through(self):
        p, argv = run(["sonichi/sutando-skills#not-a-number"])
        self.assertEqual(p.returncode, 2)
        self.assertIn("is not a PR number", p.stderr)
        self.assertEqual(argv, "")

if __name__ == "__main__":
    unittest.main(verbosity=1)
