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
import itertools
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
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
import model_menu  # noqa: E402
import runtime_models  # noqa: E402

_spec = u.spec_from_file_location("ciw_auto_switch", REPO / "src" / "core-input-watch.py")
M = u.module_from_spec(_spec)
_spec.loader.exec_module(M)

MENUS = REPO / "tests" / "fixtures" / "claude-model-menu"
PICKER = (MENUS / "2.1.353-120-columns.txt").read_text()       # Sonnet 5.5, Fable 5.2, Opus 5.5, Haiku 5.5: all free
REFUSED = "You've reached your Fable limit · resets 3am"
MENU = ("  You've hit your session limit · resets 4pm\n"
        "  ❯ 1. Stop and wait for limit to reset\n  Enter to confirm · Esc to cancel\n")


def full(text, height=60):
    """`text` at the bottom of a window that high: an answer counts only in a window of the same size."""
    return "\n" * (height - len(text.splitlines())) + text


BOX = "─" * 40 + "\n❯ \n" + "─" * 40 + "\n"
KEPT = full("❯ hello\n❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n" + BOX)
IDLE = full("❯ hello\n" + BOX)
model_menu.LOOK_S, model_menu.SETTLE_S, model_menu.STEP_S, model_menu.CLOSE_S = 0.001, 0.001, 0.05, 0.05


def marked(menu, steps):
    """`menu` after `steps` times Down: the mark stands that many rows further, round from the last to the first."""
    lines = (menu or "").split("\n")
    at = [i for i, ln in enumerate(lines) if runtime_models._ROW.match(ln)]
    now = next((n for n, i in enumerate(at) if "❯" in lines[i]), None)
    if now is None or not steps:
        return menu
    lines[at[now]] = lines[at[now]].replace("❯", " ", 1)
    to = at[(now + steps) % len(at)]
    lines[to] = lines[to].replace("    ", "  ❯ ", 1)
    return "\n".join(lines)


