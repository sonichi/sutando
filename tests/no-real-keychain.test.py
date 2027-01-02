#!/usr/bin/env python3
"""The guard in tests/_helpers keeps the real macOS Keychain out of a test, and a test file that names a module that runs
`security` brings it in before it imports anything of the project. That second check helps against forgetting it. It is no
proof that every test and every process a test starts is covered: a file that reaches such a module through another one, or
a test that is not Python, is not found.

Run: python3 tests/no-real-keychain.test.py
"""

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from _helpers import fake_security  # noqa: E402
from _helpers.passwd_home import no_keychain  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
TEST = re.compile(r"(?:.*\.test|test_.*)\.py")
RUNS_IT = re.compile(r"[\"'](?:find|add|delete)-generic-password[\"']")


def python_files(*folders):
    listed = subprocess.run(["git", "ls-files", "-z", *folders], cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [REPO / p for p in listed.split("\0") if p.endswith(".py")]


def store_modules():
    """The names of the product modules that run `security`, found by their source, and the program over the vault."""
    return {p.stem for p in python_files("src", "skills", "packages") if not TEST.fullmatch(p.name) and "tests" not in p.parts
            and RUNS_IT.search(p.read_text(encoding="utf-8"))} | {"secret-vault"}


def missing_guard(source, names):
    """Why the test file `source` needs the guard and has it too late or not at all; None when it is fine."""
    tree = ast.parse(source)
    said = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    said |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module for a in n.names}
    prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    for text in (n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in prose):
        # A command line in one string: only its files count, so that a sentence about a module does not.
        said |= {text} if len(text.split()) == 1 else {w.strip("'\"`,;()") for w in text.split() if "/" in w and w.strip("'\"`,;()").endswith(".py")}
    word = re.compile(rf"(?<![\w-])(?:{'|'.join(map(re.escape, sorted(names)))})(?![\w-])|^/usr/bin/security$")
    named = sorted(s for s in said if word.search(s))
    if not named:
        return None
    for node in tree.body:
        modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        for module in (m.split(".")[0] for m in modules):
            if module == "_helpers":
                return None
            if module not in sys.stdlib_module_names:
                return f"names {named[0]} and imports {module} before anything of _helpers"
    return f"names {named[0]} and imports nothing of _helpers"


