#!/usr/bin/env python3
"""The owner's "restart core" / "stop core" typed in their s.space DM, handled by the gateway bridge.

The bridge offers the owner's own new plain DM message to the host's OWNER_DM_COMMAND before it
queues it; the Sutando loader's hook delegates to src/core_restart_intent.py. Covered here:
  1. the command writes the intent in the workspace, answers once through the task's result and
     queues no task; "stop" answers that the core stays stopped;
  2. anything else writes nothing and stays an ordinary message: another sender, a lower tier, a
     room, a reply, a thread, a forward, a relay, prose, an edit, an event, a voice ask, a re-run,
     and a message that is old, future-dated or carries no readable send time;
  3. a redelivery never writes a second intent: the message is claimed before the intent is
     written, so for each point the bridge can be interrupted at, the same task served again
     writes at most one intent in all and the owner gets exactly one line; an action lost to an
     interruption is said to be interrupted, never said to have happened;
  3b. the task exactly as the live gateway serves it (execution_generation 1 on its first serve,
     task_layout, ui_origin, source_message_id) is taken; a refused command logs why;
  4. the loader's hook is the shared module's (words, channel kind, age), a seat gets no hook, a
     standalone bridge offers nothing, and a hook that raises delivers the message.

Run: python3 tests/gateway-owner-restart-command.test.py
"""
import datetime
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ(SPARROW_HA_OWNER="@owner:example.org")

OWNER = "@owner:example.org"
DM = "!owner-dm:example.org"

REPO = Path(__file__).resolve().parent.parent
LOADER = REPO / "src" / "remote-gateway-bridge.py"
sys.path.insert(0, str(REPO / "src"))

import core_restart_intent  # noqa: E402
import workspace_default  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="rgb-owner-restart-"))
with mock.patch.object(workspace_default, "resolve_workspace", return_value=TMP / "boot"):
    _spec = importlib.util.spec_from_file_location("rgb_owner_restart", LOADER)
    rgb = importlib.util.module_from_spec(_spec)
    sys.modules["rgb_owner_restart"] = rgb
    _spec.loader.exec_module(rgb)


