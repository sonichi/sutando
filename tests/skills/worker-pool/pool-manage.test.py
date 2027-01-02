#!/usr/bin/env python3
"""`pool_manage.py`: the agent can stop, retire, re-enable and remove a worker, and the
pool honours it.

A worker whose tmux session is merely killed is respawned by the next sweep on its own
session id; that is the defect. `stop` pauses it first, so recover, sweep, `--resume`
and `--restart` all leave it down; `retire` also takes it out of supervision, the
advertisement and routing (traffic addressed to it goes to the core); `enable` lifts
both and restarts it; `remove` drops a retired row. Each prints one JSON line.

Run: python3 tests/skills/worker-pool/pool-manage.test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


pm = _load("pool_manage")
rem, pr, wi, sup = pm.rem, pm.pr, pm.wi, pm.sup
pdm = rem.pd
import pool_advertise as pa  # noqa: E402
import pool_attribution as pattr  # noqa: E402

import pool_route_handler as handler  # noqa: E402
import pool_router as router  # noqa: E402

sys.path.insert(0, str(REPO / "src"))
from delivery import task_dispatch as td  # noqa: E402

WID, OTHER = "a" * 32, "b" * 32
SEAT = f"sutando-worker-{WID}"


class FakeTmux:
    """has-session / kill-session against a set of live session names."""

    def __init__(self, alive=()):
        self.alive, self.calls = set(alive), []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:1] == ["tmux"] and "has-session" in argv:
            name = argv[argv.index("-t") + 1].lstrip("=")
            if name in self.alive:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", f"can't find session: {name}\n")
        if argv[:1] == ["tmux"] and "kill-session" in argv:
            self.alive.discard(argv[argv.index("-t") + 1].lstrip("="))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def killed(self):
        return [c[c.index("-t") + 1] for c in self.calls if "kill-session" in c]


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.sock = str(Path(td.name) / "tmux.sock")
        for wid, label in ((WID, "pool worker 1"), (OTHER, "other")):
            wi.create_worker(self.ws, runtime="claude", tmux_socket=self.sock, worker_id=wid,
                             cwd=str(REPO))
            pr.register_worker(self.ws, wid, label, runtime="claude")
        self.tmux = FakeTmux({SEAT, SEAT + "-watcher", SEAT + "-input",
                              f"sutando-worker-{OTHER}"})
        self.spawned = []

    def spawn(self, workspace, repo, **kw):
        self.spawned.append(kw)
        return {"runtime_session_id": kw.get("resume")}

    def main(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = pm.main(["--workspace", str(self.ws), "--repo", str(REPO), *args],
                         runner=self.tmux)
        lines = out.getvalue().strip().splitlines()
        return rc, (json.loads(lines[-1]) if lines and lines[-1].startswith(("{", "[")) else lines)

    def row(self, wid=WID):
        return (pr.load_roster(self.ws)["workers"]).get(wid)


class KillAloneIsUndone(Base):
    def test_a_killed_session_is_resumed_by_the_remedy_but_a_stopped_one_is_not(self):
        self.tmux.alive.discard(SEAT)  # what killing the tmux session by hand leaves
        out = rem.recover(self.ws, REPO, WID, runner=self.tmux, spawn=self.spawn)
        self.assertEqual(out["outcome"], rem.RECOVERED)
        self.assertEqual(len(self.spawned), 1)

        rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (0, "stopped"))
        self.assertEqual(rem.recover(self.ws, REPO, WID, runner=self.tmux,
                                     spawn=self.spawn)["outcome"], rem.PAUSED)
        self.assertEqual(rem.restart(self.ws, REPO, WID, runner=self.tmux,
                                     spawn=self.spawn)["result"], "paused")
        self.assertEqual(len(self.spawned), 1)


class Stop(Base):
    def test_stop_pauses_kills_seat_and_companions_and_closes_the_run(self):
        rc, out = self.main("stop", "pool worker 1")
        self.assertEqual(rc, 0)
        self.assertEqual(out["worker_id"], WID)
        self.assertTrue(sup.is_paused(self.ws, WID))
        self.assertEqual(self.tmux.killed(), [f"={SEAT}-watcher", f"={SEAT}-input", f"={SEAT}"])
        self.assertTrue(all(c[1:3] == ["-S", self.sock] for c in self.tmux.calls))
        self.assertEqual(out["sessions"], {SEAT + "-watcher": "killed", SEAT + "-input": "killed",
                                           SEAT: "killed"})
        runs = wi.incarnations(self.ws, WID)
        self.assertEqual([r["end_reason"] for r in runs], ["killed"])
        self.assertIn(f"sutando-worker-{OTHER}", self.tmux.alive)
        self.assertEqual(self.row()["state"], "live")

    def test_a_sweep_after_stop_neither_recovers_nor_re_arms_it(self):
        self.main("stop", WID)
        obs = sup.observe(self.ws, time.time(), runner=self.tmux)
        self.assertTrue(obs[WID].paused)
        state = rem.ps.SupervisionState(last_sample_at=time.time() - 300)
        _, decisions = rem.ps.evaluate(state, obs, time.time(),
                                       expected_period_s=rem.ps.SAMPLE_PERIOD_S)
        self.assertEqual(decisions[WID], rem.ps.NOTHING)

    def test_a_seat_tmux_cannot_confirm_gone_fails_and_keeps_its_run_open(self):
        def stuck(argv, **kw):
            if "kill-session" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "server exited unexpectedly")
            return subprocess.CompletedProcess(argv, 1, "", "server exited unexpectedly")
        self.tmux = stuck
        rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (1, "failed"))
        self.assertTrue(sup.is_paused(self.ws, WID))
        self.assertIsNone(wi.incarnations(self.ws, WID)[-1]["ended_at"])

    def test_unknown_and_core_targets_are_refused(self):
        for target in ("ghost", "core"):
            rc, out = self.main("stop", target)
            self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertEqual(self.tmux.killed(), [])


class Retire(Base):
    def test_retire_leaves_supervision_advertisement_and_routing(self):
        rc, out = self.main("retire", WID)
        self.assertEqual((rc, out["result"], out["previous_state"]), (0, "retired", "live"))
        self.assertEqual(self.row()["state"], "retired")
        self.assertNotIn(WID, sup.supervised_workers(self.ws))
        self.assertNotIn(WID, pa.profile_workers(pr.load_roster(self.ws)))
        roster = pr.load_roster(self.ws)
        self.assertEqual(pr.unknown_targets(roster, [WID]), [WID])
        self.assertEqual(pr.targets_for(roster, "", "pool worker 1"), [WID])
        (self.ws / "tasks").mkdir()
        (self.ws / "tasks" / "task-1.txt").write_text("id: task-1\ntask: hi\n")
        routed = router.route(self.ws, {"id": "task-1", "requested_worker": "pool worker 1"})
        self.assertEqual((routed["targets"], routed["redirected"]), ([pr.CORE], [WID]))
        self.assertFalse((self.ws / "deliveries" / WID / "task-1.txt").exists())

    def test_a_bound_worker_is_refused_unless_unbind_is_passed(self):
        pr.bind_room(self.ws, "!room:example", WID)
        rc, out = self.main("retire", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertIn("!room:example", out["why"])
        self.assertEqual(self.row()["state"], "live")
        self.assertEqual(self.tmux.killed(), [])
        rc, out = self.main("retire", WID, "--unbind")
        self.assertEqual((rc, out["unbound"]), (0, ["!room:example"]))
        self.assertEqual(pr.load_bindings(self.ws), {})


class Enable(Base):
    def test_enable_lifts_retire_and_pause_then_restarts_on_the_same_session(self):
        self.main("retire", WID)
        with mock.patch.object(rem, "ensure_supervisor", return_value={"outcome": rem.SUPERVISED}), \
                mock.patch.object(rem, "ensure_input_watch", return_value={"outcome": rem.WATCHING}):
            out = pm.enable(self.ws, REPO, WID, runner=self.tmux, spawn=self.spawn)
        self.assertEqual((out["result"], out["previous_state"]), ("enabled", "retired"))
        self.assertEqual(out["start"]["result"], "restarted")
        self.assertEqual(self.row()["state"], "live")
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertEqual(self.spawned[-1]["resume"], wi.sessions(self.ws, WID)[-1]["session_id"])

    def test_no_start_only_lifts(self):
        self.main("stop", WID)
        rc, out = self.main("enable", WID, "--no-start")
        self.assertEqual((rc, out["result"]), (0, "enabled"))
        self.assertNotIn("start", out)
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertEqual(self.spawned, [])


class Reseat(Base):
    """A seat's s-space tools decide at start whom they act as; an identity added later needs a restart."""

    def reseat(self):
        with mock.patch.object(rem, "ensure_supervisor", return_value={"outcome": rem.SUPERVISED}), \
                mock.patch.object(rem, "ensure_input_watch", return_value={"outcome": rem.WATCHING}):
            return pm.reseat(self.ws, REPO, "pool worker 1", runner=self.tmux, spawn=self.spawn)

    def test_a_running_idle_seat_is_restarted_on_the_same_session_and_left_unpaused(self):
        out = self.reseat()
        self.assertEqual((out["result"], out["start"]["result"]), ("reseated", "restarted"))
        self.assertEqual(self.tmux.killed(), [f"={SEAT}-watcher", f"={SEAT}-input", f"={SEAT}"])
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertEqual(self.spawned[-1]["resume"], wi.sessions(self.ws, WID)[-1]["session_id"])
        self.assertEqual(self.row()["state"], "live")

    def test_a_stopped_worker_or_one_with_no_seat_is_left_alone(self):
        self.tmux.alive.discard(SEAT)
        self.assertEqual(self.reseat()["result"], "skipped")
        self.main("stop", WID)
        self.tmux.alive.add(SEAT)
        self.assertEqual(self.reseat()["result"], "skipped")
        self.assertTrue(sup.is_paused(self.ws, WID))
        self.assertEqual(self.spawned, [])

    def test_the_script_verb_prints_one_json_line(self):
        with mock.patch.object(rem, "ensure_supervisor", return_value={"outcome": rem.SUPERVISED}), \
                mock.patch.object(rem, "ensure_input_watch", return_value={"outcome": rem.WATCHING}), \
                mock.patch.object(rem, "recover", return_value={"worker_id": WID, "outcome": rem.RECOVERED}):
            rc, out = self.main("reseat", WID)
        self.assertEqual((rc, out["action"], out["result"]), (0, "reseat", "reseated"))


