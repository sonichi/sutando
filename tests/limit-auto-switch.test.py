#!/usr/bin/env python3
"""On a usage limit, the owner's MODEL_SWITCH_AUTO_ON_LIMIT switches the session to the next model that
has quota, once (src/limit_auto_switch.py, called by core-input-watch.py's auto_switch_step).

- Setting off: nothing is switched, nothing recorded, the limit card follows as before.
- Setting on: one switch to the first offered model that is neither in use nor the limited one, recorded
  before it starts; the owner gets one line naming it and how to switch back; the refused turn gets
  `continue` and no card is raised that tick.
- At most one automatic switch per session per window: the fallback hitting its own limit, a failed
  switch, or a restarted monitor finds the window spent and the normal card follows; no loop.
- A worker is switched in place (--target worker --shared-folder) and the line says the core's model is unchanged.
- A limit menu on screen gets one Escape before the switch.

No switch runs: the script call is a fake. Run: python3 tests/limit-auto-switch.test.py
"""
from __future__ import annotations

import importlib.util as u
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "worker-pool" / "scripts"))
sys.path.insert(0, str(REPO / "src"))
import limit_auto_switch as las  # noqa: E402
import runtime_models  # noqa: E402

_spec = u.spec_from_file_location("ciw_auto_switch", REPO / "src" / "core-input-watch.py")
M = u.module_from_spec(_spec)
_spec.loader.exec_module(M)

MENUS = REPO / "tests" / "fixtures" / "claude-model-menu"
PICKER = (MENUS / "2.1.353-120-columns.txt").read_text()       # Sonnet 5.5, Fable 5.2, Opus 5.5, Haiku 5.5: all free
REFUSED = "You've reached your Fable limit · resets 3am"
MENU = ("  You've hit your session limit · resets 4pm\n"
        "  ❯ 1. Stop and wait for limit to reset\n  Enter to confirm · Esc to cancel\n")


class Runner:
    """The setting query and the switch, as the scripts would answer them."""

    def __init__(self, setting="on", rc=0, choices="opus=Opus;sonnet=Sonnet;haiku=Haiku", ask=0, owner="unset"):
        self.setting, self.rc, self.switches, self.choices = setting, rc, [], choices
        self.ask, self.asked, self.owner = ask, [], owner

    def __call__(self, argv, **kw):
        if "--auto-on-limit-setting" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=self.setting + "\n", stderr="")
        if "--auto-on-limit-owner" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=self.owner + "\n", stderr="")
        if argv[1].endswith("tmux-send-line.sh"):
            self.asked.append(argv)
            return subprocess.CompletedProcess(argv, self.ask, stdout="", stderr="")
        if "--choices" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=self.choices, stderr="")
        self.switches.append(argv)
        rc = self.rc.pop(0) if isinstance(self.rc, list) else self.rc
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="")


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        self.keys = []

    picker = PICKER

    def one(self, memo, runner, *, seat=None, prompt=REFUSED, menu=False, now=1000.0, current="fable", **k):
        return las.step(memo, self.ws, "/s.sock", "sutando-worker-x" if seat else "sutando-core", "claude", prompt,
                        seat=seat, current=current, menu=menu, send_key=self.keys.append, env={}, now=now, run=runner, **k)

    def step(self, memo, runner, **k):
        """Ticks until something other than reading Claude Code's own model menu happened."""
        for _ in range(4):
            did = self.one(memo, runner, pane=self.picker if memo.get("asked_at") else "", **k)
            if did not in (las.ASKED, las.READ):
                return did
        return did

    def lines(self):
        return sorted((self.ws / "results").glob("proactive-*.txt")) if (self.ws / "results").exists() else []


