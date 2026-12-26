#!/usr/bin/env python3
"""What became of a write: done, not_sent, refused or unknown (src/write_outcome.py). Unknown is never done."""
from __future__ import annotations

import http.client
import io
import json
import socket
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import write_outcome as wo  # noqa: E402

GATE = "https://gateway.example.org"


def http(code, body=b"", **headers):
    body = json.dumps(body).encode() if isinstance(body, dict) else body
    return urllib.error.HTTPError(GATE, code, "x", {k.replace("_", "-"): v for k, v in headers.items()}, io.BytesIO(body))


class Cut(io.BytesIO):
    def read(self, *_a):
        raise http.client.IncompleteRead(b"{")


class CutError(urllib.error.HTTPError):
    def __init__(self):
        super().__init__(GATE, 403, "x", {}, io.BytesIO())

    def read(self, *_a):
        raise http.client.IncompleteRead(b"{")


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class OutcomeTest(unittest.TestCase):
    ANSWERS = {
        "an event id": (b'{"event_id": "$e"}', "done"),
        "ok without an id": (b'{"ok": true}', "done"),
        "an empty answer": (b"", "unknown"),
        "an empty object": (b"{}", "unknown"),
        "a web page": (b"<html>sign in</html>", "unknown"),
        "a cut answer": (Cut(), "unknown"),
        "accepted with an error": ({"ok": False, "error": "no"}, "unknown"),
        "an error, nothing posted": ({"error": "no", "posted": False}, "refused"),
        "refused by the server": (http(400, {"error": "invalid room"}), "refused"),
        "signed out": (http(401, {"error": "unauthorized"}), "refused"),
        "not in the room, no word on what was posted": (
            http(403, {"error": "send failed: sender is not in this room (HTTP 403)"}), "unknown"),
        "not in the room, nothing posted": (
            http(403, {"error": "send failed: sender is not in this room (HTTP 403)", "posted": False}), "refused"),
        "a 403 web page": (http(403, b"<html>blocked</html>"), "unknown"),
        "a filter's own JSON": (http(403, {"cloudflare_error": True, "error": "1020"}), "unknown"),
        "the server can't tell": (http(409, {"error": "outcome unknown: x", "reason": "outcome_unknown",
                                             "posted": "unknown", "idempotent": True}), "unknown"),
        "not now": (http(429, {"error": "too many"}, Retry_After="7"), "not_sent"),
        "not now, by a web page": (http(429, b"<html>"), "unknown"),
        "408": (http(408, {"error": "x"}), "unknown"), "425": (http(425, {"error": "x"}), "unknown"),
        "down, nothing posted": (http(503, {"error": "x", "posted": False}), "not_sent"),
        "not now, nothing posted": (http(429, {"error": "x", "posted": False}, Retry_After="30"), "not_sent"),
        "nothing posted, no other word": (http(500, {"posted": False}), "not_sent"),
        "refused, but posted": (http(400, {"error": "x", "posted": True}), "unknown"),
        "redirected": (http(302), "unknown"), "a 5xx": (http(502, {"error": "x"}), "unknown"),
        "no connection": (urllib.error.URLError(ConnectionRefusedError(61, "x")), "not_sent"),
        "no such host": (urllib.error.URLError(socket.gaierror(8, "x")), "not_sent"),
        "a timeout": (TimeoutError("x"), "unknown"), "a reset": (ConnectionResetError(54, "x"), "unknown"),
        "anything else": (RuntimeError("x"), "unknown"),
        "an error page cut on its way": (CutError(), "unknown"),
        "not now, without a time": (http(429, {"error": "too many"}), "not_sent"),
        "too deep to read": (b"[" * 200000, "unknown"), "a list": (b"[]", "unknown"),
    }

    @staticmethod
    def fresh(answer):
        """An error's body is read once, so each use gets its own."""
        if type(answer) is urllib.error.HTTPError:
            answer.fp.seek(0)
            return urllib.error.HTTPError(GATE, answer.code, "x", answer.headers, io.BytesIO(answer.fp.getvalue()))
        return answer

    def post(self, answer, *, known=True, later=b'{"event_id": "$e"}', took=0.0):
        """(outcome, the bodies sent, the seconds it took): `answer` first, then `later`."""
        clock, sent, answer = Clock(), [], self.fresh(answer)

        def opener(req, timeout):
            sent.append(json.loads(req.data))
            clock.now += took
            got = answer if len(sent) == 1 else later
            if isinstance(got, Exception):
                raise got
            return got if isinstance(got, io.BytesIO) else io.BytesIO(json.dumps(got).encode() if isinstance(got, dict) else got)
        with mock.patch.object(wo, "knows_keys", lambda _url: known):
            out = wo.post_message(GATE, {"op": "message", "body": "hello"}, {}, opener=opener, clock=clock, sleep=clock.sleep)
        return out, sent, clock.now

    def test_each_answer(self):
        for name, (answer, state) in self.ANSWERS.items():
            with self.subTest(name):
                out, sent, _ = self.post(answer, known=False)
                self.assertEqual((out.state, out.done, len(sent)), (state, state == "done", 1))
                self.assertEqual(wo.NOT_CERTAIN in out.words("Look."), state == "unknown", out.words("Look."))
        for name, wait in (("not now", 7.0), ("not now, nothing posted", 30.0), ("not now, without a time", wo.WAIT_S)):
            self.assertEqual(self.post(self.ANSWERS[name][0], known=False)[0].wait_s, wait)

    def test_only_an_unknown_one_is_sent_again_and_only_where_the_key_is_known(self):
        for name, (answer, state) in self.ANSWERS.items():
            for known in (True, False):
                with self.subTest(name, known=known):
                    _out, sent, _ = self.post(answer, known=known)
                    self.assertEqual(len(sent), 2 if state == "unknown" and known else 1)
                    self.assertEqual(sent[0], sent[-1], "the same again, key included")

    def test_after_an_unclear_try_only_done_is_believed(self):
        for name, later, state in (("no connection", self.ANSWERS["no connection"][0], "unknown"), ("not now", http(429, {"error": "x"}), "unknown"),
                                   ("refused", http(400, {"error": "no"}), "unknown"), ("done", b'{"event_id": "$e"}', "done")):
            with self.subTest(name):
                out, sent, _ = self.post(TimeoutError("x"), later=later)
                self.assertEqual((out.state, len(sent), out.wait_s), (state, 2, 0.0))
                self.assertEqual(wo.NOT_CERTAIN in out.words(), state == "unknown")

    def test_what_no_request_can_carry_is_not_sent_and_nothing_raises(self):
        for url, payload in (("gateway.example", {}), ("", {}), (None, {}), (GATE, {"body": object()})):
            with self.subTest(url=url):
                self.assertEqual(wo.post_message(url, payload, {}).state, "not_sent")
                saved = []
                self.assertEqual(wo.create_room(url, payload, {}, save=lambda *a: saved.append(a)).state, "not_sent")
                self.assertEqual(saved, [])

    def test_one_call_ends_within_its_time(self):
        for took in (0.0, 9.0, 15.0):
            with self.subTest(took=took):
                out, sent, spent = self.post(TimeoutError("x"), later=TimeoutError("x"), took=took)
                self.assertEqual(out.state, "unknown")
                self.assertLessEqual(spent, wo.TOTAL_S + 1)
                self.assertEqual(len(sent), {0.0: 3, 9.0: 2, 15.0: 2}[took])

    def test_each_call_has_a_key_of_its_own_unless_it_is_given_one(self):
        keys = [self.post(b'{"ok": true}')[1][0]["dedupe_key"] for _ in range(2)]
        self.assertNotEqual(*keys)
        out = []
        wo.post_message(GATE, {"op": "message"}, {}, key="mine",
                        opener=lambda req, timeout: out.append(json.loads(req.data)) or io.BytesIO(b'{"ok": true}'))
        self.assertEqual(out[0]["dedupe_key"], "mine")

    def test_a_room_is_asked_for_once_and_written_down_before_and_after(self):
        for answer, state, after in ((b'{"room_id": "!r:x"}', "done", [("!r:x", False)]), (b'{"ok": true}', "unknown", []),
                                     (http(502), "unknown", []), (http(400, {"error": "no"}), "refused", [("", False)])):
            saved = []

            def opener(req, timeout):
                self.assertEqual(saved, [("", True)], "before the request")
                if isinstance(answer, Exception):
                    raise answer
                return io.BytesIO(answer)
            with self.subTest(answer=answer), mock.patch.object(wo, "knows_keys", lambda _url: True):
                got = wo.create_room(GATE, {"op": "create"}, {}, opener=opener, save=lambda *a: saved.append(a))
                self.assertEqual((got.state, saved), (state, [("", True), *after]))

        def full(room, unsure):
            raise OSError("disk full")
        self.assertEqual(wo.create_room(GATE, {}, {}, opener=None, save=full).state, "not_sent", "nothing was asked")
        self.assertTrue(wo.create_room(GATE, {}, {}, opener=lambda *a, **k: io.BytesIO(b'{"room_id": "!r:x"}'),
                                       save=lambda room, unsure: unsure or full(room, unsure)).done)

    def test_a_caller_that_goes_by_exceptions_gets_the_same_outcome_back(self):
        got = wo.Outcome("unknown", "HTTP 502")
        self.assertIs(wo.of_error(wo.NotDone(got)), got)

    def test_which_servers_know_keys(self):
        self.assertTrue(wo.knows_keys("https://chat.s.space/relay"))
        self.assertFalse(wo.knows_keys(GATE))
        with mock.patch.dict(sys.modules, dotspace=None):
            self.assertFalse(wo.knows_keys("https://chat.s.space/relay"), "nobody here can place it")


if __name__ == "__main__":
    unittest.main()