ROUND = ["Down"] * 5 + ["Escape"]       # the five rows of PICKER, once round, and closed
PICKED = ["Down", *ROUND]               # and on to the row it chose, for one more look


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
        if not memo.get("asked_at"):
            self.shut, self.steps = False, 0

        def press(key):
            self.keys.append(key)
            self.shut, self.steps = self.shut or key == "Escape", self.steps + (key == "Down")
        k.setdefault("look", lambda: KEPT if self.shut else marked(k.get("pane"), self.steps) or IDLE)
        return las.step(memo, self.ws, "/s.sock", "sutando-worker-x" if seat else "sutando-core", "claude", prompt,
                        seat=seat, current=current, menu=menu, send_key=self.keys.append, press=press, env={}, now=now, run=runner, **k)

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
                                      "--socket", "/s.sock", "--session", "sutando-core", "--tell-unsent",
                                      "--expect-account", "none"])
        self.assertEqual([a[2:] for a in run.asked], [["sutando-core", "/model", "--socket", "/s.sock", "--refuse-if-pending"]],
                         "Claude Code's menu is opened once, only in an empty box")
        self.assertEqual(self.keys, PICKED, "gone round once, on to its choice, and closed; nothing is chosen in it")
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
        self.assertEqual((len(runtime_models.read(self.ws, "claude", "sutando-worker-x")["entries"]), runtime_models.read(self.ws, "claude")), (5, None),
                         "what its menu showed is kept for its own cards")

    ACCOUNT_WIDE = ("You've hit your session limit · resets 4pm", "5-hour limit reached ∙ resets 4pm", "You've hit your weekly limit · resets 9pm",
                    "You've reached your usage limit · resets 3am", "Usage limit reached · resets 3am", MENU,
                    "You are out of tokens for now", "You've reached your Zebra limit")     # and words nobody knows

    def test_a_limit_for_all_models_or_in_unknown_words_changes_nothing(self):
        for prompt in self.ACCOUNT_WIDE:
            for current in ("claude-opus-5-6", "fable", None):
                run, memo = Runner(), {}
                self.assertEqual(self.step(memo, run, prompt=prompt, menu=prompt is MENU, current=current), las.NONE, prompt)
                self.assertIsNone(self.step(memo, run, prompt=prompt, menu=prompt is MENU, current=current), "once per limit")
                self.assertEqual((run.asked, run.switches, self.keys, self.lines()), ([], [], [], []), "no menu, no key, no word to the owner")
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0), "a limit of one model may still switch")
        self.assertEqual(self.step({}, Runner()), las.SWITCHED)

    def test_a_limit_that_names_a_model_in_any_known_way_still_switches(self):
        for n, prompt in enumerate((REFUSED, "You've hit your Fable limit · resets 3am", "Fable weekly limit reached ∙ resets 3am")):
            run = Runner()
            self.assertEqual(self.step({}, run, prompt=prompt, now=1000.0 + n * (las.WINDOW_S + 1)), las.SWITCHED, prompt)
            self.assertEqual(run.switches[0][2], "claude-opus-5-5")

    UNDER = "❯ go on\n  ⎿  " + REFUSED + "\n" + MENU      # the limit menu in the turn whose refusal names the model

    def test_a_menu_gets_one_escape_first(self):
        run, memo = Runner(), {}
        self.assertEqual(self.one(memo, run, prompt=MENU, menu=True, pane=self.UNDER), las.ESCAPED)
        self.assertEqual((self.keys, run.switches), (["Escape"], []))
        self.assertIsNone(self.step(memo, run, prompt=MENU, menu=True), "never a second Escape")
        self.assertEqual(self.step(memo, run, prompt=None, menu=False), las.SWITCHED)
        self.assertEqual(self.keys, ["Escape", *PICKED], "the limit menu, then the model menu")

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

    def unread(self, memo, run, picker, start=1000.0):
        """Ticks through every try to read a menu that cannot be read; how often it was opened."""
        asked = len(run.asked)
        for i in range(las.TRIES + 1):
            at = start + i * (las.RETRY_S + las.READ_S)
            for later in (0, 1, las.READ_S):
                self.one(memo, run, pane=picker if memo.get("asked_at") else "", now=at + later)
        return len(run.asked) - asked

    def nothing(self, picker, note, words=None):
        self.picker, self.keys, run, memo = picker, [], Runner(), {}
        if note == las.UNREAD:
            self.assertEqual(self.unread(memo, run, picker), las.TRIES)
            self.keys = self.keys[:len(self.keys) // las.TRIES]     # every try presses the same
        else:
            self.assertEqual(self.step(memo, run), las.NONE)
        said = memo["note"]
        if words:
            self.assertEqual(said, f'{note} It has words I do not know: "{words}".')
        self.assertEqual((run.switches, said[:len(note)]), ([], note))
        self.assertEqual(self.lines()[-1].read_text(), f"I hit my Fable limit. {said} The session waits for you.\n")
        self.assertEqual(self.step({}, run, now=1100.0), las.SPENT, "no more tries for this limit")
        self.assertFalse(las.cut_short(self.ws, "sutando-core", None, "❯ /model\n", 1100.0), "the owner was told already")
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

    FAST = MENUS / "2.1.353-fast-mode"
    HINT = "  Use /fast to turn on fast mode (Opus 5.5).\n"

    def test_the_hint_about_fast_mode_is_known_and_nothing_to_pick(self):
        """As the real 2.1.353 draws it under every row, for an account that may use fast mode."""
        for name in ("200", "120", "80", "max-effort-120"):
            menu = (self.FAST / f"hint-{name}-columns.txt").read_text()
            self.assertIn(self.HINT, menu)
            self.assertEqual(runtime_models.unknown_in_menu(menu), "", name)
            for rows in (runtime_models.free_models(menu), runtime_models.parse_picker(menu, "claude")):
                self.assertEqual([r["label"] for r in rows if not r.get("unclear")], ["Default (Opus 5.5)", "Opus 5.5", "Fable 5.2", "Sonnet 5.5", "Haiku 5.5"], name)
            self.assertIsNotNone(runtime_models.menu_fence(menu))
            self.picker, self.keys, run = menu, [], Runner()
            self.assertEqual(self.step({}, run), las.SWITCHED)
            self.assertEqual((run.switches[0][2], set(self.keys)), ("claude-opus-5-5", {"Down", "Escape"}))
            las._write(self.ws, "sutando-core", None, 1000.0)
        live = menu.replace("(Opus 5.5).", "(Fable 5.2).")      # the words of a menu that was not read
        self.assertEqual(runtime_models.unknown_in_menu(live), "")
        for width in (44, 60):
            self.assertIsNone(runtime_models.free_models((self.FAST / f"hint-{width}-columns.txt").read_text()))

    def test_only_that_hint_is_known_and_a_menu_with_fast_mode_on_is_not(self):
        menu = (self.FAST / "hint-120-columns.txt").read_text()
        said = self.HINT.strip()
        for other in (said + " It is billed as extra usage.", "Use /fast to turn off fast mode (Opus 5.5).", said.replace("Opus 5.5", "Opus 5.5 · $8/$40 per Mtok"),
                      said.replace("(Opus 5.5)", ""), "Fast mode is on (/fast). Switching models can turn it off.", said + " " + said):
            self.nothing(menu.replace(said, other), las.UNREAD, las.quoted(other))
        self.nothing(menu.replace(self.HINT, self.HINT + "\n" + self.HINT), las.UNREAD)
        effort = "  ◐ Medium effort (default) ←/→ to adjust\n"
        self.assertIn(effort, menu)
        self.nothing(menu.replace(self.HINT, "").replace(effort, self.HINT + "\n" + effort), las.UNREAD)
        on = (self.FAST / "on-120-columns.txt").read_text()
        self.assertIn("Fast mode is on", on)
        self.nothing(on, las.UNREAD)
        self.assertIn("per Mtok", self.lines()[-1].read_text(), "the price is what it stops at")
        self.nothing(on.replace(" · (↯) $8/$40 per Mtok", ""), las.UNREAD, "Fast mode is on (/fast). Switching models can turn it off.")

    def test_the_model_in_use_under_its_bare_id_is_known_and_never_a_target(self):
        """"claude-opus-5-6 ✔  Custom model": as Claude Code draws it for a session started with that id."""
        menu = (MENUS / "2.1.353-by-id" / "120-columns.txt").read_text()
        rows = runtime_models.entries_of(runtime_models.menu_frame(menu)["rows"])
        self.assertEqual((runtime_models.unknown_in_menu(menu), len(rows), rows[-1]["unclear"], rows[-1]["arg"]), ("", 6, True, None))
        self.assertEqual([e["label"] for e in runtime_models.free_models(menu)],
                         ["Default (Sonnet 5.5)", "Sonnet 5.5", "Fable 5.2", "Opus 5.5", "Haiku 5.5"])
        order = las.card_order(Runner(choices="claude-opus-5-6=Opus 5.6;sonnet=Sonnet;haiku=Haiku"))
        self.assertEqual(las.choose(rows, "claude-opus-5-6", "Opus", (), order)["arg"], "claude-sonnet-5-5")
        self.picker = menu
        run = Runner()
        self.assertEqual(self.step({}, run, prompt="You've hit your Opus limit · resets 9pm", current="claude-opus-5-6"), las.SWITCHED)
        self.assertEqual((run.switches[0][2], set(self.keys)), ("claude-sonnet-5-5", {"Down", "Escape"}))
        row = "claude-opus-5-6 ✔      Custom model"
        for other in (row.replace(" ✔", "  "), row + " · Billed as extra usage", row + " (claude-opus-5-6)", row.replace("Custom", "Your"),
                      row.replace("opus-5-6", "opus-5-6[1m]"), row.replace("claude-opus-5-6", "my-model")):
            self.assertEqual(runtime_models.unknown_in_menu(menu.replace(row, other)), " ".join(other.split()))

    def test_an_older_version_that_is_free_is_taken_before_a_newer_one_billed_extra(self):
        row = "    5. Haiku                  Haiku 5.5 · Fastest for quick answers"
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
                       "  Select model\n  something new entirely\n  enter to save · esc to cancel\n", (MENUS / "2.1.353-60-columns.txt").read_text()):
            self.nothing(picker, las.UNREAD)
            self.assertEqual(self.keys, ["Escape"], "the menu it opened is closed")
        self.nothing("  Select model\n  something new entirely\n", las.UNREAD)
        self.assertEqual(self.keys, [], "a title alone may be an old one: no key")

    def test_no_free_model_left_or_no_menu_changes_nothing_and_the_owner_hears_that_the_session_waits(self):
        only = PICKER
        for words in runtime_models._FREE_WORDS:
            only = only if "toughest" in words else only.replace(words, "Billed as extra usage")
        self.nothing(only, las.NOTHING_LEFT)
        self.picker, run, memo = "❯ ", Runner(), {}
        self.assertIsNone(self.step(memo, run), "not up yet")
        self.assertEqual(self.one(memo, run, pane="❯ ", now=1000.0 + las.READ_S), las.READ)
        self.assertEqual((self.keys, memo["note"], run.switches), (ROUND, las.UNREAD, []), "no key where no menu is open")
        worker, memo = Runner(ask=125), {}
        self.assertEqual(self.step(memo, worker, seat="Worker one", now=2000.0), las.NONE)
        self.assertIn("Worker one hit its Fable limit. " + las.UNREAD, self.lines()[-1].read_text())

    def test_the_menu_is_opened_only_into_an_empty_box_and_that_is_tried_again(self):
        run, memo = Runner(ask=5), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        self.assertEqual(memo["note"], "I could not look which models are free by myself yet: its input box held unsent text.")
        self.assertEqual(las.spent(self.ws, "sutando-core", 1000.0)["result"], las.HELD, "the window is not spent")
        run.ask = 0
        self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
        las._write(self.ws, "sutando-core", None, 1000.0)
        self.keys, run, memo = [], Runner(), {}
        self.assertEqual(self.one(memo, run), las.ASKED)
        self.assertEqual(self.one(memo, run, pane=PICKER, ready=False, look=lambda: marked(PICKER, self.steps)), las.READ)
        self.assertEqual((self.keys, run.switches), (["Down"] * 6 + ["Escape"] * model_menu.CLOSES, []), "its Escape does not land: bounded, no switch")
        self.assertIn("the menu did not close", memo["note"])
        self.assertEqual((memo["settled"], any("the menu did not close" in p.read_text() for p in self.lines())), (True, True), "said at once: it is never idle again")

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
        self.assertEqual((len(run.asked), memo.get("note")), (2, None), "a look of its own for each")
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        run, memo = Runner(rc=16), {}
        self.assertEqual([self.step(memo, run, now=1000.0 + i) for i in range(5)], [las.UNAVAILABLE] * 3 + [las.NONE, None])
        self.assertTrue(memo["note"].endswith(las.NOTHING_LEFT), memo["note"])

    def test_a_look_that_never_reached_the_box_is_tried_again_after_a_while(self):
        for code, why in ((3, "its session was not found"), (4, "its session was not found"), (5, "its input box held unsent text"),
                          (6, "its input box held unsent text"), (7, "its screen could not be read"), (10, "its input box did not take the line"),
                          (11, "a question is open on its screen"), (75, "something else was being typed there"),
                          (124, "something else was being typed there")):
            with self.subTest(code=code):
                run, memo = Runner(ask=code), {}
                self.assertEqual(self.step(memo, run), las.HELD)
                self.step(memo, run, now=1001.0)
                self.assertEqual(len(run.asked), 1, "not at once")
                self.assertIn(why, memo["note"])
                run.ask = 0
                self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
                las._write(self.ws, "sutando-core", None, 1000.0)

    def test_after_a_line_that_may_still_stand_there_the_owner_hears_that(self):
        for code, ours in ((9, False), (125, True), (1, False)):
            with self.subTest(code=code):
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                run, memo = Runner(ask=code), {}
                with mock.patch.object(las.self_opened_gate, "clear") as cleared:
                    for i in range(3):
                        self.step(memo, run, now=1000.0 + i * las.RETRY_S)
                self.assertEqual((len(run.asked), cleared.called), (1, not ours), "125: the menu may still come up, and it is ours")
                self.assertEqual("/model may still stand in its input box" in memo["note"], code != 1, memo["note"])

    def test_a_sender_that_cannot_run_and_one_that_never_ends(self):
        """No bash: nothing was typed. No end within its time: nobody knows, and the menu may still come up."""
        for broken, ours in ((OSError("no bash"), False), (subprocess.TimeoutExpired("x", 60), True)):
            with self.subTest(broken=broken):
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))

                class Broken(Runner):
                    def __call__(self, argv, **kw):
                        if argv[1].endswith("tmux-send-line.sh"):
                            raise broken
                        return super().__call__(argv, **kw)
                memo = {}
                with mock.patch.object(las.self_opened_gate, "clear") as cleared:
                    self.step(memo, Broken())
                self.assertEqual((cleared.called, "/model may still stand" in memo["note"]), (not ours, ours), memo["note"])

    def tried_again_after(self, rc, why):
        run, memo = Runner(rc=[rc, 0]), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        self.assertEqual(memo["note"], f"I could not switch to Opus 5.5 by myself yet: {why}.")
        self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)

    def test_a_question_that_comes_up_before_the_switch_is_told_as_one(self):
        self.tried_again_after(19, "a question is open on its screen")

    def test_a_screen_that_changed_before_the_switch_was_typed_is_tried_again(self):
        self.tried_again_after(17, "its screen could not be read")

    def test_an_open_question_is_not_told_as_a_screen_nobody_could_read(self):
        run, memo = Runner(ask=11), {"mine": True}      # its menu had taken the refusal off the screen, so no card follows
        for i in range(las.TRIES):
            self.assertEqual(self.step(memo, run, now=1000.0 + i * las.RETRY_S), las.HELD)
        (line,) = self.lines()
        said = line.read_text()
        self.assertIn("a question is open on its screen", said)
        self.assertIn("answer or close that question, type /model", said)
        self.assertNotIn("text left in the input box", said)

    def test_a_refusal_of_ours_is_tried_again_and_spends_nothing(self):
        for rc, why in las.OURS_RC.items():
            with self.subTest(rc=rc):
                run, memo = Runner(rc=[rc, 0]), {}
                self.assertEqual(self.step(memo, run), las.HELD)
                self.assertIn(why, memo["note"])
                self.assertIn(las.spent(self.ws, "sutando-core", 1000.0)["result"], las.OPEN)
                self.assertIsNone(self.step(memo, run, now=1001.0), "not at once")
                self.assertEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
                las._write(self.ws, "sutando-core", None, 1000.0)
        run, memo = Runner(rc=5), {}
        for i in range(las.TRIES + 3):
            self.step(memo, run, now=1000.0 + i * las.RETRY_S)
        self.assertEqual(len(run.switches), las.TRIES, "bounded")
        self.assertEqual(self.step({}, run, now=1300.0), las.SPENT, "nor by another episode of the same limit")
        self.assertEqual(self.step({}, Runner(), prompt=REFUSED.replace("Fable", "Sonnet"), now=1301.0), las.SWITCHED, "another limit may switch")

    def test_when_every_try_was_refused_the_owner_is_told_once_per_limit(self):
        def episode(start, prompt=REFUSED, seat=None, tries=las.TRIES):
            run, memo = Runner(rc=5), {}
            for i in range(tries):
                self.assertEqual(self.step(memo, run, prompt=prompt, seat=seat, now=start + i * las.RETRY_S), las.HELD)
            return len(run.switches)
        for i in range(1, las.TRIES):
            episode(1000.0, tries=i)
            self.assertEqual(self.lines(), [], "not before the last try")
            las._write(self.ws, "sutando-core", None, 1000.0)
        self.assertEqual(episode(1000.0), las.TRIES)
        line, = self.lines()
        self.assertEqual(line.read_text(), "I hit my Fable limit, and the automatic switch to another model did not work: I tried 5 times to switch to "
                         "Opus 5.5, but its input box held unsent text. The session waits for you. In my terminal, send or clear any text left "
                         "in the input box, type /model to pick another model, then type continue.\n")
        idle = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n" + BOX
        self.assertFalse(las.cut_short(self.ws, "sutando-core", None, idle, 1200.0), "nor by the monitor that starts next")
        self.assertEqual(self.step({}, Runner(rc=5), now=2000.0), las.SPENT, "the same limit again: neither tried nor told again")
        self.assertEqual(self.lines(), [line])
        episode(3000.0, prompt=REFUSED.replace("Fable", "Sonnet"))
        self.assertEqual(len(self.lines()), 2, "another limit is another message")
        episode(1000.0 + las.WINDOW_S + 5000.0)
        episode(1001.0, seat="Worker one")
        self.assertTrue(any(p.read_text().startswith("Worker one hit its Fable limit, and the automatic switch") and
                            "In Worker one's terminal, " in p.read_text() for p in self.lines()))
        self.assertEqual(len(self.lines()), 4)

    def test_a_monitor_that_never_typed_anything_leaves_no_word_about_it(self):
        idle = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n" + BOX     # the owner's own, from earlier
        for tries in (1, 2):
            run, memo = Runner(ask=5), {}
            for i in range(tries):
                self.assertEqual(self.step(memo, run, now=1000.0 + i * las.RETRY_S), las.HELD)
            self.assertFalse(las.cut_short(self.ws, "sutando-core", None, idle, 1100.0))
        self.assertEqual(self.lines(), [])

    def test_a_monitor_that_stops_between_two_tries_leaves_word_for_the_next(self):
        run, memo = Runner(rc=5), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        idle = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n" + BOX
        self.assertEqual([las.cut_short(self.ws, "sutando-core", None, idle, 1010.0) for _ in range(2)], [True, False])
        self.assertEqual(len(self.lines()), 1)

    def test_a_refused_switch_whose_limit_is_still_on_screen_has_its_card_and_no_message(self):
        run, memo = Runner(ask=5), {}
        for i in range(las.TRIES):
            self.assertEqual(self.step(memo, run, now=1000.0 + i * las.RETRY_S), las.HELD)
        self.assertEqual((self.lines(), las.spent(self.ws, "sutando-core", 1200.0)["result"]), ([], las.HELD), "the menu was never opened")
        self.assertIn("its input box held unsent text", memo["note"], "which the card says")

    def test_a_look_that_is_too_old_is_not_acted_on(self):
        """The first try is held back; meanwhile Opus costs extra."""
        run, memo = Runner(rc=[5, 0]), {}
        self.assertEqual(self.step(memo, run), las.HELD)
        line = next(ln for ln in PICKER.splitlines() if "Opus" in ln)
        self.picker = PICKER.replace(line, line + " · Billed as extra usage")
        self.assertNotEqual(self.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
        self.assertEqual((len(run.asked), len(run.switches)), (2, 1), "read again, and nothing more is switched")
        las._write(self.ws, "sutando-core", None, 1000.0)
        run, memo = Runner(), {}
        for i in range(60):         # so slow that every look is too old by the next tick
            self.one(memo, run, pane=PICKER if memo.get("asked_at") else "", now=1000.0 + i * (las.FRESH_S + 5))
        self.assertEqual((len(run.asked), run.switches, memo["settled"]), (las.READS, [], True), "bounded, and the owner is told")
        self.assertIn("The session waits for you.", self.lines()[-1].read_text())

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
            with mock.patch.object(las, "account_change", return_value={"since": M.time.time() + 1}):
                self.assertNotIn("nothing until", las.status(self.ws, both), "the old account's switch")
            las._write(self.ws, "sutando-worker-a", {"at": M.time.time(), "result": las.HELD, "tries": las.TRIES}, M.time.time())
            self.assertIn("nothing for this limit", las.status(self.ws, both))
            models["sutando-worker-a"] = None
            self.assertIn("its model is not known", las.status(self.ws, both))
        self.assertIn("NO MONITOR RUNS", las.status(self.ws, mock.Mock(side_effect=OSError())))
        got = subprocess.run([sys.executable, str(REPO / "src" / "limit_auto_switch.py")], capture_output=True, text=True)
        self.assertIn("usage: limit_auto_switch.py", got.stderr)
        with mock.patch.object(las, "read_menu_by_hand", lambda *a: a), mock.patch.object(las, "status", lambda ws: "the status"), \
                mock.patch("builtins.print") as said:
            self.assertEqual(las.main(["read-menu", "--session", "s", "--workspace", "/w"]), ("/tmp/sutando-tmux.sock", "s", Path("/w")))
            self.assertEqual((las.main(["status"]), said.call_args.args), (0, ("the status",)))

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


class Scrolled(Base):
    """The menu of a real account in an 80 by 24 window, as captured there: three rows in view, seven in all."""

    REAL = MENUS / "2.1.353-account-80x24"

    def setUp(self):
        super().setUp()
        self.frames = {k: (self.REAL / f"at-{k}.txt").read_text() for k in (1, 2, 3, 4, 5, 6, "more")}
        self.at, self.open, self.lag, self.box = 6, True, 0, ""
        self.queue = []

    def shown(self):
        menu = self.frames[self.at]
        return "\n" * (24 - menu.count("\n")) + menu if self.open else KEPT.replace("❯ \n", "❯ " + self.box + "\n")

    def act(self, key):
        if not self.open:
            self.box += "" if key in ("Down", "Escape") else key        # as Claude Code's empty box takes them
        elif key == "Down":
            self.at = {6: "more", "more": 1}.get(self.at) or self.at + 1
        elif key == "Escape":
            self.open = False
        else:
            raise AssertionError(f"{key!r} is no key for a menu")

    def look(self):
        """Every look draws one step more: a key pressed `lag` looks ago takes effect now."""
        if self.queue:
            self.queue = [(n - 1, k) for n, k in self.queue]
            while self.queue and self.queue[0][0] <= 0:
                self.act(self.queue.pop(0)[1])
        return self.shown()

    def press(self, key):
        self.keys.append(key)
        self.queue.append((self.lag, key))
        if not self.lag:
            self.look()

    def read(self, press=None):
        """By a clock that only waiting moves, so that a slow computer changes nothing."""
        t = [0.0]
        return model_menu.read(self.look, press or self.press, IDLE, lambda s: t.__setitem__(0, t[0] + s), lambda: t[0])

    def test_every_real_look_is_recognized_and_the_whole_list_is_put_together(self):
        for at, menu in self.frames.items():
            frame = runtime_models.menu_frame(menu)
            self.assertEqual((frame["unknown"], frame["total"], frame["at"]), ("", 7, at))
            self.assertIsNone(runtime_models.free_models(menu), "a part of the list is not the list")
            self.assertTrue(all(e.get("unclear") for e in runtime_models.parse_picker(menu, "claude")), "nor does a card call it free")
        got = self.read()
        self.assertEqual((sorted(got["rows"]), got["closed"], got["kept"]), ([1, 2, 3, 4, 5, 6], True, True))
        self.assertEqual(set(self.keys), {"Down", "Escape"})
        self.assertEqual(self.keys, ["Down"] * 7 + ["Escape"], "once round, then closed")
        rows = runtime_models.entries_of(got["rows"])
        self.assertEqual([(e["label"], bool(e.get("unclear"))) for e in rows],
                         [("Default (Opus 5.5)", False), ("Opus 5.5", False), ("Fable 5.2", False), ("Sonnet 5.5", False),
                          ("Haiku 5.5", False), ("Sonnet 5.6", True)], "the one picked by its id is known, and never free by itself")
        order = las.card_order()
        for current, limited, want in (("claude-fable-5-2", "Fable", "claude-opus-5-5"), ("claude-opus-5-6", "Opus", "claude-sonnet-5-5"),
                                       ("claude-sonnet-5-6", "Sonnet", "claude-opus-5-5")):
            self.assertEqual(las.choose(rows, current, limited, (), order)["arg"], want)

    def test_the_whole_step_reads_it_and_switches(self):
        run, memo = Runner(), {}
        for _ in range(3):
            did = self.one(memo, run, pane=self.look() if memo.get("asked_at") else "", look=self.look, press=self.press)
        self.assertEqual((did, run.switches[0][2]), (las.SWITCHED, "claude-opus-5-5"))
        self.assertEqual(runtime_models.read(self.ws, "claude")["entries"][-1]["unclear"], True)

    def one(self, memo, runner, press=None, **k):
        k["look"] = k.get("look", self.look) if memo.get("asked_at") else lambda: IDLE
        return las.step(memo, self.ws, "/s.sock", "sutando-core", "claude", REFUSED, seat=None, current="fable", menu=False,
                        send_key=self.keys.append, press=press or self.press, env={}, now=1000.0, run=runner, **k)

    def test_more_models_marked_with_the_longer_key_line_is_known_and_never_entered(self):
        """The captured looks, with the key line as a live session showed it, and with the hint about fast mode."""
        short, hint = "  Enter to expand · Esc to cancel", self.HINT_LINE
        self.assertIn(short, self.frames["more"])
        real = dict(self.frames)
        for foot in ("  ↑/↓ to navigate · Enter to expand · Esc to cancel", "  ↑/↓ to navigate · enter to expand · esc to cancel",
                     hint + "\n\n" + short, hint + "\n\n  ↑/↓ to navigate · Enter to expand · Esc to cancel"):
            self.frames, self.at, self.open, self.keys = {**real, "more": real["more"].replace(short, foot)}, 1, True, []
            self.assertIsNotNone(runtime_models.menu_fence(self.frames["more"]), foot)
            got = self.read()
            self.assertEqual((len(got["rows"] or {}), got["why"], got["closed"], set(self.keys)), (6, "", True, {"Down", "Escape"}), foot)
            self.assertFalse([t for t in got["rows"].values() if "More models" in t])
        for foot in ("  ↑/↓ to navigate · Enter to buy · Esc to cancel", "  ↑/↓ to navigate · Enter to expand", "  Paid models\n" + short,
                     "  ↑/↓ to navigate · s to use this session only · enter to save · esc to cancel"):
            self.frames, self.at, self.open, self.keys = {**real, "more": real["more"].replace(short, foot)}, 1, True, []
            self.assertIsNone(self.read()["rows"], foot)
        for n in range(1, 7):       # a model's row under the foot of "More models" is no menu we know
            menu = re.sub(r"  (?:↑/↓ to navigate · )?s to use this session only · Enter to save · Esc to cancel", "  ↑/↓ to navigate · Enter to expand · Esc to cancel", real[n])
            self.assertNotEqual(menu, real[n])
            for menu in (menu, re.sub(r"\n  [○◐●◉◈] .*\n", "\n", menu)):
                self.assertNotEqual(runtime_models.unknown_in_menu(menu), "", n)

    HINT_LINE = "  Use /fast to turn on fast mode (Fable 5.2)."

    def test_a_tall_window_put_together_from_the_seven_rows(self):
        """Not captured: built from the captured rows, all in view at once."""
        rows = {}
        for menu in self.frames.values():
            rows.update({n: ln for ln in menu.splitlines() if (m := re.match(r"\s*❯?\s*(\d)\.", ln)) for n in [int(m[1])]})
        body = [ln.replace("❯", " ") for _, ln in sorted(rows.items())]
        body[1] = body[1].replace("  2.", "❯ 2.", 1) if "  2." in body[1] else body[1]
        head, foot = self.frames[1].split("\n\n", 1)[0], self.frames[1].split("↓ 4 more\n", 1)[1]
        tall = head + "\n\n" + "\n".join(body) + "\n    ▸   More models\n" + foot
        frame = runtime_models.menu_frame(tall)
        self.assertEqual((frame["unknown"], frame["total"], len(frame["rows"]), frame["more"]), ("", 7, 6, True), tall)
        self.assertEqual([e["label"] for e in runtime_models.free_models(tall)],
                         ["Default (Opus 5.5)", "Opus 5.5", "Fable 5.2", "Sonnet 5.5", "Haiku 5.5"])

    def test_a_note_shown_only_for_a_marked_row_is_seen_in_a_tall_window_too(self):
        medium = "◐ Medium effort (default) ←/→ to adjust"
        for noted in range(1, 6):
            said, self.keys = "Not in your plan: billed apart", []

            def look():
                menu = marked(PICKER, self.keys.count("Down"))
                at = runtime_models.menu_frame(menu)["at"]
                return KEPT if "Escape" in self.keys else menu.replace(medium, said) if at == noted else menu
            t = [0.0]
            got = model_menu.read(look, self.keys.append, IDLE, lambda s: t.__setitem__(0, t[0] + s), lambda: t[0])
            self.assertEqual((got["rows"], got["why"], got["closed"]), (None, said, True), noted)

    def test_a_half_drawn_screen_is_not_taken_for_a_closed_menu(self):
        """Every third look lacks the menu's last line."""
        looks, whole = [0], self.shown

        def shown():
            looks[0] += 1
            return whole().rsplit("  s to use", 1)[0].rsplit("  Enter to", 1)[0] if self.open and looks[0] % 3 == 0 else whole()
        with mock.patch.object(self, "shown", shown):
            for start in (1, 3, 6, "more"):
                self.at, self.open, self.keys = start, True, []
                got = self.read()
                self.assertEqual((len(got["rows"] or {}), got["closed"], self.open), (6, True, False), start)

    def test_a_gap_a_changed_row_a_changed_window_or_an_unknown_line_leaves_nothing_to_pick(self):
        real = dict(self.frames)

        def swap(at, a, b):
            self.assertIn(a, real[at])
            return {**real, at: real[at].replace(a, b)}
        for what, frames in {
            "a row with two texts": swap(3, "Opus 5.5               For complex work and everyday tasks", "Opus 5.4               For complex work and everyday tasks"),
            "a number left out": {k: v.replace("    3.  Fable 5.2 ", "    4.  Fable 5.2 ").replace("❯ 3.  Fable", "❯ 4.  Fable") for k, v in real.items()},
            "another count": swap(1, "↓ 4 more", "↓ 5 more"), "an unknown line": swap(1, "↓ 4 more", "↓ 4 more\n    Not all are in your plan"),
            "an unknown line under a row": swap(2, "    ↓ 4 more", "       Opus is not included\n    ↓ 4 more"),
            "an unknown last row": swap("more", "▸   More models", "▸   Paid models"),
            "another version by its id": {k: v.replace("(claude-sonnet-5-6)", "(claude-sonnet-5-7)") for k, v in real.items()},
            "other words by its id": {k: v.replace("Efficient for routine tasks", "Efficient for some tasks") for k, v in real.items()},
        }.items():
            with self.subTest(what):
                self.frames, self.at, self.open, self.keys, self.queue = frames, 6, True, [], []
                got = self.read()
                self.assertIsNone(got["rows"])
                self.assertTrue(got["why"])
                self.assertEqual((self.open, set(self.keys) <= {"Down", "Escape"}), (False, True), "closed all the same")
        self.frames, self.at, self.open, self.keys = real, 6, True, []
        with mock.patch.object(self, "shown", lambda: real[self.at] + "\n" * len(self.keys) if self.open else KEPT):
            self.assertIn("changed", self.read()["why"], "another window size meanwhile")

    def test_an_unknown_line_anywhere_in_any_real_look_makes_the_menu_unclear(self):
        for at, menu in self.frames.items():
            lines = menu.rstrip("\n").split("\n")
            for i in range(1, len(lines) + 1):
                for indent in (0, 2, 6, 10):
                    for words in ("The included plan allowance is exhausted.", "Opus 5.5 is not in your plan", "↑ 2 more", "↓ 9 more"):
                        frame = runtime_models.menu_frame("\n".join([*lines[:i], " " * indent + words, *lines[i:]]) + "\n")
                        self.assertTrue(frame is None or frame["unknown"] or frame["total"] != 7, (at, i, indent, words))

    def test_a_slow_menu_gets_no_key_that_chooses_and_none_that_stays_in_the_box(self):
        self.lag = 5
        got = self.read()
        self.assertEqual((got["kept"], len(got["rows"]), self.box), (True, 6, ""), "slow, and still whole")
        self.assertEqual(set(self.keys), {"Down", "Escape"})
        # The person closes the menu while a Down is on its way: it lands in the empty box, where it does nothing.
        self.at, self.open, self.lag, self.keys = 6, True, 3, []
        real_press = self.press

        def press(key):
            real_press(key)
            self.open = False
        got = self.read(press)
        self.look(), self.look(), self.look()
        self.assertEqual((got["rows"], self.keys, self.box), (None, ["Down"], ""), "and no Escape without a menu")

    def test_what_stands_under_the_rows_about_effort_is_known_word_for_word(self):
        medium = "◐ Medium effort (default) ←/→ to adjust"
        note = "\n  May use excessive tokens resulting in long response times or overthinking.\n  Use sparingly for the hardest tasks."
        for said, known in {"○ Low effort ←/→ to adjust": 1, "● High effort (default) ←/→ to adjust": 1, "◉ xHigh effort ←/→ to adjust": 1,
                            "◈ Max effort ←/→ to adjust" + note: 1, "○ Effort not supported for Haiku 4.5": 1,
                            "◈ Paid effort ←/→ to adjust": 0, "○ Effort not supported for your plan": 0, "Billed apart" + note: 0,
                            medium + "\n  Uses credits": 0}.items():
            for at in (3, 6):
                self.assertIn(medium, self.frames[at])
                self.assertEqual(not runtime_models.menu_frame(self.frames[at].replace(medium, said))["unknown"], bool(known), said)
        # It changes with the marked row, as in a real session, and that is no change of the menu.
        self.frames[5] = self.frames[5].replace(medium, "◉ xHigh effort (default) ←/→ to adjust")
        self.assertEqual(len(self.read()["rows"]), 6)

    def test_a_price_that_changes_on_the_last_key_is_seen_before_the_switch(self):
        """The chosen row is out of view then: three of seven are shown at once."""
        real = dict(self.frames)
        for what, words in {"paid": "For complex work · Uses extra usage", "unknown": "For complex work, at a price"}.items():
            with self.subTest(what):
                self.assertIn("2.  Opus 5.5               For complex work and everyday tasks", real[2])
                later = {k: v.replace("2.  Opus 5.5               For complex work and everyday tasks", "2.  Opus 5.5               " + words)
                         for k, v in real.items()}
                self.frames, self.at, self.open, self.keys = dict(real), 6, True, []

                def press(key):
                    if key == "Down" and self.keys.count("Down") == 6:
                        self.frames = later
                    self.press(key)
                self.assertEqual(len(self.read(press)["rows"] or {}), 6, "one round alone does not see it")
                self.frames, self.at, self.open, self.keys = dict(real), 6, True, []
                run, memo = Runner(), {}
                for _ in range(4):
                    did = self.one(memo, run, pane=self.look() if memo.get("asked_at") else "", press=press)
                self.assertEqual((run.switches, memo["settled"], self.open), ([], False, False), did)
                self.assertTrue(memo["note"].startswith(las.UNREAD), memo["note"])
                las._write(self.ws, "sutando-core", None, 1000.0)

    def test_a_choice_made_by_the_person_meanwhile_stands(self):
        run, memo = Runner(), {}
        self.assertEqual(self.one(memo, run, pane=""), las.ASKED)
        chosen = KEPT.replace("Kept model as Fable 5.2", "Set model to Haiku 5.5 and saved as your default for new sessions")
        self.assertEqual(self.one(memo, run, pane=self.shown(), look=lambda: chosen), las.NONE)
        self.assertEqual((memo["note"], run.switches), (las.PICKED, []))
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1001.0))
        silent = self.read.__func__
        self.open = True
        with mock.patch.object(self, "shown", lambda: self.frames[self.at] if self.open else "❯ \n"):
            self.assertIn("no word that the model was kept", silent(self)["why"])

    def test_the_menu_is_marked_as_ours_while_it_is_read_and_a_card_waits_for_nobody(self):
        import self_opened_gate as gate
        state, run, memo = str(self.ws / "state"), Runner(), {}
        self.assertEqual(self.one(memo, run, pane=""), las.ASKED)
        rec = gate.load(state, "sutando-core")
        now = rec["opened_at"]
        for kind, at, quiet in (("selection", now + 3, True), ("unknown", now + 3, True), ("selection", now + model_menu.OPEN_S + 1, False),
                                ("login", now + 3, False), ("usage-limit", now + 3, False)):
            self.assertEqual(gate.attended(rec, session="sutando-core", kind=kind, now=at), quiet, (kind, at))
        self.assertFalse(gate.attended(rec, session="another", kind="selection", now=now))
        self.assertFalse(gate.attended({**rec, "attended_s": None}, session="sutando-core", kind="selection", now=now + 1))
        self.assertFalse(gate.attended({**rec, "attended_s": "x"}, session="sutando-core", kind="selection", now=now + 1))
        self.assertEqual(self.one(memo, run, pane=self.shown()), las.READ)
        self.assertIsNone(gate.load(state, "sutando-core"), "cleared once it is closed")
        for bad, ours in ((Runner(ask=5), False), (Runner(ask=9), False), (Runner(ask=125), True)):
            self.one({}, bad, pane="")
            self.assertEqual(gate.load(state, "sutando-core") is not None, ours, "never opened, or nobody knows")
            las._write(self.ws, "sutando-core", None, 1000.0)
        memo = {}
        self.assertEqual(self.one(memo, run, pane=""), las.ASKED)
        with self.assertRaises(RuntimeError):
            self.one(memo, run, pane=self.frames[6], look=mock.Mock(side_effect=RuntimeError("boom")))
        self.assertIsNone(gate.load(state, "sutando-core"), "after an error too")

    def test_the_reading_by_hand(self):
        import contextlib
        import io
        import self_opened_gate as gate
        (self.ws / "state").mkdir()
        typed, marked = [], []

        def run(argv, **k):
            if argv[1].endswith("tmux-pane-keys.sh"):
                self.assertEqual(argv[argv.index("--fence-keys") + 1], runtime_models.menu_fence(self.shown()), "tmux itself looks before it sends")
                self.press(argv[-1])
                return subprocess.CompletedProcess(argv, 0)
            if argv[0] == "tmux":
                return subprocess.CompletedProcess(argv, 0, stdout=(self.look() if self.open or typed else IDLE))
            if argv[1].endswith("tmux-send-line.sh"):
                typed.append(argv[3])
                marked.append(gate.load(str(self.ws / "state"), "s") is not None)
                self.open = not self.refuse
                return subprocess.CompletedProcess(argv, 5 if self.refuse else 0, stdout="", stderr="pending text")
            return Runner(choices="claude-opus-5-6=Opus 5.6;sonnet=Sonnet;haiku=Haiku")(argv, **k)

        def go(ws=self.ws):
            said = io.StringIO()
            with contextlib.redirect_stdout(said), \
                    mock.patch.object(las, "press_in_menu", lambda so, se, key: las_press(so, se, key, run=run)):
                code = las.read_menu_by_hand("/s", "s", ws, run, sleep=lambda s: None)
            return code, said.getvalue()
        las_press = las.press_in_menu
        self.open, self.refuse = False, False
        code, said = go()
        self.assertEqual((code, typed, marked, self.open), (0, ["/model"], [True], False), said)
        self.assertIn("6. Sonnet 5.6 ✔ Efficient for routine tasks (claude-sonnet-5-6)  [known, never picked by itself]", said)
        self.assertIn("menu closed: yes; Claude Code says: Kept model as Fable 5.2", said)
        self.assertIn("free: Default (Opus 5.5), Opus 5.5, Fable 5.2, Sonnet 5.5, Haiku 5.5\na Fable limit would take: Opus 5.5; an Opus "
                      "limit: Sonnet 5.5", said)
        self.assertIsNone(gate.load(str(self.ws / "state"), "s"))
        self.at, self.frames = 6, {k: v.replace("Fastest for", "Swiftest for") for k, v in self.frames.items()}
        code, said = go()
        self.assertEqual((code, "nothing counts as free: Haiku 5.5 Swiftest for quick answers" in said), (1, True), said)
        self.refuse, self.open = True, False
        self.assertEqual(go(), (2, "nothing opened: pending text\n"))
        self.assertIsNone(gate.load(str(self.ws / "state"), "s"))
        self.assertEqual(go(self.ws / "none")[0], 2)
        with mock.patch.object(self, "shown", lambda: "✳ Working… (3s · esc to interrupt)"):
            self.assertEqual(go(), (2, "the session is working: nothing opened\n"))
        self.assertFalse(las.press_in_menu("/s", "s", "Down", run=mock.Mock(side_effect=OSError())))
        never = mock.Mock(side_effect=AssertionError("no key"))
        for key in ("Enter", "Left", "Right", "Up", "1"):
            with self.assertRaises(ValueError):
                las.press_in_menu("/s", "s", key, run=never)


