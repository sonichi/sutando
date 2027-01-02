#!/usr/bin/env python3
"""A question whose reason has ended closes by itself (`pending_questions_moot`), and an answer always wins.

Against the real card store, outbox, row store and task writer, in temp workspaces. Only what is outside
the engine is stood in for: `gh` is a script on PATH, and the room's server is the room-question suite's.
"""
from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
PQ = REPO / "skills" / "pending-questions" / "scripts"
for p in (REPO / "src", PQ):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pending_questions_clicks as cards
import pending_questions_moot as moot
import pending_questions_room_db as room_db
import pending_questions_room_question as room_q
import state_triggers
from file_lock import locked_file
from hitl.manager import HitlManager, HitlStore
from hitl.schema import ActionReply, STATUS_CANCELLED, STATUS_IN_PROGRESS, STATUS_PENDING, StaleRequirementError
from local_task_protocol import parse_task_headers
from pending_questions_outbox import MootTriggers, RoomAsks


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RDBT = _load("pq_room_db_suite_o", REPO / "tests" / "pending-questions-room-db.test.py")
RQT = _load("pq_room_question_suite_o", REPO / "tests" / "pending-questions-room-question.test.py")
ask_owner = _load("ask_owner_overtaken", REPO / "scripts" / "ask-owner.py")
MERGED = "pr:acme/widget#12:merged"
CLOSED = "pr:acme/widget#12:closed"
LINE = "No longer needed: #12 is merged."
WORKER = "7c700e11" + "0" * 24
GH = """#!{python}
import json, os, sys
with open(os.environ["GH_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
state = json.load(open(os.environ["GH_STATE"]))
if state.get("down"):
    sys.exit(1)
if sys.argv[1:3] == ["pr", "view"]:
    print(json.dumps(state.get(sys.argv[3], {{"state": "OPEN", "mergedAt": None}})))
else:
    print(json.dumps({{"additions": 3, "deletions": 1, "changed_files": 2, "changedFiles": 2}}))
"""
IS_MERGED = {"state": "MERGED", "mergedAt": "2026-12-02T00:00:00Z", "mergeCommit": {"oid": "abc"}}
IS_CLOSED = {"state": "CLOSED", "mergedAt": None}


