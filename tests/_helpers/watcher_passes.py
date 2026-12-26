"""Runs the Slack bridge's result_watcher in a test one pass at a time, so that no test has to guess how long a pass takes."""
from __future__ import annotations

import queue
import threading
import time
import types


class WatcherPasses:
    """The first pass has ended when this returns, the following one when next() does.

    The watcher ends each pass with a sleep; here that lasts until next(). A pass that never ends, or ends with an
    error (after which the watcher sleeps longer), fails the test."""

    def __init__(self, bridge):
        self._ended, self._go_on = queue.Queue(), threading.Semaphore(0)
        clock = types.ModuleType("time")
        clock.__dict__.update(vars(time))
        clock.sleep = lambda seconds: (self._ended.put(seconds), self._go_on.acquire())
        bridge.time = clock
        threading.Thread(target=bridge.result_watcher, daemon=True).start()
        self._end_of_pass()

    def _end_of_pass(self):
        slept = self._ended.get(timeout=60)
        assert slept == 1, f"the pass ended with an error: the watcher waits {slept} s after one"

    def next(self):
        self._go_on.release()
        self._end_of_pass()
