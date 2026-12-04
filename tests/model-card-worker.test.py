#!/usr/bin/env python3
"""A pool worker's own model card (skills/model-switch/scripts/model_card.py in a worker's DM).

- "/model" in the owner's DM with a worker gets that worker's card: posted as the worker's agent in that
  DM, its buttons carrying target `worker`, the model in use the worker's (its last accepted switch when
  newer than its run's launch, else its launch model), its records under state/workers/<id>/.
- A tap on it starts the worker's switch detached: switch-model.sh on the worker's session with
  `--target worker --shared-restore`, then `settle` for that worker; the outcome is told in the worker's words.
- Refusals say why: a Codex worker, a tap whose target is the core's, an unknown worker id.
- The core's card, in the core's DM, is unchanged (tests/model-card.test.py).

The Action call, the connection rows and the process launch are fakes; no network, no tmux, no switch.

Run: python3 tests/model-card-worker.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_CFG = tempfile.TemporaryDirectory()
os.environ["CLAUDE_CONFIG_DIR"] = _CFG.name

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "model-switch" / "scripts" / "model_card.py"
_spec = importlib.util.spec_from_file_location("model_card_worker", SCRIPT)
mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mc)
ac = mc.ac

connections = importlib.import_module("connections")
core_limit_hold = importlib.import_module("core_limit_hold")
quota_status = importlib.import_module("quota_status")

OWNER = "@owner:s.space"
CORE_DM, WORKER_DM = "!core-dm:s.space", "!worker-dm:s.space"
WID = "a" * 32
CORE = {"instance": "", "owner_mxid": OWNER, "agent_mxid": "@core.agent:s.space", "primary": True}
WROW = {"instance": "s-space-aaaaaaaa", "worker": WID, "owner_mxid": OWNER, "agent_mxid": "@w.agent:s.space"}
CHOICES = "opus=Opus;sonnet=Sonnet;fable=Fable"
RUN = {"id": "run-1", "seat": f"sutando-worker-{WID}", "runtime": "claude"}


def task(said, *, room=WORKER_DM, **extra):
    tail = {"source": "ag2space", "channel_id": room, "channel_kind": "dm", "user_id": OWNER, "access_tier": "owner",
            "source_message_id": "$ask", "task_id": "task-1", **extra}
    return "\n".join(["id: task-1", "task_layout: mid", f"task: {said}"]
                     + [f"{k}: {v}" for k, v in tail.items()]) + "\n"


class Fake:
    def __init__(self):
        self.calls = []

    def execute(self, action, arguments, *, operation_id, room_id):
        self.calls.append((action, arguments, operation_id, room_id))
        return {"result": {"event_id": f"$card{len(self.calls)}"}}

    def cards(self):
        return [c[1]["extra_content"][ac.CARD_KEY] for c in self.calls if c[0] == "room.message.send"]


class Base(unittest.TestCase):
    RUNTIME = "claude"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.fake, self.launched = Fake(), []
        manifest = self.ws / "manifest.json"
        manifest.write_text(json.dumps({"config": {mc.CHOICES_KEY: CHOICES}}))
        self.launch_record = {"model": "fable", "at": 1000.0}
        self.run_info = dict(RUN)
        dms = lambda row, ws=None: WORKER_DM if row.get("worker") else CORE_DM  # noqa: E731
        patches = [(mc, "MANIFEST", manifest), (mc, "core_runtime", lambda: "claude"),
                   (connections, "read_rows", lambda ws=None: [CORE, WROW]),
                   (connections, "owner_dm", dms),
                   (connections, "worker_identities", lambda w, ws=None: [WROW] if w == WID else []),
                   (quota_status, "worker_run", lambda ws, w: dict(self.run_info, runtime=self.RUNTIME) if w == WID else None),
                   (core_limit_hold, "seat_launch_run",
                    lambda ws, seat, run: (None, None, self.launch_record["model"]) if run == "run-1" else (None, None, None)),
                   (core_limit_hold, "seat_launch_at",
                    lambda ws, seat, run: self.launch_record["at"] if run == "run-1" else None)]
        for target, name, value in patches:
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(setattr, mc, "WORKER", "")

    def popen(self, argv, **kw):
        self.launched.append((argv, kw))
        return mock.Mock(pid=77)

    def run_(self, argv, core=WROW):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mc.main(["--workspace", str(self.ws)] + argv, core=core, popen=self.popen,
                         execute=self.fake.execute, sleep=lambda s: None)
        return rc, json.loads(out.getvalue())

    def switched(self, model, ts):
        path = self.ws / "state" / "workers" / WID / "model-switch.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"model": model, "accepted": True, "worker": WID, "ts": ts}))

    def tap(self, slug, *, target="worker"):
        """The owner's tap on the worker's card, posted first, as the platform delivers it."""
        rc, posted = self.run_(["post", "--room", WORKER_DM])
        assert rc == 0, posted
        title = slug.title()
        said = f"Switch this worker to {title}"
        path = self.ws / "task.txt"
        path.write_text(task(said, reply_to_event=posted["event_id"],
                             card_click=json.dumps({"card_id": mc.WORKER_CARD_ID, "action": said})))
        if target != "worker":
            real = ac.click_verdict

            def verdict(*a, **k):
                got = real(*a, **k)
                return got.__class__(**{**got.__dict__, "command": ac.Reply("model", target, slug, False)})
            with mock.patch.object(ac, "click_verdict", verdict):
                return self.run_(["reply", "--task-file", str(path)])
        return self.run_(["reply", "--task-file", str(path)])


class WorkerCard(Base):
    def test_model_in_a_worker_dm_posts_the_workers_own_card(self):
        rc, out = self.run_(["post", "--room", WORKER_DM, "--reply-to", "$ask"])
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        action, args, _, room = self.fake.calls[0]
        self.assertEqual((action, room), ("room.message.send", WORKER_DM))
        card, = self.fake.cards()
        self.assertEqual(card["id"], mc.WORKER_CARD_ID)
        self.assertEqual([(b["label"], b["reply"], b["command"], b["style"]) for b in card["buttons"]],
                         [("Opus", "Switch this worker to Opus", "card:model:worker:opus", "secondary"),
                          ("Sonnet", "Switch this worker to Sonnet", "card:model:worker:sonnet", "secondary"),
                          ("Fable", "Switch this worker to Fable", "card:model:worker:fable", "primary")])
        self.assertEqual(card["text"], "I'm using Fable. Pick a model to switch to.")
        self.assertIn("the core's model stays as it is", card["note"])
        self.assertTrue((self.ws / "state" / "workers" / WID / "model-card-choices.json").is_file())
        self.assertFalse((self.ws / "state" / "model-card-choices.json").exists(), "the core's record is untouched")

    def test_the_model_in_use_is_its_last_switch_only_when_newer_than_its_launch(self):
        self.launch_record = {"model": "fable", "at": time.time() - 60}
        self.switched("opus", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        mc.WORKER = WID
        self.assertEqual(mc.current_model(self.ws)["model"], "opus")
        self.switched("opus", "2001-01-01T00:00:00Z")
        self.assertEqual(mc.current_model(self.ws)["model"], "fable", "a switch before this run's launch is stale")
        self.run_info = {"id": "run-2", "seat": RUN["seat"]}
        self.assertEqual(mc.current_model(self.ws), {"model": None, "name": mc.DEFAULT_NAME, "source": None, "ts": None})

    def test_a_tap_records_the_attempt_and_starts_the_workers_switch_with_the_core_default_kept(self):
        rc, out = self.tap("opus")
        self.assertEqual((rc, out["status"], out["model"]), (0, "started", "opus"), out)
        (argv, kw), = self.launched
        self.assertEqual(argv[3], mc.DETACHED_WORKER)
        self.assertEqual(argv[5:], [str(mc.SWITCH), "opus", "180", str(self.ws / "state"), sys.executable,
                                    str(SCRIPT), str(self.ws), WORKER_DM, out["attempt"], WID, RUN["seat"]])
        self.assertIn('--session "${11}" --target worker --shared-restore', mc.DETACHED_WORKER)
        self.assertIn('--worker "${10}" settle', mc.DETACHED_WORKER)
        self.assertEqual(out["say"], "Switching this worker to Opus; it takes effect after this turn. "
                                     "I'll confirm here once it has switched.")
        rows = json.loads((self.ws / "state" / "workers" / WID / "model-card-outcome.json").read_text())["outcomes"]
        self.assertEqual([r["attempt"] for r in rows], [out["attempt"]])
        self.assertFalse((self.ws / "state" / "model-card-outcome.json").exists())

    def test_the_outcome_is_told_in_the_workers_words(self):
        mc.WORKER = WID
        self.assertEqual(mc.outcome(self.ws, "opus", 0), ("done", "Switched to Opus ✓"))
        state, words = mc.outcome(self.ws, "opus", 5)
        self.assertEqual(state, "error")
        self.assertIn("there was unsent text in this worker's input box", words)
        self.assertIn("I'm still using Fable", words)
        state, words = mc.outcome(self.ws, "opus", mc.DEFAULT_NOT_RESTORED_RC)
        self.assertEqual(state, "error")
        self.assertIn("Switched this worker to Opus, but the core's saved default could not be put back", words)
        self.assertIn("this worker's session could not be checked", mc.outcome(self.ws, "opus", 15)[1])

    def test_settle_for_a_worker_tells_it_in_the_workers_dm(self):
        rc, out = self.tap("sonnet")
        attempt = out["attempt"]
        rc, told = self.run_(["--worker", WID, "settle", "--room", WORKER_DM, "--model", "sonnet",
                              "--attempt", attempt, "--rc", "0"])
        self.assertEqual((rc, told["status"]), (0, "posted"), told)
        self.assertEqual(self.fake.calls[-1][3], WORKER_DM)


class Refusals(Base):
    def test_a_codex_worker_is_refused_with_why(self):
        self.RUNTIME = "codex"
        rc, out = self.run_(["post", "--room", WORKER_DM])
        self.assertEqual((rc, out["status"]), (2, "refused"))
        self.assertIn("Codex worker", out["why"])
        self.assertEqual(self.fake.calls, [])

    def test_a_tap_naming_the_core_on_a_workers_card_is_refused(self):
        rc, out = self.tap("opus", target="core")
        self.assertEqual((rc, out["status"]), (2, "refused"))
        self.assertEqual(out["why"], mc.GONE)
        self.assertEqual(self.launched, [])

    def test_a_codex_workers_tap_is_refused_too(self):
        rc, posted = self.run_(["post", "--room", WORKER_DM])
        self.RUNTIME = "codex"
        path = self.ws / "task.txt"
        path.write_text(task("Switch this worker to Opus", reply_to_event=posted["event_id"]))
        rc, out = self.run_(["reply", "--task-file", str(path)])
        self.assertEqual((rc, out["status"]), (2, "refused"))
        self.assertEqual(self.launched, [])

    def test_a_worker_posts_through_its_own_connection(self):
        mc.WORKER = WID
        seen = []
        handoff = mock.Mock(worker_actions=lambda row: seen.append(row) or mock.Mock(execute="exec"))
        with mock.patch.dict(sys.modules, {"pool_room_handoff": handoff}):
            self.assertEqual(mc._execute(self.ws, WROW["instance"]), "exec")
        self.assertEqual(seen, [WROW])
        with self.assertRaises(LookupError):
            mc._worker_row(self.ws, "s-space-other")

    def test_a_bad_worker_id_is_refused(self):
        rc, out = self.run_(["--worker", "../x", "status"])
        self.assertEqual((rc, out["why"]), (2, "that is not a worker id"))

    def test_a_room_that_is_no_workers_dm_is_the_cores_card(self):
        rc, out = self.run_(["post", "--room", CORE_DM], core=CORE)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.fake.cards()[0]["id"], mc.CARD_ID)
        self.assertEqual(mc.WORKER, "")

    def test_a_worker_with_no_single_dm_connection_says_so(self):
        mc.WORKER = WID
        with mock.patch.object(connections, "worker_identities", lambda w, ws=None: []):
            with self.assertRaises(LookupError):
                mc._core(self.ws)


class LaunchTime(unittest.TestCase):
    def test_when_a_workers_run_was_launched(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            core_limit_hold.record_launch_account(ws, None, 1234.0, seat="sutando-worker-x", config_dir=None, run="r1")
            self.assertEqual(core_limit_hold.seat_launch_at(ws, "sutando-worker-x", "r1"), 1234.0)
            self.assertIsNone(core_limit_hold.seat_launch_at(ws, "sutando-worker-x", "r2"))
            self.assertIsNone(core_limit_hold.seat_launch_at(ws, "sutando-worker-x", ""))


if __name__ == "__main__":
    unittest.main()
