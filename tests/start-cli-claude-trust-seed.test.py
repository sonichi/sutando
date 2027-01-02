#!/usr/bin/env python3
"""session-launch.sh trusts the dir claude starts in, so a detached core never waits on
Claude Code's folder-trust dialog: the explicit SUTANDO_CLAUDE_WORKING_DIR when set,
else the launcher's own checkout by its physical path (getcwd() resolves symlinks), and
the home folder every launch passes to --add-dir, which otherwise asks per session.

2026-10-22: a PR checkout's core restarted into that dialog because only an explicit
working dir was ever seeded. Run: python3 tests/start-cli-claude-trust-seed.test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "agent" / "claude" / "cli" / "session-launch.sh"


class ClaudeTrustSeed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.real = root / "real" / "checkout"
        (self.real / "src").mkdir(parents=True)
        (self.real / "scripts").mkdir()
        shutil.copy2(REPO / "scripts/core-working-dir.sh", self.real / "scripts/core-working-dir.sh")
        (root / "link").symlink_to(root / "real")
        self.logical = root / "link" / "checkout"
        self.ccd = root / "ccd"
        # Stub resolver: the seed itself is what is under test.
        (self.real / "src" / "claude_config_dir.sh").write_text(
            f'resolve_claude_config_dir() {{ echo "{self.ccd}"; }}\n')
        self.home = root / "home"
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def seed(self, working_dir=None):
        env = {"PATH": os.environ["PATH"], "HOME": str(getattr(self, "home_env", self.home))}
        if working_dir is not None:
            env["SUTANDO_CLAUDE_WORKING_DIR"] = str(working_dir)
        script = (f'REPO="{self.logical}"; PY=python3; . "{SCRIPT}"; '
                  'resolve_claude_cwd_args; resolve_claude_config_dir_and_seed')
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        projects = json.loads((self.ccd / ".claude.json").read_text()).get("projects", {})
        return {k for k, v in projects.items() if v.get("hasTrustDialogAccepted") is True}

    def test_no_override_trusts_the_checkout_by_its_physical_path(self):
        self.assertEqual(self.seed(), {str(self.real), str(self.home)})

    def test_an_explicit_working_dir_is_trusted_with_home_only(self):
        chosen = Path(self.tmp.name).resolve() / "chosen"
        self.assertEqual(self.seed(chosen), {str(chosen), str(self.home)})

    def test_home_is_trusted_by_its_physical_path(self):
        # The launch's --add-dir home folder asks a per-session trust question
        # unless the folder holds this key under the path Claude Code resolves.
        root = Path(self.tmp.name).resolve()
        (root / "homelink").symlink_to(self.home)
        self.home_env = root / "homelink"
        self.assertIn(str(self.home), self.seed())
        self.assertNotIn(str(self.home_env), self.seed())


class HostLauncherSeed(unittest.TestCase):
    """A host with its own launcher (a cloud pod starts `claude --add-dir "$HOME"` itself)
    runs the engine's seed file. Its copy trusted only the start dir, so every pod restart
    stopped on "Adding a new directory: /home/node" until someone answered by hand."""

    SEED = SCRIPT.parent / "seed_claude_config.py"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ccd = self.root / "volume" / ".claude-sutando"

    def run_seed(self, *args):
        r = subprocess.run(["python3", str(self.SEED), "--config-dir", str(self.ccd), *args],
                           env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((self.ccd / ".claude.json").read_text())

    def test_the_pod_launch_trusts_its_start_dir_and_its_add_dir_home(self):
        cfg = self.run_seed("--trust-dir", "/sutando/engine/sutando", "--trust-dir", "/home/node",
                            "--accept-bypass")
        self.assertEqual({k for k, v in cfg["projects"].items() if v["hasTrustDialogAccepted"] is True},
                         {"/sutando/engine/sutando", "/home/node"})
        self.assertIs(cfg["hasCompletedOnboarding"], True)
        settings = json.loads((self.ccd / "settings.json").read_text())
        self.assertIs(settings["skipDangerousModePermissionPrompt"], True)

    def test_it_merges_into_a_config_the_volume_already_holds(self):
        self.ccd.mkdir(parents=True)
        (self.ccd / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"x": 1}, "projects": {"/sutando/engine/sutando": {"history": [1]}}}))
        cfg = self.run_seed("--trust-dir", "/sutando/engine/sutando", "--trust-dir", "/home/node")
        self.assertEqual(cfg["oauthAccount"], {"x": 1})
        self.assertEqual(cfg["projects"]["/sutando/engine/sutando"],
                         {"history": [1], "hasTrustDialogAccepted": True})
        self.assertIs(cfg["projects"]["/home/node"]["hasTrustDialogAccepted"], True)
        self.assertFalse((self.ccd / "settings.json").exists(), "bypass ack is opt-in")

    def test_names_survive_a_system_whose_text_encoding_is_not_utf_8(self):
        self.ccd.mkdir(parents=True, exist_ok=True)
        (self.ccd / ".claude.json").write_text(json.dumps({"account": "王"}, ensure_ascii=False), encoding="utf-8")
        r = subprocess.run([sys.executable, str(REPO / "src/agent/claude/cli/seed_claude_config.py"),
                            "--config-dir", str(self.ccd), "--trust-dir", "/x"], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "utf-8",
                                "LC_ALL": "en_US.ISO8859-1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads((self.ccd / ".claude.json").read_text(encoding="utf-8"))["account"], "王")

    def test_the_launcher_keeps_no_second_copy_of_the_seed(self):
        self.assertNotIn("hasTrustDialogAccepted", SCRIPT.read_text())
        self.assertIn("seed_claude_config.py", SCRIPT.read_text())


if __name__ == "__main__":
    unittest.main()
