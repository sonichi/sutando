#!/usr/bin/env python3
"""A relay that keeps sending what was handled: one message runs once whatever task id it comes under, a finished run is
no longer answered after SERVES_ANSWERED times, the owner hears of copies at most once a day, and a 429 is waited out."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
gw, _IMPORT_READS = isolate_then_import()

from email.utils import formatdate  # noqa: E402

from ag2_sparrow import lane_dedupe  # noqa: E402
from ag2_sparrow.adapters.hatch import cli  # noqa: E402

ROOM, ASKER = "!r:example.org", "@u:example.org"


def message(tid, text="Please book the room", eid="$m1", **more):
    return {"id": tid, "source": "ag2space", "channel_id": ROOM, "user_id": ASKER, "source_message_id": eid, "task": text,
            "access_tier": "owner", "execution_generation": 1, **more}


class Case(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tasks, self.results, self.state = root / "tasks", root / "results", root / "state"
        for d in (self.tasks, self.results, self.state):
            d.mkdir()
        self.logs: list = []
        self.enterContext(mock.patch.multiple(
            gw, _STATE=self.state, TASKS_DIR=self.tasks, RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive",
            GATEWAY_STATUS_FILE=self.state / "gateway-status.json", GATEWAY_INSTANCE="", URL="https://chat.s.space/relay",
            _log=self.logs.append, TASK_MEDIA_FILE=self.state / "media.json", TASK_ROOMS_FILE=self.state / "rooms.json",
            _REPEATS={"messages": {}, "tasks": set(), "copies": 0, "at": -float("inf")}))
        gw._reset_quick_polls()
        self.addCleanup(gw._reset_quick_polls)

    def take(self, task):
        """Whether serving `task` queued it for the agent."""
        gw._write_task(task)
        return (self.tasks / f"{task['id']}.txt").exists()

    def notices(self):
        return sorted(self.results.glob("proactive-*"))

    def health(self):
        gw._emit_gateway_status(True, poll_ok_ts=time.time())
        return cli.check_sparrow(self.state, instance="")


class Copies(Case):
    def test_a_message_under_a_new_task_id_does_not_run_again(self):
        self.assertTrue(self.take(message("task-1")))
        self.assertFalse(self.take(message("task-2")), "the second copy already")
        self.assertEqual((self.results / "task-2.txt").read_text(), gw.GATEWAY_REDELIVERY_RESULT, "closed at the relay, nothing posted")
        self.assertFalse((self.results / "task-1.txt").exists())
        # Still a copy after the first was answered and filed away.
        (self.tasks / "archive").mkdir()
        (self.tasks / "task-1.txt").rename(self.tasks / "archive" / "task-1.txt")
        self.assertFalse(self.take(message("task-3")))

    def test_what_is_another_message_runs(self):
        self.assertTrue(self.take(message("task-1")))
        for name, task in (("an edit", message("task-2", "Please book the big room")),
                           ("edited back", message("task-3")),
                           ("another message with the same words", message("task-4", eid="$m2")),
                           ("the same words from another tier", message("task-5", access_tier="team")),
                           ("no message id", {k: v for k, v in message("task-6").items() if k != "source_message_id"}),
                           ("an event on the message", message("task-7", event_type="commons.app_request")),
                           ("a picker press on it", message("task-8", picker_command="model")),
                           ("a card click on it", message("task-9", card_click={"id": "c"})),
                           ("the same card clicked again", message("task-10", card_click={"id": "c"}))):
            with self.subTest(name):
                self.assertTrue(self.take(task))

    def test_an_edit_runs_whatever_it_says_and_only_the_same_edit_again_is_a_copy(self):
        def edit(tid, eid, text="Please book the room"):
            return message(tid, text, replaces_event_id="$m1", edit_event_id=eid)
        self.assertTrue(self.take(message("task-1")))
        for name, task, runs in (("to the same words", edit("task-2", "$e1"), True),
                                 ("to other words", edit("task-3", "$e2", "Please book the big room"), True),
                                 ("back to the first words", edit("task-4", "$e3"), True),
                                 ("that edit again under a new id", edit("task-5", "$e3"), False),
                                 ("an edit without its own id", edit("task-6", None), True),
                                 ("the first message again", message("task-7"), False)):
            with self.subTest(name):
                self.assertEqual(self.take(task), runs)

    def test_a_second_run_of_the_same_task_is_no_copy(self):
        self.take(message("task-1"))
        for task in (message("task-1", execution_generation=2), message("task-1~~2", execution_generation=2)):
            with self.subTest(task["id"]):
                self.assertIsNone(gw._own_copies_gate(task))
        self.assertEqual(gw._REPEATS["copies"], 0)

    def test_a_copy_whose_first_task_was_lost_runs(self):
        self.take(message("task-1"))
        (self.tasks / "task-1.txt").unlink()
        self.assertTrue(self.take(message("task-2")))

    def test_an_unusable_store_never_drops_a_message(self):
        self.take(message("task-1"))
        (self.state / lane_dedupe.STORE_NAME).unlink()
        (self.state / lane_dedupe.STORE_NAME).mkdir()
        self.assertTrue(self.take(message("task-2")))

    def test_the_owner_hears_of_it_from_the_fifth_copy_once_a_day(self):
        self.take(message("task-0"))
        for n in range(1, gw.COPIES_TOLD):
            self.take(message(f"task-{n}"))
        self.assertEqual(self.notices(), [])
        for n in range(gw.COPIES_TOLD, 12):
            self.take(message(f"task-{n}"))
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.notices()[0].read_text(), "The server keeps sending me the same message as if it were a new one. I run "
                         "it only once. Nothing is lost. If it keeps happening, report it to S.space support.\n")
        # Sent, and after a restart: the outbox item is the trace.
        self.notices()[0].unlink()
        gw._REPEATS["messages"].clear()
        with mock.patch.object(gw._delivery_destination, "lane_items", return_value=[{"status": "DELIVERED"}]):
            for n in range(20, 30):
                self.take(message(f"task-{n}"))
        self.assertEqual(self.notices(), [])
        with mock.patch.object(gw.time, "strftime", lambda *a: "20991231"):
            self.take(message("task-31"))
        self.assertEqual(len(self.notices()), 1, "another day")

    def test_a_line_that_cannot_be_queued_lets_no_copy_run_and_the_next_copy_tries_again(self):
        self.take(message("task-0"))
        with mock.patch.object(gw, "proactive_filename", side_effect=OSError("full")):
            for n in range(1, gw.COPIES_TOLD + 1):
                self.assertFalse(self.take(message(f"task-{n}")))
        self.assertTrue(any("the owner's notice was not queued" in line for line in self.logs))
        self.assertEqual(self.notices(), [])
        self.take(message("task-99"))
        self.assertEqual(len(self.notices()), 1)

    def test_the_counts_per_message_are_bounded(self):
        with mock.patch.object(gw, "_SERVED_KEPT", 2):
            for n in range(4):
                self.take(message(f"task-{n}a", eid=f"$m{n}"))
                self.take(message(f"task-{n}b", eid=f"$m{n}"))
        self.assertEqual((len(gw._REPEATS["messages"]), gw._REPEATS["copies"]), (2, 4))

    def test_five_messages_with_one_copy_each_are_not_worth_a_line(self):
        for n in range(8):
            self.take(message(f"task-{n}a", eid=f"$m{n}"))
            self.take(message(f"task-{n}b", eid=f"$m{n}"))
        self.assertEqual(self.notices(), [])
        code, said = self.health()
        self.assertEqual(code, cli.SPARROW_OK)
        self.assertIn("0 finished task(s) over and over, 8 copies of a message as new tasks", said)

    def test_a_relay_that_is_not_ours_is_not_our_support(self):
        with mock.patch.object(gw, "URL", "https://relay.example.org"):
            for n in range(gw.COPIES_TOLD + 1):
                self.take(message(f"task-{n}"))
        self.assertIn("report it to whoever runs the server.", self.notices()[0].read_text())

    def test_a_host_that_sets_no_gate_or_its_own_keeps_it(self):
        for gate, runs in ((None, True), (lambda t: "the host says so", False)):
            with self.subTest(runs=runs), mock.patch.object(gw, "TASK_INTAKE_GATE", gate):
                self.take(message("task-1"))
                self.assertEqual(self.take(message(f"task-2{runs}")), runs)
        self.assertEqual(gw._REPEATS["copies"], 0)


class OneTaskAgainAndAgain(Case):
    def serve(self, task):
        fates: dict = {}
        gw._brought_news([task])
        return bool(gw._without_repeats([task], fates)), fates

    def test_a_finished_run_is_answered_twenty_times_and_then_no_more(self):
        self.take(message("task-1"))
        answered = [self.serve(message("task-1"))[0] for _ in range(gw.SERVES_ANSWERED + 5)]
        self.assertEqual(answered, [True] * gw.SERVES_ANSWERED + [False] * 5)
        self.assertEqual(self.serve(message("task-1"))[1], {"task-1": "ignored"})
        self.assertEqual(len([line for line in self.logs if "no longer answered" in line]), 1)
        self.assertEqual(self.notices(), [], "only the status says it")
        self.assertIn("1 finished task(s) over and over, 0 copies", self.health()[1])
        self.assertTrue(self.serve(message("task-1", execution_generation=2))[0], "a new run counts from zero")

    def test_a_task_that_could_never_be_queued_and_a_relay_ask_are_always_tried(self):
        for name, task in (("not known here", message("task-9")), ("a relay ask", message("task-8", ack_first=True))):
            with self.subTest(name):
                if name == "a relay ask":
                    (self.tasks / "task-8.txt").write_text("x")
                self.assertTrue(all(self.serve(task)[0] for _ in range(gw.SERVES_ANSWERED + 5)))

    def test_the_status_forgets_it_an_hour_after_the_last(self):
        self.take(message("task-1"))
        self.take(message("task-2"))
        self.assertIn("copies of a message", self.health()[1])
        gw._REPEATS["at"] -= gw.REPEATS_TOLD_S
        self.assertIn("running and connected (", self.health()[1])


class NamedWait(Case):
    def refused(self, code=429, **headers):
        return urllib.error.HTTPError("u", code, "x", {k.replace("_", "-"): v for k, v in headers.items()}, None)

    def test_the_time_a_429_names_is_kept_within_bounds(self):
        for headers, wait in (({"Retry_After": "7"}, 7), ({"Retry_After": "0"}, 1), ({"Retry_After": "86400"}, gw.NAMED_WAIT_MAX_S),
                              ({}, None), ({"Retry_After": "soon"}, None), ({"Retry_After": "-5"}, None), ({"Retry_After": "\u0663"}, 3)):
            with self.subTest(headers):
                self.assertEqual(gw._named_wait(self.refused(**headers)), wait)
        self.assertIsNone(gw._named_wait(self.refused(503, Retry_After="7")))
        at = formatdate(time.time() + 60, usegmt=True)
        self.assertAlmostEqual(gw._named_wait(self.refused(Retry_After=at)), 60, delta=2)

    def test_the_loop_waits_that_long_and_the_status_stays_fresh(self):
        now, slept, polls = [1000.0], [], []

        def sleep(s):
            slept.append(s)
            now[0] += s

        def req(method, path, *a, **k):
            if path.startswith("/v1/tasks?wait="):
                polls.append(now[0])
                raise self.refused(Retry_After="100")
            return {}
        idle = {name: mock.DEFAULT for name in ("_post_heartbeat", "refresh_routing", "_start_outbound_worker", "_start_results_watcher",
                                                "_maybe_start_event_channel", "_start_agent_cards", "_push_pool_advertisement",
                                                "_retry_withheld_reviews", "_save_inflight", "_emit_gateway_status")}
        with mock.patch.multiple(gw, _req=req, _acquire_singleton=mock.Mock(return_value=True), _load_inflight=lambda: set(),
                                 _heartbeat_singleton=lambda: len(polls) < 2, _advance_held_tasks=mock.Mock(return_value=False),
                                 _stop_background_workers=mock.Mock(return_value=True), _abort_if_poll_stalled=mock.Mock(return_value=False),
                                 **idle) as stood, \
                mock.patch.object(gw.time, "sleep", sleep), mock.patch.object(gw.time, "monotonic", lambda: now[0]):
            gw.main()
        self.assertEqual(polls[1] - polls[0], 100)
        self.assertLessEqual(max(slept), 30, "the status is written again before it reads as a stopped bridge")
        self.assertIn("HTTP 429", [c.kwargs.get("error") for c in stood["_emit_gateway_status"].call_args_list])


class Shared(unittest.TestCase):
    def test_the_package_uses_the_one_rule(self):
        self.assertEqual((Path(__file__).resolve().parents[1] / "src" / "lane_dedupe.py").read_bytes(), Path(lane_dedupe.__file__).read_bytes())
        self.assertIs(sys.modules["ag2_sparrow.lane_dedupe"], gw.lane_dedupe)
        self.assertEqual(json.dumps(lane_dedupe.content_of(message("a"))), json.dumps(lane_dedupe.content_of(message("b"))))


if __name__ == "__main__":
    unittest.main()
