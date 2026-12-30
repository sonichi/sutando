"""Runs a chat bridge's loop in a test one pass at a time, so that no test has to guess how long a pass takes."""
from __future__ import annotations

import queue
import threading
import time
import types


class WatcherPasses:
    """The first pass has ended when this returns, the following one when next() does.

    The loop ends each pass with a sleep of `pause` seconds; here that lasts until next(). A pass that never ends, or
    ends with an error (after which a bridge sleeps longer), fails the test. `loop` is the bridge's result_watcher unless
    given, `now` what the bridge gets for time.time()."""

    def __init__(self, bridge, loop=None, pause=1, now=None):
        self._loop, self._pause = loop or bridge.result_watcher, pause
        self._ended, self._go_on = queue.Queue(), threading.Semaphore(0)
        clock = types.ModuleType("time")
        clock.__dict__.update(vars(time))
        clock.sleep = self._sleep
        clock.time = now or time.time
        bridge.time = clock
        self.exited = False     # the loop ended the process, or tried to
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._end_of_pass()

    def _sleep(self, seconds):
        if threading.current_thread() is not self._thread:      # another loop of the same bridge
            return time.sleep(seconds)
        self._ended.put(seconds)
        self._go_on.acquire()

    def _run(self):
        try:
            self._loop()
        except SystemExit:
            self.exited = True
        except BaseException as exc:  # noqa: BLE001 - told to the test, which waits for this pass
            self._ended.put(exc)
        self._ended.put(self._pause)

    def _end_of_pass(self):
        slept = self._ended.get(timeout=60)
        assert slept == self._pause, f"the pass ended with an error: {slept!r} instead of a pause of {self._pause} s"

    def next(self):
        assert not self.exited, "the loop has ended"
        self._go_on.release()
        self._end_of_pass()

    def until(self, true, timeout=60.0):
        """Passes until `true()` holds, for what a bridge tries again after a real pause. Whether it came to that."""
        end = time.monotonic() + timeout
        while not true():
            if time.monotonic() > end:
                return False
            time.sleep(0.05)
            self.next()
        return True

    def go_on_for(self, seconds):
        """Passes for this long, the last one begun after it: what was due by then has had its pass."""
        self.until(lambda: False, timeout=seconds)
        self.next()
