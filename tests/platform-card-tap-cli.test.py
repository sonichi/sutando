#!/usr/bin/env python3
"""The `agent_card.py click` CLI, run as the core runs it, on the owner's tap on the guided-setup Agents card.

The platform posts that card as the agent and the client draws it, so no record of the agent's holds it. Its
Continue button sends the action `continue` with the words "Continue". A skill declares the card family in
its manifest (`platform_card_taps`); the owner's tap then reaches the core as their own words.

Real here: the gateway writer making the task from a broker tap (owner tier, the owner's DM, the broker's
`reply_to_me`), a connections record naming the lane's owner, a workspace skill declaring the family, and the
CLI as a child process. No network.

Run: python3 tests/platform-card-tap-cli.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
_TMP = Path(tempfile.mkdtemp(prefix="platform-card-tap-cli-"))
# Pinned before any import: the gateway writer's state and envelope key stay in this scratch workspace.
mock.patch("workspace_default.resolve_workspace", return_value=_TMP).start()
PYBASE = [sys.executable]
if os.environ.get("SUTANDO_TEST_SUBPROCESS_COVERAGE") == "1":
    PYBASE += ["-m", "coverage", "run", f"--rcfile={REPO / '.coveragerc'}"]

_spec = importlib.util.spec_from_file_location("remote_gateway_bridge", REPO / "src" / "remote-gateway-bridge.py")
rgb = importlib.util.module_from_spec(_spec)
sys.modules["remote_gateway_bridge"] = rgb
_spec.loader.exec_module(rgb)

OWNER, AGENT, DM = "@owner:example.org", "@agent:example.org", "!dm:example.org"
LANE, CARD_ID = "s_dspace", "onboarding-agents:gs-3f9a1c0e2b7d"
TAPS = {"continue": "Continue"}
_n = 0


class AgentsCardTap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "workspace"
        (self.ws / "state").mkdir(parents=True)
        row = {"server": "example.org", "instance": LANE, "gateway_url": "https://chat.example.org",
               "token_ref": "AG2_REMOTE_TOKEN_S_DSPACE", "primary": True, "added_by": "login",
               "added_at": "2026-12-01T00:00:00Z", "verified": True, "server_source": "identity",
               "agent_mxid": AGENT, "owner_mxid": OWNER, "launch_keys": ["AG2_REMOTE_TOKEN_DESKTOP"]}
        (self.ws / "state" / "connections.json").write_text(json.dumps({"schema_version": 1, "connections": [row]}))
        for name, value in (("WS", self.ws), ("TASKS_DIR", self.ws / "tasks"), ("RESULTS_DIR", self.ws / "results"),
                            ("ARCHIVE_RESULTS_DIR", self.ws / "results" / "archive"), ("GATEWAY_INSTANCE", LANE)):
            patch = mock.patch.object(rgb, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def declare(self):
        skill = self.ws / "skills" / "setup-cards"
        skill.mkdir(parents=True)
        (skill / "manifest.json").write_text(json.dumps({
            "name": "setup-cards", "version": "1.0.0", "owner": "x", "stability": "experimental",
            "platform_card_taps": [{"card_id_prefix": "onboarding-agents:", "taps": TAPS}]}))

    def tap(self, words="Continue", action="continue", **extra):
        """The owner's tap as the lane's gateway writes it from the broker's task."""
        global _n
        _n += 1
        task = {"id": f"task-tap-{_n}", "task_id": f"task-wire{_n}", "user_id": OWNER, "access_tier": "owner",
                "channel_id": DM, "source_room_id": DM, "channel_kind": "dm", "reply_to_event": "$agents-card",
                "reply_to_me": True, "reply_to_sender": AGENT, "card_click": {"card_id": CARD_ID, "action": action},
                "source_message_id": f"$tap-{self.ws.parent.name}-{_n}", "task": words, **extra}
        out = rgb._write_task(task)
        self.assertTrue(out, "the gateway writer refused the task")
        return self.ws / "tasks" / f"{out[0]}.txt"

    def click(self, path):
        done = subprocess.run(PYBASE + [str(REPO / "src" / "agent_card.py"), "click", "--task-file", str(path),
                                        "--workspace", str(self.ws)],
                              capture_output=True, text=True, timeout=60, env=isolated_child_env(), cwd=str(REPO))
        lines = done.stdout.strip().splitlines()
        self.assertTrue(lines, f"no verdict printed; stderr: {done.stderr[-500:]}")
        return json.loads(lines[-1])

    def test_the_owner_s_tap_on_the_declared_agents_card_is_their_own_words(self):
        self.declare()
        for action, words in TAPS.items():
            got = self.click(self.tap(words, action))
            self.assertEqual(got.get("status"), "owner_words", f"verdict: {got}")
            self.assertEqual(got.get("words"), words)

    def test_the_shipped_guided_setup_skill_declares_the_agents_card(self):
        for action, words in TAPS.items():
            got = self.click(self.tap(words, action))
            self.assertEqual(got.get("status"), "owner_words", f"no workspace skill declares it; verdict: {got}")
        manifest = json.loads((REPO / "skills" / "guided-setup" / "manifest.json").read_text())
        self.assertIn({"card_id_prefix": "onboarding-agents:", "taps": TAPS}, manifest.get("platform_card_taps", []))
        got = self.click(self.tap("I'll do the rest later", "later"))
        self.assertEqual(got.get("status"), "forged_or_stale_click", "the card has no later button")

    def test_a_tap_queued_under_the_lane_s_launch_key_alias_is_the_owner_s_too(self):
        self.declare()
        with mock.patch.object(rgb, "GATEWAY_INSTANCE", "desktop"):
            path = self.tap()
        self.assertTrue(path.name.startswith("task-desktop~"), path.name)
        self.assertEqual(self.click(path).get("status"), "owner_words")

    def test_the_gateway_writer_keeps_its_state_in_scratch_workspaces(self):
        import task_envelope
        self.tap()
        self.assertTrue(task_envelope.key_path().is_relative_to(_TMP))
        self.assertTrue((_TMP / "state" / "last-owner-activity.json").exists())

    def test_a_tap_the_broker_does_not_attest_answers_this_agent_stays_refused(self):
        self.declare()
        self.assertEqual(self.click(self.tap(reply_to_me=False)).get("status"), "forged_or_stale_click")
        self.assertEqual(self.click(self.tap("Continue", "later")).get("status"), "forged_or_stale_click")


if __name__ == "__main__":
    unittest.main()