OLD_MENU = PICKER.rstrip("\n") + "\n\n"
WORKING = "✳ Working… (3s · esc to interrupt)\n"


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealTmux(unittest.TestCase):
    """press_in_menu against real tmux panes that write down every byte they are sent."""

    def setUp(self):
        td = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(td.cleanup)
        self.dir, self.sock = Path(td.name), td.name + "/s"
        self.addCleanup(self.tmux, "kill-server")

    def tmux(self, *argv):
        return subprocess.run(["tmux", "-u", "-S", self.sock, *argv], capture_output=True, text=True, timeout=20).stdout

    def pane(self, name, screen, width=120, height=40):
        """Draws `screen`, and draws again whatever `<name>.next` holds once it is there."""
        (self.dir / name).write_text(screen)
        code = ("import os, select, sys, tty\nd, n = sys.argv[1:]\ntty.setraw(0)\ndrawn = None\nkeys = open(d + '/' + n + '.keys', 'wb', 0)\n"
                "while True:\n    p = d + '/' + n + '.next'\n    now = open(p if os.path.exists(p) else d + '/' + n).read()\n"
                "    if now != drawn:\n        sys.stdout.write('\\x1b[H\\x1b[2J' + now.rstrip('\\n').replace('\\n', '\\r\\n')); sys.stdout.flush(); drawn = now\n"
                "    if select.select([0], [], [], 0.05)[0]:\n        keys.write(os.read(0, 100))\n")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", name, "-x", str(width), "-y", str(height),
                  shlex.join([sys.executable, "-c", code, str(self.dir), name]))
        self.until(lambda: screen.split()[-1:] == (seen := self.tmux("capture-pane", "-p", "-t", f"={name}:").split())[-1:]
                   and screen.split()[-len(seen):] == seen)

    def until(self, true):
        end = time.time() + 15
        while not true():
            self.assertLess(time.time(), end, self.tmux("capture-pane", "-p"))
            time.sleep(0.05)

    def keys(self, name):
        time.sleep(0.2)
        return (self.dir / f"{name}.keys").read_bytes()

    def test_a_key_goes_only_to_the_open_menu(self):
        self.pane("menu", "❯ hello\n\n" + PICKER)
        self.assertTrue(las.press_in_menu(self.sock, "menu", "Down"))
        self.assertTrue(las.press_in_menu(self.sock, "menu", "Escape"))
        self.assertIn(self.keys("menu"), (b"\x1b[B\x1b", b"\x1bOB\x1b"))

    def test_an_old_menu_in_the_transcript_lets_no_key_through(self):
        title = "❯ /model\n\n   Select model\n  Select model\n\n"
        for name, screen in {"title-box": title + BOX, "title-working": title + WORKING + BOX, "title-bare": title + WORKING,
                             "whole-box": OLD_MENU + BOX, "whole-working": OLD_MENU + WORKING + BOX, "whole-bare": OLD_MENU + WORKING,
                             "two-menus": OLD_MENU + PICKER}.items():
            with self.subTest(name):
                self.pane(name, screen, height=60)
                self.assertEqual([las.press_in_menu(self.sock, name, k, sleep=lambda s: None) for k in ("Down", "Escape")], [False] * 2)
                self.assertEqual(self.keys(name), b"")

    def test_a_menu_that_closes_after_the_look_gets_no_key(self):
        """The screen changes between the look and the send: tmux's own check holds the key back."""
        for name, after in {"to-box": OLD_MENU + BOX, "to-work": "  Select model\n" + WORKING + BOX}.items():
            with self.subTest(name):
                self.pane(name, "❯ hello\n\n" + PICKER)

                def run(argv, **k):
                    if argv[1].endswith("tmux-pane-keys.sh"):
                        (self.dir / f"{name}.next").write_text(after)
                        self.until(lambda: after.split() == self.tmux("capture-pane", "-p", "-t", f"={name}:").split())
                    return subprocess.run(argv, **k)
                self.assertFalse(las.press_in_menu(self.sock, name, "Escape", run=run, sleep=lambda s: None))
                self.assertEqual(self.keys(name), b"")

    def test_an_old_answer_that_a_taller_window_brings_back_confirms_nothing(self):
        """Two old answers end the transcript; the low window shows the last one, and grows while the menu closes."""
        old = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n\n"
        for name, size in {"taller": ("-y", "30"), "wider": ("-x", "100", "-y", "30"), "same": ()}.items():
            with self.subTest(name):
                self.pane(name, "❯ hello\n" * 9 + old * 2 + BOX.rstrip("\n"), 80, 6)
                look = lambda: self.tmux("capture-pane", "-p", "-t", f"={name}:")  # noqa: E731, B023
                before = look()
                self.assertEqual(before.count("Kept model"), 1, before)
                if size:
                    self.tmux("resize-window", "-t", f"={name}:", *size)
                    self.until(lambda: look().count("Kept model") == 2)  # noqa: B023
                self.assertEqual(model_menu.answer(look(), before), "", look())
                got = model_menu.read(look, lambda key: self.fail("no key"), before, sleep=lambda s: None)
                self.assertEqual((got["rows"], got["kept"], got["closed"]), (None, False, None))

    def test_tmux_recognizes_every_menu_captured(self):
        shapes = [(p, int(p.stem.split("-")[-2]), 60) for p in sorted(MENUS.glob("*-columns.txt"))]
        shapes += [(p, 80, 24) for p in sorted(MENUS.glob("*-80x24/at-*.txt"))]
        self.assertGreaterEqual(len(shapes), 17)
        for n, (path, width, height) in enumerate(shapes):
            with self.subTest(path.name):
                self.pane(f"m{n}", path.read_text(), width, height)
                fence = runtime_models.menu_fence(self.tmux("capture-pane", "-p", "-t", f"=m{n}:"))
                self.assertEqual(self.tmux("display-message", "-p", "-t", f"=m{n}:", fence).strip(), "1", fence)


