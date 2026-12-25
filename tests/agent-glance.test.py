#!/usr/bin/env python3
"""agent-glance: the record folded from Claude Code's hooks, the event built from it, and one answer's
way back to the hook that asked. tests/fixtures/agent-glance/*.jsonl are payloads recorded from a real
Claude Code 2.1.354 talking to a scripted model; ids and paths are the recording's own."""
import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "agent-glance"
FIXTURE = REPO / "tests" / "fixtures" / "agent-glance" / "claude-2.1.354.jsonl"
sys.path.insert(0, str(SKILL / "scripts"))

import glance
import glance_state as gs
import install_hooks

_spec = importlib.util.spec_from_file_location("glance_hook", SKILL / "hooks" / "glance_hook.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

RECORDED = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
ON = {"AGENT_GLANCE_ENABLED": "1", "AGENT_GLANCE_ANSWERS": "1"}
BASH = {"command": "npm run db:migrate", "description": "Apply pending migrations"}
ASK = {"questions": [
    {"question": "Which region?", "header": "Region", "multiSelect": False,
     "options": [{"label": "EU", "description": "Near the users"}, {"label": "US", "description": "Near the data"}]},
    {"question": "Which checks?", "header": "Checks", "multiSelect": True,
     "options": [{"label": "Lint", "description": ""}, {"label": "Tests", "description": ""}]}]}


def record(**more):
    return {**gs.new_record("s", 1.0), "claude": [2, 1, 354], "pid": os.getpid(), **more}


def pre(tool="Bash", given=BASH, call="t1", **more):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given, "tool_use_id": call, **more}


def request(tool="Bash", given=BASH, **more):
    return {"hook_event_name": "PermissionRequest", "tool_name": tool, "tool_input": given, **more}


def asked(tool="Bash", given=BASH, waiter=None, rec=None, call="t1", **more):
    rec = rec or record()
    gs.apply(rec, pre(tool, given, call, **more), 2.0)
    return rec, gs.ask(rec, request(tool, given, **more), 3.0, waiter=waiter or os.getpid())


def view(rec, screen=None):
    return gs.event(rec, read=lambda pane, styled=False: screen, sleep=lambda s: None)


class Bounds(unittest.TestCase):
    """The relay refuses an event over its bounds whole, so a question over them is shown as one that is too long."""

    def test_a_choice_over_the_relays_bounds_is_not_shown(self):
        def choice(options=2, parts=1, label="x", about="y"):
            return {"questions": [{"question": f"Which {p}?", "options": [
                {"label": f"{label}{n}", "description": about} for n in range(options)]} for p in range(parts)]}
        for given, why in ((choice(16), None), (choice(17), "too_long"), (choice(parts=4), None), (choice(parts=5), "too_long"),
                           (choice(label="x" * 2001), "too_long"), (choice(about="y" * 2001), "too_long"),
                           (choice(about=7), "not_readable")):
            question = view(asked("AskUserQuestion", given)[0])["question"]
            self.assertEqual((question["why_not"], bool(question["asks"])), (why, why is None))

    def test_a_subagent_whose_type_shows_nothing_has_no_name(self):
        rec, _ = asked(agent_id="a1", agent_type="\u200b")
        self.assertIsNone(view(rec)["question"]["from"])


class Recorded(unittest.TestCase):
    """Every state, from what the real CLI sent."""

    def test_the_session_tells_its_story(self):
        rec, story = record(), []
        for p in RECORDED:
            if p["hook_event_name"] == "PermissionRequest":
                gs.ask(rec, p, 1.0, waiter=os.getpid())
            else:
                gs.apply(rec, p, 1.0)
            e = view(rec)
            now = (e["state"], e["why"], (e["headline"] or {}).get("text", "")[:14])
            if not story or story[-1] != now:
                story.append(now)
        self.assertEqual(story, [
            ("ready", None, ""),
            ("working", None, "go-perm"),
            ("working", None, "Tests pass. Th"),
            ("needs_you", None, "Tests pass. Th"),
            ("working", None, "Tests pass. Th"),
            ("working", None, 'Got it: "done"'),
            ("ready", None, 'Got it: "done"'),
            ("working", None, "go-ask"),
            ("working", None, "The build is r"),
            ("needs_you", None, "The build is r"),
            ("working", None, "The build is r"),
            ("working", None, 'Got it: "Your '),
            ("ready", None, 'Got it: "Your '),
            ("working", None, "go-perm"),
            ("working", None, "Tests pass. Th"),
            ("needs_you", None, "Tests pass. Th"),
            ("stopped", "you", "Tests pass. Th"),
            ("working", None, "go-slow"),
            ("working", None, "Checking how s"),
            ("stopped", "you", "Checking how s"),
            ("offline", "ended", "Checking how s")])

    def test_the_questions_are_the_ones_asked(self):
        rec, seen = record(), []
        for p in RECORDED:
            if p["hook_event_name"] == "PermissionRequest":
                gs.ask(rec, p, 1.0, waiter=os.getpid())
                seen.append(view(rec)["question"])
            else:
                gs.apply(rec, p, 1.0)
        self.assertEqual([q["kind"] for q in seen], ["permission", "choice", "permission"])
        self.assertEqual(seen[0]["detail"], "touch migrated.txt && echo done")
        self.assertEqual(seen[1]["asks"][0]["text"], "Which region should I deploy to?")
        self.assertEqual([o["label"] for o in seen[1]["asks"][0]["options"]], ["Staging EU", "Staging US"])
        self.assertEqual(len({q["id"] for q in seen}), 3)


