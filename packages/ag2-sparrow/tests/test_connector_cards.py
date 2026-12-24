#!/usr/bin/env python3
"""connector_cards: a connector queues a card, the bridge posts it, and only the owner's tap on that
posted card, in the DM it was posted in, comes back as a command."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the bridge is loaded below: no outer credential selector survives.
isolate_os_environ()

from ag2_sparrow import connector_cards as cc  # noqa: E402

ROOM, OWNER = "!dm:s.space", "@owner:s.space"


def model_card():
    ac, _ = cc._core()
    buttons = [ac.button(label, "reply", reply="Switch to %s" % label, command=ac.reply("model", "agent", alias))
               for label, alias in (("Opus", "opus"), ("Sonnet", "sonnet"))]
    return ac.build("model-switch", "pending", title="Model", body="Pick a model", text="Now: sonnet", buttons=buttons)


def headers(said, event="$card1", **over):
    base = {"access_tier": "owner", "user_id": OWNER, "channel_id": ROOM, "channel_kind": "dm",
            "reply_to_event": event, "card_click": json.dumps({"card_id": "model-switch", "action": said})}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


class ConnectorCards(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state, self.root = Path(d.name) / "bridge-state", Path(d.name) / "work"
        self.root.mkdir()
        self.sent, self.logs = [], []

    def poster(self, answer=None, clock=lambda: 1000.0):
        def post(payload):
            self.sent.append(payload)
            if isinstance(answer, Exception):
                raise answer
            return {"ok": True, "event_id": "$card1"} if answer is None else answer
        return cc.Poster(self.state, post, log=self.logs.append, clock=clock)

    def test_queued_and_posted_cards_are_owner_only_whatever_the_umask(self):
        # A card may carry a sign-in code: its files 0600 and their dirs 0700, an older open dir tightened too.
        outbox = self.state.joinpath(*cc.OUTBOX)
        outbox.mkdir(parents=True, mode=0o755)
        os.chmod(outbox, 0o755)
        (outbox / ("0" * 32 + ".json.tmp")).write_text("{}")
        os.chmod(outbox / ("0" * 32 + ".json.tmp"), 0o644)
        old = os.umask(0o022)
        try:
            body, card = model_card()
            qid = cc.queue(self.state, ROOM, body, card, now=1000.0)
            mode = lambda p: oct(p.stat().st_mode & 0o777)  # noqa: E731
            self.assertEqual((mode(outbox / (qid + ".json")), mode(outbox), mode(outbox.parent)),
                             ("0o600", "0o700", "0o700"))
            cc._write(outbox / ("0" * 32 + ".json"), {"x": 1})
            self.assertEqual(mode(outbox / ("0" * 32 + ".json")), "0o600", "a temp an older writer left is made private")
            (outbox / ("0" * 32 + ".json")).unlink()
            self.assertEqual(self.poster().sweep(), 1, "the card still posts")
            posted = self.state.joinpath(*cc.POSTED)
            self.assertEqual((mode(posted / (qid + ".json")), mode(posted)), ("0o600", "0o700"))
            self.assertEqual(cc.absorb(self.state, self.root), 1, "and is still recorded")
        finally:
            os.umask(old)

    def posted(self):
        body, card = model_card()
        cc.queue(self.state, ROOM, body, card, now=1000.0)
        self.assertEqual(self.poster().sweep(), 1)
        self.assertEqual(cc.absorb(self.state, self.root), 1)

    def test_a_queued_card_is_posted_once_with_the_card_beside_its_plain_line(self):
        body, card = model_card()
        qid = cc.queue(self.state, ROOM, body, card, now=1000.0)
        self.assertEqual(self.poster().sweep(), 1)
        (sent,) = self.sent
        self.assertEqual((sent["op"], sent["room_id"], sent["body"], sent["dedupe_key"]),
                         ("message", ROOM, "Pick a model", "agent-card:" + qid))
        self.assertEqual(sent["extra_content"], {"space.ag2.card": card})
        self.assertEqual(self.poster().sweep(), 0, "nothing is posted twice")
        self.assertEqual(len(self.sent), 1)

    def test_cards_queued_between_two_sweeps_are_posted_in_the_order_they_were_queued(self):
        ac, _ = cc._core()
        for n in range(12):
            cc.queue(self.state, ROOM, "card %d" % n,
                     ac.build("model-switch", "info", title="Model", body="b", text="step %d" % n)[1])
        self.assertEqual(self.poster().sweep(), 12)
        self.assertEqual([sent["body"] for sent in self.sent], ["card %d" % n for n in range(12)])

    def test_a_card_waits_behind_an_earlier_unposted_one_of_the_same_card_and_others_do_not(self):
        ac, _ = cc._core()

        def card(card_id, text):
            return ac.build(card_id, "info", title="T", body="b", text=text)[1]

        cc.queue(self.state, ROOM, "outcome", card("model-switch", "the outcome"))
        cc.queue(self.state, ROOM, "menu", card("model-switch", "the menu"))
        cc.queue(self.state, ROOM, "other card", card("account-switch", "another card"))
        cc.queue(self.state, "!other:s.space", "other room", card("model-switch", "another room"))
        fails = {"outcome"}

        def post(payload):
            self.sent.append(payload["body"])
            if payload["body"] in fails:
                raise OSError("down")
            return {"ok": True, "event_id": "$e%d" % len(self.sent)}

        poster = cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0)
        self.assertEqual(poster.sweep(), 2)
        self.assertEqual(self.sent, ["outcome", "other card", "other room"], "the menu waits behind the outcome")
        fails.clear()
        self.assertEqual(poster.sweep(), 2)
        self.assertEqual(self.sent[3:], ["outcome", "menu"], "then both, in the order queued")
        # A post that returns no event id holds what is behind it the same way.
        cc.queue(self.state, ROOM, "first", card("model-switch", "1"))
        cc.queue(self.state, ROOM, "second", card("model-switch", "2"))
        self.assertEqual(cc.Poster(self.state, lambda p: {"ok": True}, log=self.logs.append, clock=lambda: 1000.0).sweep(), 0)
        self.assertEqual(len(list((self.state / "agent-cards" / "outbox").iterdir())), 2)

    def test_a_keyed_card_queued_again_is_one_card_before_and_after_it_is_posted(self):
        body, card = model_card()
        first = cc.queue(self.state, ROOM, body, card, key="notice-1", at_ns=1234)
        self.assertEqual(cc.queue(self.state, ROOM, body, card, key="notice-1", at_ns=1234), first)
        self.assertEqual(len(list((self.state / "agent-cards" / "outbox").iterdir())), 1, "queued once")
        self.assertEqual(self.poster().sweep(), 1)
        self.assertEqual(cc.absorb(self.state, self.root), 1)
        # After it was posted and recorded, the same call is still not a second card.
        self.assertEqual(cc.queue(self.state, ROOM, body, card, key="notice-1", at_ns=1234), first)
        self.assertEqual((self.poster().sweep(), len(self.sent)), (0, 1))
        # Another key is another card, and keyed cards keep the order of the moment they were decided.
        later = cc.queue(self.state, ROOM, body, card, key="notice-2", at_ns=5000)
        earlier = cc.queue(self.state, ROOM, body, card, key="notice-0", at_ns=100)
        self.assertLess(earlier, later)
        self.assertEqual(self.poster().sweep(), 2)
        # A marker older than a week is forgotten the next time a keyed card is queued.
        old = self.state / "agent-cards" / "keys" / first
        os.utime(old, (1.0, 1.0))
        cc.queue(self.state, ROOM, body, card, key="notice-3", at_ns=6000)
        self.assertFalse(old.exists())
        with mock.patch.object(Path, "iterdir", side_effect=OSError("gone")):
            cc._forget_old_keys(self.state / "agent-cards" / "keys")

    def test_a_card_queued_as_an_edit_is_shown_in_place_of_the_tapped_card_and_recorded_under_it(self):
        ac, _ = cc._core()
        self.posted()                                   # the menu, as $card1
        settled = ac.build("model-switch-status", "done", title="Model", body="Model: now Opus", text="Switched.")
        qid = cc.queue(self.state, ROOM, *settled, edit="$card1")
        self.assertEqual(self.poster({"ok": True, "event_id": "$edit1"}).sweep(), 1)
        sent = self.sent[-1]
        self.assertEqual((sent["op"], sent["event_id"], sent["room_id"], sent["dedupe_key"]),
                         ("edit", "$card1", ROOM, "agent-card-edit:" + qid))
        self.assertEqual(sent["extra_content"], {"space.ag2.card": settled[1]})
        self.assertEqual(cc.absorb(self.state, self.root), 1)
        # The menu's buttons no longer act: the event now shows the settled card.
        # The owner's tap on it is stale (refused with the out-of-date line), never a forgery and never acted on.
        verdict = cc.click(headers("Switch to Opus"), "Switch to Opus", self.root)
        self.assertEqual(verdict.verdict, cc._core()[0].STALE)
        with self.assertRaises(ValueError):
            cc.queue(self.state, ROOM, *settled, edit="not-an-event")

    def test_a_taps_answer_is_posted_under_the_tap_and_the_tapped_card_points_to_it(self):
        ac, _ = cc._core()
        self.posted()                                   # the menu, as $card1
        answer = ac.build("model-switch-status", "pending", title="Model", body="Switching", text="Switching to Opus.",
                          buttons=[ac.button("Undo", "reply", reply="Undo", command=ac.reply("model", "agent", "undo"))])
        qid = cc.queue(self.state, ROOM, *answer, edit="$card1", below=True)
        self.assertEqual(self.poster({"ok": True, "event_id": "$answer1"}).sweep(), 1)
        new, moved = self.sent[-2:]
        self.assertEqual((new["op"], new.get("event_id"), new["dedupe_key"]), ("message", None, "agent-card:" + qid))
        self.assertEqual((moved["op"], moved["event_id"], moved["dedupe_key"], moved["body"]),
                         ("edit", "$card1", "agent-card-moved:" + qid, cc.ANSWERED_BELOW))
        pointer = moved["extra_content"]["space.ag2.card"]
        self.assertEqual((pointer["id"], pointer["text"], pointer.get("buttons")), (cc.POINTER_CARD, cc.ANSWERED_BELOW, None))
        self.assertIsNone(ac.problem(pointer), "the client draws the pointer")
        self.assertEqual(cc.moved_to(self.state, "$card1"), "$answer1")
        self.assertEqual(cc.absorb(self.state, self.root), 2)
        # The tapped menu's buttons stop acting, as after an edit in place; the answer's act.
        self.assertEqual(cc.click(headers("Switch to Opus"), "Switch to Opus", self.root).verdict, ac.STALE)
        undo = headers("Undo", event="$answer1", card_click=json.dumps({"card_id": "model-switch-status", "action": "Undo"}))
        self.assertEqual(cc.click(undo, "Undo", self.root).verdict, ac.COMMAND)

    def test_a_later_edit_of_a_tapped_card_lands_on_its_answer_below_one_hop_only(self):
        ac, _ = cc._core()
        self.posted()
        note = lambda text: ac.build("model-switch-status", "done", title="Model", body=text, text=text)
        cc.queue(self.state, ROOM, *note("Switching."), edit="$card1", below=True)
        self.poster({"ok": True, "event_id": "$answer1"}).sweep()
        # How it ended edits the answer in place, not the pointer left behind, and does not move again.
        cc.queue(self.state, ROOM, *note("Switched."), edit="$card1")
        cc.queue(self.state, ROOM, *note("Switched, really."), edit="$card1", below=True)
        self.sent.clear()
        self.poster({"ok": True, "event_id": "$answer1"}).sweep()
        self.poster({"ok": True, "event_id": "$answer1"}).sweep()
        self.assertEqual([(p["op"], p.get("event_id")) for p in self.sent], [("edit", "$answer1"), ("edit", "$answer1")])
        # A tap on the answer moves its own answer below it; an edit of the first card still lands one hop away.
        cc.queue(self.state, ROOM, *note("Again."), edit="$answer1", below=True)
        self.poster({"ok": True, "event_id": "$answer2"}).sweep()
        self.assertEqual((cc.moved_to(self.state, "$answer1"), cc.moved_to(self.state, "$card1")), ("$answer2", "$answer1"))
        self.assertEqual(cc.moved_to(self.state, "$never"), "$never")

    def test_the_answer_stands_when_the_tapped_card_cannot_be_pointed_to_it(self):
        ac, _ = cc._core()
        self.posted()
        answer = ac.build("model-switch-status", "done", title="Model", body="Switched", text="Switched.")
        cc.queue(self.state, ROOM, *answer, edit="$card1", below=True)

        def post(payload):
            self.sent.append(payload)
            if payload["op"] == "edit":
                raise OSError("relay down")
            return {"ok": True, "event_id": "$answer1"}
        self.assertEqual(cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0).sweep(), 1)
        self.assertEqual(cc.moved_to(self.state, "$card1"), "$answer1")
        self.assertIn("agent-card: the tapped card was not pointed to its answer (OSError)", self.logs)
        # No answer posted: nothing to point to, nothing moved, and the card stays queued.
        qid = cc.queue(self.state, ROOM, *answer, edit="$other", below=True)
        self.sent.clear()
        self.assertEqual(self.poster({"ok": False}).sweep(), 0)
        self.assertEqual([p["op"] for p in self.sent], ["message"])
        self.assertEqual((cc.moved_to(self.state, "$other"), cc.outcome(self.state, qid)), ("$other", ""))

    def below_answer(self):
        """The menu posted and recorded as $card1, and an answer with a button queued under a tap on it."""
        ac, _ = cc._core()
        self.posted()
        answer = ac.build("model-switch-status", "pending", title="Model", body="Switching", text="Switching to Opus.",
                          buttons=[ac.button("Undo", "reply", reply="Undo", command=ac.reply("model", "agent", "undo"))])
        return cc.queue(self.state, ROOM, *answer, edit="$card1", below=True)

    def undo_tap(self):
        ac, _ = cc._core()
        tap = headers("Undo", event="$answer1", card_click=json.dumps({"card_id": "model-switch-status", "action": "Undo"}))
        return cc.click(tap, "Undo", self.root).verdict

    def test_a_tap_on_the_answer_acts_while_the_tapped_card_is_still_being_pointed_to_it(self):
        ac, _ = cc._core()
        self.below_answer()
        during = {}

        def post(payload):
            self.sent.append(payload)
            if payload["op"] == "edit":
                # The pointer edit is on its way (it may be slow): the owner already sees the answer and taps it.
                cc.absorb(self.state, self.root)
                during.update(tap=self.undo_tap(), moved=cc.moved_to(self.state, "$card1"),
                              old=cc.click(headers("Switch to Opus"), "Switch to Opus", self.root).verdict)
            return {"ok": True, "event_id": "$answer1"}
        self.assertEqual(cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0).sweep(), 1)
        self.assertEqual([p["op"] for p in self.sent[-2:]], ["message", "edit"])
        self.assertEqual(during, {"tap": ac.COMMAND, "moved": "$answer1", "old": ac.STALE})

    def desk(self, pause, clock=None):
        from ag2_sparrow import card_desk
        return card_desk.Desk(str(self.root), lambda f, b: None, lambda t: t, [], bridge_state=self.state,
                              clock=clock or (lambda: 0.0), pause=pause)

    def answer_tap(self, event="$answer1"):
        return headers("Undo", event=event, card_click=json.dumps({"card_id": "model-switch-status", "action": "Undo"}))

    def test_a_tap_on_the_answer_before_its_send_is_answered_waits_for_its_record_and_acts_once(self):
        # Review on #6925: the room shows the new card while the send's answer is still on its way; a tap
        # then must not be refused (no record yet) and must act only once that record is in.
        ac, _ = cc._core()
        self.below_answer()
        self.sent.clear()
        self.assertEqual(cc.click(self.answer_tap(), "Undo", self.root).verdict, ac.FORGED, "unrecorded: not a command")
        poster, sweeps = self.poster({"ok": True, "event_id": "$answer1"}), []

        def pause(_s):
            sweeps.append(poster.sweep())    # the bridge's own thread: the send's answer comes in meanwhile
        verdict = self.desk(pause).judged(self.answer_tap(), "Undo")
        self.assertEqual((verdict.verdict, verdict.command.verb), (ac.COMMAND, "undo"))
        self.assertEqual(sweeps, [1], "judged once the answer was recorded, not before")
        self.assertEqual([p["op"] for p in self.sent], ["message", "edit"])
        # A tap on an id that is not the posted card is still refused once the card is recorded: waited for, never trusted.
        self.assertEqual(self.desk(pause).judged(self.answer_tap("$other"), "Undo").verdict, ac.FORGED)

    def test_a_tap_whose_card_is_recorded_between_the_last_absorb_and_the_queue_check_acts(self):
        # Review on #6925: the bridge posts and removes the queue entry after the desk's absorb but before its
        # queue check; the record is on disk, not in the ledger, and the tap must still be judged on it.
        ac, _ = cc._core()
        self.below_answer()
        poster, real, handed = self.poster({"ok": True, "event_id": "$answer1"}), cc.in_flight, []

        def in_flight(*a):
            if not handed:
                handed.append(poster.sweep())       # the handoff: posted, recorded, dequeued, right here
            return real(*a)
        with mock.patch.object(cc, "in_flight", in_flight):
            verdict = self.desk(lambda s: self.fail("the queue is clear: no wait")).judged(self.answer_tap(), "Undo")
        self.assertEqual(handed, [1])
        self.assertEqual(verdict.verdict, ac.COMMAND)
        with mock.patch.object(cc, "in_flight", lambda *a: False):
            self.assertEqual(self.desk(lambda s: None).judged(self.answer_tap("$other"), "Undo").verdict, ac.FORGED,
                             "still checked against the record: another event is refused")

    def test_a_tap_after_a_lost_send_answer_is_held_until_the_resend_records_it_and_never_acts_twice(self):
        # Review on #6925: the send went through but its answer was lost; the card is sent again under its
        # key (one message at the server), and a tap on it meanwhile waits for that record.
        from ag2_sparrow import card_desk
        ac, _ = cc._core()
        qid = self.below_answer()
        self.sent.clear()
        now, answers = [1000.0], [TimeoutError("answer lost"), {"ok": True, "event_id": "$answer1"}]

        def post(payload):
            self.sent.append(payload)
            got = answers.pop(0) if payload["op"] == "message" else {"ok": True, "event_id": "$card1"}
            if isinstance(got, Exception):
                raise got
            return got
        poster = cc.Poster(self.state, post, log=self.logs.append, clock=lambda: now[0])
        self.assertEqual(poster.sweep(), 0)     # posted at the server, but this side never heard so

        def pause(_s):
            now[0] += cc.RETRY_BASE_S       # the retry's wait passes on the bridge's thread
            poster.sweep()
        verdict = self.desk(pause).judged(self.answer_tap(), "Undo")
        self.assertEqual(verdict.verdict, ac.COMMAND)
        messages = [p for p in self.sent if p["op"] == "message"]
        self.assertEqual({p["dedupe_key"] for p in messages}, {"agent-card:" + qid}, "the resend is the same message")
        self.assertEqual(len(messages), 2)
        # The same task served again (a connector restart before it was done) is judged the same, once more, at once.
        self.assertEqual(self.desk(lambda s: self.fail("no wait")).judged(self.answer_tap(), "Undo").verdict, ac.COMMAND)
        # A card that stays unrecorded past the wait is not refused: the task is served again later.
        self.setUp()
        self.below_answer()
        clock = iter(range(0, 1000, 5))
        with self.assertRaises(card_desk.TapPending), mock.patch.object(cc, "absorb", side_effect=OSError("ledger")):
            self.desk(lambda s: None, clock=lambda: float(next(clock))).judged(self.answer_tap(), "Undo")

    def test_a_sweep_stopped_while_recording_an_answer_below_is_finished_by_the_next(self):
        ac, _ = cc._core()

        class Stopped(BaseException):
            """The process ending mid-sweep: nothing in the sweep catches it."""

        def run(stop_at):
            """One sweep stopped at `stop_at`, then a new process's sweep; whether the stop was reached."""
            self.setUp()
            qid = self.below_answer()
            self.sent.clear()
            real_write, real_dirs, writes, hit = cc._write, cc._private_dirs, [0], []

            def write(path, record):
                writes[0] += 1
                if stop_at == ("write", writes[0]):
                    hit.append(1)
                    raise Stopped()
                real_write(path, record)

            def dirs(folder):
                if stop_at == "before-moved" and folder.name == cc.MOVED[-1]:
                    hit.append(1)
                    raise Stopped()      # the answer's event is known; where the tapped card went is not saved yet
                real_dirs(folder)
            with mock.patch.object(cc, "_write", write), mock.patch.object(cc, "_private_dirs", dirs):
                try:
                    self.poster({"ok": True, "event_id": "$answer1"}).sweep()
                except Stopped:
                    pass
            self.poster({"ok": True, "event_id": "$answer1"}).sweep()
            self.poster({"ok": True, "event_id": "$answer1"}).sweep()
            cc.absorb(self.state, self.root)
            self.assertEqual(cc.moved_to(self.state, "$card1"), "$answer1", stop_at)
            self.assertEqual(cc.outcome(self.state, qid), "posted", stop_at)
            self.assertEqual(self.undo_tap(), ac.COMMAND, stop_at)
            self.assertEqual(cc.click(headers("Switch to Opus"), "Switch to Opus", self.root).verdict, ac.STALE, stop_at)
            # One answer, under one key, and the tapped card pointed to it; never an edit of the answer by itself.
            self.assertEqual({(p["op"], p.get("event_id"), p["dedupe_key"]) for p in self.sent},
                             {("message", None, "agent-card:" + qid), ("edit", "$card1", "agent-card-moved:" + qid)}, stop_at)
            self.assertEqual(list(self.state.joinpath(*cc.OUTBOX).glob("*.json")), [], stop_at)
            return bool(hit)
        self.assertTrue(run("before-moved"))
        stops = 0
        while run(("write", stops + 1)):
            stops += 1
        self.assertGreaterEqual(stops, 4, "the attempt mark, the note of the answer and both records")

    def test_an_edit_the_server_refuses_is_posted_as_a_new_card_and_a_network_failure_is_retried(self):
        ac, _ = cc._core()
        body, card = ac.build("model-switch-status", "done", title="Model", body="Model: now Opus", text="Switched.")

        class Refused(Exception):
            code = 404

        cc.queue(self.state, ROOM, body, card, edit="$card1")
        self.assertEqual(self.poster(OSError("down")).sweep(), 0, "no answer: kept for the next sweep")
        calls = []

        def post(payload):
            calls.append(payload["op"])
            if payload["op"] == "edit":
                raise Refused()
            return {"ok": True, "event_id": "$new1"}

        self.assertEqual(cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0).sweep(), 1)
        self.assertEqual(calls, ["edit", "message"])
        cc.queue(self.state, ROOM, body, card, edit="$card1")
        calls.clear()
        self.assertEqual(cc.Poster(self.state, lambda p: calls.append(p["op"]) or (
            {"is_error": True} if p["op"] == "edit" else {"event_id": "$new2"}),
            log=self.logs.append, clock=lambda: 1000.0).sweep(), 1)
        self.assertEqual(calls, ["edit", "message"], "an edit not accepted is a new card")
        posted = sorted((self.state / "agent-cards" / "posted").iterdir())
        self.assertEqual([json.loads(p.read_text())["event_id"] for p in posted], ["$new1", "$new2"])

    def test_what_became_of_a_queued_card_is_recorded_and_outlives_its_receipt(self):
        outbox = self.state.joinpath(*cc.OUTBOX)
        posted = cc.queue(self.state, ROOM, *model_card(), now=1000.0)
        self.assertEqual(cc.outcome(self.state, posted), "", "queued is not an outcome")
        self.assertEqual(self.poster(OSError("down")).sweep(), 0)
        self.assertEqual(cc.outcome(self.state, posted), "", "nor is a post that failed")
        self.assertEqual(self.poster().sweep(), 1)
        self.assertEqual(cc.outcome(self.state, posted), "posted")
        self.assertEqual(cc.absorb(self.state, self.root), 1)
        self.assertEqual(cc.outcome(self.state, posted), "posted", "the receipt is consumed; the outcome stays")
        # Dropped for age, and dropped for being unreadable: both are recorded before the entry goes.
        aged = cc.queue(self.state, ROOM, *model_card(), now=1000.0)
        self.assertEqual(self.poster(clock=lambda: 1000.0 + cc.MAX_QUEUED_S + 1).sweep(), 0)
        broken = "0" * 31 + "f"
        outbox.joinpath(broken + ".json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.poster().sweep(), 0)
        self.assertEqual((cc.outcome(self.state, aged), cc.outcome(self.state, broken), list(outbox.iterdir())),
                         ("dropped", "dropped", []))
        # Only a queue id is looked up, only the two words are an outcome, and an old one is forgotten.
        folder = self.state.joinpath(*cc.OUTCOMES)
        folder.joinpath("1" * 32).write_text("maybe", encoding="utf-8")
        self.assertEqual([cc.outcome(self.state, q) for q in ("1" * 32, "2" * 32, "../keys/x", "", None)], [""] * 5)
        os.utime(folder / aged, (0, 0))
        self.poster().sweep()
        cc._settle(self.state, "3" * 32, "posted")
        self.assertEqual((cc.outcome(self.state, aged), cc.outcome(self.state, posted)), ("", "posted"))

    def test_a_card_posted_before_a_local_failure_is_never_expired_as_dropped(self):
        outbox = self.state.joinpath(*cc.OUTBOX)
        late = lambda: 1000.0 + cc.MAX_QUEUED_S + 60  # noqa: E731
        # Posted and its receipt written; then recording the outcome fails, and the entry stays queued.
        qid = cc.queue(self.state, ROOM, *model_card(), now=1000.0)
        with mock.patch.object(cc, "_settle", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.poster().sweep()
        self.assertEqual((len(self.sent), cc.outcome(self.state, qid)), (1, ""))
        self.assertEqual(self.poster(clock=late).sweep(), 0, "past the deadline: not posted again, not dropped")
        self.assertEqual((len(self.sent), cc.outcome(self.state, qid), list(outbox.iterdir())), (1, "posted", []))
        # The outcome was recorded but the entry could not be removed: the next sweep, late, keeps it posted.
        qid = cc.queue(self.state, ROOM, *model_card(), now=1000.0)
        with mock.patch.object(Path, "unlink", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                self.poster().sweep()
        cc.absorb(self.state, self.root)
        self.assertEqual(self.poster(clock=late).sweep(), 0)
        self.assertEqual((len(self.sent), cc.outcome(self.state, qid), list(outbox.iterdir())), (2, "posted", []))

    def test_an_expiry_after_a_send_that_failed_is_unsure_and_only_that_may_be_queued_again_under_its_key(self):
        late = lambda: 1000.0 + cc.MAX_QUEUED_S + 60  # noqa: E731
        body, card = model_card()
        keyed = dict(key="k1", at_ns=5)
        qid = cc.queue(self.state, ROOM, body, card, now=1000.0, **keyed)
        self.assertEqual(self.poster(OSError("timed out")).sweep(), 0)     # it may have reached the server
        self.assertEqual(self.poster(clock=late).sweep(), 0)
        self.assertEqual(cc.outcome(self.state, qid), "unsure", "not a confirmed drop")
        self.assertEqual(cc.queue(self.state, ROOM, body, card, **keyed), qid)
        self.assertEqual(list(self.state.joinpath(*cc.OUTBOX).iterdir()), [], "a plain repeat is still one card")
        # The replacement cannot be written: the unsure record is still there, so a restart can try again.
        with mock.patch.object(cc, "_write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                cc.queue(self.state, ROOM, body, card, again=True, **keyed)
        self.assertEqual((cc.outcome(self.state, qid), list(self.state.joinpath(*cc.OUTBOX).iterdir())), ("unsure", []))
        self.assertEqual(cc.queue(self.state, ROOM, body, card, again=True, now=5000.0, **keyed), qid, "the same id: the same dedupe key")
        entry = self.state.joinpath(*cc.OUTBOX) / (qid + ".json")
        # The connector retires nothing: `unsure` stands, and the entry remembers a send was tried.
        self.assertEqual((cc.outcome(self.state, qid), json.loads(entry.read_text())["attempted"]), ("unsure", True))
        # Asked again while it is queued: the entry is not rewritten, so its age is not reset.
        cc.queue(self.state, ROOM, body, card, again=True, now=9000.0, **keyed)
        self.assertEqual(json.loads(entry.read_text())["queued_at"], 5000.0)
        # It expires before any new send: still unsure, never a false drop.
        self.assertEqual(self.poster(clock=lambda: 5000.0 + cc.MAX_QUEUED_S + 1).sweep(), 0)
        self.assertEqual((cc.outcome(self.state, qid), entry.exists()), ("unsure", False))
        # Queued once more and posted. The bridge's `posted` is the last word: nothing the connector
        # does after the sweep (a late repeat of the same call) can take it back or queue it again.
        cc.queue(self.state, ROOM, body, card, again=True, now=1000.0, **keyed)
        self.sent.clear()
        self.assertEqual(self.poster().sweep(), 1)
        self.assertEqual((self.sent[0]["dedupe_key"], cc.outcome(self.state, qid)), ("agent-card:" + qid, "posted"))
        self.assertEqual(cc.queue(self.state, ROOM, body, card, again=True, **keyed), qid)
        self.assertEqual((cc.outcome(self.state, qid), list(self.state.joinpath(*cc.OUTBOX).iterdir())), ("posted", []))
        # Never tried at all (the bridge was not running): a confirmed drop.
        idle = cc.queue(self.state, ROOM, body, card, now=1000.0, key="k2", at_ns=6)
        self.assertEqual(self.poster(clock=late).sweep(), 0)
        self.assertEqual(cc.outcome(self.state, idle), "dropped")

    def test_an_outcome_that_cannot_be_recorded_leaves_the_card_queued(self):
        qid = cc.queue(self.state, ROOM, *model_card(), now=1000.0)
        with mock.patch.object(cc, "_settle", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.poster().sweep()
        self.assertTrue((self.state.joinpath(*cc.OUTBOX) / (qid + ".json")).is_file(), "never gone without a reason")
        self.assertEqual(self.poster().sweep(), 0, "its receipt is there: settled, not posted a second time")
        self.assertEqual((cc.outcome(self.state, qid), len(self.sent)), ("posted", 1))

    def test_an_edit_answered_without_its_event_id_is_not_applied_and_stays_queued(self):
        ac, _ = cc._core()
        body, card = ac.build("model-switch-status", "done", title="Model", body="Model: now Opus", text="Switched.")
        cc.queue(self.state, ROOM, body, card, edit="$card1")
        calls = []
        ok_only = cc.Poster(self.state, lambda p: calls.append(p["op"]) or {"ok": True}, log=self.logs.append,
                            clock=lambda: 1000.0)
        self.assertEqual(ok_only.sweep(), 0, "success-shaped, no receipt: neither applied nor posted again")
        self.assertEqual(calls, ["edit"])
        self.assertEqual(list((self.state / "agent-cards" / "posted").glob("*.json")), [])
        self.assertEqual(len(list((self.state / "agent-cards" / "outbox").glob("*.json"))), 1)
        # A refusal that also carries an id is a refusal: the card is posted as a new one.
        calls.clear()
        refusing = cc.Poster(self.state, lambda p: calls.append(p["op"]) or (
            {"ok": False, "error": "refused", "event_id": "$diagnostic"} if p["op"] == "edit" else {"ok": True, "event_id": "$new"}),
            log=self.logs.append, clock=lambda: 1000.0 + cc.RETRY_MAX_S)
        self.assertEqual((refusing.sweep(), calls), (1, ["edit", "message"]))
        (receipt,) = (self.state / "agent-cards" / "posted").glob("*.json")
        self.assertEqual((json.loads(receipt.read_text())["event_id"], "edited" in json.loads(receipt.read_text())), ("$new", False))

    def test_a_throttled_or_ambiguous_edit_is_retried_under_its_own_key_and_only_a_refusal_is_a_new_card(self):
        ac, _ = cc._core()
        body, card = ac.build("model-switch-status", "done", title="Model", body="Model: now Opus", text="Switched.")

        class Status(Exception):
            def __init__(self, code):
                self.code = code

        answers = [Status(429), {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 2000}, TimeoutError("slow"), Status(503),
                   {"ok": True}, {"ok": True, "event_id": "$edit9"}]
        sent, now = [], [1000.0]

        def post(payload):
            sent.append(payload)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        qid = cc.queue(self.state, ROOM, body, card, edit="$card1", now=1000.0)
        poster = cc.Poster(self.state, post, log=self.logs.append, clock=lambda: now[0])
        self.assertEqual(poster.sweep(), 0)
        self.assertEqual(poster.sweep(), 0, "backing off: not sent again at once")
        self.assertEqual(len(sent), 1)
        for _ in range(5):
            now[0] += cc.RETRY_MAX_S
            poster.sweep()
        self.assertEqual([(p["op"], p["event_id"], p["dedupe_key"]) for p in sent],
                         [("edit", "$card1", "agent-card-edit:" + qid)] * 6, "one edit, the same key every time, no new message")
        (receipt,) = (self.state / "agent-cards" / "posted").glob("*.json")
        self.assertEqual((json.loads(receipt.read_text())["event_id"], json.loads(receipt.read_text())["edited"]), ("$card1", True))
        self.assertEqual([cc.edit_verdict(a) for a in ({"ok": True, "event_id": "$e"}, {"ok": False}, {"error": "refused", "event_id": "$d"},
                                                       {"status": 429}, {"ok": True}, None)],
                         ["accepted", "refused", "refused", "throttled", "unknown", "unknown"])
        # A refusal for good is one new card.
        receipt.unlink()
        cc.queue(self.state, ROOM, body, card, edit="$card1", now=now[0])
        calls = []

        def refuse(payload):
            calls.append(payload["op"])
            if payload["op"] == "edit":
                raise Status(404)
            return {"ok": True, "event_id": "$new"}
        self.assertEqual((cc.Poster(self.state, refuse, log=self.logs.append, clock=lambda: now[0]).sweep(), calls), (1, ["edit", "message"]))

    def test_a_send_that_times_out_waits_before_its_next_try_doubling_under_the_same_key(self):
        import socket
        body, card = model_card()
        qid = cc.queue(self.state, ROOM, body, card, edit="$card1", now=1000.0)
        sent, now = [], [1000.0]

        def post(payload):
            sent.append((payload["op"], payload["dedupe_key"]))
            if len(sent) <= 3:
                raise (TimeoutError("slow") if len(sent) != 2 else socket.timeout("slow"))
            return {"ok": True, "event_id": "$edit1"}

        poster = cc.Poster(self.state, post, log=self.logs.append, clock=lambda: now[0])
        waits = []
        for _ in range(3):
            self.assertEqual(poster.sweep(), 0)
            entry = json.loads((self.state / "agent-cards" / "outbox" / (qid + ".json")).read_text())
            waits.append(entry["not_before"] - now[0])
            self.assertEqual(poster.sweep(), 0, "not tried again before its wait is over")
            now[0] = entry["not_before"]
        self.assertEqual(waits, [cc.RETRY_BASE_S, 2 * cc.RETRY_BASE_S, 4 * cc.RETRY_BASE_S])
        self.assertEqual(poster.sweep(), 1)
        self.assertEqual(sent, [("edit", "agent-card-edit:" + qid)] * 4, "the same edit, the same key, no new message")

    def test_an_edit_waits_behind_an_earlier_edit_of_the_same_event_whatever_card_each_carries(self):
        ac, _ = cc._core()
        status = ac.build("model-switch-status", "done", title="Model", body="Model: now Opus", text="Switched.")
        menu = model_card()
        cc.queue(self.state, ROOM, *status, edit="$card1")
        cc.queue(self.state, ROOM, *menu, edit="$card1")
        cc.queue(self.state, ROOM, *menu, edit="$card2")
        sent = []

        def post(payload):
            if payload["event_id"] == "$card1" and not any(p["event_id"] == "$card1" for p in sent):
                sent.append(payload)
                raise OSError("down")       # the older status edit fails once
            sent.append(payload)
            return {"ok": True, "event_id": "$e%d" % len(sent)}

        poster = cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0)
        self.assertEqual(poster.sweep(), 1, "only the edit of the other event goes out")
        self.assertEqual([(p["event_id"], p["extra_content"]["space.ag2.card"]["id"]) for p in sent],
                         [("$card1", "model-switch-status"), ("$card2", menu[1]["id"])])
        self.assertEqual(poster.sweep(), 2)
        self.assertEqual([(p["event_id"], p["extra_content"]["space.ag2.card"]["id"]) for p in sent[2:]],
                         [("$card1", "model-switch-status"), ("$card1", menu[1]["id"])], "in the order they were queued")

    def test_a_card_that_would_not_render_or_has_no_room_is_refused_at_the_queue(self):
        body, card = model_card()
        for room, line, bad in (("", body, card), ("not-a-room", body, card), (ROOM, "", card),
                                (ROOM, "two\nlines", card), (ROOM, body, dict(card, kind="other"))):
            with self.assertRaises(ValueError):
                cc.queue(self.state, room, line, bad)
        self.assertEqual(self.poster().sweep(), 0)

    def test_a_room_id_without_a_server_is_a_room_at_the_queue_and_at_the_post(self):
        body, card = model_card()
        cc.queue(self.state, "!31hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM", body, card)
        self.assertEqual(self.poster().sweep(), 1)
        self.assertEqual(self.sent[0]["room_id"], "!31hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM")

    def test_a_failed_post_stays_queued_and_an_old_one_is_dropped(self):
        body, card = model_card()
        cc.queue(self.state, ROOM, body, card, now=1000.0)
        for answer in (OSError("down"), {"ok": True}, {"event_id": "not-an-event"}, "text"):
            self.assertEqual(self.poster(answer).sweep(), 0)
        self.assertEqual(cc.absorb(self.state, self.root), 0, "an unposted card is in no ledger")
        self.assertEqual(self.poster().sweep(), 1, "the retry posts it")
        cc.queue(self.state, ROOM, body, card, now=1000.0)
        self.assertEqual(self.poster(clock=lambda: 1000.0 + cc.MAX_QUEUED_S + 1).sweep(), 0)
        self.assertTrue(any("dropped" in line for line in self.logs))
        self.assertEqual(len(self.sent), 5)

    def test_files_that_are_not_queue_entries_are_left_or_removed_without_a_post(self):
        box = self.state.joinpath(*cc.OUTBOX)
        box.mkdir(parents=True)
        (box / "note.txt").write_text("not ours")
        (box / ("a" * 32 + ".json")).write_text("[")
        (box / ("b" * 32 + ".json")).write_text(json.dumps({"room": ROOM, "card": "x"}))
        self.assertEqual(self.poster().sweep(), 0)
        self.assertEqual((self.sent, sorted(p.name for p in box.iterdir())), ([], ["note.txt"]))

    def test_the_owners_tap_on_the_posted_card_in_its_dm_is_the_buttons_command(self):
        self.posted()
        verdict = cc.click(headers("Switch to Opus"), "Switch to Opus", self.root)
        self.assertEqual((verdict.verdict, verdict.command.kind, verdict.command.target, verdict.command.verb),
                         ("command", "model", "agent", "opus"))

    def test_any_other_click_is_refused(self):
        said = "Switch to Opus"
        before = cc.click(headers(said), said, self.root)
        self.assertEqual(before.verdict, "forged_or_stale_click", "a card the bridge never posted")
        self.posted()
        cases = {
            "another sender tier": headers(said, access_tier="team"),
            "a collaborator": headers(said, access_tier="team", collaborator="true"),
            "another room": headers(said, channel_id="!other:s.space"),
            "a shared room": headers(said, channel_kind="room"),
            "another card's event": headers(said, event="$other"),
            "the text without a tap": headers(said, card_click=None),
            "an unreadable click": headers(said, card_click="invalid"),
            "another card id": headers(said, card_click=json.dumps({"card_id": "x", "action": said})),
        }
        for name, heads in cases.items():
            self.assertEqual(cc.click(heads, said, self.root).verdict, "forged_or_stale_click", name)
        offered = cc.click(headers("Switch to Fable"), "Switch to Fable", self.root)
        self.assertEqual(offered.verdict, "forged_or_stale_click", "a button the card did not have")
        self.assertEqual(cc.click({"access_tier": "owner", "user_id": OWNER, "channel_id": ROOM, "channel_kind": "dm"},
                                  "hello", self.root).verdict, "not_a_card", "ordinary chat")


CODE, LINK = "WXYZ-98765", "https://auth.openai.com/codex/device?user_code=WXYZ-98765"


class ThenFollowUp(unittest.TestCase):
    """A queued card's `then`: the bridge calls the one allowed action once the card is posted, bound to the
    event it was posted at, at most once, and leaves only the result word for the connector."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = Path(d.name) / "bridge-state"
        self.sent, self.logs, self.calls, self.seen = [], [], [], []

    def poster(self, answer=None, event="$card1", act=None):
        def post(payload):
            self.sent.append(payload)
            return {"ok": True, "event_id": event if payload["op"] == "message" else payload["event_id"]}

        def call(payload, timeout):
            self.calls.append((payload, timeout))
            # What the entry holds while the call runs: the follow-up is already gone from it.
            self.seen.append([cc._read(e) for e in cc._entries(self.state.joinpath(*cc.OUTBOX))])
            if isinstance(answer, BaseException):
                raise answer
            return {"result": {"status": "sent"}} if answer is None else answer
        return cc.Poster(self.state, post, log=self.logs.append, clock=lambda: 1000.0,
                         act=call if act is None else act, background=lambda work: work())

    def then(self, **over):
        return dict(cc.email_then(CODE, 2_000_000, LINK, "t-1"), **over)

    def queue(self, then=None, **kw):
        body, card = model_card()
        return cc.queue(self.state, ROOM, body, card, now=1000.0, then=self.then() if then is None else then, **kw)

    def test_the_bridge_calls_the_account_action_once_bound_to_the_event_the_card_was_posted_at(self):
        qid = self.queue(key="codex-device-email:s1", at_ns=7)
        self.assertEqual(self.poster(event="$posted9").sweep(), 1)
        [(payload, timeout)] = self.calls
        self.assertEqual(qid, cc.queue_id("codex-device-email:s1", 7))
        self.assertEqual((payload, timeout), ({
            "action": cc.EMAIL_ACTION, "target_kind": "account", "operation_id": "signin-code-email:" + qid,
            "arguments": {"template": cc.EMAIL_TEMPLATE, "code": CODE, "expires_at": "1970-01-01T00:33:20+00:00",
                          "link": LINK, "card_event_id": "$posted9"}}, cc.EMAIL_TIMEOUT_S))
        self.assertEqual(cc.then_result(self.state, qid), "sent")

    def test_without_an_event_id_the_call_is_bound_to_the_cards_task_alone(self):
        self.assertEqual(cc.email_arguments(self.then(), ""), {
            "template": cc.EMAIL_TEMPLATE, "code": CODE, "expires_at": "1970-01-01T00:33:20+00:00", "link": LINK,
            "card_task_id": "t-1"})

    def test_an_answer_below_is_bound_to_the_answer_not_the_tapped_card(self):
        body, card = model_card()
        cc.queue(self.state, ROOM, body, card, now=1000.0)
        self.poster(event="$card1").sweep()
        self.queue(edit="$card1", below=True)
        self.assertEqual(self.poster(event="$answer1").sweep(), 1)
        [(payload, _)] = self.calls
        self.assertEqual(payload["arguments"]["card_event_id"], "$answer1")
        self.assertNotIn("then", json.dumps(self.seen))

    def test_a_card_that_arrives_as_an_edit_is_bound_to_the_edit_event_not_the_card_it_replaces(self):
        body, card = model_card()
        cc.queue(self.state, ROOM, body, card, now=1000.0)
        self.poster(event="$card1").sweep()
        self.queue(edit="$card1")
        p = self.poster()
        p.post = lambda payload: {"ok": True, "event_id": "$edit7" if payload["op"] == "edit" else "$new"}
        self.assertEqual(p.sweep(), 1)
        [(payload, _)] = self.calls
        self.assertEqual((payload["arguments"]["card_event_id"], "card_task_id" in payload["arguments"]),
                         ("$edit7", False))

    def test_then_is_cleared_before_the_call_and_a_repost_or_edit_never_calls_again(self):
        qid = self.queue()

        class Stopped(BaseException):
            pass

        def stop(work):
            work()
            raise Stopped()     # the bridge stops right after the call, before the card's record
        p = self.poster(event="$card1")
        p.background = stop
        with self.assertRaises(Stopped):
            p.sweep()
        entry = cc._read(self.state.joinpath(*cc.OUTBOX) / (qid + ".json"))
        self.assertNotIn("then", entry, "rewritten without it")
        self.assertEqual(self.seen, [[{k: v for k, v in entry.items()}]], "already gone while the call ran")
        self.assertEqual(self.poster(event="$card1").sweep(), 1, "the card is sent again under its key")
        body, card = model_card()
        cc.queue(self.state, ROOM, body, card, now=1000.0, edit="$card1")
        self.assertEqual(self.poster(event="$card1").sweep(), 1, "and edited")
        self.assertEqual(len(self.calls), 1, "one call for the card, whatever followed")

    def test_only_the_allowed_action_is_called(self):
        for then in ({"action": "room.message.send", "code": CODE}, {"code": CODE}, self.then(action="x")):
            with self.subTest(then=then):
                self.queue(then=then)
                self.assertEqual(self.poster().sweep(), 1, "the card is posted all the same")
        self.assertEqual(self.calls, [])
        self.assertEqual(len([ln for ln in self.logs if "follow-up action was ignored" in ln]), 3)
        self.assertEqual(list(self.state.joinpath(*cc.THEN_RESULTS).glob("*")) if self.state.joinpath(
            *cc.THEN_RESULTS).exists() else [], [])
        with self.assertRaises(ValueError):
            self.queue(then=["not", "a", "dict"])

    def test_without_an_action_client_nothing_is_called(self):
        self.queue()
        p = self.poster()
        p.act = None
        self.assertEqual(p.sweep(), 1)
        self.assertEqual(self.calls, [])

    def test_the_result_file_holds_only_the_word_and_no_log_has_the_code(self):
        answers = [({"result": {"status": "sent"}}, "sent"), ({"status": "owner_has_no_verified_email"}, "no_verified_email"),
                   ({"result": {"status": "rate_limited", "limit": "agent_hourly", "retry_after_s": 60}}, "rate_limited"),
                   ("rate_limited", "rate_limited"), ({"result": "disabled_by_owner"}, "disabled"),
                   ({"result": {"status": "card_not_found", "why": "too_old"}}, "error"),
                   ({"is_error": True, "code": "card_not_found", "why": "not_yours"}, "error"),
                   ({"result": {"status": "something " + CODE}}, "error"), ({"is_error": True, "message": CODE}, "error"),
                   (None, "error"), (TimeoutError(CODE), "error"), (LookupError("no endpoint " + CODE), "error")]
        for answer, word in answers:
            with self.subTest(answer=answer):
                self.calls = []
                qid = self.queue()
                p = self.poster()
                if answer is None:
                    p.act = lambda payload, timeout: self.calls.append(payload)
                else:
                    p.act = self.poster(answer=answer).act
                p.sweep()
                path = self.state.joinpath(*cc.THEN_RESULTS) / qid
                self.assertEqual(path.read_text(), word)
                self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
                self.assertEqual(cc.then_result(self.state, qid), word)
        self.assertFalse(any(CODE in ln for ln in self.logs), self.logs)
        self.assertIn("agent-card: %s -> sent" % cc.EMAIL_ACTION, self.logs)
        self.assertEqual(cc.then_result(self.state, "not-an-id"), "")
        self.assertEqual(cc.then_result(self.state, "0" * 32), "", "none yet")
        bad = self.state.joinpath(*cc.THEN_RESULTS) / ("1" * 32)
        bad.write_text("sent " + CODE)
        self.assertEqual(cc.then_result(self.state, "1" * 32), "", "only a known word is read")

    def test_a_result_that_cannot_be_kept_is_logged(self):
        self.queue()
        with mock.patch.object(cc, "_write_text", side_effect=OSError("disk full")):
            p = self.poster()
            p.act = lambda payload, timeout: {"result": "sent"}
            word = p.run_then("2" * 32, self.then(), "$card1")
        self.assertEqual(word, "sent")
        self.assertTrue(any("result not kept" in ln for ln in self.logs), self.logs)

    def test_the_default_background_runs_the_call_on_a_daemon_thread(self):
        started = []

        class Thread:
            def __init__(self, target=None, name=None, daemon=None):
                started.append((name, daemon))
                self.target = target

            def start(self):
                self.target()
        with mock.patch.object(cc.threading, "Thread", Thread):
            p = cc.Poster(self.state, lambda payload: {"ok": True, "event_id": "$c"}, log=self.logs.append,
                          clock=lambda: 1000.0, act=lambda payload, timeout: self.calls.append(payload) or "sent")
            self.queue()
            p.sweep()
        self.assertEqual((started, len(self.calls)), ([("sparrow-agent-card-then", True)], 1))


class BridgeWiring(unittest.TestCase):
    def test_the_bridge_posts_queued_cards_through_its_own_room_call_on_a_thread_of_its_own(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["AGENT_CONNECT_STATE_DIR"] = d
            os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
            os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
            m = importlib.reload(importlib.import_module("ag2_sparrow.remote_gateway_bridge"))
            body, card = model_card()
            cc.queue(m._STATE, ROOM, body, card)
            calls, threads = [], []

            class Thread:
                def __init__(self, target=None, name=None, daemon=None):
                    threads.append((target, name, daemon))

                def start(self):
                    pass

            class Timer:
                """The loop's own wait: two sweeps, then stop. The waits it was asked for are kept."""
                waits = []

                def __init__(self):
                    self.left = 2

                def wait(self, seconds):
                    Timer.waits.append(seconds)
                    self.left -= 1
                    return self.left < 0

            def req(method, path, payload, timeout=None):
                calls.append((method, path, payload["extra_content"], timeout))
                return {"ok": True, "event_id": "$e1"}

            slept = []
            with mock.patch.object(m.threading, "Thread", Thread), mock.patch.object(m.threading, "Event", Timer), \
                    mock.patch.object(m, "_req", req), mock.patch.object(m.time, "sleep", slept.append):
                m._start_agent_cards()
                (target, name, daemon), = threads
                self.assertEqual((name, daemon), ("sparrow-agent-cards", True))
                target()
            self.assertEqual(calls, [("POST", "/v1/room", {"space.ag2.card": card}, m._ROOM_POST_TIMEOUT_S)])
            self.assertEqual((slept, Timer.waits), ([], [m.AGENT_CARD_SWEEP_S] * 3),
                             "the sweep never calls time.sleep, which the poll loop's stall accounting counts")
            self.assertEqual(cc.absorb(m._STATE, Path(d) / "work"), 1)
            # A sweep that raises is logged and the loop goes on.
            logs = []
            with mock.patch.object(m.threading, "Thread", Thread), mock.patch.object(m.threading, "Event", Timer), \
                    mock.patch.object(m, "_log", logs.append), \
                    mock.patch.object(cc.Poster, "sweep", side_effect=RuntimeError("x")):
                m._start_agent_cards()
                threads[-1][0]()
            self.assertEqual(len([line for line in logs if "sweep error" in line]), 2)
            # A sweep that cannot even be set up is logged, and no thread is started.
            before, logs = len(threads), []
            with mock.patch.object(m.threading, "Thread", Thread), mock.patch.object(m, "_log", logs.append), \
                    mock.patch.object(cc, "Poster", side_effect=RuntimeError("boom")):
                m._start_agent_cards()
            self.assertEqual((len(threads), ["sweep not started" in line for line in logs]), (before, [True]))

    def test_a_posted_cards_follow_up_is_the_lanes_own_action_call(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["AGENT_CONNECT_STATE_DIR"] = d
            os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
            os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
            m = importlib.reload(importlib.import_module("ag2_sparrow.remote_gateway_bridge"))
            made, tools = [], []
            with mock.patch.object(cc, "Poster", side_effect=lambda *a, **k: made.append(k) or mock.Mock()), \
                    mock.patch.object(m.threading, "Thread"), \
                    mock.patch.object(m, "_mcp_tool", side_effect=lambda *a, **k: tools.append((a, k)) or {"result": "sent"}):
                m._start_agent_cards()
                self.assertEqual(made[0]["act"]({"action": cc.EMAIL_ACTION}, cc.EMAIL_TIMEOUT_S), {"result": "sent"})
            self.assertEqual(tools, [(("room.action.execute", {"action": cc.EMAIL_ACTION}), {"timeout": 10})])


if __name__ == "__main__":
    unittest.main()