class Answer(unittest.TestCase):
    """What Claude Code says under `/model` counts only under the one just typed."""

    old = "❯ hello\n❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n\n"

    def read(self, before, after, menu=PICKER):
        """The reading of a menu that Escape closes, with `after` on the screen from then on."""
        keys, t = [], [0.0]
        before, after = before and full(before), full(after)
        got = model_menu.read(lambda: after if "Escape" in keys else marked(menu, keys.count("Down")), keys.append, before,
                              lambda s: t.__setitem__(0, t[0] + s), lambda: t[0])
        return got, keys

    def test_an_old_answer_confirms_nothing(self):
        later = self.old + "❯ go on\n⏺ Done.\n"
        for before, after in ((self.old + BOX, self.old + BOX), (self.old + BOX, self.old + WORKING + BOX), (later + BOX, later + BOX),
                              (later + BOX, later + WORKING + BOX), (BOX, later + BOX), (self.old + BOX, self.old + "❯ /model\n" + BOX),
                              ("", self.old + BOX), (None, self.old + BOX)):
            got, keys = self.read(before, after)
            self.assertEqual((got["rows"], got["kept"], got["said"], got["closed"]), (None, False, "", None), (before, after))
            self.assertIn("not sure that the menu closed", got["why"])
            self.assertEqual(keys, ROUND, "and nothing more is pressed at a screen without the menu")

    def test_an_old_answer_brought_back_by_a_lower_input_area_confirms_nothing(self):
        """The window stays as it is; only a line under the transcript goes, and one more line of it comes into view."""
        for text in (self.old * 3, "❯ hello\n" + self.old, "❯ hello\n\n" + self.old.rstrip("\n") + "\n"):
            for height, gone, notice in itertools.product(range(5, 22), range(1, 6), ("", " " * 20 + "a notice", "  a notice")):
                before = "\n".join((text + (notice + "\n") * gone + BOX).splitlines()[-height:])
                after = "\n".join((text + BOX).splitlines()[-height:])
                self.assertEqual(model_menu.answer(after, before), "", (height, gone, before, after))

    def test_a_new_one_does(self):
        new = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n\n"
        for before in ("⏺ Hi.\n" + BOX, self.old + BOX, self.old + "❯ go on\n⏺ Done.\n" + BOX):
            got, _ = self.read(before, before[:-len(BOX)] + new + BOX)
            self.assertEqual((len(got["rows"]), got["kept"], got["closed"]), (5, True, True), before)
        for before in (BOX, "  the end of something\n" + BOX, self.old[8:] + BOX, "\n" + self.old[8:] * 3 + BOX):
            self.assertEqual(model_menu.answer(before[:-len(BOX)] + new + BOX, before), "", "no line of the conversation was in view")
        self.assertEqual(model_menu.answer(new + BOX, self.old + "❯ go on\n⏺ Done.\n" + BOX), "", "or none is any more")
        said = model_menu.answer("❯ x\n\n❯ /model\n  ⎿ \u00a0Set model to Opus 5.5 and saved as your default for\n     new sessions\n" + BOX, "❯ x\n\n\n" + BOX)
        self.assertEqual(said, "Set model to Opus 5.5 and saved as your default for new sessions")

    LIVE = (REPO / "tests/fixtures/pane-claude-titled-box-at-limit.txt").read_text()

    def live(self, said="", top=None):
        """The captured screen with `said` at the end of its transcript, over a box whose top rule is its title."""
        title = next(ln for ln in self.LIVE.splitlines() if ln.startswith(" Prompt"))
        note = next(ln for ln in self.LIVE.splitlines() if "Update installed" in ln)
        return full(self.LIVE.replace(note, "\n" + said + note).replace(title, top or title))

    ANSWER = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n\n"
    QUEUED = "› Prompt from the task-watch plugin\n❯ TASK_FILE: task-d4.txt\n"

    def test_the_answer_is_found_over_a_box_whose_top_rule_is_the_sessions_title(self):
        for top in (None, "─" * 80, "── a title ─"):
            self.assertEqual(model_menu.answer(self.live(self.ANSWER, top), self.live(top=top)), "Kept model as Fable 5.2", top)
            self.assertEqual(model_menu.answer(self.live(top=top), self.live(top=top)), "", top)
        self.assertEqual(las._last_typed(self.live(self.ANSWER)), ("/model", False), "not what stands in the box")

    def test_a_queued_turn_that_starts_under_the_answer_does_not_hide_it(self):
        for command in ("❯ /fast\n  ⎿  Fast mode ON\n", "❯ /fast\n  ⎿  Fast mode ON\n\n" + self.QUEUED):
            self.assertEqual(model_menu.answer(self.live(self.ANSWER + command), self.live()), "", "the list was read before that command")
        for rest in ("", "  ⎿  You've hit your Fable limit\n\n", "\n✻ Pondering… (0s)\n", "⏺ Hi.\n❯ more\n"):
            got, keys = self.read(self.live(), self.live(self.ANSWER + self.QUEUED + rest))
            self.assertEqual((len(got["rows"]), got["kept"], keys), (5, True, ROUND), rest)
        # The same words above an old /model and at the end: what was typed since was there before, so nothing is new.
        old = "⏺ Done.\n" + self.ANSWER + "❯ go on\n⏺ Done.\n"
        self.assertEqual(model_menu.answer(old + BOX, old + BOX), "")
        self.assertEqual(model_menu.answer(old + "❯ and on\n" + BOX, old + BOX), "")

    def test_a_session_that_works_again_is_left_on_its_model(self):
        """Answered since, however it came about: no second look, no switch, no word, and nothing counted against the next limit."""
        odd, worked = PICKER.replace("Fastest for", "Swiftest for"), self.QUEUED + "⏺ Done, all of it.\n\n✻ Worked for 5s\n\n"
        refused = self.QUEUED + "  ⎿  You've hit your Fable limit · resets Jan 3 at 1am\n\n"
        for menu, later, newer, stops in ((odd, 40, worked, True), (odd, 600, worked, True), (PICKER, 1, worked, True),
                                          (odd, 40, worked + "❯ /cost\n  ⎿  $1\n\n", True), (odd, 40, worked + refused, False),
                                          (PICKER, 1, refused, False), (odd, 40, "", False)):
            with self.subTest(read=menu is PICKER, later=later, newer=newer[-60:]):
                base, run, memo = Base(), Runner(), {}
                base.setUp()
                self.addCleanup(base.doCleanups)
                after = self.live(self.ANSWER + newer)
                self.assertEqual(base.one(memo, run, look=lambda: self.live()), las.ASKED)
                look = lambda: after if base.shut else marked(menu, base.steps)  # noqa: E731
                self.assertEqual(base.one(memo, run, pane=menu, look=look), las.READ)
                did = base.one(memo, run, prompt=None, pane=after, now=1000.0 + later, look=lambda: after)
                if stops:
                    self.assertEqual((did, memo["settled"], len(run.asked), run.switches, base.lines()), (las.NONE, True, 1, [], []))
                    self.assertIsNone(las.spent(base.ws, "sutando-core", 1000.0 + later))
                else:
                    self.assertIn(did, (las.ASKED, las.SWITCHED))
        # A turn that was on the screen from the start, its limit told only under the box, is not work done since.
        base, run, memo = Base(), Runner(), {}
        base.setUp()
        self.addCleanup(base.doCleanups)
        stood = full("❯ go on\n⏺ I stop here.\n\n" + BOX)
        self.assertEqual([base.one(memo, run, look=lambda: stood), base.one(memo, run, pane=odd, look=lambda: KEPT if base.shut else marked(odd, base.steps)),
                          base.one(memo, run, pane=stood, now=1040.0)], [las.ASKED, las.READ, las.ASKED])

    def test_an_unread_menu_is_read_again_later_and_the_switch_still_happens(self):
        base = Base()
        base.setUp()
        self.addCleanup(base.doCleanups)
        run, memo = Runner(), {}
        odd = PICKER.replace("Fastest for", "Swiftest for")
        self.assertEqual([base.one(memo, run), base.one(memo, run, pane=odd)], [las.ASKED, las.READ])
        self.assertEqual((las.spent(base.ws, "sutando-core", 1001.0)["result"], base.lines()), (las.HELD, []), "nothing was switched: not spent, not told")
        self.assertEqual(base.one(memo, run, now=1001.0), las.WAITS, "no card while it is still trying")
        self.assertEqual(base.step(memo, run, now=1000.0 + las.RETRY_S), las.SWITCHED)
        # A monitor that starts anew goes on counting; an account change starts the count over.
        las._write(base.ws, "sutando-core", {"at": 1000.0, "from": "Fable", "result": las.HELD, "tries": las.TRIES - 1}, 1000.0)
        run, memo = Runner(), {}
        self.assertEqual([base.one(memo, run), base.one(memo, run, pane=odd)], [las.ASKED, las.READ])
        self.assertTrue(memo["settled"])
        self.assertEqual(sum("The session waits for you." in p.read_text() for p in base.lines()), 1)
        self.assertEqual(base.one({}, run, now=1100.0), las.SPENT)
        with mock.patch.object(las, "account_change", return_value={"since": 1050.0}):
            self.assertEqual(base.one({}, run, now=1100.0), las.ASKED)

    def test_an_old_menu_and_answer_never_switch_a_session(self):
        """The whole step, in a session that went on working instead of opening the menu."""
        base = Base()
        base.setUp()
        self.addCleanup(base.doCleanups)
        stale = OLD_MENU + self.old
        for screen in (stale + BOX, stale + WORKING + BOX):
            run, memo = Runner(), {}
            self.assertEqual(base.one(memo, run, look=lambda: screen), las.ASKED)
            for now in (1001.0, 1000.0 + las.READ_S):
                did = base.one(memo, run, pane=screen, now=now, look=lambda: screen)
            self.assertEqual((did, base.keys, run.switches), (las.READ, [], []))
            las._write(base.ws, "sutando-core", None, 1000.0)

    def test_a_busy_key_sender_is_asked_again_a_few_times(self):
        for codes, want in (([75, 75, 0], True), ([1, 75, 0], True), ([75] * 9, False), ([125], False)):
            left = list(codes)

            def run(argv, **k):
                if argv[0] == "tmux":
                    return subprocess.CompletedProcess(argv, 0, stdout=PICKER)
                return subprocess.CompletedProcess(argv, left.pop(0))
            self.assertEqual(las.press_in_menu("/s", "s", "Down", run=run, sleep=lambda s: None), want, codes)
            self.assertEqual(len(codes) - len(left), min(len(codes), las.PRESS_LOOKS), codes)

    def test_a_menu_still_open_behind_broken_looks_is_never_called_closed(self):
        broken = PICKER.rsplit("  ↑/↓ to navigate", 1)[0]
        keys, t = [], [0.0]

        def look():
            return marked(broken if keys[-1:] == ["Escape"] else PICKER, keys.count("Down"))
        got = model_menu.read(look, keys.append, IDLE, lambda s: t.__setitem__(0, t[0] + s), lambda: t[0])
        self.assertEqual((got["rows"], got["closed"]), (None, None))


