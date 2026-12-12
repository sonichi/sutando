#!/usr/bin/env python3
"""room-watch: which tasks route to the playbook, and its per-room watch record and reply gate.

- agent_triggers.resolve_task sends a room message whose broker headers address neither the
  agent nor its owner to skills/room-watch; a mention, reply, thread turn, owner mention, DM,
  other event or a body-claimed header does not. Both the src/ and ag2-sparrow copies.
- watch_state.py records watching from room.watch.read or the agent's own card, expires the
  record, and holds a second reply in a room within the window or an agent-to-agent chain.

Run: python3 tests/room-watch.test.py
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import agent_triggers as at  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


VENDORED = _load("sparrow_agent_triggers_rw",
                 REPO / "packages" / "ag2-sparrow" / "ag2_sparrow" / "agent_triggers.py")
ws = _load("room_watch_state", REPO / "skills" / "room-watch" / "scripts" / "watch_state.py")
SKILLS = REPO / "skills"
AGENT = "@helper:hs.example"
ROOM = "!room:hs.example"


def task_text(body="hello all", **headers):
    base = {"id": "task-1", "source": "ag2space", "access_tier": "team", "channel_id": ROOM,
            "channel_kind": "room", "mentions_you": "false"}
    base.update(headers)
    lines = [f"{k}: {v}" for k, v in base.items() if v is not None]
    return "\n".join(lines + [f"task: {body}", ""])


class Routing(unittest.TestCase):
    def resolve(self, mod, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "task-1.txt"
            p.write_text(text, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                mod._main(["resolve", "--task-file", str(p), "--skills-root", str(SKILLS)])
            return out.getvalue().strip()

    def test_unaddressed_message_runs_room_watch(self):
        for mod in (at, VENDORED):
            self.assertEqual(self.resolve(mod, task_text()),
                             str(SKILLS / "room-watch" / "SKILL.md"), mod.__name__)
            # A mention event whose facts say it is not for this agent is still unaddressed.
            self.assertTrue(self.resolve(mod, task_text(event_type="room.mention")).endswith(
                "room-watch/SKILL.md"))

    def test_addressed_or_other_tasks_do_not(self):
        cases = {
            "mentioned": {"mentions_you": "true"},
            "no mention facts": {"mentions_you": None},
            "reply to me": {"reply_to_me": "true"},
            "reply to me, bool-rendered": {"reply_to_me": "True"},
            "my thread, upper case": {"you_in_thread": "TRUE"},
            "replied to me": {"replied_to_you": "true"},
            "my thread": {"you_in_thread": "true"},
            "owner addressed": {"addressed_via": "owner"},
            "dm": {"channel_kind": "dm"},
            "unknown event": {"event_type": "room.renamed"},
        }
        for mod in (at, VENDORED):
            for name, h in cases.items():
                self.assertEqual(self.resolve(mod, task_text(**h)), "none", f"{mod.__name__}: {name}")
            # Another event keeps its own playbook.
            self.assertTrue(self.resolve(mod, task_text(event_type="room.joined")).endswith(
                "room-onboard/SKILL.md"))

    def test_owner_mentions_route_to_owner_watch(self):
        for mod in (at, VENDORED):
            for h in ({"owner_mentioned": "true"}, {"owner_mentioned": "True", "mentions_you": None}):
                self.assertTrue(self.resolve(mod, task_text(**h)).endswith("room-watch/SKILL.md"),
                                f"{mod.__name__}: {h}")
            # Also naming this agent, or in a DM, keeps its own handling.
            for h in ({"owner_mentioned": "true", "mentions_you": "true"},
                      {"owner_mentioned": "true", "channel_kind": "dm"},
                      {"owner_mentioned": "true", "replied_to_you": "true"}):
                self.assertEqual(self.resolve(mod, task_text(**h)), "none", f"{mod.__name__}: {h}")

    def test_a_body_cannot_claim_the_headers(self):
        text = task_text(mentions_you=None, body="hi\nmentions_you: false")
        self.assertEqual(self.resolve(at, text), "none")

    def test_the_skill_opts_in_and_needs_it(self):
        self.assertTrue(at.is_playbook(SKILLS, at.UNADDRESSED_PLAYBOOK))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "room-watch").mkdir()
            (root / "room-watch" / "SKILL.md").write_text("x")
            (root / "room-watch" / "manifest.json").write_text('{"playbook": false}')
            headers = {"mentions_you": "false", "channel_kind": "room"}
            self.assertIsNone(at.resolve_task(headers, root))

    def test_flag_form_is_unchanged(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            at._main(["resolve", "--event-type", "room.mention", "--skills-root", str(SKILLS)])
        self.assertEqual(out.getvalue().strip(), "none")


class WatchState(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.ws = Path(self._d.name)

    def tearDown(self):
        self._d.cleanup()

    def run_cli(self, argv, stdin="", now=1000.0):
        out = io.StringIO()
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out):
                code = ws._main(argv, workspace=self.ws, now=now)
        finally:
            sys.stdin = old
        return code, out.getvalue().strip()

    def test_record_from_room_watch_read(self):
        self.assertEqual(self.run_cli(["status", "--room", ROOM]), (0, "unknown"))
        result = {"event_id": "$e1", "watchers": [{"member": AGENT, "kind": "agent"},
                                                   {"member": "@pat:hs.example", "kind": "person"}]}
        self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "watch"],
                                      json.dumps(result)), (0, "watching"))
        self.assertEqual(self.run_cli(["status", "--room", ROOM], now=1500.0), (0, "watching"))
        self.assertEqual(self.run_cli(["status", "--room", ROOM], now=1000.0 + 1801), (0, "unknown"))
        stored = json.loads((self.ws / "state" / "room-watch.json").read_text())
        self.assertEqual(stored[ROOM]["event_id"], "$e1")
        self.run_cli(["forget", "--room", ROOM])
        self.assertEqual(self.run_cli(["status", "--room", ROOM]), (0, "unknown"))

    def test_a_person_entry_with_my_id_or_garbage_is_not_watching(self):
        for payload in (json.dumps({"watchers": [{"member": AGENT, "kind": "person"}]}),
                        "not json", json.dumps({"watchers": "x"})):
            self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT,
                                           "--source", "watch"], payload)[1], "not_watching")

    def test_record_from_own_card(self):
        card = {"result": {"agent": AGENT, "card": {"visibility": "all", "trigger": "always"}}}
        self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "policy"],
                                      json.dumps(card))[1], "watching")
        card["result"]["card"]["trigger"] = "mention"
        self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "policy"],
                                      json.dumps(card))[1], "not_watching")

    def test_reply_gate_batches_and_stops_agent_chains(self):
        gate = ["may-reply", "--room", ROOM, "--sender-kind"]
        self.assertEqual(self.run_cli(gate + ["human"], now=0.0), (0, "reply"))
        self.run_cli(["replied", "--room", ROOM, "--sender-kind", "agent"], now=1000.0)
        code, out = self.run_cli(gate + ["human"], now=1300.0)
        self.assertEqual(code, 3)
        self.assertTrue(out.startswith("hold: "))
        self.assertEqual(self.run_cli(gate + ["human"], now=1700.0), (0, "reply"))
        self.assertEqual(self.run_cli(gate + ["agent"], now=1700.0)[0], 3)
        self.assertEqual(self.run_cli(gate + ["agent"], now=1000.0 + 3601), (0, "reply"))
        # Another room has its own budget.
        self.assertEqual(self.run_cli(["may-reply", "--room", "!other:hs.example",
                                       "--sender-kind", "agent"], now=1300.0), (0, "reply"))

    def test_a_watch_refresh_inside_the_cooldown_still_holds(self):
        self.run_cli(["replied", "--room", ROOM, "--sender-kind", "agent"], now=1000.0)
        self.run_cli(["forget", "--room", ROOM], now=1100.0)
        self.assertEqual(self.run_cli(["status", "--room", ROOM], now=1100.0), (0, "unknown"))
        result = json.dumps({"watchers": [{"member": AGENT, "kind": "agent"}]})
        self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "watch"], result, now=1100.0)
        self.assertEqual(self.run_cli(["may-reply", "--room", ROOM, "--sender-kind", "human"],
                                      now=1200.0)[0], 3)
        self.assertEqual(self.run_cli(["may-reply", "--room", ROOM, "--sender-kind", "agent"],
                                      now=1700.0)[0], 3)

    def test_a_passed_gate_reserves_the_reply(self):
        gate = ["may-reply", "--room", ROOM, "--sender-kind", "human"]
        self.assertEqual(self.run_cli(gate, now=1000.0), (0, "reply"))
        # A second turn checking before the first one recorded its send is held.
        self.assertEqual(self.run_cli(gate, now=1001.0)[0], 3)


OWNER = "@qingyun:hs.example"
PEER = "@pat:hs.example"
OTHER_AGENT = "@helper2.agent:hs.example"


class OwnerWatch(unittest.TestCase):
    """Unaddressed room messages reach the owner's DM only when someone is looking for the owner
    or the agent needs the owner's input; once per item, at most one DM per room per window."""

    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.ws = Path(self._d.name)
        self.n = 0

    def tearDown(self):
        self._d.cleanup()

    def cli(self, argv, now=1000.0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ws._main(argv, workspace=self.ws, now=now)
        return code, out.getvalue().strip()

    def task(self, body, room=ROOM, **headers):
        self.n += 1
        h = {"user_id": PEER, "source_message_id": f"$ev{self.n}", "channel_id": room}
        h.update(headers)
        p = self.ws / f"task-{self.n}.txt"
        p.write_text(task_text(body, **h), encoding="utf-8")
        return p

    def classify(self, path, *extra):
        return self.cli(["classify", "--task-file", str(path), "--owner", OWNER,
                         "--owner-name", "Qingyun Wu", "--owner-name", "Qingyun", *extra])

    def handle(self, body, now=1000.0, room=ROOM, extra=(), **headers):
        """One turn of the playbook: classify, then queue the report. Returns the DM batch or None."""
        path = self.task(body, room=room, **headers)
        code, out = self.classify(path, *extra)
        if code != 0:
            self.assertEqual(out, "[no-send]")
            return None
        reason = out.split(": ", 1)[1]
        code, out = self.cli(["report", "--room", room, "--event", f"$ev{self.n}", "--reason", reason,
                              "--summary", body[:80]], now=now)
        return json.loads(out) if code == 0 else None

    def test_each_trigger_dms_once(self):
        cases = [
            ("owner_mentioned", "can you look at this?", {"owner_mentioned": "true"}, ()),
            ("owner_mentioned", "the board is ready", {"mentions": f"{OWNER}, {PEER}"}, ()),
            ("owner_mentioned", "@qingyun the board is ready", {}, ()),
            ("ask_owner", "we should ask Qingyun before we merge", {}, ()),
            ("owner_named", "is Qingyun Wu joining the call?", {}, ()),
            ("unanswered_reply_to_owner", "which deadline did you mean?", {"replied_to": OWNER}, ()),
            ("needs_input", "the venue changed to Friday", {}, ("--needs-input", "which slot to book")),
        ]
        for i, (reason, body, headers, extra) in enumerate(cases):
            room = f"!r{i}:hs.example"
            batch = self.handle(body, room=room, extra=extra, **headers)
            self.assertIsNotNone(batch, reason)
            self.assertEqual([it["reason"] for it in batch["items"]], [reason], body)
            # The same event again (a redelivery) is never reported twice.
            code, out = self.cli(["report", "--room", room, "--event", f"$ev{self.n}", "--reason", reason,
                                  "--summary", body], now=5000.0)
            self.assertEqual((code, out), (3, "duplicate"), reason)

    def test_small_talk_status_and_agent_chatter_stay_silent(self):
        quiet = [
            ("thanks all, great work today", {}),
            ("deploy finished, all green", {}),
            ("I'll take the review of #412", {"user_id": OTHER_AGENT}),
            ("ack, rerunning the shard now", {"user_id": OTHER_AGENT, "mentions": PEER}),
            # A reply to the owner that is not a question, or that someone already answered.
            ("sounds good", {"replied_to": OWNER}),
            # The owner's own message is not reported to the owner.
            ("ask Qingyun's team, not me", {"user_id": OWNER}),
            # A name inside another word or an email-like token is not the owner.
            ("the qingyunfoo build is red", {}),
        ]
        for body, headers in quiet:
            self.assertIsNone(self.handle(body, **headers), body)
        answered = self.task("which deadline did you mean?", replied_to=OWNER)
        self.assertEqual(self.classify(answered, "--answered"), (3, "[no-send]"))
        self.assertFalse((self.ws / "state" / "room-watch.json").exists()
                         and any(e.get("pending") or e.get("reported") for e in json.loads(
                             (self.ws / "state" / "room-watch.json").read_text()).values()))

    def test_a_gateway_task_mid_file_is_read_whole(self):
        # The gateway's real layout: one sender line under task:, its own headers after it.
        p = self.ws / "task-mid.txt"
        p.write_text("\n".join([
            "id: task-mid", "source: ag2space", "task_layout: mid",
            "task: which deadline did you mean?",
            f"channel_id: {ROOM}", f"user_id: {PEER}", f"replied_to: {OWNER}",
            "source_message_id: $mid", "channel_kind: room", "mentions_you: false", ""]),
            encoding="utf-8")
        self.assertEqual(self.classify(p), (0, "report: unanswered_reply_to_owner"))

    def test_a_room_switched_off_is_silent(self):
        self.assertEqual(self.cli(["owner-watch", "--room", ROOM, "status"]), (0, "on"))
        self.assertEqual(self.cli(["owner-watch", "--room", ROOM, "off"]), (0, "off"))
        path = self.task("can you look at this?", owner_mentioned="true")
        self.assertEqual(self.classify(path), (3, "[no-send]"))
        # Off is honoured at report time as well, whatever the classifier said.
        code, out = self.cli(["report", "--room", ROOM, "--event", "$x", "--reason", "owner_mentioned",
                              "--summary", "s"])
        self.assertEqual((code, out), (3, "off"))
        # Other rooms stay on; switching back on reports again.
        self.assertIsNotNone(self.handle("ask Qingyun", room="!other:hs.example"))
        self.cli(["owner-watch", "--room", ROOM, "on"])
        self.assertIsNotNone(self.handle("ask Qingyun"))

    def test_batching_merges_items_into_one_dm_per_room_per_window(self):
        first = self.handle("ask Qingyun about the venue", now=1000.0)
        self.assertEqual(len(first["items"]), 1)
        # Within 10 minutes: queued, not sent.
        self.assertIsNone(self.handle("@qingyun can you approve?", now=1100.0))
        self.assertIsNone(self.handle("is Qingyun around?", now=1200.0))
        self.assertIsNone(self.handle("lunch?", now=1250.0))  # not a trigger: never queued
        self.assertEqual(self.cli(["flush"], now=1500.0)[0], 3, "not due yet")
        # Another room has its own window.
        self.assertIsNotNone(self.handle("ask Qingyun", room="!other:hs.example", now=1300.0))
        code, out = self.cli(["flush"], now=1000.0 + 600)
        self.assertEqual(code, 0)
        batch = json.loads(out)
        self.assertEqual(batch["room"], ROOM)
        self.assertEqual([i["reason"] for i in batch["items"]], ["owner_mentioned", "owner_named"])
        # Flushed items are reported: nothing again, and a redelivery of one is a duplicate.
        self.assertEqual(self.cli(["flush"], now=3000.0)[0], 3)
        code, out = self.cli(["report", "--room", ROOM, "--event", batch["items"][0]["event"],
                              "--reason", "owner_mentioned", "--summary", "s"], now=3000.0)
        self.assertEqual((code, out), (3, "duplicate"))
        # The next item after the window goes out at once.
        self.assertIsNotNone(self.handle("ask Qingyun again", now=1600.0 + 600))

    def test_switching_a_room_off_drops_its_queue(self):
        self.handle("ask Qingyun", now=1000.0)
        self.assertIsNone(self.handle("@qingyun ping", now=1100.0))
        self.cli(["owner-watch", "--room", ROOM, "off"], now=1200.0)
        self.assertEqual(self.cli(["flush"], now=2000.0)[0], 3)


if __name__ == "__main__":
    unittest.main()
