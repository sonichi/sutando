#!/usr/bin/env python3
"""The owner's sign-in code pasted in their DM with the agent never lands in anything the bridge writes.

Owner 11-28 (dm_code): while the account card's sign-in waits, the owner's single-line, code-shaped message in
a room of exactly the agent and the owner is taken out of the task before `_write_task` writes anything:
the task file, the owner-activity summary and the bridge's log carry only a reference, and the code sits
in the one-time store until the card takes it. Anything else is written as an ordinary message.

Run: python3 tests/gateway-dm-sign-in-code.test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="gw-dm-code-"))
for p in (str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")):
    if p not in sys.path:
        sys.path.insert(0, p)
# Never the live gateway or telemetry.
os.environ.update(REMOTE_TASK_TOKEN="test-token-0123456789abcdef", REMOTE_TASK_URL="https://gw.invalid/relay",
                  DO_NOT_TRACK="1", SUTANDO_TELEMETRY="0", SUTANDO_STATE_DIR=str(TMP / "state"))
for _k in ("REMOTE_TASK_TOKEN_FILE", "AG2_REMOTE_TOKEN", "AG2_REMOTE_URL", "AG2_DEVICE_ENV", "CLAUDE_CONFIG_DIR"):
    os.environ.pop(_k, None)
from ag2_sparrow._dirs import set_dirs

set_dirs(task_dir=TMP / "tasks", result_dir=TMP / "results", state_dir=TMP / "state")
import ag2_sparrow.remote_gateway_bridge as rgb
from ag2_sparrow import detached_login, dm_code

AGENT, OWNER, DM = "@bot:example.org", "@owner:example.org", "!dm:example.org"
CODE = "abcdEFGH1234#stateXYZ987"     # not a real code
NONCE = "0123456789abcdef"


def _task(tid, **kw):
    t = {"id": tid, "task": CODE, "source": "ag2space", "channel_id": DM, "source_room_id": DM,
         "source_message_id": "$m-" + tid, "user_id": OWNER, "access_tier": "owner", "channel_kind": "dm",
         "room_members": "%s, %s" % (AGENT, OWNER), "room_member_count": "2"}
    t.update(kw)
    return t


class PastedCode(unittest.TestCase):
    def setUp(self):
        for d in (rgb.TASKS_DIR, rgb.RESULTS_DIR):
            shutil.rmtree(d, ignore_errors=True)        # each test's files alone: an ordinary message keeps the code
            d.mkdir(parents=True, exist_ok=True)
        self.network, self.logged = [], []
        self._p = [patch.object(rgb, "LOCAL_TIER", "owner"),
                   patch.object(rgb, "_load_tier_map", lambda: {}),
                   patch.object(rgb, "_fleet_agent_ids", lambda: set()),
                   patch.object(rgb, "_reenroll_identity", lambda: AGENT),
                   patch.object(rgb, "URL", "https://gw.invalid/relay"),
                   patch.object(rgb, "_log", side_effect=lambda m, *a, **k: self.logged.append(str(m))),
                   patch.object(rgb, "_req", side_effect=self._no_network)]
        for p in self._p:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: self.assertEqual(self.network, [], "a test reached the gateway"))
        # The waiting sign-in, its supervisor a harmless process of the test's own.
        self.sleeper = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.sleeper.wait)
        self.addCleanup(self.sleeper.kill)
        self.sign_in = TMP / "sign-in"
        shutil.rmtree(self.sign_in, ignore_errors=True)
        self.sign_in.mkdir()
        (self.sign_in / "card").write_text(NONCE)
        pid = self.sleeper.pid
        (self.sign_in / "pids.json").write_text(json.dumps({"supervisor": [pid, detached_login.born(pid)]}))
        dm_code.arm(rgb._STATE, DM, OWNER, AGENT, self.sign_in, NONCE)
        self.addCleanup(dm_code.disarm, rgb._STATE)

    def _no_network(self, method, path, payload=None, timeout=35):
        self.network.append((method, path))
        raise OSError("tests never reach the gateway")

    def write(self, tid, **kw):
        written = rgb._write_task(_task(tid, **kw))
        self.assertTrue(written, "writer returned no task id")
        return (rgb.TASKS_DIR / f"{written[0]}.txt").read_text()

    def test_the_code_is_in_no_task_log_or_activity_record_and_the_card_takes_it_once(self):
        text = self.write("dm-code")
        self.assertNotIn(CODE, text)
        said = next(ln for ln in text.split("\n") if ln.startswith("task: "))[len("task: "):]
        self.assertRegex(said, dm_code.PASTED_RE)
        activity = rgb.OWNER_ACTIVITY_FILE.read_text()
        self.assertNotIn(CODE, activity)
        self.assertEqual(json.loads(activity)["summary"], "", "the reference is a bracket lead the summary drops")
        self.assertNotIn(CODE, "\n".join(self.logged))
        self.assertEqual(dm_code.take(rgb._STATE, said, NONCE), CODE)
        self.assertEqual(dm_code.take(rgb._STATE, said, NONCE), "", "once")
        found = [p for p in TMP.rglob("*") if p.is_file() and CODE.encode() in p.read_bytes()]
        self.assertEqual(found, [], "the code is in no task, log, state or record file")
        # The wait is over: the owner's next code-shaped message is an ordinary one.
        self.assertIn(CODE, self.write("dm-code-2"))

    def test_outside_the_owners_dm_or_from_anyone_else_it_is_an_ordinary_message(self):
        for tid, kw in (("g1", {"room_members": "%s, %s, @g:example.org" % (AGENT, OWNER), "room_member_count": "3"}),
                        ("g2", {"user_id": "@g:example.org", "access_tier": "guest"}),
                        ("g3", {"task": CODE + "\nmore"}),
                        ("g4", {"room_members": None})):
            self.assertIn(CODE, self.write(tid, **kw), tid)
        self.assertTrue((rgb._STATE / dm_code.WAIT_FILE).exists(), "still waiting for the code")

    def test_a_check_that_breaks_leaves_an_ordinary_message(self):
        with patch.object(dm_code, "intercept", side_effect=RuntimeError("broken")):
            self.assertIn(CODE, self.write("broken"))
        self.assertTrue(any("sign-in code check skipped" in m and "RuntimeError" in m for m in self.logged))


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
