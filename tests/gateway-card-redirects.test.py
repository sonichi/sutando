#!/usr/bin/env python3
"""A card whose post is answered with a redirect. The redirect answers the post, so nothing at its target says what
became of the card: it is not asked, and the card is sent again under its own key. Real servers on this computer."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gw, _READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})
from ag2_sparrow import connector_cards as cc, human_action  # noqa: E402

manager_mod, _projector, _replies = gw._hitl_modules()
schema = sys.modules[manager_mod.__name__.rsplit(".", 1)[0] + ".schema"]
DM = "!dm:example.org"
# What the target of the redirect answers. Each of these said something about the card when it was followed.
SAYS = {"not found": (404, b'{"error": "not found"}'), "bad request": (400, b'{"error": "bad"}'),
        "not in this room": (403, b'{"error": "send failed: sender is not in this room (HTTP 403)"}'),
        "refused in a 200": (200, b'{"ok": false, "error": "no"}'), "a page": (200, b"<html>hello</html>"),
        "nothing": (200, b"{}"), "taken, with another event": (200, b'{"ok": true, "event_id": "$other"}')}


class Room(ThreadingHTTPServer):
    """The gateway and its homeserver: one event for each key. While `redirect` is set it answers with that, after it
    `lands` the card or not."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.redirect, self.lands, self.says = None, True, SAYS["not found"]
        self.events, self.keys, self.asked, self.gets = {}, {}, [], 0
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def take(self, payload):
        key = payload.get("dedupe_key")
        if key not in self.keys:
            event = f"$e{len(self.keys)}"
            self.keys[key] = event
            if payload["op"] == "edit":
                self.events[payload["event_id"]] = payload["body"]
            else:
                self.events[event] = payload["body"]
        return {"ok": True, "event_id": self.keys[key]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def answer(self, code, body, **headers):
        self.send_response(code)
        for name, value in {"Content-Length": str(len(body)), "Content-Type": "application/json", **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.gets += 1
        self.answer(*self.server.says)

    def do_POST(self):
        room, payload = self.server, json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        room.asked.append(payload)
        if room.redirect is None:
            return self.answer(200, json.dumps(room.take(payload)).encode())
        if room.lands:
            room.take(payload)
        code, where = room.redirect
        self.answer(code, b"", Location=where)


class Cards(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.room, self.other, self.now = Room(), Room(), 1_800_000_000.0
        for server in (self.room, self.other):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.logs = []
        for name, value in {"_STATE": self.state, "URL": self.url(self.room), "TOKEN": "invented", "_log": self.logs.append,
                            "_hitl_send_hold": lambda _p: None, "_card_before_owner": lambda *_a: None,
                            "resolve_destination": lambda *_a, **_k: DM}.items():
            p = mock.patch.object(gw, name, value)
            p.start()
            self.addCleanup(p.stop)
        gw._hitl_backoff_reset()

    @staticmethod
    def url(server):
        return f"http://127.0.0.1:{server.server_port}"

    def places(self):
        """Where a redirect may lead."""
        return {"the same host": self.url(self.room) + "/elsewhere", "another host": self.url(self.other) + "/v1/room",
                "plain http": f"http://localhost:{self.other.server_port}/v1/room", "itself": self.url(self.room) + "/v1/room"}

    # The two kinds of card, each new and changed.
    def decision(self, changed):
        manager = manager_mod.HitlManager(manager_mod.HitlStore(manager_mod.default_store(self.state.parent)))
        req = manager.create(schema.HumanRequirement(kind="choice", runtime="claude", message="answer me", guard="g",
                                                     actions=[schema.Action(id="ok", kind="answer", label="OK")]))

        def drive():
            gw._hitl_backoff_reset()
            try:
                gw._project_hitl(log=self.logs.append)
            except Exception as e:  # noqa: BLE001 - the caller backs off and drives again
                self.logs.append(repr(e))
        if changed:
            drive()
            manager.resolve(req.id)
        return drive

    def agent_card(self, changed):
        ac, _ = cc._core()

        def queue(text, edit=""):
            card = ac.build("model-switch", "pending", title="Model", body="Pick", text=text, buttons=[
                ac.button("Opus", "reply", reply="Switch to Opus", command=ac.reply("model", "agent", "opus"))])
            cc.queue(self.state, DM, f"Model: {text}", card[1] if isinstance(card, tuple) else card, now=self.now, edit=edit)
        poster = cc.Poster(self.state, self.sender(), log=self.logs.append, clock=lambda: self.now)

        def drive():
            self.now += 61
            poster.sweep()
        queue("one")
        if changed:
            drive()
            (event,) = self.room.events
            queue("two", event)
        return drive

    def sender(self):
        """What the bridge gives its card poster."""
        made = []
        with mock.patch.object(cc, "Poster", lambda _state, post, **_k: made.append(post) or mock.Mock()), \
                mock.patch.object(gw.threading, "Thread", lambda **_k: mock.Mock()):
            gw._start_agent_cards()
        return made[0]

    def test_a_redirect_says_nothing_about_the_card(self):
        """Once, whether the card had landed or not: one card in the end, never a second one, and the target is not asked."""
        for kind in (self.decision, self.agent_card):
            for changed in (False, True):
                for place in self.places():
                    for says in SAYS:
                        for lands in (True, False):
                            with self.subTest(card=kind.__name__, changed=changed, to=place, target_says=says, landed=lands):
                                self.doCleanups()
                                self.setUp()
                                drive = kind(changed)
                                self.room.says = self.other.says = SAYS[says]
                                self.room.redirect, self.room.lands = (302, self.places()[place]), lands
                                drive()
                                self.room.redirect = None
                                drive()
                                drive()
                                self.assertEqual(len(self.room.events), 1, self.room.events)
                                words = {("decision", False): "answer me", ("decision", True): "Resolved",
                                         ("agent_card", False): "one", ("agent_card", True): "two"}[kind.__name__, changed]
                                self.assertIn(words, *self.room.events.values())
                                self.assertEqual((self.room.gets, self.other.gets), (0, 0), "the target was asked")
                                keys = {p["dedupe_key"] for p in self.room.asked}
                                self.assertEqual(len(keys), 2 if changed else 1, "sent under another key")


    def test_a_question_from_the_human_action_bridge_follows_the_same_rule(self):
        for says in SAYS:
            for lands in (True, False):
                with self.subTest(target_says=says, landed=lands):
                    self.doCleanups()
                    self.setUp()
                    folder = self.state / "human-actions"
                    folder.mkdir()
                    (folder / "ha_1.json").write_text(json.dumps({"action_id": "ha_1", "status": "pending", "questions": [
                        {"question": "Go?", "options": [{"label": "Yes"}, {"label": "No"}]}]}))
                    poster = self.question_poster()
                    self.room.says, self.room.lands = SAYS[says], lands
                    self.room.redirect = (302, self.places()["the same host"])
                    poster.sweep()
                    poster.sweep()
                    self.room.redirect = None
                    poster.sweep()
                    poster.sweep()
                    self.assertEqual(self.room.gets, 0, "the target was asked")
                    self.assertEqual([p.get("dedupe_key") for p in self.room.asked], ["human-action:ha_1"] * 3)
                    kept = json.loads((folder / "ha_1.json").read_text())["card_event_id"]
                    self.assertEqual([kept], list(self.room.events), "the event kept is not the card's")

    def question_poster(self):
        """The poster as the bridge makes it, without its threads."""
        made, env = [], {"SPARROW_EVENTS": "1", "SPARROW_HA_OWNER": "@owner:example.org", "SPARROW_HA_ROOM": DM}
        real = human_action.CardPoster
        with mock.patch.dict(gw.os.environ, env), mock.patch.object(gw, "_EVENT_CHANNEL", None), \
                mock.patch.object(gw.threading, "Thread", lambda **_k: mock.Mock()), \
                mock.patch.object(human_action, "CardPoster", lambda *a, **k: made.append(real(*a, **k)) or made[0]):
            gw._maybe_start_event_channel()
        return made[0]

    def test_each_kind_of_redirect(self):
        for kind in (self.decision, self.agent_card):
            for changed in (False, True):
                for code in (301, 302, 303, 307, 308):
                    with self.subTest(card=kind.__name__, changed=changed, code=code):
                        self.doCleanups()
                        self.setUp()
                        drive = kind(changed)
                        self.room.redirect = (code, self.places()["the same host"])
                        drive()
                        self.room.redirect = None
                        drive()
                        self.assertEqual((len(self.room.events), self.room.gets), (1, 0))

    def test_a_redirect_that_stays(self):
        """The owner sees what had landed, and nothing else; an agent card ends as unsure, which its sender can read."""
        for kind in (self.decision, self.agent_card):
            for changed in (False, True):
                for lands in (True, False):
                    with self.subTest(card=kind.__name__, changed=changed, landed=lands):
                        self.doCleanups()
                        self.setUp()
                        drive = kind(changed)
                        before = len(self.room.asked)
                        self.room.redirect, self.room.lands = (302, self.places()["itself"]), lands
                        for _ in range(12):
                            drive()
                        self.assertEqual((len(self.room.events), self.room.gets), (int(lands or changed), 0))
                        self.assertEqual(len({p["dedupe_key"] for p in self.room.asked[before:]}), 1)
                        if kind == self.agent_card:
                            said = [cc.outcome(self.state, p.name) for p in self.state.joinpath(*cc.OUTCOMES).iterdir()]
                            self.assertEqual(sorted(said), ["posted", "unsure"] if changed else ["unsure"])

    def test_an_agent_card_waits_between_its_tries(self):
        drive = self.agent_card(False)
        self.room.redirect = (302, self.places()["another host"])
        sends = []
        for wait in (61, 1, 5, 5, 5):           # the pauses are 5 s, then 10 s
            self.now += wait - 61
            drive()
            sends.append(len(self.room.asked))
        self.assertEqual(sends, [1, 1, 2, 2, 3])


if __name__ == "__main__":
    unittest.main()
