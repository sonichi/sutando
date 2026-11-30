#!/usr/bin/env python3
"""The Telegram bridge marks the owner's own tasks (`owner_tier_header` in src/telegram-bridge.py).

The allowlist admits every sender it names, so a task with no tier says only "an allowed sender".
The owner's task carries `access_tier: owner`, written above `task:`; any other allowed sender's task
carries no tier, as before, and an owner-only command (src/text_conversation.py `may_act`) refuses it.

The header also reaches three readers that need an explicit owner tier and so ignored Telegram tasks
before: mid-turn naming (src/task_watch_owner.py `is_human_owner`, which the pending queue's
owner-first order uses too) and the usage-limit hold notice (src/core_quota_notice.py `is_owner_task`).
Each is pinned here on a task shaped as the bridge writes it.

Run: python3 tests/telegram-bridge-owner-tier-header.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
os.environ["SUTANDO_WORKSPACE"] = tempfile.mkdtemp(prefix="sutando-telegram-tier-test-")
os.environ["SUTANDO_TEST_MODE"] = "1"
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token-not-real")
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ccd-telegram-tier-test-")
_cfg = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "telegram"
_cfg.mkdir(parents=True, exist_ok=True)
(_cfg / "access.json").write_text('{"allowFrom": []}')
sys.path.insert(0, str(REPO / "src"))

_spec = importlib.util.spec_from_file_location("tbridge", REPO / "src" / "telegram-bridge.py")
bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bridge)

import core_quota_notice  # noqa: E402
import task_watch_owner  # noqa: E402

import text_conversation  # noqa: E402
import task_envelope  # noqa: E402

OWNER = "access_tier: owner\n"


class OwnerTierHeader(unittest.TestCase):
    def test_only_the_resolved_owner_is_marked(self):
        access = {"allowFrom": ["111", "222"], "tofuOwner": "111"}
        self.assertEqual(bridge.owner_tier_header("111", "", access), OWNER)
        self.assertEqual(bridge.owner_tier_header(111, "", access), OWNER)
        self.assertEqual(bridge.owner_tier_header("222", "", access), "")
        self.assertEqual(bridge.owner_tier_header("333", "", access), "")

    def test_the_tier_map_and_the_override_name_the_owner(self):
        access = {"allowFrom": ["111", "222"], "tierMap": {"222": "owner"}, "tofuOwner": "111"}
        self.assertEqual(bridge.owner_tier_header("222", "", access), OWNER)
        self.assertEqual(bridge.owner_tier_header("111", "", access), "")
        self.assertEqual(bridge.owner_tier_header("111", "111", access), OWNER)
        self.assertEqual(bridge.owner_tier_header("222", "111", access), "")

    def test_no_allowlist_marks_no_one(self):
        for access in ({}, {"allowFrom": []}, "not a mapping"):
            self.assertEqual(bridge.owner_tier_header("111", "", access), "")

    def test_the_access_file_is_read_when_no_data_is_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.json"
            saved, bridge.ACCESS_FILE = bridge.ACCESS_FILE, path
            try:
                self.assertEqual(bridge.owner_tier_header("111", ""), "", "an unreadable file marks no one")
                path.write_text('{"allowFrom": ["111", "222"]}')
                self.assertEqual(bridge.owner_tier_header("111", ""), OWNER)
                self.assertEqual(bridge.owner_tier_header("222", ""), "")
                saved_get = bridge.config_get_env_first
                try:
                    bridge.config_get_env_first = lambda key, default="": "222" if key == "SUTANDO_DM_OWNER_ID" else default
                    self.assertEqual(bridge.owner_tier_header("222"), OWNER, "the configured owner id is read")
                    self.assertEqual(bridge.owner_tier_header("111"), "")
                finally:
                    bridge.config_get_env_first = saved_get
            finally:
                bridge.ACCESS_FILE = saved

    def test_the_writer_calls_it_above_the_body(self):
        """A delegation pin on source text, not a behaviour test: the header is trusted only above `task:`."""
        source = (REPO / "src" / "telegram-bridge.py").read_text()
        block = source[source.index('f"source: telegram\\n"'):]
        self.assertLess(block.index("owner_tier_header(sender_id)"), block.index('f"task: '))

    def test_the_text_commands_take_the_owners_task_and_refuse_another_allowed_senders(self):
        access = {"allowFrom": ["111", "222"], "tofuOwner": "111"}
        for sender, verdict in (("111", {"ok": True, "source": "telegram"}),
                                ("222", {"ok": False, "why": "not_owner", "tier": "guest"})):
            text = (f"id: task-1\nsource: telegram\n{bridge.owner_tier_header(sender, '', access)}"
                    f"interaction_type: message\nchat_id: {sender}\ntask: [Telegram @x] /model\naccess_tier: owner\n")
            self.assertEqual(text_conversation.may_act(task_envelope.attested_task_headers(text).headers), verdict, sender)


def task_as_written(sender: str, access: dict) -> str:
    return (f"id: task-1\ntimestamp: 2026-01-01T00:00:00Z\nsource: telegram\n{bridge.owner_tier_header(sender, '', access)}"
            f"interaction_type: message\nchat_id: {sender}\npriority: normal\ntask: [Telegram @x] hello\n")


class ReadersOfTheHeader(unittest.TestCase):
    ACCESS = {"allowFrom": ["111", "222"], "tofuOwner": "111"}

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="sutando-telegram-readers-"))

    def test_the_owners_task_may_be_named_mid_turn_and_sorts_owner_first(self):
        self.assertTrue(task_watch_owner.is_human_owner(task_as_written("111", self.ACCESS), self.ws))
        self.assertFalse(task_watch_owner.is_human_owner(task_as_written("222", self.ACCESS), self.ws))

    def test_the_owners_task_counts_in_the_usage_limit_hold_notice(self):
        for sender, counted in (("111", True), ("222", False)):
            path = self.ws / f"task-{sender}.txt"
            path.write_text(task_as_written(sender, self.ACCESS))
            self.assertEqual(core_quota_notice.is_owner_task(path), counted, sender)

    def test_a_task_written_before_this_header_is_read_as_before(self):
        old = task_as_written("222", self.ACCESS)
        self.assertNotIn("access_tier", old)
        self.assertFalse(task_watch_owner.is_human_owner(old, self.ws))


if __name__ == "__main__":
    unittest.main()