class Remove(Base):
    def test_remove_refuses_a_live_worker_and_drops_a_retired_one(self):
        rc, out = self.main("remove", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertIsNotNone(self.row())
        self.main("retire", WID)
        rc, out = self.main("remove", WID)
        self.assertEqual((rc, out["result"]), (0, "removed"))
        self.assertIsNone(self.row())
        self.assertIsNotNone(self.row(OTHER))
        pr.validate_current_roster(self.ws)
        self.assertTrue(wi.worker_dir(self.ws, WID).is_dir())


class BareRunTmux(FakeTmux):
    """Like a bare `subprocess.run`: no stderr comes back unless the caller asks to capture it."""

    def __call__(self, argv, **kw):
        r = super().__call__(argv, **kw)
        return r if kw.get("capture_output") else subprocess.CompletedProcess(argv, r.returncode)


class CliWithAnUncapturingRunner(Base):
    def setUp(self):
        super().setUp()
        self.tmux = BareRunTmux(self.tmux.alive)

    def test_stop_confirms_the_sessions_gone_and_closes_the_run(self):
        rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (0, "stopped"))
        self.assertEqual(set(out["sessions"].values()), {"killed"})
        self.assertEqual([r["end_reason"] for r in wi.incarnations(self.ws, WID)], ["killed"])

    def test_retire_unbind_and_remove_complete(self):
        pr.bind_room(self.ws, "!room:example", WID)
        rc, out = self.main("retire", WID, "--unbind")
        self.assertEqual((rc, out["result"]), (0, "retired"))
        self.assertEqual(out["unbound"], ["!room:example"])
        self.assertEqual(pr.load_bindings(self.ws), {})
        rc, out = self.main("remove", WID)
        self.assertEqual((rc, out["result"]), (0, "removed"))



