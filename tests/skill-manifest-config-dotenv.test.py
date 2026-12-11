#!/usr/bin/env python3
"""The launcher's manifest-config export keeps the host `.env` above a manifest default.

forward_skill_manifest_config exports each manifest default the env lacks; an exported
default sits at env rank, so it must be the `.env` value whenever the `.env` sets one
(CLI > env > .env > manifest, src/skill_config.py).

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

    def forward(self, dotenv=None, env=None):
        if dotenv is not None:
            (self.repo / ".env").write_text(dotenv)
        base = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": self.tmp.name}
        out = subprocess.run(["bash", "-c", FORWARD, "_", str(self.repo)], capture_output=True,
                             text=True, env={**base, **(env or {})}, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.splitlines()

    def test_dotenv_value_is_forwarded_and_exported_over_the_manifest_default(self):
        lines = self.forward("ZZ_KEY=1\n")
        self.assertIn("ZZ_KEY=1", lines)
        self.assertNotIn("ZZ_KEY=0", lines)
        self.assertIn("exported=1", lines)
        self.assertIn("ZZ_OTHER=m", lines)

    def test_manifest_default_when_the_dotenv_lacks_the_key_or_leaves_it_empty(self):
        self.assertIn("ZZ_KEY=0", self.forward())
        self.assertIn("ZZ_KEY=0", self.forward("ZZ_KEY=\n"))

    def test_env_still_outranks_the_dotenv(self):
        lines = self.forward("ZZ_KEY=1\n", env={"ZZ_KEY": "2"})
        self.assertIn("ZZ_KEY=2", lines)
        self.assertNotIn("ZZ_KEY=1", lines)


class DotenvOverDefaults(unittest.TestCase):
    def test_records_keep_their_framing_and_take_the_dotenv_value(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_text('A="from env"  # note\nexport C=c\n')
            out = skill_config.dotenv_over_defaults(b"A=a\0B=b\0C=\0", Path(d))
        self.assertEqual(out, b"A=from env\0B=b\0C=c\0")

    def test_a_record_without_a_separator_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(skill_config.dotenv_over_defaults(b"junk\0K=v\0", Path(d)), b"K=v\0")


if __name__ == "__main__":
    unittest.main()
