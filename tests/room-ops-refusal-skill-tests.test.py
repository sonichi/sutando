#!/usr/bin/env python3
"""Run the skill's tests that pin a refusal's words in the coverage-instrumented standalone lane."""
import sys
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "agent-room-ops"))
from test_room_ops import (  # noqa: E402,F401
    DegradeReasonFromTests, EventsEmitTests, EventsSubscribeTests, GateTests, GatewayTokenOnboardingTests, JoinTests, ReactTests, RoomsTests)

if __name__ == "__main__":
    unittest.main()
