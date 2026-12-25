#!/usr/bin/env python3
"""A room op that is refused says why in the server's own words, and a web page in its place is named as such.

Every command goes through its real call with a stand-in answer; nothing is posted anywhere."""
import contextlib
import http.client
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
BLOCKED = "refused by something in between (403 from Cloudflare, Ray ID 8f1c2d3e4a5b6c7d-SFO)"
UNSURE = "; it is not certain whether it arrived"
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

    def writes(self):
        yield "say", lambda: say.say(ROOM, "hello", ME, gate=None)["reason"]
        yield "mention", lambda: mention.mention(PEER, "hello", ROOM, ME, gate=None, agents=[])["reason"]
        yield "react", lambda: react.react(ROOM, "$e", "+", ME, gate=None)["reason"]
        yield "join", lambda: join.join_room(ROOM, ME, gate=None)["reason"]
        yield "events subscribe", lambda: events.subscribe(ROOM, ["message.created"], agent_mxid=ME, gate=None)["reason"]
        yield "events unsubscribe", lambda: events.unsubscribe(ROOM, agent_mxid=ME, gate=None)["reason"]
        yield "send a file", lambda: self.big_file()["reason"]

    def reads(self):
        yield "members", lambda: members.room_members(ROOM, ME)["reason"]
        yield "rooms", lambda: rooms.joined_rooms(ME)["reason"]
        yield "read", lambda: read.read_room(ROOM, ME, gate=None)["reason"]
        yield "events list", lambda: events.subscriptions(ME)["reason"]
        yield "events pull", lambda: events.pull(cursor=5)["reason"]
        yield "agents", lambda: resolve.list_agents()["reason"]
        yield "resolve in the room", lambda: resolve.resolve_in_room("peer", ROOM)["reason"]
        yield "fetch", lambda: media.fetch_media("mxc://hs.example/abc", ME, ROOM, gate=None)["reason"]

    def big_file(self):
        with mock.patch.object(media, "_path_allowed", lambda p: True), mock.patch.object(media, "ACTION_BODY_MAX", 10):
            return media.send_media(ROOM, str(self.picture), ME, gate=None)

    def test_every_command_gives_the_servers_words_or_says_who_answered(self):
        for calls, unsure in ((self.writes, UNSURE), (self.reads, "")):
            for name, call in calls():
                for how, body, headers, want in ANSWERS:
                    with self.subTest(name, answer=how), \
                            mock.patch.object(_gateway.urllib.request, "urlopen", side_effect=refusal(403, body, headers)):
                        self.assertEqual(call(), want + unsure if want == BLOCKED else want)

    def test_a_write_that_went_through_behind_a_page_is_never_called_unsent(self):
        for name, call in self.writes():
            done = []

            def accepted(req, timeout=None):
                done.append(req.full_url)
                raise refusal(403, PAGE, RAY)
            with self.subTest(name), mock.patch.object(_gateway.urllib.request, "urlopen", accepted):
                why = call()
                self.assertEqual((len(done), why), (1, BLOCKED + UNSURE))
                for word in ("before", "nothing was", "again", "reword"):
                    self.assertNotIn(word, why)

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
                ("", {"cf-mitigated": "challenge", "cf-ray": "8f1c2d3e4a5b6c7d"}, 403, "(403 from Cloudflare, Ray ID 8f1c2d3e4a5b6c7d)"),
                ("", {"cf-ray": "8f1c2d3e4a5b6c7d", "Server": "cloudflare"}, 403, SILENT),
                ("<html>nginx</html>", RAY, 403, "refused by something in between (403 with a web page)"), ("x", {"Content-Type": "text/html"}, 403, "(403 with a web page)"),
                (PAGE, RAY, 502, "answered by something in between (502 from Cloudflare, Ray ID 8f1c2d3e4a5b6c7d-SFO)"),
                ("<html>nginx</html>", {}, 404, "refused by something in between (404 with a web page)"),
                ("404: Not Found", {}, 404, "verb unimplemented (404)"), ("[1]", {}, 403, SILENT), ("[" * 60000, {}, 403, SILENT)):
            with self.subTest(body[:30], code=code):
                self.assertIn(want, _gateway.degrade_reason_from(refusal(code, body, headers)))

    def test_long_words_of_the_server_are_cut_and_nothing_that_counts_goes_with_them(self):
        long, mark = "why " * 5000, "… (cut, 20000 characters in all"
        for code, body, starts, ends in ((403, {"error": long}, "refused (403) (server said: why ", "))"), (401, {"error": long}, "auth failed", "(401) (server said: "),
                                         (404, {"error": long}, "why ", ", HTTP 404)"), (500, {"error": long, "errcode": "M_UNKNOWN"}, "why ", ", M_UNKNOWN, HTTP 500)"),
                                         (400, {"error": long, "code": "x" * 90}, "why ", ", HTTP 400)")):
            with self.subTest(code):
                why = _gateway.degrade_reason_from(refusal(code, json.dumps(body), {}))
                self.assertTrue(why.startswith(starts), why[:80])
                self.assertIn(mark, why)
                self.assertIn(ends, why)
                self.assertLess(len(why), _gateway.WORDS_MAX + 200)
        self.assertEqual(_gateway.server_words({"error": "x" * _gateway.WORDS_MAX}), "x" * _gateway.WORDS_MAX, "whole up to the limit")
        self.assertIn("Ray ID 8f1c2d3e4a5b6c7d-SFO", _gateway.degrade_reason_from(refusal(403, PAGE + long, RAY), write=True))

    def test_every_command_cuts_what_an_answer_with_200_says(self):
        long = json.dumps({"error": "why " * 5000, "errcode": "M_X"}).encode()
        calls = (lambda: members.room_members(ROOM, ME), lambda: rooms.joined_rooms(ME), lambda: events.subscriptions(ME),
                 lambda: resolve.resolve_in_room("peer", ROOM), lambda: grant.grant_room(ROOM, tiers={PEER: "guest"}))
        for call in calls:
            with mock.patch.object(_gateway, "http_request", return_value=(200, long, {})):
                why = call()["reason"]
            self.assertIn("… (cut, 20000 characters in all", str(why).replace("19999", "20000"))
            self.assertLess(len(why), 700)

    def test_a_body_that_breaks_off_still_gives_a_reason(self):
        err = refusal(403, "", {})
        err.read = mock.Mock(side_effect=OSError("cut"))
        self.assertEqual(_gateway.degrade_reason_from(err), SILENT)

    def test_a_proxys_404_is_no_proof_that_the_server_lacks_the_op(self):
        for body, headers, lacks in ((PAGE, RAY, False), ("<html>nginx</html>", {}, False), ("404: Not Found", {}, True), ("", {}, True)):
            with self.subTest(body[:20]), mock.patch.object(_gateway.urllib.request, "urlopen", side_effect=refusal(404, body, headers)):
                self.assertEqual(resolve.resolve_in_room("peer", ROOM)["unsupported"], lacks)

    def test_a_grant_says_at_which_step_it_was_refused(self):
        for how, body, headers, want in ANSWERS:
            for ahead, step in (([], "read current policy failed"), ([(200, {"events": []})], "policy write failed")):
                with self.subTest(how, step=step), mock.patch.object(grant, "http_json", side_effect=[*ahead, refusal(403, body, headers)]):
                    self.assertEqual(grant.grant_room(ROOM, tiers={PEER: "guest"})["reason"], f"{step}: {want}" + (UNSURE if ahead and want == BLOCKED else ""))


