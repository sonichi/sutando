#!/usr/bin/env python3
"""On Windows the Claude notifier sends its own unsent line before any other task. See _helpers/windows_queue.py."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.windows_delivery import TMUX, DeliverySuite  # noqa: E402
from _helpers.windows_queue import Queue  # noqa: E402


@unittest.skipUnless(TMUX, "needs a real tmux")
class Claude(Queue, unittest.TestCase):
    runtime = "claude"


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(Claude))


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
