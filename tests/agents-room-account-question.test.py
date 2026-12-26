#!/usr/bin/env python3
"""The line in the owner's agents room about an account question nobody answers: when it is said, once, and when it is over.

Run: python3 tests/agents-room-account-question.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
import agents_room_notice as arn  # noqa: E402
import result_markers  # noqa: E402

import proactive_routing  # noqa: E402
import sutando_config  # noqa: E402

spec = importlib.util.spec_from_file_location("account_dialog_tests", REPO / "tests" / "session-account-dialog.test.py")
dialog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dialog)
ROOM = "!agents:example.org"


class Lines(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        for d in ("state", "results"):
            (self.ws / d).mkdir()
        self.now = 1_000_000.0

    def tick(self, asked, after=3, room=ROOM, seat="", serving=True):
        self.now += after
        with contextlib.redirect_stderr(io.StringIO()) as err:
            arn.account_question(self.ws, seat, asked=asked, serving=serving, now=self.now, room=room)
        return err.getvalue()

    def stands(self, seconds, seats=("",), step=20, **kw):
        """The question stands that long at each of `seats`, looked at every `step` seconds."""
        for _ in range(int(seconds / step)):
            for n, seat in enumerate(seats):
                self.tick(True, after=0 if n else step, seat=seat, **kw)

    def waiting(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("*.txt"))]

    def bridge(self):
        """A bridge that is up: it posts what every bridge's shared check still lets out."""
        said = []
        with mock.patch.object(proactive_routing.time, "time", lambda: self.now):
            for p in sorted((self.ws / "results").glob("*.txt")):
                if proactive_routing.should_claim_proactive_peeked(p.name, p.read_text(), self.ws / "state" / "last-owner-activity.json", "ag2space"):
                    said.append(p.read_text())
                    p.unlink()
        return said

    def text(self, line):
        head, body = line.split("\n", 1)
        self.assertEqual(head, f"[channel: {ROOM}]")
        return body.strip()

    def test_one_line_while_it_stands_and_one_when_it_is_over(self):
        self.stands(40)
        self.assertEqual(self.waiting(), [], "it waits a moment for the other sessions")
        self.stands(40)
        line, = self.bridge()
        self.assertRegex(self.text(line), r"^Since \d+:\d\d [AP]M on \w+ \d+ Claude Code asks which account my core session should go on with\. "
                         r"I can't answer that, and it takes no messages until it is answered\. Only my owner can choose the account\.$")
        self.stands(5 * 3600, step=30)
        self.tick(None)
        self.assertEqual(self.waiting(), [], "said once, however long it stands, also when a tick can't tell")
        for _ in range(5):
            self.tick(False)
        self.assertEqual([self.text(t) for t in self.bridge()], ["The question about the account is gone."])
        self.tick(False, after=arn.UNSENT_S)
        self.assertFalse((self.ws / "state" / arn.RECORD).exists(), "nothing is left behind")
        self.stands(80)
        self.assertEqual(len(self.bridge()), 1, "a later question is a new one")

    def test_the_core_and_its_workers_together_are_one_line_and_one_end(self):
        seats = ("", "w1", "w2", "w3")
        self.stands(120, seats)
        line, = self.bridge()
        self.assertIn("which account my core session and 3 workers should go on with. I can't answer that, and they take no messages", line)
        for seat in seats[:3]:
            self.tick(False, seat=seat)
            self.stands(60, seats[3:])
        self.assertEqual(self.waiting(), [], "one still asks")
        self.tick(False, seat="w3")
        self.assertEqual([self.text(t) for t in self.bridge()], [arn.OVER_LINE])

    def test_the_sessions_in_words(self):
        for seats, whose in ((("",), "my core session"), (("a",), "one of my workers"), (("a", "b"), "2 of my workers"),
                             (("", "a"), "my core session and 1 worker"), (("", "a", "b"), "my core session and 2 workers")):
            line = arn.asked_line(seats, 1_000_000.0)
            self.assertIn(f"which account {whose} should go on with", line)
            self.assertNotRegex(line, r"@|help|terminal", "no address, and no request to anybody else")
            self.assertTrue(line.endswith("Only my owner can choose the account."))

    def test_monitors_that_write_at_the_same_time_lose_nothing(self):
        def one(seat):
            for n in range(20):
                arn.account_question(self.ws, seat, asked=True, now=1000.0 + n * 61, room=ROOM)
        runs = [threading.Thread(target=one, args=(f"w{n}",)) for n in range(6)]
        for t in runs:
            t.start()
        for t in runs:
            t.join()
        rec = json.loads((self.ws / "state" / arn.RECORD).read_text())
        self.assertEqual(sorted({**rec["seats"], **rec["lost"]}), [f"w{n}" for n in range(6)])
        self.assertEqual(len(self.waiting()), 1)

    def test_no_room_set_says_nothing_and_a_room_set_later_is_used(self):
        self.stands(200, room="")
        self.assertEqual(self.waiting(), [])
        self.stands(20)
        self.assertEqual(len(self.waiting()), 1)

    def test_a_bridge_that_was_away_at_first_brings_the_line_once_it_is_back(self):
        self.stands(20 * 60, serving=False)
        self.assertEqual(self.waiting(), [], "withdrawn")
        self.stands(3 * 3600, serving=False)
        self.assertEqual(self.waiting(), [])
        self.stands(20)
        line, = self.bridge()
        self.assertIn("Claude Code asks", line)
        self.stands(3600)
        self.assertEqual(self.waiting(), [], "once")
        self.tick(False)
        self.assertEqual([self.text(t) for t in self.bridge()], [arn.OVER_LINE])

    def test_a_room_no_bridge_serves_is_tried_twice_and_no_more(self):
        lines = set()
        for _ in range(400):
            self.stands(20)
            lines.update(p.name for p in (self.ws / "results").glob("*.txt"))
        self.assertEqual((len(lines), self.waiting()), (2, []))
        self.tick(False)
        self.assertEqual(self.waiting(), [], "nobody was told of it, so nothing is over either")

    def test_no_bridge_posts_a_line_hours_late(self):
        self.stands(80)
        self.assertEqual(len(self.waiting()), 1)
        self.now += 3 * 3600                    # the monitor has stopped, or the computer slept; a bridge comes back first
        self.assertEqual((self.bridge(), len(self.waiting())), ([], 1))
        path, = (self.ws / "results").glob("*.txt")
        for claims in (lambda b: proactive_routing.should_claim_proactive_file(path.name, self.ws / "state" / "x.json", b),
                       lambda b: proactive_routing.claims_unless_routed_elsewhere(path.name, self.ws / "state" / "x.json", b, path.read_text())):
            with mock.patch.object(proactive_routing.time, "time", lambda: self.now):
                self.assertFalse(any(claims(b) for b in ("ag2space", "discord", "slack", "telegram")))
            with mock.patch.object(proactive_routing.time, "time", lambda: self.now - 3 * 3600):
                self.assertEqual([b for b in ("ag2space", "discord", "slack", "telegram") if claims(b)], ["ag2space"])
        self.tick(None, seat="w9")
        self.assertEqual(self.waiting(), [], "and the next look of any monitor takes it away")

    def test_only_a_name_that_says_so_has_an_end(self):
        self.assertFalse(proactive_routing.is_expired("proactive-1.txt", 9e9))
        for name in ("proactive-until-2026-review.txt", "proactive-until-17-00-reminder.txt", "proactive-until-1700000000-x.txt",
                     "proactive-expires-at-2026-x.txt", "proactive-expires-at-17000000000-x.txt", "proactive-about-task-expires-at-1700000000-x--1.txt"):
            self.assertFalse(proactive_routing.is_expired(name, 9e12), name)
        mine = proactive_routing.expiring_filename("x", 1_700_000_000, "ag2space")
        self.assertEqual([proactive_routing.is_expired(mine, t) for t in (1_699_999_999, 1_700_000_000)], [False, True])

    def test_over_before_a_bridge_took_the_first_line_says_neither(self):
        self.stands(80)
        self.tick(False)
        self.assertEqual((self.waiting(), (self.ws / "state" / arn.RECORD).exists()), ([], False))

    def test_the_end_is_withdrawn_when_the_question_comes_back_before_it_went(self):
        self.stands(80)
        self.bridge()
        self.tick(False)
        self.assertEqual(len(self.waiting()), 1)
        self.stands(80)
        line, = self.waiting()
        self.assertIn("Claude Code asks", line)

    def test_a_session_nobody_looks_at_any_more_holds_the_end_back(self):
        self.stands(80, ("", "w1"))
        self.bridge()
        self.now += arn.SEEN_MAX_S              # w1's monitor has stopped
        self.tick(True)
        self.tick(False)
        self.assertEqual(self.waiting(), [])
        self.tick(True, seat="w1")
        self.assertEqual(self.waiting(), [], "back at the same question: no second line")
        self.tick(False, seat="w1")
        self.assertEqual([self.text(t) for t in self.bridge()], [arn.OVER_LINE])
        self.stands(80, ("w2",))
        self.bridge()
        self.now += arn.LOST_MAX_S
        self.tick(False)
        self.assertEqual(self.waiting(), [], "never heard of again: nothing is known of its end")

    def test_a_record_that_cannot_be_read_or_written_says_nothing_and_a_name_that_is_no_room_is_told_once(self):
        path = self.ws / "state" / arn.RECORD
        path.write_text("[]")
        self.assertIn("not a record", self.tick(True))
        path.unlink()
        with mock.patch.object(arn.result_publish, "publish_text", side_effect=OSError("full")):
            self.assertIn("OSError", self.tick(True))
        self.assertEqual(self.waiting(), [])
        self.stands(60, room="my room")
        said = [self.tick(True, room="my room", after=20) for _ in range(5)]
        self.assertEqual((sum("names no room" in t for t in said), self.waiting()), (1, []))

    def test_a_crash_between_the_record_and_the_line_never_says_it_twice(self):
        real = arn.result_publish.publish_text
        with mock.patch.object(arn.result_publish, "publish_text",
                               side_effect=lambda p, *a: (_ for _ in ()).throw(OSError()) if "results" in str(p) else real(p, *a)):
            self.stands(80)
        self.stands(200)
        self.assertEqual(self.waiting(), [])

    def test_only_the_bridge_of_that_room_claims_it(self):
        for room, bridge in ((ROOM, "ag2space"), ("123456789012345678", "discord"), ("C0123ABCD", "slack")):
            self.stands(80, room=room)
            path, = (self.ws / "results").glob("*.txt")
            body = path.read_text()
            self.assertEqual([a.value for a in result_markers.parse_markers(body).actions if a.kind == "redirect"], [room])
            with mock.patch.object(proactive_routing.time, "time", lambda: self.now):
                claims = [b for b in ("ag2space", "discord", "slack") if proactive_routing.should_claim_proactive_peeked(
                    path.name, body, self.ws / "state" / "last-owner-activity.json", b)]
            self.assertEqual(claims, [bridge])
            self.tick(False)