@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class CliAgainstRealTmux(unittest.TestCase):
    def test_the_script_stops_a_worker_on_a_live_server(self):
        short = tempfile.mkdtemp(prefix="pm-", dir="/tmp")  # a unix socket path has a length limit
        self.addCleanup(shutil.rmtree, short, True)
        sock = os.path.join(short, "s")
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        ws = Path(td.name) / "ws"
        (ws / "state").mkdir(parents=True)
        wi.create_worker(ws, runtime="claude", tmux_socket=sock, worker_id=WID, cwd=str(REPO))
        pr.register_worker(ws, WID, "pool worker 1", runtime="claude")
        tmux = lambda *a: subprocess.run(["tmux", "-S", sock, *a], capture_output=True, text=True)
        self.addCleanup(tmux, "kill-server")
        for name in ("keepalive", SEAT, SEAT + "-watcher", SEAT + "-input"):
            tmux("new-session", "-d", "-s", name, "sleep 600")
        r = subprocess.run([sys.executable, str(SCRIPTS / "pool_manage.py"), "--workspace", str(ws),
                            "stop", WID], capture_output=True, text=True, timeout=60)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((r.returncode, out["result"]), (0, "stopped"), r.stdout + r.stderr)
        self.assertEqual(set(out["sessions"].values()), {"killed"})
        self.assertEqual(tmux("ls", "-F", "#{session_name}").stdout.split(), ["keepalive"])


class Listing(Base):
    def test_list_reports_state_pause_and_session(self):
        self.main("stop", OTHER)
        rc, rows = self.main("list", "--json")
        self.assertEqual(rc, 0)
        by = {r["worker_id"]: r for r in rows}
        self.assertEqual((by[WID]["paused"], by[WID]["session_alive"]), (False, True))
        self.assertEqual((by[OTHER]["paused"], by[OTHER]["session_alive"]), (True, False))
        self.assertEqual(by[WID]["name"], "pool worker 1")


class RosterWriters(Base):
    def test_set_worker_state_validates_and_is_a_no_op_when_unchanged(self):
        with self.assertRaises(pr.RosterError):
            pr.set_worker_state(self.ws, WID, "asleep")
        out = pr.set_worker_state(self.ws, "pool worker 1", "live")
        self.assertEqual(out, (WID, "live", None, []))

    def test_remove_worker_refuses_a_bound_retired_worker(self):
        pr.set_worker_state(self.ws, WID, "retired")
        (self.ws / "state" / "bindings.json").write_text(json.dumps({"bindings": {"!r:x": WID}}))
        with self.assertRaises(pr.WorkerBound):
            pr.remove_worker(self.ws, WID)


class OwedBase(Base):
    """A worker that owes a pending AND an accepted delivery. Retire/remove either
    refuse or hand both to the core; a replay after either never targets the worker;
    a late result from the old worker is neither run twice nor lost."""

    def setUp(self):
        super().setUp()
        (self.ws / "tasks").mkdir()
        (self.ws / "results").mkdir()
        for t in ("task-p", "task-a"):
            (self.ws / "tasks" / f"{t}.txt").write_text(f"id: {t}\ntask: hi\n")
            self.assertEqual(router.route(self.ws, {"id": t, "requested_worker": WID})["delivered"], [WID])
        pdm.accept(self.ws / "deliveries" / WID / "task-a.txt")
        pdm.mark_done(self.ws, WID, "task-a", published=False)

    def core_queue(self):
        return list(td.pending_candidates(self.ws / "tasks", self.ws / "results",
                                          deliveries_dir=self.ws / "deliveries"))

    def replay(self, t):
        """The core watcher's replay decision: DECLINE hands the task to the core."""
        code, targets, _ = handler.classify(self.ws, {"id": t, "requested_worker": WID})
        return {"code": code, "targets": targets}

    def watcher_replay(self, t):
        """What the core watcher's handler does with one task file, end to end."""
        code, targets, roster = handler.classify(self.ws, {"id": t, "requested_worker": WID})
        if code == 0:
            out = router.route(self.ws, {"id": t, "requested_worker": WID}, roster)
            if out.get("fenced") and not (out.get("delivered") or out.get("already")):
                return handler.DECLINE
        return code

    def assert_core_owns(self, t):
        self.assertIsNone(router.committed_recipient(self.ws, t))
        self.assertEqual(self.replay(t)["code"], handler.DECLINE)
        self.assertEqual(pdm.find(self.ws, WID, t), None)
        self.assertIsNone(pattr.worker_for_task(self.ws, t))
        self.assertIn(f"{t}.txt", self.core_queue())


