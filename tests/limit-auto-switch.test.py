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
- Only a limit that names the model in use (model_only) switches the model; one naming no model is the
  account's, whatever model is set. A setting that cannot be read is off.

No switch runs: the script call is a fake. Run: python3 tests/limit-auto-switch.test.py
"""
from __future__ import annotations

import importlib.util as u
import json
import os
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

OFFER = [{"arg": "opus", "label": "Opus"}, {"arg": "sonnet", "label": "Sonnet"}]
REFUSED = "You've reached your Fable limit · resets 3am"
MENU = ("  You've hit your session limit · resets 4pm\n"
        "  ❯ 1. Stop and wait for limit to reset\n  Enter to confirm · Esc to cancel\n")
FABLE_MENU = ("  You've reached your Fable limit · resets 4pm\n"
              "  ❯ 1. Stop and wait for limit to reset\n  Enter to confirm · Esc to cancel\n")
LISTED = [{"key": k, "arg": k, "label": k.title(), "model": k.title() + " 5"} for k in ("fable", "opus", "sonnet")]


class Runner:
    """The setting query and the switch, as the scripts would answer them."""

    def __init__(self, setting="on", rc=0):
        self.setting, self.rc, self.switches = setting, rc, []

    def __call__(self, argv, **kw):
        if "--auto-on-limit-setting" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=self.setting + "\n", stderr="")
        self.switches.append(argv)
        return subprocess.CompletedProcess(argv, self.rc, stdout="", stderr="")


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        self.offered = []
        p = mock.patch.object(runtime_models, "offer",
                              lambda ws, rt, current, limited: self.offered.append((current, limited)) or
                              [r for r in OFFER if r["arg"] not in (current, (limited or "").lower())])
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(runtime_models, "entries", lambda ws, rt: [dict(r) for r in LISTED])
        p.start()
        self.addCleanup(p.stop)
        self.keys = []

    def step(self, memo, runner, *, seat=None, prompt=REFUSED, menu=False, now=1000.0, current="fable"):
        return las.step(memo, self.ws, "/s.sock", "sutando-worker-x" if seat else "sutando-core", "claude", prompt,
                        seat=seat, current=current, menu=menu, send_key=self.keys.append, env={}, now=now, run=runner)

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
        self.assertEqual(switch[1:], [str(REPO / "scripts" / "switch-model.sh"), "opus", "--confirm",
                                      "--socket", "/s.sock", "--session", "sutando-core"])
        self.assertEqual(self.offered, [("fable", "Fable")], "the limited model and the one in use are avoided")
        line, = self.lines()
        said = line.read_text()
        self.assertIn("I hit my Fable limit, so I switched to Opus automatically.", said)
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
        self.assertEqual((len(run.switches), self.lines()), (1, []))
        self.assertEqual(las.spent(self.ws, "sutando-core", 1500.0)["result"], "failed:8")

    def test_a_worker_is_switched_with_the_cores_default_kept(self):
        run = Runner()
        self.assertEqual(self.step({}, run, seat="Worker one", current=None), las.SWITCHED)
        self.assertEqual(run.switches[0][-3:], ["--target", "worker", "--shared-folder"])
        said = self.lines()[0].read_text()
        self.assertIn("Worker one hit its Fable limit, so I switched it to Opus automatically; "
                      "the core's model is unchanged.", said)
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0), "the window is per session")

    def test_a_menu_gets_one_escape_first(self):
        run, memo = Runner(), {}
        self.assertEqual(self.step(memo, run, prompt=FABLE_MENU, menu=True), las.ESCAPED)
        self.assertEqual((self.keys, run.switches), (["Escape"], []))
        self.assertIsNone(self.step(memo, run, prompt=FABLE_MENU, menu=True), "never a second Escape")
        self.assertEqual(self.step(memo, run, prompt=None, menu=False), las.SWITCHED)
        self.assertEqual(self.keys, ["Escape"])

    def test_an_unrecorded_or_unstarted_switch_is_a_failure_and_a_lost_line_is_only_lost(self):
        with mock.patch.object(las, "_write", side_effect=OSError("read-only")):
            run = Runner()
            self.assertEqual(self.step({}, run), las.FAILED)
            self.assertEqual(run.switches, [], "unrecorded, no switch is made")

        def no_bash(argv, **kw):
            if "--auto-on-limit-setting" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="on\n", stderr="")
            raise subprocess.TimeoutExpired(argv, 1)
        self.assertEqual(self.step({}, no_bash, now=5000.0), las.FAILED)
        self.assertEqual(las.spent(self.ws, "sutando-core", 5000.0)["result"], "failed:None")

        writes = []
        real = las._write

        def second_fails(*a):
            writes.append(a)
            if len(writes) == 2:
                raise OSError("full")
            return real(*a)
        with mock.patch.object(las, "_write", second_fails), \
                mock.patch("result_publish.publish_text", side_effect=OSError("no results dir")):
            self.assertEqual(self.step({}, Runner(), seat="W", now=30000.0), las.SWITCHED)
        self.assertEqual(self.lines(), [])

    def test_a_limit_naming_no_model_is_the_accounts_whatever_model_is_set(self):
        for prompt in ("You've hit your session limit · resets 4pm", "You've hit your usage limit · resets 3am"):
            for current in ("opus", "fable", None):
                run, memo = Runner(), {}
                self.assertEqual(self.step(memo, run, prompt=prompt, current=current), las.NONE, (prompt, current))
                self.assertEqual((run.switches, self.lines(), self.keys), ([], [], []))
        self.assertEqual(self.step({}, Runner(), prompt=MENU, menu=True, current="opus"), las.NONE)
        self.assertEqual(self.keys, [], "no Escape for a menu that names no model")
        self.assertIsNone(las.spent(self.ws, "sutando-core", 1000.0))

    def test_a_limit_naming_another_model_than_the_one_in_use_is_not_its_own(self):
        run = Runner()
        self.assertEqual(self.step({}, run, current="opus"), las.NONE)
        self.assertEqual(run.switches, [])

    def test_nothing_offered_is_the_card(self):
        with mock.patch.object(runtime_models, "offer", lambda *a: []):
            self.assertEqual(self.step({}, Runner()), las.NONE)

    def setting(self, repo, env=None):
        return subprocess.run(["bash", str(repo / "scripts" / "switch-model.sh"), "--auto-on-limit-setting"],
                              capture_output=True, text=True, timeout=60,
                              env={"PATH": "/usr/bin:/bin", **(env or {})}).stdout.strip()

    def test_the_setting_reads_the_skill_through_the_core_entry(self):
        repo = self.ws / "repo"
        (repo / "skills").mkdir(parents=True)
        for part in ("src", "scripts", "skills/model-switch"):
            (repo / part).symlink_to(REPO / part)
        self.assertEqual(self.setting(repo), "on", "the manifest's default, with no host .env")
        manifest = json.loads((REPO / "skills" / "model-switch" / "manifest.json").read_text())
        self.assertEqual(manifest["config"]["MODEL_SWITCH_AUTO_ON_LIMIT"], "on")
        (repo / ".env").write_text("OTHER=1\nMODEL_SWITCH_AUTO_ON_LIMIT=off  # the owner's\n")
        self.assertEqual(self.setting(repo), "off", "the host .env outranks the manifest")
        self.assertEqual(self.setting(repo, {"MODEL_SWITCH_AUTO_ON_LIMIT": "on"}), "on", "and env outranks it")
        (repo / ".env").write_text("MODEL_SWITCH_AUTO_ON_LIMIT=on\n")
        self.assertEqual(self.setting(repo, {"MODEL_SWITCH_AUTO_ON_LIMIT": "off"}), "off", "env off outranks a host .env on")
        self.assertFalse(las.setting_on(lambda *a, **k: (_ for _ in ()).throw(OSError())))

    def test_a_setting_that_cannot_be_read_is_off(self):
        repo = self.ws / "repo"
        (repo / "skills").mkdir(parents=True)
        for part in ("scripts", "skills/model-switch"):
            (repo / part).symlink_to(REPO / part)
        (repo / "src").mkdir()
        for f in (REPO / "src").iterdir():
            if f.name != "skill_config.py":
                (repo / "src" / f.name).symlink_to(f)
        (repo / "src" / "skill_config.py").write_text("raise SystemExit(3)\n")
        self.assertEqual(self.setting(repo), "off", "a resolver that fails is off, not the default")
        (repo / "src" / "skill_config.py").unlink()
        (repo / "src" / "skill_config.py").symlink_to(REPO / "src" / "skill_config.py")
        env = repo / ".env"
        env.write_text("MODEL_SWITCH_AUTO_ON_LIMIT=off\n")
        env.chmod(0)
        self.addCleanup(env.chmod, 0o600)
        if os.access(env, os.R_OK):
            self.skipTest("running as a user who can read a mode-000 file")
        self.assertEqual(self.setting(repo), "off", "an owner's off in an unreadable .env stays off")
        self.assertEqual(self.setting(repo, {"MODEL_SWITCH_AUTO_ON_LIMIT": "on"}), "off")

    def test_the_setting_is_read_through_skill_config_not_a_copy(self):
        src = (REPO / "skills" / "model-switch" / "scripts" / "switch-model.sh").read_text()
        self.assertIn('src/skill_config.py" value MODEL_SWITCH_AUTO_ON_LIMIT', src)


class Scope(Base):
    """Which switch a limit gets (model_only): a model's own limit never moves the shared account."""

    LISTED = [{"key": "fable", "arg": "fable", "label": "Fable", "model": "Fable 1"},
              {"key": "opus", "arg": "opus", "label": "Opus", "model": "Opus 4.6"}]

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
        with mock.patch.object(runtime_models, "offer", lambda *a: []):
            self.assertIsNone(las.model_only(self.ws, "claude", REFUSED, "fable"))
        with mock.patch.object(runtime_models, "offer", mock.Mock(side_effect=OSError())):
            self.assertIsNone(las.model_only(self.ws, "claude", REFUSED, "fable"))


