#!/usr/bin/env python3
"""Creating a worker produces all four parts, or none.

The design's positive invariant: every task worker is associated with a task
delivery mechanism. A folder nobody reads is a name in a roster, so a partial
spawn is worse than a refused one.

tmux is injected, so these run with no tmux server and never touch a real
socket. That is the point — the launcher's ORDERING and REFUSALS are the
behaviour under test, not tmux itself.

Run: python3 tests/skills/worker-pool/spawn-worker-launcher.test.py
"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "skills/worker-pool/scripts"))

import spawn_worker as sw  # noqa: E402
import worker_identity as wi  # noqa: E402


class FakeTmux:
    """Records argv + env; answers has-session from a set of names it knows.

    The worker's own launcher is faked as well: like the real one, it creates
    the session named by SUTANDO_TMUX_SESSION and exits non-zero when it cannot."""
    def __init__(self, existing=(), fail_on=None, runtime="claude"):
        self.calls, self.existing, self.fail_on = [], set(existing), fail_on
        self.envs, self.runtime = [], runtime
        self.loaded = set()

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        self.envs.append(dict(kw.get("env") or {}))
        if argv[0] == "launchctl":
            if argv[1] == "print":
                return subprocess.CompletedProcess(argv, 0 if argv[2] in self.loaded else 113, "", "")
            if argv[1] == "bootout":
                self.loaded.discard(argv[2])
            if argv[1] == "bootstrap":
                with open(argv[3], "rb") as fh:
                    label = plistlib.load(fh)["Label"]
                self.loaded.add(f"gui/{os.getuid()}/{label}")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "bash" and argv[1].endswith("sutando-config.sh"):
            return subprocess.CompletedProcess(argv, 0, self.runtime + "\n", "")
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            if self.fail_on == "launcher":
                return subprocess.CompletedProcess(argv, 1, "", "did not come up within ~5s")
            self.existing.add((kw.get("env") or {}).get("SUTANDO_TMUX_SESSION", ""))
            return subprocess.CompletedProcess(argv, 0, "Started detached.", "")
        sub = argv[3] if len(argv) > 3 else ""
        if sub == "has-session":
            name = argv[-1].lstrip("=")
            # tmux's own absence message: the probe matches it, not the exit code.
            return (subprocess.CompletedProcess(argv, 0, "", "") if name in self.existing
                    else subprocess.CompletedProcess(argv, 1, "", f"can't find session: {name}"))
        if self.fail_on and sub == self.fail_on:
            return subprocess.CompletedProcess(argv, 1, "", f"{sub} exploded")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def launches(self):
        return [e for a, e in zip(self.calls, self.envs)
                if a[0] == "bash" and a[1].endswith("launch-worker-session.sh")]

class FakeTmuxUnsureAfterLaunch(FakeTmux):
    """Answers "absent" before the launch and "cannot tell" after it — a tmux
    server that goes away mid-spawn. Reading the second answer as absent is
    what lets a rollback delete a worker that may be running."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.launched = False

    def __call__(self, argv, **kw):
        if argv[0] == "tmux" and "has-session" in argv:
            self.calls.append(argv)
            if self.launched:
                return subprocess.CompletedProcess(argv, 1, "", "error connecting to server")
            return subprocess.CompletedProcess(argv, 1, "", "can't find session: x")
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            self.launched = True
            self.calls.append(argv); self.envs.append(dict(kw.get("env") or {}))
            return subprocess.CompletedProcess(argv, 1, "", "did not come up within ~5s")
        return super().__call__(argv, **kw)


class FakeTmuxCannotAnswer(FakeTmux):
    """tmux cannot answer at all: the precondition must refuse, not mint."""
    def __call__(self, argv, **kw):
        if argv[0] == "tmux" and "has-session" in argv:
            self.calls.append(argv)
            return subprocess.CompletedProcess(argv, 2, "", "error connecting to server")
        return super().__call__(argv, **kw)


class FakeTmuxSlowStart(FakeTmux):
    """A launcher that creates the session and THEN reports failure.

    The real one does this when its readiness probe times out: the pane is up,
    the exit status is non-zero. A fake that returns before starting anything
    cannot distinguish rollback-is-safe from rollback-destroys-a-live-worker.
    """
    def __call__(self, argv, **kw):
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            self.calls.append(argv)
            self.envs.append(dict(kw.get("env") or {}))
            self.existing.add((kw.get("env") or {}).get("SUTANDO_TMUX_SESSION", ""))
            return subprocess.CompletedProcess(argv, 1, "", "did not come up within ~5s")
        return super().__call__(argv, **kw)



