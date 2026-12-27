#!/usr/bin/env python3
"""The core starts on its own pick, and a worker with none starts on the core's (src/core_model_pick.py).

- The pick is kept exactly as switched to (`sonnet[1m]`, a full id, `default`); a name that is no model
  is refused, and a damaged file reads as no pick.
- `seed` keeps the folder's current default (or `default`) only when the core has no pick yet.
- A /model typed into the core's pane (its session's report changes within one launch) becomes its pick, so a
  relaunch keeps it; the core's own switch, a first report, or a worker's report never moves it.
- The core's launch model is its pick, over what the Claude folder resolves (core_limit_hold.launch_model).
- A worker launched with no pick of its own IN THE CORE'S FOLDER starts on the core's pick with --model and
  keeps it as its own; a worker with a folder of its own and no pick starts on that folder's default, as
  before, and nothing is kept; with no pick anywhere, no --model (launch-worker-session.sh, its launch step
  run here on a scratch workspace, after the folder is resolved).

Run: python3 tests/core-model-pick.test.py
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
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
sys.path.insert(0, str(REPO / "src"))
core_limit_hold = importlib.import_module("core_limit_hold")
cmp = importlib.import_module("core_model_pick")
csm = importlib.import_module("core_session_model")

LAUNCHER = REPO / "skills" / "worker-pool" / "scripts" / "launch-worker-session.sh"


class Pick(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)

    def test_kept_exactly_and_refused_when_no_model(self):
        self.assertEqual(cmp.get(self.ws), "")
        for model in ("sonnet[1m]", "claude-opus-5-1[1m]", "default", "opus"):
            self.assertEqual((cmp.set(self.ws, model), cmp.get(self.ws)), (model, model))
        for bad in ("--model", "a b", "gpt-5", ""):
            with self.assertRaises(ValueError):
                cmp.set(self.ws, bad)
        self.assertEqual(cmp.get(self.ws), "opus")
        cmp.path(self.ws).write_text("--dangerously-skip-permissions\n")
        self.assertEqual(cmp.get(self.ws), "")

    def test_seed_keeps_the_folders_default_only_when_none_is_kept(self):
        settings = self.ws / "settings.json"
        settings.write_text(json.dumps({"model": "opus[1m]"}))
        self.assertEqual(cmp.seed(self.ws, settings), "opus[1m]")
        settings.write_text(json.dumps({"model": "haiku"}))
        self.assertEqual(cmp.seed(self.ws, settings), "opus[1m]", "a kept pick is never replaced")
        cmp.path(self.ws).unlink()
        settings.write_text("{}")
        self.assertEqual(cmp.seed(self.ws, settings), "default")
        cmp.path(self.ws).unlink()
        self.assertEqual(cmp.seed(self.ws, self.ws / "missing.json"), "default")

    def test_the_command_line(self):
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cmp.main(["core_model_pick.py", *argv])
            return rc, out.getvalue().strip()
        self.assertEqual(run("set", str(self.ws), "sonnet[1m]"), (0, "sonnet[1m]"))
        self.assertEqual(run("get", str(self.ws)), (0, "sonnet[1m]"))
        self.assertEqual(run("seed", str(self.ws), "--settings", str(self.ws / "x.json")), (0, "sonnet[1m]"))
        self.assertEqual(run("set", str(self.ws), "no model")[0], 1)
        self.assertEqual(run("nope")[0], 2)

    def test_the_cores_launch_model_is_its_pick_and_a_workers_own_folder_is_its_own(self):
        core, own = self.ws / "core", self.ws / "core-workers" / "w1"
        for folder, model in ((core, "haiku"), (own, "sonnet")):
            folder.mkdir(parents=True)
            (folder / "settings.json").write_text(json.dumps({"model": model}))
        with mock.patch.object(core_limit_hold, "_core_folder", lambda: str(core)):
            self.assertEqual(core_limit_hold.launch_model(self.ws, str(core)), "haiku", "nothing kept: the folder's")
            cmp.set(self.ws, "fable[1m]")
            self.assertEqual(core_limit_hold.launch_model(self.ws, str(core)), "fable[1m]")
            self.assertEqual(core_limit_hold.launch_model(self.ws, None), "fable[1m]")
            self.assertEqual(core_limit_hold.launch_model(self.ws, str(own)), "sonnet", "a folder of its own is its own")
        with mock.patch.dict(core_limit_hold.os.environ, {"CLAUDE_CONFIG_DIR": str(core)}), \
                mock.patch("sutando_config.resolve_claude_sutando_config_dir", side_effect=RuntimeError("no")):
            self.assertEqual(core_limit_hold._core_folder(), str(core))


CORE_ENV = {"SUTANDO_CORE_SESSION": "1"}


def status(mid, shown=""):
    return {"model": {"id": mid, "display_name": shown or mid}}


class FollowsTheSession(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        cmp.set(self.ws, "opus")

    def report(self, mid, at, env=CORE_ENV, shown=""):
        return csm.record_statusline(self.ws, status(mid, shown), env=env, now=at)

    def test_a_model_typed_into_the_core_is_kept_and_survives_a_relaunch(self):
        self.report("claude-opus-5-5", 100.0)
        self.assertEqual(cmp.get(self.ws), "opus", "a first report moves nothing")
        self.report("claude-sonnet-5-5", 200.0, shown="Sonnet 5.5 (1M context)")
        self.assertEqual(cmp.get(self.ws), "claude-sonnet-5-5[1m]", "the exact model, its 1M variant kept")
        with mock.patch.object(core_limit_hold, "_core_folder", lambda: None):
            self.assertEqual(core_limit_hold.launch_model(self.ws, None), "claude-sonnet-5-5[1m]", "the relaunch's model")
        self.report("claude-sonnet-5-5", 300.0, shown="Sonnet 5.5 (1M context)")
        self.assertEqual(cmp.get(self.ws), "claude-sonnet-5-5[1m]")

    def test_a_pick_that_names_the_model_or_the_cores_own_switch_stays(self):
        self.report("claude-sonnet-5-5", 100.0)
        self.report("claude-opus-5-5", 200.0)
        self.assertEqual(cmp.get(self.ws), "opus", "the alias already names it")
        cmp.set(self.ws, "default")
        rec = self.ws / "state" / "model-switch.json"
        rec.write_text(json.dumps({"model": "default", "accepted": True,
                                   "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(250.0))}))
        self.report("claude-fable-5-1", 260.0)
        self.assertEqual(cmp.get(self.ws), "default", "the core's own switch to default stands")
        self.report("claude-haiku-4-5", 400.0)
        self.assertEqual(cmp.get(self.ws), "claude-haiku-4-5", "a later hand switch is kept")

    def test_a_different_model_reported_after_a_card_switch_wins(self):
        self.report("claude-sonnet-5-5", 100.0)
        cmp.set(self.ws, "opus")       # the card saved Opus ...
        (self.ws / "state" / "model-switch.json").write_text(json.dumps(
            {"model": "opus", "accepted": True, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(150.0))}))
        self.report("claude-haiku-4-5", 160.0)      # ... and Haiku was typed before Opus was ever reported
        self.assertEqual(cmp.get(self.ws), "claude-haiku-4-5")
        with mock.patch.object(core_limit_hold, "_core_folder", lambda: None):
            self.assertEqual(core_limit_hold.launch_model(self.ws, None), "claude-haiku-4-5", "the relaunch uses it")

    def test_a_delayed_older_report_never_replaces_a_newer_one(self):
        """Opus at 100; an Opus report pauses right after reading, at 150; Sonnet at 200; the paused one resumes."""
        import threading
        self.report("claude-opus-5-5", 100.0)
        paused, resume, real = threading.Event(), threading.Event(), csm._read
        calls = []

        def slow_read(ws):
            got = real(ws)
            if threading.current_thread().name == "older" and not calls:
                calls.append(1)
                paused.set()
                resume.wait(10)
            return got
        with mock.patch.object(csm, "_read", slow_read):
            older = threading.Thread(target=self.report, args=("claude-opus-5-5", 150.0), name="older")
            older.start()
            self.assertTrue(paused.wait(10))
            newer = threading.Thread(target=self.report, args=("claude-sonnet-5-5", 200.0), name="newer")
            newer.start()
            resume.set()
            older.join(10)
            newer.join(10)
        self.assertEqual((csm._read(self.ws)["id"], cmp.get(self.ws)), ("claude-sonnet-5-5", "claude-sonnet-5-5"))
        self.assertFalse(self.report("claude-opus-5-5", 180.0), "a report older than the last applied is dropped")
        self.assertEqual(cmp.get(self.ws), "claude-sonnet-5-5")

    def test_a_throttled_newer_report_still_drops_an_older_one_held_up_meanwhile(self):
        """Opus at 100 kept; Sonnet at 120 held up; Opus at 140 throttled; Sonnet at 120 arrives."""
        self.report("claude-opus-5-5", 100.0)
        self.report("claude-opus-5-5", 140.0)
        self.assertEqual(csm._read(self.ws)["at"], 100.0, "throttled: the report itself is not rewritten")
        self.assertFalse(self.report("claude-sonnet-5-5", 120.0))
        self.assertEqual((csm._read(self.ws)["id"], cmp.get(self.ws)), ("claude-opus-5-5", "opus"))

    def test_a_card_pick_written_while_a_report_is_in_flight_is_not_overwritten(self):
        import os
        from file_lock import locked_file
        self.report("claude-opus-5-5", 100.0)
        lock = self.ws / "state" / csm.SWITCH_LOCK
        with locked_file(lock):                     # the card's switch holds its lock ...
            self.report("claude-haiku-4-5", 200.0)  # ... while Haiku is reported
            self.assertEqual(cmp.get(self.ws), "opus", "not written under the card's lock")
            cmp.set(self.ws, "sonnet")              # the card commits its newer pick
            (self.ws / "state" / "model-switch.json").write_text(json.dumps(
                {"model": "sonnet", "accepted": True, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(210.0))}))
        self.report("claude-haiku-4-5", 300.0)      # the next report settles the change, under the lock
        self.assertEqual(cmp.get(self.ws), "sonnet", "the card's newer pick stands")
        self.assertIsNone(csm._pending(self.ws))
        self.assertTrue(os.path.exists(lock))

    def test_a_change_held_back_by_a_switch_is_followed_on_a_later_report(self):
        from file_lock import locked_file
        self.report("claude-opus-5-5", 100.0)
        with locked_file(self.ws / "state" / csm.SWITCH_LOCK):
            self.report("claude-haiku-4-5", 200.0)
        self.assertEqual((cmp.get(self.ws), csm._pending(self.ws)["to"]), ("opus", "claude-haiku-4-5"))
        self.report("claude-haiku-4-5", 230.0)
        self.assertEqual((cmp.get(self.ws), csm._pending(self.ws)), ("claude-haiku-4-5", None))

    def test_a_workers_report_never_moves_the_cores_pick(self):
        self.report("claude-opus-5-5", 100.0)
        for env in ({"SUTANDO_CORE_SESSION": "1", "SUTANDO_WORKER_ID": "w"}, {"SUTANDO_INSTANCE_ID": "w"}, {}):
            self.assertFalse(self.report("claude-haiku-4-5", 200.0, env=env))
        self.assertEqual(cmp.get(self.ws), "opus")

    def test_a_pick_that_cannot_be_kept_is_not_fatal(self):
        self.report("claude-opus-5-5", 100.0)
        with mock.patch.object(cmp, "set", side_effect=OSError("read-only")):
            self.assertTrue(self.report("claude-haiku-4-5", 200.0))
        self.assertEqual(cmp.get(self.ws), "opus")


def launch_step() -> str:
    """The launcher's model step, as written: from its comment to the `fi` that closes it."""
    lines = LAUNCHER.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("# The owner's model pick for this worker"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    return "\n".join(lines[start:end + 1])


class WorkerLaunch(unittest.TestCase):
    WID = "0123456789abcdef0123456789abcdef"

    def run_step(self, ws: Path, folder: "Path | None" = None) -> list:
        """The step as launched: the core's folder is `ws/core`; `folder` is where the launch resolved to."""
        core = ws / "core"
        script = (f'REPO={json.dumps(str(REPO))}; WORKER_PY={json.dumps(sys.executable)}; '
                  f'SUTANDO_WORKSPACE_DIR={json.dumps(str(ws))}; SUTANDO_WORKER_ID={self.WID}; SESSION_ARGS=(); '
                  f'_core_ccd={json.dumps(str(core))}; CLAUDE_CONFIG_DIR={json.dumps(str(folder or core))}\n'
                  + launch_step() + '\nprintf "%s\\n" ${SESSION_ARGS[@]+"${SESSION_ARGS[@]}"}\n')
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return [ln for ln in out.stdout.splitlines() if ln]

    def test_a_worker_with_no_pick_starts_on_the_cores_and_keeps_it(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self.assertEqual(self.run_step(ws), [], "neither kept: no --model, as before")
            cmp.set(ws, "sonnet[1m]")
            self.assertEqual(self.run_step(ws), ["--model", "sonnet[1m]"])
            pick = ws / "state" / "workers" / self.WID / "model"
            self.assertEqual(pick.read_text().strip(), "sonnet[1m]")
            cmp.set(ws, "opus")
            self.assertEqual(self.run_step(ws), ["--model", "sonnet[1m]"], "its own pick now stands")

    def test_a_cold_launch_in_a_folder_of_its_own_keeps_that_folders_default(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            core, own = ws / "core", ws / "core-workers" / self.WID
            for folder, model in ((core, "haiku"), (own, "sonnet")):
                folder.mkdir(parents=True)
                (folder / "settings.json").write_text(json.dumps({"model": model}))
            cmp.set(ws, "opus")
            self.assertEqual(self.run_step(ws, own), [], "its own folder's default (sonnet), not the core's pick")
            self.assertFalse((ws / "state" / "workers" / self.WID / "model").exists(), "and nothing is kept")
            self.assertEqual(self.run_step(ws, core), ["--model", "opus"], "the same worker in the core's folder")

    def test_the_step_runs_after_the_folder_is_resolved(self):
        text = LAUNCHER.read_text()
        self.assertLess(text.index("export CLAUDE_CONFIG_DIR=\"$_own_ccd\""), text.index("core_model_pick.py\" get"))


if __name__ == "__main__":
    unittest.main()
