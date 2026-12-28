#!/usr/bin/env python3
"""The line about a message that was put together with another one and has no answer: every platform, for a person and
for an agent, with the task still open and already archived. It drives each bridge's own code up to its send.

Run: python3 tests/dedup-line-per-platform.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
import atexit
import contextlib
import importlib.util
import io
import itertools
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))


# Both helpers bring folders of their own; this one is for whatever reads the setting before them.
_CFG = tempfile.mkdtemp(prefix="ccd-line-per-platform-")
atexit.register(lambda: shutil.rmtree(_CFG, ignore_errors=True))
os.environ["CLAUDE_CONFIG_DIR"] = _CFG
os.environ["HOME"] = _CFG
_discord = Path(_CFG) / "channels" / "discord"
_discord.mkdir(parents=True, exist_ok=True)
(_discord / "access.json").write_text('{"allowFrom": []}')
_slack = Path(_CFG) / "channels" / "slack"
_slack.mkdir(parents=True, exist_ok=True)
(_slack / "access.json").write_text('{"allowFrom": []}')
_telegram = Path(_CFG) / "channels" / "telegram"
_telegram.mkdir(parents=True, exist_ok=True)
(_telegram / "access.json").write_text('{"allowFrom": []}')


def _helper(name):
    spec = importlib.util.spec_from_file_location(f"_{name.replace('-', '_')}", REPO / "tests" / f"{name}.test.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


G, H = _helper("gateway-dedup-recovery"), _helper("bridge-dedup-poll-loop")       # the second one's folders count
from dedup_recovery import NO_ANSWER_FOUND  # noqa: E402

ASKS, SAYS = NO_ANSWER_FOUND, NO_ANSWER_FOUND.partition(" Please")[0]
ANN, DOT = "user_id: @ann:x\n", "user_id: @dot.agent:x\n"


class Line(unittest.TestCase):
    def each(self, person, agent):
        """(who, archived, headers): the same asker writes twice; only the first line asks a person for anything."""
        for (who, headers), archived in itertools.product((("person", person), ("agent", agent)), (False, True)):
            with self.subTest(who=who, archived=archived), tempfile.TemporaryDirectory() as td:
                yield who, archived, headers, Path(td)

    def seed(self, mod, root, headers, archived):
        _results, tasks = H._seed(mod, str(root), "", f"{headers}{H.ORIG}".replace("task:", "dedup_requeue_count: 1\ntask:"))
        other = tasks / "task-second.txt"
        other.write_text((tasks / f"{H.TID}.txt").read_text().replace(H.TID, "task-second"))
        (mod.RESULTS_DIR / "task-second.txt").write_text(H.DEDUP)
        mod.ARCHIVE_TASKS_DIR = tasks / "archive"
        if archived:
            (tasks / "archive").mkdir()
            for task in (tasks / f"{H.TID}.txt", other):
                task.rename(tasks / "archive" / task.name)
        return H.TID, "task-second"

    def expect(self, who, got, placed, plain):
        want = [(ASKS, placed), (SAYS, placed)] if who == "person" else [(SAYS, plain)] * 2
        self.assertEqual(got, want)

    def test_discord(self):
        db, head = H._load("_line_discord", "discord-bridge.py"), "source_message_id: 42\nchannel_id: 4242\nuser_id: 7\n"
        chan = types.SimpleNamespace(id=4242)

        async def stop(_s):
            raise H._Stop()
        for who, archived, headers, root in self.each(head, head + "sender_kind: agent\n"):
            got = []

            async def reply(_post, _channel, words, message_id, got=got):
                got.append((words, message_id))
            for tid in self.seed(db, root, headers, archived):
                db._recovered_replies = {}
                db.pending_reply_anchors.clear()
                db.pending_replies.clear()
                db.pending_replies[tid] = chan
                with mock.patch.object(db, "client", types.SimpleNamespace(is_ready=lambda: False)), \
                        mock.patch.object(db.asyncio, "sleep", stop), mock.patch.object(db, "_as_a_reply", reply), \
                        mock.patch.object(db, "save_pending_replies", lambda *a, **k: None), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(H._Stop):
                    asyncio.run(db.poll_results())
            self.expect(who, got, 42, None)

    def test_slack_in_a_channel_and_in_a_direct_message(self):
        sl = H._load("_line_slack", "slack-bridge.py")
        for channel, thread in (("C1", "1.1"), ("D1", None)):
            head = f"channel_id: {channel}\nuser_id: U7\n"
            for who, archived, headers, root in self.each(head, head + "sender_kind: agent\n"):
                got = []
                with mock.patch.object(sl, "_send_reply", lambda c, t, words, **_k: got.append((words, (c, t))) or True), \
                        contextlib.redirect_stdout(io.StringIO()):
                    for tid in self.seed(sl, root, headers, archived):
                        self.assertEqual(sl._dedup_recover(tid, H.HOLDER, {"channel": channel, "thread_ts": thread}), "archive")
                self.expect(who, got, (channel, thread), (channel, thread))

    def test_telegram(self):
        tg = H._load("_line_telegram", "telegram-bridge.py")
        head = "source_message_id: 42\nchat_id: 5\nuser_id: 5\n"
        for who, archived, headers, root in self.each(head, head + "sender_kind: agent\n"):
            got = []
            with mock.patch.object(tg, "send_reply", lambda _c, words, **k: got.append((words, k.get("reply_to"))) or {"ok": True}), \
                    contextlib.redirect_stdout(io.StringIO()):
                for tid in self.seed(tg, root, headers, archived):
                    self.assertEqual(tg._dedup_recover(tid, H.HOLDER, "5"), (None, "archive"))
            self.expect(who, got, 42, 42)

    def space(self, room, person, agent):
        gw = G._GW if isinstance(G._GW, types.ModuleType) else G._GW[0]
        for who, archived, headers, root in self.each(person, agent):
            with G._Harness(gw, root) as h, contextlib.redirect_stdout(io.StringIO()):
                h.rooms = {H.TID: room, "task-second": room} if room else {}
                (gw.ARCHIVE_RESULTS_DIR / f"{H.HOLDER}-1.txt").write_text("")
                for tid in (H.TID, "task-second"):
                    task = (gw.TASKS_DIR / "archive" if archived else gw.TASKS_DIR) / f"{tid}.txt"
                    task.parent.mkdir(exist_ok=True)
                    task.write_text(f"id: {tid}\nsource: ag2space\n{headers}dedup_requeue_count: 1\ntask: hi\n")
                    (gw.RESULTS_DIR / f"{tid}.txt").write_text(H.DEDUP)
                    gw._post_ready_results({tid})
                # The result of the asker's own task: the server puts it under their message.
                got = [(p["payload"]["body"], p["payload"]["id"]) for p in h.posts if p["path"] == "/v1/results"]
            self.assertEqual([tid for _w, tid in got], [H.TID, "task-second"])
            self.expect(who, [(w, None) for w, _t in got], None, None)

    def test_s_space_written(self):
        self.space("!r:x", f"channel_id: !r:x\n{ANN}", f"channel_id: !r:x\n{DOT}")

    def test_s_space_relay_or_voice(self):
        account = "source_room_id: !r:x\nuser_id: @runs-for:x\n"
        self.space("", f"{account}asked_by: @ann:x\n", f"{account}asked_by: @dot.agent:x\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
