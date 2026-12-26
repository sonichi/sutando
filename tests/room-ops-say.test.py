#!/usr/bin/env python3
"""room-ops `say` — post plain text into a room without mentioning anyone.

Lives in `tests/` rather than beside the module because the diff-coverage gate
discovers only `tests/*.test.py` (`scripts/coverage-gate.sh` -> `find tests -name
'*.test.py'`), the same reachability note `tests/room-ops-grant.test.py` carries.

The load-bearing assertion is that the posted body is the caller's string
VERBATIM. `mention` welds a resolved mxid onto the front of every body so the
peer's matcher fires; a `say` that kept doing that would silently ping someone on
every status line, and the bug would be invisible from the call site.

Run: python3 tests/room-ops-say.test.py
"""
import contextlib
import io
import json
import os
import pathlib
import sys
import unittest
import urllib.error
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ(ROOM_OPS_NO_LEDGER="1")

_ROOM_OPS = pathlib.Path(__file__).resolve().parents[1] / "skills" / "agent-room-ops"
sys.path.insert(0, str(_ROOM_OPS))
import say as sy  # noqa: E402

ROOM = "!r:ag2.space"
OPEN_GATE = {}


def _capture(status=200, parsed=None, raises=None):
    """Patch say's gateway seam; return the list that collects posted payloads."""
    calls = []

    def fake_http_json(method, url, headers, payload):
        calls.append({"method": method, "url": url, "payload": payload})
        if raises is not None:
            raise raises
        return status, (parsed if parsed is not None else {"event_id": "$evt"})

    ctx = mock.patch.multiple(
        sy,
        gateway=mock.Mock(return_value=("https://gw", {"h": "1"})),
        gate_allows=mock.Mock(return_value=True),
        load_gate=mock.Mock(return_value=OPEN_GATE),
        http_json=fake_http_json,
    )
    return ctx, calls


class SayPostsVerbatimTests(unittest.TestCase):
    def test_body_is_the_message_unprefixed(self):
        ctx, calls = _capture()
        with ctx:
            res = sy.say("deploy finished, 3 green", ROOM, agent_mxid="@me:hs")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(calls), 1)
        payload = calls[0]["payload"]
        # THE point of the subcommand: byte-for-byte, no mxid, no separator.
        self.assertEqual(payload["body"], "deploy finished, 3 green")
        self.assertEqual(payload["op"], "message")
        self.assertEqual(payload["room_id"], ROOM)
        self.assertEqual(res["event_id"], "$evt")

    def test_sends_no_mentions_key(self):
        ctx, calls = _capture()
        with ctx:
            sy.say("status line", ROOM, agent_mxid="@me:hs")
        # Present-but-empty would still be a behavioural claim to the broker;
        # `say` makes none.
        self.assertNotIn("mentions", calls[0]["payload"])

    def test_an_mxid_inside_the_message_is_not_re_prefixed(self):
        """A caller who writes an mxid owns it; say must not add a second one."""
        ctx, calls = _capture()
        with ctx:
            sy.say("@qingyun:ag2.space asked about this", ROOM, agent_mxid="@me:hs")
        self.assertEqual(calls[0]["payload"]["body"],
                         "@qingyun:ag2.space asked about this")

    def test_multiline_body_survives_intact(self):
        ctx, calls = _capture()
        with ctx:
            sy.say("line one\n\nline three", ROOM, agent_mxid="@me:hs")
        self.assertEqual(calls[0]["payload"]["body"], "line one\n\nline three")