class OwesVerb(OwedBase):
    """`owes` is the seat watcher's `--owes-work-cmd`: true, false or unknown, always exit 0."""

    def test_a_worker_with_owed_deliveries_owes_and_one_without_does_not(self):
        self.assertEqual(self.main("owes", WID), (0, ["true"]))
        self.assertEqual(self.main("owes", OTHER), (0, ["false"]))

    def test_an_unreadable_answer_is_unknown(self):
        with mock.patch.object(pm.sup, "work_outstanding", lambda ws, w: None):
            self.assertEqual(self.main("owes", WID), (0, ["unknown"]))


class OwedDeliveries(OwedBase):
    def test_before_the_fix_shape_replay_follows_the_committed_worker(self):
        self.assertEqual(self.replay("task-a"), {"code": 0, "targets": [WID]})
        self.assertEqual(self.core_queue(), [])

    def test_stop_refuses_an_owing_worker_unless_forced_and_force_keeps_the_work(self):
        rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertIn("task-a", out["why"])
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertEqual(self.tmux.killed(), [])
        rc, out = self.main("stop", WID, "--force")
        self.assertEqual((rc, out["owed_kept"]), (0, ["task-a", "task-p"]))
        self.assertEqual(self.replay("task-a"), {"code": 0, "targets": [WID]})

    def test_reseat_leaves_an_owing_seat_running_and_names_the_restart(self):
        out = pm.reseat(self.ws, REPO, WID, runner=self.tmux, spawn=self.spawn)
        self.assertEqual((out["result"], out["owed"]), ("deferred", ["task-a", "task-p"]))
        self.assertIn(f"pool_manage.py reseat {WID}", out["why"])
        self.assertEqual(self.tmux.killed(), [])
        self.assertFalse(sup.is_paused(self.ws, WID))

    def test_retire_refuses_without_hand_off_and_changes_nothing(self):
        rc, out = self.main("retire", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertEqual(self.row()["state"], "live")
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertEqual(self.tmux.killed(), [])
        self.assertIsNotNone(pdm.find(self.ws, WID, "task-a"))

    def test_retire_hand_off_moves_pending_and_accepted_to_the_core(self):
        rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (0, "retired"))
        self.assertEqual(sorted(out["handed_off"]), ["task-a", "task-p"])
        self.assertFalse(pdm.pending_flag(self.ws, WID, "task-a").exists())
        for t in ("task-a", "task-p"):
            self.assert_core_owns(t)

    def test_replay_after_remove_targets_the_core(self):
        self.main("retire", WID, "--hand-off")
        rc, out = self.main("remove", WID)
        self.assertEqual((rc, out["result"]), (0, "removed"))
        for t in ("task-a", "task-p"):
            self.assert_core_owns(t)
            self.assertFalse((self.ws / "deliveries" / WID / f"{t}.accepted").exists())

    def test_a_result_landing_before_the_hand_off_stays_the_workers_and_is_not_rerun(self):
        real = pm._take_down

        def late(ws, wid, runner):
            out = real(ws, wid, runner)
            (self.ws / "results" / "task-a.txt").write_text("task: task-a\nthe worker's reply\n")
            return out
        with mock.patch.object(pm, "_take_down", late):
            rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["handed_off"], out["kept"]), (0, ["task-p"], {"task-a": "completed"}))
        self.assertEqual(pattr.worker_for_task(self.ws, "task-a"), WID)
        self.assertNotIn("task-a.txt", self.core_queue())
        self.assertTrue(td.has_ready_result(self.ws / "results", "task-a.txt"))

    def test_a_late_result_after_the_hand_off_is_delivered_once_not_rerun(self):
        self.main("retire", WID, "--hand-off")
        self.assertIn("task-a.txt", self.core_queue())
        (self.ws / "results" / "task-a.txt").write_text("task: task-a\nthe worker's reply\n")
        self.assertNotIn("task-a.txt", self.core_queue())
        self.assertTrue(td.has_ready_result(self.ws / "results", "task-a.txt"))
        self.assertEqual(self.replay("task-a")["code"], handler.DECLINE)

    def test_a_failed_take_down_keeps_routing_closed_and_ownership_recoverable(self):
        self.tmux = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "server exited unexpectedly")
        rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (1, "failed"))
        # Routing stays closed: the fence is not lifted by the failure.
        self.assertEqual(self.row()["state"], "retired")
        (self.ws / "tasks" / "task-new.txt").write_text("id: task-new\ntask: hi\n")
        self.assertEqual(self.watcher_replay("task-new"), handler.DECLINE)
        self.assertIsNone(pdm.find(self.ws, WID, "task-new"))
        # Owned work is not stranded: still the worker's, nothing withdrawn.
        self.assertEqual(router.committed_recipient(self.ws, "task-a"), WID)
        self.assertEqual(pattr.worker_for_task(self.ws, "task-a"), WID)
        # Recoverable: a retry with a working tmux finishes the hand-off.
        self.tmux = FakeTmux()
        rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"], sorted(out["handed_off"])), (0, "retired", ["task-a", "task-p"]))
        for t in ("task-a", "task-p"):
            self.assert_core_owns(t)

    def test_a_task_routed_during_teardown_is_never_committed_to_the_worker(self):
        stale = pr.load_roster(self.ws)
        real = pm.stop_sessions

        def arrives(ws, wid, *, runner):
            (self.ws / "tasks" / "task-new.txt").write_text("id: task-new\ntask: hi\n")
            self.watcher_replay("task-new")
            # A pass that read the roster before the fence, delivering now.
            router.route(self.ws, {"id": "task-new", "requested_worker": WID}, stale)
            return real(ws, wid, runner=runner)
        with mock.patch.object(pm, "stop_sessions", arrives):
            rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (0, "retired"))
        self.assertIsNone(router.committed_recipient(self.ws, "task-new"))
        self.assertIsNone(pdm.find(self.ws, WID, "task-new"))
        self.assertIn("task-new.txt", self.core_queue())
        for t in ("task-a", "task-p"):
            self.assert_core_owns(t)

    def test_a_replay_after_withdrawal_cannot_recommit_before_the_roster_transition(self):
        real = pdm.hand_off_to_core

        def then_replay(ws, wid):
            moved = real(ws, wid)
            for t in moved["handed_off"]:
                self.watcher_replay(t)
            return moved
        with mock.patch.object(pdm, "hand_off_to_core", then_replay):
            rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (0, "retired"))
        for t in ("task-a", "task-p"):
            self.assert_core_owns(t)

    def test_a_route_with_a_pre_fence_roster_is_fenced_and_the_handler_declines(self):
        stale = pr.load_roster(self.ws)
        pr.set_worker_state(self.ws, WID, "retired", keep_bindings=True)
        (self.ws / "tasks" / "task-new.txt").write_text("id: task-new\ntask: hi\n")
        out = router.route(self.ws, {"id": "task-new", "requested_worker": WID}, stale)
        self.assertEqual((out["fenced"], out["delivered"]), ([WID], []))
        self.assertIsNone(pattr.worker_for_task(self.ws, "task-new"))
        task = self.ws / "tasks" / "task-new.txt"
        task.write_text(f"id: task-new\nrequested_worker: {WID}\ntask: hi\n")
        with mock.patch.object(handler, "classify", return_value=(0, [WID], stale)):
            rc = handler.main(["--task-file", str(task), "--workspace", str(self.ws)])
        self.assertEqual(rc, handler.DECLINE)


