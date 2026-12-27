#!/usr/bin/env python3
"""Resuming a worker keeps its identity; only the run is new.

A reboot kills every worker process and leaves the records and the runtime
transcripts intact. Bringing one back must therefore NOT mint a new worker:
the owner's stable handles -- the worker id, its label, its delivery folder --
are what she addresses and binds rooms to, so a "resume" that allocates a new
id is a fresh worker wearing the same transcript, and every binding that names
the old id still points at nothing.

So the invariant under test is: resume reuses worker_id, label and inbox, adds
one incarnation to the EXISTING record, and hands the runtime --resume for the
recorded session -- while a fresh spawn keeps allocating a new id as before.

Run: python3 tests/skills/worker-pool/spawn-worker-resume.test.py
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "skills/worker-pool/scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import spawn_worker as sw  # noqa: E402
import worker_identity as wi  # noqa: E402

_launcher = __import__("spawn-worker-launcher.test".replace(".test", "_test"), fromlist=["*"]) \
    if False else None  # the fakes are re-declared below rather than imported


class FakeTmux:
    """Same contract as the launcher suite's fake: records argv+env, answers
    has-session from a known set, and creates the session on launch."""

    def __init__(self, existing=(), runtime="claude"):
        import subprocess
        self._sp = subprocess
        self.calls, self.envs, self.existing, self.runtime = [], [], set(existing), runtime

    def __call__(self, argv, **kw):
        cp = self._sp.CompletedProcess
        self.calls.append(argv)
        self.envs.append(dict(kw.get("env") or {}))
        if argv[0] == "bash" and argv[1].endswith("sutando-config.sh"):
            return cp(argv, 0, self.runtime + "\n", "")
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            self.existing.add((kw.get("env") or {}).get("SUTANDO_TMUX_SESSION", ""))
            return cp(argv, 0, "Started detached.", "")
        sub = argv[3] if len(argv) > 3 else ""
        if sub == "has-session":
            name = argv[-1].lstrip("=")
            return (cp(argv, 0, "", "") if name in self.existing
                    else cp(argv, 1, "", f"can't find session: {name}"))
        return cp(argv, 0, "", "")

    def launches(self):
        return [e for a, e in zip(self.calls, self.envs)
                if a[0] == "bash" and a[1].endswith("launch-worker-session.sh")]


def _spawned(ws, repo, runner, label="alpha"):
    """One real spawn, so the resume acts on a record a real spawn produced."""
    return sw.spawn(ws, repo, cwd=str(repo), socket="/tmp/t.sock", label=label,
                    runner=runner, require_sentinel=False)


class HermeticSpawnTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.la = self.ws / "LaunchAgents"
        self.repo = REPO
        real_ensure = sw.ensure_remedy_timer

        def ensure_in_temp(workspace, repo, **kw):
            return real_ensure(workspace, repo, launch_agents=self.la, **kw)

        patcher = mock.patch.object(sw, "ensure_remedy_timer", side_effect=ensure_in_temp)
        patcher.start()
        self.addCleanup(patcher.stop)


class ResumeRuntimeSelection(HermeticSpawnTest):
    def seed_claude(self, runner, cwd=None):
        return sw.spawn(self.ws, self.repo, runtime="claude", cwd=str(cwd or self.repo),
                        runner=runner, require_sentinel=False)

    def snapshot(self):
        return {str(p.relative_to(self.ws)): p.read_bytes()
                for p in self.ws.rglob("*") if p.is_file()}

    def test_resume_uses_recorded_runtime_and_preserves_identity_under_codex_core(self):
        t = FakeTmux(runtime="codex")
        project, later = self.ws / "project", self.ws / "later-project"
        project.mkdir()
        later.mkdir()
        first = self.seed_claude(t, cwd=project)
        wid, sid = first["worker_id"], first["runtime_session_id"]
        sw.pr.register_worker(self.ws, wid, "Mars-the-product-dev", runtime="claude")
        inbox_entry = Path(first["delivery_dir"]) / "pending-delivery"
        inbox_entry.write_text("pending")
        wi.record_session(self.ws, wid, "later-session", runtime="claude",
                          relation=wi.RELATION_NEW, cwd=str(later))
        lineage = wi.sessions(self.ws, wid)
        t.existing.clear()

        again = sw.spawn(self.ws, self.repo, resume=sid,
                         runner=t, require_sentinel=False)

        self.assertEqual(again["runtime"], "claude")
        self.assertEqual(again["cwd"], str(project))
        self.assertEqual(again["worker_id"], wid)
        self.assertEqual(again["runtime_session_id"], sid)
        self.assertEqual(again["label"], "Mars-the-product-dev")
        self.assertEqual(again["delivery_dir"], first["delivery_dir"])
        self.assertEqual(inbox_entry.read_text(), "pending")
        self.assertEqual(t.launches()[-1]["SUTANDO_WORKER_RUNTIME"], "claude")
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_WORKING_DIR"], str(project))
        self.assertEqual(t.launches()[-1]["SUTANDO_TASKS_DIR"], first["delivery_dir"])
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_RESUME"], sid)
        self.assertFalse(t.launches()[-1].get("SUTANDO_CLAUDE_SESSION_ID"))
        self.assertEqual(wi.sessions(self.ws, wid), lineage)
        self.assertEqual(len(lineage), 2)
        self.assertEqual(len(wi.incarnations(self.ws, wid)), 2)
        self.assertEqual([p.name for p in (self.ws / "state/workers").iterdir()], [wid])

    def test_each_claude_run_records_the_account_it_launched_under(self):
        """The seat's limit hold is bound to it (core_limit_hold.running_account), run by run."""
        sys.path.insert(0, str(REPO / "src"))
        import core_limit_hold as clh
        t = FakeTmux(runtime="claude")
        with mock.patch.object(clh, "account_fingerprint", return_value="acct-aaaa"):
            first = self.seed_claude(t)
        seat = wi.tmux_session_name(first["worker_id"])
        self.assertEqual(clh.running_account(self.ws, seat), "acct-aaaa")
        t.existing.clear()
        with mock.patch.object(clh, "account_fingerprint", return_value=None):
            sw.spawn(self.ws, self.repo, runtime="claude", resume=first["runtime_session_id"], runner=t,
                     require_sentinel=False)
        self.assertIsNone(clh.running_account(self.ws, seat), "an unread account never leaves the last run's")
        self.assertEqual([r.get("account") for r in wi.incarnations(self.ws, first["worker_id"])], [None, None])

    def test_a_sign_in_that_changes_during_the_launch_is_recorded_as_unknown(self):
        """Read before and after the launcher: the CLI may have loaded either account, so neither is kept."""
        sys.path.insert(0, str(REPO / "src"))
        import core_limit_hold as clh
        t = FakeTmux(runtime="claude")
        with mock.patch.object(clh, "account_fingerprint", side_effect=["acct-old", "acct-new"]):
            first = self.seed_claude(t)
        seat = wi.tmux_session_name(first["worker_id"])
        self.assertIsNone(clh.running_account(self.ws, seat), "never the new account for an old-account CLI")
        t.existing.clear()
        with mock.patch.object(clh, "account_fingerprint", side_effect=["acct-old", "acct-old"]):
            sw.spawn(self.ws, self.repo, runtime="claude", resume=first["runtime_session_id"], runner=t,
                     require_sentinel=False)
        self.assertEqual(clh.running_account(self.ws, seat), "acct-old", "unchanged: the account read before")

    def test_a_kept_session_after_a_failed_launch_is_unknown_when_the_sign_in_changed(self):
        sys.path.insert(0, str(REPO / "src"))
        import core_limit_hold as clh

        class Retained(FakeTmux):
            def __call__(self, argv, **kw):
                out = super().__call__(argv, **kw)
                if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
                    return self._sp.CompletedProcess(argv, 1, "", "not ready in time")
                return out
        with mock.patch.object(clh, "account_fingerprint", side_effect=["acct-old", "acct-new"]), \
                self.assertRaises(sw.SpawnRetained) as cm:
            self.seed_claude(Retained(runtime="claude"))
        self.assertIsNone(clh.running_account(self.ws, cm.exception.tmux_session))

    def test_explicit_runtime_still_uses_the_recorded_folder(self):
        t = FakeTmux(runtime="codex")
        project = self.ws / "project"
        project.mkdir()
        first = self.seed_claude(t, cwd=project)
        t.existing.clear()

        again = sw.spawn(self.ws, self.repo, runtime="claude",
                         resume=first["runtime_session_id"], runner=t,
                         require_sentinel=False)

        self.assertEqual(again["cwd"], str(project))
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_WORKING_DIR"], str(project))

    def test_explicit_folder_overrides_the_recorded_folder(self):
        t = FakeTmux(runtime="codex")
        project, override = self.ws / "project", self.ws / "override"
        project.mkdir()
        override.mkdir()
        first = self.seed_claude(t, cwd=project)
        t.existing.clear()

        again = sw.spawn(self.ws, self.repo, resume=first["runtime_session_id"],
                         cwd=str(override), runner=t, require_sentinel=False)

        self.assertEqual(again["cwd"], str(override))
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_WORKING_DIR"], str(override))

    def test_empty_legacy_folder_falls_back_to_the_repository(self):
        t = FakeTmux(runtime="codex")
        legacy = wi.create_worker(self.ws, runtime="claude", cwd="",
                                  session_id="legacy-session")

        again = sw.spawn(self.ws, self.repo, resume=legacy["runtime_session_id"],
                         runner=t, require_sentinel=False)

        self.assertEqual(again["cwd"], str(self.repo))
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_WORKING_DIR"], str(self.repo))

    def test_runtime_comes_from_the_requested_session_not_the_latest_session(self):
        t = FakeTmux(runtime="codex")
        first = self.seed_claude(t)
        wi.record_session(self.ws, first["worker_id"], "later-codex-session",
                          runtime="codex", relation=wi.RELATION_NEW)
        t.existing.clear()

        again = sw.spawn(self.ws, self.repo, resume=first["runtime_session_id"],
                         runner=t, require_sentinel=False)

        self.assertEqual(again["runtime"], "claude")
        self.assertEqual(t.launches()[-1]["SUTANDO_CLAUDE_RESUME"],
                         first["runtime_session_id"])
        before, launch_count = self.snapshot(), len(t.launches())
        t.runtime = "claude"
        t.existing.clear()
        with self.assertRaisesRegex(sw.SpawnRefused, "Codex cannot resume"):
            sw.spawn(self.ws, self.repo, resume="later-codex-session",
                     runner=t, require_sentinel=False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(t.launches()), launch_count)

    def test_fresh_worker_keeps_core_runtime_and_drops_inherited_resume(self):
        t = FakeTmux(runtime="codex")
        first = self.seed_claude(t)
        with mock.patch.dict(os.environ, {
                "SUTANDO_CLAUDE_RESUME": first["runtime_session_id"],
                "SUTANDO_CLAUDE_SESSION_ID": first["runtime_session_id"]}):
            fresh = sw.spawn(self.ws, self.repo, runner=t, require_sentinel=False)

        self.assertEqual(fresh["runtime"], "codex")
        self.assertEqual(fresh["cwd"], str(self.repo))
        self.assertNotEqual(fresh["worker_id"], first["worker_id"])
        self.assertIsNone(fresh["runtime_session_id"])
        self.assertEqual(t.launches()[-1]["SUTANDO_WORKER_RUNTIME"], "codex")
        self.assertEqual(t.launches()[-1]["SUTANDO_CODEX_WORKING_DIR"], str(self.repo))
        self.assertFalse(t.launches()[-1].get("SUTANDO_CLAUDE_RESUME"))
        self.assertFalse(t.launches()[-1].get("SUTANDO_CLAUDE_SESSION_ID"))

    def test_explicit_codex_resume_refuses_without_launch_or_writes(self):
        t = FakeTmux(runtime="codex")
        first = self.seed_claude(t)
        t.existing.clear()
        before, launch_count = self.snapshot(), len(t.launches())

        with self.assertRaisesRegex(sw.SpawnRefused, "Codex cannot resume"):
            sw.spawn(self.ws, self.repo, runtime="codex",
                     resume=first["runtime_session_id"], runner=t, require_sentinel=False)

        self.assertEqual(len(t.launches()), launch_count)
        self.assertEqual(self.snapshot(), before)

    def test_unknown_session_refuses_without_launch_or_writes(self):
        t = FakeTmux(runtime="codex")
        for populated in (False, True):
            with self.subTest(populated=populated):
                if populated:
                    self.seed_claude(t)
                    t.existing.clear()
                before, launch_count = self.snapshot(), len(t.launches())
                with self.assertRaisesRegex(sw.SpawnRefused, "no worker.*lineage"):
                    sw.spawn(self.ws, self.repo, resume="unrecorded-session",
                             runner=t, require_sentinel=False)
                self.assertEqual(len(t.launches()), launch_count)
                self.assertEqual(self.snapshot(), before)
                if not populated:
                    self.assertFalse((self.ws / "state/workers").exists())

    def test_help_explains_fresh_and_resume_runtime_defaults(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            sw.main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("the core's configured runtime for fresh workers", help_text)
        self.assertIn("the recorded session's runtime for --resume", help_text)


class ResumeKeepsIdentity(HermeticSpawnTest):

    def test_resume_reuses_the_worker_id_and_inbox(self):
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        if sys.platform == "darwin":
            self.assertEqual(Path(first["remedy_timer"]["plist"]).parent, self.la,
                             "a resume test wrote a timer under the real LaunchAgents directory")
        else:
            self.assertEqual(first["remedy_timer"]["why"], "launchd is macOS-only")
        t.existing.clear()          # the reboot: records survive, processes do not

        again = sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                         runner=t, require_sentinel=False,
                         resume=first["runtime_session_id"])

        self.assertEqual(again["worker_id"], first["worker_id"],
                         "resume minted a NEW worker id; every binding naming the old "
                         "id now points at nothing")
        self.assertEqual(again["delivery_dir"], first["delivery_dir"],
                         "resume moved the inbox, so deliveries land where nobody reads")
        self.assertEqual(again["runtime_session_id"], first["runtime_session_id"],
                         "resume did not keep the recorded session")

    def test_resume_recovers_the_label_from_the_roster(self):
        """The owner's chosen name lives in the ROSTER (register_worker), not in
        the identity records, and she must not have to retype it per restart."""
        import pool_roster as pr
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        pr.register_worker(self.ws, first["worker_id"], "Mars-the-product-dev")
        t.existing.clear()
        again = sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                         runner=t, require_sentinel=False,
                         resume=first["runtime_session_id"])
        self.assertEqual(again["label"], "Mars-the-product-dev",
                         "the owner had to retype the label on every restart")

    def test_an_explicit_label_still_wins_over_the_roster(self):
        import pool_roster as pr
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        pr.register_worker(self.ws, first["worker_id"], "old-name")
        t.existing.clear()
        again = sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                         runner=t, require_sentinel=False, label="renamed",
                         resume=first["runtime_session_id"])
        self.assertEqual(again["label"], "renamed")

    def test_resume_hands_the_runtime_the_resume_env_not_a_new_session_id(self):
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        t.existing.clear()
        sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                 runner=t, require_sentinel=False, resume=first["runtime_session_id"])
        env = t.launches()[-1]
        self.assertEqual(env.get("SUTANDO_CLAUDE_RESUME"), first["runtime_session_id"],
                         "the launcher was not told to resume, so the history is lost")
        self.assertNotIn("SUTANDO_CLAUDE_SESSION_ID", sorted(k for k, v in env.items() if v),
                         "a session id alongside resume: start-cli prefers resume, but "
                         "sending both states two intents")

    def test_resume_adds_an_incarnation_rather_than_a_second_worker(self):
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        t.existing.clear()
        sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                 runner=t, require_sentinel=False, resume=first["runtime_session_id"])
        wid = first["worker_id"]
        self.assertEqual(len(wi.incarnations(self.ws, wid)), 2,
                         "a resumed run must be a second incarnation of one worker")
        self.assertEqual(len(wi.sessions(self.ws, wid)), 1,
                         "resume recorded a NEW session; it is the same conversation")
        self.assertEqual(len([d for d in (self.ws / "state/workers").iterdir()]), 1,
                         "a second worker directory was created")

    def test_resume_refuses_a_session_this_worker_never_had(self):
        t = FakeTmux()
        _spawned(self.ws, self.repo, t)
        t.existing.clear()
        with self.assertRaises(sw.SpawnRefused):
            sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                     runner=t, require_sentinel=False,
                     resume="ffffffff-0000-0000-0000-000000000000")

    def test_control_a_fresh_spawn_still_mints_a_new_worker(self):
        """The mutation control: if resume's branch swallowed the normal path,
        two plain spawns would share an id and this fails."""
        t = FakeTmux()
        a = _spawned(self.ws, self.repo, t)
        b = _spawned(self.ws, self.repo, t)
        self.assertNotEqual(a["worker_id"], b["worker_id"])
        # KEYS only: assertNotIn prints the container, and the container is a real
        # spawn environment — a failure would paste every secret it holds.
        self.assertNotIn("SUTANDO_CLAUDE_RESUME",
                         sorted(k for k, v in t.launches()[-1].items() if v),
                         "a fresh spawn asked the runtime to resume something")

    def test_a_spawn_does_not_hand_the_worker_the_cores_own_session_flag(self):
        """A core exports SUTANDO_CORE_SESSION=1 and the launcher reads the
        INHERITED value, so an unscrubbed one makes a worker's launcher believe
        it was invoked from inside a core. The guard refuses on the literal "1"
        alone, so the empty value is what reads as "not a core"."""
        t = FakeTmux()
        with mock.patch.dict(os.environ, {"SUTANDO_CORE_SESSION": "1"}):
            _spawned(self.ws, self.repo, t)
        self.assertEqual(t.launches()[-1].get("SUTANDO_CORE_SESSION"), "",
                         "the worker inherited the core's session flag")