class Headline(unittest.TestCase):
    def test_first_paragraph_in_its_own_words(self):
        self.assertEqual(gs.headline("```\ncode\n```\n\nTests  pass.\nNext: deploy.\n\nMore.", "agent"),
                         {"text": "Tests pass. Next: deploy.", "by": "agent", "clipped": False})

    def test_long_text_is_cut_and_says_so(self):
        h = gs.headline("word " * 200, "agent")
        self.assertTrue(h["clipped"] and h["text"].endswith("…") and len(h["text"]) <= gs.HEADLINE_MAX)

    def test_batches_out_of_order_and_a_subagents_text(self):
        rec = record()
        said = {"hook_event_name": "MessageDisplay", "message_id": "m"}
        gs.apply(rec, {**said, "index": 1, "delta": "files.\n"}, 1)
        self.assertIsNone(rec["headline"])
        gs.apply(rec, {**said, "index": 0, "delta": "Reading the\n"}, 1)
        gs.apply(rec, {**said, "message_id": "n", "index": 0, "delta": "Other", "agent_id": "sub"}, 1)
        self.assertEqual(rec["headline"]["text"], "Reading the files.")

    def test_what_a_program_typed_is_not_the_owners(self):
        rec = record()
        for text in ("TASK_FILE: a.txt", "<task-notification>x"):
            gs.apply(rec, {"hook_event_name": "UserPromptSubmit", "prompt": text}, 1)
            self.assertIsNone(rec["headline"])