class Setting(unittest.TestCase):
    def test_the_shipped_default_is_empty_and_only_a_string_counts(self):
        shipped = json.loads((REPO / "sutando.config.json").read_text())
        self.assertEqual(shipped["bridges"]["agents_room"], "")
        for cfg, want in (({}, ""), ({"bridges": {"agents_room": f" {ROOM} "}}, ROOM), ({"bridges": {"agents_room": True}}, ""),
                          ({"bridges": None}, "")):
            with mock.patch.object(sutando_config, "load_config", return_value=cfg), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sutando_config.resolve_agents_room(), want)
        with mock.patch.object(sutando_config, "load_config", side_effect=RuntimeError("bad file")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(sutando_config.resolve_agents_room(), "")
        self.assertIn("agents_room", err.getvalue())


class MonitorTick(dialog.MonitorTick):
    """The monitor's own tick, on drawn screens."""

    IDLE = "● done.\n" + "─" * 60 + "\n❯ \n" + "─" * 60 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"

    def lines(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("proactive-expires-at-*.txt"))]

    def setUp(self):
        super().setUp()
        for name, value in (("resolve_agents_room", lambda: ROOM), ("SETTLE_S", 0)):
            patch = mock.patch.object(arn, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_question_that_gets_a_card_gets_its_line_until_the_session_is_past_it(self):
        self.tick(dialog.account_screen())
        self.tick(dialog.account_screen())
        self.assertEqual((len(self.cards()), len(self.lines())), (1, 1))
        self.assertIn("which account my core session should go on with", self.lines()[0])
        for p in (self.ws / "results").glob("*.txt"):
            p.unlink()
        self.tick("")                       # an empty capture proves nothing
        self.assertEqual(self.lines(), [])
        self.tick(self.IDLE)
        self.assertEqual(self.lines(), [f"[channel: {ROOM}]\n{arn.OVER_LINE}\n"])

    def test_a_screen_whose_options_cannot_be_read_gets_the_line(self):
        self.tick(dialog.account_screen().replace("Logged in as", "Lo gged in"))
        self.assertEqual((self.answers, len(self.lines())), ([], 1))

    def test_a_question_that_is_answered_by_itself_gets_none(self):
        self.info = {"status": "expected", "email": dialog.EMAIL, "label": "L", "ref": "f:k:1", "approved": True}
        self.tick(dialog.account_screen())
        self.assertEqual((len(self.answers), self.lines()), (1, []))

    def test_another_question_gets_none(self):
        self.tick("Do you want to proceed?\n❯ 1. Yes\n  2. No\n\nEsc to cancel · Tab to amend\n")
        self.assertEqual(self.lines(), [])


del dialog.MonitorTick
if __name__ == "__main__":
    unittest.main()
