#!/usr/bin/env python3
"""skills/owner-ask-gate: a result for the owner's DM must declare how it asks the owner for anything.

Covers the gate over task files, the marker line stripped from what is delivered, and the gate
declared by the manifest running through src/result_publish.py.

Run: python3 tests/owner-ask-gate.test.py
"""
from __future__ import annotations

import json
import os
import re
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
        on = mock.patch.dict(os.environ, {"OWNER_ASK_GATE": "on"})  # the shipped default is off
        on.start()
        self.addCleanup(on.stop)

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

    def test_a_passed_reply_names_the_senders_cards_that_were_open_when_the_owner_wrote(self):
        import pending_questions_reader as reader
        p = self.task("task-31", "timestamp: 2026-12-02T10:00:00Z\n" + OWNER_DM)
        at = 1796205600.0
        mine = [{"ask_id": "ask-old", "question": "Ship it?", "asked_at": at - 60, "pressed_at": None},
                {"ask_id": "ask-new", "question": "And this?", "asked_at": at + 60, "pressed_at": None}]
        for on, cards, body, names in (("on", mine, "Done.\nowner-ask: none\n", True), ("on", [], "Done.\nowner-ask: none\n", False),
                                       ("on", mine, "Done.\n", False), ("on", mine, "[no-send]\n", False),
                                       ("off", mine, "Done.\n", True)):
            with mock.patch.dict(os.environ, {"OWNER_ASK_GATE": on}), mock.patch.object(reader, "open_cards", return_value=cards), mock.patch("sys.stderr") as err:
                self.check(p, body)
            said = "".join(c.args[0] for c in err.write.call_args_list)
            self.assertEqual("resolve ask-old --answered --how chat" in said, names, body)
            self.assertNotIn("ask-new", said, "asked after the owner wrote, so not answered by it")

    def noted(self, tid, head, body, cards):
        import pending_questions_reader as reader
        p = self.task(tid, "timestamp: 2026-12-02T10:00:00Z\n" + head + OWNER_DM)
        with mock.patch.object(reader, "open_cards", return_value=cards), mock.patch("sys.stderr") as err:
            self.assertEqual(self.check(p, body)[0], "")
        return re.findall(r"(?:ack|resolve) (\S+)", "".join(c.args[0] for c in err.write.call_args_list))

    def test_a_pressed_card_nobody_picked_up_is_named_with_its_ack(self):
        at = 1796205600.0
        cards = [{"ask_id": a, "question": "?", "asked_at": 1.0, "pressed_at": t, "event_id": f"${a}"}
                 for a, t in (("words", None), ("before", at - 5), ("after", at + 5))]
        self.assertEqual(self.noted("task-41", "", "Done.\nowner-ask: none\n", cards), ["words", "before"],
                         "one pressed after the message has its own task still to come")
        self.assertEqual(self.noted("task-42", "hitl_click: true\nreply_to_event: $after\n", "[no-send]\n", cards), ["after"])

    def test_the_three_newest_cards_are_named(self):
        cards = [{"ask_id": f"a{n}", "question": "?", "asked_at": float(n), "pressed_at": None, "event_id": None}
                 for n in range(5)]
        self.assertEqual(self.noted("task-43", "", "Done.\nowner-ask: none\n", cards), ["a2", "a3", "a4"])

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
        self.assertEqual(self.check(self.ws / "results" / "notes-1.txt", "x\n"), ("", "x\n"))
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
        with mock.patch.dict(os.environ, {"OWNER_ASK_GATE": "off"}):
            self.assertEqual(self.check(self.task("task-13"), "x\nowner-ask: none\n"), ("", "x\n"))

    def test_a_kind_removed_from_the_accepted_list_is_refused(self):
        real = gate._config
        with mock.patch.object(gate, "_config",
                               side_effect=lambda k: "none card link" if k == "OWNER_ASK_ACCEPTED" else real(k)):
            self.assertIn("not accepted", self.check(self.task("task-14"), "x\nowner-ask: none-possible why\n")[0])
            self.assertEqual(self.check(self.task("task-14"), "x\nowner-ask: link\n"), ("", "x\n"))


class ProactiveGate(_Ws):
    def proactive(self, name="proactive-100.txt"):
        return self.ws / "results" / name

    def test_an_agent_result_to_the_owner_without_the_line_is_refused(self):
        refusal, _ = self.check(self.proactive(), "Please type this to the other agent.\n")
        self.assertIn("question card (room.question.ask)", refusal)

    def test_each_accepted_value_passes_and_is_stripped(self):
        for name in ("proactive-101.txt", "proactive-102.by-worker1.txt"):
            for line in ("none", "card q-1", "link", "none-possible no card here"):
                with self.subTest(name=name, line=line), mock.patch("sys.stderr"):
                    self.assertEqual(self.check(self.proactive(name), f"Update.\nowner-ask: {line}\n"),
                                     ("", "Update.\n"))

    def test_a_result_addressed_elsewhere_is_untouched(self):
        body = "Type this in the room.\n"
        for name, text in (("proactive-103.to-discord.txt", body),
                           ("proactive-about-task-9--104.txt", body),
                           ("proactive-105.txt", "[channel: !room:hs]\n" + body),
                           ("proactive-106.txt", "[thread: $root]\n" + body),
                           ("proactive-107.txt", "[no-send]\n" + body)):
            with self.subTest(name=name):
                self.assertEqual(self.check(self.proactive(name), text), ("", text))


