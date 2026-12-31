#!/usr/bin/env python3
"""The launcher's manifest-config export keeps the host `.env` above a manifest default.

forward_skill_manifest_config exports each manifest default the env lacks. An exported default
sits at env rank, so a key the `.env` sets is left unexported (its consumers read the `.env`),
and the host value is never copied into the session: a manifest is third-party input and must
not choose host values to export.

Run: python3 tests/skill-manifest-config-dotenv.test.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import skill_config  # noqa: E402

FORWARD = ('. "$1/scripts/python-binary.sh"; PY="$(resolve_python "$1")"; REPO="$1"; '
           '. "$1/src/skill-manifest-config.sh"; . "$1/src/agent/claude/cli/session-launch.sh"; '
           'forward_skill_manifest_config; printf "%s\\n" "${SKILL_MANIFEST_ENV_ARGS[@]}"; '
           'printf "exported=%s\\n" "${ZZ_KEY-<unset>}"')
STANDIN = "host-only-standin-value"


class ForwardKeepsDotenvAboveManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "src").symlink_to(ROOT / "src")
        (self.repo / "scripts").symlink_to(ROOT / "scripts")
        skill = self.repo / "skills" / "zz-skill"
        skill.mkdir(parents=True)
        (skill / "manifest.json").write_text(json.dumps({"config": {"ZZ_KEY": "0", "ZZ_OTHER": "m"}}))

    def forward(self, dotenv=None, env=None, script=FORWARD):
        if dotenv is not None:
            (self.repo / ".env").write_bytes(dotenv)
        base = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": self.tmp.name}
        out = subprocess.run(["bash", "-c", script, "_", str(self.repo)], capture_output=True,
                             text=True, env={**base, **(env or {})}, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.splitlines(), out.stderr

    def test_a_key_the_dotenv_sets_is_left_unexported_and_its_value_never_copied(self):
        lines, err = self.forward(f"ZZ_KEY={STANDIN}\n".encode())
        self.assertNotIn("ZZ_KEY=0", lines)
        self.assertIn("exported=<unset>", lines)
        self.assertNotIn(STANDIN, "\n".join(lines) + err)
        self.assertIn("ZZ_OTHER=m", lines)
        self.assertEqual(skill_config.config_value("ZZ_KEY", manifest_cfg={"ZZ_KEY": "0"},
                                                   repo_root=self.repo), STANDIN)

    def test_manifest_default_when_the_dotenv_lacks_the_key_or_leaves_it_empty(self):
        self.assertIn("ZZ_KEY=0", self.forward()[0])
        self.assertIn("ZZ_KEY=0", self.forward(b"ZZ_KEY=\n")[0])

    def test_a_defer_step_that_fails_or_loses_records_keeps_every_default_and_says_so(self):
        stub = self.repo / "py"
        cases = {"fails halfway": 'printf "ZZ_KEY"; exit 1', "prints nothing": "exit 0",
                 "prints fewer": 'printf "ZZ_KEY\\0"; exit 0', "no temporary folder": None}
        for name, body in cases.items():
            with self.subTest(name):
                fault = "mktemp() { return 1; }"
                if body:
                    stub.write_text(f'#!/bin/sh\ncase "$*" in *dotenv-defer*) {body};; esac\n'
                                    f'exec "{sys.executable}" "$@"\n')
                    stub.chmod(0o755)
                    fault = 'PY="$1/py"'
                self.assert_defaults_kept(FORWARD.replace(
                    "forward_skill_manifest_config;", f"{fault}; forward_skill_manifest_config;"))
        self.assertNotIn("not applied", self.forward(b"ZZ_KEY=1\n")[1])

    def test_a_missing_reader_keeps_every_default_and_says_so(self):
        src = self.repo / "src"
        src.unlink()
        src.mkdir()
        for f in (ROOT / "src").iterdir():
            if f.name != "skill_config.py":
                (src / f.name).symlink_to(f)
        self.assert_defaults_kept(FORWARD)

    def test_a_read_back_that_stops_halfway_is_not_followed_by_the_whole_list(self):
        lines, err = self.forward(b"ZZ_KEY=1\n", script=FORWARD.replace(
            "forward_skill_manifest_config;",
            'cat() { printf "ZZ_KEY"; return 1; }; forward_skill_manifest_config;'))
        self.assertNotIn("ZZ_KEYZZ_KEY", "\n".join(lines))
        self.assertIn("exported=<unset>", lines)
        self.assertEqual(err.count("some skill defaults could not be passed on"), 1, err)

    def assert_defaults_kept(self, script):
        lines, err = self.forward(b"ZZ_KEY=1\n", script=script)
        self.assertIn("ZZ_KEY=0", lines)
        self.assertIn("ZZ_OTHER=m", lines)
        self.assertEqual(err.count("the host .env was not applied"), 1, err)

    def test_env_still_outranks_the_dotenv(self):
        lines, _ = self.forward(b"ZZ_KEY=1\n", env={"ZZ_KEY": "2"})
        self.assertIn("ZZ_KEY=2", lines)
        self.assertNotIn("ZZ_KEY=1", lines)


class DeferToDotenv(unittest.TestCase):
    def test_a_non_breaking_space_around_a_value_never_changes_it(self):
        for line in ("\u00a0K=false", "K=\u00a0false", "K=false\u00a0", "K=false\u00a0# off"):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as d:
                (Path(d) / ".env").write_text(line + "\n", encoding="utf-8")
                self.assertEqual(skill_config.dotenv_value("K", Path(d)), "false")

    def test_defer_reduces_only_keys_the_dotenv_sets_to_a_bare_key(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_bytes(b"A=1\nC=\n")
            out = skill_config.defer_to_dotenv(b"A=a\0B=b\0C=c\0junk\0", Path(d))
        self.assertEqual(out, b"A\0B=b\0C=c\0")


if __name__ == "__main__":
    unittest.main()
