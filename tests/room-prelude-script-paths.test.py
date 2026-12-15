#!/usr/bin/env python3
"""The owner-task prelude's room-read step names only a command its reader can run.

The renderer locates no script itself: the adapter that owns an install injects
its room-read and channel-env script paths. A checkout's loader injects absolute
paths, so the command resolves from any working directory; an install with no
such script gets a step that names no command.
"""
from __future__ import annotations

import importlib.util
import shlex
import sys
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
ROOM, LANE, TID = "!room:s.space", "ag2space", "task-1"
REL_READ, REL_ENV = "skills/agent-room-ops/room_ops.py", "scripts/channel-env.sh"

# The step exactly as rendered before script paths were injected.
PINNED = (
    "1. CONTEXT-FIRST (unconditional): before interpreting this message, reconstruct the room thread — "
    "`python3 skills/agent-room-ops/room_ops.py read '!room:s.space' --limit 30` (if it reports no gateway "
    "configured, load the channel env first: `set -a; . \"$(bash scripts/channel-env.sh ag2space --room "
    "'!room:s.space')\"; set +a`) — and read it back (everyone's messages including your own prior replies) "
    "until this message stands on its own, then answer from the reconstructed thread, NOT from memory. Do "
    "this every time; do NOT skip it because the message looks self-contained or you feel you already "
    "understand it — felt confidence is exactly the signal that fails. The only exception is a pure greeting "
    'or acknowledgement with no referent (e.g. "hi", "thanks").'
)
PINNED_PRELUDE = [
    "", "===SKILL INSTRUCTIONS (follow before any other action)===", PINNED,
    "2. Process and write the result to results/task-1.txt; to end it with no reply, write `[no-send]` as "
    "the result. Every task ends with a result.",
]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


RENDERERS = {
    "src": _load("rm_src_t", REPO / "src" / "result_markers.py").render_skill_prelude,
    "pkg": _load("rm_pkg_t", REPO / "packages" / "ag2-sparrow" / "ag2_sparrow"
                 / "result_markers.py").render_skill_prelude,
}


def _commands(step):
    """Every backtick-quoted span of the step, as a shell would split it."""
    return [shlex.split(c) for c in step.split("`")[1::2]]


class RoomPreludeScriptPaths(unittest.TestCase):
    def each(self):
        return list(RENDERERS.values())

    def test_injected_paths_render_the_tuned_text_byte_for_byte(self):
        for render in self.each():
            self.assertEqual(render(ROOM, LANE, TID, "", REL_READ, REL_ENV), PINNED_PRELUDE)

    def test_absolute_paths_change_only_the_two_paths_and_resolve(self):
        read, env = REPO / REL_READ, REPO / REL_ENV
        for render in self.each():
            step = render(ROOM, LANE, TID, "", str(read), str(env))[2]
            want = PINNED.replace(REL_READ, shlex.quote(str(read))).replace(REL_ENV, shlex.quote(str(env)))
            self.assertEqual(step, want)
            argv = _commands(step)[0]
            self.assertEqual(argv[0], "python3")
            self.assertTrue(Path(argv[1]).is_absolute() and Path(argv[1]).is_file(), argv[1])
            self.assertEqual(argv[2:], ["read", ROOM, "--limit", "30"])
            self.assertIn(shlex.quote(str(env)), step)
            self.assertTrue(env.is_file())

    def test_a_path_with_a_space_stays_one_argument(self):
        for render in self.each():
            step = render(ROOM, LANE, TID, "", "/a b/room_ops.py", "/a b/channel-env.sh")[2]
            self.assertEqual(_commands(step)[0][1], "/a b/room_ops.py")
            self.assertIn("\"$(bash '/a b/channel-env.sh' ag2space --room '!room:s.space')\"", step)

    def test_no_script_names_no_command(self):
        for render in self.each():
            lines = render(ROOM, LANE, TID)
            text = "\n".join(lines)
            for gone in ("room_ops.py", "channel-env.sh", "skills/", "scripts/", "python3", "bash "):
                self.assertNotIn(gone, text)
            step = lines[2]
            self.assertTrue(step.startswith("1. CONTEXT-FIRST (unconditional): before interpreting this "
                                            "message, reconstruct the room thread with the room-read tool"))
            self.assertIn("answering without room history", step)
            self.assertIn("NOT from memory", step)
            self.assertEqual(lines[3], PINNED_PRELUDE[3])

    def test_a_read_script_alone_names_no_env_fallback(self):
        for render in self.each():
            step = render(ROOM, LANE, TID, "", "/x/room_ops.py")[2]
            self.assertIn("`python3 /x/room_ops.py read '!room:s.space' --limit 30` — and read it back", step)
            self.assertNotIn("channel env", step)

    def test_the_renderer_locates_no_script_itself(self):
        for rel in ("src/result_markers.py", "packages/ag2-sparrow/ag2_sparrow/result_markers.py"):
            src = (REPO / rel).read_text(encoding="utf-8")
            self.assertNotIn("agent-room-ops", src, rel)
            self.assertNotIn("channel-env.sh", src, rel)

    def test_the_checkout_loader_injects_absolute_paths_and_the_bridge_passes_them(self):
        loader = (REPO / "src" / "remote-gateway-bridge.py").read_text(encoding="utf-8")
        self.assertIn('_ROOM_READ_SCRIPT = _REPO / "skills" / "agent-room-ops" / "room_ops.py"', loader)
        self.assertIn('_CHANNEL_ENV_SCRIPT = _REPO / "scripts" / "channel-env.sh"', loader)
        self.assertLess(loader.index("_SUTANDO_ROOM_READ_SCRIPTS = "), loader.index("exec(compile("))
        bridge = (REPO / "packages" / "ag2-sparrow" / "ag2_sparrow"
                  / "remote_gateway_bridge.py").read_text(encoding="utf-8")
        self.assertIn('globals().get("_SUTANDO_ROOM_READ_SCRIPTS") or ("", "")', bridge)
        self.assertIn("ROOM_READ_SCRIPT, CHANNEL_ENV_SCRIPT))", bridge)
        self.assertNotIn("agent-room-ops", bridge)


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False, verbosity=1).result.wasSuccessful() else 1)
