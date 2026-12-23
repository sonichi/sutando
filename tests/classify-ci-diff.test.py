#!/usr/bin/env python3
"""Which CI jobs a diff skips, and that the required check accepts exactly those skips.

Runs scripts/classify-ci-diff.sh on real commits in a fixture repo, and the body of ci.yml's
"Require every test job to have succeeded" step for every job, result and classifier answer.

Run: python3 tests/classify-ci-diff.test.py
"""
import itertools
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CI = (REPO / ".github" / "workflows" / "ci.yml").read_text()
ALL = dict(code="true", shell="true", product="true")
PY = dict(code="true", shell="false", product="false")
SH = dict(code="true", shell="true", product="false")
NONE = dict(code="false", shell="false", product="false")
# Which classifier answer lets each job skip. A job absent here may never skip.
SKIPS_ON = {"python-standalone-tests": "code", "shell-standalone-tests": "shell", "shell-tail-tests": "shell",
            "node-tests": "product", "mod-harness-tests": "product", "real-tmux-tests": "product"}
# The shell suite that reads the Python suites; ci.yml also runs it in a job that never skips.
READS_SUITES = "startup-runtime-repo-root-wiring.test.sh"
# Walks only a temp tree it builds itself.
OWN_FIXTURE = {"coverage-gate-record-key-injective.test.sh"}


def job(name: str) -> str:
    return re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", CI, re.S | re.M).group(1)