def stamp(seconds_ago=3.0):
    sent = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return sent.strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="ws-", dir=TMP))
        self.posts, self.logs = [], []
        self.n = 0
        for name, value in (("WS", self.ws), ("TASKS_DIR", self.ws / "tasks"), ("RESULTS_DIR", self.ws / "results"),
                            ("ARCHIVE_RESULTS_DIR", self.ws / "results" / "archive"),
                            ("_WITHHELD_CONTROL_DIR", self.ws / "control"), ("_log", self.logs.append),
                            ("_req", self.req)):
            patcher = mock.patch.object(rgb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        routing = dict(rgb._ROUTING)
        self.addCleanup(rgb._ROUTING.update, routing)
        rgb._ROUTING.update(owner_dm=DM, persisted=DM, loaded=True, next=1e18)

    def req(self, method, path, payload=None, timeout=20):
        self.posts.append((method, path, payload))
        return {"ok": True}

    def task(self, words="restart core", **over):
        self.n += 1
        base = {"id": f"task-R{self.n}", "timestamp": stamp(), "task": words, "user_id": OWNER,
                "access_tier": "owner", "channel_id": DM, "source_room_id": DM, "source": "ag2space"}
        base.update(over)
        return {k: v for k, v in base.items() if v is not None}

    def intent(self):
        path = Path(core_restart_intent.intent_path(str(self.ws)))
        return json.loads(path.read_text()) if path.exists() else None

    def take(self, task):
        fates, acks = {}, []
        added = rgb._take_served_task(task, set(), acks, fates)
        return added, acks, fates

    def queued(self):
        return sorted(p.name for p in (self.ws / "tasks").glob("*.txt")) if (self.ws / "tasks").is_dir() else []

    def answers(self):
        return [p[2]["body"] for p in self.posts if p[1] == "/v1/results"]


class TheCommand(Base):
    def test_restart_core_writes_the_intent_answers_once_and_queues_no_task(self):
        task = self.task("Restart core")
        added, acks, fates = self.take(task)
        self.assertEqual((added, acks, list(fates.values())), (False, [], ["consumed"]))
        got = self.intent()
        self.assertEqual((got["action"], got["source"]), ("restart", "ag2space"))
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.answers(), [core_restart_intent._ACKS["restart"]])
        self.assertEqual([p[2]["id"] for p in self.posts], [task["id"]], "answered on the task it came as")

    def live_task(self, **over):
        """A served task with the fields the live gateway sends for the owner's typed DM message."""
        tid = "task-9f3c2a7d5b1e4c60"
        return dict({"id": tid, "timestamp": stamp(0), "task": "restart core", "user_id": OWNER,
                     "access_tier": "owner", "channel_id": DM, "source_room_id": DM, "source": "ag2space",
                     "interaction_type": "message", "execution_generation": 1, "task_layout": "mid",
                     "ui_origin": tid, "source_message_id": "$msg1", "channel_kind": "dm",
                     "room_member_count": 2, "lease_id": "lease-1"}, **over)

    def test_the_task_as_the_live_gateway_serves_it_is_taken(self):
        added, acks, fates = self.take(self.live_task())
        self.assertEqual((added, acks, list(fates.values())), (False, [], ["consumed"]))
        self.assertEqual(self.intent()["action"], "restart")
        self.assertEqual(self.queued(), [], "never a task: the core does not see it, so it cannot act on it too")
        self.assertEqual(self.answers(), [core_restart_intent._ACKS["restart"]])
        self.assertTrue(os.path.isfile(core_restart_intent.claim_path(str(self.ws), "ag2space", "task-9f3c2a7d5b1e4c60")))

    def test_every_generation_the_broker_numbers_a_first_serve_with_is_taken(self):
        for generation in (None, 0, 1, 2):
            with self.subTest(generation):
                self.n += 1
                task = self.live_task(id=f"task-G{self.n}", execution_generation=generation)
                self.assertIsNotNone(rgb._handle_owner_dm_command(task), generation)

    def test_a_later_generation_of_a_message_already_taken_writes_nothing_more(self):
        self.take(self.live_task())
        core_restart_intent.consume_intent(str(self.ws))
        for generation in (1, 2, 3):
            self.take(self.live_task(execution_generation=generation, lease_id=f"lease-{generation + 1}"))
        self.assertIsNone(self.intent())
        self.assertEqual([b for b in self.answers() if not b.startswith("[no-send]")],
                         [core_restart_intent._ACKS["restart"]])
        self.assertEqual(self.queued(), [])

    def test_a_refused_command_says_why_in_the_log_and_names_no_room_or_person(self):
        cases = (({"timestamp": None}, "no readable send time"),
                 ({"user_id": "@guest:example.org"}, "not the owner's own top-level message in the owner DM"),
                 ({"channel_id": "!team:example.org"}, "not the owner's own top-level message in the owner DM"))
        for over, why in cases:
            with self.subTest(why=why, over=over):
                self.logs.clear()
                self.n += 1
                self.assertIsNone(rgb._handle_owner_dm_command(self.live_task(id=f"task-W{self.n}", **over)))
                line, = [ln for ln in self.logs if "owner DM command" in ln]
                self.assertIn(why, line)
                for private in (OWNER, DM, "@guest", "!team"):
                    self.assertNotIn(private, line)
        self.logs.clear()
        rgb._handle_owner_dm_command(self.live_task(id="task-W0", task="hello"))
        self.assertEqual(self.logs, [], "other words are refused silently")

    def test_stop_core_says_it_stays_stopped(self):
        self.take(self.task("stop the core."))
        self.assertEqual(self.intent()["action"], "stop")
        self.assertEqual(self.answers(), [core_restart_intent._ACKS["stop"]])
        self.assertIn("stays stopped until you say `restart core`", self.answers()[0])

    def test_the_intent_names_the_channel_kind_and_nothing_about_the_room_or_the_sender(self):
        self.take(self.task())
        raw = Path(core_restart_intent.intent_path(str(self.ws))).read_text()
        self.assertEqual(sorted(json.loads(raw)), ["action", "requested_at", "source"])
        for private in (OWNER, DM, "task-R"):
            self.assertNotIn(private, raw)

    def test_a_failed_write_is_answered_as_not_queued_and_is_still_no_task(self):
        (self.ws / "state").write_text("a file where the folder belongs")
        self.take(self.task())
        self.assertEqual(self.queued(), [])
        self.assertEqual(len(self.answers()), 1)
        self.assertIn("not queued", self.answers()[0])


