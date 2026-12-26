#!/usr/bin/env python3
"""`ag2_sparrow.private_file.why_not_private`: the read-only question asked of an open file. Off
Windows it says nothing; on Windows it names why the file is not this user's alone and changes nothing."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import private_file  # noqa: E402

ME, OTHER = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
MINE = [(ME, 0x1F01FF, private_file.ACCESS_ALLOWED, 0)]


class Layer:
    def __init__(self, facts=None, error=None):
        self._facts, self._error, self.set = facts, error, []

    def handle_of(self, fd):
        return 7

    def facts(self, handle):
        if self._error:
            raise self._error
        return self._facts

    def set_private(self, handle, me):
        self.set.append((handle, me))


def facts(aces=MINE, owner=ME):
    return private_file.Facts(True, 1, owner, ME, aces)


class WhyNotPrivate(unittest.TestCase):
    def ask(self, layer, windows=True):
        with mock.patch.object(private_file, "_is_windows", lambda: windows), open(__file__) as f:
            return private_file.why_not_private(f.fileno(), win=layer)

    def test_off_windows_it_says_nothing_and_asks_nothing(self):
        self.assertEqual(self.ask(Layer(error=AssertionError("asked")), windows=False), "")

    def test_each_answer_on_windows_and_nothing_is_changed(self):
        for layer, expected in (
                (Layer(facts()), ""),
                (Layer(facts([*MINE, (OTHER, 0x120089, private_file.ACCESS_ALLOWED, 0)])), f"open to {OTHER}"),
                (Layer(facts(owner=OTHER)), "not owned by this user"),
                (Layer(error=OSError("denied")), f"{private_file.FACTS_UNREADABLE} (OSError)")):
            self.assertEqual((self.ask(layer), layer.set), (expected, []))


if __name__ == "__main__":
    unittest.main()
