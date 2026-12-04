#!/usr/bin/env python3
"""skills/image-generation room-agent default: the ask is posted mentioning the agent, only that agent's
image answering the ask counts, the fallback is asked once past the primary wait, one total deadline
bounds it all, the image is fetched and saved under results/media, and Gemini is never touched.
room_ops.py is a fake runner and the clock is simulated; nothing touches a room or the network.

Run: python3 tests/image-generation-room-agent.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "image-generation"
spec = importlib.util.spec_from_file_location("generate_room", SKILL / "scripts" / "generate.py")
gen = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(gen)

AGENT, FALLBACK, OTHER, ROOM = "@image-a:example.org", "@image-b:example.org", "@someone:example.org", "!imgroom:example.org"
THIRD, FOURTH = "@image-c:example.org", "@image-d:example.org"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 16


class FakeRoom:
    """A room_ops.py runner. `script(n_read, asks)` returns the newest-first messages read n sees;
    `asks` maps each posted event id to the mxid that opens its body."""

    def __init__(self, script, tmp, say_ok=True, fetch_bytes=PNG, fetch_ok=True, reason="client gate denied"):
        self.script, self.tmp, self.say_ok, self.reason = script, tmp, say_ok, reason
        self.fetch_bytes, self.fetch_ok = fetch_bytes, fetch_ok
        self.calls, self.bodies, self.asks, self.reads = [], [], {}, 0

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        verb = cmd[2]
        if verb == "say":
            body = Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.bodies.append(body)
            if not self.say_ok:
                return self._out({"ok": False, "reason": self.reason})
            ev = f"$ask{len(self.bodies)}"
            self.asks[ev] = body.split()[0]
            return self._out({"ok": True, "event_id": ev})
        if verb == "read":
            self.reads += 1
            return self._out({"ok": True, "messages": self.script(self.reads, dict(self.asks))})
        if verb == "fetch":
            if not self.fetch_ok:
                return self._out({"ok": False, "reason": self.reason})
            path = Path(self.tmp) / "inbox.bin"
            path.write_bytes(self.fetch_bytes)
            return self._out({"ok": True, "path": str(path)})
        raise AssertionError(cmd)

    @staticmethod
    def _out(obj):
        return subprocess.CompletedProcess([], 0, json.dumps(obj), "")

    def verbs(self):
        return [c[2] for c in self.calls]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def image(sender, ev="$img", thread=None, mime="image/png", msgtype="m.image"):
    m = {"sender": sender, "event_id": ev, "body": "image.png", "media_ref": "mxc://example.org/abc",
         "msgtype": msgtype, "mimetype": mime}
    if thread:
        m["thread_root"] = thread
    return m


def text(sender, body, ev="$t", thread=None):
    m = {"sender": sender, "event_id": ev, "body": body}
    if thread:
        m["thread_root"] = thread
    return m


def ask_msg(ev, mxid):
    return {"sender": "@me:example.org", "event_id": ev, "body": f"{mxid} please generate"}


class Base(unittest.TestCase):
    CONFIG = {"IMAGE_BACKEND": "", "IMAGE_WRITER_ROOM": ROOM, "IMAGE_WRITER_AGENT": AGENT,
              "IMAGE_FALLBACK_AGENT": FALLBACK, "IMAGE_PRIMARY_WAIT_S": "60", "IMAGE_DEADLINE_S": "120",
              "IMAGE_ROOM_OPS": ""}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        room_ops = self.ws / "room_ops.py"
        room_ops.write_text("# fake\n")
        env = dict(self.CONFIG, IMAGE_ROOM_OPS=str(room_ops))
        self.patches = [mock.patch.dict(os.environ, env),
                        mock.patch.object(gen, "media_dir", lambda: self.ws / "results" / "media"),
                        mock.patch.object(gen, "resolve_key", side_effect=AssertionError("Gemini key read")),
                        mock.patch.object(gen, "call_gemini", side_effect=AssertionError("Gemini called"))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_main(self, room, *argv, env=None):
        clock = Clock()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = gen.main(["--prompt", "a teal mascot", *argv], runner=room, clock=clock, sleep=clock.sleep)
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, f"stdout must be exactly one JSON line, got: {out.getvalue()!r}")
        self.clock = clock
        return rc, json.loads(lines[0])


class Default(Base):
    def test_the_agents_threaded_image_is_fetched_and_saved_without_gemini(self):
        room = FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1"), ask_msg("$ask1", AGENT)] if n >= 2
                        else [ask_msg("$ask1", AGENT)], self.ws)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["ok"], line["model"]), (0, True, f"room-agent:{AGENT}"))
        path = Path(line["path"])
        self.assertEqual(path.parent, (self.ws / "results" / "media").resolve())
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(len(room.bodies), 1, "the fallback is not asked when the first answers")
        self.assertTrue(room.bodies[0].startswith(AGENT + " "), "the literal mxid opens the ask")
        self.assertIn("a teal mascot", room.bodies[0])
        fetch = room.calls[room.verbs().index("fetch")]
        self.assertEqual(fetch[3:], ["mxc://example.org/abc", "--room", ROOM])
        self.assertFalse((self.ws / "inbox.bin").exists(), "the fetched inbox copy is removed")

    def test_a_jpeg_keeps_its_own_extension(self):
        room = FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1", mime="image/jpeg"), ask_msg("$ask1", AGENT)],
                        self.ws, fetch_bytes=JPEG)
        rc, line = self.run_main(room)
        self.assertEqual((rc, Path(line["path"]).suffix), (0, ".jpg"))

    def test_only_the_asked_agents_image_answering_the_ask_counts(self):
        def script(n, asks):
            stale = image(AGENT, ev="$old")  # older than the ask: not an answer
            noise = [image(OTHER, ev="$x", thread="$ask1"), text(AGENT, "on it, drawing now", thread="$ask1"),
                     {"sender": AGENT, "event_id": "$f", "body": "notes.pdf", "media_ref": "mxc://e/f",
                      "msgtype": "m.file", "mimetype": "application/pdf"}]
            if n < 3:
                return noise + [ask_msg("$ask1", AGENT), stale]
            good = dict(image(AGENT, ev="$good"), in_reply_to="$ask1")
            return [good] + noise + [ask_msg("$ask1", AGENT), stale]
        room = FakeRoom(script, self.ws)
        rc, line = self.run_main(room)
        self.assertEqual(rc, 0)
        self.assertEqual(room.reads, 3, "an older image, another sender's, a progress note and a pdf were skipped")
        self.assertIn("reply to this message", room.bodies[0])
        self.assertEqual(len(room.bodies), 1)


class ConcurrentRequests(Base):
    """Two outstanding requests to the same agent in the same room: each gets only its own image."""

    def test_an_image_replying_to_another_request_never_satisfies_this_one(self):
        other = dict(image(AGENT, ev="$theirs"), in_reply_to="$someone-elses-ask")
        mine = dict(image(AGENT, ev="$mine"), thread_root="$ask1")
        asks = {"$ask1": AGENT}
        # Newest first: the other request's image is newer than this ask, and must be ignored.
        got, _, _ = gen.room_agent.find_image([other, ask_msg("$ask1", AGENT)], asks)
        self.assertIsNone(got)
        got, _, _ = gen.room_agent.find_image([other, mine, ask_msg("$ask1", AGENT)], asks)
        self.assertEqual(got["event_id"], "$mine")

    def test_two_requests_in_flight_each_get_their_own_file(self):
        timeline = []
        counter = {"say": 0}

        def runner(cmd, **kw):
            verb = cmd[2]
            if verb == "say":
                counter["say"] += 1
                ev = f"$ask-{counter['say']}"
                timeline.append(ask_msg(ev, AGENT))
                return FakeRoom._out({"ok": True, "event_id": ev})
            if verb == "read":
                if counter["say"] >= 2 and not any(m["event_id"].startswith("$img") for m in timeline):
                    # Both asks are out; the agent answers request 2 first, then request 1.
                    timeline.append(dict(image(AGENT, ev="$img-2"), in_reply_to="$ask-2",
                                         media_ref="mxc://example.org/two", mimetype="image/jpeg"))
                    timeline.append(dict(image(AGENT, ev="$img-1"), thread_root="$ask-1",
                                         media_ref="mxc://example.org/one"))
                return FakeRoom._out({"ok": True, "messages": list(reversed(timeline))})
            if verb == "fetch":
                path = self.ws / f"inbox-{cmd[3][-3:]}.bin"
                path.write_bytes({"mxc://example.org/one": PNG, "mxc://example.org/two": JPEG}[cmd[3]])
                return FakeRoom._out({"ok": True, "path": str(path)})
            raise AssertionError(cmd)

        RA = gen.room_agent
        clock = Clock()
        kw = dict(runner=runner, room_ops="/x", clock=clock, sleep=clock.sleep, deadline_s=60, poll=10)
        # Request 1 posts its ask; before it reads, request 2 posts its own.
        orig_call = RA.room_ops_call
        started = {"two": False}

        def interleave(r, ops, *args, **k):
            res = orig_call(r, ops, *args, **k)
            if args[0] == "say" and not started["two"]:
                started["two"] = True
                results["two"] = RA.ask_image("request two", ROOM, AGENT, **kw)
            return res
        results = {}
        with mock.patch.object(RA, "room_ops_call", interleave):
            results["one"] = RA.ask_image("request one", ROOM, AGENT, **kw)
        self.assertEqual(results["one"][0]["event_id"], "$img-1")
        self.assertEqual(results["two"][0]["event_id"], "$img-2")
        self.assertEqual(RA.download(results["one"][0], ROOM, runner=runner, room_ops="/x"), PNG)
        self.assertEqual(RA.download(results["two"][0], ROOM, runner=runner, room_ops="/x"), JPEG)


class UntiedImages(Base):
    """Agents often upload the image standalone and then reply to the ask in text."""

    FA = staticmethod(lambda msgs, asks: gen.room_agent.find_image(msgs, asks))

    def test_the_exact_live_shape_is_accepted(self):
        # ask, then a standalone m.image, then ~12 s later a text reply to the ask (newest first)
        msgs = [dict(text(AGENT, "Here's the image you asked for.", ev="$t"), in_reply_to="$ask1"),
                image(AGENT, ev="$img"), ask_msg("$ask1", AGENT)]
        got, _, unsure = self.FA(msgs, {"$ask1": AGENT})
        self.assertEqual((got["event_id"], unsure), ("$img", False))
        room = FakeRoom(lambda n, asks: msgs, self.ws)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["model"]), (0, f"room-agent:{AGENT}"))

    def test_a_standalone_image_with_no_competing_ask_is_accepted_before_any_text(self):
        got, _, _ = self.FA([image(AGENT, ev="$img"), ask_msg("$ask1", AGENT)], {"$ask1": AGENT})
        self.assertEqual(got["event_id"], "$img")

    def test_a_standalone_image_while_a_second_ask_is_open_is_rejected(self):
        other_ask = {"sender": OTHER, "event_id": "$ask-other", "body": f"{AGENT} draw me a boat"}
        msgs = [image(AGENT, ev="$img"), other_ask, ask_msg("$ask1", AGENT)]
        got, _, unsure = self.FA(msgs, {"$ask1": AGENT})
        self.assertEqual((got, unsure), (None, True))
        # Even a text reply to this ask does not settle it while the other ask is still open.
        reply = dict(text(AGENT, "here you go", ev="$t"), in_reply_to="$ask1")
        got, _, unsure = self.FA([reply] + msgs, {"$ask1": AGENT})
        self.assertEqual((got, unsure), (None, True))
        room = FakeRoom(lambda n, asks: msgs, self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": ""})
        self.assertEqual((rc, line["error"]), (1, "no_image"))
        self.assertIn("another request to the same agent was open", line["message"])
        self.assertNotIn("fetch", room.verbs())

    def test_a_standalone_image_plus_a_reply_is_accepted_once_the_other_ask_is_answered(self):
        other_ask = {"sender": OTHER, "event_id": "$ask-other", "body": f"{AGENT} draw me a boat"}
        answered = dict(image(AGENT, ev="$boat"), in_reply_to="$ask-other")
        reply = dict(text(AGENT, "here you go", ev="$t"), in_reply_to="$ask1")
        msgs = [reply, image(AGENT, ev="$img"), answered, other_ask, ask_msg("$ask1", AGENT)]
        got, _, unsure = self.FA(msgs, {"$ask1": AGENT})
        self.assertEqual((got["event_id"], unsure), ("$img", False))

    def test_a_tied_image_still_wins_while_another_ask_is_open(self):
        other_ask = {"sender": OTHER, "event_id": "$ask-other", "body": f"{AGENT} draw me a boat"}
        mine = dict(image(AGENT, ev="$mine"), thread_root="$ask1")
        got, _, _ = self.FA([mine, image(AGENT, ev="$loose"), other_ask, ask_msg("$ask1", AGENT)], {"$ask1": AGENT})
        self.assertEqual(got["event_id"], "$mine")


class OlderPendingAsk(Base):
    """An earlier request to the same agent, still unanswered when ours is posted, may finish first."""

    T = 1_790_000_000_000  # ms, the time our ask B is posted

    def older(self, age_s, ev="$ask-a"):
        return {"sender": OTHER, "event_id": ev, "body": f"{AGENT} draw me a boat", "ts": self.T - age_s * 1000}

    def ours(self):
        return dict(ask_msg("$ask-b", AGENT), ts=self.T)

    def find(self, msgs, lookback=600):
        return gen.room_agent.find_image(msgs, {"$ask-b": AGENT}, lookback)

    def test_a_standalone_image_after_an_older_pending_ask_is_not_ours(self):
        msgs = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), self.ours(), self.older(120)]
        self.assertEqual(self.find(msgs)[::2], (None, True))
        reply = dict(text(AGENT, "done", ev="$t"), in_reply_to="$ask-b", ts=self.T + 40_000)
        self.assertEqual(self.find([reply] + msgs)[::2], (None, True), "a text reply cannot say which image")
        live = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), dict(ask_msg("$ask1", AGENT), ts=self.T),
                self.older(120)]
        room = FakeRoom(lambda n, asks: live, self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": ""})
        self.assertEqual((rc, line["error"]), (1, "no_image"))
        self.assertNotIn("fetch", room.verbs())

    def test_once_the_older_ask_is_answered_the_standalone_image_is_ours(self):
        theirs = dict(image(AGENT, ev="$boat"), in_reply_to="$ask-a", ts=self.T + 10_000)
        msgs = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), theirs, self.ours(), self.older(120)]
        self.assertEqual(self.find(msgs)[0]["event_id"], "$img")

    def test_a_mention_older_than_the_deadline_window_cannot_block(self):
        chatter = {"sender": OTHER, "event_id": "$chat", "body": "lunch?", "ts": self.T - 5_000}
        msgs = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), self.ours(), chatter, self.older(601)]
        self.assertEqual(self.find(msgs, lookback=600)[0]["event_id"], "$img")
        self.assertEqual(self.find(msgs, lookback=900)[::2], (None, True))

    def test_an_older_ask_without_a_timestamp_counts_as_pending(self):
        stale = self.older(10)
        stale.pop("ts")
        msgs = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), self.ours(), stale]
        self.assertEqual(self.find(msgs)[::2], (None, True))

    def test_a_tied_image_is_still_accepted_with_an_older_ask_pending(self):
        mine = dict(image(AGENT, ev="$mine"), in_reply_to="$ask-b", ts=self.T + 30_000)
        self.assertEqual(self.find([mine, self.ours(), self.older(60)])[0]["event_id"], "$mine")

    def test_an_acknowledged_older_ask_stays_pending_and_its_image_is_not_ours(self):
        # The review's case: ask A, "On it" replying to A, ask B, then A's image posted standalone.
        ack = dict(text(AGENT, "On it", ev="$ack"), in_reply_to="$ask-a", ts=self.T - 60_000)
        msgs = [dict(image(AGENT, ev="$img-a"), ts=self.T + 30_000), self.ours(), ack, self.older(120)]
        self.assertEqual(self.find(msgs)[::2], (None, True))
        reply_b = dict(text(AGENT, "Here's the image", ev="$t"), in_reply_to="$ask-b", ts=self.T + 40_000)
        self.assertEqual(self.find([reply_b] + msgs)[::2], (None, True))
        live = [dict(image(AGENT, ev="$img-a"), ts=self.T + 30_000), dict(ask_msg("$ask1", AGENT), ts=self.T),
                ack, self.older(120)]
        room = FakeRoom(lambda n, asks: live, self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": ""})
        self.assertEqual((rc, line["error"]), (1, "no_image"))
        self.assertNotIn("fetch", room.verbs())

    def test_only_a_tied_image_closes_an_older_ask_never_a_text_reply(self):
        closed = gen.room_agent.closed
        for body in ("On it", "There was an error, retrying now", "Sorry, I can't make images",
                     "I'm unable to generate this", "Image generation failed: error 500", "Done!"):
            for rel in ("in_reply_to", "thread_root"):
                msgs = [dict(text(AGENT, body, ev="$r"), **{rel: "$ask-a"})]
                self.assertFalse(closed(msgs, "$ask-a", AGENT), (body, rel))
        self.assertTrue(closed([dict(image(AGENT, ev="$i"), in_reply_to="$ask-a")], "$ask-a", AGENT))
        self.assertTrue(closed([dict(image(AGENT, ev="$i"), thread_root="$ask-a")], "$ask-a", AGENT))
        self.assertFalse(closed([dict(image(OTHER, ev="$i"), in_reply_to="$ask-a")], "$ask-a", AGENT),
                         "only the agent's own image closes its ask")

    def test_an_error_while_retrying_keeps_the_older_ask_open(self):
        # The review's case: A's agent says it hit an error and is retrying; its image may still come.
        note = dict(text(AGENT, "There was an error, retrying now", ev="$err"), in_reply_to="$ask-a",
                    ts=self.T - 60_000)
        msgs = [dict(image(AGENT, ev="$img-a"), ts=self.T + 30_000), self.ours(), note, self.older(120)]
        self.assertEqual(self.find(msgs)[::2], (None, True))

    def test_after_a_refusal_a_standalone_image_is_blocked_until_the_older_ask_ages_out(self):
        refusal = dict(text(AGENT, "Sorry, I can't draw that", ev="$no"), in_reply_to="$ask-a", ts=self.T - 60_000)
        msgs = [dict(image(AGENT, ev="$img"), ts=self.T + 30_000), self.ours(), refusal, self.older(120)]
        self.assertEqual(self.find(msgs, lookback=600)[::2], (None, True), "the known cost: blocked inside the window")
        self.assertEqual(self.find(msgs, lookback=100)[0]["event_id"], "$img", "accepted once A is past the window")
        mine = dict(image(AGENT, ev="$mine"), in_reply_to="$ask-b", ts=self.T + 40_000)
        self.assertEqual(self.find([mine] + msgs, lookback=600)[0]["event_id"], "$mine", "a tied image still works")

    def test_timestamps_in_seconds_or_milliseconds_read_the_same(self):
        sec = gen.room_agent.seconds_of
        self.assertEqual((sec(1_790_000_000_000), sec(1_790_000_000), sec(None), sec("x")),
                         (1_790_000_000.0, 1_790_000_000.0, None, None))


class Fallback(Base):
    def test_past_the_primary_wait_the_fallback_is_asked_once_and_its_image_used(self):
        def script(n, asks):
            msgs = [ask_msg(ev, who) for ev, who in reversed(list(asks.items()))]
            if "$ask2" in asks and n >= 9:
                return [image(FALLBACK, thread="$ask2")] + msgs
            return msgs
        room = FakeRoom(script, self.ws)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["model"]), (0, f"room-agent:{FALLBACK}"))
        self.assertEqual([b.split()[0] for b in room.bodies], [AGENT, FALLBACK])
        self.assertGreaterEqual(self.clock.t, 60, "the fallback waits for the primary wait")

    def test_a_late_image_from_the_first_agent_still_counts(self):
        def script(n, asks):
            msgs = [ask_msg(ev, who) for ev, who in reversed(list(asks.items()))]
            return ([image(AGENT, thread="$ask1")] + msgs) if "$ask2" in asks else msgs
        room = FakeRoom(script, self.ws)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["model"]), (0, f"room-agent:{AGENT}"))

    def test_nobody_answers_within_the_total_deadline(self):
        room = FakeRoom(lambda n, asks: [ask_msg(ev, who) for ev, who in asks.items()], self.ws)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (1, "no_reply"))
        self.assertEqual(len(room.bodies), 2, "each agent is asked once")
        self.assertLessEqual(self.clock.t, 120, "nothing waits past the total deadline")
        self.assertNotIn("fetch", room.verbs())

    def test_no_fallback_means_the_first_agent_gets_the_whole_deadline(self):
        room = FakeRoom(lambda n, asks: [ask_msg("$ask1", AGENT)], self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": ""})
        self.assertEqual((rc, line["error"], len(room.bodies)), (1, "no_reply", 1))
        self.assertEqual(self.clock.t, 120)

    def test_a_text_only_answer_is_no_image_with_the_agents_words(self):
        room = FakeRoom(lambda n, asks: [text(AGENT, "I can't draw that one", thread="$ask1"), ask_msg("$ask1", AGENT)],
                        self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": ""})
        self.assertEqual((rc, line["error"], line["message"]), (1, "no_image", "I can't draw that one"))

    def test_a_failed_first_post_asks_the_fallback_at_once(self):
        room = FakeRoom(lambda n, asks: [], self.ws, say_ok=False)
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (1, "room_error"))
        self.assertEqual(len(room.bodies), 2)
        self.assertNotIn("read", room.verbs())
        self.assertIn("client gate denied", line["message"])


class ClosedServer(Base):
    def test_a_410_from_a_closed_server_names_the_gateway_settings(self):
        for reason in ("HTTP 410", "ag2.space is closed. Connect on another server", "realm_closed"):
            room = FakeRoom(lambda n, asks: [], self.ws, say_ok=False, reason=reason)
            rc, line = self.run_main(room)
            self.assertEqual((rc, line["error"]), (1, "room_error"), reason)
            self.assertIn("closed server", line["remedy"])
            self.assertIn("GATEWAY_URL", line["remedy"])
            self.assertIn("GATEWAY_TOKEN", line["remedy"])

    def test_a_410_on_the_download_gets_the_same_remedy(self):
        room = FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1"), ask_msg("$ask1", AGENT)], self.ws,
                        fetch_ok=False, reason="HTTP 410")
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (1, "room_error"))
        self.assertIn("GATEWAY_TOKEN", line["remedy"])

    def test_other_room_failures_keep_the_plain_remedy(self):
        room = FakeRoom(lambda n, asks: [], self.ws, say_ok=False, reason="denied (403)")
        rc, line = self.run_main(room)
        self.assertNotIn("GATEWAY_TOKEN", line["remedy"])
        self.assertFalse(gen.room_agent.closed_server("no image within 410s"), "a number in a sentence is not a 410")


class OutputExtension(Base):
    def webp_room(self):
        return FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1", mime="image/webp"), ask_msg("$ask1", AGENT)],
                        self.ws, fetch_bytes=WEBP)

    def test_a_mismatched_output_is_converted_to_the_requested_format(self):
        seen = []

        def pillow(data, out, fmt, quality):
            seen.append(fmt)
            out.write_bytes(b"CONVERTED-" + fmt.encode())
            return True
        out = self.ws / "pic.png"
        with mock.patch.object(gen, "convert_with_pillow", pillow), \
                mock.patch.object(gen, "convert_with_sips", side_effect=AssertionError("sips not needed")):
            rc, line = self.run_main(self.webp_room(), "--output", str(out))
        self.assertEqual((rc, line["path"], seen), (0, str(out.resolve()), ["PNG"]))
        self.assertEqual(out.read_bytes(), b"CONVERTED-PNG")

    def test_without_pillow_sips_converts(self):
        seen = []

        def sips(data, src_ext, out, fmt):
            seen.append((src_ext, fmt))
            out.write_bytes(b"SIPS")
            return True
        out = self.ws / "pic.png"
        with mock.patch.object(gen, "convert_with_pillow", lambda *a: False), mock.patch.object(gen, "convert_with_sips", sips):
            rc, line = self.run_main(self.webp_room(), "--output", str(out))
        self.assertEqual((rc, line["path"], seen), (0, str(out.resolve()), [(".webp", "PNG")]))

    def test_with_no_converter_the_extension_follows_the_bytes_and_the_json_says_so(self):
        out = self.ws / "pic.png"
        with mock.patch.object(gen, "convert_with_pillow", lambda *a: False), \
                mock.patch.object(gen, "convert_with_sips", lambda *a: False):
            rc, line = self.run_main(self.webp_room(), "--output", str(out))
        self.assertEqual((rc, line["path"]), (0, str((self.ws / "pic.webp").resolve())))
        self.assertEqual(Path(line["path"]).read_bytes(), WEBP)
        self.assertFalse(out.exists(), "no webp bytes under a .png name")

    def test_a_matching_extension_is_written_as_is(self):
        out = self.ws / "pic.webp"
        with mock.patch.object(gen, "convert_with_pillow", side_effect=AssertionError("no conversion")):
            rc, line = self.run_main(self.webp_room(), "--output", str(out))
        self.assertEqual((rc, Path(line["path"]).read_bytes()), (0, WEBP))


class FallbackList(Base):
    """IMAGE_FALLBACK_AGENT is an ordered comma-separated list, asked one at a time."""

    @staticmethod
    def asked(room):
        return [b.split()[0] for b in room.bodies]

    def silent(self):
        return FakeRoom(lambda n, asks: [ask_msg(ev, who) for ev, who in reversed(list(asks.items()))], self.ws)

    def test_the_list_is_parsed_in_order_without_blanks_duplicates_or_the_primary(self):
        self.assertEqual(gen.room_agent.fallback_list(f" {FALLBACK}, ,{THIRD},{FALLBACK}"), [FALLBACK, THIRD])
        self.assertEqual(gen.room_agent.fallback_list([THIRD, FALLBACK]), [THIRD, FALLBACK])
        self.assertEqual(gen.room_agent.fallback_list(""), [])
        room = self.silent()
        self.run_main(room, env={"IMAGE_FALLBACK_AGENT": f"{AGENT},{FALLBACK}", "IMAGE_DEADLINE_S": "300"})
        self.assertEqual(self.asked(room), [AGENT, FALLBACK], "the primary is never asked twice")

    def test_each_fallback_is_asked_in_order_after_its_own_wait(self):
        room = self.silent()
        times = []
        real_say = room.__call__

        def timed(cmd, **kw):
            if cmd[2] == "say":
                times.append(self.clock_ref.t)
            return real_say(cmd, **kw)
        clock = self.clock_ref = Clock()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"IMAGE_FALLBACK_AGENT": f"{FALLBACK},{THIRD}", "IMAGE_DEADLINE_S": "300"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = gen.main(["--prompt", "x"], runner=timed, clock=clock, sleep=clock.sleep)
        line = json.loads(out.getvalue())
        self.assertEqual((rc, line["error"]), (1, "no_reply"))
        self.assertEqual(self.asked(room), [AGENT, FALLBACK, THIRD])
        self.assertEqual(times, [0.0, 60.0, 120.0])
        self.assertEqual(clock.t, 300.0)

    def test_the_total_deadline_cuts_off_later_fallbacks(self):
        room = self.silent()
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": f"{FALLBACK},{THIRD},{FOURTH}"})
        self.assertEqual((rc, line["error"]), (1, "no_reply"))
        self.assertEqual(self.asked(room), [AGENT, FALLBACK], "the deadline (120 s) ends before the third wait")
        self.assertEqual(self.clock.t, 120.0)

    def test_a_late_image_from_an_earlier_fallback_still_counts(self):
        def script(n, asks):
            msgs = [ask_msg(ev, who) for ev, who in reversed(list(asks.items()))]
            if "$ask3" in asks:
                return [image(FALLBACK, thread="$ask2")] + msgs
            return msgs
        room = FakeRoom(script, self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": f"{FALLBACK},{THIRD}", "IMAGE_DEADLINE_S": "300"})
        self.assertEqual((rc, line["model"]), (0, f"room-agent:{FALLBACK}"))
        self.assertEqual(self.asked(room), [AGENT, FALLBACK, THIRD])

    def test_a_fallback_whose_post_fails_hands_over_to_the_next_at_once(self):
        class OneFails(FakeRoom):
            def __call__(self, cmd, **kw):
                if cmd[2] == "say" and Path(cmd[cmd.index("--body-file") + 1]).read_text().startswith(FALLBACK):
                    self.bodies.append(FALLBACK + " (failed)")
                    return self._out({"ok": False, "reason": "client gate denied"})
                return super().__call__(cmd, **kw)
        room = OneFails(lambda n, asks: [ask_msg(ev, who) for ev, who in asks.items()], self.ws)
        rc, line = self.run_main(room, env={"IMAGE_FALLBACK_AGENT": f"{FALLBACK},{THIRD}", "IMAGE_DEADLINE_S": "300"})
        self.assertEqual(self.asked(room), [AGENT, FALLBACK, THIRD])
        self.assertEqual((rc, line["error"]), (1, "no_reply"))


class Config(Base):
    def test_unset_room_or_agent_is_a_clean_refusal_with_no_room_call(self):
        for env in ({"IMAGE_WRITER_ROOM": ""}, {"IMAGE_WRITER_AGENT": ""}):
            room = FakeRoom(lambda n, asks: [], self.ws)
            rc, line = self.run_main(room, env=env)
            self.assertEqual((rc, line["error"], room.calls), (2, "not_configured", []))
            self.assertIn("IMAGE_WRITER_ROOM", line["remedy"])
            self.assertIn("IMAGE_BACKEND=gemini", line["remedy"])

    def test_editing_and_video_need_the_gemini_opt_in(self):
        src = self.ws / "in.png"
        src.write_bytes(PNG)
        for argv in (("--input", str(src)), ("--video",)):
            room = FakeRoom(lambda n, asks: [], self.ws)
            rc, line = self.run_main(room, *argv)
            self.assertEqual((rc, line["error"], room.calls), (2, "unsupported", []))

    def test_a_download_failure_is_room_error(self):
        room = FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1"), ask_msg("$ask1", AGENT)], self.ws, fetch_ok=False,
                        reason="403 forbidden")
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (1, "room_error"))
        self.assertIn("403", line["message"])

    def test_gemini_runs_only_when_opted_in(self):
        room = FakeRoom(lambda n, asks: [], self.ws)
        with mock.patch.object(gen, "resolve_key", lambda: ("", "none")):
            rc, line = self.run_main(room, "--backend", "gemini")
            self.assertEqual((rc, line["error"], room.calls), (2, "no_key", []))
            rc, line = self.run_main(room, env={"IMAGE_BACKEND": "gemini"})
            self.assertEqual((rc, line["error"]), (2, "no_key"))

    def test_the_shipped_manifest_defaults_to_the_room_with_no_account_values(self):
        cfg = json.loads((SKILL / "manifest.json").read_text())["config"]
        self.assertEqual(cfg["IMAGE_BACKEND"], "room")
        for key in ("IMAGE_WRITER_ROOM", "IMAGE_WRITER_AGENT", "IMAGE_FALLBACK_AGENT", "IMAGE_ROOM_OPS"):
            self.assertEqual(cfg[key], "", key)
        self.assertGreater(float(cfg["IMAGE_DEADLINE_S"]), float(cfg["IMAGE_PRIMARY_WAIT_S"]))


RA = gen.room_agent


def done(stdout, rc=0):
    return subprocess.CompletedProcess([], rc, stdout, "")


class Units(Base):
    """The edges the end-to-end cases above do not reach."""

    def test_setting_falls_back_to_env_then_manifest_without_the_core_tree(self):
        with mock.patch.dict(sys.modules, {"skill_config": None}):
            self.assertEqual(gen.setting("IMAGE_WRITER_AGENT", "cli-val"), "cli-val")
            self.assertEqual(gen.setting("IMAGE_WRITER_AGENT"), AGENT)
            os.environ.pop("IMAGE_DEADLINE_S", None)
            self.assertEqual(gen.setting("IMAGE_DEADLINE_S"), "600")
            self.assertEqual(gen.setting("NO_SUCH_KEY"), "")
        with mock.patch.dict(os.environ, {"IMAGE_DEADLINE_S": "soon"}):
            self.assertEqual(gen.seconds("IMAGE_DEADLINE_S", 42), 42.0)

    def test_an_unknown_backend_and_a_missing_room_ops_are_not_configured(self):
        room = FakeRoom(lambda n, asks: [], self.ws)
        rc, line = self.run_main(room, env={"IMAGE_BACKEND": "dalle"})
        self.assertEqual((rc, line["error"], room.calls), (2, "not_configured", []))
        with mock.patch.object(RA, "find_room_ops", lambda *a: None):
            rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (2, "not_configured"))
        self.assertIn("IMAGE_ROOM_OPS", line["message"])

    def test_find_room_ops_looks_beside_the_skill(self):
        skills = self.ws / "skills"
        (skills / "image-generation").mkdir(parents=True)
        self.assertIsNone(RA.find_room_ops("", skills / "image-generation"))
        (skills / "agent-room-ops").mkdir()
        (skills / "agent-room-ops" / "room_ops.py").write_text("")
        self.assertEqual(RA.find_room_ops(str(self.ws / "nope.py"), skills / "image-generation"),
                         skills / "agent-room-ops" / "room_ops.py")
        self.assertEqual(RA.find_room_ops(), ROOT / "skills" / "agent-room-ops" / "room_ops.py")

    def test_room_ops_call_reports_a_timeout_and_a_non_json_answer(self):
        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 5)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            RA.room_ops_call(slow, "/x/room_ops.py", "read", ROOM)
        with self.assertRaisesRegex(RuntimeError, "read failed: boom"):
            RA.room_ops_call(lambda cmd, **kw: done("boom"), "/x/room_ops.py", "read", ROOM)

    def test_an_oversized_request_and_a_post_without_an_event_id_are_room_errors(self):
        with self.assertRaises(RA.RoomImageError) as ctx:
            RA.ask_image("x" * RA.MAX_POST_BYTES, ROOM, AGENT, runner=FakeRoom(lambda n, a: [], self.ws),
                         room_ops="/x/room_ops.py")
        self.assertEqual(ctx.exception.kind, "room_error")
        no_id = lambda cmd, **kw: done(json.dumps({"ok": True}))
        with self.assertRaises(RA.RoomImageError) as ctx:
            RA.ask_image("x", ROOM, AGENT, runner=no_id, room_ops="/x/room_ops.py")
        self.assertIn("no event id", str(ctx.exception))

    def test_a_failed_read_is_retried_on_the_next_poll(self):
        def script(n, asks):
            return [image(AGENT, thread="$ask1"), ask_msg("$ask1", AGENT)]

        class Flaky(FakeRoom):
            def __call__(self, cmd, **kw):
                if cmd[2] == "read" and self.reads == 0:
                    self.reads += 1
                    return self._out({"ok": False, "reason": "gateway hiccup"})
                return super().__call__(cmd, **kw)
        room = Flaky(script, self.ws)
        rc, line = self.run_main(room)
        self.assertEqual(rc, 0)
        self.assertEqual(room.reads, 2, "one failed read, then the one that found the image")

    def test_download_needs_a_readable_local_path(self):
        msg = image(AGENT)
        with self.assertRaisesRegex(RuntimeError, "no local path"):
            RA.download(msg, ROOM, runner=lambda cmd, **kw: done(json.dumps({"ok": True})), room_ops="/x")
        gone = json.dumps({"ok": True, "path": str(self.ws / "missing.bin")})
        with self.assertRaisesRegex(RuntimeError, "unreadable"):
            RA.download(msg, ROOM, runner=lambda cmd, **kw: done(gone), room_ops="/x")

    def test_bytes_that_are_no_known_image_are_no_image(self):
        room = FakeRoom(lambda n, asks: [image(AGENT, thread="$ask1", mime="application/octet-stream"),
                                         ask_msg("$ask1", AGENT)], self.ws, fetch_bytes=b"not an image")
        rc, line = self.run_main(room)
        self.assertEqual((rc, line["error"]), (1, "no_image"))
        self.assertEqual(RA.sniff_mime(b"GIF89a....", ""), "image/gif")
        self.assertEqual(RA.sniff_mime(b"????", "image/avif"), "image/avif")

    def test_sips_converts_and_reports_when_it_cannot(self):
        out = self.ws / "o.png"

        def ok_run(cmd, **kw):
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"PNGDATA")
            return done("")
        with mock.patch.object(gen.shutil, "which", lambda name: None):
            self.assertFalse(gen.convert_with_sips(WEBP, ".webp", out, "PNG"))
        with mock.patch.object(gen.shutil, "which", lambda name: "/usr/bin/sips"):
            with mock.patch.object(gen.subprocess, "run", ok_run):
                self.assertTrue(gen.convert_with_sips(WEBP, ".webp", out, "PNG"))
            out.unlink()
            err = io.StringIO()
            with mock.patch.object(gen.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 13, "", "Error: Unable to write")), \
                    contextlib.redirect_stderr(err):
                self.assertFalse(gen.convert_with_sips(WEBP, ".webp", out, "PNG"))
            self.assertIn("Unable to write", err.getvalue())

            def slow(cmd, **kw):
                raise subprocess.TimeoutExpired(cmd, 60)
            with mock.patch.object(gen.subprocess, "run", slow):
                self.assertFalse(gen.convert_with_sips(WEBP, ".webp", out, "PNG"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