class ReadThenWrite(unittest.TestCase):
    """A command that adds to what is there writes only once it has read what is there."""

    OLD = {"description": "kept", "names": {"w1": "Scout"}}
    UNREAD = ((403, PAGE, RAY), (403, '{"errcode": "M_FORBIDDEN"}', {}), (404, "<html>nginx</html>", {}), (404, "404: Not Found", {}), (404, "", {}),
              (500, "{}", {}), (502, PAGE, RAY), (200, "<html>sign in</html>", {}), (200, "[1]", {}), (0, "", {}), (200, "", {}), (200, " \n", {}),
              (200, "null", {}), (200, '{"descr', {}), (200, '{"error": "try later"}', {}), (200, '{"errcode": "M_UNKNOWN"}', {}),
              (200, '{"errcode": "M_NOT_FOUND"}', {}), (200, '{"ok": false}', {}),
              (200, '{"description": "kept", "error": "partly read"}', {}),
              (200, '{"space.ag2.identity": {"description": "kept"}, "errcode": "M_UNKNOWN"}', {}),
              # Objects of somebody in between, and settings with nothing that says whose they are.
              (200, '{"cloudflare_error": true}', {}), (200, '{"message": "try later", "status": 503}', {}), (200, '{"ok": true}', {}), (200, "{}", {}),
              (200, json.dumps(OLD), {}), (200, json.dumps([OLD]), {}),
              # A server that does not know the read.
              (404, '{"errcode": "M_UNRECOGNIZED"}', {}), (405, '{"errcode": "M_UNRECOGNIZED"}', {}))

    @staticmethod
    def state(*display, create=True):
        """The read of a room's state, with these events for the display settings."""
        events = [{"type": "m.room.create", "state_key": "", "room_id": ROOM, "event_id": "$c", "content": {"room_version": "10"}}] * create
        events += [{"type": "m.room.member", "state_key": ME, "content": {"membership": "join"}}]
        return 200, json.dumps(events + [{"type": "space.ag2.display", "state_key": "", **e} for e in display]), {}

    def display(self, answer, *flags, put=None, room=ROOM):
        """(exit code, what display.py printed, the bodies it wrote) when its read gets `answer` = (status, body, headers)."""
        wrote, self.asked = [], []

        def server(req, timeout=None):
            status, body, headers = answer
            self.asked.append((req.get_method(), req.full_url))
            if req.get_method() == "PUT":
                wrote.append(json.loads(req.data))
                status, body, headers = put or (200, "{}" if "/profile/" in req.full_url else '{"event_id": "$e:hs.example"}', {})
            if not status:
                raise urllib.error.URLError("down")
            if not 200 <= status < 300:
                raise refusal(status, body, headers)
            resp = mock.MagicMock(status=status)
            resp.__enter__.return_value = resp
            resp.read.return_value = body.encode()
            return resp
        env = {"MATRIX_HS_URL": "https://hs.example", "MATRIX_AS_TOKEN": "t", "AGENT_MXID": ME, "ROOM_OPS_GATE": "/nonexistent-gate.json"}
        out = io.StringIO()
        with mock.patch.dict(display.os.environ, env), mock.patch.object(display.urllib.request, "urlopen", server), \
                contextlib.redirect_stdout(out):
            code = display.main([room, "--stripe", "on", *flags])
        return code, json.loads(out.getvalue()), wrote

    def test_display_reads_the_rooms_state_list_and_writes_its_own_event(self):
        room, me = "https://hs.example/_matrix/client/v3/rooms/%21r%3Ahs.example/state", "%40me%3Ahs.example"
        event, own = f"{room}/space.ag2.display/?user_id={me}", f"https://hs.example/_matrix/client/v3/profile/{me}/space.ag2.identity?user_id={me}"
        absent = (404, '{"errcode": "M_NOT_FOUND"}', {})
        for flags, read, asked in (((), self.state(), [("GET", f"{room}?user_id={me}"), ("PUT", event)]), (("--clear",), self.state(), [("PUT", event)]),
                                   (("--profile",), absent, [("GET", own), ("PUT", own)])):
            self.assertEqual((self.display(read, *flags)[0], self.asked), (0, asked), flags)

    def test_the_state_of_another_room_is_not_this_rooms(self):
        whole = {"type": "space.ag2.display", "state_key": "", "content": self.OLD}
        made = {"type": "m.room.create", "state_key": "", "content": {}, "event_id": "$abcDEF_123-x"}
        named = "!abcDEF_123-x"          # room version 12: the id of the event that made the room, with no server
        read = lambda *events: (200, json.dumps(list(events)), {})  # noqa: E731
        for name, room, answer, taken in (
                ("this room", ROOM, read({**made, "room_id": ROOM}, whole), True), ("version 12, named", named, read({**made, "room_id": named}, whole), True),
                ("version 12, not named", named, read(made, whole), True), ("another room", ROOM, read({**made, "room_id": "!x:hs.example"}, whole), False),
                ("no room named", ROOM, read(made, whole), False), ("another version 12 room", "!other", read(made, whole), False),
                ("no id at all", ROOM, read({k: v for k, v in made.items() if k != "event_id"}, whole), False),
                ("a room that is none", ROOM, read({**made, "room_id": 7}, whole), False),
                ("one event of another room", ROOM, read({**made, "room_id": ROOM}, {**whole, "room_id": "!x:hs.example"}), False),
                ("each names this room", ROOM, read({**made, "room_id": ROOM}, {**whole, "room_id": ROOM}), True)):
            with self.subTest(name):
                code, said, wrote = self.display(answer, room=room)
                self.assertEqual((code, wrote), (0, [{**self.OLD, "stripe": True}]) if taken else (1, []))
                if not taken:
                    self.assertIn("try again later", said["reason"])

    def test_only_a_200_is_an_answer_and_only_the_empty_key_is_the_rooms(self):
        whole, other = {"content": self.OLD}, {"content": {"later": 1}, "state_key": "other"}
        for status in (201, 202, 206):
            code, said, wrote = self.display((status, *self.state(whole)[1:]))
            self.assertEqual((code, wrote), (1, []), status)
            code, said, wrote = self.display((status, json.dumps({"space.ag2.identity": self.OLD}), {}), "--profile")
            self.assertEqual((code, wrote), (1, []), status)
            for flags, read, receipt in (((), self.state(), '{"event_id": "$e:hs.example"}'), (("--profile",), (404, '{"errcode": "M_NOT_FOUND"}', {}), "{}")):
                code, said, wrote = self.display(read, *flags, put=(status, receipt, {}))
                self.assertEqual((code, said["ok"], len(wrote), UNSURE in said["reason"]), (1, False, 1, True), status)
        for events in ((whole, other), (other, whole)):
            self.assertEqual(self.display(self.state(*events))[::2], (0, [{**self.OLD, "stripe": True}]))
        code, _said, wrote = self.display((200, json.dumps({"space.ag2.identity": self.OLD, "ok": False}), {}), "--profile")
        self.assertEqual((code, wrote), (1, []), "a field beside ok: false")

    def test_display_writes_nothing_over_settings_it_could_not_read(self):
        for answer in self.UNREAD:
            for flags in ((), ("--profile",)):
                with self.subTest(answer[:2], flags=flags):
                    code, said, wrote = self.display(answer, *flags)
                    self.assertEqual((code, said["ok"], wrote), (1, False, []))
                    self.assertIn("nothing was written", said["reason"])
        for odd in ('{"space.ag2.identity": "odd"}', '{"displayname": "x"}'):
            code, _said, wrote = self.display((200, odd, {}), "--profile")
            self.assertEqual((code, wrote), (1, []), odd)
        whole = {"content": self.OLD}
        for name, answer in (("no event that made the room", self.state(create=False)), ("settings without it", self.state(whole, create=False)),
                             ("no content", self.state({})), ("a content that is none", self.state({"content": None})), ("two of them", self.state(whole, whole)),
                             ("a list of nothing", (200, "[]", {})), ("a room nobody knows", (404, '{"errcode": "M_NOT_FOUND"}', {}))):
            code, _said, wrote = self.display(answer)
            self.assertEqual((code, wrote), (1, []), name)

    def test_fields_display_does_not_know_are_kept(self):
        for old in ({"later": {"a": 1}}, {"later": [1], "description": "kept"}, {"stripe": False, "x": None}):
            with self.subTest(old):
                self.assertEqual(self.display(self.state({"content": old}))[::2], (0, [{**old, "stripe": True}]))
                own = json.dumps({"space.ag2.identity": old})
                self.assertEqual(self.display((200, own, {}), "--profile")[::2], (0, [{"space.ag2.identity": {**old, "stripe": True}}]))

    def test_display_adds_to_what_it_read_and_starts_from_none_only_when_that_is_known(self):
        missing = (404, '{"errcode": "M_NOT_FOUND", "error": "Event not found."}', {})
        old = self.state({"content": self.OLD})
        for answer, flags, want in ((old, (), {**self.OLD, "stripe": True}), (self.state(), (), {"stripe": True}), (self.state({"content": {}}), (), {"stripe": True}),
                                    (self.state({"content": {"later": 1}, "state_key": "other"}), (), {"stripe": True}),
                                    ((403, PAGE, RAY), ("--clear",), {"stripe": True}), (old, ("--clear",), {"stripe": True})):
            with self.subTest(answer[0], flags=flags):
                self.assertEqual(self.display(answer, *flags)[::2], (0, [want]))
        own = (200, json.dumps({"space.ag2.identity": self.OLD}), {})
        for answer, want in ((own, {**self.OLD, "stripe": True}), (missing, {"stripe": True}), ((200, '{"space.ag2.identity": {}}', {}), {"stripe": True})):
            self.assertEqual(self.display(answer, "--profile")[::2], (0, [{"space.ag2.identity": want}]))

    def test_a_display_write_behind_a_page_or_without_an_answer_may_have_arrived(self):
        for put, says in (((403, PAGE, RAY), BLOCKED + UNSURE), ((0, "", {}), UNSURE)):
            code, said, wrote = self.display(self.state(), put=put)
            self.assertEqual((code, len(wrote)), (1, 1))
            self.assertTrue(said["resp"]["error"].endswith(says), said)

    def test_a_read_that_breaks_off_writes_nothing(self):
        for broken in (http.client.IncompleteRead(b'{"descr'), http.client.RemoteDisconnected("gone"), TimeoutError("slow")):
            sent, out = [], io.StringIO()

            def server(req, timeout=None):
                sent.append(req.get_method())
                resp = mock.MagicMock(status=200)
                resp.__enter__.return_value = resp
                resp.read.side_effect = broken
                return resp
            env = {"MATRIX_HS_URL": "https://hs.example", "MATRIX_AS_TOKEN": "t", "AGENT_MXID": ME, "ROOM_OPS_GATE": "/nonexistent-gate.json"}
            with mock.patch.dict(display.os.environ, env), mock.patch.object(display.urllib.request, "urlopen", server), \
                    contextlib.redirect_stdout(out):
                self.assertEqual((display.main([ROOM, "--stripe", "on"]), sent), (1, ["GET"]), broken)

    def test_a_read_says_later_unless_the_server_itself_refused_or_holds_no_settings_there(self):
        broken = (http.client.IncompleteRead(b'[{"type'), http.client.RemoteDisconnected("gone"), TimeoutError("slow"), ConnectionResetError("reset"),
                  urllib.error.URLError(TimeoutError("slow")))
        passing = [(status, body, {}) for status in (408, 429, 500, 502, 503, 504) for body in ("{}", '{"errcode": "M_UNKNOWN"}')]
        # What is not the server's own: a page, no JSON, nothing at all, and an object that does not say what it is.
        passing += [(502, PAGE, RAY), (0, "", {}), (403, PAGE, RAY), (404, "<html>nginx</html>", {}), (404, "", {}), (404, "404: Not Found", {}), (403, "{}", {}),
                    *((200, body, {}) for body in ("", " ", "<html>sign in</html>", "plain", "null", "{}", "[]", '{"cloudflare_error": true}', '{"ok": true}',
                                                   '{"error": "try later"}', '{"errcode": "M_UNKNOWN"}', json.dumps(self.OLD)))]
        refused = [(403, '{"errcode": "M_FORBIDDEN"}', {}), (404, '{"errcode": "M_UNRECOGNIZED"}', {}), (401, '{"errcode": "M_UNKNOWN_TOKEN"}', {})]
        env = {"MATRIX_HS_URL": "https://hs.example", "MATRIX_AS_TOKEN": "t", "AGENT_MXID": ME, "ROOM_OPS_GATE": "/nonexistent-gate.json"}
        for flags in ((), ("--profile",)):
            told = [(answer[:2], self.display(answer, *flags)) for answer in passing]
            for why in broken:
                out = io.StringIO()
                with mock.patch.dict(display.os.environ, env), mock.patch.object(display.urllib.request, "urlopen", side_effect=why), \
                        contextlib.redirect_stdout(out):
                    code = display.main([ROOM, "--stripe", "on", *flags])
                told.append((repr(why), (code, json.loads(out.getvalue()), [])))
            for what, (code, said, wrote) in told:
                with self.subTest(what, flags=flags):
                    self.assertEqual((code, wrote), (1, []))
                    self.assertIn("nothing was written; try again later", said["reason"])
                    self.assertNotIn("clear", said["reason"])
            own = lambda value: (200, json.dumps({"space.ag2.identity": value}), {})  # noqa: E731
            odd = [own("odd"), own(None), own([1])] if flags else [self.state({"content": None}), self.state({}), self.state({"content": self.OLD}, {"content": {}})]
            for answers, says, never in ((refused, "refused to show the current settings, so nothing was written", ("clear", "later")),
                                         (odd, "the settings there could not be interpreted, so nothing was written; look at the room's display or try again", ("clear", "later"))):
                for answer in answers:
                    with self.subTest(answer[:2], flags=flags):
                        code, said, wrote = self.display(answer, *flags)
                        self.assertEqual((code, wrote), (1, []))
                        self.assertIn(says, said["reason"])
                        for word in never:
                            self.assertNotIn(word, said["reason"])

    def test_a_display_write_is_done_only_when_the_answer_says_so(self):
        receipt = '{"event_id": "$e:hs.example"}'
        others = ("", "<html>x</html>", '{"errcode": "M_FORBIDDEN", "error": "no"}', '{"ok": false}', '{"ok": true}', '{"cloudflare_error": true}',
                  '{"event_id": ""}', '{"event_id": "e"}', '{"event_id": "$a b"}', '{"event_id": 7}', "[]", "null",
                  # A receipt that contradicts itself.
                  '{"event_id": "$e:hs.example", "error": "try later"}', '{"event_id": "$e:hs.example", "errcode": "M_UNKNOWN"}',
                  '{"event_id": "$e:hs.example", "ok": false}', '{"event_id": "$e:hs.example", "cloudflare_error": true}')
        absent = (404, '{"errcode": "M_NOT_FOUND"}', {})
        for flags, read, done, unsure in (((), self.state(), receipt, (*others, "{}")), (("--profile",), absent, "{}", (*others, receipt))):
            for body in (done, *unsure):
                code, said, wrote = self.display(read, *flags, put=(200, body, {}))
                self.assertEqual((code, said["ok"], len(wrote), UNSURE in said.get("reason", "")),
                                 (0, True, 1, False) if body == done else (1, False, 1, True), (flags, body))

    def test_a_refusal_in_the_servers_words_is_no_uncertain_one(self):
        code, said, _wrote = self.display(self.state(), put=(403, '{"errcode": "M_FORBIDDEN", "error": "no power"}', {}))
        self.assertEqual((code, said["status"], said["resp"]["error"]), (1, 403, "no power"))
        for headers in ({}, {"Server": "cloudflare", "cf-ray": "8f1c2d3e4a5b6c7d-SFO"}):
            for body in ('{"error": "no power"}', '{"error": "the cloudflare page is not yours"}'):
                why = _gateway.degrade_reason_from(refusal(403, body, headers), write=True)
                self.assertTrue(why.startswith("refused (403) (server said: "), why)
                self.assertNotIn(UNSURE, why)

    def test_what_came_of_a_grant_is_said_as_the_answer_says_it(self):
        for wrote, ok, says in (({"event_id": "$e"}, True, None), ({}, True, "not confirmed"), (None, True, "not confirmed"),
                                ({"ok": False}, False, "policy write failed"), ({"errcode": "M_FORBIDDEN"}, False, "M_FORBIDDEN")):
            with self.subTest(wrote), mock.patch.object(grant, "gateway", return_value=(GATEWAY, {})), \
                    mock.patch.object(grant, "http_json", side_effect=[(200, {"events": []}), (200, wrote)]):
                res = grant.grant_room(ROOM, tiers={PEER: "guest"})
                self.assertEqual(res["ok"], ok)
                self.assertIn(says or "", res.get("reason") or "")

    def test_grant_reads_an_empty_answer_of_the_real_gateway_as_unread(self):
        for body in (b"", b"{}", b'{"error": "get_state failed (HTTP 500)"}', b'{"events": [], "ok": false}', b'{"events": [], "errcode": "M_UNKNOWN"}'):
            with self.subTest(body), mock.patch.object(grant, "gateway", return_value=(GATEWAY, {})), \
                    mock.patch.object(_gateway, "http_request", return_value=(200, body, {})) as asked:
                self.assertFalse(grant.grant_room(ROOM, tiers={PEER: "guest"})["ok"])
                self.assertEqual(asked.call_count, 1, "only the read")
        with mock.patch.object(grant, "gateway", return_value=(GATEWAY, {})), \
                mock.patch.object(_gateway, "http_request", side_effect=[(200, b'{"events": []}', {}), (200, b'{"event_id": "$e"}', {})]):
            self.assertTrue(grant.grant_room(ROOM, tiers={PEER: "guest"})["ok"])

    def test_grant_writes_nothing_over_a_policy_it_could_not_read(self):
        policy = {"type": grant.POLICY_TYPE, "state_key": ""}
        for got in ({}, [], None, "x", {"ok": False}, {"events": None}, {"events": {}}, {"events": ["x"]}, {"events": [{**policy, "content": None}]},
                    {"events": [policy]}):
            with self.subTest(got), mock.patch.object(grant, "gateway", return_value=(GATEWAY, {})), \
                    mock.patch.object(grant, "http_json", return_value=(200, got)) as asked:
                res = grant.grant_room(ROOM, tiers={PEER: "guest"})
                self.assertFalse(res["ok"])
                self.assertIn("nothing was written", res["reason"])
                self.assertEqual(asked.call_count, 1, "only the read")


if __name__ == "__main__":
    unittest.main()
