#!/usr/bin/env python3
"""The shell jobs' legs, as ci.yml starts them, run every tests/**/*.test.sh exactly once.

Runs the real scripts/run-shell-suites.sh for each leg ci.yml names, in a fixture that has every
shell suite's path and the lines its lane is chosen by, with a lane runner that runs nothing and
records each suite as passed. The script prints one line per suite it ran, and those are counted.

Run: python3 tests/shell-ci-legs-partition.test.py
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RUNNER = "scripts/run-shell-suites.sh"
LANE_STUB = """#!/usr/bin/env bash
n=$(wc -l < "$2"); for i in $(seq 1 "$n"); do echo 0 > "$3/$i.rc"; echo 0 > "$3/$i.time"; : > "$3/$i.out"; done
"""
# Without a PID namespace the tail runs each suite itself, through this.
TIMEOUT_STUB = "#!/usr/bin/env bash\nexit 0\n"


def legs(workflow: str) -> "list[list[str]]":
    """The runner's arguments for every matrix leg of every job that calls it."""
    out = []
    for job in re.split(r"\n(?=  [\w-]+:\n)", workflow):
        calls = re.findall(rf"bash {re.escape(RUNNER)} ([^\n]+)", job)
        matrix = re.search(r"^ {8}shard: \[([0-9, ]+)\]$", job, re.M)
        shards = [s.strip() for s in matrix.group(1).split(",")] if matrix else [""]
        for call in calls:
            out += [call.replace("${{ matrix.shard }}", s).replace('"$SHARD"', s).split() for s in shards]
    return out


class ShellLegs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        pattern = re.search(r"grep -[lq]E '([^']*)'", (REPO / RUNNER).read_text()).group(1)
        cls.suites = sorted(str(p.relative_to(REPO)) for p in (REPO / "tests").rglob("*.test.sh")
                            if "node_modules" not in p.parts)
        for rel in cls.suites:
            keep = [ln for ln in (REPO / rel).read_text(errors="replace").splitlines() if re.search(pattern, ln)]
            (cls.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (cls.root / rel).write_text("\n".join(["#!/usr/bin/env bash", "exit 0", *keep]) + "\n")
        (cls.root / "scripts").mkdir()
        (cls.root / "bin").mkdir()
        for rel in (RUNNER, "scripts/shard-by-cost.sh", "tests/shell-suite-costs.txt"):
            shutil.copy(REPO / rel, cls.root / rel)
        # No known failure listed: a listed suite that passes is an error of its own.
        (cls.root / "tests" / "shell-ci-known-failures.txt").write_text("")
        (cls.root / "scripts" / "parallel-suite-lane.sh").write_text(LANE_STUB)
        (cls.root / "bin" / "timeout").write_text(TIMEOUT_STUB)
        (cls.root / "bin" / "timeout").chmod(0o755)

    def run_leg(self, args):
        got = subprocess.run(["bash", RUNNER, *args], cwd=self.root, capture_output=True, text=True,
                             env={**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"})
        self.assertEqual(got.returncode, 0, (args, got.stdout[-800:], got.stderr[-800:]))
        return re.findall(r"^→ (\S+)", got.stdout, re.M)

    def test_the_legs_together_run_each_suite_once(self):
        calls = legs((REPO / ".github" / "workflows" / "ci.yml").read_text())
        self.assertEqual({c[0] for c in calls}, {"lanes", "tail"}, calls)
        ran = {" ".join(c): self.run_leg(c) for c in calls}
        self.assertTrue(all(ran.values()), {k: len(v) for k, v in ran.items()})
        count = Counter(f for files in ran.values() for f in files)
        self.assertEqual({f: n for f, n in count.items() if n != 1}, {}, "run more than once")
        self.assertEqual(sorted(count), self.suites)

    def test_a_missing_leg_is_seen(self):
        workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text()
        calls = legs(workflow)
        ran = Counter(f for c in calls[1:] for f in self.run_leg(c))
        self.assertLess(len(ran), len(self.suites), "control: dropping a leg must lose suites")


if __name__ == "__main__":
    unittest.main()