class SayRefusesBeforePostingTests(unittest.TestCase):
    """Every refusal must happen with ZERO requests issued — a refusal that still
    posts is worse than no refusal, because the room already saw it."""

    def test_missing_room_id(self):
        ctx, calls = _capture()
        with ctx:
            res = sy.say("hello", "", agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "room_id required")
        self.assertEqual(res["state"], "not_sent")
        self.assertEqual(calls, [])

    def test_empty_message(self):
        ctx, calls = _capture()
        with ctx:
            res = sy.say("", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "message required")
        self.assertEqual(res["state"], "not_sent")
        self.assertEqual(calls, [])

    def test_whitespace_only_message(self):
        ctx, calls = _capture()
        with ctx:
            res = sy.say("   \n\t ", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertEqual(calls, [])

    def test_client_gate_denial_refuses_without_posting(self):
        """`say` inherits mention's authorization boundary — it does not widen it."""
        calls = []
        with mock.patch.multiple(
            sy,
            gateway=mock.Mock(return_value=("https://gw", {})),
            gate_allows=mock.Mock(return_value=False),
            load_gate=mock.Mock(return_value=OPEN_GATE),
            http_json=mock.Mock(side_effect=AssertionError("posted despite gate denial")),
        ):
            res = sy.say("should not appear", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertIn("gate denied", res["reason"])
        self.assertEqual(res["state"], "not_sent")
        self.assertEqual(calls, [])

    def test_no_gateway_configured(self):
        with mock.patch.multiple(
            sy,
            gateway=mock.Mock(return_value=(None, {})),
            gate_allows=mock.Mock(return_value=True),
            load_gate=mock.Mock(return_value=OPEN_GATE),
        ):
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no gateway configured")
        self.assertEqual(res["state"], "not_sent")


class SayAgentIdentityTests(unittest.TestCase):
    def test_agent_mxid_falls_back_to_the_environment(self):
        """Callers omit --agent constantly; the gate must still see an identity."""
        seen = {}
        ctx, _calls = _capture()
        with ctx, mock.patch.dict(os.environ, {"AGENT_MXID": "@env-agent:hs"}):
            sy.gate_allows.side_effect = lambda mxid, room, gate: seen.setdefault("mxid", mxid) or True
            sy.say("hello", ROOM)
        self.assertEqual(seen["mxid"], "@env-agent:hs")


class SayCliDispatchTests(unittest.TestCase):
    def test_room_ops_say_routes_to_say(self):
        """Pins the CLI wiring: `room_ops say <room> <msg>` reaches say.say."""
        import io
        import room_ops
        from contextlib import redirect_stdout
        with mock.patch.object(room_ops._say, "say",
                               return_value={"ok": True, "room_id": ROOM,
                                             "event_id": "$e", "reason": None}) as m:
            with redirect_stdout(io.StringIO()):
                rc = room_ops._main(["say", ROOM, "hi there"])
        self.assertEqual(rc, 0)
        # say() takes (message, room_id); the CLI takes (room_id, message).
        # reply_to rides as a keyword and is None when --reply-to is not given.
        m.assert_called_once_with("hi there", ROOM, None, reply_to=None)


class SayCliRefusalTests(unittest.TestCase):
    def run_cli(self, argv):
        import io
        import json
        import room_ops
        from contextlib import redirect_stdout
        out = io.StringIO()
        with mock.patch.object(room_ops._say, "say", side_effect=AssertionError("posted")), redirect_stdout(out):
            rc = room_ops._main(argv)
        return rc, json.loads(out.getvalue())

    def test_usage_refusals_say_nothing_was_sent(self):
        for argv in (["say", ROOM], ["say", ROOM, "--body-file", "/nonexistent/body.txt"],
                     ["say", ROOM, "hi", "--extra-content", "{bad"]):
            rc, res = self.run_cli(argv)
            self.assertNotEqual(rc, 0)
            self.assertEqual(res["state"], "not_sent", argv)


class SayNetworkFailureTests(unittest.TestCase):
    def test_http_error_degrades_and_does_not_raise(self):
        ctx, _calls = _capture(raises=urllib.error.HTTPError("u", 403, "forbidden", None, None))
        with ctx:
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertTrue(res["reason"])
        self.assertEqual(res["state"], "unknown", "it may have arrived")

    def test_url_error_is_reported_not_raised(self):
        ctx, _calls = _capture(raises=urllib.error.URLError("boom"))
        with ctx:
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertFalse(res["ok"])
        self.assertIn("network error", res["reason"])
        self.assertEqual(res["state"], "unknown")

    def test_done_when_an_event_id_comes_back(self):
        ctx, _calls = _capture(parsed={"event_id": "$evt"})
        with ctx:
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertEqual(res["state"], "done")
        self.assertEqual(res["event_id"], "$evt")

    def test_200_without_proof(self):
        """An answer that doesn't say it was taken is unknown; `ok` without an id is the server's own word for it."""
        for body, want in (({}, ("unknown", False)), (["not", "a", "dict"], ("unknown", False)),
                           ({"ok": False}, ("unknown", False)), ({"ok": True}, ("done", True))):
            with self.subTest(body=body):
                ctx, _calls = _capture(parsed=body)
                with ctx:
                    res = sy.say("hello", ROOM, agent_mxid="@me:hs")
                self.assertEqual((res["state"], res["ok"], res["event_id"]), (*want, None))
                self.assertIn("named no event" if want[1] else "not certain whether it arrived", res["reason"])

    def test_what_surely_did_not_go_out_is_not_sent(self):
        with mock.patch.object(sy, "gateway", return_value=("gateway.example", {})):
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertEqual((res["state"], res["ok"]), ("not_sent", False), "an address no request can be made of")
        body = io.BytesIO(b'{"error": "down", "posted": false}')
        ctx, _calls = _capture(raises=urllib.error.HTTPError("u", 503, "x", {}, body))
        with ctx:
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertEqual(res["state"], "not_sent")
        self.assertIn("down", res["reason"])

    def test_the_key_reaches_the_verb_and_a_mention_without_an_id_is_done(self):
        import mention
        import room_ops
        sent = []

        def post(method, url, headers, payload):
            sent.append(payload)
            return 200, {"ok": True}
        peer = "@peer:ag2.space"
        for mod, argv in ((sy, ["say", ROOM, "hello"]), (mention, ["mention", peer, "hello", ROOM])):
            out = io.StringIO()
            with self.subTest(argv[0]), mock.patch.object(mod, "http_json", post), contextlib.redirect_stdout(out), \
                    mock.patch.object(mod, "gateway", return_value=("https://gw.example", {})), \
                    mock.patch.object(room_ops, "_record"), mock.patch.object(mention, "resolve_user", return_value={
                        "ok": True, "mxid": peer, "candidates": [], "resolved_by": "directory"}):
                room_ops._main([*argv, "--key", "say:1"])
            said = json.loads(out.getvalue())
            self.assertEqual((said["state"], said["reason"], sent[-1]["dedupe_key"]), ("done", sy.NO_ID, "say:1"))

    def test_an_error_whose_body_breaks_off_is_unknown(self):
        err = urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO())
        err.read = mock.Mock(side_effect=OSError("cut"))
        with _capture(raises=err)[0]:
            self.assertEqual(sy.say("hello", ROOM, agent_mxid="@me:hs")["state"], "unknown")

    def test_a_refusal_after_an_unclear_try_is_still_unknown(self):
        answers = [TimeoutError("slow"), urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(b'{"error": "invalid message"}'))]
        with _capture()[0], mock.patch.object(sy, "http_json", side_effect=answers), mock.patch("time.sleep"), \
                mock.patch.object(sy.write_outcome, "knows_keys", lambda _url: True):
            res = sy.say("hello", ROOM, agent_mxid="@me:hs")
        self.assertEqual(res["state"], "unknown")
        self.assertIn("invalid message", res["reason"])

    def test_an_unknown_one_is_sent_again_under_its_key_only_where_the_server_knows_keys(self):
        for known, tries, again in ((True, 3, "same key: "), (False, 1, "look first: ")):
            ctx, calls = _capture(raises=TimeoutError("slow"))
            with self.subTest(known=known), ctx, mock.patch("time.sleep"), \
                    mock.patch.object(sy.write_outcome, "knows_keys", lambda _url: known):
                res = sy.say("hello", ROOM, agent_mxid="@me:hs")
                keys = {c["payload"]["dedupe_key"] for c in calls}
                self.assertEqual((len(calls), len(keys)), (tries, 1))
                self.assertTrue(res["again"].startswith(again), res)
                if known:
                    self.assertEqual(res["again"], again + keys.pop())
                    self.assertIn("--key", res["reason"])
                    sy.say("hello", ROOM, agent_mxid="@me:hs", key=res["again"].removeprefix(again))
                    self.assertEqual({c["payload"]["dedupe_key"] for c in calls}, {res["again"].removeprefix(again)})