class Monitor(Base):
    """core-input-watch.py's auto_switch_step: when it runs, and what it keeps."""

    def call(self, memo, state, kind, prompt, now, enabled=True):
        got = []

        def step(memo_, *a, **k):
            got.append((a, k))
            return las.step(memo_, *a, run=Runner(), **k)
        did, memo = M.auto_switch_step(memo, self.ws, "/s.sock", "sutando-core", "claude", None, state, kind, prompt,
                                       now, enabled, step=step, send=self.keys.append)
        return did, memo, got

    def test_it_runs_only_at_a_usage_limit_the_cli_offers_no_fallback_for(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            self.assertEqual(self.call({}, "running", None, None, 1.0)[2], [])
            self.assertEqual(self.call({}, "blocked-known", "fable-limit", "Switch to Opus and continue", 1.0)[2], [],
                             "the CLI's own switch row is answered by the auto-answer, as before")
            self.assertEqual(self.call({}, "blocked-human", "usage-limit", "x", 1.0, enabled=False)[0], None)
            did, _, _ = self.call({}, "blocked-human", "usage-limit", "Usage limit reached · resets 3pm", 1.0)
            self.assertEqual(did, las.NONE, "a limit naming no model is the account's")
            did, memo, got = self.call({}, "blocked-human", "usage-limit", REFUSED, 1.0)
        self.assertEqual(did, las.SWITCHED)
        self.assertTrue(memo["settled"])

    def test_after_an_escape_it_runs_once_the_menu_is_gone_and_the_memo_expires(self):
        with mock.patch("recovery_actions.current_model", lambda ws: "fable"):
            did, memo, _ = self.call({}, "blocked-human", "session-limit", FABLE_MENU, 10.0)
            self.assertEqual((did, self.keys), (las.ESCAPED, ["Escape"]))
            did, memo, _ = self.call(memo, "idle-ready", None, None, 11.0)
            self.assertEqual(did, las.SWITCHED)
            did, memo, _ = self.call(memo, "idle-ready", None, None, 12.0)
            self.assertIsNone(did)
            self.assertTrue(memo)
            self.assertEqual(self.call(memo, "idle-ready", None, None, 12.0 + M.AUTO_SWITCH_KEEP_S + 1)[1], {})

    def test_the_loop_skips_the_card_and_owes_continue_on_a_switch(self):
        self.assertEqual(M.auto_switch_outcome("switched", 5.0), ({"key": ("continue", "Enter"), "at": 5.0}, True))
        self.assertEqual(M.auto_switch_outcome("escaped", 5.0), (None, True))
        for did in (None, "off", "spent", "none", "failed"):
            self.assertEqual(M.auto_switch_outcome(did, 5.0), (None, False), did)
        src = (REPO / "src" / "core-input-watch.py").read_text()
        self.assertIn('elif verdict == "escalate" and not auto_acted:', src)
        self.assertIn("if a.auto_answer and not auto_acted:", src)

    def test_a_step_that_fails_settles_the_episode_and_the_card_follows(self):
        def broken(*a, **k):
            raise RuntimeError("boom")
        with mock.patch("recovery_actions.current_model", lambda ws: None):
            did, memo = M.auto_switch_step({}, self.ws, "/s.sock", "s", "claude", None, "blocked-human", "usage-limit",
                                           "Usage limit reached", 1.0, True, step=broken)
        self.assertEqual((did, memo["settled"]), (None, True))


class WorkerWatcher(unittest.TestCase):
    """The watcher as a worker's monitor: no `current` handed in, the runtime's real offer, and the
    worker's capped model FIRST in that list. The capped model is never the one switched to."""

    WID = "b" * 32
    SESSION = "sutando-worker-" + "b" * 32
    ROWS = [{"key": "fable", "arg": "fable", "label": "Fable", "model": "Fable 5.1"},
            {"key": "opus", "arg": "opus", "label": "Opus", "model": "Opus 5"},
            {"key": "sonnet", "arg": "sonnet", "label": "Sonnet", "model": "Sonnet 5.5"}]

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        import core_limit_hold
        import quota_status
        core_limit_hold.record_launch_account(self.ws, None, 100.0, seat=self.SESSION, config_dir=None,
                                              run="run-1", model="fable")
        for target, name, value in ((runtime_models, "entries", lambda ws, rt: [dict(r) for r in self.ROWS]),
                                    (quota_status, "worker_run",
                                     lambda ws, w: {"id": "run-1", "seat": self.SESSION, "runtime": "claude"}
                                     if w == self.WID else None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.run_ = Runner()
        self.keys = []

    def tick(self, memo, state, kind, prompt, now):
        step = lambda memo_, *a, **k: las.step(memo_, *a, run=self.run_, **k)  # noqa: E731
        return M.auto_switch_step(memo, self.ws, "/s.sock", self.SESSION, "claude", "Worker one", state, kind,
                                  prompt, now, True, step=step, send=self.keys.append)

    def test_a_limit_menu_naming_the_workers_model_escapes_then_switches_past_it(self):
        did, memo = self.tick({}, "blocked-human", "session-limit", FABLE_MENU, 10.0)
        self.assertEqual((did, self.keys, self.run_.switches), (las.ESCAPED, ["Escape"], []))
        self.assertEqual(memo["choice"]["arg"], "opus", "chosen on the limit screen, the worker's fable excluded")
        did, memo = self.tick(memo, "running", None, None, 11.0)
        self.assertEqual((did, self.run_.switches), (None, []), "resumes only once idle at its composer")
        with mock.patch.object(las, "pick", lambda *a: self.fail("the choice is not made again after the Escape")):
            did, memo = self.tick(memo, "idle-ready", None, None, 12.0)
        self.assertEqual(did, las.SWITCHED)
        switch, = self.run_.switches
        self.assertEqual(switch[2], "opus")
        self.assertEqual(switch[-3:], ["--target", "worker", "--shared-folder"])
        self.assertEqual(las.spent(self.ws, self.SESSION, 12.0)["from"], "Fable")
        # A second tick, and a second limit episode in the window, never pick the capped model.
        self.assertEqual(self.tick(memo, "idle-ready", None, None, 13.0)[0], None)
        self.assertEqual(self.tick({}, "blocked-human", "session-limit", FABLE_MENU, 20.0)[0], las.SPENT)
        self.assertEqual([s[2] for s in self.run_.switches], ["opus"])

    def test_a_limit_naming_no_model_is_the_accounts_not_a_model_switch(self):
        did, _ = self.tick({}, "blocked-human", "turn-rejected", "You've hit your usage limit · resets 3am", 10.0)
        self.assertEqual(did, las.NONE)
        did, _ = self.tick({}, "blocked-human", "session-limit", MENU, 11.0)
        self.assertEqual((did, self.keys, self.run_.switches), (las.NONE, [], []))

    def test_a_refused_turn_naming_the_workers_model_switches_past_it(self):
        did, _ = self.tick({}, "blocked-human", "usage-limit", REFUSED, 10.0)
        self.assertEqual(did, las.SWITCHED)
        self.assertEqual(self.run_.switches[0][2], "opus")

    def test_a_worker_whose_model_is_unknown_and_a_limit_naming_none_gets_the_card(self):
        import quota_status
        with mock.patch.object(quota_status, "worker_run", lambda ws, w: None):
            self.assertEqual(self.tick({}, "blocked-human", "session-limit", MENU, 10.0)[0], las.NONE)
        self.assertEqual((self.keys, self.run_.switches), ([], []))


if __name__ == "__main__":
    unittest.main()