class StatusBand(unittest.TestCase):
    """Our own status band stands at column 0 between the transcript and the input box (claude-observer)."""

    LABELED = "─" * 30 + " <session name> ─\n❯ \n" + "─" * 40 + "\n"
    NOTE = " " * 40 + "✔ Update installed · /restart to apply\n"

    def band(self, text):
        return text + " " * (76 - len(text)) + "[-]\n"

    def test_the_answer_is_found_above_the_band(self):
        new = "❯ /model\n  ⎿  Kept model as Sonnet 5.6\n"
        for now, then in (("Sutando: idle", "Sutando: idle"), ("Sutando: idle", "Sutando: thinking"),
                          ("Sutando: usage limit reached", "Sutando: using a tool"), ("Sutando: API unavailable", "Sutando: idle")):
            before = full("❯ hello\n" + self.band(then) + self.NOTE + self.LABELED)
            after = full("❯ hello\n" + new + self.band(now) + self.NOTE + self.LABELED)
            self.assertEqual(model_menu.answer(after, before), "Kept model as Sonnet 5.6", (now, then))

    def test_any_other_line_at_column_0_is_still_not_understood(self):
        new = "❯ /model\n  ⎿  Kept model as Sonnet 5.6\n"
        before = full("❯ hello\n" + self.band("Sutando: idle") + self.LABELED)
        for other in ("Sutando: idle", "Sutando thinking     [-]", "Sutando: idle  [-] more", "⏺ Sutando: idle      [-]", "Done."):
            self.assertEqual(model_menu.answer(full("❯ hello\n" + new + other + "\n" + self.LABELED), before), "", other)

    def test_the_band_is_one_description_for_both_readers(self):
        import observer_band
        import pool_supervise
        self.assertIs(pool_supervise.SESSION_STATUS_ROW, observer_band.BAND_ROW)


class LateNote(unittest.TestCase):
    """A note about the marked row that is drawn a while after the mark."""

    def read(self, noted, late, drawn=None):
        t, moved, keys = [0.0], [0.0], []

        def press(key):
            keys.append(key)
            moved[0] = t[0]

        def look():
            if "Escape" in keys:
                return KEPT
            menu = marked(PICKER, keys.count("Down"))
            if drawn:
                return drawn(menu, t[0])
            due = runtime_models.menu_frame(menu)["at"] == noted and t[0] - moved[0] >= late
            return menu.replace("◐ Medium effort (default) ←/→ to adjust", "Uses extra usage") if due else menu
        with mock.patch.multiple(model_menu, LOOK_S=0.15, SETTLE_S=0.3, STEP_S=3.0, CLOSE_S=3.0):
            return model_menu.read(look, press, IDLE, lambda s: t.__setitem__(0, t[0] + s), lambda: t[0]), keys

    def test_it_is_seen_on_every_row(self):
        for noted in range(1, 6):
            for late in (0.0, 0.05, 0.1, 0.2, 0.29):
                got, keys = self.read(noted, late)
                self.assertEqual((got["rows"], got["why"], keys[-1]), (None, "Uses extra usage", "Escape"), (noted, late))
        self.assertEqual(len(self.read(None, 0.0)[0]["rows"]), 5)

    def test_a_menu_that_never_settles_is_not_known(self):
        turn = [0]

        def drawn(menu, _):
            turn[0] += 1
            return menu.replace("Haiku 5.5 ·", "Haiku 4.5 ·") if turn[0] % 2 else menu
        got, _ = self.read(None, 0.0, drawn)
        self.assertEqual((got["rows"], got["closed"]), (None, True))
        self.assertEqual(got["why"], "the menu kept changing")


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


