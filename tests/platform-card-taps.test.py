#!/usr/bin/env python3
"""The owner's tap on a card the platform posted as this agent reaches the core as their own words.

The guided-setup Agents card is posted by the platform as the agent and drawn by the client, so it is in
no record of the agent's: its Continue button sends the action `continue` with the words "Continue", and
the click check refused it as "it does not answer a card I posted". A skill now declares the card family
in its manifest (`platform_card_taps`); the click check's edges inject what is declared.

End to end here: the task as the real gateway writer makes it from a broker task, the real skill-root
scan, the real `agent_card.py click` CLI and the task watcher's intercept while the core waits, and the
skill linter. Fakes: the connection rows (the lane's owner); no network.

Run: python3 tests/platform-card-taps.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
_TMP = Path(tempfile.mkdtemp(prefix="platform-card-taps-"))
# Pinned before any import: the gateway writer's state and envelope key stay in this scratch workspace.
mock.patch("workspace_default.resolve_workspace", return_value=_TMP).start()


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


import agent_card as ac, skill_roots, switch_card_intercept as sci  # noqa: E401,E402

rgb = _load("remote_gateway_bridge", REPO / "src" / "remote-gateway-bridge.py")
lint = _load("lint_skill", REPO / "scripts" / "lint-skill.py")
rgb.TASKS_DIR = _TMP / "tasks"
rgb.RESULTS_DIR = _TMP / "results"
rgb.ARCHIVE_RESULTS_DIR = _TMP / "results" / "archive"

OWNER, DM, ROOM = "@owner:example.org", "!dm:example.org", "!room:example.org"
CARD_ID = "onboarding-agents:gs-3f9a1c0e2b7d"
TAPS = {"continue": "Continue", "later": "I'll do the rest later"}
FAMILY = {"card_id_prefix": "onboarding-agents:", "taps": TAPS}
_n = 0


def tap_task(said="Continue", action="continue", instance="s_dspace", **extra):
    """The owner's tap on the platform's card in their DM, as a lane's gateway writes it."""
    global _n
    _n += 1
    # Lane dedupe keeps (room, message) claims across runs: a message id is new in every run.
    task = {"id": f"task-pt-{_n}", "task_id": f"task-wire{_n}", "user_id": OWNER, "access_tier": "owner",
            "channel_id": DM, "source_room_id": DM, "channel_kind": "dm", "reply_to_event": "$agents",
            "reply_to_me": True, "reply_to_sender": "@agent:example.org",
            "card_click": {"card_id": CARD_ID, "action": action},
            "source_message_id": f"$tap-{_TMP.name}-{_n}", "task": said, **extra}
    with mock.patch.object(rgb, "GATEWAY_INSTANCE", instance):
        out = rgb._write_task({k: v for k, v in task.items() if v is not None})
    assert out, "_write_task rejected the task"
    return rgb.TASKS_DIR / f"{out[0]}.txt"


