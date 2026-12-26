"""Several child processes that speak line by line, read together and never waited for without a fixed end.

    race = Race(self, [argv, argv], limit=60)
    race.send("begin")
    race.expect({"ready"})          # one line from each, or the test fails
    race.finish()                   # each ends by itself, with nothing more to say

`expect` and `finish` each have `limit` seconds in all, whatever arrives meanwhile; what a child says too early waits for
the next call. One that ends early, says anything else or stays silent fails the test, with the last lines of every child.
Every child is ended before the test goes on.
"""
from __future__ import annotations

import collections
import contextlib
import queue
import subprocess
import threading
import time

ENDED = None        # what the reader puts after a child's last line


class Race:
    def __init__(self, test, commands, limit: float):
        self.test, self.limit, self.children = test, limit, []
        self._said, self._count = [], []                                    # the last lines and how many, for the message
        self._waiting: "list[collections.deque]" = []                       # what has come and was not asked for yet
        self._queue: "queue.Queue" = queue.Queue()
        for n, argv in enumerate(commands):
            child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     encoding="utf-8", errors="replace")
            self.children.append(child)
            test.addCleanup(self._end, child)                               # before anything can go wrong
            self._said.append(collections.deque(maxlen=3))
            self._count.append(0)
            self._waiting.append(collections.deque())
            threading.Thread(target=self._read, args=(n, child.stdout), daemon=True).start()

    def _read(self, n, pipe):
        with pipe:
            for line in pipe:
                self._queue.put((n, line.rstrip("\n")))
        self._queue.put((n, ENDED))

    def _end(self, child):
        child.kill()
        child.wait(timeout=60)      # killed: this only stops a hang
        try:
            child.stdin.close()
        except OSError:             # what was still to be written to it
            pass

    def send(self, line: str, to=None) -> None:
        for child in self.children if to is None else [self.children[n] for n in to]:
            try:
                child.stdin.write(line + "\n")
                child.stdin.flush()
            except OSError:         # it has ended, which `expect` tells
                pass

    def _each(self, right, end: float) -> "list":
        """The next thing of every child, a line or ENDED, as soon as all are there. The first that is not `right` ends it."""
        over = False
        while True:
            for n, come in enumerate(self._waiting):
                if come and not right(come[0]):
                    self.fail(f"process {n + 1} ended early" if come[0] is ENDED else f"process {n + 1} said: {come[0]}")
            if all(self._waiting):
                return [come.popleft() for come in self._waiting]
            if over:
                silent = " and ".join(str(n + 1) for n, come in enumerate(self._waiting) if not come)
                self.fail(f"nothing from process {silent} within {self.limit:g} s")
            left = end - time.monotonic()
            over = left <= 0
            if over:                                # what came in time still counts, what comes from now on does not
                for _ in range(self._queue.qsize()):
                    self._take(*self._queue.get_nowait())
            else:
                with contextlib.suppress(queue.Empty):
                    self._take(*self._queue.get(timeout=left))

    def _take(self, n, line):
        self._waiting[n].append(line)
        if line is not ENDED:
            self._said[n].append(line)
            self._count[n] += 1

    def expect(self, allowed) -> "list[str]":
        """The next line of every child, each one of `allowed`."""
        return self._each(lambda line: line in allowed, time.monotonic() + self.limit)

    def finish(self) -> None:
        end = time.monotonic() + self.limit
        self._each(lambda line: line is ENDED, end)
        for n, child in enumerate(self.children):
            try:
                code = child.wait(timeout=max(0.0, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                self.fail(f"process {n + 1} did not end within {self.limit:g} s")
            if code:
                self.fail(f"process {n + 1} ended with {code}")

    def fail(self, why: str) -> None:
        state = ["still running" if c.poll() is None else f"ended with {c.returncode}" for c in self.children]
        for child in self.children:
            self._end(child)
        self.test.fail(why + "".join(f"\n  process {n + 1} ({state[n]}), {self._count[n]} lines, the last: {list(last)}" for n, last in enumerate(self._said)))