class _Base(unittest.TestCase):
    def workspace(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pq-overtaken-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        for d in ("state", "results", "tasks", "bin"):
            (self.ws / d).mkdir()
        gh = self.ws / "bin" / "gh"
        gh.write_text(GH.format(python=sys.executable))
        gh.chmod(0o755)
        self.github()
        (self.ws / "gh.log").touch()
        keys = {"PATH": f"{self.ws / 'bin'}{os.pathsep}{os.environ['PATH']}", "GH_STATE": str(self.ws / "gh.json"),
                "GH_LOG": str(self.ws / "gh.log"), "FAKE_ROOM_STATE": str(self.ws / "room.json"),
                "SUTANDO_HOST_LABEL": RDBT.HOST}
        patch = mock.patch.dict("os.environ", keys)
        patch.start()
        self.addCleanup(patch.stop)

    def github(self, down=False, **prs):
        (self.ws / "gh.json").write_text(json.dumps({"down": down, **{k.strip("n"): v for k, v in prs.items()}}))

    def gh_calls(self):
        return (self.ws / "gh.log").read_text().splitlines()

    def manager(self):
        return HitlManager(HitlStore(self.ws / "state" / "hitl" / "requirements"))

    def tasks(self):
        return [p.read_text() for p in sorted((self.ws / "tasks").glob("task-moot-*.txt"))]

    def watched(self):
        return [a for a, _ in MootTriggers(self.ws).entries()]


class Card(_Base):
    """A decision card, its row in the fake room on disk."""

    def setUp(self):
        self.workspace()
        RDBT._install_fake_capability(self.ws)
        (self.ws / "state" / "last-owner-activity.json").write_text(json.dumps({"channel": "ag2space"}))
        self.store, _ = room_db.room_store(self.ws)

    def ask(self, *specs, question="Merge #12?", **kw):
        kw = {"default_action": "merge it", "options": [("Hold", "wait")], **kw}
        out = room_db.ask_owner(question, urgency="durable", workspace=self.ws, host=RDBT.HOST, store=self.store,
                                moot_when=specs, **kw)
        self.assertIsNone(out.get("moot_error"))
        return out

    def press(self, card, manager=None):
        m = manager or self.manager()
        req = m.get(card)
        m.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision, action_id="approve", guard=req.guard))

    def row(self, ask_id):
        return next(e for e in self.store.entries() if e["ask_id"] == ask_id)

    def test_it_closes_once_and_says_why(self):
        out = self.ask(MERGED)
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [], "still open on GitHub")
        self.assertEqual(self.manager().get(out["card"]).status, STATUS_PENDING)
        self.github(n12=IS_MERGED)
        done = room_db.reconcile_pass(self.ws)
        self.assertEqual((done["overtaken"], done["errors"]), ([f"{out['ask_id']}: {LINE}"], []))
        req = self.manager().get(out["card"])
        self.assertEqual((req.status, req.closed_note()), (STATUS_CANCELLED, LINE))
        row = self.row(out["ask_id"])
        self.assertEqual((row["status"], row["answer"]), ("Resolved", f"superseded, no answer given. {LINE}"))
        [task] = self.tasks()
        head = parse_task_headers(task)
        self.assertEqual((head.get("source"), head.get("requested_worker")), ("pending-questions", None))
        for part in ("Merge #12?", LINE, "No answer is not a yes", "[no-send]"):
            self.assertIn(part, task)
        calls = len(self.gh_calls())
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.assertEqual((len(self.tasks()), len(self.gh_calls()), self.watched()), (1, calls, []))

    def test_a_press_before_the_pass_stands(self):
        out = self.ask(MERGED)
        self.press(out["card"])
        self.github(n12=IS_MERGED)
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.assertEqual(self.manager().get(out["card"]).status, STATUS_IN_PROGRESS)
        self.assertEqual((self.tasks(), self.watched()), ([], []))
        [choice] = room_db.clicks(self.ws)
        self.assertTrue(choice["actionable"])

    def test_a_press_after_github_was_read_stands(self):
        out, real = self.ask(MERGED), cards.cancel_if_pending
        self.github(n12=IS_MERGED)

        def pressed_first(*a, **k):
            self.press(out["card"])
            return real(*a, **k)
        with mock.patch.object(cards, "cancel_if_pending", side_effect=pressed_first):
            self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.assertEqual((self.tasks(), self.watched()), ([], []))
        [choice] = room_db.clicks(self.ws)
        self.assertTrue(choice["actionable"], "the row is still open for the press")

    def test_a_press_and_the_close_at_the_same_time_never_both_count(self):
        for _ in range(6):
            self.github()
            out = self.ask(MERGED)
            self.github(n12=IS_MERGED)
            gate, pressed, real = threading.Barrier(2, timeout=60), [], cards.cancel_if_pending

            def press():
                m = self.manager()
                gate.wait()
                try:
                    self.press(out["card"], m)
                    pressed.append(1)
                except StaleRequirementError:
                    pass

            def cancel(*a, **k):
                gate.wait()
                return real(*a, **k)
            hand = threading.Thread(target=press)
            hand.start()
            with mock.patch.object(cards, "cancel_if_pending", side_effect=cancel):
                closed = bool(room_db.reconcile_pass(self.ws)["overtaken"])
            hand.join()
            self.assertNotEqual(closed, bool(pressed), "exactly one of the two counts")
            self.assertEqual(self.row(out["ask_id"])["status"] == "Resolved", closed)

    def test_a_trigger_that_never_fires_or_cannot_be_read_closes_nothing(self):
        out = self.ask(MERGED)
        for state in ({}, {"n12": IS_CLOSED}, {"down": True}):
            self.github(**state)
            done = room_db.reconcile_pass(self.ws)
            self.assertEqual(done["overtaken"], [])
            self.assertEqual(bool(done["errors"]), "down" in state, done["errors"])
            self.assertEqual(self.manager().get(out["card"]).status, STATUS_PENDING)
        self.assertEqual(self.watched(), [out["ask_id"]], "still watched")

    def test_an_answer_on_the_row_stands(self):
        for closer in ("set on the row", "resolved by the agent"):
            self.github()
            out = self.ask(MERGED)
            if closer == "set on the row":
                self.store.client.set_cells(room_db.DB_SCHEMA, self.store._rid(out["ask_id"]), {"status": "answered"})
            else:
                room_db.resolve(self.ws, out["ask_id"], "Answered")
            self.github(n12=IS_MERGED)
            self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [], closer)
            self.assertNotEqual(self.manager().get(out["card"]).closed_note(), LINE)
            self.assertEqual((self.tasks(), self.watched()), ([], []))

    def test_a_card_that_is_gone_is_no_longer_watched(self):
        out = self.ask(MERGED)
        (self.ws / "state" / "hitl" / "requirements" / f"{out['card']}.json").unlink()
        self.github(n12=IS_MERGED)
        done = room_db.reconcile_pass(self.ws)
        self.assertEqual((done["overtaken"], done["errors"], self.tasks(), self.watched()), ([], [], [], []))

    def test_offline_the_card_closes_and_the_row_follows(self):
        out = self.ask(MERGED)
        self.github(n12=IS_MERGED)
        with mock.patch.object(room_db, "room_store", return_value=(None, "room unreachable")):
            self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual(self.manager().get(out["card"]).closed_note(), LINE)
        self.assertNotEqual(self.row(out["ask_id"])["status"], "Resolved")
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        row = self.row(out["ask_id"])
        self.assertEqual((row["status"], row["answer"]), ("Resolved", f"superseded, no answer given. {LINE}"))
        self.assertEqual(len(self.tasks()), 1)

    def test_a_pass_that_died_after_the_card_closed_goes_on(self):
        out = self.ask(MERGED)
        self.github(n12=IS_MERGED)
        with mock.patch.object(room_db, "_close_row", return_value=(False, "UNRECORDED: disk full")):
            self.assertIn("its row is not", room_db.reconcile_pass(self.ws)["errors"][0])
        self.assertEqual(self.tasks(), [])
        self.github(down=True)  # nothing is asked again: the reason was saved
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual((self.row(out["ask_id"])["status"], len(self.tasks())), ("Resolved", 1))

    def test_the_worker_that_asked_is_told(self):
        (self.ws / "state" / "roster.json").write_text(json.dumps({"workers": {WORKER: {"state": "live"}}}))
        with mock.patch.object(cards, "session_asker", return_value=WORKER):
            self.ask(MERGED)
        self.github(n12=IS_MERGED)
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual(parse_task_headers(self.tasks()[0]).get("requested_worker"), WORKER)

    def test_a_question_asked_as_text_closes_its_row(self):
        out = self.ask("time:2026-01-01T00:00:00+00:00", default_action=None, options=[])
        self.assertIsNone(out["card"])
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual(self.row(out["ask_id"])["answer"],
                         "superseded, no answer given. No longer needed: its time has passed.")

    def test_a_second_pass_at_the_same_time_leaves_it_alone(self):
        self.ask(MERGED)
        self.github(n12=IS_MERGED)
        with locked_file(MootTriggers(self.ws).dir / ".lock"):
            self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)

    def test_a_reply_is_read_through_the_room_command(self):
        command = self.ws / "skills" / "agent-room-ops" / "room_ops.py"
        command.parent.mkdir(parents=True)
        command.write_text("import json\nprint(json.dumps({'ok': True, 'messages': [{'sender': '@peer:hs', 'ts': 4e12}]}))\n")
        self.ask("reply:!r:hs/@other:hs")
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.ask("reply:!r:hs/@peer:hs")
        self.assertIn("the reply it waited for has come", room_db.reconcile_pass(self.ws)["overtaken"][0])
        with mock.patch.object(room_q, "room_ops_cli", return_value=None):
            self.assertIn("no room command", room_db.reconcile_pass(self.ws)["errors"][0])

    def test_a_github_that_cannot_be_run_is_tried_once_a_pass(self):
        with mock.patch.object(state_triggers, "run_command", return_value=(127, "timed out")) as run:
            env = moot.environment(self.ws)
            for _ in range(3):
                self.assertEqual(env.run(["gh"], 60), (127, "timed out"))
        run.assert_called_once_with(["gh"], moot.READ_TIMEOUT_SEC)

    def test_a_fault_never_fails_the_ask_or_the_pass(self):
        with mock.patch.object(moot, "watch", side_effect=OSError("disk full")):
            out = room_db.ask_owner("Q?", urgency="durable", workspace=self.ws, host=RDBT.HOST, store=self.store,
                                    moot_when=[MERGED])
        self.assertIn("closes by itself: NO", "\n".join(room_db.report_lines(out)))
        with mock.patch.object(moot, "close_overtaken", side_effect=OSError("disk full")):
            done = room_db.reconcile_pass(self.ws)
        self.assertEqual((done["overtaken"], done["errors"]), ([], ["overtaken questions: OSError: disk full"]))
        with self.assertRaises(ValueError):
            self.ask("when it is merged")

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("pending_questions_ask.notify_macos", return_value=(None, None)):
            try:
                rc = ask_owner.main([*argv, "--workspace", str(self.ws), "--urgency", "durable", "--acts-on-answer", "self",
                                     "--store-adapter", str(PQ / "pending_questions_room_db.py")])
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def merge_ask(self, *more):
        rc, out, err = self.cli("Merge #12", "--kind", "merge", "--changes", "so that a sync takes 60 seconds, instead of 90",
                                "--code", "the sync step: twice -> once", "--code-short", "the sync step",
                                "--default", "merge it", "--option", "Hold=wait", *more)
        self.assertEqual(rc, 0, err)
        return out

    def test_a_merge_card_closes_when_its_pull_request_is_merged_or_closed(self):
        for state, line in ((IS_MERGED, LINE), (IS_CLOSED, "No longer needed: #12 was closed without a merge.")):
            self.github()
            self.assertIn(f"closes by itself: once {CLOSED}", self.merge_ask("--pr", "acme/widget#12"))
            self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
            self.github(n12=state)
            [done] = room_db.reconcile_pass(self.ws)["overtaken"]
            self.assertTrue(done.endswith(line), done)

    def test_a_merge_card_for_two_waits_for_both(self):
        self.merge_ask("--pr", "acme/widget#12", "--pr", "https://github.com/acme/widget/pull/13")
        self.github(n12=IS_MERGED)
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.github(n12=IS_MERGED, n13=IS_CLOSED)
        self.assertIn("#12 is merged, #13 was closed without a merge", room_db.reconcile_pass(self.ws)["overtaken"][0])

    def test_the_option_replaces_the_default_and_is_checked_before_anything_is_sent(self):
        self.merge_ask("--pr", "acme/widget#12", "--moot-when", "time:2026-01-01T00:00:00Z")
        self.assertEqual([r["triggers"] for _, r in MootTriggers(self.ws).entries()], [["time:2026-01-01T00:00:00Z"]])
        rc, _, err = self.cli("Ship it?", "--moot-when", "once it is merged")
        self.assertEqual(rc, 2)
        self.assertIn("pr:OWNER/REPO#N:ready|merged|closed|deployed", err)
        self.assertEqual(len(self.store.entries()), 1, "the refused one was not asked")

    def test_a_question_without_a_trigger_is_not_watched(self):
        self.assertEqual(self.cli("Ship it?")[0], 0)
        self.assertEqual(self.watched(), [])


