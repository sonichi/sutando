#!/usr/bin/env python3
"""skills/owner-ask-gate: a result for the owner's DM must declare how it asks the owner for anything.

Covers the gate over task files, the marker line stripped from what is delivered, and the gate
declared by the manifest running through src/result_publish.py.

Run: python3 tests/owner-ask-gate.test.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "owner-ask-gate" / "scripts"
PUBLISH = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(SCRIPTS))

import owner_ask_gate as gate  # noqa: E402

import result_publish  # noqa: E402

OWNER_DM = "id: {tid}\nsource: ag2space\nchannel_id: !dm:hs\nchannel_kind: dm\naccess_tier: owner\ntask: hi\n"
ROOM = "id: {tid}\nsource: ag2space\nchannel_id: !room:hs\nchannel_kind: room\naccess_tier: team\ntask: hi\n"


class _Ws(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = Path(self._td.name)
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir()

    def tearDown(self):
        self._td.cleanup()

    def task(self, tid, template=OWNER_DM):
        (self.ws / "tasks" / f"{tid}.txt").write_text(template.format(tid=tid))
        return self.ws / "results" / f"{tid}.txt"

    def check(self, path, body):
        return gate.check(path, body, workspace=self.ws)


class Gate(_Ws):
    def test_an_owner_dm_result_without_the_line_is_refused_with_the_fix(self):
        refusal, body = self.check(self.task("task-1"), "Please type this to the other agent.\n")
        self.assertIn("task-1", refusal)
        self.assertIn("question card (room.question.ask)", refusal)
        self.assertIn("detect completion yourself", refusal)
        self.assertEqual(body, "Please type this to the other agent.\n")

    def test_each_accepted_value_passes_and_is_stripped(self):
        p = self.task("task-2")
        for line in ("none", "card q-123", "link", "none-possible the other app has no API"):
            with self.subTest(line=line):
                self.assertEqual(self.check(p, f"Report.\nowner-ask: {line}\n"), ("", "Report.\n"))

    def test_a_none_possible_reason_is_logged_not_refused(self):
        with mock.patch("sys.stderr") as err:
            refusal, _ = self.check(self.task("task-3"), "x\nowner-ask: none-possible no card here\n")
        self.assertEqual(refusal, "")
        self.assertIn("no card here", "".join(c.args[0] for c in err.write.call_args_list))

    def test_malformed_missing_or_repeated_lines_are_refused(self):
        p = self.task("task-4")
        for body in ("x\nowner-ask: maybe\n", "x\nowner-ask: card\n", "x\nowner-ask: none-possible\n",
                     "x\nowner-ask: none\nowner-ask: link\n", "x\nowner-ask: none\nowner-ask: nope\n"):
            with self.subTest(body=body):
                self.assertTrue(self.check(p, body)[0])

    def test_a_room_reply_to_another_person_is_untouched(self):
        p = self.task("task-5", ROOM)
        self.assertEqual(self.check(p, "Please type this.\n"), ("", "Please type this.\n"))
        self.assertEqual(self.check(p, "Hi.\nowner-ask: none\n"), ("", "Hi.\n"))

    def test_an_owner_task_outside_a_dm_or_a_team_dm_is_untouched(self):
        for tid, tpl in (("task-6", "id: {tid}\naccess_tier: owner\ntask: hi\n"),
                         ("task-7", "id: {tid}\nchannel_kind: dm\naccess_tier: team\ntask: hi\n"),
                         ("task-8", "id: {tid}\nchannel_kind: dm\nsource: cron\ntask: hi\n"),
                         ("task-9", "id: {tid}\nchannel_kind: dm\nhitl_click: true\ntask: hi\n")):
            with self.subTest(tid=tid):
                self.assertEqual(self.check(self.task(tid, tpl), "Hello.\n"), ("", "Hello.\n"))

    def test_a_non_task_result_a_mentions_you_false_task_and_an_unreadable_task_publish(self):
        self.assertEqual(self.check(self.ws / "results" / "proactive-1.txt", "x\n"), ("", "x\n"))
        p = self.task("task-15", "id: {tid}\nchannel_kind: dm\nmentions_you: false\ntask: hi\n")
        self.assertEqual(self.check(p, "x\n"), ("", "x\n"))
        with mock.patch.object(gate, "_task_headers", side_effect=OSError("gone")), \
                mock.patch("sys.stderr"):
            self.assertEqual(self.check(self.task("task-16"), "x\nowner-ask: none\n"), ("", "x\n"))

    def test_skip_markers_are_untouched(self):
        p = self.task("task-10")
        for body in ("[no-send]\n", "[REPLIED]\n", "[deduped: task-11]\n"):
            with self.subTest(body=body):
                self.assertEqual(self.check(p, body), ("", body))
        self.assertEqual(self.check(p, "[no-send]\nowner-ask: none\n"), ("", "[no-send]\n"))

    def test_only_a_whole_valid_line_is_stripped_elsewhere(self):
        p = self.task("task-12", ROOM)
        kept = "The owner-ask: none rule.\nowner-ask: maybe\n"
        self.assertEqual(self.check(p, kept), ("", kept))

    def test_a_missing_task_file_or_a_disabled_gate_publishes(self):
        self.assertEqual(self.check(self.ws / "results" / "task-nofile.txt", "x\n"), ("", "x\n"))
        with mock.patch.object(gate, "_config", side_effect=lambda k: "off" if k == "OWNER_ASK_GATE" else ""):
            self.assertEqual(self.check(self.task("task-13"), "x\nowner-ask: none\n"), ("", "x\n"))

    def test_a_kind_removed_from_the_accepted_list_is_refused(self):
        real = gate._config
        with mock.patch.object(gate, "_config",
                               side_effect=lambda k: "none card link" if k == "OWNER_ASK_ACCEPTED" else real(k)):
            self.assertIn("not accepted", self.check(self.task("task-14"), "x\nowner-ask: none-possible why\n")[0])
            self.assertEqual(self.check(self.task("task-14"), "x\nowner-ask: link\n"), ("", "x\n"))


class PublishThroughTheGate(_Ws):
    def publish(self, path, body):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws))
        return subprocess.run([sys.executable, str(PUBLISH), str(path)], input=body, text=True,
                              capture_output=True, env=env)

    def test_refused_then_published_with_the_lines_removed(self):
        path = self.task("task-20")
        proc = self.publish(path, "Done.\ncommitment: none\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertIn("owner-ask", proc.stderr)
        self.assertFalse(path.exists())
        proc = self.publish(path, "Done.\ncommitment: none\nowner-ask: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), "Done.\n")

    def test_the_gate_is_declared_by_the_manifest(self):
        names = [p.parent.parent.name for p in result_publish.result_gates()]
        self.assertIn("owner-ask-gate", names)

    def test_with_no_gate_the_body_is_published_as_written(self):
        body = "Please type this.\n"
        self.assertEqual(result_publish.apply_result_gates(self.task("task-21"), body, []), ("", body))


if __name__ == "__main__":
    unittest.main()
