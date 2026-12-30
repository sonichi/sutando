#!/usr/bin/env python3
"""A pool worker's watcher answers the owner's "/model" with the worker's own model card, in code
(src/switch_card_intercept.py --worker), and runs a tap on that card here.

- Only the owner's bare model request in their DM with one of the pool's workers; an account or runtime
  request, a room, or a DM that is no worker's stays with the worker (returns "").
- A tap whose handler is the model card's runs it here; any other click is the worker's to answer.
- A pool worker's lane is its owner's for a card's tap (agent_card.lane_owner).
- The watcher asks with --worker for a worker's inbox (src/watch-tasks-stream.sh).

Run: python3 tests/switch-card-intercept-worker.test.py
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
agent_card = importlib.import_module("agent_card")
connections = importlib.import_module("connections")
sci = importlib.import_module("switch_card_intercept")
task_envelope = importlib.import_module("task_envelope")

WDM, CDM, OWNER = "!wdm:s.space", "!cdm:s.space", "@owner:s.space"
WROW = {"instance": "s-space-aaaaaaaa", "worker": "a" * 32, "owner_mxid": OWNER, "agent_mxid": "@w.agent:s.space"}
CORE = {"instance": "", "owner_mxid": OWNER, "agent_mxid": "@c.agent:s.space", "primary": True}


def task(words, *, room=WDM, kind="dm", extra=""):
    return (f"id: task-abc\nsource: ag2space\nchannel_id: {room}\ntask_layout: mid\n"
            f"task: {words}\nroom_name: DM\nchannel_kind: {kind}\nsource_message_id: $evt\n"
            f"user_id: {OWNER}\ninteraction_type: message\naccess_tier: owner\n{extra}")


class Worker(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        task_envelope.load_or_create_key(self.ws)
        self.results = self.ws / "results"
        self.results.mkdir()
        self.file = self.ws / "task-abc.txt"
        self.calls = []
        for name, value in (("read_rows", lambda ws=None: [CORE, WROW]),
                            ("owner_dm", lambda row, ws=None: WDM if row.get("worker") else CDM)):
            p = mock.patch.object(connections, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, text, status="posted"):
        self.file.write_text(task_envelope.stamp_text(text, self.ws))

        def run(argv, **kw):
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"status": status}) + "\n", stderr="")
        return sci.intercept(self.file, self.ws, self.results, REPO, run=run, log=lambda m: None, worker=True)

    def test_model_in_a_workers_dm_posts_its_card_and_answers(self):
        self.assertEqual(self.run_with(task("/model")), sci.ANSWERED)
        argv, = self.calls
        self.assertTrue(argv[1].endswith("skills/model-switch/scripts/model_card.py"))
        self.assertEqual(argv[argv.index("post") + 1:], ["--room", WDM, "--reply-to", "$evt"])
        self.assertTrue((self.results / "task-abc.txt").read_text().startswith("[no-send]"))

    def test_account_in_a_workers_dm_posts_its_own_account_card_and_answers(self):
        self.assertEqual(self.run_with(task("/account")), sci.ANSWERED)
        argv, = self.calls
        self.assertTrue(argv[1].endswith("skills/account-switch/scripts/account_card.py"))
        self.assertEqual(argv[argv.index("post") + 1:], ["--room", WDM, "--reply-to", "$evt"])
        self.assertTrue((self.results / "task-abc.txt").read_text().startswith("[no-send]"))
        self.assertIn("skills/account-switch/scripts/account_card.py reply", sci.WORKER_TAP_HANDLERS)

    def test_everything_else_stays_with_the_worker(self):
        for text in (task("switch core"), task("/model", room=CDM), task("/account", room=CDM),
                     task("/model", kind="room"), task("/account", kind="room"), task("what is the weather")):
            self.calls.clear()
            with self.subTest(text=text.splitlines()[4]):
                self.assertEqual(self.run_with(text), "")
                self.assertEqual(self.calls, [])

    def test_a_card_not_posted_is_the_workers(self):
        self.assertEqual(self.run_with(task("/model"), status="failed"), "")
        self.assertFalse((self.results / "task-abc.txt").exists())

    def test_a_tap_on_its_model_card_runs_here_and_any_other_click_is_left(self):
        verdict = agent_card.Click(agent_card.COMMAND, agent_card.Reply("model", "worker", "opus", False),
                                   handler="skills/model-switch/scripts/model_card.py reply", lane=WROW["instance"])
        clicked = task("Switch this worker to Opus", extra='card_click: {"card_id": "worker-model-switch"}\n'
                                                           "reply_to_event: $card1\n")
        with mock.patch.object(agent_card, "click_tagged", lambda h: True), \
                mock.patch.object(agent_card, "click_verdict", lambda *a, **k: verdict), \
                mock.patch.object(sci, "core_waits", lambda ws: self.fail("a worker's tap never waits on the core")):
            self.file.write_text(task_envelope.stamp_text(clicked, self.ws))
            ran = []

            def run(argv, **kw):
                ran.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"status": "started", "say": "ok"}) + "\n",
                                                   stderr="")
            got = sci.intercept(self.file, self.ws, self.results, REPO, run=run, log=lambda m: None, worker=True)
            self.assertEqual(got, sci.ANSWERED)
            self.assertTrue(ran[0][1].endswith("skills/model-switch/scripts/model_card.py"))
            self.assertIn("reply", ran[0])
        # The account handler runs here only for a card posted on a worker's own lane: never the core's card.
        other = agent_card.Click(agent_card.COMMAND, agent_card.Reply("account", "core", "b", False),
                                 handler="skills/account-switch/scripts/account_card.py reply", lane="s_core")
        self.file = self.ws / "task-other.txt"
        with mock.patch.object(agent_card, "click_tagged", lambda h: True), \
                mock.patch.object(agent_card, "click_verdict", lambda *a, **k: other):
            self.file.write_text(task_envelope.stamp_text(task("Use b@x.co", extra='card_click: {"card_id": "y"}\n'),
                                                          self.ws))
            self.assertEqual(sci.intercept(self.file, self.ws, self.results, REPO, run=lambda *a, **k: self.fail("ran"),
                                           log=lambda m: None, worker=True), "")

    def test_a_failure_or_another_holder_leaves_the_task_to_the_worker_or_holds_it(self):
        with mock.patch.object(sci, "request", side_effect=RuntimeError("bad")):
            self.assertEqual(self.run_with(task("/model")), "")
            with mock.patch.object(sci, "_claimed", lambda ws, t: True):
                self.assertEqual(self.run_with(task("/model")), sci.HELD)
        with mock.patch.object(sci, "_hold", lambda *a: sci.HELD):
            self.assertEqual(self.run_with(task("/model")), sci.HELD)
        self.assertEqual(self.calls, [])
        with mock.patch.object(sci, "answer", lambda *a: False):
            self.assertEqual(self.run_with(task("/model")), sci.ANSWERED, "the card is out: never a second reply")

    def test_a_workers_lane_is_its_owners(self):
        owner = agent_card.lane_owner(self.ws)
        self.assertEqual(owner(WROW["instance"]), OWNER)
        self.assertEqual(owner("s-space-unknown"), "")

    def test_the_watcher_asks_with_worker_for_a_workers_inbox(self):
        text = (REPO / "src" / "watch-tasks-stream.sh").read_text()
        self.assertIn('--repo "$__REPO_ROOT" --worker)"', text)


if __name__ == "__main__":
    unittest.main()
