"""Several child processes that speak line by line, read together and never waited for without a limit.

    race = Race(self, [argv, argv], limit=60)
    race.lines(1, {"ready"})                # one line from each, or the test fails
    race.send("go")

A child that ends early, says anything else, or stands still fails the test within `limit` seconds, with what every child
has said. Each is ended and waited for before the test goes on, also when it fails.
"""
from __future__ import annotations

import queue
import subprocess
import threading


class Race:
    def __init__(self, test, commands, limit: float):
        self.test, self.limit, self.children = test, limit, []
        self.said: "list[list[str]]" = []
        self._queue: "queue.Queue[tuple[int, str | None]]" = queue.Queue()
        for n, argv in enumerate(commands):
            child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.children.append(child)
            test.addCleanup(self._end, child)       # before anything can go wrong
            self.said.append([])
            threading.Thread(target=self._read, args=(n, child.stdout), daemon=True).start()

    def _read(self, n, pipe):
        with pipe:
            for line in pipe:
                self._queue.put((n, line.rstrip("\n")))
        self._queue.put((n, None))

    @staticmethod
    def _end(child):
        child.kill()
        child.wait()
        try:
            child.stdin.close()
        except OSError:             # what was still to be written to it
            pass

    def lines(self, count: int, allowed) -> "list[list[str]]":
        """The next `count` lines of every child, each one of `allowed`."""
        start = [len(s) for s in self.said]
        while any(len(s) < at + count for s, at in zip(self.said, start)):
            try:
                n, line = self._queue.get(timeout=self.limit)
            except queue.Empty:
                self.fail(f"nobody said anything for {self.limit:g} s")
            if line is None:
                self.fail(f"process {n + 1} ended early")
            self.said[n].append(line)
            if line not in allowed:
                self.fail(f"process {n + 1} said: {line}")
        return [s[at:at + count] for s, at in zip(self.said, start)]

    def send(self, line: str) -> None:
        for child in self.children:
            try:
                child.stdin.write(line + "\n")
                child.stdin.flush()
            except OSError:         # it has ended, which `lines` tells
                pass

    def fail(self, why: str) -> None:
        state = ["still running" if c.poll() is None else f"ended with {c.returncode}" for c in self.children]
        for child in self.children:
            self._end(child)
        self.test.fail(why + "".join(f"\n  process {n + 1} ({state[n]}), {len(s)} lines, the last: {s[-3:]}" for n, s in enumerate(self.said)))