class AccountChange(Base):
    """A usage limit and a change of the account it was hit on, in either order: real sign-in, launch and continue records."""

    SEAT = "sutando-worker-x"
    LIMIT = "❯ go on\n  ⎿ \u00a0You've hit your Opus limit · resets 9pm\n\n"

    def setUp(self):
        super().setUp()
        import core_limit_hold
        self.clh, self.t = core_limit_hold, 1_000_000.0
        self.ran, self.clock_off = self.t - 9000, 0.0       # the monitor's own running time, and how far the wall clock is off it
        running = mock.patch.object(core_limit_hold, "_monotonic", lambda: self.ran)
        running.start()
        self.addCleanup(running.stop)
        self.folder = self.ws / "claude"
        self.folder.mkdir()
        self.sign_in("a")
        self.clh.record_launch_account(self.ws, self.clh.account_fingerprint(str(self.folder)), self.t - 9000, self.SEAT, str(self.folder))
        self.clh.observe_session_switch(self.ws, self.SEAT, self.t - 9000)
        self.memo, self.run = {}, Runner()
        self.screen = self.LIMIT + BOX

    def sign_in(self, who, seen_at=None):
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": f"uuid-{who}", "emailAddress": f"{who}@example.test", "organizationUuid": f"org-{who}"}}))
        if seen_at is not None:
            self.clh.observe_session_switch(self.ws, self.SEAT, seen_at)

    def continued(self, at, state="sent", **more):
        switch = self.clh.observe_session_switch(self.ws, self.SEAT, at)
        self.clh.write_status(self.clh._seat_file(self.clh.SEAT_CONTINUE_FILE, self.SEAT),
                              {"key": switch["key"], "at": at, "state": state, **more}, workspace=self.ws)

    def tick(self, at, pane=None, state="blocked-human", moving=False, look=None):
        """One tick of the monitor's own step for the worker."""
        self.ran, at = at, at + self.clock_off
        def press(key):
            self.keys.append(key)
            self.shut, self.steps = self.shut or key == "Escape", self.steps + (key == "Down")
            return True
        if not self.memo.get("asked_at"):
            self.shut, self.steps = False, 0
        step = lambda memo, *a, **k: las.step(memo, *a, run=self.run, **k)  # noqa: E731
        with mock.patch.object(M, "session_model", lambda ws, seat: "claude-opus-5-6"):
            did, self.memo = M.auto_switch_step(
                self.memo, self.ws, "/s.sock", self.SEAT, "claude", "Worker one", state, "usage-limit" if state == "blocked-human" else None,
                "You've hit your Opus limit · resets 9pm" if state == "blocked-human" else None, at, step=step, send=self.keys.append,
                pane=self.screen if pane is None else pane, press=press, moving=moving,
                look=look or (lambda: KEPT if self.shut else marked(pane, self.steps) or IDLE))
        return did

    def quiet(self):
        self.assertEqual((self.lines(), self.run.switches), ([], []))

    def goes_the_normal_way(self, at):
        self.assertEqual(self.tick(at), las.ASKED)
        self.assertEqual(self.tick(at + 1, PICKER, state="running"), las.READ)
        self.assertEqual(self.tick(at + 2, state="idle-ready"), las.SWITCHED)

    def test_the_account_first_then_the_limit_still_on_screen(self):
        """As it happened: switched, seconds later the monitor looks at the old limit, and continue is on its way."""
        self.sign_in("b", self.t)
        for at in (4, 5, 60, 119):
            self.assertEqual(self.tick(self.t + at), las.WAITS, at)
        self.continued(self.t + 119)
        for at in (120, 180, 238):
            self.assertEqual(self.tick(self.t + at), las.WAITS, at)
        self.assertEqual(M.auto_switch_outcome(las.WAITS, 5.0), (None, True), "and no card and no notice for it either")
        self.assertEqual((self.run.asked, self.keys), ([], []), "no menu is opened either")
        self.quiet()
        self.goes_the_normal_way(self.t + 240)      # still at a limit two minutes after its continue: the new account's

    def test_a_change_nobody_recorded_yet_counts(self):
        self.sign_in("b")
        self.assertEqual((self.tick(self.t), self.run.asked), (las.WAITS, []))
        (self.folder / ".credentials.json").write_text("{}")
        self.assertIsNone(self.tick(self.t), "its restart for the new sign-in is not held up")

    def unrecorded(self, *ticks, who=None):
        """What each tick did at these seconds, the sign-in being `who` from the first on and never put on record."""
        if who:
            self.sign_in(who)
        return [self.tick(self.t + at) for at in ticks]

    def test_a_change_that_is_never_recorded_is_quiet_for_two_minutes_and_not_for_good(self):
        """Whether its record cannot be written or nobody writes it: the usual card, then the usual switch follow."""
        self.assertEqual(self.unrecorded(0, 60, 119, who="b"), [las.WAITS] * 3)
        self.assertEqual(self.unrecorded(120, 600, 1799), [None] * 3, "no action and no hold: the card follows")
        self.assertEqual(M.auto_switch_outcome(None, 5.0), (None, False))
        self.quiet()
        self.assertEqual(self.unrecorded(1801), [las.ASKED])
        for later in (3 * 3600, 30 * 3600):
            change = self.change(self.t + later)
            self.assertEqual((change["quiet"], change["waits"]), (False, False), "it never starts again")

    def change(self, at):
        self.ran = at
        return self.clh.account_change(self.ws, self.SEAT, at + self.clock_off)

    def test_a_clock_that_is_set_neither_prolongs_nor_ends_the_quiet_time(self):
        for off in (-3600.0, 3600.0, -86400.0):
            for recorded in (True, False):
                with self.subTest(off=off, recorded=recorded):
                    self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                    self.setUpHere()
                    self.clock_off = 0.0
                    self.sign_in("b", self.t if recorded else None)
                    self.assertEqual(self.unrecorded(0, 30), [las.WAITS] * 2)
                    self.clock_off = off
                    self.assertEqual(self.unrecorded(31, 119, 120), [las.WAITS, las.WAITS, None], "two minutes, whatever the clock says")
                    self.assertEqual(self.unrecorded(1799, 1801), [None, las.ASKED], "and half an hour for the model")

    def test_a_change_dated_in_the_future_counts_as_now(self):
        self.sign_in("b", self.t + 7200)        # recorded before the clock was set back
        self.assertEqual(self.unrecorded(0, 119, 120, 900), [las.WAITS, las.WAITS, None, None])
        self.memo = {}
        self.clh._AGES.clear()                  # a restarted monitor: two minutes more at most
        self.assertEqual(self.unrecorded(1000, 1119, 1120), [las.WAITS, las.WAITS, None])

    def test_a_restarted_monitor_does_not_start_the_two_minutes_again(self):
        def restart():
            self.memo = {}
            self.clh._UNRECORDED.clear()
            self.clh._AGES.clear()
        self.assertEqual(self.unrecorded(0, 60, who="b"), [las.WAITS] * 2)
        restart()
        self.assertEqual(self.unrecorded(61, 119, 120), [las.WAITS, las.WAITS, None])
        # Where the time cannot be kept: counted in this process, and after a restart two minutes more, once.
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        self.setUpHere()
        with mock.patch.object(self.clh, "write_status", side_effect=OSError("disk full")):
            self.assertEqual(self.unrecorded(200, 319, 320, 900, who="c"), [las.WAITS, las.WAITS, None, None])
            restart()
            self.assertEqual(self.unrecorded(1000, 1119, 1120, 1500), [las.WAITS, las.WAITS, None, None])

    def test_another_change_starts_the_two_minutes_again_but_a_flapping_one_not_for_ever(self):
        self.assertEqual(self.unrecorded(0, 100, who="b"), [las.WAITS] * 2)
        self.assertEqual(self.unrecorded(110, 200, 229, 230, who="c"), [las.WAITS] * 3 + [None])
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        self.setUpHere()
        quiet = [at for at in range(0, 7200, 50) if self.unrecorded(at, who="bcda"[at // 50 % 4]) == [las.WAITS]]
        self.assertEqual((max(quiet), self.clh.UNRECORDED_QUIET_S), (500, 600.0), "ten minutes together, also with the recorded one in between")
        self.sign_in("a")
        self.memo = {}
        self.assertFalse(self.change(self.t + 9200))
        self.assertEqual(self.unrecorded(9300, 9419, 9420, who="b"), [las.WAITS, las.WAITS, None], "long after, a change is news again")

    def test_a_record_that_comes_late_takes_over_and_nothing_is_said_twice(self):
        self.assertEqual(self.unrecorded(0, 119, 120, who="b"), [las.WAITS, las.WAITS, None])
        self.clh.observe_session_switch(self.ws, self.SEAT, self.t + 300)
        self.assertEqual(self.unrecorded(301, 419), [None, None], "its two minutes were over: no second quiet over the card")
        self.continued(self.t + 430)
        self.assertEqual(self.unrecorded(431, 549), [las.WAITS] * 2, "the new account gets its moment to answer")
        self.goes_the_normal_way(self.t + 551)
        self.assertEqual(len(self.lines()), 1)
        # Recorded only after the switch: what was done and said for this limit is not done again.
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        self.setUpHere()
        self.assertEqual(self.unrecorded(0, who="b"), [las.WAITS])
        self.goes_the_normal_way(self.t + 1801)
        self.clh.observe_session_switch(self.ws, self.SEAT, self.t + 1900)
        self.memo = {}
        self.assertEqual(self.unrecorded(4000), [las.SPENT])
        self.assertEqual((len(self.lines()), len(self.run.switches)), (1, 1))

    def test_an_older_unrecorded_sight_of_an_account_says_nothing_about_a_later_change_to_it(self):
        self.assertEqual(self.unrecorded(0, who="b"), [las.WAITS])
        for at, who in ((60, "b"), (4000, "c"), (8000, "b")):
            self.sign_in(who, self.t + at)
        self.assertEqual(self.unrecorded(8001, 8119, 8121), [las.WAITS, las.WAITS, None])

    def worker_step(self, at, cards, text="You've hit your Opus limit · resets 9pm"):
        """What the worker's own monitor does at its limit once the automatic model switch had its say."""
        did = self.tick(at)
        wall = at + self.clock_off
        if did not in (None, las.WAITS):
            return did
        with mock.patch.object(self.clh, "seat_move_due", lambda ws, seat, now: "m1"), \
                mock.patch.object(self.clh, "hold_while_wedged", lambda *a, **k: object()), \
                mock.patch.object(self.clh, "restart_seat_on_account_change", lambda *a, **k: False), \
                mock.patch.object(self.clh, "handle_owner_actions", lambda *a, **k: []):
            limit = ("blocked-human", "usage-limit", text)
            M.limit_reply_step(self.ws, limit, limit, self.screen, "claude", now=wall, seat=self.SEAT, label="Worker one",
                               retry_cmd=["x"], account_cmd=["y"], hitl=cards)
        return did

    def test_a_worker_asks_nothing_in_the_two_minutes_and_then_names_the_right_reason(self):
        from hitl.manager import HitlManager, HitlStore, default_store
        def new():
            self.ws = Path(tempfile.mkdtemp(dir=self.ws))
            self.setUpHere()
            hitl = HitlManager(HitlStore(default_store(self.ws)))
            return hitl, lambda: [r.message for r in hitl.active()]
        cards, said = new()
        self.sign_in("b", self.t)
        self.continued(self.t + 5)
        for at in (6, 61, 70, 124):
            self.worker_step(self.t + at, cards)
            self.assertEqual(said(), [], at)
        self.assertEqual(self.worker_step(self.t + 126, cards), las.ASKED, "refused on the new account too")
        self.memo = {"settled": True}               # no model is free there
        self.worker_step(self.t + 127, cards)
        self.assertIn("the account it moved to is at its usage limit too", said()[0])
        self.assertNotIn("makes it go on", said()[0])
        cards, said = new()
        self.sign_in("b")                           # never recorded, no continue: nobody knows whose limit it is
        for at in (0, 61, 119):
            self.worker_step(self.t + at, cards)
            self.assertEqual(said(), [], at)
        self.worker_step(self.t + 121, cards)
        self.assertIn("which may be the previous account's", said()[0])
        self.assertEqual(len(said()), 1)

    def about_to_switch(self, during, rc=0):
        """The menu is read, and the account changes to b while the switch runs, before (rc 18) or after its key."""
        outer = self

        class Racing(Runner):
            def __call__(self, argv, **kw):
                if "--expect-account" in argv:
                    outer.expected = argv[argv.index("--expect-account") + 1]
                    if during:
                        outer.sign_in("b")
                return super().__call__(argv, **kw)
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        self.setUpHere()
        self.run, was = Racing(rc=rc), self.clh.signed_in(self.ws, self.SEAT)
        self.assertEqual([self.tick(self.t), self.tick(self.t + 1, PICKER, state="running")], [las.ASKED, las.READ])
        did = self.tick(self.t + 2, state="idle-ready")
        self.assertEqual((self.expected, len(self.expected) > 8), (was, True), "the account it began on goes with the switch")
        return did

    def test_an_account_that_changes_right_before_the_key_stops_the_switch_without_a_word(self):
        self.assertEqual(self.about_to_switch(True, rc=las.ACCOUNT_RC), las.MOVED, "continue is owed: its menu took the refusal off")
        self.assertEqual((self.lines(), las.spent(self.ws, self.SEAT, self.t + 3)), ([], None), "nothing told, nothing recorded")
        self.assertEqual(self.unrecorded(3, 121), [las.WAITS] * 2, "the new account gets its quiet time")
        self.assertEqual(len(self.run.switches), 1)

    def test_readings_that_differ_with_no_change_of_the_account_are_a_try_that_counts_and_the_owner_hears(self):
        """The script reads another sign-in than the monitor, for good: never repeated in silence."""
        self.assertEqual(self.about_to_switch(False, rc=las.ACCOUNT_RC), las.HELD)
        at = self.t + 2
        while len(self.run.switches) < 20 and at < self.t + 3600 and not self.lines():
            at += 5
            menu = self.memo.get("asked_at") and "rows" not in self.memo
            self.tick(at, PICKER if menu else None, state="running" if menu else "idle-ready")
        self.assertEqual((len(self.run.switches), len(self.lines())), (las.TRIES, 1))
        self.assertIn("the account it is signed in to could not be confirmed. The session waits for you.", self.lines()[0].read_text())
        self.assertLessEqual(at - self.t, 300, "within minutes")

    def retried(self, tries, until=300):
        """Ticks from the first refused switch until `tries` were made or the owner heard; the second it ended at."""
        at = 2
        while at < until and not self.lines() and len(self.run.switches) < tries:
            at += 3
            menu = self.memo.get("asked_at") and "rows" not in self.memo
            self.tick(self.t + at, PICKER if menu else None, state="running" if menu else "idle-ready")
        return at

    def test_the_tries_end_although_unreadable_moments_and_good_readings_alternate(self):
        self.about_to_switch(False, rc=las.ACCOUNT_RC)
        real, looks = self.clh.signed_in, []

        def now_and_then(ws, seat=None):
            looks.append(1)
            return "none" if len(looks) % 2 else real(ws, seat)
        with mock.patch.object(self.clh, "signed_in", now_and_then):
            self.assertLess(self.retried(99), 300)
        self.assertEqual((len(self.run.switches), len(self.lines())), (las.TRIES, 1))
        self.assertEqual(self.about_to_switch(False), las.SWITCHED)
        with mock.patch.object(self.clh, "signed_in", return_value="none"):
            self.assertFalse(las._another("a1", las.signed_in(self.ws, self.SEAT, "x")), "and an unread account is not told as a changed one")

    def test_an_account_file_unreadable_for_one_moment_costs_one_try_and_no_more(self):
        """Whether the script or the monitor met the moment, before the switch or right after it was refused."""
        for monitor_reads in ((), (1,), (2,), (1, 2)):
            with self.subTest(monitor_reads=monitor_reads):
                real, looks = self.clh.signed_in, []

                def once(ws, seat=None):
                    looks.append(1)
                    return "none" if len(looks) in monitor_reads else real(ws, seat)
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                self.setUpHere()
                self.run = Runner(rc=[las.ACCOUNT_RC, 0])
                self.assertEqual([self.tick(self.t), self.tick(self.t + 1, PICKER, state="running")], [las.ASKED, las.READ])
                with mock.patch.object(self.clh, "signed_in", once):
                    self.assertEqual(self.tick(self.t + 2, state="idle-ready"), las.HELD)
                self.assertEqual((self.memo["tries"], self.lines()), (1, []))
                self.assertLess(self.retried(2), 60)
                [said] = [p.read_text() for p in self.lines()]
                self.assertIn("so I switched it to", said, "the next good reading goes on, and says so as ever")

    def test_a_real_change_after_three_refused_tries_starts_fresh_for_the_new_account(self):
        self.about_to_switch(False, rc=las.ACCOUNT_RC)
        at = self.retried(3)
        self.assertEqual((self.memo["tries"], self.lines()), (3, []))
        self.sign_in("b")
        self.assertEqual(self.unrecorded(at + 1, at + 2, at + 120), [las.MOVED, las.WAITS, las.WAITS])
        self.continued(self.t + at + 121)
        self.run = Runner()
        self.goes_the_normal_way(self.t + at + 242)
        self.assertEqual((len(self.run.switches), len(self.lines())), (1, 1), "its own switch, its own word")

    def test_an_account_that_changes_after_the_key_is_said_as_that(self):
        self.assertEqual(self.about_to_switch(True), las.SWITCHED)
        [said] = [p.read_text() for p in self.lines()]
        self.assertIn("for the previous account's limit; the account was changed meanwhile", said)
        self.assertNotIn("automatically", said)
        self.assertEqual(self.about_to_switch(False), las.SWITCHED)
        self.assertIn("so I switched it to", self.lines()[0].read_text(), "unchanged: as ever")
        self.assertIn("I hit my Fable limit, and my model was switched to Opus for the previous", las.owner_line(None, "Fable", "Opus", moved=True))
        with mock.patch.object(self.clh, "launch_folder", side_effect=OSError("unread")):
            self.assertEqual(self.clh.signed_in(self.ws, self.SEAT), "none")

    def test_the_command_that_names_the_account_a_session_is_signed_in_to(self):
        import contextlib
        import io
        for seat, broken, want in ((self.SEAT, None, self.clh.account_fingerprint(str(self.folder))), ("sutando-worker-unknown", None, "none"),
                                   (self.SEAT, OSError("unread"), "none")):
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    mock.patch.object(self.clh, "account_fingerprint", side_effect=broken, wraps=None if broken else self.clh.account_fingerprint):
                self.assertEqual(self.clh.main(["signed-in", "--workspace", str(self.ws), "--seat", seat]), 0)
            self.assertEqual(out.getvalue().strip(), want)

    def test_the_limit_first_then_the_account_at_every_step(self):
        def asked():
            self.assertEqual(self.tick(self.t), las.ASKED)

        def read():
            asked()
            self.assertEqual(self.tick(self.t + 1, PICKER, state="running"), las.READ)
        for name, before, pane, keys in (("its menu open", asked, PICKER, ["Escape"]), ("its menu not up yet", asked, IDLE, []),
                                         ("read, about to switch", read, IDLE, [])):
            for continued in (False, True):
                with self.subTest(name, continued=continued):
                    self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                    self.setUpHere()
                    before()
                    self.keys = []
                    self.sign_in("b", self.t + 2)
                    if continued:
                        self.continued(self.t + 2)
                    did = self.tick(self.t + 2, pane, state="idle-ready" if pane == IDLE else "running")
                    self.assertEqual((did, self.keys, self.memo), (las.WAITS if continued else las.MOVED, keys, {}))
                    self.assertIsNone(las.spent(self.ws, self.SEAT, self.t + 2), "the old account's try is forgotten")
                    self.quiet()
        self.assertEqual(M.auto_switch_outcome(las.MOVED, 5.0), ({"key": ("continue", "Enter"), "at": 5.0}, True),
                         "its menu took the limit off the screen, so nobody else would send that continue")

    def setUpHere(self):
        ws = self.ws
        with mock.patch.object(Base, "setUp", lambda s: None):
            type(self).setUp(self)
        self.assertEqual(self.ws, ws)

    def test_the_account_changes_while_the_menu_is_read(self):
        """The reading ends in words nobody knows, or in a refused switch, and still the owner hears nothing."""
        self.assertEqual(self.tick(self.t), las.ASKED)
        odd = PICKER.replace("Fastest for", "Swiftest for")

        def look():
            if self.shut:
                self.sign_in("b", self.t + 1)
            return KEPT if self.shut else marked(odd, self.steps)
        self.assertEqual(self.tick(self.t + 1, odd, state="running", look=look), las.MOVED)
        self.quiet()
        for rc in (8, 5):
            with self.subTest(rc=rc):
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                self.setUpHere()

                class Changes(Runner):
                    def __call__(runner, argv, **kw):
                        if argv[1].endswith("switch-model.sh") and argv[2].startswith("claude-"):
                            self.sign_in("b", self.t + 3)
                        return Runner.__call__(runner, argv, **kw)
                self.run = Changes(rc=rc)
                self.assertEqual(self.tick(self.t), las.ASKED)
                self.assertEqual(self.tick(self.t + 1, PICKER, state="running"), las.READ)
                self.assertEqual(self.tick(self.t + 2, IDLE, state="idle-ready"), las.MOVED)
                self.assertEqual((self.lines(), len(self.run.switches)), ([], 1))

    def test_an_old_limit_with_no_continue_waits_for_half_an_hour_at_most(self):
        for state in (None, "unknown", "claimed"):
            with self.subTest(state=state):
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                self.setUpHere()
                self.sign_in("b", self.t)
                if state:
                    self.continued(self.t + 5, state)
                for at in (130, 600, 1799):
                    self.assertIsNone(self.tick(self.t + at), "it may be the old account's")
                self.quiet()
                self.goes_the_normal_way(self.t + 1801)

    def test_requests_on_the_new_account_since_make_the_limit_its_own(self):
        self.sign_in("b", self.t)
        with mock.patch.object(self.clh, "_signin_use", return_value=("a", "b", self.clh.LIKELY)):
            self.assertEqual([self.tick(self.t + at) for at in (60, 121)], [las.WAITS, las.ASKED])

    def test_what_became_of_the_old_accounts_limit_does_not_hold_back_the_new_one(self):
        for result in (las.SWITCHED, las.ASKED, las.HELD):
            for told in (True, False):
                with self.subTest(result=result, told=told):
                    self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                    self.setUpHere()
                    las._write(self.ws, self.SEAT, {"at": self.t - 60, "from": "claude-opus-5-6", "result": result, "told": told, "unavailable": []}, self.t)
                    self.sign_in("b", self.t)
                    self.continued(self.t)
                    self.goes_the_normal_way(self.t + 121)

    def test_a_settled_episode_starts_anew_after_the_change(self):
        self.memo = {"settled": True, "seen": self.t, "note": las.UNREAD}
        self.assertIsNone(self.tick(self.t))
        self.sign_in("b", self.t + 5)
        self.continued(self.t + 5)
        self.assertEqual([self.tick(self.t + at) for at in (6, 126)], [las.WAITS, las.ASKED])

    def test_it_waits_while_the_monitor_itself_is_having_the_account_switched(self):
        self.assertIsNone(self.tick(self.t, moving=True))
        self.assertEqual(self.run.asked, [])
        self.assertEqual(self.tick(self.t + 1), las.ASKED)

    def test_a_session_whose_account_did_not_change_is_not_held_up(self):
        self.goes_the_normal_way(self.t)
        with mock.patch.object(self.clh, "last_signin_change", side_effect=OSError("unread")):
            self.assertEqual(self.clh.account_change(self.ws, self.SEAT, self.t), {})
        with mock.patch.object(self.clh, "_signin_use", side_effect=self.clh.Unread("launch record")):
            self.sign_in("b", self.t)
            self.assertTrue(self.clh.account_change(self.ws, self.SEAT, self.t + 600)["waits"])

    def test_a_monitor_that_starts_during_the_change_says_nothing_until_it_is_over(self):
        las._write(self.ws, self.SEAT, {"at": self.t, "from": "Fable", "seat": "Worker one", "result": las.ASKED, "unavailable": []}, self.t)
        self.sign_in("b", self.t + 1)
        idle = "❯ /model\n  ⎿ \u00a0Kept model as Fable 5.2\n" + BOX

        def start(at):
            self.ran = at
            return M.cut_short_step(True, self.ws, self.SEAT, "Worker one", "idle-ready", None, None, idle, at)
        self.assertEqual((start(self.t + 10), self.lines()), (True, []), "it looks again later")
        self.assertEqual((start(self.t + 1900), len(self.lines())), (False, 1))


class CutShort(Base):
    """A monitor that stops in the middle of a switch leaves the refusal off the screen, so no card follows: the next one
    tells the owner once that the session waits, and only while nobody went on there."""

    RULE = "\u2500" * 60

    def screen(self, *typed, box=""):
        rows = ["\u276f check the inbox", f"  \u23bf  {REFUSED}", ""]
        for line in typed:
            rows += [f"\u276f {line}", "  \u23bf  Kept model as Fable 5.2", ""]
        return "\n".join(rows + [self.RULE, f"\u276f {box}", self.RULE, "  \u23f5\u23f5 bypass permissions on"])

    def left(self, result, now=1000.0, session="sutando-core", **row):
        las._write(self.ws, session, {"at": now, "from": "Fable", "seat": "", "result": result, "unavailable": [], **row}, now)

    def start(self, pane, now=1006.0, session="sutando-core", seat=None, state="idle-ready", kind=None, prompt=None, enabled=True):
        return M.cut_short_step(True, self.ws, session, seat, state, kind, prompt, pane, now, enabled)

    def said(self):
        got = [p.read_text().strip() for p in self.lines()]
        for p in self.lines():
            p.unlink()
        return got

    WAITS = "The session waits for you."

    def test_stopped_between_the_menu_and_the_switch_the_next_monitor_tells_the_owner_once(self):
        memo, run = {}, Runner()
        self.assertEqual([self.one(memo, run), self.one(memo, run, pane=PICKER, ready=False)], [las.ASKED, las.READ])
        self.assertEqual(self.said(), [], "the monitor stops here")
        self.assertFalse(self.start(self.screen("/model")), "it looks once")
        line, = self.said()
        self.assertEqual(line, "I hit my Fable limit. The part of me that watches it was restarted in the middle of that, so I "
                               "changed nothing. " + self.WAITS)
        self.start(self.screen("/model"), now=1100.0)
        self.assertEqual((self.said(), run.switches), ([], []), "a second restart adds nothing, and nothing is switched")
        self.assertEqual(self.step({}, Runner(), now=1200.0), las.SPENT, "the window stays spent")

    def test_a_model_the_person_picked_in_that_menu_meanwhile_is_not_taken_for_ours(self):
        """A try was refused; the person clears the box, types /model and picks a model; then the monitor restarts."""
        def typed(*answers, box=""):
            return "\n".join(f"❯ {what}\n  ⎿ \u00a0{said}\n" for what, said in answers) + BOX.replace("❯ \n", f"❯ {box}\n")
        kept, picked = ("/model", "Kept model as Fable 5.2"), ("/model", "Set model to Opus 5.5 and saved as your default for new sessions")
        limit = ("go on", "You've hit your Fable limit · resets 3am")
        for screen, told in ((typed(limit, kept, picked), False), (typed(limit, picked), False), (typed(limit, picked, box="/model"), False),
                             (typed(limit, kept), True), (typed(picked, limit, kept), True), (typed(picked, kept), True)):
            for state in (las.HELD, las.ASKED):
                with self.subTest(screen=screen, state=state):
                    self.left(state)
                    self.start(screen)
                    self.assertEqual(len(self.said()), int(told), "an older pick silences nothing")

    def test_the_same_switch_typed_by_the_person_after_ours_was_refused_is_theirs(self):
        to = "claude-opus-5-5"
        done, no = "Set model to Opus 5.5 and saved as your default for new sessions", f"Model '{to}' is not available"
        for result, said, told in ((las.HELD, done, 0), (las.UNAVAILABLE, done, 0), (las.UNAVAILABLE, no, 1), (las.HELD, no, 1),
                                   (las.STARTED, done, 1), (las.SWITCHED, done, 1)):
            with self.subTest(result=result, said=said):
                self.left(result, to=to, **({"unavailable": [to]} if result == las.UNAVAILABLE else {}))
                self.start(f"❯ go on\n❯ /model {to}\n  ⎿ \u00a0{said}\n\n{BOX}")
                self.assertEqual(len(self.said()), told)

    def test_a_limit_the_owner_heard_of_is_not_told_again_by_a_monitor_that_restarts_in_its_menu(self):
        def tries(memo, n, start, run=None):
            for i in range(n):
                self.step(memo, run or Runner(rc=5), now=start + i * las.RETRY_S)
        for stop in ("asked", "unavailable", "held"):
            with self.subTest(stop):
                self.ws = Path(tempfile.mkdtemp(dir=self.ws))
                tries({}, 1, 1000.0)
                self.start(self.screen("/model"), now=1010.0)
                self.assertEqual(len(self.said()), 1, "stopped between two tries")
                memo, run = {}, Runner(rc=16 if stop == "unavailable" else 5)
                if stop == "asked":
                    self.assertEqual(self.one(memo, run, now=2000.0), las.ASKED)
                else:
                    self.assertEqual(self.step(memo, run, now=2000.0), stop)
                to = las.spent(self.ws, "sutando-core", 2001.0).get("to") or ""
                self.start(self.screen("/model" if stop != "unavailable" else f"/model {to}"), now=2010.0)
                self.assertEqual(self.said(), [], "the same limit, told already")
        self.ws = Path(tempfile.mkdtemp(dir=self.ws))
        tries({}, las.TRIES, 1000.0)
        self.said()
        self.assertEqual(self.one({}, Runner(), prompt=REFUSED.replace("Fable", "Sonnet"), now=2000.0), las.ASKED)
        self.start(self.screen("/model"), now=2010.0)
        self.assertEqual(len(self.said()), 1, "another limit is news")

    def test_each_place_it_can_stop_at_is_told_as_it_is(self):
        to = "claude-opus-5-5"
        for result, row, typed, words in (
                (las.STARTED, {"to": to}, "/model", f"so I cannot tell whether the switch to {to} was made."),
                (las.STARTED, {"to": to}, f"/model {to}", f"so I cannot tell whether the switch to {to} was made."),
                (las.SWITCHED, {"to": to}, f"/model {to}", f"right after the switch to {to}."),
                (las.UNAVAILABLE, {"to": to, "unavailable": [to]}, f"/model {to}", "so I changed nothing.")):
            with self.subTest(result=result, typed=typed):
                self.left(result, **row)
                self.start(self.screen(typed))
                line, = self.said()
                self.assertTrue(line.endswith(f"{words} {self.WAITS}"), line)

    def test_what_the_owner_heard_already_is_not_told_again(self):
        for run, menus in ((Runner(rc=8), PICKER), (Runner(rc=16), PICKER), (Runner(), "")):
            with self.subTest(rc=run.rc, menu=bool(menus)):
                self.ws, memo = Path(tempfile.mkdtemp(dir=self.ws)), {}
                for i in range(20):
                    self.one(memo, run, pane=menus if memo.get("asked_at") else "", now=1000.0 + i * las.READ_S)
                self.assertEqual(len(self.said()), 1, "told by the monitor that tried")
                for typed in ("/model", "/model claude-opus-5-5", "/model claude-haiku-5-5"):
                    self.start(self.screen(typed), now=1200.0)
                self.assertEqual(self.said(), [])

    def test_where_somebody_went_on_or_nothing_was_left_open_nobody_is_told(self):
        to = "claude-opus-5-5"
        for result, row, pane in (
                (las.ASKED, {}, self.screen("/model", "carry on please")), (las.ASKED, {}, self.screen("/model", "continue")),
                (las.ASKED, {}, self.screen("/model", "/model claude-haiku-5-5")), (las.ASKED, {}, ""), (las.ASKED, {}, None),
                (las.SWITCHED, {"to": to}, self.screen(f"/model {to}", "continue")),
                (las.SWITCHED, {"to": to}, self.screen(f"/model {to}", "/model")),       # the owner's own look at the menu
                ("failed:8", {"to": to}, self.screen(f"/model {to}")), (las.ASKED, {"told": True}, self.screen("/model"))):
            with self.subTest(result=result, pane=(pane or "")[-160:-70]):
                self.left(result, **row)
                self.start(pane)
                self.assertEqual(self.said(), [])
        self.left(las.ASKED)
        self.start(self.screen("/model"), now=1000.0 + las.WINDOW_S + 1)
        las._write(self.ws, "sutando-core", None, 1000.0)
        self.start(self.screen("/model"))
        self.assertEqual(self.said(), [], "an old window, or no record at all")

    def test_a_draft_in_the_box_is_not_taken_for_something_sent(self):
        self.left(las.ASKED)
        self.start(self.screen("/model", box="a draft of mine"))
        self.assertEqual(len(self.said()), 1)

    def test_it_waits_for_the_first_idle_moment_and_leaves_a_limit_on_screen_to_its_card(self):
        self.left(las.ASKED)
        for state, kind in (("running", None), ("hung", None), ("blocked-human", "selection")):
            self.assertTrue(self.start(self.screen("/model"), state=state, kind=kind), "not yet")
        self.assertFalse(self.start(self.screen("/model"), state="blocked-human", kind="turn-rejected", prompt=REFUSED))
        self.assertFalse(self.start(self.screen("/model"), enabled=False), "a passive monitor acts on nothing")
        self.assertFalse(M.cut_short_step(False, self.ws, "sutando-core", None, "idle-ready", None, None,
                                          self.screen("/model"), 1006.0), "only a monitor that has just started looks")
        self.assertEqual(self.said(), [])
        self.start(self.screen("/model"))
        self.assertEqual(len(self.said()), 1)

    def test_a_worker_is_named_and_an_unnamed_limit_stays_unnamed(self):
        self.left(las.ASKED, session="sutando-worker-x", seat="x")
        self.start(self.screen("/model"), session="sutando-worker-x", seat="Ada")
        self.assertTrue(self.said()[0].startswith("Ada hit its Fable limit. "))
        self.left(las.ASKED, **{"from": "claude-fable-5-2"})
        self.start(self.screen("/model"))
        self.assertTrue(self.said()[0].startswith("I hit a usage limit. "))

    def test_a_line_that_could_not_be_left_is_told_by_the_next_start_and_a_fault_stops_no_monitor(self):
        self.left(las.ASKED)
        with mock.patch.object(las, "tell_owner", return_value=False):
            self.assertFalse(self.start(self.screen("/model")))
        with mock.patch.object(las, "cut_short", side_effect=RuntimeError("x")):
            self.assertFalse(self.start(self.screen("/model")))
        self.start(self.screen("/model"))
        self.assertEqual(len(self.said()), 1)


class Monitor(Base):
    """core-input-watch.py's auto_switch_step: when it runs, and what it keeps."""

    def call(self, memo, state, kind, prompt, now, enabled=True, pane=None, own=False, runner=None):
        got = []

        def step(memo_, *a, **k):
            got.append((a, k))
            return las.step(memo_, *a, run=runner or Runner(), **k)
        did, memo = M.auto_switch_step(memo, self.ws, "/s.sock", "sutando-core", "claude", None, state, kind, prompt,
                                       now, enabled, step=step, send=self.keys.append, pane=pane, own=own,
                                       press=self.keys.append,
                                       look=lambda: KEPT if self.keys[-1:] == ["Escape"] and "Down" in self.keys else marked(pane, self.keys.count("Down")) or IDLE)
        return did, memo, got

    def test_it_runs_only_at_a_usage_limit_the_cli_offers_no_fallback_for(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            self.assertEqual(self.call({}, "running", None, None, 1.0)[2], [])
            self.assertEqual(self.call({}, "blocked-known", "fable-limit", "Switch to Opus and continue", 1.0)[2], [],
                             "the CLI's own switch row is answered by the auto-answer, as before")
            self.assertEqual(self.call({}, "blocked-human", "usage-limit", "x", 1.0, enabled=False)[0], None)
            did, memo, got = self.call({}, "blocked-human", "usage-limit", "You've hit your Fable limit · resets 3pm", 1.0)
        self.assertEqual((did, got[0][1]["ready"]), (las.ASKED, True))

    def test_after_an_escape_it_runs_once_the_menu_is_gone_and_the_memo_expires(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            did, memo, _ = self.call({}, "blocked-human", "session-limit", MENU, 10.0, pane=Policy.UNDER)
            self.assertEqual((did, self.keys), (las.ESCAPED, ["Escape"]))
            self.assertEqual(self.call(memo, "running", None, None, 10.5)[2], [], "only once idle at its box")
            did, memo, _ = self.call(memo, "idle-ready", None, None, 11.0)
            self.assertEqual(did, las.ASKED)
            did, memo, _ = self.call(memo, "running", None, None, 12.0, pane="")
            self.assertIsNone(did, "the menu is not up yet")
            did, memo, got = self.call(memo, "blocked-human", "selection", "Select model", 13.0, pane=PICKER)
            self.assertEqual((did, got[0][1]["ready"], self.keys), (las.READ, False, ["Escape", *PICKED]))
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
        self.assertIn("if a.auto_answer and (not auto_acted or (a.seat and auto_did == \"waits\")):", src)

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
        (cells,) = M.pane_composer.styled_cells("\x1b[1;38;2;255;107;128;48;5;16mab\x1b[mc\x1b[31md")
        self.assertEqual([(ch, style.fg) for ch, style in cells], [("a", "2;255;107;128"), ("b", "2;255;107;128"), ("c", None), ("d", "31")])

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
        # Not at a limit: taken out as well, however old the record, once it has stood there so long that nobody is typing it.
        kept.write_text(json.dumps({"key": "k:1", "at": M.time.time() - 9 * 3600, "state": "unknown", "told": True}))
        idle, stood, sent[:] = "● Done.\n" + pane.format(said="fine", box="{box}"), {}, []

        def later(at, box="continue"):
            shown = idle.replace("{box}", box)
            return M.left_continue_step(self.ws, "/s.sock", "sutando-core", shown, "claude", None, styled=shown, stood=stood, now=at)
        with mock.patch.object(M, "_pg_deliver", side_effect=lambda *a, **k: deliver(*a, code=5, **k)):
            self.assertEqual([later(at) for at in (100.0, 130.0, 159.0, 160.0, 161.0, 219.0, 220.0)], [False] * 7)
            self.assertEqual(len(sent), 2, "not at every look when the sender cannot")
        with mock.patch.object(M, "_pg_deliver", side_effect=deliver):
            self.assertFalse(later(230.0, "continue the report"))
            kept.write_text(json.dumps({"key": "k:1", "at": M.time.time(), "state": "unknown"}))
            self.assertEqual([later(at) for at in (240.0, 299.0, 300.0, 400.0, 500.0)], [False, False, True, False, False], "once")
            self.assertEqual(len(sent), 3)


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

    def tick(self, memo, state, kind, prompt, now, pane=""):
        step = lambda memo_, *a, **k: las.step(memo_, *a, run=self.run_, **k)  # noqa: E731
        pressed = []
        for _ in range(4):      # through the model menu it opens
            did, memo = M.auto_switch_step(memo, self.ws, "/s.sock", self.SESSION, "claude", "Worker one", state, kind,
                                           prompt, now, True, step=step, send=self.keys.append,
                                           pane=PICKER if memo.get("asked_at") else pane, press=pressed.append,
                                           look=lambda: KEPT if "Escape" in pressed else marked(PICKER, pressed.count("Down")) if memo.get("asked_at") else IDLE)
            if did not in (las.ASKED, las.READ):
                break
        return did, memo

    def test_a_limit_menu_under_a_refusal_naming_the_model_escapes_then_switches_past_it(self):
        did, memo = self.tick({}, "blocked-human", "session-limit", MENU, 10.0, pane=Policy.UNDER)
        self.assertEqual((did, self.keys, self.run_.switches), (las.ESCAPED, ["Escape"], []))
        did, memo = self.tick(memo, "running", None, None, 11.0)
        self.assertEqual((did, self.run_.switches), (None, []), "resumes only once idle at its composer")
        did, memo = self.tick(memo, "idle-ready", None, None, 12.0)
        self.assertEqual(did, las.SWITCHED)
        switch, = self.run_.switches
        self.assertEqual(switch[2], "claude-opus-5-5")
        self.assertEqual(switch[-3:], ["--target", "worker", "--shared-folder"])
        self.assertEqual(las.spent(self.ws, self.SESSION, 12.0)["from"], "Fable")
        # A second tick, and a second limit episode in the window, never pick the capped model.
        self.assertEqual(self.tick(memo, "idle-ready", None, None, 13.0)[0], None)
        self.assertEqual(self.tick({}, "blocked-human", "session-limit", MENU, 20.0, pane=Policy.UNDER)[0], las.SPENT)
        self.assertEqual([s[2] for s in self.run_.switches], ["claude-opus-5-5"])

    def test_a_refused_turn_naming_no_model_leaves_the_worker_on_its_model(self):
        did, _ = self.tick({}, "blocked-human", "turn-rejected", "You've hit your usage limit · resets 3am", 10.0)
        self.assertEqual((did, self.keys, self.run_.asked, self.run_.switches), (las.NONE, [], [], []))

    def test_a_worker_whose_model_is_unknown_and_a_limit_naming_none_gets_the_card(self):
        import quota_status
        with mock.patch.object(quota_status, "worker_run", lambda ws, w: None):
            self.assertEqual(self.tick({}, "blocked-human", "session-limit", MENU, 10.0)[0], las.NONE)
        self.assertEqual((self.keys, self.run_.switches), ([], []))


if __name__ == "__main__":
    unittest.main()