class States(unittest.TestCase):
    def test_background_agents_keep_it_working_but_a_server_does_not(self):
        for kind, state in (("subagent", "working"), ("shell", "ready"), ("monitor", "ready")):
            rec = record()
            gs.apply(rec, {"hook_event_name": "Stop", "last_assistant_message": "x",
                           "background_tasks": [{"type": kind}]}, 1)
            self.assertEqual(gs.state_of(rec), state)

    def test_an_error_ends_the_turn_and_is_named(self):
        rec = record(base="working")
        gs.apply(rec, {"hook_event_name": "StopFailure", "error": "rate_limit"}, 1)
        self.assertEqual((view(rec)["state"], view(rec)["why"]), ("stopped", "error:rate_limit"))

    def test_a_dialog_without_a_question_needs_the_terminal(self):
        rec = record(base="working")
        gs.apply(rec, {"hook_event_name": "Notification", "notification_type": "permission_prompt"}, 1)
        e = view(rec, "Allow network access?")
        self.assertEqual((e["state"], e["question"], e["lines"]), ("needs_you", None, ["Allow network access?"]))
        gs.apply(rec, pre(), 2)
        self.assertEqual(view(rec)["state"], "working")

    def test_idle_notification_is_not_a_question(self):
        rec = record()
        gs.apply(rec, {"hook_event_name": "Notification", "notification_type": "idle_prompt"}, 1)
        self.assertEqual(view(rec)["state"], "ready")

    def test_a_dead_process_is_offline_with_its_last_words(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        rec, _ = asked(rec=record(pid=gone.pid, headline={"text": "x", "by": "agent", "clipped": False}))
        e = view(rec, "never read")
        self.assertEqual((e["state"], e["lines"], e["question"], e["headline"]["text"]), ("offline", [], None, "x"))

    def test_compaction_does_not_end_a_turn(self):
        rec = record(base="working")
        gs.apply(rec, {"hook_event_name": "SessionStart", "source": "compact"}, 1)
        self.assertEqual(rec["base"], "working")

    def test_an_old_or_unknown_release_gets_lines_only(self):
        for release in ([2, 1, 334], None):
            rec, _ = asked(rec=record(claude=release))
            e = view(rec, "one\ntwo")
            self.assertEqual((e["state"], e["headline"], e["question"], e["lines"]), (None, None, None, ["one", "two"]))


class Lines(unittest.TestCase):
    def test_only_an_empty_input_box_is_left_out(self):
        rule = "─" * 20
        box = f"● Done\n{rule}\n❯ \n{rule}\n  ? for shortcuts"
        self.assertEqual(gs.last_lines(box), ["● Done"])
        self.assertIn("❯ half a thought", gs.last_lines(box.replace("❯ ", "❯ half a thought")))
        self.assertEqual(gs.last_lines(" Proceed?\n ❯ 1. Yes\n   2. No"), [" Proceed?", " ❯ 1. Yes", "   2. No"])
        self.assertEqual(len(gs.last_lines("x\n" * 99)), gs.LINES_MAX)


class Questions(unittest.TestCase):
    def test_nothing_is_shown_in_part(self):
        for given, why in (({"command": "x" * (gs.DETAIL_MAX + 1)}, "too_long"),
                           ({"command": "echo safe‮ evil"}, "hidden_characters"),
                           ({"command": "echo a\rrm b"}, "hidden_characters")):
            rec, _ = asked(given=given)
            q = view(rec)["question"]
            self.assertEqual((q["kind"], q["asks"], q["answerable"], q["why_not"]), (None, [], False, why))
        for tool, given in (("ExitPlanMode", {"plan": "1."}), ("AskUserQuestion", {"questions": "?"}),
                            ("AskUserQuestion", {"questions": [ASK["questions"][0]] * 2})):
            rec, _ = asked(tool, given)
            self.assertEqual(view(rec)["question"]["why_not"], "not_readable")

    def test_every_field_that_changes_the_command_is_shown(self):
        rec, _ = asked(given={**BASH, "dangerouslyDisableSandbox": True})
        self.assertIn("dangerouslyDisableSandbox", view(rec)["question"]["detail"])

    def test_answers_off_shows_the_question_only(self):
        rec = record()
        gs.ask(rec, request(), 1, waiter=None)
        q = view(rec)["question"]
        self.assertEqual((q["detail"], q["answerable"], q["why_not"]), (BASH["command"], False, "answers_off"))
        self.assertEqual(gs.answer(rec, q["id"], [["allow"]], 2), "terminal")

    def test_a_waiter_that_died_cannot_be_answered(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        rec, q = asked(waiter=gone.pid)
        self.assertEqual(view(rec)["question"]["why_not"], "not_waiting")
        self.assertEqual(gs.answer(rec, q["id"], [["allow"]], 2), "terminal")

    def test_only_offered_picks(self):
        rec, q = asked("AskUserQuestion", ASK)
        for bad in ([["1"]], [["1"], []], [["1", "2"], ["1"]], [["3"], ["1"]], [["1"], ["1", "1"]], "1", [[1], ["1"]]):
            self.assertEqual(gs.answer(rec, q["id"], bad, 2), "invalid", bad)
        self.assertIsNone(q["given"])

    def test_decisions_are_the_documented_ones(self):
        rec, q = asked("AskUserQuestion", ASK)
        self.assertEqual(gs.decision(q, [["2"], ["1", "2"]], ASK), {"behavior": "allow", "updatedInput": {
            **ASK, "answers": {"Which region?": "US", "Which checks?": "Lint, Tests"}}})
        rec, q = asked()
        self.assertEqual(gs.decision(q, [["allow"]], BASH), {"behavior": "allow"})
        self.assertEqual(gs.decision(q, [["deny"]], BASH)["behavior"], "deny")

    def test_a_late_answer_never_reaches_the_next_question(self):
        rec, first = asked()
        gs.apply(rec, {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]}, 4)
        rec, second = asked(rec=rec, call="t2")  # the very same command again
        self.assertEqual(gs.answer(rec, first["id"], [["allow"]], 5), "gone")
        self.assertIsNone(second["given"])
        self.assertIsNone(gs.take(rec, second["id"]))

    def test_first_answer_wins_and_a_retry_is_the_same_answer(self):
        rec, q = asked()
        self.assertEqual(gs.answer(rec, q["id"], [["allow"]], 2), "sent")
        self.assertEqual(gs.answer(rec, q["id"], [["allow"]], 3), "sent")
        self.assertEqual(gs.answer(rec, q["id"], [["deny"]], 3), "answered")
        self.assertEqual(gs.take(rec, q["id"]), [["allow"]])
        self.assertIsNone(gs.take(rec, q["id"]))
        self.assertFalse(gs.withdraw(rec, q["id"]))

    def ruled(self, picks, *events, tool="Bash", given=BASH, handed=True):
        rec, q = asked(tool, given)
        gs.answer(rec, q["id"], picks, 2)
        if handed:
            gs.take(rec, q["id"])
        for e in events:
            gs.apply(rec, e, 3)
        self.assertEqual(rec["questions"], [])
        return rec["answer"]["state"], gs.answer(rec, q["id"], picks, 9)

    def test_an_answer_is_confirmed_by_what_happened(self):
        batch = {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]}
        denied = {"hook_event_name": "Interrupt", "source": "system", "reason": "permission_denied"}
        esc = {"hook_event_name": "Interrupt", "source": "user", "reason": "stop"}
        self.assertEqual(self.ruled([["allow"]], batch), ("applied", "applied"))
        self.assertEqual(self.ruled([["deny"]], denied), ("applied", "applied"))
        self.assertEqual(self.ruled([["deny"]], batch)[0], "not_applied")
        self.assertEqual(self.ruled([["allow"]], denied)[0], "not_applied")
        self.assertEqual(self.ruled([["allow"]], batch, handed=False)[0], "not_applied")
        self.assertEqual(self.ruled([["allow"]], esc)[0], "sent")

    def test_a_choice_is_compared_with_the_answer_the_agent_got(self):
        def post(got):
            return {"hook_event_name": "PostToolUse", "tool_use_id": "t1", "tool_response": {"answers": got}}
        picks = [["1"], ["2", "1"]]
        same = {"Which region?": "EU", "Which checks?": "Lint, Tests"}
        self.assertEqual(self.ruled(picks, post(same), tool="AskUserQuestion", given=ASK)[0], "applied")
        self.assertEqual(self.ruled(picks, post({**same, "Which region?": "US"}), tool="AskUserQuestion", given=ASK)[0],
                         "not_applied")

    def test_each_level_of_evidence_is_exactly_one_state(self):
        named = {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]}
        other = {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t0"}]}
        stale = {"hook_event_name": "PostToolUse", "tool_use_id": "t0", "tool_response": {"stdout": "done"}}
        denied = {"hook_event_name": "Interrupt", "source": "system", "reason": "permission_denied"}
        ended = {"hook_event_name": "Stop", "last_assistant_message": "Done."}
        for picks, events, handed, state in (
                ([["allow"]], [], False, "sent"),
                ([["allow"]], [], True, "sent"),
                ([["allow"]], [other], True, "sent"),
                ([["allow"]], [stale, ended], True, "sent"),
                ([["allow"]], [ended], True, "sent"),
                ([["deny"]], [ended], True, "sent"),
                ([["deny"]], [other], True, "sent"),
                ([["allow"]], [named], True, "applied"),
                ([["deny"]], [denied], True, "applied"),
                ([["deny"]], [named], True, "not_applied"),
                ([["allow"]], [denied], True, "not_applied"),
                ([["allow"]], [named], False, "not_applied"),
                ([["deny"]], [denied], False, "not_applied")):
            rec, q = asked()
            self.assertEqual(gs.answer(rec, q["id"], picks, 2), "sent")
            if handed:
                gs.take(rec, q["id"])
            for e in events:
                gs.apply(rec, e, 3)
            said = view(rec)["answer"]["state"]
            self.assertEqual(said, state, (picks, [e["hook_event_name"] for e in events], handed))
            self.assertIn(said, gs.SAID)
        self.assertNotIn("received", gs.SAID["sent"] + gs.SAID["applied"])
        self.assertIn("not confirmed", gs.SAID["sent"])

    def test_a_choice_is_confirmed_only_by_its_own_answers(self):
        picks, same = [["1"], ["2", "1"]], {"Which region?": "EU", "Which checks?": "Lint, Tests"}
        post = {"hook_event_name": "PostToolUse", "tool_use_id": "t1"}
        batch = {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1", "tool_response": "answered"}]}
        for event, state in (({**post, "tool_response": {"answers": same}}, "applied"),
                             ({**post, "tool_response": {}}, "sent"),
                             (post, "sent"),
                             ({**post, "tool_use_id": "t0", "tool_response": {"answers": same}}, "sent"),
                             (batch, "sent")):
            rec, q = asked("AskUserQuestion", ASK)
            gs.answer(rec, q["id"], picks, 2)
            gs.take(rec, q["id"])
            gs.apply(rec, event, 3)
            gs.apply(rec, {"hook_event_name": "Stop"}, 4)
            self.assertEqual((rec["answer"]["state"], rec["questions"]), (state, []), event)

    def test_a_denial_that_names_no_call_confirms_nothing_while_two_wait(self):
        rec, one = asked()
        rec, two = asked(rec=rec, call="t2", given={"command": "ls"})
        gs.answer(rec, one["id"], [["deny"]], 4)
        gs.take(rec, one["id"])
        gs.apply(rec, {"hook_event_name": "Interrupt", "source": "user", "reason": "permission_denied"}, 5)
        self.assertEqual((rec["answer"]["state"], rec["questions"]), ("sent", []))

    def test_a_subagents_question_outlives_the_main_turn(self):
        rec, _ = asked(agent_id="sub", agent_type="Explore")
        gs.apply(rec, {"hook_event_name": "Stop", "last_assistant_message": "Waiting."}, 4)
        self.assertEqual((view(rec)["state"], view(rec)["question"]["from"]), ("needs_you", "Explore"))
        self.assertEqual((view(rec)["question"]["answerable"], view(rec)["question"]["why_not"]), (False, "subagent"))
        gs.apply(rec, {"hook_event_name": "SubagentStop", "agent_id": "sub"}, 5)
        self.assertEqual(view(rec)["state"], "ready")

    def test_two_at_once_are_told_apart(self):
        rec, one = asked()
        rec, two = asked(rec=rec, call="t2", agent_id="sub")
        self.assertEqual((view(rec)["waiting"], view(rec)["question"]["id"]), (2, one["id"]))
        gs.apply(rec, {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]}, 4)
        self.assertEqual([q["id"] for q in rec["questions"]], [two["id"]])

    def test_a_subagent_cannot_confirm_a_main_answer_with_the_same_call_id(self):
        for event in ({"hook_event_name": "PostToolUse", "tool_use_id": "t1"},
                      {"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]}):
            with self.subTest(event=event):
                rec, q = asked()
                gs.answer(rec, q["id"], [["allow"]], 3)
                gs.take(rec, q["id"])
                asked(rec=rec, call="t1", agent_id="sub")
                gs.apply(rec, {**event, "agent_id": "sub"}, 4)
                self.assertEqual(rec["answer"]["state"], "sent")
                self.assertEqual(rec["questions"], [q])
                self.assertEqual([c["agent"] for c in rec["calls"]], [None])
                gs.apply(rec, event, 5)
                self.assertEqual(rec["answer"]["state"], "applied")

    def test_identical_calls_need_an_unambiguous_match_to_confirm_an_answer(self):
        for request_id in (None, "t2", "absent"):
            with self.subTest(request_id=request_id):
                rec = record()
                for call in ("t1", "t2"):
                    gs.apply(rec, pre(call=call), 2)
                req = request() if request_id is None else request(tool_use_id=request_id)
                q = gs.ask(rec, req, 3, waiter=os.getpid())
                gs.answer(rec, q["id"], [["allow"]], 4)
                gs.take(rec, q["id"])
                gs.apply(rec, {"hook_event_name": "PostToolUse", "tool_use_id": "t1"}, 5)
                self.assertEqual(rec["answer"]["state"], "sent")
                gs.apply(rec, {"hook_event_name": "PostToolUse", "tool_use_id": "t2"}, 6)
                self.assertEqual(rec["answer"]["state"], "applied" if request_id == "t2" else "sent")


class DialogGone(unittest.TestCase):
    RUNNING = "● Bash(sleep 9)\n✶ Migrating… (4s · esc to interrupt)\n" + "─" * 30 + "\n❯ \n" + "─" * 30 + "\n  esc to interrupt"
    DIALOG = "─" * 30 + "\n Bash command\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n esc to cancel"

    def seen(self, *screens):
        left = list(screens)
        return gs.dialog_gone(["s", "%0"], read=lambda pane, styled: left.pop(0), sleep=lambda s: None)

    def test_only_two_sightings_of_a_running_turn_withdraw(self):
        self.assertTrue(self.seen(self.RUNNING, self.RUNNING))
        for screens in ((self.DIALOG,), (self.RUNNING, self.DIALOG), (None,), ("",), ("something new",)):
            self.assertFalse(self.seen(*screens), screens)


    def test_a_question_nobody_waits_for_goes_once_a_turn_runs(self):
        for waiter, state in ((None, "working"), (os.getpid(), "needs_you")):
            rec = record(pane=["s", "%0"])
            gs.ask(rec, request(), 1, waiter=waiter)
            self.assertEqual(view(rec, self.RUNNING)["state"], state)


class OnDisk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.root = gs.directory(self.ws)
        saved = {k: os.environ.get(k) for k in ON}
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.update({k: v}) for k, v in saved.items()])
        os.environ.update(ON)

    def env(self, **more):
        return {**os.environ, "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws), "CLAUDE_PID": str(os.getpid()),
                "AI_AGENT": "claude-code_2-1-354_harness", "CLAUDE_CODE_ENTRYPOINT": "cli", "TMUX": "", **ON, **more}

    def start(self, payload, **more):
        p = subprocess.Popen([sys.executable, str(SKILL / "hooks" / "glance_hook.py")], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(**more))
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close(), p.stderr.close()))
        p.stdin.write(payload if isinstance(payload, str) else json.dumps({"session_id": "s", **payload}))
        p.stdin.close()
        return p

    def run_hook(self, payload, **more):
        p = self.start(payload, **more)
        self.assertEqual(p.wait(20), 0)
        return p.stdout.read(), p.stderr.read()

    def question(self):
        until = time.monotonic() + 20
        while time.monotonic() < until:
            rec = gs.load(gs.record_path(self.root, "s"))
            if rec and rec["questions"]:
                return rec["questions"][0]["id"]
            time.sleep(0.05)
        self.fail("no question")

    def test_an_answer_reaches_the_waiting_hook_and_is_confirmed(self):
        self.run_hook(pre())
        waiting = self.start(request())
        ident = self.question()
        self.assertEqual(glance.answer(self.root, ident, [["allow"]], wait_s=0), "sent")
        self.assertEqual(waiting.wait(20), 0)
        self.assertEqual(json.loads(waiting.stdout.read()), {"hookSpecificOutput": {
            "hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}})
        self.run_hook({"hook_event_name": "PostToolBatch", "tool_calls": [{"tool_use_id": "t1"}]})
        self.assertEqual(glance.answer(self.root, ident, [["allow"]]), "applied")
        self.assertEqual(glance.answer(self.root, ident, [["deny"]]), "gone")

    def test_settled_in_the_terminal_the_hook_leaves_without_a_word(self):
        self.run_hook(pre())
        waiting = self.start(request())
        ident = self.question()
        self.run_hook({"hook_event_name": "Interrupt", "source": "user", "reason": "permission_denied"})
        self.assertEqual((waiting.wait(20), waiting.stdout.read()), (0, ""))
        self.assertEqual(glance.answer(self.root, ident, [["allow"]]), "gone")

    def test_a_tap_after_yes_in_the_terminal_is_refused(self):
        rec, q = asked(rec=record(pane=["s", "%0"]))
        path = gs.record_path(self.root, "s")
        gs.update(path, lambda r: r.update(rec), session="s")
        self.assertEqual(glance.answer(self.root, q["id"], [["deny"]], gone=lambda pane: True), "gone")
        self.assertEqual(gs.load(path)["questions"], [])

    def test_answers_switched_off_midway_refuse(self):
        os.environ["AGENT_GLANCE_ANSWERS"] = "0"
        self.assertEqual(glance.answer(self.root, "q-x", [["allow"]]), "terminal")

    def test_an_agent_cannot_answer_for_the_owner(self):
        for inside in ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "x"}, {"CLAUDECODE": "", "CODEX_THREAD_ID": ""}):
            r = subprocess.run([sys.executable, str(SKILL / "scripts" / "glance.py"), "answer", "q-x", "allow"],
                               env=self.env(**inside), capture_output=True, text=True)
            self.assertEqual((r.returncode, "cannot answer for the owner" in r.stderr, "gone" in r.stdout),
                             (1, any(inside.values()), not any(inside.values())))

    def test_the_hook_never_waits_for_a_subagent(self):
        out, _ = self.run_hook(request(agent_id="sub", agent_type="Explore"))
        self.assertEqual((out, view(gs.load(gs.record_path(self.root, "s")))["question"]["why_not"]), ("", "subagent"))

    def test_off_or_headless_records_nothing(self):
        self.run_hook(pre(), AGENT_GLANCE_ENABLED="0")
        self.run_hook(pre(), CLAUDE_CODE_ENTRYPOINT="sdk-cli")
        self.assertFalse(self.root.exists())

    def test_broken_input_is_silent_and_quotes_nothing(self):
        out, err = self.run_hook('{"session_id": "private words')
        self.assertEqual((out, err), ("", "agent-glance: JSONDecodeError\n"))

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_the_record_is_this_users_alone(self):
        self.run_hook(pre())
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        for p in self.root.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)

    def test_a_new_session_replaces_the_one_in_its_process(self):
        self.run_hook(pre())
        self.run_hook({"session_id": "next", "hook_event_name": "SessionStart", "source": "clear"})
        self.run_hook({"hook_event_name": "MessageDisplay", "message_id": "m", "index": 0, "delta": "late"})
        self.assertEqual([p.name for p in self.root.glob("*.json")], [gs.record_path(self.root, "next").name])


