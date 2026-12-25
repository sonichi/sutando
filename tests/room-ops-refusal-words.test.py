#!/usr/bin/env python3
"""A room op that is refused says why in the server's own words, and a web page in its place is named as such.

Every command goes through its real call with a stand-in answer; nothing is posted anywhere."""
import importlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "agent-room-ops"))
_gateway, display, events, grant, join, media, members, mention, react, read, resolve, rooms, say = (
    importlib.import_module(name) for name in (
        "_gateway", "display", "events", "grant", "join", "media", "members", "mention", "react", "read", "resolve", "rooms", "say"))

ROOM, ME, PEER = "!r:hs.example", "@me:hs.example", "@peer:hs.example"
GATEWAY = "https://gw.example/relay"
PAGE = ("<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head><body>Sorry, you have been blocked. "
        "Your IP: 203.0.113.7 <span>secret-looking-words</span></body></html>")
RAY = {"cf-ray": "8f1c2d3e4a5b6c7d-SFO", "Content-Type": "text/html; charset=UTF-8"}
BLOCKED = ("blocked before it reached gw.example (403 from Cloudflare, Ray ID 8f1c2d3e4a5b6c7d-SFO); the text may contain something "
           "its filter refuses, such as a command")
SILENT = "refused (403); the server gave no reason"
ANSWERS = (("its own words", json.dumps({"error": "platform grant missing"}), {}, "refused (403) (server said: platform grant missing)"),
           ("a block page", PAGE, RAY, BLOCKED), ("nothing", "", {}, SILENT), ("empty JSON", "{}", {}, SILENT),
           ("a router's plain text", "403: Forbidden", {"Content-Type": "text/plain"}, SILENT))


def refusal(code, body, headers):
    h = importlib.import_module("email.message").Message()
    for k, v in headers.items():
        h[k] = v
    return urllib.error.HTTPError(f"{GATEWAY}/v1/room", code, "x", h, io.BytesIO(body.encode()))


class Refused(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(_gateway, "account_refusal", lambda *a, **k: ""))
        for mod in (events, grant, join, media, members, mention, react, read, resolve, rooms, say):
            for name, stand_in in (("gateway", lambda *a, **k: (GATEWAY, {})), ("account_refusal", lambda *a, **k: "")):
                if hasattr(mod, name):
                    self.enterContext(mock.patch.object(mod, name, stand_in))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.picture = root / "a.png"
        self.picture.write_bytes(b"\x89PNG\r\n\x1a\n")

    def calls(self):
        yield "say", lambda: say.say(ROOM, "hello", ME, gate=None)["reason"]
        yield "mention", lambda: mention.mention(PEER, "hello", ROOM, ME, gate=None, agents=[])["reason"]
        yield "react", lambda: react.react(ROOM, "$e", "+", ME, gate=None)["reason"]
        yield "join", lambda: join.join_room(ROOM, ME, gate=None)["reason"]
        yield "members", lambda: members.room_members(ROOM, ME)["reason"]
        yield "rooms", lambda: rooms.joined_rooms(ME)["reason"]
        yield "read", lambda: read.read_room(ROOM, ME, gate=None)["reason"]
        yield "events subscribe", lambda: events.subscribe(ROOM, ["message.created"], agent_mxid=ME, gate=None)["reason"]
        yield "events pull", lambda: events.pull(cursor=5)["reason"]
        yield "agents", lambda: resolve.list_agents()["reason"]
        yield "resolve in the room", lambda: resolve.resolve_in_room("peer", ROOM)["reason"]

    def test_every_command_gives_the_servers_words_or_names_the_page(self):
        for name, call in self.calls():
            for how, body, headers, want in ANSWERS:
                with self.subTest(name, answer=how), \
                        mock.patch.object(_gateway.urllib.request, "urlopen", side_effect=refusal(403, body, headers)):
                    self.assertEqual(call(), want)

    def test_nothing_of_a_page_but_the_ray_id_is_quoted(self):
        for ray, shown in (("8f1c2d3e4a5b6c7d", True), ("", False), ("8f1c <b>words</b>", False), ("x" * 40, False)):
            with self.subTest(ray):
                _parsed, why = _gateway.error_answer(refusal(403, PAGE, {"cf-ray": ray}))
                self.assertEqual("Ray ID" in why, shown)
                for part in ("203.0.113.7", "secret", "<", "words"):
                    self.assertNotIn(part, why)

    def test_who_sent_a_page_and_what_is_none(self):
        for body, headers, code, want in (
                ("error code: 1010", {}, 403, "(403 from Cloudflare)"), ('{"title": "x", "cloudflare_error": true}', {}, 403, "(403 from Cloudflare)"),
                ("just a moment", {"cf-mitigated": "challenge"}, 403, "(403 from Cloudflare)"),
                ("<html>nginx</html>", RAY, 403, "(403 from something in between)"), ("x", {"Content-Type": "text/html"}, 403, "something in between"),
                (PAGE, RAY, 502, "HTTP 502 from Cloudflare, Ray ID 8f1c2d3e4a5b6c7d-SFO, not an answer from gw.example"),
                ("<html>nginx</html>", {}, 404, "HTTP 404 from something in between, not an answer from gw.example"),
                ("404: Not Found", {}, 404, "verb unimplemented (404)"), ("[1]", {}, 403, SILENT), ("[" * 60000, {}, 403, SILENT)):
            with self.subTest(body[:30], code=code):
                self.assertIn(want, _gateway.degrade_reason_from(refusal(code, body, headers)))

    def test_a_url_nobody_can_read_and_a_body_that_breaks_off_still_give_a_reason(self):
        err = refusal(403, PAGE, {})
        for url in (None, "http://[broken"):
            err = refusal(403, PAGE, {})
            err.url = url
            self.assertIn("blocked before it reached the server (403 from Cloudflare)", _gateway.degrade_reason_from(err))
        err = refusal(403, "", {})
        err.read = mock.Mock(side_effect=OSError("cut"))
        self.assertEqual(_gateway.degrade_reason_from(err), SILENT)

    def test_uploads_downloads_and_the_display_command_too(self):
        def display_error():
            return display._req(f"{GATEWAY}/v1/x", "t")[1].get("error")
        for how, body, headers, want in ANSWERS:
            with self.subTest(how), mock.patch.object(_gateway.urllib.request, "urlopen", side_effect=lambda *a, **k: (_ for _ in ()).throw(
                    refusal(403, body, headers))), mock.patch.object(media, "_path_allowed", lambda p: True), mock.patch.object(media, "ACTION_BODY_MAX", 10):
                self.assertEqual(media.fetch_media("mxc://hs.example/abc", ME, ROOM, gate=None)["reason"], want)
                self.assertEqual(media.send_media(ROOM, str(self.picture), ME, gate=None)["reason"], want)
                self.assertEqual(display_error(), {"its own words": "platform grant missing", "a block page": BLOCKED}.get(how))

    def test_a_grant_says_at_which_step_it_was_refused(self):
        for how, body, headers, want in ANSWERS:
            for ahead, step in (([], "read current policy failed"), ([(200, {"events": []})], "policy write failed")):
                with self.subTest(how, step=step), mock.patch.object(grant, "http_json", side_effect=[*ahead, refusal(403, body, headers)]):
                    self.assertEqual(grant.grant_room(ROOM, tiers={PEER: "guest"})["reason"], f"{step}: {want}")


if __name__ == "__main__":
    unittest.main()
