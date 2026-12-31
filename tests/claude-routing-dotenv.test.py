#!/usr/bin/env python3
"""A host's `.env` overrides a skill manifest default for the Claude routing switches, as env would.

Run: python3 tests/claude-routing-dotenv.test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import skill_config  # noqa: E402

LAUNCH = ('. "$1/scripts/python-binary.sh"; PY="$(resolve_python "$1")"; REPO="$1"; '
          '. "$1/src/skill-manifest-config.sh"; . "$1/src/claude_routing.sh"; claude_routes_direct')
# The order a core starts in: the manifest defaults are forwarded before the route is decided.
FORWARDED = LAUNCH.replace("claude_routes_direct", '. "$1/src/agent/claude/cli/session-launch.sh"; '
                           "forward_skill_manifest_config; claude_routes_direct")


class DotenvOverride(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "src").symlink_to(ROOT / "src")
        (self.repo / "scripts").symlink_to(ROOT / "scripts")
        skill = self.repo / "skills" / "quota-tracker"
        skill.mkdir(parents=True)
        (skill / "manifest.json").write_text(json.dumps(
            {"config": {"QUOTA_STATUSLINE_ENABLED": "true", "CREDENTIAL_PROXY_ENABLED": "true"}}))

    def env(self, text):
        (self.repo / ".env").write_text(text)

    def direct(self, launch=LAUNCH, **environ):
        base = {k: v for k, v in os.environ.items()
                if k not in ("QUOTA_STATUSLINE_ENABLED", "CREDENTIAL_PROXY_ENABLED")}
        base.update(environ)
        return subprocess.run(["/bin/bash", "-c", launch, "bash", str(self.repo)], env=base).returncode == 0

    def test_manifest_default_without_dotenv(self):
        self.assertTrue(self.direct())

    def test_dotenv_off_routes_through_the_proxy(self):
        self.env("# note\nexport QUOTA_STATUSLINE_ENABLED='false'  \n")
        self.assertFalse(self.direct())

    def test_dotenv_off_still_holds_after_the_launcher_forwarded_the_defaults(self):
        self.assertTrue(self.direct(FORWARDED))
        self.env("QUOTA_STATUSLINE_ENABLED=false\n")
        self.assertFalse(self.direct(FORWARDED))
        self.assertTrue(self.direct(FORWARDED, QUOTA_STATUSLINE_ENABLED="true"))

    def test_env_beats_dotenv(self):
        self.env("QUOTA_STATUSLINE_ENABLED=false\n")
        self.assertTrue(self.direct(QUOTA_STATUSLINE_ENABLED="true"))

    def test_dotenv_proxy_off_keeps_direct(self):
        self.env("QUOTA_STATUSLINE_ENABLED=false\nCREDENTIAL_PROXY_ENABLED=false\n")
        self.assertTrue(self.direct())

    def test_value_parsing(self):
        self.env('A=1\nB="two words"\nC=x # c\nD=\nA=3\n')
        get = lambda k: skill_config.dotenv_value(k, self.repo)
        self.assertEqual((get("A"), get("B"), get("C"), get("D"), get("Z")), ("3", "two words", "x", "", ""))

    def test_quoted_value_with_trailing_comment(self):
        self.env('Q="false" # keep the proxy\nH="a#b"\nS=\'x # y\' # c\nT=v\t# tab\nN=# empty\n')
        get = lambda k: skill_config.dotenv_value(k, self.repo)
        self.assertEqual((get("Q"), get("H"), get("S"), get("T"), get("N")), ("false", "a#b", "x # y", "v", ""))

    def test_quoted_off_with_comment_routes_through_the_proxy(self):
        self.env('QUOTA_STATUSLINE_ENABLED="false" # keep the long-lived token\n')
        self.assertFalse(self.direct())

    def test_config_value_order(self):
        manifest = self.repo / "skills" / "quota-tracker" / "manifest.json"
        with unittest.mock.patch("skill_config.dotenv_value", lambda k, r=None: "from-dotenv"):
            self.assertEqual(skill_config.config_value("K", manifest, manifest_cfg={"K": "m"}), "from-dotenv")
            self.assertEqual(skill_config.config_value("K", manifest, environ={"K": "e"}), "e")


if __name__ == "__main__":
    unittest.main()