class EverythingElseIsAnOrdinaryMessage(Base):
    CASES = (
        ("another sender", {"user_id": "@guest:example.org"}),
        ("the owner's id at a lower attested tier", {"access_tier": "team"}),
        ("no attested tier", {"access_tier": None}),
        ("a room with other people", {"channel_id": "!team:example.org", "source_room_id": "!team:example.org"}),
        ("a reply", {"reply_to_event": "$earlier"}),
        ("a thread", {"thread_root": "$root"}),
        ("a forward", {"interaction_type": "forwarded"}),
        ("a system event", {"interaction_type": "system_event"}),
        ("a relayed ask", {"task": "[relay] restart core"}),
        ("a quoted line", {"task": "> restart core\nrestart core"}),
        ("prose that mentions it", {"task": "we should restart core tomorrow"}),
        ("a longer request", {"task": "please restart core now"}),
        ("an edit of an earlier message", {"replaces_event_id": "$original"}),
        ("a platform event", {"event_type": "room.joined"}),
        ("a scheduled or triggered run", {"agent_trigger_id": "trg_1"}),
        ("a card click", {"card_click": {"card": "c1"}}),
        ("a recorded click", {"hitl_click": True}),
        ("a relay ask for someone", {"asked_by": "@someone:example.org"}),
        ("a wake", {"wake": {"episode": "e1"}}),
        ("a voice ask", {"source": "matrixrtc-voice"}),
        ("an ack-first task", {"ack_first": True}),
        ("sent ten minutes ago", {"timestamp": stamp(600)}),
        ("sent just past the limit", {"timestamp": stamp(core_restart_intent.COMMAND_MAX_AGE_SEC + 30)}),
        ("dated in the future", {"timestamp": stamp(-3600)}),
        ("no send time", {"timestamp": None}),
        ("an unreadable send time", {"timestamp": "yesterday"}),
        ("a send time with no zone", {"timestamp": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}),
        ("an unsafe id", {"id": "../escape"}),
    )

    def test_none_of_them_is_offered_as_a_command_or_writes_anything(self):
        for name, over in self.CASES:
            with self.subTest(name):
                self.assertIsNone(rgb._handle_owner_dm_command(self.task(**over)), name)
                self.assertIsNone(self.intent(), name)
        self.assertEqual(self.posts, [])

    def test_the_same_words_in_a_room_become_a_task(self):
        task = self.task(channel_id="!team:example.org", source_room_id="!team:example.org")
        added, acks, fates = self.take(task)
        self.assertTrue(added)
        self.assertEqual(self.queued(), [f"{task['id']}.txt"])
        self.assertIn("task: restart core", (self.ws / "tasks" / f"{task['id']}.txt").read_text())
        self.assertIsNone(self.intent())
        self.assertEqual(self.answers(), [])

    def test_an_unknown_owner_or_an_unknown_owner_dm_is_not_the_owner_dm(self):
        with mock.patch.object(rgb, "_hitl_owner", return_value=""):
            self.assertIsNone(rgb._handle_owner_dm_command(self.task()))
        rgb._ROUTING.update(owner_dm="", persisted="")
        self.assertIsNone(rgb._handle_owner_dm_command(self.task()))
        self.assertIsNone(self.intent())

    def test_a_local_cap_below_owner_is_not_the_owner(self):
        with mock.patch.object(rgb, "_load_tier_map", return_value={OWNER: "team"}):
            self.assertIsNone(rgb._handle_owner_dm_command(self.task()))
        self.assertIsNone(self.intent())


class Crash(BaseException):
    """An interruption: no `except Exception` on the way swallows it, as none survives a killed process."""