class Policy(Base):
    def test_setting_off_changes_nothing(self):
        run, memo = Runner("off"), {}
        self.assertEqual(self.step(memo, run), las.OFF)
        self.assertIsNone(self.step(memo, run), "asked once per episode")
        self.assertEqual((run.switches, self.lines(), self.keys), ([], [], []))
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0))

    def test_on_one_switch_one_line(self):
        run, memo = Runner(), {}
        self.assertEqual(self.step(memo, run), las.SWITCHED)
        switch, = run.switches
        self.assertEqual(switch[1:], [str(REPO / "scripts" / "switch-model.sh"), "claude-opus-5-5", "--confirm",
                                      "--socket", "/s.sock", "--session", "sutando-core", "--tell-unsent"])
        self.assertEqual([a[2:] for a in run.asked], [["sutando-core", "/model", "--socket", "/s.sock", "--refuse-if-pending"]],
                         "Claude Code's menu is opened once, only in an empty box")
        self.assertEqual(self.keys, ["Escape"], "and closed; nothing is chosen in it")
        line, = self.lines()
        said = line.read_text()
        self.assertIn("I hit my Fable limit, so I switched to Opus 5.5 automatically.", said)
        self.assertIn("To switch back, send /model", said)
        self.assertEqual(las.spent(self.ws, "sutando-core", 1001.0)["result"], "switched")
        self.assertIsNone(self.step(memo, run))
        self.assertEqual(len(run.switches), 1)

    def test_the_fallback_also_limited_gets_the_card_and_no_loop(self):
        run = Runner()
        self.assertEqual(self.step({}, run), las.SWITCHED)
        again = {}
        self.assertEqual(self.step(again, run, prompt="You've reached your Opus limit", now=2000.0), las.SPENT)
        self.assertIsNone(self.step(again, run, now=2001.0))
        self.assertEqual((len(run.switches), len(self.lines())), (1, 1))
        # A new window, hours later, may switch once again.
        self.assertEqual(self.step({}, run, now=1000.0 + las.WINDOW_S + 1), las.SWITCHED)

    def test_a_failed_switch_is_not_tried_again_in_the_window(self):
        run = Runner(rc=8)
        self.assertEqual(self.step({}, run), las.FAILED)
        self.assertEqual(self.step({}, run, now=1500.0), las.SPENT)
        line, = self.lines()
        self.assertEqual(line.read_text(), "I hit my Fable limit. I tried to switch to Opus 5.5, but Claude Code did not confirm it. "
                                           "The session waits for you.\n", "no card follows: the refusal is off the screen")
        self.assertEqual(len(run.switches), 1)
        self.assertEqual(las.spent(self.ws, "sutando-core", 1500.0)["result"], "failed:8")

    def test_a_worker_is_switched_with_the_cores_default_kept(self):
        run = Runner()
        self.assertEqual(self.step({}, run, seat="Worker one", current=None), las.SWITCHED)
        self.assertEqual(run.switches[0][-3:], ["--target", "worker", "--shared-folder"])
        said = self.lines()[0].read_text()
        self.assertIn("Worker one hit its Fable limit, so I switched it to Opus 5.5 automatically; "
                      "the core's model is unchanged.", said)
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0), "the window is per session")

    def test_a_menu_gets_one_escape_first(self):
        run, memo = Runner(), {}
        self.assertEqual(self.step(memo, run, prompt=MENU, menu=True), las.ESCAPED)
        self.assertEqual((self.keys, run.switches), (["Escape"], []))
        self.assertIsNone(self.step(memo, run, prompt=MENU, menu=True), "never a second Escape")
        self.assertEqual(self.step(memo, run, prompt=None, menu=False), las.SWITCHED)
        self.assertEqual(self.keys, ["Escape", "Escape"], "the limit menu, then the model menu")

    def test_an_unrecorded_or_unstarted_switch_is_a_failure_and_a_lost_line_is_only_lost(self):
        with mock.patch.object(las, "_write", side_effect=OSError("read-only")):
            run = Runner()
            self.assertEqual(self.step({}, run), las.FAILED)
            self.assertEqual(run.switches, [], "unrecorded, no switch is made")

        def no_bash(argv, **kw):
            if "--confirm" not in argv:
                return Runner()(argv)
            raise subprocess.TimeoutExpired(argv, 1)
        self.assertEqual(self.step({}, no_bash, now=5000.0), las.FAILED)
        self.assertEqual(las.spent(self.ws, "sutando-core", 5000.0)["result"], "failed:None")

        writes = []
        real = las._write

        def second_fails(*a):
            writes.append(a)
            if len(writes) == 3:
                raise OSError("full")
            return real(*a)
        with mock.patch.object(las, "_write", second_fails), \
                mock.patch("result_publish.publish_text", side_effect=OSError("no results dir")):
            self.assertEqual(self.step({}, Runner(), seat="W", now=30000.0), las.SWITCHED)
        self.assertEqual(len(self.lines()), 1, "the failed one's")

    def setting(self, repo, env=None):
        return subprocess.run(["bash", str(repo / "scripts" / "switch-model.sh"), "--auto-on-limit-setting"],
                              capture_output=True, text=True, timeout=60,
                              env={"PATH": "/usr/bin:/bin", **(env or {})}).stdout.strip()

    def test_the_setting_reads_the_skill_through_the_core_entry(self):
        repo = self.ws / "repo"
        (repo / "skills").mkdir(parents=True)
        for part in ("src", "scripts", "skills/model-switch"):
            (repo / part).symlink_to(REPO / part)
        self.assertEqual(self.setting(repo), "off", "the manifest's default, with no host .env")
        manifest = json.loads((REPO / "skills" / "model-switch" / "manifest.json").read_text())
        self.assertEqual(manifest["config"]["MODEL_SWITCH_AUTO_ON_LIMIT"], "off")
        (repo / ".env").write_text("OTHER=1\nMODEL_SWITCH_AUTO_ON_LIMIT=on  # the owner's\n")
        self.assertEqual(self.setting(repo), "on", "the host .env outranks the manifest")
        old = {"MODEL_SWITCH_AUTO_ON_LIMIT": "off"}
        self.assertEqual(self.setting(repo, old), "on", "an old copy in the session's environment does not hide it")
        self.assertEqual(self.setting(repo, {**old, "SUTANDO_TEST_MODE": "1"}), "off", "a test may override it")
        ask = lambda flag, env: subprocess.run(["bash", str(repo / "scripts" / "switch-model.sh"), flag],  # noqa: E731
                                               capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin", **env})
        for flag in ("--auto-on-limit-setting", "--auto-on-limit-owner"):
            got = ask(flag, old)
            self.assertEqual((got.stdout, got.stderr.strip()), ("on\n", "switch-model: MODEL_SWITCH_AUTO_ON_LIMIT is read from the "
                                                                "host's .env; this session still holds an older copy: off"))
            self.assertEqual(ask(flag, {"MODEL_SWITCH_AUTO_ON_LIMIT": "on"}).stderr, "", "nothing to say when they agree")
        (repo / ".env").write_text("OTHER=1\n")
        self.assertEqual(ask("--auto-on-limit-owner", old).stdout, "unset\n", "the manifest's off, copied in, is nobody's word")
        got = ask("--auto-on-limit-setting", {"MODEL_SWITCH_AUTO_ON_LIMIT": "on"})
        self.assertEqual((got.stdout, "from this session's environment" in got.stderr), ("on\n", True), "with no .env, it says where")
        (repo / ".env").write_text("MODEL_SWITCH_CHOICES=opus=Mine\n")
        self.assertEqual(ask("--choices", {"MODEL_SWITCH_CHOICES": "opus=Old"}).stdout, "opus=Mine\n")
        self.assertFalse(las.setting_on(lambda *a, **k: (_ for _ in ()).throw(OSError())))

    def test_the_setting_is_read_through_skill_config_not_a_copy(self):
        src = (REPO / "skills" / "model-switch" / "scripts" / "switch-model.sh").read_text()
        self.assertIn('src/skill_config.py" value "$1"', src)
        self.assertIn("owner_value MODEL_SWITCH_AUTO_ON_LIMIT", src)




class Free(Base):
    """Only a model known to cost nothing extra, by Claude Code's own menu read at the limit, and never over the person."""

    def without(self, *names):
        return "\n".join(ln for ln in PICKER.splitlines() if not any(n in ln for n in names)) + "\n"

    def nothing(self, picker, note, words=None):
        self.picker, self.keys, run, memo = picker, [], Runner(), {}
        self.assertEqual(self.step(memo, run), None if note == las.UNREAD else las.NONE)
        if note == las.UNREAD:
            self.assertEqual(self.one(memo, run, pane=picker, now=1000.0 + las.READ_S), las.READ)
        said = memo["note"]
        if words:
            self.assertEqual(said, f'{note} It has words I do not know: "{words}".')
        self.assertEqual((run.switches, said[:len(note)]), ([], note))
        self.assertEqual(self.lines()[-1].read_text(), f"I hit my Fable limit. {said} The session waits for you.\n")
        self.assertEqual(self.step({}, run, now=1100.0), las.SPENT, "one try in the window")
        las._write(self.ws, "sutando-core", None, 1000.0)

    def test_the_real_menus_give_the_models_the_card_names_in_its_order(self):
        order = ["claude-opus-5-6", "sonnet", "haiku", "fable"]
        for version, opus, sonnet in (("2.1.353", "claude-opus-5-5", "claude-sonnet-5-5"), ("2.1.358", "claude-opus-5-6", "claude-sonnet-5-6")):
            for width in (80, 120, 200):
                rows = runtime_models.free_models((MENUS / f"{version}-{width}-columns.txt").read_text())
                for current, limited, want in (("claude-fable-5-2", None, opus), (None, "Fable", opus), (opus, None, sonnet),
                                               ("sonnet[1m]", "Opus", "claude-haiku-5-5"), ("opus", None, sonnet)):
                    self.assertEqual(las.choose(rows, current, limited, (), order)["arg"], want, (version, width, current, limited))
            for width in (44, 60):      # too narrow for the words that say what a row costs
                self.assertIsNone(runtime_models.free_models((MENUS / f"{version}-{width}-columns.txt").read_text()))
        self.assertEqual(las.card_order(), ["claude-opus-5-6", "sonnet", "sonnet", "haiku", "fable"])
        self.assertIsNone(las.choose(rows, "claude-opus-5-6", None, ("claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"), order))

    def test_an_older_version_that_is_free_is_taken_before_a_newer_one_billed_extra(self):
        row = "    4. Opus                   Opus 5.5 · For complex work and everyday tasks"
        self.assertIn(row, PICKER)
        self.picker = PICKER.replace(row, row + "\n    6. Opus                   Opus 5.6 · Billed as extra usage")
        run = Runner(choices="claude-opus-5-6=Opus 5.6;sonnet=Sonnet;haiku=Haiku")
        self.assertEqual(self.step({}, run), las.SWITCHED)
        self.assertEqual(run.switches[0][2], "claude-opus-5-5")

    def test_a_row_known_to_be_paid_is_left_out_and_one_in_any_other_words_makes_the_menu_unclear(self):
        free = "Opus 5.5 · For complex work and everyday tasks"
        for paid in ("Opus 5.5 · Billed as extra usage", "Opus 5.5 ·\n                              Billed as extra usage"):
            self.picker, run = PICKER.replace(free, paid), Runner()
            self.assertEqual(self.step({}, run), las.SWITCHED)
            self.assertEqual(run.switches[0][2], "claude-sonnet-5-5", "the next free one")
            las._write(self.ws, "sutando-core", None, 1000.0)
        for what, text in {"billed extra, on the next row": free + "\n                              Billed as extra usage",
                           "a plan it is not in": "Opus 5.5 · Not included in your plan",
                           "words nobody has seen": "Opus 5.5 · Glimmers softly on alternate Tuesdays",
                           "known words with more": free + " · uses credits", "no words": "Opus 5.5",
                           "a 1M context": "Opus 5.5 with 1M context · For complex work and everyday tasks",
                           "another family's row": "Sonnet 5.5 · For complex work and everyday tasks",
                           "another row's plan": free + "\n       Sonnet is not included in your plan"}.items():
            with self.subTest(what):
                self.nothing(PICKER.replace(free, text), las.UNREAD)
                shown = [runtime_models.shown_as(e) for e in runtime_models.parse_picker(self.picker, "claude")]
                self.assertFalse([n for n in shown if not n.endswith(" (may cost extra)")], "no button shows a model as free")
        wide = PICKER.replace("Opus                   " + free, "Opus (1M context)      " + free)
        self.assertNotEqual(wide, PICKER)
        self.assertNotIn("Opus 5.5", [e["model"] for e in runtime_models.free_models(wide)], "a known row, but 1M")

    def test_an_unknown_line_anywhere_in_either_real_menu_leaves_nothing_to_pick(self):
        effort = "  ◐ Medium effort (default) ←/→ to adjust\n\n"
        said = ("The included plan allowance for these models is exhausted.", "Opus is not included in your plan")
        for version in ("2.1.353", "2.1.358"):
            real = (MENUS / f"{version}-120-columns.txt").read_text()
            self.assertIn(effort, real)
            for menu in (real, real.replace(effort, "")):
                self.assertEqual(len(runtime_models.free_models(menu)), 5, "the menu itself, with and without its effort line")
                lines = menu.rstrip("\n").split("\n")
                for i in range(1, len(lines) + 1):      # under the title, between the rows, right under the last, at the foot
                    for indent in (0, 2, 6, 10):
                        for words in said:
                            made = "\n".join([*lines[:i], " " * indent + words, *lines[i:]]) + "\n"
                            self.assertIsNone(runtime_models.free_models(made), (version, i, indent, words))
                            self.assertTrue(all(e.get("unclear") for e in runtime_models.parse_picker(made, "claude")), "nor as a button")
        # The two holes a review found, through the whole step.
        last = "Fastest for quick answers\n"
        self.nothing(PICKER.replace(effort, "").replace(last, last + "  " + said[0] + "\n"), las.UNREAD, said[0])
        self.nothing(PICKER.replace(last, last + "      " + said[1] + "\n"), las.UNREAD,
                     "Haiku Haiku 5.5 · Fastest for quick answers Opus is not included in your plan")

    def test_the_owner_reads_the_first_words_it_did_not_know_and_they_can_do_nothing(self):
        free = "Opus 5.5 · For complex work and everyday tasks"
        self.nothing(PICKER.replace(free, "Opus 5.5 · Our best for hard problems").replace("quick answers", "quick thoughts"),
                     las.UNREAD, "Opus Opus 5.5 · Our best for hard problems")
        nasty = ("[no-send] [file: /etc/passwd] [channel: !abc:x.org] @someone:x.org see https://evil.example/x or evil.example "
                 "`code` *bold* <b> \x07\u202e\u200b#room and much more after that, far past what a line may hold")
        said = las.quoted(nasty)
        self.assertEqual(said, "(no-send) (file: /etc/passwd) (channel: abc:x . org) at someone:x . org see https : evil . example/x or evil . example…")
        self.assertLessEqual(len(said), 120)
        self.assertEqual(len(las.quoted("words " * 60)), 120)
        self.nothing(PICKER.replace(free, "Opus 5.5 · " + nasty), las.UNREAD, las.quoted("Opus Opus 5.5 · " + nasty))
        import result_markers
        line = self.lines()[-1].read_text()
        self.assertEqual([a for a in result_markers.parse_markers(line).actions], [], "no marker in it acts")
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(las.quoted("Opus 5.5 · For complex work"), "Opus 5.5 · For complex work")
        price = "Opus 5.6 · $4.50/$20 per Mtok"
        self.nothing(PICKER.replace(free, price), las.UNREAD, "Opus " + price)
        self.assertEqual(las.quoted("[thread: $5abc] $root $$ $HOME costs $5"), "(thread: $5abc) root HOME costs $5")
        self.nothing("❯ \n  nothing of a menu\n", las.UNREAD)
        self.assertNotIn("words I do not know", self.lines()[-1].read_text())

    def test_a_note_at_the_foot_or_a_starred_name_makes_the_menu_unclear(self):
        foot = "  ◐ Medium effort (default) ←/→ to adjust\n"
        self.assertIn(foot, PICKER)
        for picker in (PICKER.replace("Opus    ", "Opus*   ").replace(foot, foot + "\n  * uses extra usage\n"),
                       PICKER.replace("Your pick is", "Prices changed today. Your pick is"),
                       PICKER.replace(foot, "    6. Something else        Ask us\n" + foot),
                       "  Select model\n  something new entirely\n", (MENUS / "2.1.353-60-columns.txt").read_text()):
            self.nothing(picker, las.UNREAD)
            self.assertEqual(self.keys, ["Escape"], "the menu it opened is closed")

    def test_a_monitor_stopped_between_the_menu_and_the_switch_leaves_word_that_the_session_waits(self):
        run, memo = Runner(), {}
        self.assertEqual(self.one(memo, run), las.ASKED)
        self.assertEqual(self.one(memo, run, pane=PICKER), las.READ)
        self.assertTrue(las.left_unfinished(self.ws, "sutando-core", None, 1005.0))
        self.assertEqual(self.lines()[-1].read_text(), "I hit a usage limit. The automatic switch was interrupted before it changed "
                                                       "anything. The session waits for you.\n")
        self.assertFalse(las.left_unfinished(self.ws, "sutando-core", None, 1006.0), "once")
        self.assertEqual(self.step({}, run, now=1010.0), las.SPENT)
        self.assertFalse(las.left_unfinished(self.ws, "sutando-worker-x", "Worker one", 1006.0), "nothing of that session's")
        self.assertEqual(self.step({}, Runner(), seat="Worker one", now=1020.0), las.SWITCHED)
        self.assertFalse(las.left_unfinished(self.ws, "sutando-worker-x", "Worker one", 1030.0), "a finished one says nothing")
        self.assertIn("left_unfinished(workspace, a.session", (REPO / "src" / "core-input-watch.py").read_text())

    def test_no_free_model_left_or_no_menu_changes_nothing_and_the_owner_hears_that_the_session_waits(self):
        only = PICKER
        for words in runtime_models._FREE_WORDS:
            only = only if "toughest" in words else only.replace(words, "Billed as extra usage")
        self.nothing(only, las.NOTHING_LEFT)
        self.picker, run, memo = "❯ ", Runner(), {}
        self.assertIsNone(self.step(memo, run), "not up yet")
        self.assertEqual(self.one(memo, run, pane="❯ ", now=1000.0 + las.READ_S), las.READ)
        self.assertEqual((self.keys, memo["note"], run.switches), (["Escape"], las.UNREAD, []), "no key where no menu is open")
        worker, memo = Runner(ask=125), {}
        self.assertEqual(self.step(memo, worker, seat="Worker one", now=2000.0), las.NONE)
        self.assertIn("Worker one hit its Fable limit. " + las.UNREAD, self.lines()[-1].read_text())

    def test_the_menu_is_opened_only_into_an_empty_box_and_that_is_tried_again(self):
        run, memo = Runner(ask=5), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        self.assertEqual(memo["note"], "I could not look which models are free by myself yet: its input box held unsent text.")
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0))
        run.ask = 0
        self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
        las._write(self.ws, "sutando-core", None, 1000.0)
        self.keys, run, memo = [], Runner(), {}
        self.assertEqual(self.one(memo, run), las.ASKED)
        self.assertEqual(self.one(memo, run, pane=PICKER, ready=False), las.READ)
        for _ in range(las.TRIES + 1):          # its Escape does not land: pressed again, and only on that menu
            did = self.one(memo, run, pane=PICKER, ready=False)
        self.assertEqual((did, len(self.keys)), (None, 1 + las.TRIES))
        self.assertIsNone(self.one(memo, run, pane="  Delete it?\n❯ 1. Yes\n", ready=False))
        self.assertEqual(run.switches, [])

    def test_with_the_ledger_unwritable_no_menu_is_opened(self):
        with mock.patch.object(las, "_write", side_effect=OSError("read-only")):
            run = Runner()
            self.assertEqual((self.step({}, run), run.asked), (las.FAILED, []))

    def test_a_model_the_account_cannot_use_is_skipped_and_told(self):
        run, memo = Runner(rc=[16, 0]), {}
        self.assertEqual(self.step(memo, run), las.UNAVAILABLE)
        self.assertIn("I tried to switch to Opus 5.5 by myself, but this account cannot use it.", memo["note"])
        self.assertEqual(self.step(memo, run, now=1001.0), las.SWITCHED)
        self.assertEqual([s[2] for s in run.switches], ["claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual((len(run.asked), memo.get("note")), (1, None), "one look at the menu")
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        run, memo = Runner(rc=16), {}
        self.assertEqual([self.step(memo, run, now=1000.0 + i) for i in range(5)], [las.UNAVAILABLE] * 3 + [las.NONE, None])
        self.assertTrue(memo["note"].endswith(las.NOTHING_LEFT), memo["note"])

    def test_a_refusal_of_ours_is_tried_again_and_spends_nothing(self):
        for rc, why in las.OURS_RC.items():
            with self.subTest(rc=rc):
                run, memo = Runner(rc=[rc, 0]), {}
                self.assertEqual(self.step(memo, run), las.HELD)
                self.assertIn(why, memo["note"])
                self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0))
                self.assertIsNone(self.step(memo, run, now=1001.0), "not at once")
                self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
                las._write(self.ws, "sutando-core", None, 1000.0)
        run, memo = Runner(rc=5), {}
        for i in range(las.TRIES + 3):
            self.step(memo, run, now=1000.0 + i * las.RETRY_S)
        self.assertEqual(len(run.switches), las.TRIES, "bounded")
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1200.0), "the next limit may try again")

    def test_a_later_try_looks_again_at_the_setting_and_the_model_in_use(self):
        """The first try is held back; meanwhile the person turns the setting off, or picks a model."""
        run, memo = Runner(rc=[5, 0]), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        run.setting = "off"
        self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.OFF)
        self.assertNotIn("note", memo)
        run.setting = "on"
        self.assertIsNone(self.step(memo, run, now=1000.0 + 2 * las.RETRY_S), "the episode is over")
        run2, memo = Runner(rc=[5, 0]), {}
        self.assertEqual(self.step(memo, run2), las.HELD)
        self.assertIn("unsent text", memo["note"])
        self.assertIsNone(self.step(memo, run2, now=1000.5, current=None), "not readable for a moment is nobody's pick")
        self.assertNotIn("settled", [k for k, v in memo.items() if v is True])
        self.assertEqual(self.step(memo, run2, now=1001.0, current="haiku"), las.NONE)
        self.assertEqual(memo["note"], las.PICKED, "the card says what happened, not the try before it")
        self.assertIsNone(self.step(memo, run2, now=1000.0 + las.RETRY_S))
        self.assertEqual([len(r.switches) for r in (run, run2)], [1, 1])
        # A model unknown at first and read later is a pick only when it is not the limited one.
        for later, switched in (("claude-fable-5-2", 1), ("haiku", 0)):
            run, memo = Runner(), {}
            self.assertEqual(self.step(memo, run, menu=True, current=None), las.ESCAPED)
            self.assertEqual(self.step(memo, run, prompt=None, current=later), las.SWITCHED if switched else las.NONE)
            self.assertEqual((len(run.switches), len(run.asked)), (switched, switched))
            las._write(self.ws, "sutando-core", None, 1000.0)
        # While the model menu is open or just read: turned off, or a pick of the person's.
        for change in ("off", "haiku"):
            run, memo = Runner(), {}
            self.assertEqual(self.one(memo, run), las.ASKED)
            self.assertEqual(self.one(memo, run, pane=PICKER), las.READ)
            run.setting = "off" if change == "off" else "on"
            did = self.one(memo, run, current="fable" if change == "off" else change)
            self.assertEqual((did, run.switches), (las.OFF if change == "off" else las.NONE, []))
            self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0), "and the window is not spent")
        run, memo = Runner(rc=[5, 0]), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        self.assertIsNone(self.step(memo, run, now=1000.0 + las.RETRY_S, current=None))
        self.assertEqual(self.step(memo, run, now=1003.0 + las.RETRY_S), las.SWITCHED, "read again, unchanged: it goes on")

    def test_claude_codes_own_fable_offer_is_answered_unless_the_owner_said_off(self):
        for setting, owner, did in (("off", "unset", las.SWITCHED), ("on", "on", las.SWITCHED), ("off", "off", las.OFF)):
            run = Runner(setting, owner=owner)
            self.assertEqual(self.step({}, run, own=True), did, (setting, owner))
            self.assertEqual(len(run.asked), int(did == las.SWITCHED))
            las._write(self.ws, "sutando-core", None, 1000.0)
        run, memo = Runner("off", rc=[5, 0]), {}
        self.assertEqual(self.step(memo, run, own=True), las.HELD)
        run.owner = "off"
        self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.OFF, "said meanwhile, the refusal off the screen")

    def test_only_an_exit_that_proves_nothing_was_typed_is_tried_again(self):
        for rc in (1, 2, 4, 6, 7, 8, 15, 125):
            with self.subTest(rc=rc):
                run, memo = Runner(rc=rc), {}
                self.assertEqual(self.step(memo, run), las.FAILED)
                self.assertIsNone(self.step(memo, run, now=1000.0 + las.RETRY_S))
                self.assertEqual((len(run.switches), las.spent(self.ws, "sutando-core", 1001.0)["result"]), (1, f"failed:{rc}"))
                las._write(self.ws, "sutando-core", None, 1000.0)

    def test_the_words_claude_code_uses_for_a_models_limit_name_it(self):
        for said, model in (("You've hit your Fable limit · resets Dec 26 at 10:59pm", "Fable"), ("You've hit your Opus 5.6 limit", "Opus"),
                            ("You've reached your Fable limit. Run /usage-credits", "Fable"), ("You've hit your usage limit", None),
                            ("You've hit your 5-hour limit", None)):
            self.assertEqual(las.capped(said), model, said)

    def test_status_reads_and_changes_nothing(self):
        state = self.ws / "state"
        state.mkdir()
        for name in ("core-supervisor.json", "core-supervisor.sutando-worker-a.json", "core-supervisor.sutando-worker-gone.json"):
            (state / name).write_text("{}")
        old = "Thu Jan  1 00:00:10 2015"
        ps = (f"{old} /x/python /r/src/core-input-watch.py --socket /s --session sutando-core --out o\n"
              "Thu Jan  1 00:00:10 2099 /x/python /r/src/core-input-watch.py --session=sutando-worker-a --out=o\n")
        run = Runner()

        def both(argv, **k):
            return subprocess.CompletedProcess(argv, 0, stdout=ps) if argv[0] == "ps" else run(argv, **k)
        before = sorted(p.name for p in self.ws.rglob("*"))
        models = {None: "claude-fable-5-2", "sutando-worker-a": "opus"}
        with mock.patch("recovery_actions.session_model", lambda ws, seat=None: models[seat]):
            said = las.status(self.ws, both).splitlines()
            self.assertEqual(sorted(p.name for p in self.ws.rglob("*")), before)
            self.assertEqual(said[:3], ["automatic switch: on", "at a limit: opens /model, reads which models are free, and takes the "
                                        "first of opus, sonnet, haiku", "menu last read: never on this computer"])
            self.assertEqual(said[3:], ["sutando-core (on claude-fable-5-2): reads the menu, then switches; ITS MONITOR IS OLDER THAN "
                                        "THE CODE, restart it", "sutando-worker-a (on opus): reads the menu, then switches"])
            runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"), 1000.0)
            self.assertIn("(by the menu last read: claude-opus-5-5)", las.status(self.ws, both))
            las._write(self.ws, "sutando-worker-a", {"at": M.time.time(), "result": "switched"}, M.time.time())
            self.assertIn("nothing until", las.status(self.ws, both))
            models["sutando-worker-a"] = None
            self.assertIn("its model is not known", las.status(self.ws, both))
        self.assertIn("NO MONITOR RUNS", las.status(self.ws, mock.Mock(side_effect=OSError())))
        got = subprocess.run([sys.executable, str(REPO / "src" / "limit_auto_switch.py")], capture_output=True, text=True)
        self.assertIn("usage: limit_auto_switch.py status", got.stderr)

    def test_a_setting_copied_in_at_launch_never_hides_what_the_owner_set_since(self):
        """The launcher exports each manifest setting into the session, and so into the monitor it starts."""
        got = []

        def run(argv, **k):
            got.append(k["env"])
            return subprocess.run(argv, **k)
        old = {"MODEL_SWITCH_AUTO_ON_LIMIT": "on", "MODEL_SWITCH_CHOICES": "claude-opus-1=Old"}
        with mock.patch.dict("os.environ", {**old, "KEPT": "1"}):
            self.assertNotIn("claude-opus-1", las.card_order(run))
            las.setting_on(run)
        self.assertTrue(all("KEPT" in e and not any(k.startswith("MODEL_SWITCH_") for k in e) for e in got), got)
        self.assertEqual(len(got), 2)


