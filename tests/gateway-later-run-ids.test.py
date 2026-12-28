#!/usr/bin/env python3
"""A later run (`<id>~~<n>`) of any task the server names is a run the bridge keeps and answers, not only of a
`task-` one: a voice ask is `ask-<hex>`, and its second run's answer was dropped as an unsafe name."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow"))
from ag2_sparrow import gateway_instance, local_task_protocol as ltp, remote_gateway_bridge as gw  # noqa: E402

RUNS = ("ask-ab12cd34~~2", "sc-ask-ab12cd34~~3", "task-ab12cd34~~2", "task-dev~ask-ab12cd34~~2")
UNSAFE = ("", ".", "..", "/", "a/b", "../x", "a\\b", "x\n", "x\0", "a b", "a~b", "task-dev~..", "task-a/b~x", "x" * 65)


class LaterRuns(unittest.TestCase):
    def test_a_later_run_of_any_served_task_is_a_safe_name(self):
        for tid in RUNS:
            self.assertTrue(gw._valid_local_tid(tid), tid)

    def test_a_malformed_run_is_not(self):
        for bad in ("~~2", "ask-1~~1", "ask-1~~0", "ask-1~~02", "ask-1~~-2", "ask-1~~x", "ask-1~~2~~3", "ask-1~~~2",
                    "ask-1~~", "ask-1~~2.txt", "ask-1~~2/..", "ask-1~~2\n", "ask-1~~\u0662", "ask-1~~1000000",
                    None, 5, b"ask-1~~2", ["ask-1~~2"]):
            self.assertFalse(gw._valid_local_tid(bad), bad)

    def test_a_run_is_exactly_as_safe_as_its_first_run(self):
        for first in (*UNSAFE, "ask-1", "sc-ask-1", "task-1", "task-dev~ask-1", "a.b_c-d"):
            safe = first not in UNSAFE
            self.assertEqual((gw._valid_local_tid(first), gw._valid_local_tid(f"{first}~~2")), (safe, safe), first)

    def test_an_accepted_name_stays_one_file_in_its_folder(self):
        for tid in RUNS:
            self.assertEqual(Path("/results", f"{tid}.txt").resolve(), Path("/results").resolve() / f"{tid}.txt")

    def test_the_shared_readers_take_a_later_run_wherever_they_take_the_first(self):
        for tid in RUNS:
            first = ltp.split_run_id(tid)[0]
            for reader in (ltp.valid_local_task_id, ltp.valid_archive_lookup_id):
                self.assertEqual(reader(tid), reader(first), (reader.__name__, tid))
            instance = "dev" if "~ask" in tid else ""
            self.assertEqual(gateway_instance.broker_tid(tid, instance), gateway_instance.broker_tid(first, instance))
            self.assertTrue(gateway_instance.owns(tid, instance))

    def test_the_drain_keeps_waiting_for_its_answer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.multiple(gw, RESULTS_DIR=root / "results", TASKS_DIR=root / "tasks", _STATE=root,
                                INFLIGHT_FILE=root / "inflight.json", TASK_ROOMS_FILE=root / "rooms.json",
                                _SETTLE_PENDING=set(), _SETTLE_SCANNED=set(RUNS)):
                (root / "results").mkdir()
                (root / "tasks").mkdir()
                waiting = {*RUNS, "../x~~2"}
                gw._post_ready_results(waiting)
                self.assertEqual(waiting, set(RUNS))


if __name__ == "__main__":
    unittest.main()
