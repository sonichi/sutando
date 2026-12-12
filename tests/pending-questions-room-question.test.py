#!/usr/bin/env python3
"""An owner question with choices, on a task from the owner's own AG2 Space DM served with turn
context, is a room question the asking agent posts, whichever agent it is.

- routing: the call names the task's own DM, task and generation, for the core and for a pool
  worker alike (a worker's question is never moved to the core's DM), and the asker is recorded;
- the call: Approve (the default) first, then the options, targeted at the owner who sent the task,
  answerable by targets only, placed on the asking message;
- the row is written as today, naming the request; `--asked` links the question id into it,
  `--not-asked` asks it as text in the same DM;
- an answer on the woken task (render_wake's line) closes the row; an expired one leaves it open;
- any other task (no turn context, a shared room, no task file, too many choices) keeps the card.
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
for p in (REPO / "src", REPO / "skills" / "pending-questions" / "scripts", REPO / "packages" / "ag2-sparrow"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import connections as C
import pending_questions_ask as pqa
import pending_questions_reader as reader
import pending_questions_room_db as room_db
import pending_questions_store as pqs
from ag2_sparrow import task_attempts

_spec = importlib.util.spec_from_file_location("ask_owner_cli_rq", REPO / "scripts" / "ask-owner.py")
ask_owner_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ask_owner_cli)

HOST = "test-host"
W = "7c700e11" + "0" * 24
WORKER_AGENT = "@helper:alpha-fixture.test"
OWNER = "@owner:alpha-fixture.test"
DM = "!owner-dm:alpha-fixture.test"
WORKER_DM = "!worker-dm:alpha-fixture.test"
MSG = "$asking-message"
TID = "task-abc123"


class FakeDb:
    """A DbClient over a dict, with the guarded write the store closes rows through."""

    def __init__(self):
        self.data = {}

    def add_row(self, schema, row, cells, body):
        self.data.setdefault(row, {"cells": dict(cells), "body": body})
        return {"created": True}

    def row(self, schema, row):
        return self.data.get(row)

    def rows(self, schema):
        return [{"id": k, **v} for k, v in self.data.items()]

    def set_cells(self, schema, row, cells):
        self.data[row]["cells"].update(cells)

    def set_body(self, schema, row, body):
        self.data[row]["body"] = body

    def guarded(self, schema, row, cells, expect):
        cur = (self.data.get(row) or {}).get("cells")
        if cur is None or any(cur.get(k) not in v for k, v in expect.items()):
            return {"written": False, "current": cur or {}}
        cur.update({k: v for k, v in cells.items()})
        return {"written": True}


def task_text(channel=DM, kind="dm", tier="owner", rule=True, tid=TID, gen="1", body="merge it?"):
    rule_line = (f"[rule] call `room.action.execute` with action `room.question.ask`, top-level `task_id` "
                 f"`{tid}`, and `arguments` `prompt`\n") if rule else ""
    return (f"id: task-local-1\nsource: ag2space\nchannel_id: {channel}\nchannel_kind: {kind}\n"
            f"access_tier: {tier}\ntask_id: {tid}\nexecution_generation: {gen}\nuser_id: {OWNER}\n"
            f"source_message_id: {MSG}\ntask: {body}\n{rule_line}")


class _Ws(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-room-question-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "workspace"
        for d in ("results", "state", "tasks", f"hosts/{HOST}"):
            (self.ws / d).mkdir(parents=True)
        for patcher in (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "config"),
                                                     "SUTANDO_HOST_LABEL": HOST}),
                        mock.patch("workspace_default.resolve_workspace", return_value=self.ws)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("SUTANDO_WORKER_ID", None)
        self.db = FakeDb()
        self.store = pqs.RoomDbStore(self.db, lock=self.ws / "state" / "pq-db.lock", link="https://db.example.test/pq")
        p = mock.patch.object(room_db, "room_store", return_value=(self.store, "the fixture room"))
        p.start()
        self.addCleanup(p.stop)

    def task(self, text=None, name="task-1.txt"):
        f = self.ws / "tasks" / name
        f.write_text(text if text is not None else task_text())
        return str(f)

    def ask(self, task_file, **kw):
        kw.setdefault("default_action", "merge it")
        kw.setdefault("reason", "CI is green")
        kw.setdefault("options", [("Hold", "wait for the CLA")])
        return room_db.ask_owner("Merge #12 now?", urgency="durable", task_file=task_file, workspace=self.ws,
                                 host=HOST, store=self.store, **kw)

    def proactive(self):
        return sorted(p.name for p in (self.ws / "results").glob("proactive-*"))

    def cards(self):
        return sorted((self.ws / "state" / "hitl" / "requirements").glob("*.json"))

    def row(self):
        [row] = self.db.data.values()
        return row


class Routing(_Ws):
    def test_the_cores_task_from_its_dm_asks_a_room_question_there(self):
        out = self.ask(self.task())
        call = out["room_question"]
        self.assertEqual((call["action"], call["room_id"], call["task_id"], call["execution_generation"]),
                         ("room.question.ask", DM, TID, 1))
        self.assertEqual(call["operation_id"], f"pq-{out['ask_id']}")
        self.assertEqual((self.proactive(), self.cards()), ([], []), "no text and no decision card")
        self.assertIsNone(out["question"]["asked_by"])

    def test_a_workers_task_asks_in_that_workers_dm_as_its_own_agent(self):
        base = {"gateway_url": "https://chat.alpha-fixture.test/relay", "primary": False, "added_by": "owner",
                "added_at": "2026-10-01T00:00:00Z", "verified": True, "server_source": "identity",
                "server": "alpha-fixture.test"}
        inst = C.worker_instance_for("alpha-fixture.test", W)
        rows = [{**base, "instance": "alpha", "token_ref": C.token_ref_for("alpha"), "primary": True,
                 "agent_mxid": "@core:alpha-fixture.test"},
                {**base, "instance": inst, "token_ref": C.token_ref_for(inst), "worker": W,
                 "agent_mxid": WORKER_AGENT}]
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))
        with mock.patch.dict(os.environ, {"SUTANDO_WORKER_ID": W, C.WORKER_ACT_AS_CORE_ENV: ""}):
            out = self.ask(self.task(task_text(channel=WORKER_DM)))
        self.assertEqual(out["room_question"]["room_id"], WORKER_DM, "never the core's DM")
        self.assertEqual(out["question"]["asked_by"], WORKER_AGENT)
        self.assertEqual(self.row()["cells"].get("asked_by"), WORKER_AGENT)
        self.assertEqual(self.proactive(), [])

    def test_other_tasks_keep_the_decision_card_or_text(self):
        (self.ws / "state" / "last-owner-activity.json").write_text(json.dumps({"channel": "ag2space"}))
        for label, tf in (("no turn context", self.task(task_text(rule=False), "a.txt")),
                          ("shared room", self.task(task_text(kind="room"), "b.txt")),
                          ("team tier", self.task(task_text(tier="team"), "c.txt")),
                          ("no task id", self.task(task_text(tid=""), "d.txt")),
                          ("no task file", None)):
            with self.subTest(label):
                out = self.ask(tf)
                self.assertIsNone(out["room_question"])
                self.assertTrue(out["card"] or out["proactive_file"], out)

    def test_no_choices_is_text_as_before(self):
        out = self.ask(self.task(), default_action=None, reason=None, options=[])
        self.assertIsNone(out["room_question"])
        self.assertTrue(out["proactive_file"])

    def test_more_choices_than_a_room_question_takes_falls_back_and_says_why(self):
        opts = [(f"O{i}", f"do {i}") for i in range(12)]
        out = self.ask(self.task(), options=opts)
        self.assertIsNone(out["room_question"])
        self.assertIn("a room question takes", out["question_error"])
        self.assertTrue(out["card"] or out["proactive_file"])


class TheCall(_Ws):
    def test_default_first_then_options_targeted_at_the_owner_on_the_asking_message(self):
        call = self.ask(self.task(), options=[("Hold", "wait for the CLA"), ("Close", "")])["room_question"]
        a = call["arguments"]
        self.assertEqual([o["id"] for o in a["options"]], ["approve", "option-1", "option-2"])
        self.assertEqual([o["label"] for o in a["options"]],
                         ["Approve: merge it", "Hold: wait for the CLA", "Close"])
        self.assertEqual((a["target_members"], a["answerable_by"]), ([OWNER], "targets"))
        self.assertEqual((a["reply_to"], a["thread_root"]), (MSG, MSG))
        self.assertIn("Merge #12 now?", a["prompt"])
        self.assertIn("Why Approve: CI is green", a["prompt"])
        self.assertLessEqual(len(a["prompt"]), pqa.QUESTION_PROMPT_MAX)
        self.assertIn("Hold: wait for the CLA", a["prompt"], "the choices read without the buttons too")
        self.assertNotIn("row", a["prompt"].lower(), "never sends the owner to edit a row")

    def test_options_alone_are_the_buttons_as_given(self):
        call = self.ask(self.task(), default_action=None, reason=None,
                        options=[("Yes", "go"), ("No", "stop")])["room_question"]
        self.assertEqual([(o["id"], o["label"]) for o in call["arguments"]["options"]],
                         [("option-0", "Yes: go"), ("option-1", "No: stop")])

    def test_the_report_gives_the_call_and_both_follow_ups(self):
        out = self.ask(self.task())
        text = "\n".join(room_db.report_lines(out))
        self.assertIn("asked: NOT YET", text)
        self.assertIn(json.dumps(out["room_question"], ensure_ascii=False), text)
        self.assertIn(f"--asked {out['ask_id']} --question-id", text)
        self.assertIn(f"--not-asked {out['ask_id']}", text)
        self.assertIn("pending_questions_reader.py answered --task-file", text)


class RowAndLink(_Ws):
    def test_the_row_is_written_naming_the_request_and_is_not_due_within_the_grace(self):
        out = self.ask(self.task())
        body = self.row()["body"]
        self.assertRegex(body, r"\*\*Sent:\*\* room question requested \(pq-ask-[\w.-]+\) for ag2space !owner-dm")
        self.assertIsNone(out["outbox"], "the row landed, so nothing is held")
        _, _, ts = pqa.room_question_sent(body)
        self.assertTrue(pqa.asked_recently(body, self.ws / "results", now=ts + 60))
        self.assertFalse(pqa.asked_recently(body, self.ws / "results", now=ts + pqa.ROOM_QUESTION_LINK_GRACE_SEC),
                         "a request never linked is due: re-raised, never silent")

    def test_asked_links_the_question_id_into_the_row(self):
        out = self.ask(self.task())
        linked = room_db.room_question_linked(self.ws, out["ask_id"], "rq_42")
        self.assertIn(out["ask_id"], linked["reconcile"]["flushed"])
        body = self.row()["body"]
        self.assertRegex(body, r"\*\*Sent:\*\* room question rq_42 for ag2space !owner-dm")
        _, _, ts = pqa.room_question_sent(body)
        self.assertTrue(pqa.asked_recently(body, self.ws / "results", now=ts + 3600), "open: never texted beside")
        self.assertFalse(pqa.asked_recently(body, self.ws / "results", now=ts + pqa.ROOM_QUESTION_TTL_SEC))
        with self.assertRaises(LookupError):
            room_db.room_question_linked(self.ws, out["ask_id"], "rq_43")

    def test_a_bad_question_id_changes_nothing(self):
        out = self.ask(self.task())
        with self.assertRaises(ValueError):
            room_db.room_question_linked(self.ws, out["ask_id"], "rq 1\n**Sent:** x")
        self.assertIn("requested", self.row()["body"])

    def test_not_asked_asks_it_as_text_in_the_same_dm(self):
        out = self.ask(self.task())
        failed = room_db.room_question_failed(self.ws, out["ask_id"], "ACTION_DENIED")
        [name] = self.proactive()
        text = (self.ws / "results" / name).read_text()
        self.assertTrue(text.startswith(f"[channel: {DM}]"), text)
        self.assertIn("- Approve: merge it", text)
        self.assertIn(name, self.row()["body"], "the row names the text it was asked by")
        self.assertIn("room question not asked (ACTION_DENIED)", "\n".join(room_db.report_lines(failed)))


class Answered(_Ws):
    def wake(self, blockers):
        return task_text() + task_attempts.render_wake("merge it?", {"resolved_blockers": blockers}) + "\nmore\n"

    def test_the_answer_on_the_woken_task_closes_the_row(self):
        out = self.ask(self.task())
        room_db.room_question_linked(self.ws, out["ask_id"], "rq_7")
        answers = reader.wake_answers(self.wake([
            {"question_id": "rq_7", "outcome": "answered", "answered_by": OWNER,
             "answer": {"kind": "choice", "option_id": "approve", "label": "Approve: merge it"}}]))
        self.assertEqual([(a["question_id"], a["outcome"]) for a in answers], [("rq_7", "answered")])
        [(qid, ask_id, msg)] = room_db.room_question_answered(self.ws, answers)
        self.assertEqual((qid, ask_id), ("rq_7", out["ask_id"]))
        self.assertEqual(self.store.status_of(out["ask_id"]), "Answered", msg)

    def test_an_expired_or_unknown_question_leaves_rows_open(self):
        out = self.ask(self.task())
        room_db.room_question_linked(self.ws, out["ask_id"], "rq_8")
        answers = reader.wake_answers(self.wake([
            {"question_id": "rq_8", "outcome": "expired", "answered_by": None, "answer": None},
            {"question_id": "rq_other", "outcome": "answered", "answered_by": OWNER,
             "answer": {"kind": "text", "text": "x; question_id \"rq_8\" .]"}}]))
        self.assertEqual([a["question_id"] for a in answers], ["rq_8", "rq_other"], "text stays data")
        got = room_db.room_question_answered(self.ws, answers)
        self.assertEqual([(q, a) for q, a, _ in got], [("rq_8", out["ask_id"]), ("rq_other", None)])
        self.assertEqual(self.store.status_of(out["ask_id"]), "Open")

    def test_the_reader_cli_closes_through_the_adapter(self):
        out = self.ask(self.task())
        room_db.room_question_linked(self.ws, out["ask_id"], "rq_9")
        tf = self.ws / "tasks" / "woken.txt"
        tf.write_text(self.wake([{"question_id": "rq_9", "outcome": "answered", "answered_by": OWNER,
                                  "answer": {"kind": "choice", "option_id": "option-1", "label": "Hold"}}]))
        buf = io.StringIO()
        with mock.patch.object(reader, "_adapter", return_value=(room_db, "fixture")), \
                contextlib.redirect_stdout(buf):
            rc = reader.main(["answered", "--task-file", str(tf), "--workspace", str(self.ws)])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn(f"- [{out['ask_id']}] question rq_9: chose \"Hold\"", buf.getvalue())
        self.assertEqual(self.store.status_of(out["ask_id"]), "Answered")

    def test_no_wake_line_is_no_answer(self):
        self.assertEqual(reader.wake_answers(task_text()), [])


class Cli(_Ws):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ask_owner_cli.reader, "_adapter", return_value=(room_db, "fixture")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ask_owner_cli.main([*argv, "--workspace", str(self.ws)])
        return rc, out.getvalue(), err.getvalue()

    def test_asked_and_not_asked(self):
        a = self.ask(self.task())["ask_id"]
        rc, out, _ = self.run_cli("--asked", a, "--question-id", "rq_1")
        self.assertEqual(rc, 0, out)
        self.assertIn("is room question rq_1", out)
        b = self.ask(self.task(name="task-2.txt"))["ask_id"]
        rc, out, _ = self.run_cli("--not-asked", b, "--why", "MCP unreachable")
        self.assertEqual(rc, 0)
        self.assertIn("asked as text instead", out)
        rc, _, err = self.run_cli("--asked", "ask-unknown", "--question-id", "rq_2")
        self.assertEqual(rc, 1)
        self.assertIn("nothing changed", err)


class Edges(_Ws):
    """Each refusal and degraded path says what happened and changes nothing it should not."""

    def test_records_with_a_bad_stamp_or_none_read_as_no_record(self):
        self.assertIsNone(pqa.room_question_sent("**Sent:** room question rq_1 for ag2space !r at 2026-13-99T99:99:99Z"))
        self.assertIsNone(pqa.room_question_sent("no record"))
        body = "**Sent:** room question rq_1 for ag2space !r at 2026-12-13T00:00:00Z"
        self.assertEqual(pqa.sent_at(body), pqa.room_question_sent(body)[2])

    def test_the_call_refuses_a_task_that_is_not_an_owner_dm_with_turn_context(self):
        with self.assertRaises(ValueError):
            pqa.room_question_call("ask-1", "q", None, "do it", None, [], pqa.Destination(bridge="ag2space"))

    def test_a_question_that_cannot_be_held_is_not_asked_in_the_room(self):
        with mock.patch.object(pqa.Outbox, "save", side_effect=[OSError("disk full")] + [mock.DEFAULT] * 5):
            out = pqa.queue_question("Merge?", task_file=self.task(), workspace=self.ws, host=HOST,
                                     default_action="merge it")
        self.assertIsNone(out["room_question"])
        self.assertIn("could not be held", out["question_error"])
        self.assertIsNone(pqa.RoomAsks(self.ws).get(out["ask_id"]), "its request record is gone")
        self.assertIn("note: room question not used", "\n".join(pqa.report_lines(out)))

    def test_linking_with_no_store_or_an_unreachable_one_keeps_it_held(self):
        for label, store in (("no store", (None, "not configured")), ("unreachable", None)):
            with self.subTest(label):
                out = self.ask(self.task(name=f"{label}.txt"))
                patch = (mock.patch.object(room_db, "room_store", return_value=store) if store else
                         mock.patch.object(room_db, "reconcile_pending", side_effect=OSError("offline")))
                with patch:
                    linked = room_db.room_question_linked(self.ws, out["ask_id"], "rq_x")
                self.assertTrue(linked["db_error"], linked)
                self.assertTrue(Path(linked["outbox"]).is_file(), "held for the next reconcile")

    def test_answers_with_no_readable_store_close_nothing(self):
        with mock.patch.object(room_db, "gather", return_value={"unavailable": True, "reason": "offline"}):
            got = room_db.room_question_answered(self.ws, [{"question_id": "rq_1", "outcome": "answered"}])
        self.assertEqual(got, [("rq_1", None, "not closed: offline")])

    def test_a_wake_line_cut_short_or_not_json_is_no_answer(self):
        cut = reader.WAKE_LEAD + 'question_id "q1", outcome "answered", answered_by "@o:x": chose "A"'
        self.assertEqual(reader.wake_answers(cut), [])
        bad = reader.WAKE_LEAD + 'question_id "\\q", outcome "answered", answered_by "@o:x": chose "A".]'
        self.assertEqual(reader.wake_answers(bad), [])

    def test_the_reader_refuses_with_no_adapter_or_a_failing_one(self):
        with mock.patch.object(reader, "_adapter", return_value=(None, "none installed")):
            self.assertEqual(reader.room_question_answered(self.ws, []), (None, "no store: none installed"))
        broken = mock.Mock(room_question_answered=mock.Mock(side_effect=OSError("boom")))
        with mock.patch.object(reader, "_adapter", return_value=(broken, "x")):
            done, why = reader.room_question_answered(self.ws, [])
        self.assertIsNone(done)
        self.assertIn("adapter failed (OSError: boom)", why)

    def run_reader(self, *argv, adapter=(room_db, "fixture")):
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch.object(reader, "_adapter", return_value=adapter), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            try:
                rc = reader.main([*argv, "--workspace", str(self.ws)])
            except SystemExit as e:
                rc = e.code
        return rc, buf.getvalue() + err.getvalue()

    def test_the_reader_cli_refusals(self):
        self.assertEqual(self.run_reader("answered")[0], 2, "needs --task-file")
        rc, out = self.run_reader("answered", "--task-file", str(self.ws / "tasks" / "absent.txt"))
        self.assertEqual(rc, 1)
        self.assertIn("task file unreadable", out)
        rc, out = self.run_reader("answered", "--task-file", self.task())
        self.assertEqual(rc, 1)
        self.assertIn("carries no answered room question", out)
        tf = self.ws / "tasks" / "w.txt"
        tf.write_text(task_attempts.render_wake("x", {"resolved_blockers": [
            {"question_id": "q1", "outcome": "answered", "answered_by": OWNER,
             "answer": {"kind": "choice", "option_id": "a"}}]}))
        rc, out = self.run_reader("answered", "--task-file", str(tf), adapter=(None, "none installed"))
        self.assertEqual(rc, 1)
        self.assertIn("not closed — no store: none installed", out)

    def run_cli(self, *argv, adapter=(room_db, "fixture")):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ask_owner_cli.reader, "_adapter", return_value=adapter), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = ask_owner_cli.main([*argv, "--workspace", str(self.ws)])
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue() + err.getvalue()

    def test_the_follow_up_cli_refusals_and_a_store_note(self):
        self.assertEqual(self.run_cli("--asked", "a", "--not-asked", "b")[0], 2)
        self.assertEqual(self.run_cli("--asked", "a")[0], 2)
        rc, out = self.run_cli("--asked", "a", "--question-id", "q", adapter=(None, "none installed"))
        self.assertEqual(rc, 1)
        self.assertIn("not recorded — none installed", out)
        a = self.ask(self.task())["ask_id"]
        with mock.patch.object(room_db, "reconcile_pending", side_effect=OSError("offline")):
            rc, out = self.run_cli("--asked", a, "--question-id", "rq_1")
        self.assertEqual(rc, 0)
        self.assertIn("room database: room database unreachable", out)


if __name__ == "__main__":
    unittest.main()