class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.ws = Path(self._t.name)
        self.la = self.ws / "LaunchAgents"
        real_ensure = sw.ensure_remedy_timer
        patcher = mock.patch.object(
            sw, "ensure_remedy_timer",
            side_effect=lambda ws, repo, **kw: real_ensure(ws, repo, launch_agents=self.la, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)


class TestPlan(Base):
    def test_plan_creates_nothing(self):
        p = sw.plan(self.ws, REPO)
        self.assertFalse(Path(p["delivery_dir"]).exists())
        self.assertFalse((self.ws / "state" / "workers").exists())

    def test_the_tmux_name_comes_from_the_id(self):
        p = sw.plan(self.ws, REPO)
        self.assertEqual(p["tmux"]["session_name"], f"sutando-worker-{p['worker_id']}")

    def test_the_watcher_is_pointed_at_the_workers_own_folder(self):
        p = sw.plan(self.ws, REPO)
        self.assertEqual(p["env"]["SUTANDO_TASKS_DIR"], p["delivery_dir"])
        self.assertEqual(p["env"]["SUTANDO_WORKSPACE_DIR"], str(self.ws))
        self.assertIn(p["worker_id"], p["env"]["SUTANDO_TASKS_DIR"])

    def test_working_directory_is_separate_from_the_delivery_directory(self):
        p = sw.plan(self.ws, REPO, cwd="/dev/proj")
        self.assertEqual(p["cwd"], "/dev/proj")
        self.assertNotIn("/dev/proj", p["delivery_dir"])
        self.assertEqual(p["env"]["SUTANDO_CODEX_WORKING_DIR"], "/dev/proj")


class TestRefusals(Base):
    def test_refuses_when_the_sentinel_is_not_per_instance(self):
        """Spawning there corrupts the CORE's stamp, not the worker's."""
        with self.assertRaises(sw.SpawnRefused) as e:
            sw.spawn(self.ws, "/nonexistent-checkout", runner=FakeTmux())
        self.assertIn("sentinel", str(e.exception).lower())

    def test_a_refusal_creates_nothing(self):
        with self.assertRaises(sw.SpawnRefused):
            sw.spawn(self.ws, "/nonexistent-checkout", runner=FakeTmux())
        self.assertFalse((self.ws / "deliveries").exists())
        self.assertFalse((self.ws / "state" / "workers").exists())

    def test_refuses_a_tmux_name_already_taken(self):
        """Ids are minted, so a real collision is vanishing — but if the name is
        taken, adopting the existing session would hand this worker someone
        else's pane."""
        probe = sw.plan(self.ws, REPO)
        t = FakeTmux(existing=[probe["tmux"]["session_name"]])
        import worker_identity as _wi
        orig = _wi.new_worker_id
        _wi.new_worker_id = lambda: probe["worker_id"]      # force the collision
        try:
            with self.assertRaises(sw.SpawnRefused) as e:
                sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
            self.assertIn("already exists", str(e.exception))
        finally:
            _wi.new_worker_id = orig
        # Detected BEFORE the first durable write: no record, no current.json, no inbox.
        self.assertFalse(wi.worker_dir(self.ws, probe["worker_id"]).exists())
        self.assertFalse(wi.current_path(self.ws, probe["worker_id"]).exists())
        self.assertFalse(Path(probe["delivery_dir"]).exists())
        self.assertFalse(any(a[0] == "bash" and a[1].endswith("launch-worker-session.sh") for a in t.calls))

    def test_a_launcher_failure_surfaces_rather_than_half_creating(self):
        with self.assertRaises(sw.SpawnRefused) as e:
            sw.spawn(self.ws, REPO, runner=FakeTmux(fail_on="launcher"),
                     require_sentinel=False)
        self.assertIn("did not come up", str(e.exception))


class TestAutomaticRemedyTimer(Base):
    def _ensure_as_macos(self, runner):
        # The CI runner is Linux. Exercise macOS's real timer decision logic,
        # while Base redirects every plist into this test's temporary folder.
        with mock.patch.object(sys, "platform", "darwin"):
            return sw.ensure_remedy_timer(self.ws, REPO, runner=runner)

    def test_an_unreadable_workspace_timer_is_not_replaced(self):
        path = sw.prt.plist_path(self.ws, self.la)
        path.parent.mkdir(parents=True)
        path.write_text("not a plist")
        runner = FakeTmux()
        out = self._ensure_as_macos(runner)
        self.assertTrue(out["conflict"])
        self.assertIn("unreadable timer", out["why"])
        self.assertEqual(path.read_text(), "not a plist")
        self.assertFalse(any(c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")
                             for c in runner.calls))

    def test_a_loaded_workspace_timer_with_no_plist_is_not_replaced(self):
        runner = FakeTmux()
        target = sw.prt.service_target(self.ws)
        runner.loaded.add(target)
        out = self._ensure_as_macos(runner)
        self.assertTrue(out["conflict"])
        self.assertIn("loaded timer with no readable plist", out["why"])
        self.assertIn(target, runner.loaded)
        self.assertFalse(any(c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")
                             for c in runner.calls))

    def test_an_unreadable_legacy_timer_is_not_migrated(self):
        path = sw.prt.legacy_plist_path(self.la)
        path.parent.mkdir(parents=True)
        path.write_text("not a plist")
        runner = FakeTmux()
        out = self._ensure_as_macos(runner)
        self.assertTrue(out["conflict"])
        self.assertIn("legacy timer with no readable target", out["why"])
        self.assertEqual(path.read_text(), "not a plist")
        self.assertFalse(any(c[0] == "launchctl" and c[1] in ("bootout", "bootstrap")
                             for c in runner.calls))


class TestSpawn(Base):
    def test_all_four_parts_exist(self):
        t = FakeTmux()
        got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        if sys.platform == "darwin":
            self.assertEqual(Path(got["remedy_timer"]["plist"]).parent, self.la)
        w = got["worker_id"]
        self.assertTrue((self.ws / "deliveries" / w).is_dir(), "delivery folder")
        self.assertEqual(len(wi.sessions(self.ws, w)), 1, "lineage")
        self.assertEqual(len(wi.incarnations(self.ws, w)), 1, "run history")
        self.assertTrue(sw.session_exists(got["tmux"]["session_name"], runner=t), "tmux")

    def test_the_runtime_is_the_cores_launcher_under_worker_env(self):
        """No bare watcher in the pane: the agent starts its own, as the core
        does, so the session can both receive work and answer it."""
        t = FakeTmux()
        got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        envs = t.launches()
        self.assertEqual(len(envs), 1)
        env = envs[0]
        self.assertEqual(env["SUTANDO_TMUX_SESSION"], got["tmux"]["session_name"])
        self.assertEqual(env["SUTANDO_INSTANCE_ID"], got["worker_id"])
        self.assertEqual(env["SUTANDO_TASKS_DIR"], got["delivery_dir"])
        self.assertEqual(env["SUTANDO_WORKSPACE_DIR"], str(self.ws))
        self.assertEqual(env["SUTANDO_CLAUDE_SESSION_ID"], got["runtime_session_id"])
        self.assertFalse(any("send-keys" in c for c in t.calls))

    def test_the_worker_stamps_its_own_id_not_the_cores(self):
        """Direct posts (say/mention/notify) stamp SUTANDO_WORKER_ID, falling back
        to worker-<SUTANDO_CORE_ID>; pool delivery stamps the bare worker id. A
        core id inherited from the spawner made the two paths name two workers."""
        t = FakeTmux()
        with mock.patch.dict(os.environ, {"SUTANDO_CORE_ID": "legacy",
                                          "SUTANDO_CORE_POOL_SIZE": "3",
                                          "SUTANDO_WORKER_SEAT": "2"}):
            got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        env = t.launches()[0]
        self.assertEqual(env["SUTANDO_WORKER_ID"], got["worker_id"])
        self.assertEqual(env["SUTANDO_WORKER_ID"], env["SUTANDO_INSTANCE_ID"])
        for core_only in ("SUTANDO_CORE_ID", "SUTANDO_CORE_POOL_SIZE", "SUTANDO_WORKER_SEAT"):
            self.assertNotIn(core_only, env)

    def test_the_launcher_is_told_the_run_it_starts(self):
        """A Codex seat stamps this id on its declaration, so a later TUI run under the same
        session name is not mistaken for the seat."""
        t = FakeTmux()
        got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        env = t.launches()[0]
        (run,) = wi.incarnations(self.ws, got["worker_id"])
        self.assertEqual(env["SUTANDO_WORKER_INCARNATION_ID"], run["incarnation_id"])

    def test_a_codex_recovery_names_its_new_run_not_the_previous_one(self):
        wid = "d" * 32
        wi.create_worker(self.ws, runtime="codex", worker_id=wid, cwd=str(REPO))
        (first,) = wi.incarnations(self.ws, wid)
        wi.end_incarnation(self.ws, wid, first["incarnation_id"], "crashed")
        t = FakeTmux(runtime="codex")
        with mock.patch.object(sw.pr, "load_roster",
                               return_value={"workers": {wid: {"runtime": "codex"}}}):
            sw.spawn(self.ws, REPO, runtime="codex", existing_worker_id=wid,
                     runner=t, require_sentinel=False)
        env = t.launches()[0]
        newest = wi.incarnations(self.ws, wid)[-1]
        self.assertEqual(env["SUTANDO_WORKER_INCARNATION_ID"], newest["incarnation_id"])
        self.assertNotEqual(newest["incarnation_id"], first["incarnation_id"])

    def test_a_codex_recovery_that_loses_the_session_closes_its_run(self):
        """A competing launch won the session name between the probe and the launcher: the
        losing attempt's run is closed, so the open run stays the winner's (pool_sessions)."""
        wid = "e" * 32
        wi.create_worker(self.ws, runtime="codex", worker_id=wid, cwd=str(REPO))
        (first,) = wi.incarnations(self.ws, wid)
        wi.end_incarnation(self.ws, wid, first["incarnation_id"], "crashed")

        class LosesTheName(FakeTmux):
            def __call__(self, argv, **kw):
                if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
                    self.calls.append(argv); self.envs.append(dict(kw.get("env") or {}))
                    self.existing.add(kw["env"]["SUTANDO_TMUX_SESSION"])
                    return subprocess.CompletedProcess(argv, sw.LAUNCH_LOST, "", "another launch holds it")
                return super().__call__(argv, **kw)

        t = LosesTheName(runtime="codex")
        with mock.patch.object(sw.pr, "load_roster",
                               return_value={"workers": {wid: {"runtime": "codex"}}}):
            with self.assertRaisesRegex(sw.SpawnRefused, "another launch holds"):
                sw.spawn(self.ws, REPO, runtime="codex", existing_worker_id=wid,
                         runner=t, require_sentinel=False)
        losing = wi.incarnations(self.ws, wid)[-1]
        self.assertEqual(losing["incarnation_id"], t.launches()[0]["SUTANDO_WORKER_INCARNATION_ID"])
        self.assertEqual(losing["end_reason"], "superseded")
        self.assertTrue(wi.worker_dir(self.ws, wid).is_dir())

    def test_a_lost_code_with_no_session_is_an_ordinary_failure(self):
        class LostButNothingThere(FakeTmux):
            def __call__(self, argv, **kw):
                if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
                    self.calls.append(argv); self.envs.append(dict(kw.get("env") or {}))
                    return subprocess.CompletedProcess(argv, sw.LAUNCH_LOST, "", "new-session failed")
                return super().__call__(argv, **kw)

        with self.assertRaisesRegex(sw.SpawnRefused, "the runtime launcher failed"):
            sw.spawn(self.ws, REPO, runner=LostButNothingThere(), require_sentinel=False)

    def test_two_competing_codex_launches_are_serialized(self):
        """A second spawn of the same worker while the first is inside its launcher is refused
        before it registers a run or reaches a launcher, so the open run is the first's."""
        wid = "f" * 32
        wi.create_worker(self.ws, runtime="codex", worker_id=wid, cwd=str(REPO))
        (first,) = wi.incarnations(self.ws, wid)
        wi.end_incarnation(self.ws, wid, first["incarnation_id"], "crashed")
        roster = {"workers": {wid: {"runtime": "codex"}}}
        ws, seen = self.ws, {}

        class CompetesDuringLaunch(FakeTmux):
            def __call__(self, argv, **kw):
                if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh") and not seen:
                    seen["rows"] = len(wi.incarnations(ws, wid))
                    try:
                        sw.spawn(ws, REPO, runtime="codex", existing_worker_id=wid,
                                 runner=FakeTmux(runtime="codex"), require_sentinel=False)
                    except sw.SpawnRefused as e:
                        seen["refused"] = str(e)
                    seen["rows_after"] = len(wi.incarnations(ws, wid))
                return super().__call__(argv, **kw)

        t = CompetesDuringLaunch(runtime="codex")
        with mock.patch.object(sw.pr, "load_roster", return_value=roster):
            sw.spawn(self.ws, REPO, runtime="codex", existing_worker_id=wid,
                     runner=t, require_sentinel=False)
        self.assertIn("is in progress", seen["refused"])
        self.assertEqual(seen["rows_after"], seen["rows"])
        self.assertEqual(len(t.launches()), 1)
        open_runs = [r for r in wi.incarnations(self.ws, wid) if r["ended_at"] is None]
        self.assertEqual([r["incarnation_id"] for r in open_runs],
                         [t.launches()[0]["SUTANDO_WORKER_INCARNATION_ID"]])

    def test_a_viewers_brief_shared_hold_is_waited_out(self):
        import fcntl
        import threading
        name = "sutando-worker-" + "a" * 32
        path = self.ws / "state" / "worker-launch" / f"{name}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
        fcntl.flock(fh, fcntl.LOCK_SH)
        threading.Timer(0.2, lambda: (fcntl.flock(fh, fcntl.LOCK_UN), fh.close())).start()
        with sw.launch_lock(self.ws, name, wait=2.0):
            pass

    def test_the_launch_lock_is_released_after_a_spawn(self):
        got = sw.spawn(self.ws, REPO, runner=FakeTmux(), require_sentinel=False)
        with sw.launch_lock(self.ws, got["tmux"]["session_name"]):
            pass

    def test_the_delivery_folder_matches_the_identity_record(self):
        """A record naming one id and a folder named another is a silent orphan."""
        got = sw.spawn(self.ws, REPO, runner=FakeTmux(), require_sentinel=False)
        self.assertEqual(Path(got["delivery_dir"]).name, got["worker_id"])
        self.assertEqual(wi.current(self.ws, got["worker_id"])["incarnation_id"],
                         got["incarnation_id"])

    def test_the_incarnation_carries_the_tmux_locator(self):
        got = sw.spawn(self.ws, REPO, runner=FakeTmux(), require_sentinel=False)
        inc = wi.incarnations(self.ws, got["worker_id"])[0]
        self.assertEqual(inc["tmux"]["session_name"], got["tmux"]["session_name"])

    def test_the_launch_record_names_the_run_it_was_written_for(self):
        import core_limit_hold
        got = sw.spawn(self.ws, REPO, runner=FakeTmux(), require_sentinel=False)
        seat = got["tmux"]["session_name"]
        self.assertEqual(core_limit_hold._launch_record(self.ws, seat).get("run"), got["incarnation_id"])
        self.assertEqual(core_limit_hold.seat_launch(self.ws, seat, "another-run"), (None, None))

    def test_two_workers_do_not_collide(self):
        t = FakeTmux()
        a = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        b = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        self.assertNotEqual(a["worker_id"], b["worker_id"])
        self.assertNotEqual(a["delivery_dir"], b["delivery_dir"])
        self.assertNotEqual(a["tmux"]["session_name"], b["tmux"]["session_name"])

    def test_session_lookup_is_exact_not_prefix(self):
        """Without `=`, tmux prefix-matches and a short id hits another worker."""
        t = FakeTmux()
        sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        has = [c for c in t.calls if "has-session" in c][0]
        self.assertTrue(has[-1].startswith("="), has)

    def test_the_launcher_never_supervises_the_session(self):
        """launchd supervises the WATCHER; a restart is not a resume."""
        t = FakeTmux()
        sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        joined = " ".join(" ".join(c) for c in t.calls)
        for forbidden in ("respawn", "kill-session", "restart"):
            self.assertNotIn(forbidden, joined)


class TestRuntimeStartFailure(Base):
    def test_a_failed_launch_surfaces(self):
        """A worker with no runtime is the one state the invariant forbids —
        a folder nobody reads — so it must raise rather than return."""
        with self.assertRaises(sw.SpawnRefused) as e:
            sw.spawn(self.ws, REPO, runner=FakeTmux(fail_on="launcher"),
                     require_sentinel=False)
        self.assertIn("launcher failed", str(e.exception))

    def test_a_failed_launch_leaves_no_record_or_delivery_dir(self):
        """A refusal that leaves the record and delivery dir behind is not a
        refusal — it is an undisclosed worker the roster never learns about."""
        wid = "e" * 32
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRefused):
                sw.spawn(self.ws, REPO, runner=FakeTmux(fail_on="launcher"),
                         require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        self.assertFalse((self.ws / "state" / "workers" / wid).exists())
        self.assertFalse((self.ws / "deliveries" / wid).exists())


    def test_a_failed_launch_that_left_a_live_session_keeps_the_worker(self):
        """Rollback is only safe when nothing is running. A launcher that fails
        AFTER starting the pane leaves a worker holding its inbox; deleting its
        records then strips a live worker instead of refusing cleanly."""
        wid = "f" * 32
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRetained) as e:
                sw.spawn(self.ws, REPO, runner=FakeTmuxSlowStart(),
                         require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        self.assertTrue((self.ws / "state" / "workers" / wid).exists())
        self.assertTrue((self.ws / "deliveries" / wid).exists())
        self.assertEqual(e.exception.worker_id, wid)
        self.assertIn(wid, str(e.exception))
        self.assertIn("KEPT", str(e.exception))
        self.assertIn("attach", str(e.exception))

    def test_a_retained_worker_records_its_launch_for_its_own_run(self):
        import core_limit_hold
        wid = "a" * 32
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRetained):
                sw.spawn(self.ws, REPO, runner=FakeTmuxSlowStart(), require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        run = wi.current(self.ws, wid)["incarnation_id"]
        self.assertEqual(core_limit_hold._launch_record(self.ws, wi.tmux_session_name(wid)).get("run"), run)

    def test_a_retained_worker_is_still_a_refusal_to_every_caller(self):
        """Callers catch SpawnRefused; a retained worker must not slip past them
        as a success, only carry more detail."""
        self.assertTrue(issubclass(sw.SpawnRetained, sw.SpawnRefused))
        orig, wi.new_worker_id = wi.new_worker_id, lambda: "9" * 32
        try:
            with self.assertRaises(sw.SpawnRefused):
                sw.spawn(self.ws, REPO, runner=FakeTmuxSlowStart(),
                         require_sentinel=False)
        finally:
            wi.new_worker_id = orig

    def test_retained_guidance_uses_shared_formatter_without_changing_coordinates(self):
        socket = "/tmp/worker's $literal socket"
        wid = "8" * 32
        with mock.patch.object(wi, "new_worker_id", return_value=wid), \
                mock.patch.object(sw, "attach_command", return_value="formatted attach") as fmt:
            with self.assertRaises(sw.SpawnRetained) as caught:
                sw.spawn(self.ws, REPO, socket=socket, runner=FakeTmuxSlowStart(),
                         require_sentinel=False)
        name = wi.tmux_session_name(wid)
        fmt.assert_called_once_with(socket, name)
        self.assertIn("Attach with `formatted attach`", str(caught.exception))
        self.assertEqual(caught.exception.tmux_socket, socket)
        self.assertEqual(caught.exception.tmux_session, name)
        self.assertEqual(caught.exception.worker_id, wid)
        self.assertEqual(caught.exception.delivery_dir, str(self.ws / "deliveries" / wid))


    def test_an_unanswerable_tmux_probe_keeps_the_worker(self):
        """F2: unknown is not absent. With the session's state unknown after a
        failed launch, deleting the records risks stripping a live worker."""
        wid = "a" * 32
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRetained):
                sw.spawn(self.ws, REPO, runner=FakeTmuxUnsureAfterLaunch(),
                         require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        self.assertTrue((self.ws / "state" / "workers" / wid).exists())
        self.assertTrue((self.ws / "deliveries" / wid).exists())


    def test_an_unanswerable_probe_refuses_before_minting_anything(self):
        """Fail closed at the precondition too, and say which of the two it is."""
        before = set((self.ws / "state" / "workers").glob("*")) if (self.ws / "state" / "workers").exists() else set()
        with self.assertRaises(sw.SpawnRefused) as e:
            sw.spawn(self.ws, REPO, runner=FakeTmuxCannotAnswer(), require_sentinel=False)
        self.assertIn("could not say whether", str(e.exception))
        after = set((self.ws / "state" / "workers").glob("*")) if (self.ws / "state" / "workers").exists() else set()
        self.assertEqual(before, after)

    def test_the_probe_reports_three_states(self):
        """Absence is tmux's MESSAGE, matched by the shared probe; an exit 1
        with any other message is a client the server refused, not an answer."""
        class R:
            def __init__(self, rc, err=""): self.rc, self.err = rc, err
            def __call__(self, argv, **kw):
                return subprocess.CompletedProcess(argv, self.rc, "", self.err)
        self.assertEqual(sw.session_state("n", "/tmp/s", R(0)), "exists")
        self.assertEqual(sw.session_state("n", "/tmp/s", R(1, "can't find session: =n")), "absent")
        self.assertEqual(sw.session_state("n", "/tmp/s", R(1, "no server running on /tmp/s")), "absent")
        self.assertEqual(sw.session_state("n", "/tmp/s", R(1, "Permission denied")), "unknown")
        self.assertEqual(sw.session_state("n", "/tmp/s", R(1)), "unknown")
        self.assertEqual(sw.session_state("n", "/tmp/s", R(2, "server exited unexpectedly")), "unknown")
        self.assertEqual(sw.session_probe("n", "/tmp/s", R(1, "Permission denied"))[1],
                         "tmux exited 1: Permission denied")

    def test_a_launcher_failure_with_no_session_still_rolls_back(self):
        """The other polarity: a definite absence still cleans up."""
        wid = "b" * 32
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRefused):
                sw.spawn(self.ws, REPO, runner=FakeTmux(fail_on="launcher"),
                         require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        self.assertFalse((self.ws / "state" / "workers" / wid).exists())

    def test_the_recorded_session_id_is_the_one_the_runtime_is_told(self):
        """Lineage is only truthful if the id in the record IS the CLI session."""
        t = FakeTmux()
        got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        sessions = wi.sessions(self.ws, got["worker_id"])
        self.assertEqual(sessions[0]["session_id"], t.launches()[0]["SUTANDO_CLAUDE_SESSION_ID"])

    def test_the_worker_runs_the_runtime_the_core_is_configured_for(self):
        """No --runtime selection in the launcher argv: WORKER_MODE_RUNTIMES
        below is the only adapter that ever had worker mode, so `runtime` is
        recorded for the plan's own callers but the launcher itself needs no
        flag to know which one it is."""
        t = FakeTmux(runtime="claude")
        got = sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        self.assertEqual(got["runtime"], "claude")
        argv = [c for c in t.calls if c[0] == "bash" and c[1].endswith("launch-worker-session.sh")][0]
        self.assertNotIn("--runtime", argv)

    def test_a_codex_worker_gets_its_runtime_and_folder_without_claude_session_env(self):
        t = FakeTmux(runtime="codex")
        got = sw.spawn(self.ws, REPO, cwd="/dev/project", runner=t,
                       require_sentinel=False)
        env = t.launches()[0]
        self.assertEqual(got["runtime"], "codex")
        self.assertIsNone(got["runtime_session_id"])
        self.assertEqual(env["SUTANDO_WORKER_RUNTIME"], "codex")
        self.assertEqual(env["SUTANDO_CODEX_WORKING_DIR"], "/dev/project")
        self.assertEqual(env["SUTANDO_TASKS_DIR"], got["delivery_dir"])
        self.assertNotIn("SUTANDO_CLAUDE_SESSION_ID", env)
        self.assertNotIn("SUTANDO_CLAUDE_RESUME", env)
        self.assertEqual(wi.sessions(self.ws, got["worker_id"]), [])

    def test_codex_resume_refuses_before_any_identity_write(self):
        t = FakeTmux(runtime="codex")
        with self.assertRaises(sw.SpawnRefused):
            sw.spawn(self.ws, REPO, runtime="codex", resume="unrecorded-id",
                     runner=t, require_sentinel=False)
        self.assertFalse((self.ws / "state" / "workers").exists())
        self.assertFalse((self.ws / "deliveries").exists())


class TestWorkerIdRecoveryRefusals(Base):
    def test_only_codex_can_restart_by_worker_id(self):
        wid = "a" * 32
        runner = FakeTmux()
        with self.assertRaisesRegex(sw.SpawnRefused, "only supported for Codex"):
            sw.spawn(self.ws, REPO, runtime="claude", existing_worker_id=wid,
                     runner=runner, require_sentinel=False)
        self.assertFalse(wi.worker_dir(self.ws, wid).exists())
        self.assertFalse(any(c[0] == "bash" and c[1].endswith("launch-worker-session.sh")
                             for c in runner.calls))

    def test_codex_recovery_requires_an_identity_record(self):
        wid = "b" * 32
        runner = FakeTmux(runtime="codex")
        with self.assertRaisesRegex(sw.SpawnRefused, "no identity record"):
            sw.spawn(self.ws, REPO, runtime="codex", existing_worker_id=wid,
                     runner=runner, require_sentinel=False)
        self.assertFalse(Path(sw.plan(self.ws, REPO, runtime="codex",
                                      worker_id=wid)["delivery_dir"]).exists())
        self.assertFalse(any(c[0] == "bash" and c[1].endswith("launch-worker-session.sh")
                             for c in runner.calls))

    def test_codex_recovery_requires_a_codex_roster_row(self):
        wid = "c" * 32
        wi.create_worker(self.ws, runtime="codex", worker_id=wid, cwd=str(REPO))
        record = wi.incarnations_path(self.ws, wid).read_bytes()
        runner = FakeTmux(runtime="codex")
        for roster in (None, {"workers": {wid: {"runtime": "claude"}}}):
            with self.subTest(roster=roster), mock.patch.object(sw.pr, "load_roster",
                                                         return_value=roster):
                with self.assertRaisesRegex(sw.SpawnRefused, "not a rostered Codex worker"):
                    sw.spawn(self.ws, REPO, runtime="codex", existing_worker_id=wid,
                             runner=runner, require_sentinel=False)
                self.assertEqual(wi.incarnations_path(self.ws, wid).read_bytes(), record)
                self.assertFalse((self.ws / "deliveries" / wid).exists())
        self.assertFalse(any(c[0] == "bash" and c[1].endswith("launch-worker-session.sh")
                             for c in runner.calls))


class TestSentinelProbe(Base):
    def test_true_on_a_checkout_that_has_it(self):
        self.assertTrue(sw.per_instance_sentinel_supported(REPO))

    def test_false_on_a_checkout_without_it(self):
        fake = self.ws / "repo" / "src"
        fake.mkdir(parents=True)
        (fake / "util_paths.py").write_text("# no sentinel helper here\n")
        self.assertFalse(sw.per_instance_sentinel_supported(self.ws / "repo"))

    def test_false_on_a_checkout_that_only_SPELLS_it(self):
        """The probe reads a resolved path, not the source: one shared sentinel
        is refused however the function that returns it is named."""
        fake = self.ws / "shared" / "src"
        fake.mkdir(parents=True)
        (fake / "util_paths.py").write_text(
            "import sys\n"
            "def watcher_sentinel_path(state_dir, instance=None, agent=None):\n"
            "    return state_dir + '/watch-tasks-stream.pid'\n"
            "print(watcher_sentinel_path(sys.argv[2]))\n")
        self.assertFalse(sw.per_instance_sentinel_supported(self.ws / "shared"))

    def test_false_when_the_file_is_absent(self):
        self.assertFalse(sw.per_instance_sentinel_supported(self.ws / "nope"))


class TestRunner(Base):
    def test_the_real_runner_captures_output(self):
        r = sw._run(["echo", "hello"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("hello", r.stdout)


class TestSocketResolution(Base):
    def test_the_socket_is_read_at_call_time_not_import_time(self):
        """A module-level default binds at import, so a caller that sets the env
        afterwards silently targets the WRONG tmux server — which is how a test
        worker lands on the live core's socket."""
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": "/tmp/other.sock"}):
            self.assertEqual(sw.default_socket(), "/tmp/other.sock")
            p = sw.plan(self.ws, REPO)
            self.assertEqual(p["tmux"]["socket"], "/tmp/other.sock")

    def test_spawn_uses_the_env_socket(self):
        import os
        from unittest.mock import patch
        t = FakeTmux()
        with patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": "/tmp/other.sock"}):
            sw.spawn(self.ws, REPO, runner=t, require_sentinel=False)
        self.assertEqual(t.launches()[0]["SUTANDO_TMUX_SOCKET"], "/tmp/other.sock")
        for call in (c for c in t.calls if c[0] == "tmux"):
            self.assertEqual(call[2], "/tmp/other.sock", call)

    def test_an_explicit_socket_still_wins(self):
        t = FakeTmux()
        sw.spawn(self.ws, REPO, runner=t, require_sentinel=False, socket="/tmp/x.sock")
        self.assertEqual(t.launches()[0]["SUTANDO_TMUX_SOCKET"], "/tmp/x.sock")
        self.assertTrue(all(c[2] == "/tmp/x.sock" for c in t.calls if c[0] == "tmux"))


class TestCli(Base):
    def test_dry_run_prints_a_plan_and_creates_nothing(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sw.main(["--workspace", str(self.ws), "--repo", str(REPO), "--dry-run"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertIn("worker_id", out)
        self.assertFalse((self.ws / "deliveries").exists())

    def test_a_refusal_exits_2_and_says_why(self):
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            rc = sw.main(["--workspace", str(self.ws), "--repo", str(self.ws / "nope")])
        self.assertEqual(rc, 2)
        self.assertIn("refused", buf.getvalue())


class TestWorkerIsolation(Base):
    """What keeps N workers apart while they run one launcher."""

    def test_the_watcher_declares_its_own_instance(self):
        """Without it the worker resolves the core's (agent, instance) key and
        stamps the core's watcher sentinel, which #3875 alone does not stop."""
        t = FakeTmux()
        r = sw.spawn(self.ws, str(REPO), runner=t, require_sentinel=False)
        self.assertEqual(t.launches()[0]["SUTANDO_INSTANCE_ID"], r["worker_id"])

    def test_the_launcher_comes_from_the_repo_not_the_working_directory(self):
        """A relative path resolves against the session's cwd, so `cwd` would
        choose which code the worker runs, not just where it runs."""
        p = sw.plan(self.ws, "/anchor/repo", cwd="/some/other/checkout")
        self.assertEqual(p["cwd"], "/some/other/checkout")
        self.assertEqual(p["launcher_argv"],
                         ["bash", "/anchor/repo/skills/worker-pool/scripts/launch-worker-session.sh"])
        self.assertEqual(p["env"]["SUTANDO_CLAUDE_WORKING_DIR"], "/some/other/checkout")

    def test_two_workers_declare_different_instances_and_sessions(self):
        t = FakeTmux()
        sw.spawn(self.ws, str(REPO), runner=t, require_sentinel=False)
        sw.spawn(self.ws, str(REPO), runner=t, require_sentinel=False)
        a, b = t.launches()
        for k in ("SUTANDO_INSTANCE_ID", "SUTANDO_TMUX_SESSION",
                  "SUTANDO_TASKS_DIR", "SUTANDO_CLAUDE_SESSION_ID"):
            self.assertNotEqual(a[k], b[k], k)

    def test_the_plan_uses_the_id_it_is_given(self):
        """The identity record is the authority; plan() must not mint a second
        id that is then thrown away."""
        p = sw.plan(self.ws, REPO, worker_id="a" * 32)
        self.assertEqual(p["worker_id"], "a" * 32)
        self.assertTrue(p["delivery_dir"].endswith("a" * 32))


class TestBootstrapSeam(Base):
    """The gate `/startup --worker` runs lives in THIS skill, so the core reaches
    it through env the spawner sets — never by naming a skill path."""

    def test_the_plan_names_this_skills_gate(self):
        gate = Path(sw.plan(self.ws, REPO)["env"]["SUTANDO_WORKER_BOOTSTRAP"])
        self.assertTrue(gate.is_file(), gate)
        self.assertEqual(gate.parent, Path(sw.__file__).resolve().parent)

    def test_the_named_gate_runs_and_decides(self):
        """Named, not just spelled: run what the plan points at and require a
        decision, so a rename that leaves a stale string is a failure."""
        gate = sw.plan(self.ws, REPO)["env"]["SUTANDO_WORKER_BOOTSTRAP"]
        r = subprocess.run([sys.executable, gate, "--instance", "", "--inbox", ""],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual((r.stdout or "").splitlines()[0], "unknown")

    def test_the_plan_names_the_resolver_the_inbox_requires(self):
        """`SUTANDO_TASKS_DIR` points at a delivery folder holding SENTINELS, so a
        worker with no resolver opens the zero-byte one instead of its task. The
        launcher only FORWARDS these, so the spawner must name them."""
        env = sw.plan(self.ws, REPO)["env"]
        self.assertEqual(env["SUTANDO_INBOX_KIND"], "deliveries",
                         "control: this test only matters while the inbox holds sentinels")
        for key in ("SUTANDO_INBOX_RESOLVER", "SUTANDO_POOL_DELIVERY_SCRIPT"):
            self.assertIn(key, env, f"the spawn plan does not name {key}")
            p = Path(env[key])
            self.assertTrue(p.is_file(), f"{key} -> {p} is not a file")
            self.assertEqual(p.parent, Path(sw.__file__).resolve().parent,
                             f"{key} must come from this skill, not a guessed path")

    def test_the_named_resolver_runs_and_refuses_a_non_sentinel(self):
        """Named, not just spelled: execute what the plan points at. A rename
        leaving a stale string passes the check above and fails here."""
        resolver = sw.plan(self.ws, REPO)["env"]["SUTANDO_INBOX_RESOLVER"]
        r = subprocess.run([resolver, str(self.ws / "tasks" / "not-a-sentinel")],
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, "a non-sentinel was accepted")
        self.assertEqual(r.stdout.strip(), "", "it printed a path for a non-sentinel")

    def test_the_launcher_forwards_both_rather_than_naming_them(self):
        """The worker's own launcher must not name a concrete skill path; it
        forwards what it is given. This is the other half of the contract the
        two cases above pin."""
        launcher = (REPO / "skills/worker-pool/scripts/launch-worker-session.sh").read_text(encoding="utf-8")
        for key in ("SUTANDO_INBOX_RESOLVER", "SUTANDO_POOL_DELIVERY_SCRIPT"):
            self.assertIn(f'"{key}=${key}"', launcher, f"the launcher does not forward {key}")

    def test_the_core_launcher_carries_none_of_this(self):
        """Stronger than "must not name a concrete skill path": since this
        forwarding moved into the worker's own launcher, core's launcher now
        names neither the keys nor any pool path at all."""
        core_launcher = (REPO / "src/agent/claude/cli/start-cli.sh").read_text(encoding="utf-8")
        session_launch = (REPO / "src/agent/claude/cli/session-launch.sh").read_text(encoding="utf-8")
        for key in ("SUTANDO_INBOX_RESOLVER", "SUTANDO_POOL_DELIVERY_SCRIPT", "SUTANDO_WATCHER_CMD"):
            self.assertNotIn(key, core_launcher, f"core's launcher still names {key}")
            self.assertNotIn(key, session_launch, f"the shared session helper still names {key}")
        self.assertNotIn("skills/worker-pool", core_launcher)
        self.assertNotIn("skills/worker-pool", session_launch)

    def test_the_core_startup_skill_names_the_env_not_a_path(self):
        """The core boots with this skill absent, so its own `/startup` carries
        no path into it. Prose may name the skill; a runnable path may not."""
        skill = (REPO / "skills" / "startup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("$SUTANDO_WORKER_BOOTSTRAP", skill)
        self.assertNotIn("skills/worker-pool", skill)
        # The scan is live: the core launcher's own suite reaches this skill by
        # path on purpose, and the same needle finds it there.
        control = REPO / "tests" / "skills" / "worker-pool" / "launch-worker-session-env-forwarded.test.sh"
        self.assertIn("skills/worker-pool", control.read_text(encoding="utf-8"))


class FakeTmuxRefusedAfterLaunch(FakeTmux):
    """tmux exits 1 after the failed launch, but with a message that is NOT
    absence -- a refused client. Read by exit code alone this is "no session",
    and the rollback that follows deletes a worker that may be running."""
    def __init__(self, message, *a, **kw):
        super().__init__(*a, **kw)
        self.message, self.launched = message, False

    def __call__(self, argv, **kw):
        if argv[0] == "tmux" and "has-session" in argv:
            self.calls.append(argv)
            if self.launched:
                return subprocess.CompletedProcess(argv, 1, "", self.message)
            return subprocess.CompletedProcess(argv, 1, "", "can't find session: x")
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            self.launched = True
            self.calls.append(argv); self.envs.append(dict(kw.get("env") or {}))
            return subprocess.CompletedProcess(argv, 1, "", "did not come up within ~5s")
        return super().__call__(argv, **kw)


class TestRollbackNeedsDefinitiveAbsence(Base):
    """Rollback of the identity and inbox only on the shared probe's definitive
    False; an rc 1 the probe does not recognise retains, and says why."""

    def _spawn_with(self, runner, wid):
        orig, wi.new_worker_id = wi.new_worker_id, lambda: wid
        try:
            with self.assertRaises(sw.SpawnRefused) as e:
                sw.spawn(self.ws, REPO, runner=runner, require_sentinel=False)
        finally:
            wi.new_worker_id = orig
        return e.exception

    def test_rc1_permission_denied_retains_the_worker(self):
        wid = "1" * 32
        e = self._spawn_with(FakeTmuxRefusedAfterLaunch("Permission denied"), wid)
        self.assertIsInstance(e, sw.SpawnRetained)
        self.assertTrue(wi.worker_dir(self.ws, wid).exists())
        self.assertTrue(wi.current_path(self.ws, wid).exists())
        self.assertTrue((self.ws / "deliveries" / wid).exists())
        self.assertIn("could not be checked", str(e))
        self.assertIn("Permission denied", str(e))

    def test_rc1_with_no_message_retains_the_worker(self):
        wid = "2" * 32
        e = self._spawn_with(FakeTmuxRefusedAfterLaunch(""), wid)
        self.assertIsInstance(e, sw.SpawnRetained)
        self.assertTrue(wi.worker_dir(self.ws, wid).exists())
        self.assertTrue((self.ws / "deliveries" / wid).exists())

    def test_a_genuine_missing_session_answer_rolls_back(self):
        wid = "3" * 32
        e = self._spawn_with(FakeTmuxRefusedAfterLaunch("can't find session: x"), wid)
        self.assertNotIsInstance(e, sw.SpawnRetained)
        self.assertFalse(wi.worker_dir(self.ws, wid).exists())
        self.assertFalse((self.ws / "deliveries" / wid).exists())

    def test_a_dead_server_answer_rolls_back(self):
        wid = "4" * 32
        e = self._spawn_with(FakeTmuxRefusedAfterLaunch("no server running on /tmp/s"), wid)
        self.assertNotIsInstance(e, sw.SpawnRetained)
        self.assertFalse(wi.worker_dir(self.ws, wid).exists())
        self.assertFalse((self.ws / "deliveries" / wid).exists())

    def test_the_precondition_probe_refuses_on_an_unrecognised_rc1(self):
        """The same tri-state at the front: rc 1 / Permission denied is not
        "absent", so nothing is minted over a session that may exist."""
        class Refused(FakeTmux):
            def __call__(self, argv, **kw):
                if argv[0] == "tmux" and "has-session" in argv:
                    return subprocess.CompletedProcess(argv, 1, "", "Permission denied")
                return super().__call__(argv, **kw)
        wid = "5" * 32
        e = self._spawn_with(Refused(), wid)
        self.assertIn("could not say whether", str(e))
        self.assertIn("Permission denied", str(e))
        self.assertFalse(wi.worker_dir(self.ws, wid).exists())
        self.assertFalse((self.ws / "deliveries" / wid).exists())


if __name__ == "__main__":
    unittest.main(verbosity=0)
