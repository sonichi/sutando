#!/usr/bin/env python3
"""tests/_helpers/race.py: every wait has one fixed end, every failure says why, and no child is left behind.

Run: python3 tests/race-helper.test.py
"""
import sys
import time
import unittest

from _helpers.race import Race

# Each child does what it is told on its command line, one step after the other.
CHILD = """import os, sys, time
for step in sys.argv[1:]:
    if step in ("talk", "flood"):
        end = time.monotonic() + 60
        while time.monotonic() < end:
            print("yes", flush=True)
            time.sleep(0.02 if step == "talk" else 0)
    elif step == "sleep": time.sleep(600)
    elif step == "wait": sys.stdin.readline()
    elif step == "close": os.close(1); os.close(2); time.sleep(600)
    elif step.startswith("exit"): sys.exit(int(step[4:]))
    else: print(step, flush=True)
"""


class RaceHelper(unittest.TestCase):
    def fails(self, first, second, does, limit=60.0):
        """What the failure says first, after everything it started has ended. `limit` counts once both have started."""
        race = Race(self, [[sys.executable, "-c", CHILD, "started", *steps.split()] for steps in (first, second)], 60)
        race.expect({"started"})
        race.limit = limit
        with self.assertRaises(AssertionError) as failed:
            does(race)
        self.assertEqual([c.returncode is None for c in race.children], [False, False], "both have ended")
        self.message = str(failed.exception)
        return self.message.split("\n")[0]

    def test_a_race_that_goes_well(self):
        race = Race(self, [[sys.executable, "-c", CHILD, *steps.split()] for steps in ("a b wait", "a wait b")], 60)
        self.assertEqual(race.expect({"a"}), ["a", "a"])
        race.send("go")
        self.assertEqual(race.expect({"b"}), ["b", "b"], "what the first said early has waited")
        race.finish()

    def test_a_child_that_talks_does_not_move_the_end_for_the_silent_one(self):
        for how in ("talk", "flood"):               # now and then, and without a pause
            with self.subTest(how):
                began = time.monotonic()
                self.assertEqual(self.fails(how, "sleep", lambda race: race.expect({"yes"}), 2), "nothing from process 2 within 2 s")
                self.assertLess(time.monotonic() - began, 50, "the first one talks for 60 s")

    def test_one_that_talks_on_is_not_waited_for_at_the_end(self):
        self.assertEqual(self.fails("a", "a talk", lambda race: (race.expect({"a"}), race.finish())), "process 2 said: yes")

    def test_each_failure_says_why(self):
        for first, second, does, limit, why in (
                ("sleep", "sleep", lambda race: race.expect({"a"}), 1, "nothing from process 1 and 2 within 1 s"),
                ("exit0", "a sleep", lambda race: race.expect({"a"}), 60, "process 1 ended early"),
                ("a sleep", "b sleep", lambda race: race.expect({"a"}), 60, "process 2 said: b"),
                ("sleep", "b sleep", lambda race: race.expect({"a"}), 60, "process 2 said: b"),
                ("", "sleep", lambda race: (race.children[0].wait(timeout=60), race.finish()), 5, "nothing from process 2 within 5 s"),
                ("", "close", lambda race: (race.children[0].wait(timeout=60), race.finish()), 5, "process 2 did not end within 5 s"),
                ("a", "a exit3", lambda race: (race.expect({"a"}), race.finish()), 60, "process 2 ended with 3")):
            with self.subTest(first=first, second=second):
                self.assertEqual(self.fails(first, second, does, limit), why)
        self.assertIn("process 1 (ended with 0), 2 lines, the last: ['started', 'a']", self.message)

    def test_a_word_to_one_that_has_ended_is_no_error(self):
        def does(race):
            race.children[0].wait(timeout=60)
            race.send("go")
            race.expect({"a"})
        self.assertEqual(self.fails("exit0", "sleep", does), "process 1 ended early")


if __name__ == "__main__":
    unittest.main()
