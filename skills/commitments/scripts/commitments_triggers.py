"""This skill's side of the shared triggers (`src/state_triggers.py`, which owns the grammar and every check):
the room command that `reply:` reads through."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

import state_triggers as shared  # noqa: E402

CLOSED, Spec, fired, parse = shared.CLOSED, shared.Spec, shared.fired, shared.parse
_workspace, _run, _ts = shared.current_workspace, shared.run_command, shared.timestamp


def _read_room(room: str) -> List[dict]:
    return shared.room_reader(REPO / "skills" / "agent-room-ops" / "room_ops.py", _run)(room)


@dataclass
class Env(shared.Env):
    read_room: Callable[[str], List[dict]] = _read_room
