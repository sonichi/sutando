#!/usr/bin/env python3
"""The table of gateway-own-message-sent-once.test.py for a line whose loss would leave somebody waiting: it is
repeated after an unclear answer, within the same five minutes."""
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("own_message", Path(__file__).with_name("gateway-own-message-sent-once.test.py"))
own = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(own)
gb = own.gb


class StillOpen(unittest.TestCase):
    def test_every_state_for_a_still_open_line(self):
        again = dict.fromkeys(("no answer", "no answer, but it is there", "too many requests", "taken without an id"), "DDDDDUD")
        for column, (state, (before, there)) in enumerate(own.OwnMessage.STATES.items()):
            for name, (event, ends) in own.OwnMessage.NEXT.items():
                end = again.get(name, ends)[column]
                with self.subTest(state=state, next=name), mock.patch.object(gb, "_repeats_dropped", lambda _i: True):
                    case = own.OwnMessage()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    case.meets(state, before, there, event, end)


if __name__ == "__main__":
    unittest.main()