class Classifier(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.git("init", "-q", "-b", "main")
        for rel, text in {"scripts/tool.sh": "bash tests/named-by-script.test.sh\n",
                          "src/a.py": "x = 1\n",
                          "docs/plain.md": "a\n", "docs/pinned.md": "a\n",
                          "tests/plain.test.py": "a\n", "tests/deep/plain.test.py": "a\n",
                          "tests/pins.test.py": "docs/pinned.md\nplain.test.py\nplain.test.sh\n",
                          "tests/plain.test.sh": "a\n", "tests/named-by-script.test.sh": "a\n",
                          "tests/reader.test.sh": "cat tests/read-by-shell.test.py\n",
                          "tests/read-by-shell.test.py": "a\n",
                          "tests/reader.test.ts": "read-by-node.test.sh\n", "tests/read-by-node.test.sh": "a\n",
                          "tests/python-suite-costs.txt": "1 tests/plain.test.py\n",
                          "tests/_helpers/h.py": "a\n", "package.json": "{}\n",
                          "packages/p.py": "a\n", "skills/s.md": "a\n", ".github/w.yml": "a\n"}.items():
            self.write(rel, text)
        shutil.copy(REPO / "scripts" / "classify-ci-diff.sh", self.tmp / "scripts")
        self.commit()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.tmp,
                       check=True, capture_output=True)

    def write(self, rel, text):
        (self.tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / rel).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")

    def answer(self, *base):
        r = subprocess.run(["bash", str(self.tmp / "scripts/classify-ci-diff.sh"), *base],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return dict(line.split("=") for line in r.stdout.split())

    def test_edits(self):
        for want, *paths in ((PY, "tests/plain.test.py"), (PY, "tests/deep/plain.test.py"),
                             (PY, "tests/brand-new.test.py"), (PY, "tests/plain.test.py", "docs/plain.md"),
                             (SH, "tests/plain.test.sh"), (SH, "tests/plain.test.sh", "tests/plain.test.py"),
                             (NONE, "docs/plain.md"),
                             (ALL, "docs/pinned.md"), (ALL, "src/a.py"), (ALL, "src/a.py", "tests/plain.test.py"),
                             (ALL, "tests/plain.test.py", "src/a.py"), (ALL, "tests/_helpers/h.py"),
                             (ALL, "tests/python-suite-costs.txt"), (ALL, "tests/reader.test.ts"),
                             (ALL, "tests/named-by-script.test.sh"), (ALL, "tests/read-by-shell.test.py"),
                             (ALL, "tests/read-by-node.test.sh"), (ALL, "scripts/classify-ci-diff.sh"),
                             (ALL, ".github/w.yml")):
            with self.subTest(paths=paths):
                for p in paths:
                    old = (self.tmp / p).read_text() if (self.tmp / p).exists() else ""
                    self.write(p, old + "# edited\n")
                self.commit()
                self.assertEqual(self.answer("HEAD^"), want)

    def test_a_deleted_or_renamed_suite_runs_everything(self):
        self.git("rm", "-q", "tests/plain.test.py")
        self.commit()
        self.assertEqual(self.answer("HEAD^"), ALL)
        self.git("mv", "tests/plain.test.sh", "tests/other.test.sh")
        self.commit()
        self.assertEqual(self.answer("HEAD^"), ALL)

    def test_no_base_or_an_empty_diff_runs_everything(self):
        self.assertEqual(self.answer(), ALL)
        self.assertEqual(self.answer(""), ALL)
        self.commit()
        self.assertEqual(self.answer("HEAD^"), ALL)

    def test_an_unknown_base_is_an_error_not_an_answer(self):
        r = subprocess.run(["bash", str(self.tmp / "scripts/classify-ci-diff.sh"), "no-such-ref"],
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


class RequiredCheck(unittest.TestCase):
    """The body of the required check, with GitHub's expressions filled in for one outcome at a time."""

    def setUp(self):
        self.job = job("required-tests")
        self.jobs = re.findall(r'^ +check "([\w-]+)"', self.job, re.M)
        self.body = textwrap.dedent(self.job.split("        run: |\n", 1)[1])

    def passes(self, results, outputs) -> bool:
        ok = results["changes"] == "success"
        flags = {name: str(ok and outputs.get(out) == "false").lower() for name, out in re.findall(
            r"^ +(\w+): \$\{\{ needs\.changes\.result == 'success' && needs\.changes\.outputs\.(\w+) == 'false' \}\}$",
            self.job, re.M)}
        self.assertEqual(len(flags), 4)
        body = re.sub(r"\$\{\{ needs\.([\w-]+)\.result \}\}", lambda m: results[m.group(1)], self.body)
        self.assertNotIn("${{", body)
        return subprocess.run(["bash", "-c", body], env=dict(os.environ, **flags), capture_output=True).returncode == 0

    def test_a_skip_passes_only_on_that_jobs_own_answer(self):
        for name, answer in itertools.product(self.jobs, (ALL, SH, PY, NONE)):
            with self.subTest(job=name, answer=answer):
                results = dict.fromkeys(self.jobs, "success") | {name: "skipped"}
                want = answer.get(SKIPS_ON.get(name)) == "false" or (name == "sparrow-publish-gate" and answer is NONE)
                self.assertEqual(self.passes(results, answer | {"sparrow": "true"}), want)
                # A classifier that failed excuses nothing.
                self.assertFalse(self.passes(results | {"changes": "failure"}, answer | {"sparrow": "false"}))

    def test_a_failed_or_cancelled_job_is_never_excused(self):
        for name, result in itertools.product(self.jobs, ("failure", "cancelled")):
            with self.subTest(job=name, result=result):
                results = dict.fromkeys(self.jobs, "success") | {name: result}
                self.assertFalse(self.passes(results, NONE | {"sparrow": "false"}))

    def test_each_job_skips_on_the_answer_the_required_check_reads(self):
        for name in self.jobs:
            conds = re.findall(r"^    if: (.*)$", job(name), re.M)
            if name in SKIPS_ON:
                self.assertEqual(conds, [f"needs.changes.outputs.{SKIPS_ON[name]} == 'true'"], name)
            elif name != "sparrow-publish-gate":
                self.assertEqual(conds, [], name)


class NoSkippedSuiteReadsOthers(unittest.TestCase):
    """The rules hold only while the shell and node suites do not walk the suites a skip leaves unread."""

    def test_only_the_named_shell_suite_walks_them(self):
        walk = re.compile(r"\*\.test\.(py|sh)\b|\btests/\*|\bfind +\"?(\$\w+/)?tests\b")
        walkers = set()
        for p in [*REPO.glob("tests/**/*.test.sh"), *REPO.glob("tests/**/*.test.ts"), *REPO.glob("tests/**/*.test.mjs")]:
            if "node_modules" in p.parts:
                continue
            lines = (ln for ln in p.read_text(errors="replace").splitlines() if not re.match(r"\s*(#|//|\*)", ln))
            if any(walk.search(ln) for ln in lines):
                walkers.add(p.name)
        self.assertEqual(walkers - OWN_FIXTURE, {READS_SUITES})

    def test_that_suite_also_runs_in_a_job_that_never_skips(self):
        always = job("typecheck-and-test")
        self.assertIn(f"bash tests/{READS_SUITES}", always)
        self.assertNotRegex(always, r"(?m)^    (if|needs):")


if __name__ == "__main__":
    unittest.main()
