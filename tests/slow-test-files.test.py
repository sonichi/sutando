#!/usr/bin/env python3
"""scripts/slow_test_files.py, and the step of ci.yml that tells it which test files a pull request touches.

Run: python3 tests/slow-test-files.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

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

    def again(self, plan: dict, workers=6, seconds=300, lane=None):
        Path("lane.sh").write_text(lane or LANE)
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

    def test_only_a_file_that_provably_runs_a_changed_one_counts_as_changed(self):
        owner = "packages/p/tests/test_owner.py"
        head = "import os, runpy, sys, unittest\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
        target = head + 'TARGET = ROOT / "packages" / "p" / "tests" / "test_owner.py"\n'
        run = 'runpy.run_path(str(TARGET), run_name="__main__")\n'
        spec = target + 'import importlib.util\nspec = importlib.util.spec_from_file_location("x", TARGET)\n'
        load = spec + "suite = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(suite)\n"
        for what, text, brought in (
                ("run as the main program", target + run, True),
                ("the same in a try", target + "try:\n    " + run + "except SystemExit as exc:\n    raise\n", True),
                ("only a spec", spec, False),
                ("loaded, not run", load, False),
                ("loaded and run: a file alone doesn't show it", load + "unittest.main(module=suite)\n", False),
                ("only imported", head + 'sys.path.insert(0, str(ROOT / "packages/p/tests"))\nfrom test_owner import Case\n', False),
                ("named in a comment", "# as in packages/p/tests/test_owner.py\nprint(1)\n", False),
                ("named in a string", '"""Like test_owner.py."""\nNAME = "packages/p/tests/test_owner.py"\nprint(NAME)\n', False),
                ("not as the main program", target + 'runpy.run_path(str(TARGET), run_name="helpers")\n', False),
                ("no name for the run", target + "runpy.run_path(str(TARGET))\n", False),
                ("in a function nobody may call", target + "def go():\n    " + run, False),
                ("another file of that name", target.replace('"p"', '"q"') + run, False),
                ("a path with an unknown piece", target.replace('"p"', "os.sep") + run, False),
                ("a path that is set twice", target + 'TARGET = ROOT / "other.py"\n' + run, False),
                ("a path from above the repository", target.replace("parents[1]", "parents[2]") + run, False),
                ("another run_path", target + "class runpy2: run_path = print\n" + run.replace("runpy.", "runpy2."), False),
                ("no Python", "this is no Python (test_owner.py)\n", False)):
            with self.subTest(what):
                Path("tests/wrap.test.py").write_text(text)
                self.leg({"tests/wrap.test.py": 200}, owner)
                code, said, ran = self.again({"tests/wrap.test.py": (91, 124)})
                self.assertEqual((code, ran), (1, ["tests/wrap.test.py"]) if brought else (0, []))
                self.assertEqual("adds or changes it" in self.call(".", "costs.txt")[1][0], brought)

    def test_the_part_of_a_changed_suite_counts_as_changed(self):
        part = "from _helpers import suite_parts\nif __name__ == '__main__':\n    suite_parts.main(__file__)\n"
        Path("tests/skills").mkdir()
        for name, text, brought in (("tests/big-part2.test.py", part, True), ("tests/big-part10.test.py", part, True),
                                    ("tests/big-part3.test.py", "print('a suite of its own')\n", False),
                                    ("tests/big-partial.test.py", part, False), ("tests/skills/big-part2.test.py", part, False)):
            with self.subTest(name):
                Path(name).write_text(text)
                self.assertEqual(stf.is_changed(name, ["tests/big.test.py"]), brought)

    def test_a_round_begins_only_with_time_for_it(self):
        self.leg({f"tests/{n}.test.py": 200 for n in range(5)}, " ".join(f"tests/{n}.test.py" for n in range(5)))
        for seconds, count in ((300, 5), (900 - 2 * stf.ROUND_S, 4), (900 - stf.ROUND_S, 2), (900 - stf.ROUND_S + 1, 0), (1100, 0)):
            with self.subTest(seconds):
                code, said, ran = self.again({f"tests/{n}.test.py": (50, 0) for n in range(5)}, workers=2, seconds=seconds)
                self.assertEqual((code, len(ran), sum("not enough time" in line for line in said)), (0, count, 5 - count))
        minutes = int(re.search(r"timeout-minutes: (\d+)", CI[CI.index("\n  python-standalone-tests:\n"):]).group(1))
        self.assertLessEqual(stf.STEP_S + 300, minutes * 60, "setup and upload need the rest")
        self.assertGreater(stf.ROUND_S, stf.WARN_S + 1 + 5 + stf.CLEAN_S, "a stopped file, the 5 s until it is killed, the clean-up")

    def test_the_round_gets_what_is_left_of_the_step_and_no_more_than_it_needs(self):
        self.leg({f"tests/{n}.test.py": 200 for n in range(3)}, " ".join(f"tests/{n}.test.py" for n in range(3)))
        for elapsed, want in ((0, 2 * stf.ROUND_S), (900 - 2 * stf.ROUND_S - 1, 2 * stf.ROUND_S), (900 - stf.ROUND_S, stf.ROUND_S)):
            with self.subTest(elapsed), mock.patch.object(stf, "run_again", return_value={}) as ran:
                self.again({}, workers=2, seconds=elapsed)
                self.assertEqual(ran.call_args.args[2], want)

    def test_a_round_that_hangs_or_does_not_get_done_cleaning_up_is_over_in_time_and_only_warns(self):
        done = LANE.replace("exit 1", "")       # the file was slow again: without the clean-up that would fail the leg
        hang = "trap '' TERM\nset -m\n(trap '' TERM; echo $BASHPID > child; exec sleep 300) &\necho $$ > lane\n"
        for name, lane in (("hangs in its set-up", hang + "sleep 300"), ("a file hangs", hang + "wait"),
                           ("hangs in its clean-up", hang + done + "sleep 300"),
                           ("takes long to clean up", done + "trap 'sleep 300' EXIT TERM\necho $$ > lane; cp lane child\nexit 1")):
            with self.subTest(name), mock.patch.object(stf, "ROUND_S", 5), mock.patch.object(stf, "CLEAN_S", 3):
                self.leg({"tests/a.test.py": 200}, "tests/a.test.py")
                before = self.leave_the_legs_data()
                began = time.monotonic()
                code, said, _ran = self.again({"tests/a.test.py": (91, 124)}, lane=lane)
                self.assertLess(time.monotonic() - began, 60, "not the 300 s it would take")
                self.assertEqual((code, len(said)), (0, 1))
                self.assertTrue(said[0].startswith("::warning file=tests/a.test.py,") and "not enough time" in said[0], said)
                self.assertEqual(self.data(), before)
                for one in ("lane", "child"):
                    self.assertFalse(self.alive(int(Path(one).read_text())), f"{one} is left over")

    def test_a_second_round_that_breaks_is_a_warning(self):
        self.leg({"tests/a.test.py": 200}, "tests/a.test.py")
        before = self.leave_the_legs_data()
        for broken in (mock.patch.object(stf.subprocess, "Popen", side_effect=OSError("no process")),
                       mock.patch.object(stf, "within", side_effect=RuntimeError("no"))):
            with broken:
                code, said, _ran = self.again({})
            self.assertEqual((code, len(said), said[0].startswith("::warning ")), (0, 1, True))
            self.assertEqual(self.data(), before)

    def leave_the_legs_data(self) -> dict:
        Path(".coverage.shard3").write_text("the leg's coverage")
        Path("suites-run.shard3.txt").write_text("tests/a.test.py\n")
        return self.data()

    def data(self) -> dict:
        return {str(p): p.read_text() for p in (*Path().glob(".coverage*"), *Path().glob("suites-run*"), *Path().glob("*.time"))}

    @staticmethod
    def alive(pid: int) -> bool:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith("Z")

    def test_it_is_run_as_the_first_time_but_stopped_at_the_bound_and_its_coverage_data_goes(self):
        self.leg({"tests/a.test.py": 200, "tests/b.test.py": 200}, "tests/a.test.py tests/b.test.py")
        before = self.leave_the_legs_data()
        self.assertEqual(self.again({"tests/a.test.py": (50, 0), "tests/b.test.py": (91, 124)})[0], 1)
        self.assertEqual(self.data(), before, "whatever comes of the second round")
        workers, *command = Path("asked").read_text().splitlines()
        self.assertEqual(workers, "2")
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
    def test_the_wrappers_and_parts_there_are_count_with_what_they_run_and_other_suites_do_not(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(REPO)
        for path, target in (("tests/ag2-sparrow-owner-request.test.py", "packages/ag2-sparrow/tests/test_owner_request.py"),
                             ("tests/unsent-message-part2.test.py", "tests/unsent-message.test.py"),
                             ("tests/ag2-sparrow-claude-code-connect-part2.test.py", "packages/ag2-sparrow/tests/test_claude_code_connect.py")):
            with self.subTest(path):
                self.assertTrue(stf.is_changed(path, [target]) and Path(target).is_file())
        for path, borrows in (("tests/claude-task-notifier-submit.test.py", "tests/claude-task-notifier.test.py"),
                              ("tests/hermetic-env-sentinels-hatch-adapter.test.py", "tests/hermetic-env-sentinels.test.py"),
                              ("tests/slow-test-files.test.py", "packages/ag2-sparrow/tests/test_owner_request.py")):
            with self.subTest(path):
                self.assertFalse(stf.is_changed(path, [borrows]))

    def test_each_listed_file_still_runs_what_the_list_says(self):
        self.assertEqual(sorted(stf.LISTED), list(stf.LISTED), "in order")
        for path, target in stf.LISTED.items():
            with self.subTest(path):
                self.assertTrue((REPO / path).is_file() and (REPO / target).is_file(), "gone: take it off the list")
                text = (REPO / path).read_text(encoding="utf-8")
                self.assertNotIn("runpy.run_path", text, "proven by its text: take it off the list")
                self.assertRegex(text, rf"{re.escape(Path(target).stem.removesuffix('.test'))}\b")
                self.assertNotRegex(text, r"(?m)^ *def test", "it has tests of its own")
                self.assertRegex(text, r"unittest\.main\(\)|suite_parts\.main\(__file__\)|TextTestRunner\(|getattr\(mod, name\)\(\)", "it runs none")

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
                               env=isolated_child_env(BASE_REF="main", EVENT=event, GITHUB_OUTPUT=str(out)))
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


class Leg(unittest.TestCase):
    """The step's own body, with the lane and python3 stood in for, as tests/python-ci-legs-partition.test.py runs it."""

    def step(self, lane_rc: int, again_rc: int):
        spec = importlib.util.spec_from_file_location("legs", REPO / "tests" / "python-ci-legs-partition.test.py")
        legs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(legs)
        td = Path(tempfile.mkdtemp())
        fx = legs.build_fixture(td, ["tests/a.test.py"])
        (fx / legs.LIST).write_text("")
        lane = fx / "scripts" / "parallel-suite-lane.sh"
        lane.write_text(lane.read_text().replace("echo 0 > \"$3/$i.rc\"", f"echo {lane_rc} > \"$3/$i.rc\""))
        (td / "bin" / "python3").write_text(
            "#!/usr/bin/env bash\necho \"$*\" >> \"$LEG_OUT/calls\"\n"
            "[ \"$1 $2 $3\" = '-m coverage combine' ] && echo \"the leg's\" > .coverage\n"
            f"[ \"$2\" = --again ] && exit {again_rc}\nexit 0\n")
        done = subprocess.run(["bash", "-e", "-c", legs.step_body()], cwd=fx, capture_output=True, text=True,
                              env=isolated_child_env(SHARD="1", LEG_OUT=str(td), PATH=f"{td / 'bin'}:{os.environ['PATH']}"))
        data = {p.name: p.read_text().strip() for p in (*fx.glob(".coverage*"), *fx.glob("suites-run*"))}
        return done, (td / "calls").read_text(), data

    def test_a_leg_whose_first_run_failed_fails_and_has_no_second_round(self):
        done, calls, data = self.step(lane_rc=1, again_rc=0)
        self.assertEqual((done.returncode, "--again" in calls, data), (1, False, {}))
        self.assertIn("::error::FAILED: tests/a.test.py", done.stdout)
        self.assertIn("slow_test_files.py /", calls, "it still names the slow files")

    def test_the_legs_data_is_complete_before_the_second_round_and_only_its_verdict_can_fail_the_leg(self):
        for again_rc in (0, 1):
            with self.subTest(again_rc):
                done, calls, data = self.step(lane_rc=0, again_rc=again_rc)
                self.assertEqual(done.returncode, again_rc, done.stderr)
                self.assertEqual(data, {".coverage.shard1": "the leg's", "suites-run.shard1.txt": "tests/a.test.py"})
                self.assertIn("--again", calls.splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
