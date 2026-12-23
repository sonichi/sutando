#!/usr/bin/env python3
"""Every non-owner codex command, spawned or written into an instruction, is the shared one.

Run: python3 tests/sandboxed-codex-command.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import ast
import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from policy import guardrail  # noqa: E402

COMMAND = guardrail.SANDBOXED_CODEX_COMMAND
OWNERS = {"src/policy/guardrail.py", "packages/ag2-sparrow/ag2_sparrow/team_guardrail.py"}
# Owner-only runs, which keep the owner's own codex setup.
OWNER_RUNS = {"skills/make-viral-video/scripts/build.sh"}
CODE = (".py", ".sh", ".ps1", ".ts", ".js", ".mjs")
SPELLED = re.compile(r"\bcodex exec\s+(?:-|\\)")
SHELL_RUN = re.compile(r"^(?!\s*(?:#|echo|printf)).*\bcodex exec\b", re.M)


def tracked() -> "list[str]":
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "src", "scripts", "packages", "skills", "docs", "*.md"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    return [p for p in out if p not in OWNERS | OWNER_RUNS and "/tests/" not in p and ".test." not in p
            and not Path(p).name.startswith("CHANGELOG") and (ROOT / p).is_file()]


def spelled_out(name: str, text: str) -> "list[str]":
    """Codex runs in `text` that spell out their own flags. A document may quote the shared command."""
    bad = []
    if name.endswith((".md", *CODE)):
        for m in SPELLED.finditer(text):
            quoted = text[m.start():m.start() + len(COMMAND)] == COMMAND
            named = re.match(r"codex exec --sandbox(\s+read-only)?`", text[m.start():])
            if not ((quoted and name.endswith(".md")) or named):
                bad.append(f"{name}: {text[m.start():m.start() + 60]!r}")
    if name.endswith(".sh"):
        bad += [f"{name}: {m.group(0).strip()[:80]!r}" for m in SHELL_RUN.finditer(text)]
    if name.endswith(".ps1") and re.search(r"""@\(\s*['"]exec['"]""", text):
        bad.append(f"{name}: a PowerShell argument list starting with exec")
    if name.endswith(".py"):
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.List, ast.Tuple)):
                words = [e.value for e in node.elts if isinstance(e, ast.Constant)]
                if "exec" in words and ("codex" in words or "--sandbox" in words):
                    bad.append(f"{name}:{node.lineno}: an argv literal")
    return bad


class TheSharedCommand(unittest.TestCase):
    def test_it_is_read_only_without_apps_and_plugins(self):
        argv = guardrail.SANDBOXED_CODEX_ARGV
        self.assertEqual(argv[:4], ("codex", "exec", "--sandbox", "read-only"))
        off = {argv[i + 1] for i, word in enumerate(argv) if word == "--disable"}
        self.assertEqual(off, {"apps", "plugins"})
        self.assertEqual(COMMAND.split(), list(argv))

    def test_the_delegation_instruction_gives_it(self):
        for text in (guardrail.SANDBOXED_DELEGATION_CODEX,
                     "\n".join(guardrail.sandboxed_delegation_lines("Slack", "GUEST", "r.txt", "scope"))):
            self.assertIn(f"`{COMMAND} -- ", text)
            self.assertIn("never a reason to drop the flag", text)

    def test_the_command_line_prints_one_argument_per_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(guardrail.main(["codex-argv"]), 0)
        self.assertEqual(out.getvalue().splitlines(), list(guardrail.SANDBOXED_CODEX_ARGV))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(guardrail.main([]), 2)


class NoOtherSpelling(unittest.TestCase):
    """Structural: a second copy of the command is the defect, even while it agrees."""

    def test_no_file_spells_out_its_own_run(self):
        bad = [hit for name in tracked()
               for hit in spelled_out(name, (ROOT / name).read_text(encoding="utf8", errors="replace"))
               if name.endswith((".md", *CODE))]
        self.assertEqual(bad, [])

    def test_the_scan_sees_each_way_of_spelling_one(self):
        for name, text in (
                ("a.py", 'argv = ["codex", "exec", "--sandbox", "read-only"]'),
                ("a.py", 'argv = [CODEX, "exec", "--sandbox", "read-only"]'),
                ("a.py", 'T = "Stage 1: codex exec --sandbox read-only -C /tmp -- x"'),
                ("a.sh", 'run -- \\\n    codex exec "$X"'),
                ("a.ps1", "$args = @('exec', '--sandbox', 'read-only')"),
                ("a.md", "run `codex exec --sandbox read-only -- <prompt>`")):
            with self.subTest(text=text):
                self.assertTrue(spelled_out(name, text))
        self.assertEqual(spelled_out("a.md", f"run `{COMMAND} -- x`; `codex exec --sandbox read-only` is it"), [])

    def test_the_vendored_copy_is_the_same_command(self):
        spec = importlib.util.spec_from_file_location(
            "vendored_guardrail", ROOT / "packages/ag2-sparrow/ag2_sparrow/team_guardrail.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.SANDBOXED_CODEX_ARGV, guardrail.SANDBOXED_CODEX_ARGV)


FAKE_CODEX = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$CAPTURE"
if [ -n "${REJECT:-}" ]; then echo "Error: Unknown feature flag: plugins" >&2; exit 1; fi
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo "STUB VERDICT" > "$2"; shift; done
"""


@unittest.skipIf(os.name == "nt", "the bash runner is not used on Windows")
class ReviewRunner(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="sandboxed-codex-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        for name, body in (("codex", FAKE_CODEX), ("gh", "#!/bin/sh\necho 'diff --git a/x b/x'\n")):
            (self.dir / name).write_text(body)
            (self.dir / name).chmod(0o755)
        self.capture = self.dir / "argv"

    def run_review(self, script=ROOT / "src/sandbox/review-pr.sh", **env):
        return subprocess.run(["bash", str(script), "7"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              env={**os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}",
                                   "CAPTURE": str(self.capture), **env})

    def test_codex_starts_with_the_shared_command(self):
        r = self.run_review()
        self.assertEqual(r.returncode, 0, r.stderr)
        want = list(guardrail.SANDBOXED_CODEX_ARGV[1:])
        self.assertEqual(self.capture.read_text().splitlines()[:len(want)], want)

    def test_a_codex_that_does_not_know_a_flag_gives_no_verdict(self):
        r = self.run_review(REJECT="1")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("STUB VERDICT", r.stdout)
        self.assertIn("no verdict", r.stderr)

    def test_codex_is_not_started_when_the_command_cannot_be_read(self):
        repo = self.dir / "repo"
        for name in ("src/sandbox/review-pr.sh", "src/sandbox/codex-argv.sh", "src/sandbox/codex-bounded.sh",
                     "scripts/python-binary.sh"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, repo / name)
        r = self.run_review(repo / "src/sandbox/review-pr.sh")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(self.capture.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