class TeardownArrival(OwedBase):
    """The worker owes nothing when retire starts, so no owed-work snapshot can see the
    task that arrives during teardown; only the fence keeps it off the worker."""

    def setUp(self):
        Base.setUp(self)
        (self.ws / "tasks").mkdir()
        (self.ws / "results").mkdir()

    def retire_with_arrival(self, *flags):
        stale = pr.load_roster(self.ws)
        real = pm.stop_sessions

        def arrives(ws, wid, *, runner):
            (self.ws / "tasks" / "task-new.txt").write_text("id: task-new\ntask: hi\n")
            self.watcher_replay("task-new")
            router.route(self.ws, {"id": "task-new", "requested_worker": WID}, stale)
            return real(ws, wid, runner=runner)
        with mock.patch.object(pm, "stop_sessions", arrives):
            return self.main("retire", WID, *flags)

    def test_without_hand_off(self):
        rc, out = self.retire_with_arrival()
        self.assertEqual((rc, out["result"]), (0, "retired"))
        self.assert_core_owns("task-new")

    def test_with_hand_off(self):
        rc, out = self.retire_with_arrival("--hand-off")
        self.assertEqual((rc, out["result"]), (0, "retired"))
        self.assert_core_owns("task-new")


class FenceEdges(OwedBase):
    def test_work_seen_only_after_the_fence_reopens_and_refuses_without_hand_off(self):
        calls = iter([[], ["task-a"]])
        with mock.patch.object(pm, "_outstanding", side_effect=lambda ws, w: next(calls)):
            rc, out = self.main("retire", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertEqual(self.row()["state"], "live")
        self.assertEqual(self.tmux.killed(), [])

    def test_work_landing_after_teardown_without_hand_off_stays_owned_and_fenced(self):
        calls = iter([[], [], ["task-a"]])
        with mock.patch.object(pm, "_outstanding", side_effect=lambda ws, w: next(calls)):
            rc, out = self.main("retire", WID)
        self.assertEqual((rc, out["result"], out["owed_kept"]), (1, "failed", ["task-a"]))
        self.assertEqual(self.row()["state"], "retired")
        self.assertEqual(router.committed_recipient(self.ws, "task-a"), WID)

    def test_delivery_refuses_when_the_roster_cannot_be_read(self):
        (self.ws / "tasks" / "task-x.txt").write_text("id: task-x\ntask: hi\n")
        (self.ws / "state" / "roster.json").write_text("{not json")
        with self.assertRaises(router.UnreadableEvidence):
            router.deliver_one(self.ws, WID, "task-x")


class RemovalKeepsTheFence(OwedBase):
    """A route that read the live worker, paused before delivery, and resumed after
    retire + remove must not commit to the removed worker: no row admits nothing."""

    def setUp(self):
        Base.setUp(self)
        (self.ws / "tasks").mkdir()
        (self.ws / "results").mkdir()

    def test_a_route_resuming_after_remove_falls_back_to_the_core(self):
        (self.ws / "tasks" / "task-late.txt").write_text("id: task-late\ntask: hi\n")
        live = pr.load_roster(self.ws)
        self.assertEqual(self.main("retire", WID)[1]["result"], "retired")
        self.assertEqual(self.main("remove", WID)[1]["result"], "removed")
        # The default production route, resuming with the roster it read while live.
        with mock.patch.object(pr, "load_roster", return_value=live):
            out = router.route(self.ws, {"id": "task-late", "requested_worker": WID})
        self.assertEqual((out["fenced"], out["delivered"]), ([WID], []))
        self.assertIsNone(router.committed_recipient(self.ws, "task-late"))
        self.assertIsNone(pattr.worker_for_task(self.ws, "task-late"))
        self.assertIn("task-late.txt", self.core_queue())
        self.assertEqual(self.watcher_replay("task-late"), handler.DECLINE)

    def run_handler(self, task_id, live):
        task = self.ws / "tasks" / f"{task_id}.txt"
        task.write_text(f"id: {task_id}\nrequested_worker: {WID}\ntask: hi\n")
        with mock.patch.object(handler, "classify", return_value=(0, [WID], live)):
            return handler.main(["--task-file", str(task), "--workspace", str(self.ws)])

    def test_unreadable_at_delivery_fails_closed_but_a_removed_row_goes_to_the_core(self):
        live = pr.load_roster(self.ws)
        good = pr.roster_path(self.ws).read_text()
        # Unreadable: cannot tell, so neither the worker nor the core gets it.
        pr.roster_path(self.ws).write_text("{corrupt")
        self.assertEqual(self.run_handler("task-u", live), handler.MUST_HANDLE)
        self.assertIsNone(pdm.find(self.ws, WID, "task-u"))
        self.assertIsNone(pattr.worker_for_task(self.ws, "task-u"))
        # Read, and the row is gone: confirmed not a recipient, so the core takes it.
        pr.roster_path(self.ws).write_text(good)
        self.main("retire", WID)
        self.main("remove", WID)
        self.assertEqual(self.run_handler("task-r", live), handler.DECLINE)
        self.assertIsNone(pdm.find(self.ws, WID, "task-r"))

    def test_the_tombstone_survives_other_roster_writes_and_a_re_registration_clears_it(self):
        self.main("retire", WID)
        self.main("remove", WID)
        pr.rename_worker(self.ws, OTHER, "renamed")
        self.assertIn(WID, pr.load_roster(self.ws)["removed"])
        self.assertFalse(pr.admits_deliveries(self.ws, WID))
        self.assertTrue(pr.admits_deliveries(self.ws, OTHER))
        pr.register_worker(self.ws, WID, "back", runtime="claude")
        self.assertNotIn(WID, pr.load_roster(self.ws)["removed"])
        self.assertTrue(pr.admits_deliveries(self.ws, WID))

    def test_an_absent_roster_still_delivers_as_before(self):
        (self.ws / "tasks" / "task-x.txt").write_text("id: task-x\ntask: hi\n")
        snapshot = pr.load_roster(self.ws)
        pr.roster_path(self.ws).unlink()
        self.assertEqual(router.deliver_one(self.ws, WID, "task-x"), "delivered")
        self.assertIsNotNone(snapshot)


class SelfTarget(Base):
    def test_a_worker_cannot_stop_or_retire_itself(self):
        with mock.patch.dict("os.environ", {"SUTANDO_INSTANCE_ID": WID}):
            for verb in ("stop", "retire"):
                rc, out = self.main(verb, WID)
                self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertEqual(self.tmux.killed(), [])


class RetireRollback(Base):
    def test_a_failed_take_down_leaves_bindings_and_routing_to_the_core(self):
        pr.bind_room(self.ws, "!room:example", WID)
        self.tmux = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "server exited unexpectedly")
        rc, out = self.main("retire", WID, "--unbind")
        self.assertEqual((rc, out["result"]), (1, "failed"))
        self.assertEqual(self.row()["state"], "retired")
        self.assertEqual(pr.load_bindings(self.ws), {"!room:example": WID})
        code, _, _ = handler.classify(self.ws, {"id": "t", "channel_id": "!room:example"})
        self.assertEqual(code, handler.DECLINE)
        rc, out = self.main("enable", WID, "--no-start")
        self.assertEqual((rc, self.row()["state"]), (0, "live"))


