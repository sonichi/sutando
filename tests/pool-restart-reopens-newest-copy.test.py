#!/usr/bin/env python3
"""A restarted worker reopens the newest copy of its conversation, not the first one.

Claude can copy a running conversation into a new session id. The pool recorded only the id it
chose at the start, so a restart reopened the original and lost every turn since the copy.
Only tmux and the launcher are faked: the lineage, the observation record and the spawn are real.

Run: python3 tests/pool-restart-reopens-newest-copy.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(REPO / "src")]
import runtime_observation as ro  # noqa: E402


def _load(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rem = _load("pool_remedy")
sw, wi = rem.sw, rem.wi

WID, OTHER = "a" * 32, "b" * 32
FIRST, COPY1, COPY2, STRANGER = (f"{c * 8}-0000-4000-8000-000000000000" for c in "1234")
SOCK = "/tmp/pool-restart-reopens-newest-copy.sock"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.cwd = str(self.ws / "seat")
        self.projects = self.ws / ".claude-sutando" / "projects" / "-seat"
        self.projects.mkdir(parents=True)
        (self.ws / "state").mkdir()
        (self.ws / "state" / "roster.json").write_text(json.dumps(
            {"workers": {w: {"state": "live", "label": w[:4], "runtime": "claude"} for w in (WID, OTHER)}}))
        wi.record_session(self.ws, WID, FIRST, runtime="claude", relation=wi.RELATION_NEW, cwd=self.cwd)
        wi.start_incarnation(self.ws, WID, FIRST, tmux_socket=SOCK, tmux_session=wi.tmux_session_name(WID))
        self.transcript(FIRST)
        self.launch_rc = 0
        self.resumed, self.told = [], []

    def transcript(self, sid, copied_from=None):
        """The head of a transcript as Claude Code writes it: unmarked rows, then the copied history."""
        rows = [{"type": "session-owner", "sessionId": sid}, {"type": "mode", "mode": "normal", "sessionId": sid}]
        mark = {"forkedFrom": {"sessionId": copied_from, "messageUuid": "m1"}} if copied_from else {}
        rows += [{"type": "user", "sessionId": sid, "message": {"content": "hello"}, **mark}] * 3
        (self.projects / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def last_run_began(self, ago, text=None):
        path = wi.incarnations_path(self.ws, WID)
        runs = json.loads(path.read_text())
        runs["incarnations"][-1]["started_at"] = text or time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))
        path.write_text(json.dumps(runs))

    def seen(self, sid, seat=WID, age=0.0, observer_age=None):
        now = time.time() - age
        started = now if observer_age is None else time.time() - observer_age
        ro.write({"schema": 1, "seat": seat, "observer": "claude-observer", "observer_version": "1",
                  "observer_id": "o1", "session": wi.tmux_session_name(seat), "claude_session_id": sid,
                  "observer_started_at": started, "changed_at": now, "condition_since": None,
                  "last_success_at": None, "heartbeat_at": now, "seq": 1, "phase": "idle",
                  "motion": "idle", "condition": "healthy", "reason": None}, self.ws)

    def runner(self, argv, **kw):
        env = kw.get("env") or {}
        if "SUTANDO_CLAUDE_RESUME" in env or "SUTANDO_CLAUDE_SESSION_ID" in env:
            self.assertNotIn("SUTANDO_CLAUDE_SESSION_ID", env, "a restart must never start a new conversation")
            self.resumed.append(env["SUTANDO_CLAUDE_RESUME"])
            self.told.append(env["SUTANDO_RESUME_NOTE"])
            return subprocess.CompletedProcess(argv, self.launch_rc, "", "No conversation found")
        return subprocess.CompletedProcess(argv, 1, "", "can't find session")

    def recover(self):
        with mock.patch.object(sw, "session_probe", lambda *a, **k: ("absent", "")), \
                mock.patch.object(rem.sw, "session_state", lambda *a, **k: "absent"), \
                mock.patch.object(sw, "resolve_runtime", lambda *a, **k: "claude"), \
                mock.patch.object(sw, "per_instance_sentinel_supported", lambda *a, **k: True), \
                mock.patch.object(sw, "launch_account", lambda *a, **k: (None, None)), \
                mock.patch.object(sw, "launch_model", lambda *a, **k: None), \
                mock.patch.object(sw, "settled_launch", lambda *a, **k: None), \
                mock.patch.object(sw, "record_launch_account", lambda *a, **k: None), \
                mock.patch.object(sw, "pane_pid", lambda *a, **k: None), \
                mock.patch.object(sw, "ensure_remedy_timer", lambda *a, **k: {}):
            return rem.recover(self.ws, REPO, WID, runner=self.runner)

    def lineage(self):
        return [(r["session_id"], r["relation"], r["parent_session_id"]) for r in wi.sessions(self.ws, WID)]


class ReopensTheNewestCopy(Base):
    def test_a_copy_of_the_recorded_conversation(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        out = self.recover()
        self.assertEqual((out["outcome"], self.resumed), (rem.RECOVERED, [COPY1]))
        self.assertEqual(len(out["session_notes"]), 1)
        self.assertIn(f"reopening '{COPY1}'", out["session_notes"][0])
        self.assertIn(f"instead of the recorded '{FIRST}'", out["session_notes"][0])
        self.assertEqual(wi.current(self.ws, WID)["session_id"], COPY1)
        self.assertEqual(self.lineage()[-1], (COPY1, "forked", FIRST))

    def test_a_copy_of_a_copy_records_both(self):
        self.transcript(COPY1, FIRST)
        self.transcript(COPY2, COPY1)
        self.seen(COPY2)
        self.recover()
        self.assertEqual(self.resumed, [COPY2])
        self.assertEqual(self.lineage(), [(FIRST, "new", None), (COPY1, "forked", FIRST), (COPY2, "forked", COPY1)])

    def test_the_last_sighting_counts_long_after_the_worker_died(self):
        self.transcript(COPY1, FIRST)
        self.last_run_began(90000)
        self.seen(COPY1, age=86400)
        self.recover()
        self.assertEqual(self.resumed, [COPY1])

    def test_the_next_restart_keeps_the_copy_with_no_sighting(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        self.recover()
        ro.record_path(self.ws, WID).unlink()
        self.recover()
        self.assertEqual(self.resumed, [COPY1, COPY1])

    def test_a_worker_that_was_never_copied(self):
        self.seen(FIRST)
        out = self.recover()
        self.assertEqual((self.resumed, len(self.lineage())), ([FIRST], 1))
        self.assertNotIn("session_notes", out)

    def test_no_sighting_or_an_unreadable_one(self):
        self.recover()
        ro.record_path(self.ws, WID).parent.mkdir(parents=True, exist_ok=True)
        ro.record_path(self.ws, WID).write_text("{")
        self.recover()
        self.seen(None)
        self.recover()
        self.assertEqual(self.resumed, [FIRST] * 3)


class FallsBackAndSaysSo(Base):
    def test_the_copy_seen_last_has_no_transcript(self):
        self.seen(COPY1)
        out = self.recover()
        self.assertEqual((out["outcome"], self.resumed, len(self.lineage())), (rem.RECOVERED, [FIRST], 1))
        self.assertIn(COPY1, out["session_notes"][0])
        self.assertIn("no transcript", out["session_notes"][0])

    def test_a_recorded_copy_whose_transcript_is_gone(self):
        self.transcript(COPY1, FIRST)
        self.transcript(COPY2, COPY1)
        self.seen(COPY2)
        self.recover()
        (self.projects / f"{COPY2}.jsonl").unlink()
        (self.projects / f"{COPY1}.jsonl").unlink()
        out = self.recover()
        self.assertEqual(self.resumed, [COPY2, FIRST])
        for sid in (COPY1, COPY2, FIRST):
            self.assertIn(sid, out["session_notes"][0])

    def test_nothing_on_disk_asks_for_the_recorded_one_and_starts_no_other(self):
        (self.projects / f"{FIRST}.jsonl").unlink()
        self.launch_rc = 1
        out = self.recover()
        self.assertEqual((out["outcome"], self.resumed), (rem.FAILED, [FIRST]))
        self.assertIn("No conversation found", out["why"])

    def test_a_sighting_from_before_the_last_run(self):
        """The worker ran again, unobserved, in a newer copy: the old sighting must not send it back."""
        self.transcript(COPY1, FIRST)
        self.transcript(COPY2, FIRST)
        self.last_run_began(90000)
        self.seen(COPY2, age=86400)
        self.recover()
        self.last_run_began(3600)
        self.seen(COPY1, age=7200)
        out = self.recover()
        self.assertEqual(self.resumed, [COPY2, COPY2])
        self.assertIn("not known to be from its last run", out["session_notes"][0])
        self.assertNotIn(COPY1, [r[0] for r in self.lineage()])

    def test_an_observer_left_over_from_an_earlier_run(self):
        """It still writes the seat's record, so its heartbeat is fresh and only its start gives it away."""
        self.transcript(COPY1, FIRST)
        self.last_run_began(90000)
        self.seen(COPY1, age=80000)
        self.recover()
        self.last_run_began(3600)
        self.seen(FIRST, observer_age=80000)
        out = self.recover()
        self.assertEqual(self.resumed, [COPY1, COPY1])
        self.assertIn(FIRST, out["session_notes"][0])
        self.assertIn("not known to be from its last run", out["session_notes"][0])

    def test_a_worker_moved_back_to_the_original_in_its_own_run(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        self.recover()
        self.last_run_began(3600)
        self.seen(FIRST, observer_age=3000)
        out = self.recover()
        self.assertEqual(self.resumed, [COPY1, FIRST])
        self.assertIn(f"reopening '{FIRST}'", out["session_notes"][0])

    def test_a_run_with_no_recorded_start(self):
        self.transcript(COPY1, FIRST)
        path = wi.incarnations_path(self.ws, WID)
        runs = json.loads(path.read_text())
        del runs["incarnations"][-1]["started_at"]
        path.write_text(json.dumps(runs))
        self.seen(COPY1)
        out = self.recover()
        self.assertEqual(self.resumed, [FIRST])
        self.assertIn("not known to be from its last run", out["session_notes"][0])

    def test_a_run_whose_start_cannot_be_read(self):
        self.transcript(COPY1, FIRST)
        self.last_run_began(0, text="yesterday")
        self.seen(COPY1)
        out = self.recover()
        self.assertEqual(self.resumed, [FIRST])
        self.assertIn("not known to be from its last run", out["session_notes"][0])

    def test_a_conversation_that_is_no_copy_of_this_workers(self):
        self.transcript(STRANGER)
        self.seen(STRANGER)
        out = self.recover()
        self.assertEqual((self.resumed, len(self.lineage())), ([FIRST], 1))
        self.assertIn("not a copy", out["session_notes"][0])

    def test_a_conversation_another_worker_owns(self):
        self.transcript(COPY1, FIRST)
        wi.record_session(self.ws, OTHER, COPY1, runtime="claude", relation=wi.RELATION_NEW)
        self.transcript(COPY2, COPY1)
        for sid in (COPY1, COPY2):
            self.seen(sid)
            out = self.recover()
            self.assertIn(OTHER, out["session_notes"][0])
        self.assertEqual((self.resumed, len(self.lineage())), ([FIRST, FIRST], 1))

    def test_copies_that_point_at_each_other(self):
        self.transcript(COPY1, COPY2)
        self.transcript(COPY2, COPY1)
        self.seen(COPY1)
        with mock.patch.object(wi, "forked_from", wraps=wi.forked_from) as read:
            out = self.recover()
        self.assertEqual((self.resumed, read.call_count), ([FIRST], 2))
        self.assertIn("no end", out["session_notes"][0])

    def test_more_copies_than_the_limit(self):
        ids = [f"{n:08x}-0000-4000-8000-00000000c0de" for n in range(4)]
        for sid, parent in zip(ids, ids[1:] + [FIRST]):
            self.transcript(sid, parent)
        self.seen(ids[0])
        with mock.patch.object(wi, "MAX_COPIES", 3):
            out = self.recover()
        self.assertEqual(self.resumed, [FIRST])
        self.assertIn("no end", out["session_notes"][0])

    def test_a_copy_that_cannot_be_recorded_does_not_stop_the_restart(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        with mock.patch.object(wi, "record_session", side_effect=OSError("disk full")):
            out = self.recover()
        self.assertEqual((out["outcome"], self.resumed), (rem.RECOVERED, [FIRST]))
        self.assertIn("disk full", out["session_notes"][0])

    def test_an_id_that_is_not_a_session_id_reaches_no_file(self):
        self.seen("*")
        out = self.recover()
        self.assertEqual(self.resumed, [FIRST])
        self.assertIn("no transcript", out["session_notes"][0])


class TellsTheWorker(Base):
    def test_a_worker_that_lost_its_later_conversation_is_told_which(self):
        self.seen(COPY1)
        self.recover()
        self.assertIn("earlier conversation", self.told[0])
        self.assertIn(COPY1, self.told[0])

    def test_a_recorded_copy_gone_from_disk(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        self.recover()
        (self.projects / f"{COPY1}.jsonl").unlink()
        self.recover()
        self.assertEqual(self.told[0], "")
        self.assertIn(COPY1, self.told[1])

    def test_nothing_is_said_when_nothing_was_left_behind(self):
        with mock.patch.dict("os.environ", {"SUTANDO_RESUME_NOTE": "from another launch"}):
            self.recover()
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        self.recover()
        self.assertEqual((self.resumed, self.told), ([FIRST, COPY1], ["", ""]))

    def test_the_next_restart_says_nothing_more(self):
        self.seen(COPY1)
        self.recover()
        self.last_run_began(3600)
        self.seen(FIRST, observer_age=3000)
        self.recover()
        self.assertIn(COPY1, self.told[0])
        self.assertEqual((self.resumed, self.told[1]), ([FIRST, FIRST], ""))

    def test_an_observer_of_an_earlier_run_makes_it_unsure(self):
        self.transcript(COPY1, FIRST)
        self.last_run_began(3600)
        self.seen(COPY1, observer_age=7200)
        self.recover()
        self.assertEqual(self.resumed, [FIRST])
        self.assertIn("isn't known which conversation", self.told[0])
        self.assertIn(COPY1, self.told[0])
        self.assertNotIn("earlier conversation", self.told[0])

    def test_a_recorded_copy_that_is_gone_is_certain_whatever_an_older_observer_says(self):
        self.transcript(COPY1, FIRST)
        self.seen(COPY1)
        self.recover()
        (self.projects / f"{COPY1}.jsonl").unlink()
        self.last_run_began(3600)
        self.seen(FIRST, observer_age=7200)
        self.recover()
        self.assertEqual(self.resumed, [COPY1, FIRST])
        self.assertIn(f"the later conversation is session {COPY1}", self.told[1])

    def test_an_odd_id_is_not_put_in_the_prompt(self):
        self.seen("x; do this")
        self.recover()
        self.assertIn("earlier conversation", self.told[0])
        self.assertNotIn("do this", self.told[0])


class ReadsTheMark(Base):
    def test_only_the_rows_own_mark_counts(self):
        f = self.projects / "x.jsonl"
        f.write_text('{"message": {"forkedFrom": {"sessionId": "%s"}}}\n["forkedFrom"]\n{"forkedFrom": "x"\n'
                     '{"forkedFrom": {"sessionId": "../x"}}\n' % FIRST)
        self.assertEqual(wi.forked_from(f), "")
        self.assertEqual(wi.forked_from(self.projects / "absent.jsonl"), "")


if __name__ == "__main__":
    unittest.main()