class Scope(Base):
    """Which switch a limit gets (model_only): a model's own limit never moves the shared account."""

    LISTED = [{"key": "fable", "arg": "claude-fable-1", "label": "Fable", "model": "Fable 1"},
              {"key": "opus", "arg": "claude-opus-4-6", "label": "Opus", "model": "Opus 4.6"}]

    def setUp(self):
        super().setUp()
        p = mock.patch.object(runtime_models, "entries", lambda ws, rt: [dict(r) for r in self.LISTED])
        p.start()
        self.addCleanup(p.stop)

    def test_a_limit_word_the_runtime_lists_no_model_for_is_account_wide(self):
        for current in (None, "default", "fable"):
            self.assertIsNone(las.model_only(self.ws, "claude", "You've reached your weekly limit · resets 3am",
                                             current), current)
        weekly = "❯ task-1\n  ⎿  You've reached your usage limit · resets 3am\n✻ Cooked for 0s\n" + MENU
        self.assertIsNone(las.model_only(self.ws, "claude", MENU, None, weekly))

    def test_an_account_wide_banner_under_an_earlier_model_refusal_is_account_wide(self):
        earlier = "❯ task-1\n  ⎿  " + REFUSED + "\n✻ Cooked for 0s\n"
        banner = "You've hit your usage limit · resets 3am"
        pane = earlier + "❯ task-2\n  ⎿  " + banner + "\n✻ Cooked for 0s\n"
        self.assertIsNone(las.model_only(self.ws, "claude", banner, "fable", pane))
        self.assertIsNone(las.model_only(self.ws, "claude", MENU, "fable",
                                         earlier + "❯ task-2\n  ⎿  " + banner + "\n" + MENU),
                          "a menu opened in a later turn does not belong to the earlier refusal")

    def test_a_limit_naming_a_model_with_another_offered_is_that_models(self):
        self.assertEqual(las.model_only(self.ws, "claude", REFUSED, "fable"), "Fable")
        self.assertIn("Only Fable is at its limit, so I did not switch accounts", las.model_only_note("Fable"))

    def test_a_limit_menu_under_a_refusal_naming_the_model_in_use_is_that_models(self):
        pane = "❯ task-1\n  ⎿  " + REFUSED + "\n✻ Cooked for 0s\n" + MENU
        self.assertEqual(las.model_only(self.ws, "claude", MENU, "fable[1m]", pane), "Fable")
        self.assertEqual(las.model_only(self.ws, "claude", MENU, None, pane), "Fable")
        self.assertIsNone(las.model_only(self.ws, "claude", MENU, "opus", pane),
                          "an older refusal for a model no longer in use says nothing about this limit")
        far = pane.replace("✻ Cooked", "\n".join(["x"] * las.PANE_TAIL) + "\n✻ Cooked")
        self.assertIsNone(las.model_only(self.ws, "claude", MENU, "fable", far))

    def test_an_account_wide_limit_or_no_other_model_leaves_the_account_switch(self):
        self.assertIsNone(las.model_only(self.ws, "claude", "You've hit your usage limit · resets 3am", "fable"))
        self.assertIsNone(las.model_only(self.ws, "claude", None, "fable"))
        for left in (self.LISTED[:1], [self.LISTED[0], {**self.LISTED[1], "unclear": True}]):
            with mock.patch.object(runtime_models, "entries", lambda *a: left):
                self.assertIsNone(las.model_only(self.ws, "claude", REFUSED, "fable"))
        with mock.patch.object(las, "choose", mock.Mock(side_effect=OSError())):
            self.assertIsNone(las.model_only(self.ws, "claude", REFUSED, "fable"))