class EdgePaths(Base):
    def test_refusals_for_names_rosters_and_unreadable_owed_work(self):
        pr.rename_worker(self.ws, OTHER, "dup")
        roster = json.loads((self.ws / "state" / "roster.json").read_text())
        roster["workers"][WID]["display_label"] = "dup"
        (self.ws / "state" / "roster.json").write_text(json.dumps(roster))
        self.assertEqual(self.main("stop", "dup")[0], 2)
        with mock.patch.object(sup, "work_outstanding", return_value=None):
            rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.assertIn("cannot tell", out["why"])
        for path in ("roster.json",):
            (self.ws / "state" / path).unlink()
        self.assertEqual(self.main("stop", WID)[0], 2)
        self.assertEqual(self.main("list")[0], 2)
        with self.assertRaises(pr.RosterError):
            pr.set_worker_state(self.ws, WID, "retired")

    def test_roster_writer_refusals(self):
        with self.assertRaises(pr.RosterError):
            pr.set_worker_state(self.ws, "ghost", "retired")
        pr.bind_room(self.ws, "!r:x", WID)
        with self.assertRaises(pr.WorkerBound):
            pr.set_worker_state(self.ws, WID, "retired")
        with self.assertRaises(pr.RosterError):
            pr.remove_worker(self.ws, OTHER)

    def test_a_worker_with_no_recorded_run_has_no_session_to_kill(self):
        self.assertIsNone(sup.run_socket(self.ws, "c" * 32))
        with mock.patch.object(sup, "run_socket", return_value=None):
            rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["sessions"]), (0, {}))

    def test_a_kill_that_raises_still_reports_by_the_re_probe(self):
        real = self.tmux

        def flaky(argv, **kw):
            if "kill-session" in argv:
                real(argv)
                raise OSError("tmux vanished")
            return real(argv, **kw)
        self.tmux = flaky
        rc, out = self.main("stop", WID)
        self.assertEqual((rc, out["result"]), (0, "stopped"))

    def test_enable_reports_a_failed_restart(self):
        with mock.patch.object(rem, "restart", return_value={"result": "failed", "detail": {"why": "x"}}):
            out = pm.enable(self.ws, REPO, WID)
        self.assertEqual(out["result"], "failed")

    def test_list_text_and_a_malformed_row(self):
        roster = json.loads((self.ws / "state" / "roster.json").read_text())
        roster["workers"]["d" * 32] = "not-a-row"
        (self.ws / "state" / "roster.json").write_text(json.dumps(roster))
        rc, lines = self.main("list")
        self.assertEqual(rc, 0)
        self.assertTrue(any("pool worker 1" in ln for ln in lines))
        self.assertFalse(any("d" * 32 in ln for ln in lines))