class A2uiCardEnvTests(unittest.TestCase):
    """SUTANDO_WORKER_A2UI attaches a VALIDATED buttons card; anything that
    fails validation attaches nothing rather than riding the wire malformed."""

    _GOOD = ('{"type": "buttons", "prompt": "Pick one",'
             ' "options": [{"label": "A", "action": "choose A"}]}')

    def _card_sent(self, env_value):
        ctx, calls = _capture()
        env = {"SUTANDO_WORKER_A2UI": env_value, "SUTANDO_CORE_ID": "1"}
        with ctx, mock.patch.dict(os.environ, env, clear=False):
            sy.say("hi", ROOM, "@a:hs")
        self.assertEqual(len(calls), 1)
        return calls[0]["payload"].get("extra_content", {}).get("space.ag2.a2ui")

    def test_valid_card_rides_extra_content_normalized(self):
        card = self._card_sent(self._GOOD)
        self.assertEqual(card, {"version": "0.9", "type": "buttons",
                                "prompt": "Pick one",
                                "options": [{"label": "A", "action": "choose A"}]})

    def test_unparseable_json_attaches_nothing(self):
        self.assertIsNone(self._card_sent("{not json"))

    def test_wrong_type_attaches_nothing(self):
        self.assertIsNone(self._card_sent('{"type": "modal", "options": []}'))

    def test_option_missing_action_attaches_nothing(self):
        self.assertIsNone(self._card_sent(
            '{"type": "buttons", "options": [{"label": "A"}]}'))

    def test_empty_options_attaches_nothing(self):
        self.assertIsNone(self._card_sent('{"type": "buttons", "options": []}'))


if __name__ == "__main__":
    unittest.main(verbosity=2)