class InProcess(unittest.TestCase):
    """The hook, the command and the launch step called directly, on a throwaway folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.root = Path(tmp.name), Path(tmp.name) / "records"
        self.path = gs.record_path(self.root, "s")
        env = {**ON, "CLAUDE_PID": str(os.getpid()), "AI_AGENT": "claude-code_2-1-354_harness", "TMUX": "/sock,et,9,0",
               "TMUX_PANE": "%7", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDECODE": "", "CODEX_THREAD_ID": ""}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(gs, "directory", lambda: self.root)):
            p.start()
            self.addCleanup(p.stop)

    def hook(self, payload):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "s", **payload}))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(hook.main(), 0)
        return out.getvalue()

    def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return glance.main(list(argv)), out.getvalue()

    def test_the_process_and_its_pane_are_read_from_the_hooks_environment(self):
        self.assertEqual(hook.about_process(), {"claude": [2, 1, 354], "pid": os.getpid(), "pane": ["/sock,et", "%7"]})
        self.assertEqual(hook.about_process({}), {"claude": None, "pid": os.getppid(), "pane": None})

    def test_the_hook_prints_the_owners_decision_and_nothing_else(self):
        self.assertEqual(self.hook(pre()), "")
        with mock.patch.object(hook, "wait", lambda path, ident, pane: [["deny"]]):
            said = json.loads(self.hook(request()))["hookSpecificOutput"]["decision"]
        self.assertEqual((said["behavior"], said["interrupt"]), ("deny", True))
        with mock.patch.object(hook, "wait", lambda path, ident, pane: None):
            self.assertEqual(self.hook(request()), "")
        self.assertEqual(self.hook({"session_id": ""}), "")

    def test_waiting_ends_for_each_reason(self):
        def waits(**more):
            q = gs.update(self.path, lambda r: gs.ask(r, request(), 1, waiter=os.getpid()), session="s")
            ticks = iter(range(99))
            args = {"clock": lambda: next(ticks), "sleep": lambda s: None, "gone": lambda pane: False, **more}
            return q["id"], lambda: hook.wait(self.path, q["id"], ["s", "%0"], **args)
        ident, wait = waits(sleep=lambda s: gs.update(self.path, lambda r: gs.answer(r, ident, [["allow"]], 2)))
        self.assertEqual(wait(), [["allow"]])
        _, wait = waits(gone=lambda pane: True)
        self.assertIsNone(wait())
        self.assertEqual(len(gs.load(self.path)["questions"]), 1)  # the answered one, not yet ruled
        parents = iter([1, 1, 2])
        self.assertIsNone(waits(parent=lambda: next(parents))[1]())
        ident, wait = waits(sleep=lambda s: gs.update(self.path, lambda r: r["questions"].clear()))
        self.assertIsNone(wait())
        _, wait = waits()
        with mock.patch.dict(os.environ, {"AGENT_GLANCE_ANSWERS": "0"}):
            self.assertIsNone(wait())

    def test_a_new_session_tidies_up(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        now = time.time()
        for name, rec in {"same process": {"pid": os.getpid()}, "same pane, ended": {"pid": gone.pid, "pane": ["/sock,et", "%7"]},
                          "ended long ago": {"pid": gone.pid, "updated": 1.0}, "ended just now": {"pid": gone.pid, "updated": now},
                          "running elsewhere": {"pid": os.getppid(), "updated": 1.0}}.items():
            self.root.mkdir(exist_ok=True)
            gs.record_path(self.root, name).write_text(json.dumps({**gs.new_record(name, now), **rec}))
        gs.record_path(self.root, "broken").write_text("{")
        self.hook({"hook_event_name": "SessionStart", "source": "startup"})
        left = {(gs.load(p) or {}).get("session") for p in self.root.glob("*.json")}
        self.assertEqual(left, {"s", "ended just now", "running elsewhere", None})
        self.assertIsNone(gs.update(self.root / "none.json", lambda r: r))

    def test_the_command(self):
        self.hook(pre())
        with mock.patch.object(gs, "capture", lambda pane, styled=False: "one\ntwo"):
            code, out = self.command("show")
            self.assertEqual((code, [e["state"] for e in json.loads(out)]), (0, ["working"]))
            self.assertEqual(json.loads(self.command("show", "--agent", "a-other")[1]), [])
            raw = json.loads(self.command("show", "--socket", "x", "--pane", "%1")[1])[0]
        self.assertEqual((raw["state"], raw["why"], raw["lines"]), (None, "no_hooks", ["one", "two"]))
        self.assertEqual(self.command("answer", "q-x", "allow")[0], 1)
        with mock.patch.object(glance, "answer", lambda root, q, picks: {"1": "applied", "2": "sent"}[picks[0][0]]):
            self.assertEqual([self.command("answer", "q", n)[0] for n in "12"], [0, 3])
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("cannot answer for the owner", self.command("answer", "q", "1")[1])
        with mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "0"}):
            self.assertEqual(self.command("show")[0], 1)

    def test_an_answer_is_followed_until_it_lands(self):
        for change, said in ((lambda r: r["answer"].update(state="applied"), "applied"),
                             (lambda r: r.update(answer=None), "sent")):
            q = gs.update(self.path, lambda r: (r["questions"].clear(), gs.ask(r, request(), 1, waiter=os.getpid()))[1],
                          session="s")
            self.assertEqual(glance.answer(self.root, q["id"], [["allow"]], gone=lambda pane: False,
                                           sleep=lambda s, change=change: gs.update(self.path, change)), said)

    def test_the_launch_step(self):
        config, out = self.tmp / "config", io.StringIO()
        with contextlib.redirect_stderr(out):
            install_hooks.main(["--config-dir", str(config)])
            self.hook(pre())
            with mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "0"}):
                install_hooks.main(["--config-dir", str(config)])
        self.assertEqual(out.getvalue(), "agent-glance: hooks installed\nagent-glance: hooks removed\n")
        self.assertEqual((json.loads((config / "settings.json").read_text()), list(self.root.glob("*"))), ({}, []))
        ours = install_hooks.entry("Stop")
        beside = {**ours, "hooks": [{"type": "command", "command": "mine"}, *ours["hooks"]]}
        self.assertEqual(install_hooks.without_ours([beside]), [{"hooks": [{"type": "command", "command": "mine"}]}])
        (config / "settings.json").write_text('{"hooks": []}')
        with self.assertRaises(ValueError):
            install_hooks.install(str(config), True)

    def test_a_pane_is_read_or_said_to_be_unreadable(self):
        def ran(code):
            return lambda argv, **kw: subprocess.CompletedProcess(argv, code, stdout="screen", stderr="")

        def hangs(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 2)
        self.assertEqual([gs.capture(["s", "%0"], run=r) for r in (ran(0), ran(1), hangs)], ["screen", None, None])
        self.assertIsNone(gs.capture(None))

    def test_odd_input(self):
        rec = record()
        gs.apply(rec, {"hook_event_name": "MessageDisplay", "message_id": "m", "delta": 5}, 1)
        gs.apply(rec, {"hook_event_name": "Elicitation"}, 1)
        self.assertEqual((rec["headline"], rec["terminal_wait"]), (None, True))
        blank = {"questions": [{"question": " ", "options": [{"label": "a"}, {"label": "b"}]}]}
        self.assertEqual(asked("AskUserQuestion", blank)[1]["why_not"], "not_readable")
        with mock.patch("os.kill", side_effect=PermissionError):
            self.assertTrue(gs.alive(1))


class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "settings.json"

    def test_on_then_off_gives_back_the_same_settings(self):
        mine = {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}], "PreCompact": []}}
        self.path.write_text(json.dumps(mine))
        self.assertEqual(install_hooks.install(str(self.path.parent), True), "installed")
        hooks = json.loads(self.path.read_text())["hooks"]
        self.assertEqual(hooks["Stop"][0], mine["hooks"]["Stop"][0])
        self.assertEqual(set(install_hooks.EVENTS) - set(hooks), set())
        self.assertTrue(hooks["MessageDisplay"][0]["hooks"][0]["async"])
        self.assertEqual(install_hooks.install(str(self.path.parent), True), "unchanged")
        self.assertEqual(install_hooks.install(str(self.path.parent), False), "removed")
        self.assertEqual(json.loads(self.path.read_text()), mine)

    def test_off_makes_no_file_and_a_broken_one_is_left(self):
        self.assertEqual(install_hooks.install(str(self.path.parent), False), "unchanged")
        self.assertFalse(self.path.exists())
        self.path.write_text("{broken")
        self.assertEqual(install_hooks.main(["--config-dir", str(self.path.parent)]), 0)
        self.assertEqual(self.path.read_text(), "{broken")

    def test_a_hook_added_while_ours_is_written_is_kept(self):
        theirs = {"hooks": [{"type": "command", "command": "theirs"}]}
        real, raced = install_hooks.entry, []

        def entry(name):  # runs after the settings were read and before they are written
            if not raced:
                raced.append(self.path.write_text(json.dumps({"model": "y", "hooks": {"PreCompact": [theirs]}})))
            return real(name)
        self.path.write_text(json.dumps({"model": "x"}))
        with mock.patch.object(install_hooks, "entry", entry):
            self.assertEqual(install_hooks.install(str(self.path.parent), True), "installed")
        now = json.loads(self.path.read_text())
        self.assertEqual((now["model"], now["hooks"]["PreCompact"]), ("y", [theirs]))
        self.assertEqual(set(install_hooks.EVENTS) - set(now["hooks"]), set())
        self.assertEqual(list(self.path.parent.glob(".settings.json.*")), [])

    def test_a_file_that_never_stops_changing_is_left_to_its_writer(self):
        real, writes = install_hooks.entry, []

        def entry(name):
            writes.append(self.path.write_text(json.dumps({"n": len(writes)})))
            return real(name)
        self.path.write_text("{}")
        with mock.patch.object(install_hooks, "entry", entry), self.assertRaises(OSError):
            install_hooks.install(str(self.path.parent), True)
        self.assertEqual(list(json.loads(self.path.read_text())), ["n"])
        self.path.write_text("[]")
        with self.assertRaises(ValueError):
            install_hooks.install(str(self.path.parent), True)

    def test_the_file_keeps_its_mode(self):
        self.path.write_text("{}")
        self.path.chmod(0o640)
        install_hooks.install(str(self.path.parent), True)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)

    def test_off_by_default(self):
        config = json.loads((SKILL / "manifest.json").read_text())["config"]
        self.assertEqual(config, {"AGENT_GLANCE_ENABLED": "0", "AGENT_GLANCE_ANSWERS": "0"})


if __name__ == "__main__":
    unittest.main()