class ARedelivery(Base):
    """Each point the bridge can be interrupted at, then the same task served again: at most one
    intent is ever written, and the owner gets exactly one line."""

    def setUp(self):
        super().setUp()
        self.writes = []
        real = core_restart_intent.write_intent

        def counted(workspace, action, source):
            out = real(workspace, action, source)
            self.writes.append(action)
            return out
        patcher = mock.patch.object(core_restart_intent, "write_intent", counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def interrupted(self, task, target, name, nth=1):
        """Serve `task` with the nth call of `target.name` raising Crash."""
        real, seen = getattr(target, name), []

        def crashing(*a, **k):
            seen.append(1)
            if len(seen) == nth:
                raise Crash(name)
            return real(*a, **k)
        with mock.patch.object(target, name, crashing):
            with self.assertRaises(Crash):
                self.take(dict(task))

    def said(self):
        return [body for body in self.answers() if not body.startswith("[no-send]")]

    def reserve(self, task, times=2):
        for _ in range(times):
            self.take(dict(task))
            rgb._retry_review_control_results()

    def claim(self, task):
        path = Path(core_restart_intent.claim_path(str(self.ws), "ag2space", task["id"]))
        return json.loads(path.read_text()) if path.exists() else None

    def test_before_the_claim_the_next_serve_does_all_of_it_once(self):
        task = self.task()
        self.interrupted(task, core_restart_intent, "_write_claim")
        self.assertEqual((self.claim(task), self.intent(), self.writes), (None, None, []))
        self.reserve(task)
        self.assertEqual(self.writes, ["restart"])
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])

    def test_after_the_claim_and_before_the_intent_the_action_is_lost_and_said_so(self):
        task = self.task()
        self.interrupted(task, core_restart_intent, "write_intent")
        self.assertEqual(self.claim(task)["stage"], "claimed")
        self.reserve(task)
        self.assertEqual(self.writes, [], "never written: lost, not doubled")
        self.assertIsNone(self.intent())
        self.assertEqual(self.said(), [core_restart_intent._interrupted("restart")])
        self.assertIn("interrupted", self.said()[0])
        self.assertIn("send the command again as a new message", self.said()[0])
        self.assertNotIn("Restart requested", self.said()[0])

    def test_after_the_intent_and_before_its_claim_says_so_it_is_not_written_again(self):
        task = self.task()
        self.interrupted(task, core_restart_intent, "_write_claim", nth=2)
        self.assertEqual(self.writes, ["restart"])
        self.reserve(task)
        self.assertEqual(self.writes, ["restart"])
        self.assertEqual(self.said(), [core_restart_intent._interrupted("restart")], "unconfirmed is never confirmed")

    def test_after_the_intent_and_before_the_app_consumes_it(self):
        task = self.task()
        self.interrupted(task, rgb, "_queue_review_control_result")
        self.assertEqual((self.intent()["action"], self.claim(task)["stage"]), ("restart", "written"))
        self.reserve(task)
        self.assertEqual(self.writes, ["restart"])
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])

    def test_after_the_app_consumed_it_and_before_the_answer_was_recorded(self):
        task = self.task()
        self.interrupted(task, rgb, "_queue_review_control_result")
        self.assertEqual(core_restart_intent.consume_intent(str(self.ws)), "restart")
        self.reserve(task)
        self.assertEqual(self.writes, ["restart"])
        self.assertIsNone(self.intent(), "the app restarted once; nothing asks it again")
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])

    def test_after_the_answer_was_recorded_and_before_it_was_marked(self):
        task = self.task()
        self.interrupted(task, core_restart_intent, "reply_recorded")
        self.assertEqual(self.claim(task)["stage"], "written")
        self.assertEqual(self.posts, [], "recorded, not yet sent: the mark comes before the send")
        core_restart_intent.consume_intent(str(self.ws))
        self.reserve(task, times=3)
        self.assertEqual(self.claim(task)["stage"], "answered")
        self.assertEqual(self.writes, ["restart"])
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])

    def test_an_answer_that_cannot_be_marked_waits_and_is_sent_once_it_can(self):
        task = self.task()
        with mock.patch.object(core_restart_intent, "reply_recorded", return_value=False):
            self.take(dict(task))
            self.assertEqual(self.posts, [])
        with mock.patch.object(core_restart_intent, "reply_recorded", side_effect=RuntimeError("no")):
            rgb._retry_review_control_results()
            self.assertEqual(self.posts, [])
        self.reserve(task)
        self.assertEqual((self.writes, self.said()), (["restart"], [core_restart_intent._ACKS["restart"]]))

    def test_after_the_answer_was_recorded_and_before_it_was_sent(self):
        task = self.task()
        self.interrupted(task, rgb, "_req")
        self.assertEqual(self.claim(task)["stage"], "answered")
        core_restart_intent.consume_intent(str(self.ws))
        self.reserve(task)
        self.assertEqual(self.writes, ["restart"])
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])

    def test_after_the_answer_was_sent_a_later_serve_says_nothing_and_writes_nothing(self):
        task = self.task()
        self.take(dict(task))
        core_restart_intent.consume_intent(str(self.ws))
        self.reserve(task, times=3)
        self.assertEqual(self.writes, ["restart"])
        self.assertIsNone(self.intent())
        self.assertEqual(self.said(), [core_restart_intent._ACKS["restart"]])
        self.assertEqual(self.queued(), [], "never a task either")

    def test_a_claimed_message_is_finished_even_when_it_is_old_or_its_owner_cannot_be_read(self):
        task = self.task()
        self.interrupted(task, rgb, "_queue_review_control_result")
        core_restart_intent.consume_intent(str(self.ws))
        late = dict(task, timestamp=stamp(core_restart_intent.COMMAND_MAX_AGE_SEC + 60))
        with mock.patch.object(rgb, "_hitl_owner", return_value=""):
            added, _, fates = self.take(late)
        self.assertEqual((added, list(fates.values())), (False, ["consumed"]), "not handed to the core as chat")
        rgb._retry_review_control_results()
        self.assertEqual((self.writes, self.said()), (["restart"], [core_restart_intent._ACKS["restart"]]))

    def test_once_its_claim_is_dropped_an_old_message_is_only_ever_an_ordinary_message(self):
        task = self.task()
        self.take(dict(task))
        core_restart_intent.consume_intent(str(self.ws))
        claim = Path(core_restart_intent.claim_path(str(self.ws), "ag2space", task["id"]))
        long_ago = claim.stat().st_mtime - core_restart_intent.CLAIM_KEEP_SEC - 5
        os.utime(claim, (long_ago, long_ago))
        late = dict(task, timestamp=stamp(core_restart_intent.CLAIM_KEEP_SEC + 5))
        self.assertIsNone(rgb._handle_owner_dm_command(late))
        self.assertEqual(self.writes, ["restart"])
        self.assertIsNone(self.intent())

    def test_a_stop_interrupted_before_its_intent_names_the_stop(self):
        task = self.task("stop core")
        self.interrupted(task, core_restart_intent, "write_intent")
        self.reserve(task)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.said(), [core_restart_intent._interrupted("stop")])
        self.assertIn("has not stopped", self.said()[0])

    def test_a_task_already_queued_or_archived_here_is_never_offered(self):
        for folder in ("tasks", "tasks/archive"):
            with self.subTest(folder):
                task = self.task()
                (self.ws / folder).mkdir(parents=True, exist_ok=True)
                (self.ws / folder / f"{task['id']}.txt").write_text("id: x\ntask: restart core\n")
                self.assertIsNone(rgb._handle_owner_dm_command(task))
                self.assertIsNone(self.intent())


