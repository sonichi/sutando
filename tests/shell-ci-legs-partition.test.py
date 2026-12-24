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
    workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text()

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

    def problems(self, workflow: str) -> "dict[str, list[str]]":
        """Suites the workflow's legs run more than once, or in no leg; every leg's list is counted."""
        ran = [(call, self.run_leg(call)) for call in legs(workflow)]
        self.assertEqual({call[0] for call, _ in ran}, {"lanes", "tail"}, [call for call, _ in ran])
        self.assertEqual([call for call, files in ran if not files], [], "a leg with nothing to run")
        count = Counter(f for _, files in ran for f in files)
        self.assertLessEqual(set(count), set(self.suites))
        return {"twice": sorted(f for f, n in count.items() if n > 1), "never": sorted(set(self.suites) - set(count))}

    def test_the_legs_together_run_each_suite_once(self):
        self.assertEqual(self.problems(self.workflow), {"twice": [], "never": []})

    def with_lane_matrix(self, change) -> str:
        """ci.yml with the lanes job's `shard:` list passed through `change`."""
        head, job = self.workflow.split("\n  shell-standalone-tests:\n", 1)
        shards = re.search(r"shard: \[([0-9, ]+)\]", job)
        new = ", ".join(change(shards.group(1).split(", ")))
        return head + "\n  shell-standalone-tests:\n" + job.replace(shards.group(0), f"shard: [{new}]", 1)

    def test_a_leg_listed_twice_is_seen(self):
        got = self.problems(self.with_lane_matrix(lambda s: [*s, s[0]]))
        first = self.run_leg(next(call for call in legs(self.workflow) if call[0] == "lanes"))
        self.assertEqual(got, {"twice": sorted(first), "never": []})

    def test_a_missing_leg_is_seen(self):
        got = self.problems(self.with_lane_matrix(lambda s: s[1:]))
        first = self.run_leg(next(call for call in legs(self.workflow) if call[0] == "lanes"))
        self.assertEqual(got, {"twice": [], "never": sorted(first)})


if __name__ == "__main__":
    unittest.main()
