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

    def tick(self, asked, after=3, room=ROOM, seat=""):
        self.now += after
        with contextlib.redirect_stderr(io.StringIO()) as err:
            arn.account_question(self.ws, seat, asked=asked, now=self.now, room=room)
        return err.getvalue()

    def waiting(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("*.txt"))]

    def bridge_takes_all(self):
        said = self.waiting()
        for p in (self.ws / "results").glob("*.txt"):
            p.unlink()
        return said

    def test_one_line_while_it_stands_and_one_when_it_is_over(self):
        for _ in range(5):
            self.tick(True)
        said = self.bridge_takes_all()
        self.assertEqual(said, [f"[channel: {ROOM}]\n{arn.asked_line()}\n"])
        for _ in range(1000):
            self.tick(True)
        self.tick(None)
        self.assertEqual(self.waiting(), [], "said once, however long it stands, also when a tick can't tell")
        for _ in range(5):
            self.tick(False)
        self.assertEqual(self.bridge_takes_all(), [f"[channel: {ROOM}]\n{arn.over_line()}\n"])
        self.tick(True)
        self.assertEqual(self.waiting(), said, "a later question is a new one")

    def test_the_words_name_no_account_and_say_who_can_help(self):
        for seat, whose in (("", "my core session"), ("0123456789abcdef", "my worker 01234567")):
            line = arn.asked_line(seat)
            self.assertIn(whose, line)
            self.assertIn("My owner can answer it", line)
            self.assertIn("another agent of theirs on this computer", line)
            self.assertNotRegex(line + arn.over_line(seat), r"@|\d{9}")

    def test_no_room_set_says_and_records_nothing_and_a_room_set_later_is_used(self):
        self.tick(True, room="")
        self.assertEqual((self.waiting(), list((self.ws / "state").iterdir())), ([], []))
        self.tick(True)
        self.assertEqual(len(self.waiting()), 1)

    def test_a_line_no_bridge_takes_is_withdrawn_and_not_said_again(self):
        self.tick(True)
        self.tick(True, after=arn.UNSENT_S - 10)
        self.assertEqual(len(self.waiting()), 1)
        self.tick(True, after=20)
        self.assertEqual(self.waiting(), [])
        self.tick(True, after=9999)
        self.tick(False)
        self.assertEqual(self.waiting(), [], "nobody was told of it, so nothing is over either")
        self.tick(True)
        self.assertEqual(len(self.waiting()), 1, "the next question gets its line")

    def test_over_before_a_bridge_took_the_first_line_says_neither(self):
        self.tick(True)
        self.tick(False)
        self.assertEqual(self.waiting(), [])

    def test_the_line_that_it_is_over_is_withdrawn_too_and_when_the_question_comes_back_before_it_went(self):
        for back in (False, True):
            self.tick(True)
            self.bridge_takes_all()
            self.tick(False)
            self.assertEqual(len(self.waiting()), 1)
            self.tick(back, after=20 if back else arn.UNSENT_S)
            self.assertEqual(self.waiting(), [f"[channel: {ROOM}]\n{arn.asked_line()}\n"] if back else [])
            self.bridge_takes_all()

    def test_two_seats_do_not_share_a_line(self):
        self.tick(True)
        self.tick(True, seat="w1")
        self.assertEqual(len(self.waiting()), 2)
        self.bridge_takes_all()
        self.tick(False, seat="w1")
        self.assertEqual(self.waiting(), [f"[channel: {ROOM}]\n{arn.over_line('w1')}\n"])

    def test_a_record_that_cannot_be_read_or_written_says_nothing_and_a_name_that_is_no_room_is_told_once(self):
        path = arn.record_path(self.ws)
        path.write_text("[]")
        self.assertIn("not a record", self.tick(True))
        path.unlink()
        with mock.patch.object(arn.result_publish, "publish_text", side_effect=OSError("full")):
            self.assertIn("OSError", self.tick(True))
        self.assertEqual(self.waiting(), [])
        self.assertIn("names no room", self.tick(True, room="my room"))
        self.assertEqual((self.tick(True, room="my room"), self.waiting()), ("", []))

    def test_a_crash_between_the_record_and_the_line_never_says_it_twice(self):
        real = arn.result_publish.publish_text
        with mock.patch.object(arn.result_publish, "publish_text",
                               side_effect=lambda p, *a: (_ for _ in ()).throw(OSError()) if "results" in str(p) else real(p, *a)):
            self.tick(True)
        self.tick(True)
        self.assertEqual(self.waiting(), [])

    def test_only_the_bridge_of_that_room_claims_it(self):
        for room, bridge in ((ROOM, "ag2space"), ("123456789012345678", "discord"), ("C0123ABCD", "slack")):
            self.tick(True, room=room)
            path, = (self.ws / "results").glob("*.txt")
            body = path.read_text()
            self.assertEqual([a.value for a in result_markers.parse_markers(body).actions if a.kind == "redirect"], [room])
            claims = [b for b in ("ag2space", "discord", "slack") if proactive_routing.should_claim_proactive_peeked(
                path.name, body, self.ws / "state" / "last-owner-activity.json", b)]
            self.assertEqual(claims, [bridge])
            self.bridge_takes_all()
            self.tick(False)
            self.bridge_takes_all()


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

    def lines(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("proactive-agents-room-*.txt"))]

    def setUp(self):
        super().setUp()
        room = mock.patch.object(arn, "resolve_agents_room", return_value=ROOM)
        room.start()
        self.addCleanup(room.stop)

    def test_a_question_that_gets_a_card_gets_its_line_until_the_session_works_again(self):
        self.tick(dialog.account_screen())
        self.tick(dialog.account_screen())
        self.assertEqual((len(self.cards()), self.lines()), (1, [f"[channel: {ROOM}]\n{arn.asked_line()}\n"]))
        for p in (self.ws / "results").glob("*.txt"):
            p.unlink()
        self.tick("")                       # an empty capture proves nothing
        self.assertEqual(self.lines(), [])
        self.tick("● done.\n" + "─" * 60 + "\n❯ \n" + "─" * 60 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
        self.assertEqual(self.lines(), [f"[channel: {ROOM}]\n{arn.over_line()}\n"])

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