class PublishThroughTheGate(_Ws):
    def declare(self, name, body, scope=None):
        d = self.ws / "skills" / name
        (d / "scripts").mkdir(parents=True)
        (d / "scripts" / "g.py").write_text(body)
        m = {"name": name, "result_gate": "scripts/g.py"}
        if scope:
            m["result_gate_results"] = scope
        (d / "manifest.json").write_text(json.dumps(m))

    def publish(self, path, body, *flags, switch="on"):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws))
        env.pop("OWNER_ASK_GATE", None)
        if switch:
            env["OWNER_ASK_GATE"] = switch
        return subprocess.run([sys.executable, str(PUBLISH), str(path), *flags], input=body, text=True,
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

    def test_after_an_upgrade_with_no_setting_changed_legacy_results_still_deliver(self):
        self.assertIn("owner-ask-gate", [p.parent.parent.name for p in result_publish.proactive_result_gates()])
        self.assertEqual(json.loads(gate.MANIFEST.read_text())["config"]["OWNER_ASK_GATE"], "off")
        reply, update = self.task("task-40"), self.ws / "results" / "proactive-40.txt"
        for path, body in ((reply, "Your report is ready.\ncommitment: none\n"), (update, "The build finished.\n")):
            with self.subTest(path=path.name):
                proc = self.publish(path, body, switch=None)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(path.read_text(), body.replace("commitment: none\n", ""))
        early = self.ws / "results" / "proactive-41.txt"
        self.assertEqual(self.publish(early, "Update.\nowner-ask: none\n", switch=None).returncode, 0)
        self.assertEqual(early.read_text(), "Update.\n", "the line is removed before the gate is on")

    def test_another_declared_gate_is_not_run_on_a_proactive_result(self):
        self.declare("other-gate", "def check(path, text):\n    return 'never', text\n")
        path = self.ws / "results" / "proactive-1.txt"
        proc = self.publish(path, "Update.\nowner-ask: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), "Update.\n")
        self.assertEqual(self.publish(self.task("task-30"), "x\n").returncode,
                         result_publish.EXIT_RESULT_GATE_REFUSED)

    def test_a_gate_that_errors_on_a_proactive_result_holds_it_like_a_task_result(self):
        self.declare("boom-gate", "def check(path, text):\n    raise RuntimeError('boom')\n", ["proactive"])
        path = self.ws / "results" / "proactive-2.txt"
        proc = self.publish(path, "Update.\nowner-ask: none\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_UNAVAILABLE, proc.stderr)
        self.assertFalse(path.exists())

    def test_a_proactive_gate_whose_script_is_gone_holds_it_and_others_do_not(self):
        half = self.ws / "skills" / "half"
        half.mkdir(parents=True)
        (half / "manifest.json").write_text(json.dumps(
            {"name": "half", "result_gate": "scripts/gone.py", "result_gate_results": ["proactive"]}))
        self.assertEqual(self.publish(self.ws / "results" / "proactive-3.txt", "x\nowner-ask: none\n").returncode,
                         result_publish.EXIT_RESULT_GATE_UNAVAILABLE)
        (half / "manifest.json").write_text(json.dumps({"name": "half", "result_gate": "scripts/gone.py"}))
        self.assertEqual(self.publish(self.ws / "results" / "proactive-3.txt", "x\nowner-ask: none\n").returncode, 0)

    def test_an_agent_proactive_result_to_the_owner_is_gated_through_the_cli(self):
        path = self.ws / "results" / "proactive-4.txt"
        proc = self.publish(path, "Forward this file to the room.\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertFalse(path.exists())
        for line in ("none", "card q-9", "link", "none-possible why"):
            self.assertEqual(self.publish(path, f"Update.\nowner-ask: {line}\n").returncode, 0)
            self.assertEqual(path.read_text(), "Update.\n")

    def test_a_machine_notice_publishes_unchanged_with_or_without_the_flag(self):
        path = self.ws / "results" / "proactive-5.txt"
        proc = self.publish(path, "The gateway bridge exited and was restarted.\n", "--machine-notice")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), "The gateway bridge exited and was restarted.\n")
        for name in ("proactive-quota-6.txt", "proactive-pending-q-7.txt", "proactive-standby-8.txt"):
            body = "A notice.\n"
            result_publish.publish_text(self.ws / "results" / name, body)
            self.assertEqual((self.ws / "results" / name).read_text(), body)

    def test_a_proactive_result_addressed_elsewhere_publishes_through_the_cli(self):
        for name in ("proactive-9.to-telegram.txt", "proactive-about-task-1--10.txt"):
            path = self.ws / "results" / name
            self.assertEqual(self.publish(path, "Type this.\n").returncode, 0)
            self.assertEqual(path.read_text(), "Type this.\n")

    def test_every_script_that_publishes_a_notice_through_the_cli_opts_out(self):
        for rel in ("src/notify.sh", "src/launchd/channel-bridge-wrapper.sh", "src/launchd/gateway-bridge-lib.sh",
                    "src/agent/codex/cli/task-notifier-supervisor.sh", "scripts/sync-workspace.sh",
                    "src/agent/claude/task-watch-mod/hooks/register.ts"):
            text = (REPO / rel).read_text().replace("\\\n", " ")
            calls = [ln for ln in text.splitlines() if "result_publish.py" in ln and "proactive-" in ln]
            if rel.endswith("register.ts"):
                calls = [ln for ln in text.splitlines() if ln.startswith("const PUBLISH_SH")]
            with self.subTest(script=rel):
                self.assertTrue(calls)
                for ln in calls:
                    self.assertIn("--machine-notice", ln)

    def test_the_gate_is_declared_by_the_manifest(self):
        names = [p.parent.parent.name for p in result_publish.result_gates()]
        self.assertIn("owner-ask-gate", names)

    def test_with_no_gate_the_body_is_published_as_written(self):
        body = "Please type this.\n"
        self.assertEqual(result_publish.apply_result_gates(self.task("task-21"), body, []), ("", body))


if __name__ == "__main__":
    unittest.main()
