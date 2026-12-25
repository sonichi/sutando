#!/usr/bin/env python3
"""Structural regression test: a Telegram answer goes out through send_reply() alone (#1381).

The answer loop once sent the raw result text itself, so a marker such as `[channel: …]` reached the person; later it
sent the stripped text and then the files on its own. What was already in the chat was then counted in two places, or
in none. send_reply() takes the markers out, sends text and files, and says what became of them; the loop only acts on
that. That no marker leaks is tested in telegram-bridge-send-reply-markers and unsent-message.

Run: python3 tests/telegram-bridge-reply-parsed-body.test.py
Exit 0 on pass, 1 on fail.
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = (REPO / "src" / "telegram-bridge.py").read_text()


class TestTelegramBridgeReplyParsedBody(unittest.TestCase):

    # ------------------------------------------------------------------
    # Locate the pending_replies block to scope all assertions tightly.
    # ------------------------------------------------------------------

    def _pending_replies_block(self) -> str:
        """Return the source of the pending_replies result-polling loop.

        Anchored on the loop's `for` line rather than a bare
        `pending_replies.keys()` substring: orphaned-task-routing recovery
        (restart-safety fix, see tests/telegram-bridge-orphaned-routing-recovery.test.py)
        introduced `_gather_pending_task_ids()`, whose own (earlier-in-file)
        definition references `pending_replies` without `.keys()` — a bare
        substring search for `.keys()` would find nothing at all, or could
        match the wrong location if the internals change again.
        """
        start = SRC.find("for task_id in _gather_pending_task_ids(pending_replies, RESULTS_DIR, TASKS_DIR):")
        self.assertGreater(start, 0, "pending_replies loop not found in telegram-bridge.py")
        # End on the loop's own dedent, not a character count. A fixed window is
        # a latent break: any insertion pushes the last assertion off its edge.
        head = SRC.rfind("\n", 0, start) + 1
        indent = len(SRC[head:start])
        end = len(SRC)
        for m in re.finditer(r"^[ \t]*(?=\S)", SRC[start:], re.M):
            if m.start() and len(m.group()) <= indent:
                end = start + m.start()
                break
        return SRC[start:end]

    def test_the_loop_hands_the_whole_answer_to_send_reply(self):
        self.assertEqual(self._pending_replies_block().count("send_reply(chat_id, reply_text"), 1)

    def test_the_loop_sends_nothing_itself(self):
        block = self._pending_replies_block()
        for own in ("send_file(", "sendMessage", "sendDocument", "parsed.body, task_id"):
            self.assertNotIn(own, block, "a part sent here is not counted by send_reply")


if __name__ == "__main__":
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(
        unittest.TestLoader().loadTestsFromTestCase(TestTelegramBridgeReplyParsedBody)
    )
    sys.exit(0 if result.wasSuccessful() else 1)
