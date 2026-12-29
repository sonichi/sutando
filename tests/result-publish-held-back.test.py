#!/usr/bin/env python3
"""result_publish.py tells the agent about a reply the bridge would hold back, instead of letting it look sent.

The bridge keeps such a reply for the owner's review and closes the task without a word, so the agent never hears.
The CLI asks the same check first: exit 4, nothing written, the kind of thing named and never its text.

Run: python3 tests/result-publish-held-back.test.py
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

_BOX = tempfile.TemporaryDirectory(prefix="publish-held-")
WS = Path(os.path.realpath(_BOX.name)) / "ws"
for _folder in ("tasks/archive/2026-12", "results", "state"):
    (WS / _folder).mkdir(parents=True)
isolate_os_environ(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(WS))

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))

import result_publish  # noqa: E402
from policy.egress import result as guard  # noqa: E402

sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import result_publish as vendored_publish  # noqa: E402
from ag2_sparrow import team_result_guard as vendored_guard  # noqa: E402

# The bridge imports the vendored copy, so what is decided in this process is checked on both.
MODULES = ((result_publish, guard), (vendored_publish, vendored_guard))

TARGET = WS / "results" / "task-1.txt"
PATH_LINE = "The report is at /Users/somebody/reports/q3.md, have a look."
OWNERS = f"{PATH_LINE}\ncommitment: none"
SECRET = "Use ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + " for it."
FILTER_OFF = "sensitive_data_filter: false\ncollaborator: true\n"


class HeldBack(unittest.TestCase):
    def setUp(self):
        for path in [*(WS / "results").iterdir(), *(WS / "tasks").rglob("*.txt")]:
            path.unlink()

    def task(self, tier="team", extra="", folder="tasks", source="ag2space"):
        (WS / folder / "task-1.txt").write_text(
            f"id: task-1\nsource: {source}\nchannel_id: !room:example.org\nchannel_kind: room\n"
            + (f"access_tier: {tier}\n" if tier else "") + extra + "task: where is the report\n")

    def publish(self, body, *flags):
        """(exit code, what it said, whether the result was written), through the real command line."""
        TARGET.unlink(missing_ok=True)
        done = subprocess.run([sys.executable, str(CLI), *flags, str(TARGET)], input=body, capture_output=True, text=True,
                              timeout=60, env=isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(WS)))
        return done.returncode, done.stderr, TARGET.exists()

    def test_a_reply_with_a_path_is_refused_and_the_path_is_not_repeated(self):
        for tier in ("team", "guest"):
            self.task(tier)
            code, said, written = self.publish(PATH_LINE)
            self.assertEqual((code, written), (4, False), said)
            self.assertIn("in a gateway room your owner then decides, elsewhere the reader sees only a notice", said)
            self.assertIn("it shows a full path or an error message from this computer", said)
            self.assertIn("pass --owner-review", said)
            self.assertNotIn("somebody", said)

    def test_a_secret_is_named_by_its_kind_alone(self):
        self.task()
        code, said, written = self.publish(SECRET)
        self.assertEqual((code, written), (4, False), said)
        self.assertIn("it has something that looks private (", said)
        self.assertNotIn("a1B2c3D4", said)

    def test_a_marker_that_moves_data_is_refused(self):
        self.task()
        (WS / "results" / "a.png").write_bytes(b"png")
        for body in ("[channel: !other:example.org]\nHello.", f"Here.\n[file: {WS / 'results' / 'a.png'}]\n"):
            code, said, written = self.publish(body)
            self.assertEqual((code, written), (4, False), said)
            self.assertIn("it attaches a file, or sends itself to another room", said)

    def test_the_reworded_reply_and_the_agents_own_choice_go_out(self):
        self.task()
        self.assertEqual(self.publish("The report is in the reports folder.")[0::2], (0, True))
        code, said, written = self.publish(PATH_LINE, "--owner-review")
        self.assertEqual((code, written, TARGET.read_text().strip()), (0, True, PATH_LINE), said)

    def test_what_the_bridge_sends_goes_out(self):
        for tier, extra, body in (("owner", "", OWNERS), ("", "", OWNERS), ("team", FILTER_OFF, PATH_LINE),
                                  ("team", "", f"[no-send] {PATH_LINE}"), ("team", "", "Just words.")):
            with self.subTest(tier=tier, extra=extra, body=body):
                self.task(tier, extra)
                code, said, written = self.publish(body)
                self.assertEqual((code, written), (0, True), said)

    def test_it_agrees_with_the_bridges_check(self):
        for tier in ("owner", "team", "guest", "somebody"):
            self.task(tier)
            for body in (PATH_LINE, SECRET, "[channel: !o:x.org]\nHi.", "Just words.", "[no-send] done"):
                for module, own in MODULES:
                    kind = own.classify_result_for_tier(body, own.resolve_access_tier(WS / "tasks" / "task-1.txt"), REPO).kind
                    self.assertEqual(bool(module.held_back(TARGET, body)), kind == own.VERDICT_LEAK, (tier, body))

    def test_a_file_in_the_tasks_own_folder_and_with_the_filter_off_is_the_bridges_to_decide(self):
        own = WS / "results" / "task-1" / "a.png"
        own.parent.mkdir(exist_ok=True)
        self.addCleanup(own.parent.rmdir)
        self.addCleanup(own.unlink)
        own.write_bytes(b"png")
        for module, _ in MODULES:
            self.task()
            self.assertEqual(module.held_back(TARGET, f"Here.\n[file: {own}]\n"), "")
            self.task(extra=FILTER_OFF)
            self.assertEqual(module.held_back(TARGET, "Here.\n[file: /elsewhere/a.png]\n"), "")

    def test_what_goes_to_the_owners_dm_instead_of_the_room_goes_out(self):
        for extra in ("owner_mentioned: true\n", "watch_mode: observe\n"):
            for body in (PATH_LINE, SECRET):
                with self.subTest(extra=extra, body=body):
                    self.task(extra=extra)
                    code, said, written = self.publish(body)
                    self.assertEqual((code, written), (0, True), said)
        for module, _ in MODULES:
            self.assertEqual(module.held_back(TARGET, PATH_LINE), "")
            self.task(extra="watch_mode: answer\n")          # answered in the room, so checked for the room
            self.assertTrue(module.held_back(TARGET, PATH_LINE))
            self.task(extra="watch_mode: observe\n")

    def test_a_discord_collaborators_file_is_the_bridges_to_decide_and_nothing_else_of_it(self):
        attached = "Here.\n[file: /elsewhere/a.png]\n"
        for source, extra, body, goes in (
                ("discord", "collaborator: true\n", attached, True),
                ("discord", "collaborator: true\n", f"{PATH_LINE}\n[file: /elsewhere/a.png]\n", False),
                ("discord", "collaborator: true\n", "[channel: 123]\nHello.", False),
                ("discord", "", attached, False),
                ("ag2space", "collaborator: true\n", attached, False)):
            with self.subTest(source=source, extra=extra, body=body):
                self.task(extra=extra, source=source)
                code, said, written = self.publish(body)
                self.assertEqual((code, written), (0, True) if goes else (4, False), said)
                for module, _ in MODULES:
                    self.assertEqual(module.held_back(TARGET, body) == "", goes)

    def test_an_archived_task_counts_and_a_missing_one_is_left_to_the_bridge(self):
        for module, _ in MODULES:
            self.assertEqual(module.held_back(TARGET, PATH_LINE), "")
            self.assertEqual(module.held_back(WS / "results" / "proactive-1.txt", PATH_LINE), "")
            self.task(folder="tasks/archive/2026-12")
            self.assertTrue(module.held_back(TARGET, PATH_LINE))
            (WS / "tasks/archive/2026-12/task-1.txt").unlink()

    def test_what_cannot_be_checked_here_goes_out(self):
        self.task()
        for module, own in MODULES:
            with mock.patch.object(own, "resolve_access_tier", return_value=own.TIER_UNREADABLE):
                self.assertEqual(module.held_back(TARGET, PATH_LINE), "")
            with mock.patch.object(own, "scan_team_result", side_effect=RuntimeError("no scanner")):
                self.assertEqual(module.held_back(TARGET, PATH_LINE), "")
            said = io.StringIO()
            with mock.patch("sys.stderr", said), mock.patch.object(module, "read_stdin", lambda: PATH_LINE), \
                    mock.patch.object(module, "held_back", side_effect=RuntimeError("x")):
                self.assertEqual(module.main(["result_publish.py", str(TARGET)]), 0)
            self.assertIn("held-back check not run (RuntimeError)", said.getvalue())
            TARGET.unlink()

    def test_both_copies_refuse_and_both_take_the_agents_own_choice(self):
        self.task()
        for module, _ in MODULES:
            said = io.StringIO()
            with mock.patch("sys.stderr", said), mock.patch.object(module, "read_stdin", lambda: PATH_LINE):
                self.assertEqual(module.main(["result_publish.py", str(TARGET)]), 4)
            self.assertFalse(TARGET.exists())
            with mock.patch.object(module, "read_stdin", lambda: PATH_LINE):
                self.assertEqual(module.main(["result_publish.py", "--owner-review", str(TARGET)]), 0)
            self.assertEqual(TARGET.read_text().strip(), PATH_LINE)
            TARGET.unlink()


if __name__ == "__main__":
    unittest.main()
