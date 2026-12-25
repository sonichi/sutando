#!/usr/bin/env python3
"""No bridge claims a proactive file about a message that was only read, whatever address it has.

The shared claim rules of the Discord, Slack and Telegram bridges, on one workspace: by file tag, by an address in
the body, and by the owner's last activity. The gateway's own part (it sets such a file aside) is in
tests/package-room-watch.test.py.

Run: python3 tests/watched-proactive-any-bridge.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import io
import json
import re
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

from _helpers import dark_folder

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

sys.path.insert(0, str(ROOT / "packages" / "ag2-sparrow"))

import proactive_routing  # noqa: E402
import watched_tasks  # noqa: E402

from ag2_sparrow import proactive_routing as packaged_routing  # noqa: E402
from ag2_sparrow import watched_tasks as packaged_tasks  # noqa: E402

ADDRESS = {"discord": "123456789012345678", "slack": "C0123456789", "telegram": "987654321"}
WATCHED, ORDINARY = "watch_mode: observe\n", ""


class AnyBridge(unittest.TestCase):
    pr, wt = proactive_routing, watched_tasks

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.state, self.tasks = self.ws / "state", self.ws / "tasks"
        self.state.mkdir()
        self.tasks.mkdir()
        self.activity = self.state / "last-owner-activity.json"

    def task(self, tid, facts="", where="."):
        path = self.tasks / where / f"{tid}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"id: {tid}\n{facts}task: hi\n")
        return path

    def mark(self, tid):
        path = self.wt.mark_path(self.state, tid)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
        return path

    def claimed(self, name, body, bridge):
        self.activity.write_text(json.dumps({"channel": bridge}))
        if bridge == "slack":       # as slack-bridge asks: the body first, then _slack_claims_name
            return self.pr.body_claimable_by(body, bridge) and self.pr.claims_unless_routed_elsewhere(name, self.activity, bridge, body=body)
        return self.pr.should_claim_proactive_peeked(name, body, self.activity, bridge)

    def routes(self, tid):
        """Each way a file about `tid` can be meant for a bridge."""
        for bridge, address in ADDRESS.items():
            yield bridge, self.pr.about_task_filename(tid, 1700, bridge), "words of the room"
            yield bridge, self.pr.about_task_filename(tid, 1700), "words of the room"
            yield bridge, self.pr.about_task_filename(tid, 1700), f"[channel: {address}]\nwords of the room"
            for form in ("owner-mention-{}", "result-{}-1784700000", "timeout-{}-1784700000", "note-{}"):
                yield bridge, f"proactive-{form.format(tid)}.txt", "words of the room"

    def test_a_file_about_a_watched_message_is_claimed_by_no_bridge(self):
        self.task("task-live", WATCHED)
        self.task("task-archived", WATCHED, "archive/2026-12")
        self.mark("task-gone")
        self.mark("task-beta~gone")
        self.mark("task-stripped")
        self.task("task-stripped")
        self.mark("task-unreadable")
        self.task("task-unreadable").chmod(0)
        self.task("task-dark", WATCHED).chmod(0)        # no mark and unreadable: cannot be told
        self.task("task-unknown", "watch_mode: later\n")
        for tid in ("task-live", "task-archived", "task-gone", "task-beta~gone", "task-stripped", "task-unreadable",
                    "task-dark", "task-unknown"):
            for bridge, name, body in self.routes(tid):
                with self.subTest(bridge=bridge, name=name, body=body):
                    self.assertFalse(self.claimed(name, body, bridge))

    def test_any_other_file_goes_as_before(self):
        self.task("task-live")
        self.mark("task-1")
        self.task("task-12").chmod(0)       # neither its mark nor its fault is another task's
        for tid in ("task-live", "task-gone", "task-1-2", "task-12-3", "task-123"):
            for bridge, name, body in self.routes(tid):
                if bridge == "telegram" and "channel:" in body:
                    continue
                with self.subTest(bridge=bridge, name=name, body=body):
                    self.assertTrue(self.claimed(name, body, bridge))
        for bridge in ADDRESS:
            self.assertTrue(self.claimed("proactive-1700.txt", "good morning", bridge))
            self.assertTrue(self.claimed(self.pr.proactive_filename(1700, bridge), "good morning", bridge))

    def test_an_owner_notice_is_its_own_bridges_alone(self):
        good = self.pr.owner_notice_filename("watched-1", "@a:x", "@o:x", "!r:x")
        for name in (good, good.replace(".to-ag2space", ""), good.replace("ag2space", "discord")):
            for bridge in ADDRESS:
                with self.subTest(bridge=bridge, name=name):
                    self.assertFalse(self.claimed(name, "hi", bridge))

    def test_while_a_folder_of_tasks_cannot_be_looked_into_only_what_names_no_task_is_claimed(self):
        """Discord, Slack, Telegram, and the command the voice agent asks."""
        self.task("task-live")
        self.task("task-old", where="archive/2026-12")
        for where, way in ((w, y) for w in (".", "archive", "archive/2026-12") for y in ("stand-in", *dark_folder.WAYS[1:2])):
            with self.subTest(folder=where, way=way), dark_folder.dark(self.tasks / where, way):
                for bridge, address in ADDRESS.items():
                    for tid in ("task-old", "task-never"):
                        self.assertFalse(self.claimed(self.pr.about_task_filename(tid, 1700, bridge), "words", bridge), (bridge, tid))
                    self.assertTrue(self.claimed(f"proactive-brief.to-{bridge}.txt", "words", bridge), bridge)
                self.assertIsNone(self.wt.withheld("task-old.txt", self.state, self.tasks, "voice"))
                self.assertIs(self.wt.withheld("proactive-brief.txt", self.state, self.tasks, "voice"), False)
        for bridge in ADDRESS:
            for tid in ("task-old", "task-never", "task-live"):
                self.assertTrue(self.claimed(self.pr.about_task_filename(tid, 1700, bridge), "words", bridge), "readable again")
        self.assertIs(self.wt.withheld("task-old.txt", self.state, self.tasks, "voice"), False)

    def test_while_a_task_file_moves_or_is_deleted_nobody_claims_what_is_about_it(self):
        real = Path.read_text
        for watched in (True, False):
            for bridge in (*ADDRESS, "voice"):
                with self.subTest(watched=watched, bridge=bridge):
                    path, left = self.task("task-moving", WATCHED if watched else ""), [1]
                    home = self.tasks / "archive" / "2026-12"
                    home.mkdir(parents=True, exist_ok=True)

                    def read(p, *a, **k):
                        if p == path and left[0]:                                       # noqa: B023
                            left[0] = 0                                                 # noqa: B023
                            p.replace(home / p.name) if watched else p.unlink()         # noqa: B023
                        return real(p, *a, **k)

                    def goes():
                        if bridge == "voice":                                           # noqa: B023
                            return self.wt.withheld("task-moving.txt", self.state, self.tasks, "voice") is False
                        return self.claimed(self.pr.about_task_filename("task-moving", 1700, bridge), "words", bridge)  # noqa: B023
                    with unittest.mock.patch.object(Path, "read_text", read):
                        self.assertFalse(goes())
                    self.assertEqual((left, goes()), ([0], not watched))
                    (home / path.name).unlink(missing_ok=True)

    def test_a_mark_that_cannot_be_looked_up_counts(self):
        self.mark("task-x").parent.chmod(0)
        self.addCleanup(lambda: (self.state / "watched-tasks").chmod(0o700))
        self.assertTrue(self.wt.only_read(self.state, self.tasks, "task-never-seen"))

    def test_the_command_the_voice_agent_asks(self):
        self.task("task-w", WATCHED)
        self.task("task-o")
        self.task("task-dark").chmod(0)
        self.mark("task-gone")
        self.mark("task-1")
        notice = self.pr.owner_notice_filename("watched-1", "@a:x", "@o:x", "!r:x")
        names = {self.pr.about_task_filename("task-w", 1): "yes", "task-w.txt": "yes", "task-gone.txt": "yes",
                 "task-dark.txt": "unknown", "task-o.txt": "no", "task-1-2.txt": "no", "proactive-1700.txt": "no",
                 notice: "yes", notice.replace(".to-ag2space", ""): "yes", "proactive-owner-notice-watched-1.txt": "yes",
                 "proactive-owner-notice-watched-1.to-ag2spac.txt": "yes"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.wt.main(["withheld", "--channel", "voice", "--state", str(self.state), "--tasks", str(self.tasks), *names])
        self.assertEqual(dict(zip(names, out.getvalue().split())), names)

    def test_every_bridge_asks_the_shared_rule_before_it_claims(self):
        """The rule, then the claim, in each bridge's own loop over proactive files."""
        for name, rule, claim in (("discord", r"and _discord_claims\(f\)", r"_proactive_fence\(\)\.claim\(f\)"),
                                  ("slack", r"if not _slack_claims_name\(f\.name, peek\)", r"claim_for_delivery\(f, owner_id\)"),
                                  ("telegram", r"if not should_claim_proactive_peeked\(", r"claim_for_delivery\(")):
            src = (ROOT / "src" / f"{name}-bridge.py").read_text()
            asked, claimed = re.search(rule, src), re.search(claim, src)
            self.assertTrue(asked and claimed and asked.start() < claimed.start(), name)


class PackagedCopy(AnyBridge):
    """The same rules as the ag2-sparrow package carries them."""
    pr, wt = packaged_routing, packaged_tasks


if __name__ == "__main__":
    unittest.main()
