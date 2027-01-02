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
            self.assertTrue(self.resolve(mod, task_text(owner_mentioned="true")).endswith(
                "owner-mention/SKILL.md"), mod.__name__)
            # Another event keeps its own playbook.
            self.assertTrue(self.resolve(mod, task_text(event_type="room.joined")).endswith(
                "room-onboard/SKILL.md"))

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

    def test_a_quiet_watch_goes_by_its_watch_mode_alone(self):
        for card, verdict in (({"visibility": "all", "trigger": "mention", "watchMode": "observe"}, "watching"),
                              ({"watchMode": "observe"}, "watching"), ({"visibility": "all", "trigger": "mention"}, "not_watching"),
                              ({"visibility": "all", "trigger": "mention", "watchMode": "loud"}, "not_watching")):
            self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "policy"],
                                          json.dumps({"agent": AGENT, "card": card}))[1], verdict, card)
        other = json.dumps({"agent": "@other:hs.example", "card": {"watchMode": "observe"}})
        self.assertEqual(self.run_cli(["record", "--room", ROOM, "--agent", AGENT, "--source", "policy"], other)[1], "not_watching")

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


if __name__ == "__main__":
    unittest.main()