class EdgeOwed(OwedBase):
    def test_remove_refuses_owed_work_and_fails_on_an_unconfirmed_take_down(self):
        pr.set_worker_state(self.ws, WID, "retired")
        rc, out = self.main("remove", WID)
        self.assertEqual((rc, out["result"]), (2, "refused"))
        self.tmux = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "server exited unexpectedly")
        rc, out = self.main("remove", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (1, "failed"))
        self.assertIsNotNone(self.row())

    def test_conflicting_evidence_fails_the_hand_off_and_moves_nothing(self):
        pattr.attribution_path(self.ws, "task-a").write_text("not-a-worker-id")
        rc, out = self.main("retire", WID, "--hand-off")
        self.assertEqual((rc, out["result"]), (1, "failed"))
        self.assertIsNotNone(pdm.find(self.ws, WID, "task-a"))

    def test_revoke_removes_only_a_record_naming_that_worker(self):
        self.assertFalse(pattr.revoke(self.ws, "task-a", OTHER))
        self.assertFalse(pattr.revoke(self.ws, "task-none", WID))
        self.assertTrue(pattr.revoke(self.ws, "task-a", WID))


class LastWorkerTeardown(Base):
    """Removing the last worker leaves no pool hook behind; removing any other keeps them."""

    def handler_cfg(self):
        return self.ws / "state" / "task-event-handler.json"

    def remove(self, wid):
        self.assertEqual(self.main("retire", wid)[1]["result"], "retired")
        withdraw = mock.patch.object(pm, "withdraw_remedy_timer", return_value={"removed": True})
        with withdraw as w:
            rc, out = self.main("remove", wid)
        self.assertEqual((rc, out["result"]), (0, "removed"))
        return out, w

    def test_the_last_removal_withdraws_the_handler_and_the_timer(self):
        self.assertTrue(self.handler_cfg().is_file())
        out, w = self.remove(WID)
        self.assertTrue(self.handler_cfg().is_file())
        self.assertNotIn("remedy_timer", out)
        w.assert_not_called()
        out, w = self.remove(OTHER)
        self.assertFalse(self.handler_cfg().exists())
        self.assertEqual(out["remedy_timer"], {"removed": True})
        w.assert_called_once_with(self.ws)

    def test_an_unlink_error_is_reported_without_failing_removal_or_skipping_timer(self):
        self.remove(WID)
        handler_cfg = self.handler_cfg()
        unlink = Path.unlink

        def fail_handler_unlink(path, *args, **kwargs):
            if path != handler_cfg:
                return unlink(path, *args, **kwargs)
            roster = pr.load_roster(self.ws)
            self.assertEqual(roster["workers"], {})
            self.assertIn(OTHER, roster["removed"])
            raise PermissionError("handler unlink denied")

        with mock.patch.object(Path, "unlink", fail_handler_unlink):
            out, withdraw = self.remove(OTHER)

        self.assertTrue(handler_cfg.is_file())
        self.assertEqual(out["task_event_handler"],
                         {"removed": False, "why": "PermissionError: handler unlink denied"})
        self.assertEqual(out["remedy_timer"], {"removed": True})
        withdraw.assert_called_once_with(self.ws)

    def test_a_handler_this_skill_did_not_declare_is_left_in_place(self):
        foreign = json.dumps({"handler": "/opt/other/handler.py"})
        self.remove(WID)
        self.handler_cfg().write_text(foreign)
        out, withdraw = self.remove(OTHER)
        self.assertEqual(self.handler_cfg().read_text(), foreign)
        self.assertNotIn("task_event_handler", out)
        withdraw.assert_called_once_with(self.ws)

    def test_an_absent_handler_config_is_a_no_op(self):
        self.remove(WID)
        self.handler_cfg().unlink()
        out, withdraw = self.remove(OTHER)
        self.assertFalse(self.handler_cfg().exists())
        self.assertNotIn("task_event_handler", out)
        withdraw.assert_called_once_with(self.ws)

    def test_an_unreadable_handler_config_is_left_in_place(self):
        self.remove(WID)
        handler_cfg = self.handler_cfg()
        original = handler_cfg.read_bytes()
        read_text = Path.read_text

        def fail_handler_read(path, *args, **kwargs):
            if path == handler_cfg:
                raise PermissionError("handler read denied")
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", fail_handler_read):
            out, withdraw = self.remove(OTHER)

        self.assertEqual(handler_cfg.read_bytes(), original)
        self.assertFalse(out["task_event_handler"]["removed"])
        self.assertIn("cannot read task-event handler config", out["task_event_handler"]["why"])
        self.assertIn("handler read denied", out["task_event_handler"]["why"])
        withdraw.assert_called_once_with(self.ws)

    def test_an_invalid_json_handler_config_is_left_in_place(self):
        self.remove(WID)
        self.handler_cfg().write_text("{not json")
        out, withdraw = self.remove(OTHER)
        self.assertEqual(self.handler_cfg().read_text(), "{not json")
        self.assertFalse(out["task_event_handler"]["removed"])
        self.assertIn("malformed task-event handler config", out["task_event_handler"]["why"])
        withdraw.assert_called_once_with(self.ws)

    def test_a_handler_config_with_no_handler_string_is_left_in_place(self):
        self.remove(WID)
        malformed = json.dumps({"handler": []})
        self.handler_cfg().write_text(malformed)
        out, withdraw = self.remove(OTHER)
        self.assertEqual(self.handler_cfg().read_text(), malformed)
        self.assertFalse(out["task_event_handler"]["removed"])
        self.assertIn("malformed task-event handler config", out["task_event_handler"]["why"])
        withdraw.assert_called_once_with(self.ws)

    def test_a_worker_registered_after_the_last_removal_republishes_the_handler(self):
        self.remove(WID)
        self.remove(OTHER)
        pr.register_worker(self.ws, WID, "back", runtime="claude")
        self.assertTrue(self.handler_cfg().is_file())


