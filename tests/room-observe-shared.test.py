#!/usr/bin/env python3
"""The packaged copies of room_observe and owner_notice work for a bridge that has no workspace: they keep to
the folders and the connection they are handed, and import none of the core's own modules. The suites of
src/room_observe.py and src/owner_notice.py run here once more on the packaged copies.

Run: python3 tests/room-observe-shared.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
from ag2_sparrow import owner_notice, room_observe  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


suite = _load("room_observe_suite", REPO / "tests" / "room-observe.test.py")
with mock.patch.dict(sys.modules, {"room_observe": room_observe, "owner_notice": owner_notice}):
    PACKAGED = _load("packaged_observe_state", REPO / "skills" / "room-observe" / "scripts" / "observe_state.py")


class PackagedQueue(suite.OwnerWatch):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(suite, "ws", PACKAGED)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_packaged_copy_is_what_runs(self):
        self.assertIs(suite.ws.report, room_observe.report)


class PackagedRules(suite.WhoIsMeant):
    def setUp(self):
        patch = mock.patch.object(suite, "ws", PACKAGED)
        patch.start()
        self.addCleanup(patch.stop)


CORE = ("workspace_default", "connections", "owner_room_access", "gateway_serving")

CHILD = '''
import json, sys
from pathlib import Path
class NoCore:
    def find_spec(self, name, *_a):
        if name.split(".")[-1] in %r:
            raise AssertionError("the package imported the core's " + name)
sys.meta_path.insert(0, NoCore())
sys.path.insert(0, %r)
from ag2_sparrow import outbox, owner_notice, room_observe
base = Path(sys.argv[1])
who = [("", "", "")]
home = owner_notice.Home(base / "s", base / "r", lambda: who[0])
item = {"event": "$m1", "reason": "ask_owner", "summary": "asks for you", "sender": "Sam", "link": "",
        "owner": "@robin:hs.example"}
batch, _ = room_observe.report(home, "!room:hs.example", item, 600, 1000.0)
out = [room_observe.deliver(home, batch["claim"], "One waits", 1000.0).split(":")[0], len(list((base / "r").glob("*.txt")))]
who[0] = ("@agent:hs.example", "@robin:hs.example", "!dm:hs.example")
out.append(room_observe.deliver(home, batch["claim"], "One waits", 1001.0).split(":")[0])
note, = (base / "r").glob("proactive-owner-notice-*.txt")
out.append(note.read_text())
note.unlink()
outbox.record_delivered(base / "r" / owner_notice.PROACTIVE_OUTBOX_DIRNAME, note.stem + "~1",
                        destination="!dm:hs.example", provider_ref="$e1")
room_observe.settle(home, None, 1002.0)
out.append(room_observe.deliver(home, batch["claim"], "One waits", 1003.0))
out.append(sorted(p.name for p in (base / "s").iterdir()))
print(json.dumps(out))
'''


class Packaged(unittest.TestCase):
    def test_a_note_from_a_bridge_with_no_workspace(self):
        with tempfile.TemporaryDirectory() as d:
            run = subprocess.run([sys.executable, "-c", CHILD % (CORE, str(REPO / "packages" / "ag2-sparrow")), d],
                                 capture_output=True, text=True, timeout=60, cwd=d, env=hermetic_env())
        self.assertEqual(run.returncode, 0, run.stderr[-800:])
        held, none, queued, text, after, state = json.loads(run.stdout)
        self.assertEqual((held, none), ("queued", 0), "no verified owner DM: nothing leaves, the batch stays")
        self.assertEqual((queued, text), ("queued", "[dm-only]\nOne waits\n- Sam: asks for you\n"))
        self.assertEqual(after, "unknown", "delivered, so the batch is over")
        self.assertEqual(state, ["owner-notices.json", "owner-notices.json.lock", "room-observe.json", "room-observe.json.lock"])


class PackagedNotice(unittest.TestCase):
    def test_the_owner_notice_suite_on_the_packaged_copy(self):
        checks = _load("owner_notice_suite", REPO / "tests" / "owner-notice-dm-only.test.py")
        said = io.StringIO()
        with mock.patch.object(checks, "owner_notice", owner_notice), contextlib.redirect_stdout(said):
            self.assertEqual(checks.main(), 0, said.getvalue()[-2000:])


if __name__ == "__main__":
    unittest.main()
