"""The Codex adapter's model choice in every state (`adapters/codex/codex_models`): what is shown, what the owner
is told and what the next turn runs on, against the stub app-server. Run:
    python3 packages/ag2-sparrow/tests/test_codex_model_states.py
"""
import itertools
import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# First: it isolates the environment, sets the import path and has the stub server traced under coverage.
from test_codex_connector import CardWorld, FakeRpc, cc, model_settings, result, run_connector  # noqa: E402


class ModelStatesTest(CardWorld, unittest.TestCase):
    """Every state of the pick against every way a turn can end: what is shown, what the owner is told and what the
    next turn runs on. The pick, the one before it, Codex's config and the list's default are four models."""

    OWN, DEFAULT, KEPT, NEW, ELSEWHERE = "gpt-6-sol", "gpt-5.6-sol", "gpt-5.5", "gpt-5.2", "gpt-5.6-terra"
    NAMES = {OWN: "Stub Large", DEFAULT: "Stub Model", KEPT: "Stub 7", NEW: "Stub 8", ELSEWHERE: "Stub 5"}
    TOOK = "Switched. I'm now using Stub 8."
    TURNS = 2

    def lost(kept, why=""):
        return "I could not switch to Stub 8%s. I'm still using %s. Send /model to try again." % (why, kept)

    def menu(name):
        return "%s isn't available on this account. Pick one it has." % name
    MOVED, LAST = " (Codex ran your message on Stub 5)", " (my last answer ran on Stub 5)"
    # (the pick, how the turn ends): the model in use, what else the page says, the notices, the next turn's model.
    CELLS = {
        ("none", "ran"): (OWN, {}, [], OWN),
        ("none", "moved"): (ELSEWHERE, {}, [], OWN),
        ("none", "failed"): (OWN, {}, [], OWN),
        ("none", "refused"): (OWN, {}, [menu("Stub Large")], DEFAULT),
        ("none", "account"): (OWN, {}, [], OWN),
        ("settled", "ran"): (KEPT, {}, [], KEPT),
        ("settled", "moved"): (ELSEWHERE, {"picked": KEPT}, [], KEPT),
        ("settled", "failed"): (KEPT, {}, [], KEPT),
        ("settled", "refused"): (KEPT, {}, [menu("Stub 7")], OWN),
        ("settled", "account"): (KEPT, {}, [], KEPT),
        ("first pending", "ran"): (NEW, {}, [TOOK], NEW),
        ("first pending", "moved"): (ELSEWHERE, {"refused": NEW}, [lost("Stub Large", MOVED)], OWN),
        ("first pending", "failed"): (OWN, {"refused": NEW}, [lost("Stub Large")], OWN),
        ("first pending", "refused"): (OWN, {}, [lost("Stub Large"), menu("Stub 8")], OWN),
        ("first pending", "account"): (NEW, {}, [TOOK], NEW),
        ("pending", "ran"): (NEW, {}, [TOOK], NEW),
        ("pending", "moved"): (ELSEWHERE, {"picked": KEPT, "refused": NEW}, [lost("Stub 7", MOVED)], KEPT),
        ("pending", "failed"): (KEPT, {"refused": NEW}, [lost("Stub 7")], KEPT),
        ("pending", "refused"): (KEPT, {}, [lost("Stub 7"), menu("Stub 8")], KEPT),
        ("pending", "account"): (NEW, {}, [TOOK], NEW),
        ("moved, then pending", "ran"): (NEW, {}, [TOOK], NEW),
        ("moved, then pending", "moved"): (ELSEWHERE, {"refused": NEW}, [lost("Stub Large", MOVED)], OWN),
        ("moved, then pending", "failed"): (ELSEWHERE, {"refused": NEW}, [lost("Stub Large", LAST)], OWN),
        ("moved, then pending", "refused"): (ELSEWHERE, {}, [lost("Stub Large", LAST), menu("Stub 8")], OWN),
        ("moved, then pending", "account"): (NEW, {}, [TOOK], NEW),
        ("unavailable", "ran"): (OWN, {"unavailable": KEPT}, [], OWN),
        ("unavailable", "moved"): (ELSEWHERE, {"unavailable": KEPT}, [], OWN),
        ("unavailable", "failed"): (OWN, {"unavailable": KEPT}, [], OWN),
        ("unavailable", "refused"): (OWN, {"unavailable": KEPT}, [menu("Stub Large")], DEFAULT),
        ("unavailable", "account"): (OWN, {"unavailable": KEPT}, [], OWN),
    }
    del lost, menu

    def setUp(self):
        super().setUp()
        self.base = Path(self.tmp.name)

    def at(self, name, start=None):
        """A copy of the world `start` (none: an empty one), so that no cell is set up twice."""
        root = self.base / name
        if start:
            shutil.copytree(self.base / start, root)
        else:
            (root / "work.bridge" / "state").mkdir(parents=True)
            (root / "home").mkdir()
        self.work, self.bridge, self.home = root / "work", root / "work.bridge" / "state", root / "home"
        env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def codex(self, name, text):
        (self.home / ("stub-" + name)).write_text(text)

    def page(self):
        shown = model_settings.status(self.work / "state", in_force=cc.codex_models.in_force)
        return shown.pop("current"), {k: v for k, v in shown.items() if v and k != "available"}

    def said(self):
        """The text of each card posted, without the menu's list of further models."""
        return [card["text"].split(" Also: ")[0] for _, card in self.posted()]

    def worlds(self):
        """One world for each state of the pick."""
        self.at("none")
        self.codex("config-model", self.OWN)
        self.serve("task-0", "hi")
        self.at("first pending", "none")
        self.serve("task-new", "/model " + self.NEW)
        self.at("moved, then pending", "none")
        self.serve("task-1", "[[move]] hi")
        self.serve("task-new", "/model " + self.NEW)
        self.at("settled", "none")
        self.serve("task-pick", "/model " + self.KEPT)
        self.serve("task-1", "hi")
        self.posted()
        self.at("pending", "settled")
        self.serve("task-new", "/model " + self.NEW)
        self.at("unavailable", "settled")
        self.codex("models", self.KEPT)
        self.serve("task-2", "hi")

    def test_what_is_shown_what_is_told_and_what_runs_next_agree_in_every_state(self):
        self.worlds()
        for (pick, event), (current, more, told, after) in self.CELLS.items():
            for restart in (True, False):
                with self.subTest(pick=pick, event=event, restart=restart):
                    self.at("%s %s %s" % (pick, event, restart), pick)
                    self.posted()
                    saved = self.work / "state" / "model.json"
                    if event == "refused":
                        self.codex("noaccess", {"none": self.OWN, "unavailable": self.OWN,
                                                "settled": self.KEPT}.get(pick, self.NEW))
                    elif event == "account":
                        saved.write_text(json.dumps(dict(json.loads(saved.read_text()), listed_for="another")))
                    self.dm("task-8", {"moved": "[[move]] ", "failed": "[[fail]] "}.get(event, "") + "hi")
                    if restart:
                        self.assertEqual(run_connector(self.work, once=1), 0)
                        self.assertEqual(self.page(), (current, more))
                    self.dm("task-9", "[[ran]] hi", channel="!room:s.space", kind="room")
                    self.assertEqual(run_connector(self.work, once=1 if restart else 2), 0)
                    self.assertIn("ran=" + after, result(self.work, "task-9"))
                    self.assertEqual(self.page(), (after, {k: v for k, v in more.items() if k != "picked"}))
                    self.assertEqual(self.said(), told)

    def test_the_card_says_what_ran_and_what_is_asked_for_next(self):
        self.worlds()
        for start, says in (("settled", "My last answer ran on Stub 5. Your pick is Stub 7."),
                            ("first pending", "My last answer ran on Stub 5. The next one asks for Stub Large."),
                            ("none", "Now using Stub 5.")):
            with self.subTest(start):
                self.at("card " + start, start)
                for n in range(2):
                    self.serve("task-8%d" % n, "[[move]] hi")
                    self.posted()
                    self.serve("task-9%d" % n, "/model")
                    self.assertEqual(self.said()[-1], says, "the same after each moved turn")
                    if start == "first pending":
                        break

    def test_picking_again_goes_by_the_pick_in_force_not_by_the_model_a_turn_was_moved_to(self):
        self.worlds()
        for by in ("card", "page"):
            for start, again in (("settled", self.KEPT), ("first pending", self.OWN), ("none", None)):
                with self.subTest(by=by, start=start):
                    self.at("again %s %s" % (by, start), start)
                    self.serve("task-8", "[[move]] hi")
                    self.posted()
                    for mid, pending in ((again, None), (self.ELSEWHERE, self.ELSEWHERE))[0 if again else 1:]:
                        if by == "card":
                            self.serve("task-" + mid, "/model " + mid)
                            said = self.posted()[-1][1]["text"]
                            self.assertEqual(said, "Switching to Stub 5 on your next message. I'll confirm here once it has "
                                             "switched." if pending else "%s is already set. My last answer ran on Stub 5. "
                                             "Nothing changed." % self.NAMES[mid])
                        else:
                            _, problem = model_settings.pick(self.work / "state", mid, in_force=cc.codex_models.in_force)
                            self.assertEqual(problem, "")
                        self.assertEqual(self.page()[1].get("pending"), pending)

    def test_a_pick_moved_once_then_unlisted_and_listed_again_with_no_turn_between_is_not_announced(self):
        self.worlds()
        self.at("back", "settled")
        self.serve("task-8", "[[move]] hi")
        self.codex("models", self.KEPT)
        self.serve("task-9", "/model")
        self.codex("models", "")
        self.posted()
        self.assertIn("ran=" + self.KEPT, self.serve("task-10", "[[ran]] hi"))
        self.assertEqual(self.posted(), [])

    def test_a_model_kept_after_a_failed_pick_is_not_said_to_be_next_once_it_is_unlisted(self):
        state = {"current": self.ELSEWHERE, "moved": True, "stay": self.OWN, "available": [{"id": self.OWN}]}
        self.assertEqual(cc.codex_models.in_force(state), self.OWN)
        self.assertEqual(cc.codex_models.in_force(dict(state, available=[{"id": self.NEW}])), "")

    def test_a_guess_an_earlier_version_saved_is_cleared_at_start_though_no_list_can_be_read(self):
        self.at("guess")
        self.codex("models", "refuse")
        (self.work / "state").mkdir(parents=True)
        (self.work / "state" / "model.json").write_text(json.dumps({"current": self.KEPT}))
        self.serve("task-1", "/model")
        self.assertEqual(self.page(), (None, {}))

    def test_a_refused_model_is_not_named_again_when_the_later_pick_cannot_be_used(self):
        self.worlds()
        self.at("refused", "settled")
        self.codex("config-model", self.NEW)
        self.codex("noaccess", self.NEW)
        self.serve("task-new", "/model " + self.NEW)
        self.dm("task-8", "hi")
        self.assertEqual(run_connector(self.work, once=1), 0)
        self.codex("models", self.KEPT)
        self.assertIn("ran=" + self.DEFAULT, self.serve("task-9", "[[ran]] hi", channel="!room:s.space", kind="room"))

    def test_a_first_pick_codex_moves_leaves_the_models_a_turn_with_no_pick_is_given(self):
        for config, after in ((self.OWN, self.OWN), ("", self.DEFAULT)):
            with self.subTest(config=config):
                self.at("first " + config)
                self.codex("config-model", config)
                self.serve("task-new", "/model " + self.NEW)
                self.posted()
                self.serve("task-1", "[[move]] hi")
                self.assertEqual(self.said(), ["I could not switch to Stub 8%s. My next messages use %s. Send /model to "
                                               "try again." % (self.MOVED, self.NAMES[after])])
                self.assertIn("ran=" + after, self.serve("task-2", "[[ran]] hi"))

    def test_in_every_sequence_the_next_turn_asks_for_the_model_last_named_and_never_for_one_codex_chose_or_the_account_refused(self):
        """Every run of `TURNS` turns, each with or without a new pick before it, with and without a model in Codex's
        config, after no turn, one that ran and one Codex moved. The state is kept in memory."""
        self.at("sequences")
        listed = [{"id": m, "displayName": n, "isDefault": m == self.DEFAULT} for m, n in self.NAMES.items()]
        steps = list(itertools.product((None, self.KEPT, self.NEW, self.OWN), ("ran", "moved", "failed", "refused")))
        checked = 0
        for config, seen in itertools.product((self.OWN, ""), ("", "ran", "moved")):
            for run in itertools.product(steps, repeat=self.TURNS):
                c = self.in_memory(listed, config)
                if seen:
                    self.turn(c, seen)
                for n, (pick, ends) in enumerate(run):
                    picked = pick and pick != c.models.in_force(c.models.state())
                    if picked:
                        c.models.save(wanted=pick, asked_in=self.DM, told="", checked="")
                        c.named = ""
                    asked = self.turn(c, ends)
                    trace = (config, seen, run[:n + 1])
                    self.assertNotEqual(asked, self.ELSEWHERE, trace)
                    if ends != "ran" and picked:
                        self.assertNotEqual(c.models.state().get("confirmed"), pick, trace)
                    if not c.models.wanted():
                        self.assertNotIn(c.turn_model(None), (c.models.state().get("turned_down") or "-",), trace)
                    after = c.turn_model(None) or c.thread_on()
                    self.assertNotEqual(after, self.ELSEWHERE, trace)
                    if c.named and not c.models.wanted():
                        self.assertEqual(after, c.named, trace)
                    checked += 1
        self.assertEqual(checked, 6 * 16 ** self.TURNS * self.TURNS)

    def in_memory(self, listed, config):
        args = cc.build_parser().parse_args(["--work", str(self.work)])
        args.state, args.bridge_state = str(self.work / "state"), str(self.bridge)
        c, state = cc.Connector(FakeRpc, args, note="n"), {}
        c.signin_account, c.thread_id, c.named = "a", "th", ""
        c.thread_models = {"th": config or self.DEFAULT}
        c.rpc = mock.Mock(request=lambda method, *a, **k: {"config": {"model": config}} if method == "config/read"
                          else {"data": listed})
        c.models.state, c.models.save = lambda: dict(state), state.update

        def shown(room, card, *a):
            said = re.search(r"(?:still using|next messages use|now using) (.+?)[.] ?(?:Send|$)", card[1]["text"])
            c.named = next((m for m, name in self.NAMES.items() if said and name == said[1]), c.named)
            return True
        c.models.post = shown
        c.list_models()
        return c

    def turn(self, c, ends):
        """One turn of the owner's that ends as `ends`; the model it asked for."""
        model = c.turn_ran_on = c.turn_model(None)
        if model:
            c.named_models["th"] = model
        asked, c.turn_worked = c.thread_on(), False
        c.rerouted = self.ELSEWHERE if ends == "moved" else ""
        if not c.rerouted:
            c.thread_models["th"] = asked
        status = "completed" if ends in ("ran", "moved") else "failed"
        c.tell_model(status, None, self.DM, True, True)
        if ends == "refused":
            c.models.save(**c.models.turn_down(asked))
            if c.named == asked:
                c.named = ""
        return asked

    def test_a_model_is_expected_only_until_one_was_seen_and_never_the_one_that_failed(self):
        self.at("expected")
        self.codex("config-model", "gpt-6-astra")
        self.serve("task-pick", "/model gpt-6-astra")
        self.assertEqual(self.page()[1].get("expected"), "gpt-6-astra")
        self.serve("task-1", "hi")
        self.serve("task-2", "/model")
        self.assertIsNone(self.page()[0])
        self.assertNotIn("gpt-6-astra", (self.page()[1].get("expected"), self.posted()[-1][1]["text"]))
        self.codex("config-model", self.OWN)
        self.serve("task-3", "hi")
        for n in range(2):      # after the turn, then after another list
            self.assertNotIn("expected", self.page()[1])
            self.serve("task-4%d" % n, "/model")


if __name__ == "__main__":
    unittest.main()
