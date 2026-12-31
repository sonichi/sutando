#!/usr/bin/env python3
"""A pool worker's card about a prompt says first where to answer and what the worker waits for
(src/worker_prompt_advice.py), and never which answer to give. Still one card per worker."""
import importlib.util as u
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "worker-pool" / "scripts")]


def load(name, path):
    spec = u.spec_from_file_location(name, REPO / path)
    mod = u.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = load("ciw_worker_prompt", "src/core-input-watch.py")
import worker_prompt_advice as wpa
from hitl.manager import HitlManager, HitlStore

WID = f"{1:032x}"
SEAT = f"worker Ada ({WID})"
EDIT = "Do you want to make this edit to notes.md?\n❯ 1. Yes\n  2. No\nEsc to cancel"
PLAN = "Which report should I write?\n❯ 1. The short one\n  2. The long one\nEnter to select"
TRUST = "Do you trust the files in this folder?\n❯ 1. Yes, proceed\n  2. No, exit\nEnter to confirm"
HERE = "I recommend answering here: read what Ada asks, then tap your choice."
TERMINAL = "I recommend opening Ada's terminal and answering there."


class Advice(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = pathlib.Path(td.name)

    def manager(self):
        return HitlManager(HitlStore(self.ws / "state" / "hitl" / "requirements"))

    def card(self, kind, prompt, session=f"sutando-worker-{WID}", seat=SEAT):
        return M.escalate(self.manager(), "blocked-human", "d", kind, prompt, session, seat=seat,
                          runtime="claude", workspace=self.ws)

    def test_a_prompt_with_its_answers_on_the_card_is_answered_there(self):
        for kind, prompt in (("permission", EDIT), ("selection", PLAN), ("press-enter", "Press Enter to continue")):
            with self.subTest(kind=kind):
                got = self.card(kind, prompt)
                self.assertEqual(got.message.split("\n\n")[0], HERE)
                self.assertIn(prompt.split("\n")[0], got.message)

    def test_a_prompt_without_them_is_answered_in_the_terminal_and_says_for_what(self):
        got = self.card("unknown", TRUST)
        self.assertEqual(got.message.split("\n\n")[:2],
                         [TERMINAL, "It is waiting for: Do you trust the files in this folder?"])
        self.assertNotIn("the core's terminal", got.message)

    def test_no_card_recommends_an_answer(self):
        for text in (wpa.HERE, wpa.TERMINAL, wpa.WAITS_FOR):
            self.assertNotRegex(text.lower(), r"\b(yes|no|allow|deny|approve)\b")

    def test_a_question_that_cannot_be_read_is_left_out(self):
        for prompt in (None, "", "something odd\nkey to continue?"):
            self.assertEqual(wpa.lead(SEAT, prompt, here=False), TERMINAL)
        with patch("chat_redaction.redact_chat_body", side_effect=ValueError):
            self.assertEqual(wpa.lead(SEAT, EDIT, here=False), TERMINAL)

    def test_a_secret_in_the_question_is_not_quoted_and_a_long_one_is_cut(self):
        secret = "ghp_" + "a1B2" * 9
        said = wpa.waits_for(f"Send {secret} to the server?\n❯ 1. Yes\n  2. No\n")
        self.assertIn("to the server?", said)
        self.assertNotIn(secret, said)
        self.assertEqual(len(wpa.waits_for("word " * 200 + "?\n❯ 1. Yes\n  2. No\n")), wpa.WHAT_MAX)

    def test_the_core_a_limit_a_sign_out_and_a_refused_turn_keep_their_own_words(self):
        for kind, prompt, session, seat in (
                ("permission", EDIT, "sutando-core", None), ("unknown", TRUST, "sutando-core", None),
                ("login", "Select login method:\n❯ 1. Claude account\n  2. Console\n", f"sutando-worker-{WID}", SEAT),
                ("usage-limit", "You've hit your usage limit", f"sutando-worker-{WID}", SEAT),
                ("turn-rejected", "You've reached your Fable limit", f"sutando-worker-{WID}", SEAT)):
            with self.subTest(kind=kind, session=session):
                self.assertNotRegex(self.card(kind, prompt, session, seat).message, "I recommend (answering|opening)")
        self.assertTrue(self.card("unknown", TRUST, "sutando-core", None).message.startswith("I am blocked"))

    def test_each_worker_has_its_own_card(self):
        self.card("permission", EDIT)
        self.card("permission", EDIT, f"sutando-worker-{2:032x}", "worker Ben")
        self.assertEqual(len(self.manager().active()), 2)

    def test_the_sweeps_card_says_the_same(self):
        wc = load("pwc_worker_prompt", "skills/worker-pool/scripts/pool_wedge_cards.py")
        with patch.object(wc.sup, "_open_tmux", return_value=("/sock", f"sutando-worker-{WID}")), \
                patch.object(wc, "worker_runtime", return_value="claude"), patch.object(wc, "capture", return_value=EDIT + "\n"), \
                patch.object(wc, "seat_label", return_value=SEAT):
            out = wc.raise_card(self.ws, WID, wc.ps.CARD_HUMAN, manager=self.manager())
        got = self.manager().get(out["hitl_id"])
        self.assertEqual(got.message.split("\n\n")[:2],
                         [TERMINAL, "It is waiting for: Do you want to make this edit to notes.md?"])


if __name__ == "__main__":
    unittest.main()