class RoomQuestion(_Base):
    """A question the server holds: only it closes the card, and only for the agent that asked."""

    def setUp(self):
        self.workspace()
        self.platform = RQT.Platform()
        self.store = RQT.pqs.RoomDbStore(RQT.FakeDb(), lock=self.ws / "state" / "pq-db.lock")
        self.closes, self.refuse = [], False
        for p in (mock.patch.object(room_db, "room_store", return_value=(self.store, "the fixture room")),
                  mock.patch.object(room_q, "platform_read", self.platform),
                  mock.patch.object(room_q, "platform_execute", self.execute)):
            p.start()
            self.addCleanup(p.stop)
        self.before_close = lambda: None
        task = self.ws / "tasks" / "task-1.txt"
        task.write_text(RQT.task_text())
        self.out = room_db.ask_owner("Merge #12?", urgency="durable", task_file=str(task), workspace=self.ws,
                                     host=RDBT.HOST, store=self.store, default_action="merge it",
                                     options=[("Hold", "wait")], moot_when=[MERGED])
        self.platform.post(self.out["room_question"], "q1")
        self.github(n12=IS_MERGED)

    def execute(self, ws, room, name, args, operation_id):
        self.before_close()
        self.closes.append((name, args, operation_id))
        if self.refuse:
            return {"ok": False, "state": "refused", "reason": "not now"}
        return {"ok": True, "state": "done", "result": self.platform.close(args["question_id"], args["reason"])}

    def link(self):
        room_db.room_question_linked(self.ws, self.out["ask_id"], "q1")

    def status(self):
        return self.platform.questions["q1"]["question"]["status"]

    def test_the_server_closes_it_and_the_row_follows(self):
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [], "not linked yet: nothing to close")
        self.link()
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual([(n, a) for n, a, _ in self.closes],
                         [("room.question.close", {"question_id": "q1", "reason": "no_longer_needed"})])
        [row] = self.store.entries()
        self.assertEqual((self.status(), row["status"]), ("cancelled", "Resolved"))
        self.assertEqual(self.tasks(), [], "the server wakes the task that asked")
        self.assertEqual(self.watched(), [])

    def test_a_press_at_the_same_time_wins(self):
        self.link()
        self.before_close = lambda: self.platform.answer("q1")
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        [row] = self.store.entries()
        self.assertEqual((self.status(), row["status"], self.watched()), ("answered", "Open", []))
        [got] = room_db.room_question_answered(self.ws, RQT.WAKE)
        self.assertTrue(got["closed"], got)

    def test_a_refused_close_leaves_it_open_and_is_tried_again(self):
        self.link()
        self.refuse = True
        self.assertIn("could not be closed (not now)", room_db.reconcile_pass(self.ws)["errors"][0])
        [row] = self.store.entries()
        self.assertEqual((self.status(), row["status"]), ("pending", "Open"))
        self.refuse = False
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual(len({op for _, _, op in self.closes}), 2, "a refused operation is not replayed")

    def test_offline_it_stays_open_until_the_server_answers(self):
        self.link()
        self.platform.down = True
        self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        self.platform.down = False
        self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)

    def test_an_answered_one_is_no_longer_watched(self):
        self.link()
        self.platform.answer("q1")
        room_db.room_question_answered(self.ws, RQT.WAKE)
        self.assertIsNone(RoomAsks(self.ws).get(self.out["ask_id"]))
        room_db.reconcile_pass(self.ws)
        self.assertEqual((self.watched(), self.closes), ([], []))

    def test_another_sessions_question_is_left_to_it_and_it_is_told_once(self):
        self.link()
        (self.ws / "state" / "roster.json").write_text(json.dumps({"workers": {WORKER: {"state": "live"}}}))
        held = MootTriggers(self.ws)
        held.save(self.out["ask_id"], {**held.entries()[0][1], "asker": WORKER})
        for _ in range(2):
            self.assertEqual(room_db.reconcile_pass(self.ws)["overtaken"], [])
        [task] = self.tasks()
        self.assertEqual(parse_task_headers(task).get("requested_worker"), WORKER)
        self.assertIn(moot.PASS, task)
        self.assertEqual((self.status(), self.closes), ("pending", []))
        with mock.patch.object(cards, "session_asker", return_value=WORKER):
            self.assertEqual(len(room_db.reconcile_pass(self.ws)["overtaken"]), 1)
        self.assertEqual(self.status(), "cancelled")


class Execute(unittest.TestCase):
    def test_the_close_goes_out_as_this_sessions_agent_for_no_task(self):
        seen = []

        def runner(argv, **_):
            seen.append(argv)
            return mock.Mock(stdout='{"ok": true, "state": "done"}')
        got = room_q.platform_execute(REPO, "!r:hs", room_q.CLOSE, {"question_id": "q1"}, "op-1", runner=runner)
        self.assertTrue(got["ok"])
        self.assertEqual(seen[0][2:6], ["action", "execute", "!r:hs", "room.question.close"])
        self.assertEqual(seen[0][-3:], ["--no-task", "--operation-id", "op-1"])


if __name__ == "__main__":
    unittest.main()