class FailingLauncher(FakeTmux):
    """The launcher exits non-zero and starts NO session, from `fail_from` on."""

    def __init__(self, fail_from=2, **kw):
        super().__init__(**kw)
        self.fail_from, self.launched = fail_from, 0

    def __call__(self, argv, **kw):
        if argv[0] == "bash" and argv[1].endswith("launch-worker-session.sh"):
            self.launched += 1
            if self.launched >= self.fail_from:
                self.calls.append(argv)
                self.envs.append(dict(kw.get("env") or {}))
                return self._sp.CompletedProcess(argv, 1, "", "claude: not logged in")
        return super().__call__(argv, **kw)


class AFailedResumeLeavesNoOpenRun(HermeticSpawnTest):
    """A run that never started must not stay open: an open incarnation is what a
    liveness probe reads as "this worker has a run", pointing at a session that
    was never created."""

    def _fail_a_resume(self):
        t = FailingLauncher(fail_from=2)
        first = _spawned(self.ws, self.repo, t)
        t.existing.clear()
        with self.assertRaises(sw.SpawnRefused) as cm:
            sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                     runner=t, require_sentinel=False,
                     resume=first["runtime_session_id"])
        return first, cm.exception

    def test_the_failed_run_is_closed_not_left_open(self):
        first, _ = self._fail_a_resume()
        runs = wi.incarnations(self.ws, first["worker_id"])
        self.assertEqual(len(runs), 2, "the failed attempt should still be on record")
        self.assertIsNotNone(
            runs[-1]["ended_at"],
            "the launcher failed and started no session, yet its incarnation is still "
            "open: a probe now reads a run that never existed")
        self.assertEqual(runs[-1]["end_reason"], "crashed")

    def test_current_does_not_point_at_the_run_that_never_started(self):
        first, _ = self._fail_a_resume()
        runs = wi.incarnations(self.ws, first["worker_id"])
        self.assertNotEqual(wi.current(self.ws, first["worker_id"]).get("incarnation_id"),
                            runs[-1]["incarnation_id"])

    def test_the_refusal_still_carries_the_launchers_reason(self):
        _, err = self._fail_a_resume()
        self.assertIn("not logged in", str(err))

    def test_the_resumed_workers_records_and_inbox_are_kept(self):
        first, _ = self._fail_a_resume()
        self.assertTrue(wi.worker_dir(self.ws, first["worker_id"]).is_dir(),
                        "a failed RESUME deleted a worker that existed before the call")
        self.assertTrue(Path(first["delivery_dir"]).is_dir(),
                        "a failed RESUME deleted the worker's inbox")

    def test_control_a_successful_resume_stays_open(self):
        t = FakeTmux()
        first = _spawned(self.ws, self.repo, t)
        t.existing.clear()
        sw.spawn(self.ws, self.repo, cwd=str(self.repo), socket="/tmp/t.sock",
                 runner=t, require_sentinel=False, resume=first["runtime_session_id"])
        self.assertIsNone(wi.incarnations(self.ws, first["worker_id"])[-1]["ended_at"],
                          "the fix closed a run that DID start")


if __name__ == "__main__":
    unittest.main(verbosity=2)