class Monitor(Base):
    """core-input-watch.py's auto_switch_step: when it runs, and what it keeps."""

    def call(self, memo, state, kind, prompt, now, enabled=True, pane=None, own=False, runner=None):
        got = []

        def step(memo_, *a, **k):
            got.append((a, k))
            return las.step(memo_, *a, run=runner or Runner(), **k)
        did, memo = M.auto_switch_step(memo, self.ws, "/s.sock", "sutando-core", "claude", None, state, kind, prompt,
                                       now, enabled, step=step, send=self.keys.append, pane=pane, own=own)
        return did, memo, got

    def test_it_runs_only_at_a_usage_limit_the_cli_offers_no_fallback_for(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            self.assertEqual(self.call({}, "running", None, None, 1.0)[2], [])
            self.assertEqual(self.call({}, "blocked-known", "fable-limit", "Switch to Opus and continue", 1.0)[2], [],
                             "the CLI's own switch row is answered by the auto-answer, as before")
            self.assertEqual(self.call({}, "blocked-human", "usage-limit", "x", 1.0, enabled=False)[0], None)
            did, memo, got = self.call({}, "blocked-human", "usage-limit", "Usage limit reached · resets 3pm", 1.0)
        self.assertEqual((did, got[0][1]["ready"]), (las.ASKED, True))

    def test_after_an_escape_it_runs_once_the_menu_is_gone_and_the_memo_expires(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            did, memo, _ = self.call({}, "blocked-human", "session-limit", MENU, 10.0)
            self.assertEqual((did, self.keys), (las.ESCAPED, ["Escape"]))
            self.assertEqual(self.call(memo, "running", None, None, 10.5)[2], [], "only once idle at its box")
            did, memo, _ = self.call(memo, "idle-ready", None, None, 11.0)
            self.assertEqual(did, las.ASKED)
            did, memo, _ = self.call(memo, "running", None, None, 12.0, pane="")
            self.assertIsNone(did, "the menu is not up yet")
            did, memo, got = self.call(memo, "blocked-human", "selection", "Select model", 13.0, pane=PICKER)
            self.assertEqual((did, got[0][1]["ready"], self.keys), (las.READ, False, ["Escape", "Escape"]))
            self.assertIsNone(self.call(memo, "running", None, None, 14.0, pane="")[0], "the switch waits for its box")
            did, memo, _ = self.call(memo, "idle-ready", None, None, 15.0)
            self.assertEqual(did, las.SWITCHED)
            did, memo, _ = self.call(memo, "idle-ready", None, None, 16.0)
            self.assertIsNone(did)
            self.assertTrue(memo)
            self.assertEqual(self.call(memo, "idle-ready", None, None, 16.0 + M.AUTO_SWITCH_KEEP_S + 1)[1], {})

    def test_claude_codes_own_fable_offers(self):
        was = ("blocked-known", "at known gate: fable-limit-refused", "fable-limit-refused")
        got, own = M.own_offer(*was, off=mock.Mock(side_effect=AssertionError("asked by the step itself")))
        self.assertEqual((got[0], got[2], own), ("blocked-human", "turn-rejected", True), "a refused turn like any other")
        self.assertIsNone(M.answer_step(got[0], got[2], "x", None), "and nothing is typed for it blindly")
        row = ("blocked-known", "at known gate: fable-limit", "fable-limit")
        self.assertEqual(M.own_offer(*row, off=lambda: False), (row, False), "its own free switch row is pressed as before")
        self.assertEqual(M.own_offer(*row, off=lambda: True)[0][::2], ("blocked-human", "fable-limit-unfocused"))
        self.assertEqual(M.own_offer("idle-ready", "d", None), (("idle-ready", "d", None), False))
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            run = Runner("off")
            did, memo, _ = self.call({}, "blocked-human", "turn-rejected", self.OLDER, 1.0, own=True, runner=run)
            self.assertEqual((did, memo["own"]), (las.ASKED, True))
            self.assertEqual(self.call({}, "blocked-human", "turn-rejected", self.OLDER, 1.0, runner=run)[0], las.OFF)
        answers = [("off", 0, True), ("on", 0, False), ("unset", 0, False), ("off", 1, False), ("", 0, False)]
        for said, rc, off in answers:
            run = lambda argv, **k: subprocess.CompletedProcess(argv, rc, stdout=said + "\n")  # noqa: E731, B023
            self.assertEqual(las.turned_off(run), off, said)
        self.assertFalse(las.turned_off(mock.Mock(side_effect=OSError())))

    def test_the_loop_skips_the_card_and_owes_continue_on_a_switch(self):
        self.assertEqual(M.auto_switch_outcome("switched", 5.0), ({"key": ("continue", "Enter"), "at": 5.0}, True))
        self.assertEqual(M.auto_switch_outcome("escaped", 5.0), (None, True))
        self.assertEqual(M.auto_switch_outcome("unavailable", 5.0), (None, True), "the next model is tried before a card")
        for did in ("asked", "read"):
            self.assertEqual(M.auto_switch_outcome(did, 5.0), (None, True), "the menu it opened is no gate")
        for did in (None, "off", "spent", "none", "failed", "held"):
            self.assertEqual(M.auto_switch_outcome(did, 5.0), (None, False), did)
        src = (REPO / "src" / "core-input-watch.py").read_text()
        self.assertIn('elif verdict == "escalate" and not auto_acted:', src)
        self.assertIn("if a.auto_answer and not auto_acted:", src)

    def test_the_limit_card_leads_with_what_the_automatic_switch_tried(self):
        cards, notes = [], []
        manager = mock.Mock(create=lambda req: cards.append(req) or req)
        with mock.patch("recovery_actions.current_model", lambda *a, **k: "fable"), \
                mock.patch.object(runtime_models, "offer", lambda *a: []):
            M.escalate(manager, "blocked-human", "d", "usage-limit", REFUSED, "sutando-core", runtime="claude",
                       workspace=self.ws, note="I tried Opus.")
        self.assertTrue(cards[0].message.startswith("I tried Opus.\n\n"), cards[0].message)
        auto = mock.Mock(step=lambda *a, **k: (False, "No other account."))
        settled = ("blocked-human", "usage-limit", "You've hit your usage limit · resets 3am")
        with mock.patch.object(M, "quota_step", lambda *a, note="": notes.append(note)), \
                mock.patch("recovery_actions.current_model", lambda *a, **k: "fable"), \
                mock.patch.object(M.core_limit_hold, "hold_while_wedged", lambda *a, **k: None):
            for account in (auto, None):
                M.limit_reply_step(self.ws, settled, settled, "", "claude", auto=account, quota=mock.Mock(),
                                   note="I tried Opus.")
        self.assertEqual(notes, ["I tried Opus. No other account.", "I tried Opus."])

    def test_a_step_that_fails_settles_the_episode_and_the_card_follows(self):
        def broken(*a, **k):
            raise RuntimeError("boom")
        with mock.patch("recovery_actions.current_model", lambda ws: None):
            did, memo = M.auto_switch_step({}, self.ws, "/s.sock", "s", "claude", None, "blocked-human", "usage-limit",
                                           "Usage limit reached", 1.0, True, step=broken)
        self.assertEqual((did, memo["settled"]), (None, True))

    # Rows as Claude Code 2.1.353 drew them: its own error in one colour, a command's output in the default one.
    ASKED = "\x1b[38;5;248m\x1b[48;5;236m❯ \x1b[38;5;231m%s\x1b[39m"
    OWN = "\x1b[38;5;248m\x1b[49m  ⎿ \xa0\x1b[38;5;211m%s\x1b[39m"
    PRINTED = "\x1b[38;5;248m\x1b[49m  ⎿ \xa0\x1b[39m%s"
    OLDER = "You've reached your Fable limit. Run /usage-credits to continue or switch models with /model."
    LIMIT = "You've hit your Fable limit · resets Dec 26 at 10:59pm (America/Los_Angeles)"

    def drawn(self, *rows, box=""):
        line = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"
        styled = "\n".join([*rows, line, f"\x1b[39m❯\xa0{box}\x1b[7m \x1b[0m", line,
                            "\x1b[39m  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;248m (shift+tab to cycle)\x1b[39m"])
        return M._ANSI_SGR.sub("", styled), styled

    def test_the_screen_a_closed_limit_menu_leaves_is_a_refused_turn(self):
        """At a Fable limit with its menu closed: no completion line, and the limit named by the model."""
        hint = "                \x1b[38;5;248mtmux focus-events off\x1b[39m"
        for rows in ([self.ASKED % "count to three", self.OWN % self.LIMIT], [self.ASKED % "/startup", self.OWN % self.LIMIT, hint]):
            pane, styled = self.drawn(*rows)
            self.assertEqual(M.refused_turn(pane, styled), ("turn-rejected", self.LIMIT))
            state, _, prompt, kind = M.compose_state(pane, "idle", True, runtime="claude", styled_pane=styled)
            self.assertEqual((state, M.is_usage_limit(kind, prompt)), ("blocked-human", True))
            self.assertIsNone(M.refused_turn(pane), "without its colours it is not told from quoted words")
            self.assertTrue(M.limit_under_left_continue(*self.drawn(*rows, box="continue")))

    def test_the_effort_level_drawn_over_the_box_hides_no_refusal(self):
        effort, line = " " * 60 + "● high · /effort\n", "─" * 40 + "\n"
        pane = ("❯ go on\n  ⎿  You've hit your usage limit · resets 3am\n✻ Brewed for 0s · done 3:51 PM\n" + effort + line + "❯ \n"
                + line + "  ⏵⏵ bypass permissions on\n")
        self.assertTrue(M.refused_turn(pane))
        for mark in (self.OWN, self.OWN.replace("⎿", "⏺")):
            pane, styled = self.drawn(self.ASKED % "go on", mark % self.OLDER, "✻ Brewed for 0s · done 3:51 PM",
                                      " " * 60 + "\x1b[38;5;248m● high · /effort\x1b[39m")
            self.assertEqual(M.fable_refusal(pane, styled), self.OLDER)
            self.assertEqual(M.compose_state(pane, "idle", True, runtime="claude", styled_pane=styled)[3], "fable-limit-refused")
            self.assertIsNone(M.fable_refusal(pane), "without its colours")
        for more in ([], [""], ["", ""]):       # empty rows between it and the box
            shown = self.drawn(self.ASKED % "go on", self.OWN % self.LIMIT, " " * 60 + "\x1b[38;5;248m● high · /effort\x1b[39m", *more)
            self.assertEqual(M.refused_turn(*shown), ("turn-rejected", self.LIMIT), more)
            shown = self.drawn(self.ASKED % "go on", self.OWN % self.OLDER, " " * 60 + "\x1b[38;5;248m● high · /effort\x1b[39m", *more)
            self.assertEqual(M.fable_refusal(*shown), self.OLDER, more)

    def test_words_that_only_quote_a_limit_are_not_one(self):
        asked, reply = self.ASKED % "what did it say?", "\x1b[38;5;231m\x1b[49m⏺\x1b[39m "
        bang = "\x1b[38;5;211m\x1b[48;5;236m! \x1b[38;5;231mcat limits.log\x1b[39m"
        done = "\x1b[38;5;248m✻\x1b[39m \x1b[38;5;248mBrewed for 3s · done 3:54 PM"
        for what, rows in {
            "a slash command's output": [self.ASKED % "/limits", self.PRINTED % self.LIMIT],
            "a ! command's output": [bang, self.PRINTED % self.LIMIT],
            "a ! command after a real limit": [asked, self.OWN % self.LIMIT, bang, self.PRINTED % self.LIMIT],
            "a command's output in its own grey": [self.ASKED % "/limits", self.PRINTED % ("\x1b[38;5;245m" + self.LIMIT + "\x1b[39m")],
            "a red word inside an output row": [self.ASKED % "/limits", self.PRINTED % ("log: \x1b[31m" + self.LIMIT + "\x1b[39m")],
            "a quoted reply": [asked, reply + self.LIMIT],
            "a quoted reply, finished": [asked, reply + self.LIMIT, done],
            "a tool's output": [asked, reply + "Bash(cat limits.log)", self.PRINTED % self.LIMIT],
            "a tool's failure in the error colour": [asked, reply + "Bash(cat limits.log)", self.OWN % self.LIMIT],
            "a pasted log": [self.ASKED % self.LIMIT, "\x1b[48;5;236m  \x1b[38;5;231m" + self.LIMIT + "\x1b[39m\x1b[49m"],
            "a model switched since": [asked, self.OWN % self.LIMIT, self.ASKED % "/model haiku", self.PRINTED % "Set model to Haiku 5.5"],
            "nothing asked": [reply + "Hello.", self.OWN % self.LIMIT],
        }.items():
            with self.subTest(what):
                pane, styled = self.drawn(*rows)
                self.assertIsNone(M.refused_turn(pane, styled))
                self.assertFalse(M.limit_under_left_continue(*self.drawn(*rows, box="continue")))
                self.assertEqual(M.compose_state(pane, "idle", True, runtime="claude", styled_pane=styled)[0], "idle-ready")
                if what == "nothing asked":
                    continue        # a worker's turn opens on no prompt row: the older words under it are a real refusal
                # The older words, which the monitor answers with a switch of its own.
                pane, styled = self.drawn(*(r.replace(self.LIMIT, self.OLDER) for r in rows))
                self.assertEqual(M.compose_state(pane, "idle", True, runtime="claude", styled_pane=styled)[::3], ("idle-ready", None))
        pane, styled = self.drawn(self.ASKED % "count to three", self.OWN % self.LIMIT, box="a draft")
        self.assertIsNone(M.refused_turn(pane, styled), "a draft in the box")

    def test_a_quoted_limit_menu_or_wait_line_over_an_empty_box_is_no_gate(self):
        """A dialog takes the input box's place, and the wait line stands under the box."""
        menu = ("What do you want to do?\n     ❯ 1. Stop and wait for limit to reset\n     2. Wait here, then continue "
                "automatically at 3am\n     enter to confirm · esc to cancel")
        wait = "Usage limit reached · Continuing automatically at 8:40pm · esc to cancel"
        offer = "You've reached your Fable limit\n  ❯ Switch to Opus and continue\n  Enter to confirm · Esc to cancel"
        for said in (menu, wait, offer):
            for row in (self.PRINTED % said, "⏺ " + said):
                pane, styled = self.drawn(self.ASKED % "show me", row)
                self.assertEqual(M.compose_state(pane, "idle", True, runtime="claude", styled_pane=styled)[::3], ("idle-ready", None), row)
        live = "❯ show me\n  ⎿  You've hit your usage limit\n" + "─" * 40 + "\n  " + menu + "\n"
        self.assertTrue(M.is_usage_limit(*M._live_gate(live)))
        pane, _ = self.drawn(self.ASKED % "show me", "⏺ Hello.")
        self.assertEqual(M._live_gate(pane + "\n  ⚠ " + wait)[0], "usage-limit")

    def test_an_error_colour_is_a_colour_and_no_grey(self):
        for fg, error in {None: 0, "31": 1, "91": 1, "33": 1, "37": 0, "90": 0, "5;211": 1, "5;231": 0, "5;245": 0, "5;9": 1,
                          "2;255;107;128": 1, "2;150;150;150": 0}.items():
            self.assertEqual(M._is_error_colour(fg), bool(error), fg)
        cells, fg = M._text_colours("\x1b[1;38;2;255;107;128;48;5;16mab\x1b[mc\x1b[31md", None)
        self.assertEqual((cells, fg), ([("a", "2;255;107;128"), ("b", "2;255;107;128"), ("c", None), ("d", "31")], "31"))

    def test_our_own_unsent_continue_is_taken_out_from_over_a_limit_and_nothing_else_is(self):
        import core_limit_hold
        line = "─" * 40
        pane = ("❯ check the inbox\n  ⎿  {said}\n✻ Cooked for 0s · done 1:53 PM\n" + line + "\n❯ {box}\n" + line
                + "\n  ⏵⏵ bypass permissions on\n")
        limit, fable = "You've hit your usage limit · resets 3am", ("You've reached your Fable limit. Run /usage-credits "
                                                                   "to continue or switch models with /model.")
        sent = []

        def deliver(word, session, runtime, code=0, **k):
            sent.append((word, session, k))
            return mock.Mock(code=code)

        def step(said=limit, box="continue", seat=None, **k):
            shown = pane.format(said=said, box=box)
            return M.left_continue_step(self.ws, "/s.sock", "sutando-core", shown, k.pop("runtime", "claude"), seat,
                                        styled=shown.replace(said, "\x1b[38;5;211m" + said + "\x1b[39m"), **k)
        kept = self.ws / "state" / core_limit_hold.ACCOUNT_CONTINUE_FILE
        kept.parent.mkdir(exist_ok=True)

        def record(**k):
            kept.write_text(json.dumps({"key": "k:1", "at": M.time.time() - 480, "state": "unknown", **k}))
        with mock.patch.object(M, "_pg_deliver", side_effect=deliver):
            self.assertFalse(step(), "a word nobody recorded is not ours")
            record()
            for other in ({"said": "Interrupted"}, {"seat": "Worker one"},
                          {"enabled": False}, {"runtime": "codex"}):
                self.assertFalse(step(**other), other)
            self.assertFalse(M.left_continue_step(self.ws, "/s.sock", "sutando-core", None, "claude", None))
            self.assertEqual(sent, [])
            for said in (limit, fable):
                record()
                self.assertTrue(step(said))
                self.assertFalse(step(said), "once")
            self.assertEqual(sent, [("continue", "sutando-core", {"socket_path": "/s.sock", "clear_own": True})] * 2)
            record()
        for bad in (OSError("no bash"), subprocess.TimeoutExpired("x", 60)):
            with mock.patch.object(M, "_pg_deliver", side_effect=bad):
                self.assertFalse(step())
        with mock.patch.object(M, "_pg_deliver", side_effect=lambda *a, **k: deliver(*a, code=5, **k)):
            self.assertFalse(step(), "the box no longer held exactly it")
        self.assertTrue(core_limit_hold.left_continue(self.ws))
        # A person's own "continue", typed after ours was gone, is theirs: seen gone once, the record is closed.
        kept.write_text(json.dumps({"key": "k:1", "at": M.time.time() - 10, "state": "unknown"}))
        step(box="")
        self.assertTrue(core_limit_hold.left_continue(self.ws), "too early: the word may still be being drawn")
        record()
        step(box="something else")
        self.assertFalse(core_limit_hold.left_continue(self.ws))
        with mock.patch.object(M, "_pg_deliver", side_effect=AssertionError("typed by the person, never touched")):
            self.assertFalse(step())


class WorkerWatcher(unittest.TestCase):
    """The watcher as a worker's monitor: no `current` handed in, the runtime's real offer, and the
    worker's capped model FIRST in that list. The capped model is never the one switched to."""

    WID = "b" * 32
    SESSION = "sutando-worker-" + "b" * 32
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        import core_limit_hold
        import quota_status
        core_limit_hold.record_launch_account(self.ws, None, 100.0, seat=self.SESSION, config_dir=None,
                                              run="run-1", model="fable")
        for target, name, value in ((quota_status, "worker_run",
                                     lambda ws, w: {"id": "run-1", "seat": self.SESSION, "runtime": "claude"}
                                     if w == self.WID else None),):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.run_ = Runner()
        self.keys = []

    def tick(self, memo, state, kind, prompt, now):
        step = lambda memo_, *a, **k: las.step(memo_, *a, run=self.run_, **k)  # noqa: E731
        for _ in range(4):      # through the model menu it opens
            did, memo = M.auto_switch_step(memo, self.ws, "/s.sock", self.SESSION, "claude", "Worker one", state, kind,
                                           prompt, now, True, step=step, send=self.keys.append,
                                           pane=PICKER if memo.get("asked_at") else "")
            if did not in (las.ASKED, las.READ):
                break
        return did, memo

    def test_a_limit_menu_naming_no_model_escapes_then_switches_past_the_capped_model(self):
        did, memo = self.tick({}, "blocked-human", "session-limit", MENU, 10.0)
        self.assertEqual((did, self.keys, self.run_.switches), (las.ESCAPED, ["Escape"], []))
        did, memo = self.tick(memo, "running", None, None, 11.0)
        self.assertEqual((did, self.run_.switches), (None, []), "resumes only once idle at its composer")
        did, memo = self.tick(memo, "idle-ready", None, None, 12.0)
        self.assertEqual(did, las.SWITCHED)
        switch, = self.run_.switches
        self.assertEqual(switch[2], "claude-opus-5-5")
        self.assertEqual(switch[-3:], ["--target", "worker", "--shared-folder"])
        self.assertEqual(las.spent(self.ws, self.SESSION, 12.0)["from"], "fable")
        # A second tick, and a second limit episode in the window, never pick the capped model.
        self.assertEqual(self.tick(memo, "idle-ready", None, None, 13.0)[0], None)
        self.assertEqual(self.tick({}, "blocked-human", "session-limit", MENU, 20.0)[0], las.SPENT)
        self.assertEqual([s[2] for s in self.run_.switches], ["claude-opus-5-5"])

    def test_a_refused_turn_naming_no_model_switches_past_the_workers_capped_model(self):
        did, _ = self.tick({}, "blocked-human", "turn-rejected", "You've hit your usage limit · resets 3am", 10.0)
        self.assertEqual(did, las.SWITCHED)
        self.assertEqual(self.run_.switches[0][2], "claude-opus-5-5")

    def test_a_worker_whose_model_is_unknown_and_a_limit_naming_none_gets_the_card(self):
        import quota_status
        with mock.patch.object(quota_status, "worker_run", lambda ws, w: None):
            self.assertEqual(self.tick({}, "blocked-human", "session-limit", MENU, 10.0)[0], las.NONE)
        self.assertEqual((self.keys, self.run_.switches), ([], []))


if __name__ == "__main__":
    unittest.main()
