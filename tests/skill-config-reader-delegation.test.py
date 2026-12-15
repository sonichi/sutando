#!/usr/bin/env python3
"""Readers that keep their own env handling take the tiers below env from src/skill_config.py:
each asks `host_default` (or `host_default_source`) when no environ is injected."""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import skill_config  # noqa: E402


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Delegation(unittest.TestCase):
    def test_self_development_switch(self):
        mod = load("self_dev_delegation", "skills/proactive-loop/scripts/self-development-enabled.py")
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(skill_config, "host_default", return_value="off") as hd:
            os.environ.pop(mod.ENV_NAME, None)
            self.assertFalse(mod.self_development_enabled())
            hd.assert_called_once_with(mod.ENV_NAME, mod.MANIFEST_PATH)

    def test_codex_auto_reset_switch(self):
        mod = load("codex_auto_reset_delegation", "skills/proactive-loop/scripts/codex-auto-reset.py")
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(skill_config, "host_default", return_value="1") as hd:
            os.environ.pop(mod.ENABLE_ENV, None)
            self.assertTrue(mod.enabled())
            hd.assert_called_once_with(mod.ENABLE_ENV, mod.MANIFEST_PATH)

    def test_flaky_to_author_shared_default(self):
        mod = load("flaky_to_author_delegation", "skills/flaky-to-author/scripts/flaky-to-author.py")
        with mock.patch.object(skill_config, "host_default", return_value="@agent:example.org") as hd:
            self.assertEqual(mod.shared_default(), "@agent:example.org")
            self.assertEqual(hd.call_args[0][0], "default_shared_login_agent")

    def test_activity_hook_never_fails_on_config(self):
        mod = load("activity_hook_delegation", "skills/agent-activity/hooks/activity-hook.py")
        with mock.patch.object(skill_config, "manifest_config", side_effect=RuntimeError("boom")):
            self.assertEqual(mod.manifest_config("AGENT_DISPLAY_NAME"), "")

    def test_pr_watch_state_copy_reads_its_manifest_copy(self):
        mod = load("pr_watch_delegation", "skills/pr-watch/scripts/pr_watch.py")
        with mock.patch.object(mod, "_is_state_copy", return_value=True), \
                mock.patch.object(mod, "manifest_config", return_value={"PR_WATCH_PROMPT": "p"}):
            self.assertEqual(mod._declared_setting("PR_WATCH_PROMPT"), ("p", "manifest"))
            self.assertEqual(mod._declared_setting("PR_WATCH_ROUTE_CMD"), ("", "unset"))

    def test_skill_usage_report_origin_below_env(self):
        mod = load("report_usage_delegation", "skills/skill-usage-report/scripts/report-usage.py")
        src = str(Path(os.path.realpath(REPO / "src")))
        with mock.patch.object(sys, "path", [p for p in sys.path if os.path.realpath(p) != src]), \
                mock.patch.object(skill_config, "host_default", return_value="https://host.example") as hd:
            self.assertEqual(mod._declared(mod.MANIFEST_PATH), "https://host.example")
            hd.assert_called_once_with(mod.CLOUD_ENV_NAME, mod.MANIFEST_PATH)
        with mock.patch.dict(sys.modules, {"skill_config": None}), \
                mock.patch.object(mod, "_manifest_default", return_value="https://manifest.example"):
            self.assertEqual(mod._declared(mod.MANIFEST_PATH), "https://manifest.example")


if __name__ == "__main__":
    unittest.main()