class Guard(unittest.TestCase):
    """A program of the test's own is the real one here, so that a guard that fails starts nothing else."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="nk"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.real = self.dir / "real" / "security"
        self.real.parent.mkdir()
        self.real.write_text(f"#!/bin/sh\necho \"$@\" >> {self.dir}/started\n")
        self.real.chmod(0o755)
        for patched in (patch.object(no_keychain, "REAL", str(self.real)), patch.dict(os.environ, {"PATH": f"{self.real.parent}:/bin"})):
            patched.start()
            self.addCleanup(patched.stop)

    def started(self):
        log = self.dir / "started"
        return log.read_text() if log.exists() else ""

    def test_the_real_one_and_every_change_are_refused_however_they_are_started(self):
        real, add = str(self.real), ["add-generic-password", "-s", "KEY"]
        for start in (lambda: subprocess.run(["security", *add]), lambda: subprocess.run([real, *add]), lambda: subprocess.Popen(["security", *add], env={"PATH": str(self.real.parent)}),
                      lambda: subprocess.run("security delete-generic-password -s KEY", shell=True), lambda: subprocess.run(["sh", "-c", f"x=$({real} add-generic-password -s KEY)"]),
                      lambda: subprocess.run(["security", "-i"], input=b""), lambda: os.system("security delete-generic-password -s KEY"), lambda: os.posix_spawn(real, ["security", *add], {}),
                      lambda: subprocess.run(["security", "delete-keychain"]), lambda: subprocess.run([real, "find-generic-password", "-s", "KEY"]),
                      lambda: subprocess.run(["security", "find-generic-password", "-s", "KEY"]), lambda: subprocess.run(f"echo; {real} find-generic-password -s KEY", shell=True),
                      lambda: subprocess.run(f"echo; \"{real}\" find-generic-password -s KEY", shell=True), lambda: subprocess.run(f"'{real}' -i", shell=True),
                      lambda: subprocess.run([no_keychain.STAND_IN, *add])):
            with self.assertRaises(no_keychain.RealKeychain):
                start()
        self.assertEqual(self.started(), "")

    def test_code_that_answers_every_error_itself_does_not_swallow_it(self):
        import vault_intercept
        with self.assertRaises(no_keychain.RealKeychain):
            vault_intercept.intercept_vault_commands('vault set KEY "zq made up"')
        self.assertEqual(self.started(), "")

    def test_any_program_a_test_starts_finds_the_stand_in_that_refuses(self):
        """Through a script file, which the hook in Python does not see into."""
        script = self.dir / "script.sh"
        script.write_text("security add-generic-password -s KEY -w zq; echo $?; security -i </dev/null; echo $?; security find-generic-password -s KEY; echo $?\n")
        done = subprocess.run(["/bin/sh", str(script)], env={**os.environ, "PATH": no_keychain.with_stand_in(os.environ["PATH"])}, capture_output=True, text=True)
        self.assertEqual((done.stdout.split(), self.started()), (["1", "1", "44"], ""), done.stderr)
        self.assertEqual(done.stderr.count("would change the real Keychain"), 2)

    def test_the_stand_in_stands_before_the_real_one_and_behind_a_tests_own(self):
        ours, real = os.path.dirname(no_keychain.STAND_IN), str(self.real.parent)
        self.assertEqual(no_keychain.with_stand_in(f"/own:{real}:/bin"), f"/own:{ours}:{real}:/bin")
        self.assertEqual(no_keychain.with_stand_in(f"/own:{ours}:{real}"), f"/own:{ours}:{real}")
        self.assertEqual(no_keychain.with_stand_in("/own:/bin"), f"/own:/bin:{ours}")

    def test_a_stand_in_of_the_tests_own_and_other_programs_run(self):
        with self.assertRaises(FileNotFoundError):  # none at all: nothing can run
            subprocess.run(["security", "add-generic-password"], env={"PATH": "/nowhere"})
        found = subprocess.run([no_keychain.STAND_IN, "find-generic-password", "-s", "KEY"], capture_output=True)
        self.assertEqual((found.returncode, found.stdout), (44, b""))
        fake_security.install(self.dir / "bin", self.dir / "store")
        env = isolated_child_env(PATH=f"{self.dir}/bin:{os.environ['PATH']}")
        add = ["add-generic-password", "-a", "sutando", "-s", "KEY", "-w", "zq", "-U"]
        self.assertEqual(subprocess.run(["security", *add], env=env).returncode, 0)
        self.assertEqual(subprocess.run([f"{self.dir}/bin/security", *add], env=env).returncode, 0)
        self.assertEqual(subprocess.run("security find-generic-password -a sutando -s KEY -w", shell=True, env=env, capture_output=True).stdout, b"zq\n")
        self.assertEqual(subprocess.run("echo security review", shell=True, capture_output=True).stdout, b"security review\n")
        self.assertEqual(self.started(), "")

    def test_the_real_one_is_for_one_child_on_a_hosted_mac_and_nothing_after_it(self):
        script = self.dir / "script.sh"
        script.write_text("security add-generic-password -s KEY\necho \"[$PYTHONPATH]\"\n")
        run = ["/bin/sh", str(script)]
        hosted = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "PATH": no_keychain.with_stand_in(os.environ["PATH"])}
        for platform, env in (("darwin", {"GITHUB_ACTIONS": ""}), ("linux", hosted), ("darwin", {**hosted, "RUNNER_ENVIRONMENT": "self-hosted"})):
            with patch.object(sys, "platform", platform), patch.dict(os.environ, env), self.assertRaises(unittest.SkipTest):
                no_keychain.run_with_the_real_one(run)
        self.assertEqual(self.started(), "")
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, {**hosted, "PYTHONPATH": str(REPO / "tests" / "_helpers" / "passwd_home")}):
            before = dict(os.environ)
            done = no_keychain.run_with_the_real_one(run, capture_output=True, text=True)
            self.assertEqual((done.stdout, self.started()), ("[]\n", "add-generic-password -s KEY\n"), done.stderr)
            self.assertEqual(dict(os.environ), before, "the test's own process has the stand-in as before")
            subprocess.run(run, capture_output=True)
            for start in (lambda: subprocess.run([str(self.real), "add-generic-password"]), lambda: no_keychain.run_with_the_real_one([str(self.real), "add-generic-password"])):
                with self.assertRaises(no_keychain.RealKeychain):
                    start()
        self.assertEqual(self.started(), "add-generic-password -s KEY\n", "and nothing after it reaches the real one")


class OwnKeychain(unittest.TestCase):
    def test_a_test_with_one_of_its_own_sees_its_answers_and_the_questions(self):
        look = ["security", "find-generic-password", "-a", "sutando", "-w", "-s"]
        path = os.environ["PATH"]
        with fake_security.keychain(THERE="made up") as asked:
            self.assertEqual(asked(), [])
            self.assertEqual([subprocess.run([*look, n], capture_output=True).stdout for n in ("THERE", "MISSING")], [b"made up\n", b""])
            self.assertEqual(asked(), ["THERE", "MISSING"])
        self.assertEqual(os.environ["PATH"], path)

    def test_a_test_that_rests_on_a_missing_key_fails_when_nobody_asked_for_it(self):
        class Case(unittest.TestCase):
            @fake_security.rests_on_a_missing_key("KEY")
            def test_asks(self):
                subprocess.run(["security", "find-generic-password", "-s", "KEY"], capture_output=True)

            @fake_security.rests_on_a_missing_key("KEY")
            def test_asks_for_another(self):
                subprocess.run(["security", "find-generic-password", "-s", "OTHER"], capture_output=True)
        self.assertEqual([len(Case(name).run().failures) for name in ("test_asks", "test_asks_for_another")], [0, 1])


class Installed(unittest.TestCase):
    def test_in_this_process_and_in_a_python_child_that_was_given_a_path_without_it(self):
        self.assertIn(os.path.dirname(no_keychain.STAND_IN), os.environ["PATH"].split(os.pathsep))
        code = ("import os, sys\nassert sys._no_keychain\nimport no_keychain\nassert os.path.dirname(no_keychain.STAND_IN) in os.environ['PATH'].split(os.pathsep)\n"
                f"sys.path.insert(0, {str(REPO / 'tests')!r})\nfrom _helpers.passwd_home import no_keychain as same\nassert same is no_keychain\n")
        done = subprocess.run([sys.executable, "-c", code], env=isolated_child_env(PATH="/usr/bin:/bin"), capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))


class TestFilesThatNameSuchAModule(unittest.TestCase):
    def test_each_that_names_such_a_module_has_the_guard_first(self):
        names = store_modules()
        self.assertLessEqual({"vault_intercept", "claude_setup_token", "keychain_service", "secret-vault"}, names)
        wrong = {str(p.relative_to(REPO)): why for p in python_files("tests", "src", "skills", "packages") if TEST.fullmatch(p.name)
                 for why in [missing_guard(p.read_text(encoding="utf-8"), names)] if why}
        self.assertEqual(wrong, {}, "put `import _helpers` (with tests/ on sys.path) above the first import of the project")

    def test_what_counts_as_the_guard(self):
        names = {"vault_intercept", "secret-vault"}
        for good in ("import os\nimport _helpers\nimport vault_intercept\n", "from _helpers.hermetic_env import isolate_os_environ\nfrom vault_intercept import x\n",
                     "import other\n", "# vault_intercept\nimport other\n", '"""About the vault_intercept module."""\nimport other\n', "import my_vault_intercept_twin\n",
                     "import os\nWHY = 'the vault_intercept module and vault_intercept.py are named here'\n"):
            self.assertIsNone(missing_guard(good, names), good)
        for bad in ("import vault_intercept\n", "import vault_intercept\nimport _helpers\n", "import other\nimport _helpers\nimport vault_intercept\n", "def f():\n    import vault_intercept\n",
                    "import os\nRUN = 'skills/secret-vault/secret-vault.py'\n", "import os\nRUN = 'python3 skills/secret-vault/secret-vault.py list'\n", "import os\nRUN = ['/usr/bin/security', '-h']\n", "def f():\n    import _helpers\nimport os\nX = 'vault_intercept.py'\n"):
            self.assertIsNotNone(missing_guard(bad, names), bad)


if __name__ == "__main__":
    unittest.main()
