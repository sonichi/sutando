#!/usr/bin/env python3
"""scripts/slow_test_files.py, and the step of ci.yml that tells it which test files a pull request touches.

Run: python3 tests/slow-test-files.test.py
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import _helpers  # noqa: F401 - a temp folder of its own

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import slow_test_files as stf  # noqa: E402

CI = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


TABLE = "100 tests/old.test.py\n# 3 tests/x.test.py\n20 tests/quick.test.py\n"
# Stands in for the lane: what it was asked to run, and for each file the seconds and the exit it finds in `plan`.
LANE = """printf '%s\\n' "$1" "${@:4}" > asked; cp "$2" ran; n=0
while read -r f; do n=$((n+1)); touch ".coverage.again.$n"
  line="$(grep -F "$f " plan)" || continue
  set -- "$1" "$2" "$3" $line; [ "$5" = - ] || echo "$5" > "$3/$n.time"; echo "$6" > "$3/$n.rc"
done < "$2"; exit 1"""


class Slow(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        Path("tests").mkdir()
        Path("costs.txt").write_text(TABLE)
        Path("lane.sh").write_text(LANE)

    def leg(self, times: dict, changed=""):
        """The leg's records for {path: seconds, None for one that left no time}."""
        Path("files").write_text("".join(f"{p}\n" for p in times))
        for n, (path, took) in enumerate(times.items(), 1):
            if not Path(path).exists():
                Path(path).write_text("x\n")
            if took is not None:
                Path(f"{n}.time").write_text(f"{took}\n")
        env = mock.patch.dict(os.environ, {"CHANGED_TESTS": changed})
        env.start()
        self.addCleanup(env.stop)

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(stf, "LANE", ["bash", "lane.sh"]):
            code = stf.main(list(args))
        return code, out.getvalue().splitlines()

    def again(self, plan: dict, workers=6, seconds=300):
        Path("ran").unlink(missing_ok=True)
        Path("plan").write_text("".join(f"{p} {took} {rc}\n" for p, (took, rc) in plan.items()))
        code, said = self.call("--again", ".", "costs.txt", str(workers), str(seconds))
        return code, said, Path("ran").read_text().split() if Path("ran").exists() else []

    # ---- the warning

    def test_a_quick_leg_says_nothing(self):
        self.leg({"tests/a.test.py": 90, "tests/b.test.py": None}, "tests/a.test.py")
        self.assertEqual(self.call(".", "costs.txt"), (0, []))
        self.assertEqual(self.again({}), (0, [], []))

    def test_each_slow_file_is_a_warning_with_its_time_its_cost_and_what_to_do(self):
        self.leg({"tests/old.test.py": 241, "tests/a.test.py": 91, "tests/mine.test.py": 91}, "tests/mine.test.py src/x.py")
        code, said = self.call(".", "costs.txt")
        self.assertEqual((code, len(said)), (0, 3))
        self.assertTrue(said[0].startswith("::warning file=tests/old.test.py,title=Slow test file::tests/old.test.py took 241 s;"), said)
        self.assertIn("python-suite-costs.txt: 100 s.", said[0])
        self.assertIn("python-suite-costs.txt: not in the table.", said[1])
        for line, mine in zip(said, (False, False, True)):
            self.assertIn("make it faster or split it", line)
            self.assertEqual("This pull request adds or changes it" in line, mine)

    # ---- the second run

    def test_a_changed_file_that_is_slow_twice_fails(self):
        self.leg({"tests/quick.test.py": 95, "tests/a.test.py": 91, "tests/b.test.py": 40}, "tests/a.test.py tests/b.test.py tests/quick.test.py")
        code, said, ran = self.again({"tests/a.test.py": (91, 124), "tests/quick.test.py": (60, 0)})
        self.assertEqual((code, ran), (1, ["tests/quick.test.py", "tests/a.test.py"]))
        self.assertIn("tests/quick.test.py: 95 s at first; the second run took 60 s.", said[0])
        self.assertTrue(said[1].startswith("::error file=tests/a.test.py,"), said)
        self.assertIn("make it faster or split it before the merge", said[1])
        self.assertIn("put its time into tests/python-suite-costs.txt", said[1])

    def test_once_is_not_enough(self):
        for second in ((90, 0), (30, 1), ("-", 1)):
            with self.subTest(second):
                self.leg({"tests/a.test.py": 200}, "tests/a.test.py")
                code, said, ran = self.again({"tests/a.test.py": second})
                self.assertEqual((code, len(said), ran), (0, 1, ["tests/a.test.py"]))
                self.assertNotIn("::error", said[0])

    def test_a_slow_file_ends_on_its_own_just_over_the_bound(self):
        self.leg({"tests/a.test.py": 91}, "tests/a.test.py")
        self.assertEqual(self.again({"tests/a.test.py": (91, 0)})[0], 1)

    def test_a_file_nobody_touched_or_the_table_has_as_slow_is_not_run_again(self):
        self.leg({"tests/old.test.py": 200, "tests/a.test.py": 200}, "tests/old.test.py")
        self.assertEqual(self.again({}), (0, [], []))
        self.leg({"tests/a.test.py": 200})
        self.assertEqual(self.again({}), (0, [], []), "a push")

    def test_a_file_that_only_runs_a_changed_one_counts_as_changed(self):
        Path("tests/wrap.test.py").write_text('run(PACKAGE / "tests" / "test_owner.py")\n')
        Path("tests/long.test.py").write_text("# like test_owner.py\n" + "x\n" * stf.WRAPPER_LINES)
        self.leg({"tests/wrap.test.py": 200, "tests/long.test.py": 200}, "packages/p/tests/test_owner.py")
        self.assertEqual(self.again({"tests/wrap.test.py": (91, 124)})[::2], (1, ["tests/wrap.test.py"]))

    def test_the_second_runs_end_before_the_job_does(self):
        self.leg({f"tests/{n}.test.py": 200 for n in range(5)}, " ".join(f"tests/{n}.test.py" for n in range(5)))
        for seconds, count in ((300, 5), (900 - 2 * stf.ROUND_S, 4), (900 - stf.ROUND_S, 2), (900 - stf.ROUND_S + 1, 0), (1100, 0)):
            with self.subTest(seconds):
                code, said, ran = self.again({f"tests/{n}.test.py": (50, 0) for n in range(5)}, workers=2, seconds=seconds)
                self.assertEqual((code, len(ran), sum("no time left" in line for line in said)), (0, count, 5 - count))
        minutes = int(re.search(r"timeout-minutes: (\d+)", CI[CI.index("\n  python-standalone-tests:\n"):]).group(1))
        self.assertLessEqual(stf.STEP_S + 300, minutes * 60, "setup and upload need the rest")
        self.assertGreater(stf.ROUND_S, stf.WARN_S + 1 + 5, "a stopped file and the 5 s until it is killed")

    def test_it_is_run_as_the_first_time_but_stopped_at_the_bound_and_its_coverage_data_goes(self):
        self.leg({"tests/a.test.py": 200, "tests/b.test.py": 200}, "tests/a.test.py tests/b.test.py")
        Path(".coverage.shard3").write_text("the leg's")
        self.again({"tests/a.test.py": (50, 0)})
        workers, *command = Path("asked").read_text().splitlines()
        self.assertEqual((workers, sorted(p.name for p in Path().glob(".coverage*"))), ("2", [".coverage.shard3"]))
        self.assertEqual(command, stf.COMMAND)
        lane = re.search(r'parallel-suite-lane.sh "\$WORKERS" .*\\\n +(.*) \\\n +.* (python3 -m coverage run .*)\n', CI)
        self.assertEqual((" ".join(command[:3]), " ".join(command[-5:])), lane.groups(), "as ci.yml runs it")
        self.assertIn(str(stf.WARN_S + 1), command)

    def test_a_file_that_cannot_be_read_is_not_changed(self):
        self.assertFalse(stf.is_changed("tests/gone.test.py", ["tests/a.test.py"]))

    def test_usage(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual((stf.main([]), stf.main(["--again", "."])), (2, 2))


class Workflow(unittest.TestCase):
    def test_the_parts_of_a_split_suite_name_it(self):
        parts = list((REPO / "tests").glob("*-part[0-9]*.test.py"))
        self.assertTrue(parts)
        for part in parts:
            base = re.sub(r"-part\d+\.test\.py$", ".test.py", part.name)
            with self.subTest(part.name):
                self.assertTrue(stf.is_changed(str(part), [f"tests/{base}"]))

    def test_the_step_lists_the_test_files_a_pull_request_adds_or_changes(self):
        start = CI.index("      - name: Which Python test files does the diff touch?\n")
        body = textwrap.dedent(re.match(r"(?:.*\n)*?        run: \|\n((?:          .*\n|\n)+)", CI[start:]).group(1))
        d = Path(tempfile.mkdtemp())
        git = lambda *a: subprocess.run(["git", "-C", str(d / "pr"), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(d / "pr")], check=True)
        for name in ("tests/changed.test.py", "tests/gone.test.py", "tests/same.test.py", "packages/p/tests/test_pkg.py", "src/a.py"):
            (d / "pr" / name).parent.mkdir(parents=True, exist_ok=True)
            (d / "pr" / name).write_text("1\n")
        git("add", "-A"), git("commit", "-qm", "base")
        subprocess.run(["git", "clone", "-q", "--bare", str(d / "pr"), str(d / "origin")], check=True)
        git("remote", "add", "origin", str(d / "origin")), git("checkout", "-qb", "work")
        for name in ("tests/changed.test.py", "tests/new.test.py", "packages/p/tests/test_pkg.py", "src/a.py", "tests/test.txt"):
            (d / "pr" / name).write_text("2\n")
        (d / "pr" / "tests/gone.test.py").unlink()
        git("add", "-A"), git("commit", "-qm", "work")
        for event, want in (("pull_request", ["packages/p/tests/test_pkg.py", "tests/changed.test.py", "tests/new.test.py"]), ("push", [])):
            with self.subTest(event):
                out = d / f"out-{event}"
                subprocess.run(["bash", "-c", body], cwd=d / "pr", check=True, capture_output=True,
                               env={**os.environ, "BASE_REF": "main", "EVENT": event, "GITHUB_OUTPUT": str(out)})
                key, _, value = out.read_text().strip("\n").partition("=")
                self.assertEqual((key, value.split()), ("tests", want))

    def test_a_leg_warns_always_and_runs_again_only_when_it_is_green_otherwise(self):
        job = CI[CI.index("\n  python-standalone-tests:\n"):CI.index("\n  coverage-gate:\n")]
        self.assertIn("CHANGED_TESTS: ${{ needs.changes.outputs.tests }}", job)
        self.assertIn("tests: ${{ steps.tests.outputs.tests }}", CI)
        order = ['python3 scripts/slow_test_files.py "$RECDIR" tests/python-suite-costs.txt\n', 'exit "$failed"\n',
                 "python3 -m coverage combine", 'suites-run.shard${SHARD:-1}.txt"\n',
                 'python3 scripts/slow_test_files.py --again "$RECDIR" tests/python-suite-costs.txt "$WORKERS" "$SECONDS"\n']
        at = [job.index(step) for step in order]
        self.assertEqual(at, sorted(at))
        self.assertEqual(job[at[-1] + len(order[-1]):].lstrip()[:1], "#", "nothing of the step comes after it")


if __name__ == "__main__":
    unittest.main()
