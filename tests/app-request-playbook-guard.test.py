#!/usr/bin/env python3
"""The app-request playbook's rules that carry behaviour: answer order, repeats, missing ids.

The playbook is prose the agent follows, so these pin its wording.

Run: python3 tests/app-request-playbook-guard.test.py
"""
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "skills" / "app-request" / "SKILL.md"
TEXT = " ".join(SKILL.read_text(encoding="utf-8").split())


class AppRequestPlaybook(unittest.TestCase):
    def has(self, *sentences):
        for sentence in sentences:
            self.assertIn(sentence, TEXT)

    def test_reference_first_then_the_answer_and_the_result_closes_the_task(self):
        self.has("do the ones before closing (working, waiting for input, the result reference) "
                 "before you write the result, and do not close the task yourself: your result "
                 "closes it.")

    def test_one_answer_and_no_message_beside_it(self):
        self.has("so send no message", "say so and why in that same answer")

    def test_a_repeat_is_not_a_no_send(self):
        self.has("Do not write `[no-send]`: that closes a task still open as \"no action\".")
        self.assertNotIn("Write `[no-send]`", TEXT)

    def test_a_task_with_no_id_is_never_skipped(self):
        self.has("A task with no `agent_trigger_id` is never skipped, and nothing is recorded for it.")

    def test_asked_by_and_the_row_database(self):
        self.has("as a top-level field of `room.action.execute`",
                 "A row written `<database>:<row id>` names its database before the colon.")


if __name__ == "__main__":
    unittest.main()