class WithdrawRemedyTimer(Base):
    def setUp(self):
        super().setUp()
        self.agents = self.ws.parent / "LaunchAgents"
        self.agents.mkdir()
        self.plist = pm.prt.plist_path(self.ws, self.agents)
        self.plist.write_bytes(b"<plist/>")
        self.launchctl = []

    def runner(self, argv, **kw):
        self.launchctl.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "not loaded")

    def withdraw(self):
        with mock.patch.object(pm.sys, "platform", "darwin"):
            return pm.withdraw_remedy_timer(self.ws, launch_agents=self.agents, runner=self.runner)

    def empty_the_pool(self):
        for wid in (WID, OTHER):
            pr.set_worker_state(self.ws, wid, "retired")
            pr.remove_worker(self.ws, wid)

    def test_an_empty_pool_uninstalls_its_timer(self):
        self.empty_the_pool()
        out = self.withdraw()
        self.assertTrue(out["removed"], out)
        self.assertFalse(self.plist.exists())

    def test_a_pool_with_workers_keeps_its_timer(self):
        out = self.withdraw()
        self.assertFalse(out["removed"])
        self.assertTrue(self.plist.exists())

    def test_an_unreadable_roster_keeps_its_timer(self):
        self.empty_the_pool()
        pr.roster_path(self.ws).write_text("{not json")
        self.assertFalse(self.withdraw()["removed"])
        self.assertTrue(self.plist.exists())

    def test_a_worker_spawned_but_not_yet_rostered_keeps_the_timer(self):
        # create_worker: spawn() opens the run and ensures the timer, then registers the row.
        # A remove of the last old worker that withdraws in between must leave the timer.
        starting = "c" * 32
        wi.create_worker(self.ws, runtime="claude", tmux_socket=self.sock, worker_id=starting,
                         cwd=str(REPO))
        self.empty_the_pool()
        out = self.withdraw()
        self.assertFalse(out["removed"], out)
        self.assertIn(starting, out["why"])
        self.assertTrue(self.plist.exists())
        pr.register_worker(self.ws, starting, "new", runtime="claude")
        self.assertTrue(self.plist.exists())

    def test_a_spawn_that_ended_its_run_no_longer_holds_the_timer(self):
        starting = "c" * 32
        rec = wi.create_worker(self.ws, runtime="claude", tmux_socket=self.sock,
                               worker_id=starting, cwd=str(REPO))
        wi.end_incarnation(self.ws, starting, rec["incarnation_id"], "crashed")
        self.empty_the_pool()
        self.assertTrue(self.withdraw()["removed"])
        self.assertFalse(self.plist.exists())

    def test_removed_workers_open_runs_do_not_hold_the_timer(self):
        self.empty_the_pool()
        self.assertTrue(wi.current(self.ws, WID).get("incarnation_id"))
        self.assertTrue(self.withdraw()["removed"])

    def test_an_uninstall_failure_is_reported_not_raised(self):
        self.empty_the_pool()
        with mock.patch.object(pm.prt, "uninstall", side_effect=RuntimeError("bootout failed")):
            out = self.withdraw()
        self.assertEqual(out, {"removed": False, "why": "RuntimeError: bootout failed"})

    def test_off_macos_nothing_is_touched(self):
        with mock.patch.object(pm.sys, "platform", "linux"):
            out = pm.withdraw_remedy_timer(self.ws, launch_agents=self.agents, runner=self.runner)
        self.assertFalse(out["removed"])
        self.assertTrue(self.plist.exists())
        self.assertEqual(self.launchctl, [])


if __name__ == "__main__":
    unittest.main()
