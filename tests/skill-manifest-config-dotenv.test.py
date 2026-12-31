#!/usr/bin/env python3
"""The launcher's manifest-config export keeps the host `.env` above a manifest default.

forward_skill_manifest_config exports each manifest default the env lacks. An exported default
sits at env rank, so a key the `.env` sets is left unexported (its consumers read the `.env`),
and the host value is never copied into the session: a manifest is third-party input and must
not choose host values to export. The shared `.env` reader treats a control-bearing or malformed
value as unset, so the default applies.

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

    def test_a_malformed_dotenv_value_keeps_the_manifest_default(self):
        for bad in (b'ZZ_KEY="unclosed\n', b"ZZ_KEY=a\x1bb\n", b"ZZ_KEY=a\tb\n", b"ZZ_KEY=\xff\n"):
            with self.subTest(bad=bad):
                self.assertIn("ZZ_KEY=0", self.forward(bad)[0])

    def test_a_failing_defer_step_keeps_every_default_and_says_so(self):
        broken = self.repo / "py"
        broken.write_text(f'#!/bin/sh\ncase "$*" in *dotenv-defer*) printf "ZZ_KEY"; exit 1;; esac\n'
                          f'exec "{sys.executable}" "$@"\n')
        broken.chmod(0o755)
        for fault in ('PY="$1/py"', "mktemp() { return 1; }"):
            with self.subTest(fault=fault):
                lines, err = self.forward(b"ZZ_KEY=1\n", script=FORWARD.replace(
                    "forward_skill_manifest_config;", f"{fault}; forward_skill_manifest_config;"))
                self.assertIn("ZZ_KEY=0", lines)
                self.assertIn("ZZ_OTHER=m", lines)
                self.assertEqual(err.count("the host .env was not applied"), 1, err)
        self.assertNotIn("not applied", self.forward(b"ZZ_KEY=1\n")[1])

    def test_env_still_outranks_the_dotenv(self):
        lines, _ = self.forward(b"ZZ_KEY=1\n", env={"ZZ_KEY": "2"})
        self.assertIn("ZZ_KEY=2", lines)
        self.assertNotIn("ZZ_KEY=1", lines)


class SharedReaderControlPolicy(unittest.TestCase):
    def entry(self, content: bytes, key="K"):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_bytes(content)
            return skill_config.dotenv_entry(key, Path(d)), skill_config.dotenv_value(key, Path(d))

    def test_valid_quoted_commented_and_exported_values(self):
        self.assertEqual(self.entry(b'K="a # b"  # note\n'), (("a # b", True), "a # b"))
        self.assertEqual(self.entry(b"K='single'\n"), (("single", True), "single"))
        self.assertEqual(self.entry(b"K=plain # note\n"), (("plain", True), "plain"))
        self.assertEqual(self.entry(b"export K=x\r\n"), (("x", True), "x"))
        self.assertEqual(self.entry(b"K=first\nK=\n"), (("first", True), "first"))
        # A tab is whitespace around a value and before a comment, never part of one.
        self.assertEqual(self.entry(b"K=v\t# tab comment\n"), (("v", True), "v"))
        self.assertEqual(self.entry(b'\tK = "q"\t\n'), (("q", True), "q"))

    def test_a_non_breaking_space_around_a_value_never_changes_it(self):
        for line in ("\u00a0K=false", "K=\u00a0false", "K=false\u00a0", "K=false\u00a0# off",
                     "K\u00a0=\u00a0'false'\u00a0# off"):
            with self.subTest(line=line):
                self.assertEqual(self.entry(f"{line}\n".encode()), (("false", True), "false"))
        self.assertEqual(self.entry("K=a\u00a0b\n".encode())[1], "a\u00a0b")

    def test_control_bearing_values_are_malformed_not_cut(self):
        for raw in (b"K=a\x1bb\n", b"K=a\tb\n", b"K=a\x7fb\n", b"K=a\rb\n", b"K=a\x0bb\n",
                    b"K=a\x00b\n", "K=a\u2028b\n".encode(), b'K="a\x0cb"\n', b'K="a\tb"\n'):
            with self.subTest(raw=raw):
                ok = "\u2028" in raw.decode("utf-8", "replace")
                self.assertEqual(self.entry(raw)[0][1], ok)
        # A U+2028 is not a control character: the value stays whole rather than being cut.
        self.assertEqual(self.entry("K=a\u2028b\n".encode())[1], "a\u2028b")

    def test_malformed_values_read_as_unset(self):
        for raw in (b'K="unclosed\n', b"K='unclosed\n", b"K=\xff\xfe\n", b"K=ok\nK=bad\x1b\n"):
            with self.subTest(raw=raw):
                self.assertEqual(self.entry(raw), (("", False), ""))

    def test_other_keys_lines_do_not_taint_this_key(self):
        self.assertEqual(self.entry(b"OTHER=\x1b\nK=v\n"), (("v", True), "v"))

    def test_defer_reduces_only_keys_the_dotenv_sets_to_a_bare_key(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".env").write_bytes(b"A=1\nC=\"bad\n")
            out = skill_config.defer_to_dotenv(b"A=a\0B=b\0C=c\0junk\0", Path(d))
        self.assertEqual(out, b"A\0B=b\0C=c\0")


if __name__ == "__main__":
    unittest.main()
