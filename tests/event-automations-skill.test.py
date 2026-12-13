#!/usr/bin/env python3
"""event-automations: the Sutando adaptations the skill must keep.

The skill is adapted from the S.space cloud-agent skill. These pin only what changed:
the MCP tool forms, the Station tool name, and pointers that resolve in this repo.

Run: python3 tests/event-automations-skill.test.py
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO / "skills" / "event-automations"
TEXT = (SKILL_DIR / "SKILL.md").read_text()


def frontmatter() -> dict:
    match = re.match(r"---\n(.*?)\n---\n", TEXT, re.S)
    assert match, "no frontmatter"
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


class EventAutomationsSkill(unittest.TestCase):
    def test_frontmatter_name_matches_directory_and_has_description(self):
        fm = frontmatter()
        self.assertEqual(fm.get("name"), SKILL_DIR.name)
        self.assertTrue(fm.get("description"))

    def test_names_the_mcp_tools(self):
        self.assertIn("space.action.read", TEXT)
        self.assertIn("space.action.execute", TEXT)

    def test_has_no_cloud_agent_tool_names(self):
        self.assertNotIn("space_action_read", TEXT)
        self.assertNotIn("space_action_execute", TEXT)

    def test_names_the_station_tool(self):
        self.assertIn("mcp__sutando-station__composio_find", TEXT)

    def test_changes_carry_an_operation_id(self):
        self.assertIn("operation_id", TEXT)

    def test_keeps_the_review_fixes(self):
        self.assertNotIn("account.connectors.request", TEXT)
        self.assertNotIn("Settings → Apps → Connected apps", TEXT)
        self.assertNotIn("starts or finishes", TEXT)

    def test_connect_card_call_has_required_flags(self):
        for flag in ("--room", "--reply-to", "--task", "--owner-from-task", "--request-file"):
            self.assertIn(flag, TEXT)
        self.assertIn("connectors.py find", TEXT)

    def test_skill_pointers_exist_in_this_repo(self):
        paths = set(re.findall(r"skills/[\w-]+/SKILL\.md", TEXT))
        self.assertTrue(paths)
        for path in paths:
            self.assertTrue((REPO / path).is_file(), path)


if __name__ == "__main__":
    unittest.main()