class TheHook(Base):
    def test_the_loader_delegates_to_the_shared_module_with_the_channel_kind_and_the_age(self):
        self.assertIs(rgb.OWNER_DM_COMMAND, rgb._sutando_owner_dm_command)
        calls = []

        def spy(workspace, text, source, age_sec=None, message_id=None):
            calls.append((workspace, text, source, age_sec, message_id))
            return "restart", "the shared module's line"
        task = self.task("restart core", timestamp=stamp(42))
        with mock.patch.object(core_restart_intent, "chat_request", spy), \
                mock.patch.object(core_restart_intent, "reply_recorded", return_value=True) as recorded:
            self.take(task)
        self.assertEqual(self.answers(), ["the shared module's line"])
        (workspace, text, source, age, message_id), = calls
        self.assertEqual((workspace, text, source), (str(self.ws), "restart core", "ag2space"))
        self.assertTrue(40 <= age <= 60, age)
        self.assertEqual(message_id, task["id"], "claimed by the task's own id")
        recorded.assert_called_once_with(str(self.ws), "ag2space", task["id"])

    def test_the_shared_module_declining_leaves_an_ordinary_message(self):
        with mock.patch.object(core_restart_intent, "chat_request", lambda *a, **k: None):
            added, _, _ = self.take(self.task())
        self.assertTrue(added)
        self.assertEqual(len(self.queued()), 1)

    def test_other_words_never_reach_the_owner_check(self):
        with mock.patch.object(rgb, "_owner_dm_text", side_effect=AssertionError("not asked")):
            self.assertIsNone(rgb._handle_owner_dm_command(self.task("hello")))

    def test_a_standalone_bridge_offers_nothing(self):
        with mock.patch.object(rgb, "OWNER_DM_COMMAND", None):
            added, _, _ = self.take(self.task())
        self.assertTrue(added)
        self.assertIsNone(self.intent())

    def test_a_hook_that_raises_delivers_the_message(self):
        def boom(words):
            raise RuntimeError("hook broke")
        with mock.patch.object(rgb, "OWNER_DM_COMMAND", boom):
            added, _, _ = self.take(self.task())
        self.assertTrue(added)
        self.assertEqual(len(self.queued()), 1)
        self.assertTrue(any("owner DM command failed" in line for line in self.logs), self.logs)

    def test_a_seat_bridge_gets_no_hook(self):
        probe = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('rgb', {str(LOADER)!r})\n"
            "m = importlib.util.module_from_spec(spec); sys.modules['rgb'] = m; spec.loader.exec_module(m)\n"
            "print('HOOK', m.OWNER_DM_COMMAND is None)\n")
        env = isolated_child_env()
        env["GATEWAY_INSTANCE"] = "0" * 32
        proc = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=120)
        self.assertIn("HOOK True", proc.stdout, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