class Taps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "workspace"
        (self.ws / "skills").mkdir(parents=True)
        self.engine = Path(tmp.name) / "engine-skills"
        self.engine.mkdir()
        for patch in (mock.patch.object(skill_roots, "REPO_SKILLS", self.engine),
                      mock.patch("connections.read_rows", return_value=[{"instance": "s_dspace", "owner_mxid": OWNER}])):
            patch.start()
            self.addCleanup(patch.stop)

    def declare(self, value=None, root=None, name="setup-cards", **extra):
        d = (root or self.engine) / name
        d.mkdir(parents=True, exist_ok=True)
        manifest = {"name": name, "version": "1.0.0", "owner": "x", "stability": "experimental",
                    "description": "d", "platform_card_taps": [FAMILY] if value is None else value, **extra}
        (d / "manifest.json").write_text(json.dumps(manifest))
        return d

    def click(self, path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ac.main(["click", "--task-file", str(path), "--workspace", str(self.ws)])
        return json.loads(out.getvalue())

    def refused(self, path, why=None):
        got = self.click(path)
        self.assertEqual((got.get("status"), got.get("say")), ("forged_or_stale_click", ac.UNMATCHED_CLICK), got)
        if why:
            self.assertEqual(got["why"], why)

    def test_the_owner_s_tap_reaches_the_core_as_their_own_words(self):
        self.declare()
        for action, words in TAPS.items():
            path = tap_task(words, action)
            self.assertTrue(path.name.startswith("task-s_dspace~"), path.name)
            self.assertEqual(self.click(path), {"status": "owner_words", "words": words})
        self.declare(root=self.ws / "skills", name="mine")
        self.assertEqual(self.click(tap_task())["status"], "owner_words", "a second identical declaration")

    def test_undeclared_or_disabled_it_is_refused_as_before(self):
        self.refused(tap_task())
        self.declare(enabled=False)
        self.refused(tap_task())

    def test_a_developer_only_skill_s_declaration_is_never_used(self):
        self.declare(root=self.ws / "skills", name="dev-cards", audience="developer")
        self.refused(tap_task())
        self.declare(root=self.ws / "skills", name="user-cards", audience="user")
        self.assertEqual(self.click(tap_task())["status"], "owner_words")

    def test_two_skills_mapping_one_family_differently_leave_it_undeclared(self):
        self.declare()
        self.declare([{**FAMILY, "taps": {"continue": "Go on"}}], root=self.ws / "skills", name="mine")
        self.refused(tap_task())

    def test_a_tap_the_broker_does_not_attest_answers_this_agent_is_refused(self):
        self.declare()
        for kw in ({"reply_to_me": False}, {"reply_to_me": None}, {"reply_to_event": None, "reply_to_me": None}):
            self.refused(tap_task(**kw), "it does not answer a message I sent")

    def test_a_forged_click_or_another_sender_room_lane_or_run_shape_is_refused(self):
        self.declare()
        self.refused(tap_task("Continue", "later"))
        self.refused(tap_task("Continue", "Continue"))
        self.refused(tap_task("I'll do the rest later please", "later"))
        self.refused(tap_task(user_id="@member:example.org"))
        self.refused(tap_task(access_tier="team"))
        self.refused(tap_task(channel_kind="room", channel_id=ROOM, source_room_id=ROOM))
        self.refused(tap_task(instance="other"))
        self.refused(tap_task(card_click={"card_id": "onboarding-agents:gs 1", "action": "continue"}))
        self.refused(tap_task(card_click={"card_id": "onboarding-room:gs-3f9a1c0e2b7d", "action": "continue"}))

    def test_typed_words_in_reply_stay_ordinary_chat(self):
        self.declare()
        path = tap_task(card_click=None)
        self.assertEqual(self.click(path), {"status": "not_a_card"})

    def test_while_the_core_waits_the_tap_is_left_for_the_core_not_refused(self):
        results = self.ws / "results"
        results.mkdir()
        with mock.patch.object(sci, "core_waits", return_value=True):
            path = tap_task()
            self.assertEqual(sci.intercept(path, self.ws, results, REPO, log=lambda m: None), sci.ANSWERED,
                             "undeclared: refused in the card's words while the core waits, as before")
            self.assertEqual((results / path.name).read_text().strip(), ac.UNMATCHED_CLICK)
            self.declare()
            path = tap_task()
            self.assertEqual(sci.tap(path, path.read_text(), self.ws, results, REPO, log=lambda m: None), "")
            self.assertFalse((results / path.name).exists())


class Scratch(unittest.TestCase):
    def test_the_gateway_writer_keeps_its_state_in_the_scratch_workspace(self):
        import task_envelope
        tap_task()
        self.assertEqual(rgb.WS, _TMP)
        self.assertTrue(task_envelope.key_path().is_relative_to(_TMP))
        self.assertTrue((_TMP / "state" / "last-owner-activity.json").exists())


class Lint(unittest.TestCase):
    def lint(self, value):
        d = Path(tempfile.mkdtemp(prefix="lint-pct-")) / "setup-cards"
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({"name": "setup-cards", "version": "1.0.0", "owner": "x",
                                                     "stability": "experimental", "platform_card_taps": value}))
        return lint._lint_manifest(d)

    def test_the_linter_keeps_what_the_click_check_keeps(self):
        self.assertEqual(self.lint([FAMILY]), ([], []))
        for bad in ([], FAMILY, [{**FAMILY, "card_id_prefix": "onboarding-agents"}],
                    [{**FAMILY, "taps": {"Continue": "Continue"}}], [FAMILY, {"taps": TAPS}]):
            errors, _ = self.lint(bad)
            self.assertTrue(any("platform_card_taps" in e for e in errors), bad)

    def test_a_developer_only_skill_may_not_declare_it(self):
        d = Path(tempfile.mkdtemp(prefix="lint-pct-")) / "setup-cards"
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({"name": "setup-cards", "version": "1.0.0", "owner": "x",
                                                     "stability": "experimental", "audience": "developer",
                                                     "platform_card_taps": [FAMILY]}))
        self.assertTrue(any("platform_card_taps" in e for e in lint._lint_manifest(d)[0]))


if __name__ == "__main__":
    unittest.main()
