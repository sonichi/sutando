#!/usr/bin/env python3
"""The core's Codex notifier on Windows: an unsent line goes before every other task, or out of the box."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.windows_delivery import TMUX, DeliverySuite  # noqa: E402
from _helpers.windows_queue import Queue  # noqa: E402


@unittest.skipUnless(TMUX, "needs a real tmux")
class Core(Queue, unittest.TestCase):
    pass


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(Core))


if __name__ == "__main__":
    unittest.main()
