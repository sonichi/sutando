#!/usr/bin/env python3
"""A worker seat parked on a usage limit restarts once its folder is signed in to another account.

Several sessions on one machine share one sign-in. A seat hit the usage limit and parked at the
CLI's limit menu; the owner signed in to another account; the seat stayed parked, and its blocked
card stayed up, until somebody typed into its pane. A new sign-in does not change a running
session's menu. With no stored sign-in file in the folder the session picks the new sign-in up on
its next prompt, so the seat is sent continue once (NoStoredSignin); with one, it is restarted.

Driven through the production pieces, with only tmux, the seat start and the detached spawn faked:
the seat's input watcher (`core-input-watch.py --seat`, one real tick at a time, started with the
argv the pool injects), the hold record (core_limit_hold), and the pool's own restart
(`pool_manage.py retry --parked-only`).

- parked on account A, then signed in to B: the seat is restarted into its own session, its owed
  work kept, and its card closes without a tap;
- never for the same account, an account that cannot be read, a seat launched before its account
  was recorded, a seat that is working, a suspended pool, or the core's own monitor;
- a restart that keeps failing is tried a bounded number of times, each later than the last;
- a seat whose start fails after the kill still reads as dead to supervision;
- the records carry a digest of the account, never its email or id.

Run: python3 tests/skills/worker-pool/seat-account-change-restart.test.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util as u
import io
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[3]
SRC, SCRIPTS = REPO / "src", REPO / "skills" / "worker-pool" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SRC))


def _load(name, path):
    if name not in sys.modules:
        spec = u.spec_from_file_location(name, path)
        mod = u.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


pm = _load("pool_manage", SCRIPTS / "pool_manage.py")
rem = pm.rem
sup, wi, sw = rem.sup, rem.wi, rem.sw
import core_limit_hold as clh  # noqa: E402

M = _load("ciw_seat_account_change", SRC / "core-input-watch.py")

RULE = "─" * 40 + "\n"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
DONE = "● Sent a cross-session message.\n✻ Worked for 27s · done 6:54 PM\n"
# The CLI's own limit menu, as a worker pane showed it.
MENU = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
# A turn the limit refused, left under the wait banner.
BANNER = ("❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
          f"{RULE}❯ \n{RULE}  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n{FOOTER}")
IDLE = f"{DONE}{RULE}❯ \n{RULE}{FOOTER}"
WORKING = f"● Reading the task.\n✳ Thinking… (12s · esc to interrupt)\n{RULE}❯ \n{RULE}{FOOTER}"
WID, LABEL = "a" * 32, "Mars"
ACCOUNTS = {"A": ("uuid-aaaa-1111", "first@example.test"), "B": ("uuid-bbbb-2222", "second@example.test")}


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle"}


class Seat(unittest.TestCase):
    """One Claude worker on a fake tmux server, its folder signed in to account A."""

    STORED_SIGNIN = True

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.ws = Path(self.td.name) / "ws"
        for d in ("state", "results", "tasks", "logs"):
            (self.ws / d).mkdir(parents=True)
        self.cfg = Path(self.td.name) / "claude"
        self.cfg.mkdir()
        env = patch.dict(os.environ, seat_env(self.cfg, self.ws))
        env.start()
        self.addCleanup(env.stop)
        self.sign_in("A")
        if self.STORED_SIGNIN:  # the restart fallback: sessions keep the old sign-in
            (self.cfg / ".credentials.json").write_text("{}")
        (self.ws / "state" / "roster.json").write_text(json.dumps(
            {"workers": {WID: {"state": "live", "runtime": "claude", "label": LABEL}}}))
        self.socket = str(self.ws / "tmux.sock")
        self.session = wi.tmux_session_name(WID)
        self.out = str(self.ws / "state" / f"core-supervisor.{self.session}.json")
        wi.record_session(self.ws, WID, "s0", runtime="claude", relation=wi.RELATION_NEW)
        rem.pd.deliveries_dir(self.ws, WID).mkdir(parents=True)
        # The seat's companions: its inbox supervisor and this input watcher.
        self.alive = {self.session + "-watcher", self.session + "-input"}
        self.pane, self.kills, self.spawned, self.asked, self.typed = IDLE, [], [], [], []
        self.kill_works, self.spawn_error = True, None
        self.start_run("s0")
        self.now = 1_000_000.0

    # ---- the stand-ins ----------------------------------------------------------

    def sign_in(self, which, folder=None):
        uuid, email = ACCOUNTS[which]
        ((folder or self.cfg) / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"accountUuid": uuid, "emailAddress": email, "organizationUuid": f"org-{which}"}}))

    def digest(self, which, folder=None):
        return clh.account_fingerprint(str(folder or self.cfg))

    def start_run(self, session_id):
        """What spawn_worker.spawn does around the launcher: the run, and the account it launches under."""
        wi.start_incarnation(self.ws, WID, session_id, tmux_socket=self.socket, tmux_session=self.session)
        sw.record_launch_account(self.ws, self.session, sw.launch_account(WID))
        self.alive.add(self.session)
        self.pane = IDLE

    def runner(self, argv, **kwargs):
        if argv[:1] == ["bash"] and argv[1].endswith("tmux-send-line.sh"):
            self.typed.append((argv[2], argv[3]))  # the pool's guarded sender
            return subprocess.CompletedProcess(argv, 0, "", "")
        name = argv[argv.index("-t") + 1].lstrip("=").split(":")[0] if "-t" in argv else ""
        if "capture-pane" in argv:
            return subprocess.CompletedProcess(argv, 0, self.pane, "")
        if "has-session" in argv:
            if name in self.alive:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", f"can't find session: {name}")
        if "kill-session" in argv:
            self.kills.append(argv[argv.index("-t") + 1])
            if self.kill_works:
                self.alive.discard(name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected process operation: {argv}")

    def spawn(self, workspace, repo, **kw):
        if self.spawn_error:
            raise self.spawn_error
        self.spawned.append(kw.get("resume"))
        self.start_run(kw.get("resume"))
        return {"runtime_session_id": kw.get("resume")}

    def owe(self, task, accepted=False):
        (rem.pd.deliveries_dir(self.ws, WID) / f"{task}.txt").write_text("pending")
        (self.ws / "tasks" / f"{task}.txt").write_text(f"id: {task}\ntask: x\n")
        if accepted:
            (rem.pd.deliveries_dir(self.ws, WID) / f"{task}.accepted").write_text("")

    def watch_argv(self):
        """The watcher argv the pool starts for this seat (pool_remedy.input_watch_command)."""
        loop = rem.input_watch_command(self.ws, REPO, WID, self.socket, LABEL)[-1]
        argv = shlex.split(loop.split(" & w=$!")[0])
        return [a if not a.startswith("--out=") else f"--out={self.out}" for a in argv[1:]]

    def relaunch(self, workspace, relaunch, model, task=None, seat=None):
        """core_limit_hold._spawn_relaunch, in line: the injected command, then the detached child it starts."""
        self.asked.append(list(relaunch["command"]))
        with self.pool():
            pm.main([*relaunch["command"][2:], "--in-place"], runner=self.runner)
        return True

    @contextlib.contextmanager
    def pool(self):
        with patch.object(sw, "spawn", side_effect=self.spawn), \
                patch.object(rem, "ensure_supervisor", return_value={"outcome": "supervised"}), \
                patch.object(rem, "ensure_input_watch", return_value={"outcome": "watching"}), \
                patch("sys.stdout", new=io.StringIO()) as out:
            self.printed = out
            yield out

    def tick(self, pane=None, seat=True, advance=5.0, runtime="claude"):
        """One real pass of the seat's input watcher over the pane on screen."""
        if pane is not None:
            self.pane = pane
        self.now += advance
        argv = self.watch_argv() + ["--once", "--stable", "1"]
        if not seat:
            argv = [a for a in argv if not a.startswith("--seat=")]
        err = io.StringIO()
        # The automatic switch's child reads the configured seat too; its answers are account_card's tests'.
        with patch.object(M, "capture_styled", lambda s, sess: self.pane if self.session in self.alive else ""), \
                patch.object(M, "_load_runtime_health", lambda: _RH()), \
                patch.object(M, "gateway_alive", lambda *a: True), \
                patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                patch.object(M, "session_runtime", lambda *a: runtime), \
                patch.object(M.core_quota_notice, "auto_asker", lambda *a, **k: lambda *x, **y: {}), \
                patch.object(clh, "_spawn_relaunch", side_effect=self.relaunch), \
                patch.object(M.time, "time", return_value=self.now), \
                patch.object(clh.time, "time", return_value=self.now), \
                patch.object(sys, "argv", argv), contextlib.redirect_stderr(err):
            M.main()
        self.logged = getattr(self, "logged", "") + err.getvalue()

    def records(self):
        return M._hitl_manager(self.out).active()

    def cards(self):
        """What the owner sees: a worker's limit record is shown on the shared card (worker_limit_card)."""
        return [r for r in self.records() if not (r.subject or {}).get("on_shared_card")]

    def notes(self):
        return sorted(p.read_text() for p in (self.ws / "results").glob("proactive-pool-retry-*.txt"))

    def hold(self):
        return clh.active_hold(self.ws, self.now, self.session)

    def retry(self):
        """The pool's restart for a new sign-in, as its detached child runs it."""
        with self.pool() as out, patch.object(clh.time, "time", return_value=self.now):
            pm.main(["--workspace", str(self.ws), "--repo", str(REPO), "retry", WID, "--in-place", "--parked-only"],
                    runner=self.runner)
        return json.loads(out.getvalue())


class SignedInToAnotherAccount(Seat):
    def test_a_seat_parked_at_the_limit_menu_restarts_and_its_card_closes_without_a_tap(self):
        self.owe("task-1")
        self.owe("task-2", accepted=True)
        self.tick(MENU)
        self.assertEqual(len(self.cards()), 1, "the seat's blocked card is up")
        self.assertEqual(self.hold()["account"], self.digest("A"), "the hold is the account the seat runs on")
        self.tick(MENU)
        self.assertEqual(self.asked, [], "the same account keeps waiting")

        self.sign_in("B")
        self.tick(MENU)

        parked = [sys.executable, str(SCRIPTS / "pool_manage.py"), "--workspace", str(self.ws),
                  "--repo", str(REPO), "retry", WID, "--parked-only"]
        self.assertEqual(self.asked, [parked], "the pool's own restart, for this worker only")
        self.assertEqual(self.spawned, ["s0"], "restarted into its own session")
        self.assertEqual(self.kills, [f"={self.session}-watcher", f"={self.session}-input", f"={self.session}"],
                         "the seat and its companions, by exact session name on its own socket")
        self.assertEqual(clh.running_account(self.ws, self.session), self.digest("B"), "it runs on the new account")
        inbox = rem.pd.deliveries_dir(self.ws, WID)
        self.assertEqual(sorted(p.name for p in inbox.iterdir() if not p.name.startswith(".")), ["task-1.txt", "task-2.accepted", "task-2.txt"],
                         "its queued work is still its own")
        self.assertFalse(sup.is_paused(self.ws, WID))

        self.tick()  # the restarted seat's pane: idle on the new account
        self.assertEqual(self.records(), [], "the card closed by itself")
        self.assertIsNone(self.hold(), "the hold is lifted")
        self.tick()
        self.assertEqual(len(self.asked), 1, "restarted once")

    def test_a_seat_whose_turn_was_refused_under_the_wait_banner_restarts_too(self):
        self.tick(BANNER)
        self.sign_in("B")
        self.tick(BANNER)
        self.assertEqual(self.spawned, ["s0"])

    def test_a_restarted_seat_that_parks_again_on_the_new_account_waits_for_its_reset(self):
        self.tick(MENU)
        self.sign_in("B")
        self.tick(MENU)
        for _ in range(4):
            self.tick(MENU, advance=400.0)
        self.assertEqual(len(self.asked), 1, "the limit it shows now is the new account's own")

    def test_a_third_account_restarts_it_again(self):
        self.tick(MENU)
        self.sign_in("B")
        self.tick(MENU)
        for _ in range(2):  # the old account's hold is let go, then the new account's own limit is held
            self.tick(MENU, advance=400.0)
        self.assertEqual(self.hold()["account"], self.digest("B"))
        ACCOUNTS["C"] = ("uuid-cccc-3333", "third@example.test")
        self.addCleanup(ACCOUNTS.pop, "C")
        self.sign_in("C")
        self.tick(MENU)
        self.assertEqual(self.spawned, ["s0", "s0"])


class NeverOtherwise(Seat):
    def test_an_account_that_cannot_be_read_restarts_nothing(self):
        self.tick(MENU)
        (self.cfg / ".claude.json").write_text("{ not json")
        self.tick(MENU)
        (self.cfg / ".claude.json").unlink()
        self.tick(MENU)
        self.assertEqual(self.asked, [])
        self.assertEqual(len(self.cards()), 1, "its card stays up")

    def test_a_seat_whose_launch_account_was_not_recorded_is_left_to_its_reset(self):
        # A seat started before its account was recorded, or whose account could not be read then.
        clh.record_launch_account(self.ws, None, seat=self.session, config_dir=str(self.cfg))
        self.tick(MENU)
        self.assertIsNone(self.hold().get("account"))
        self.sign_in("B")
        self.tick(MENU)
        self.assertEqual(self.asked, [])

    def test_a_seat_that_is_working_or_idle_is_never_restarted(self):
        self.sign_in("B")  # signed in to another account while the seat works on
        for pane in (WORKING, IDLE, WORKING):
            self.tick(pane)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.kills, [])

    def test_the_cores_own_monitor_never_takes_the_seat_restart(self):
        self.tick(MENU)
        self.sign_in("B")
        with patch.object(clh, "restart_seat_on_account_change", side_effect=AssertionError("seat logic")) as seat:
            self.tick(MENU, seat=False)
        seat.assert_not_called()
        self.assertEqual(self.kills, [])

    def test_a_codex_seat_is_never_restarted_for_it(self):
        self.tick(MENU)
        self.sign_in("B")
        self.tick(MENU, runtime="codex")
        self.assertEqual(self.asked, [])

    def test_a_watcher_without_the_pools_command_restarts_nothing(self):
        self.tick(MENU)
        self.sign_in("B")
        real = self.watch_argv
        with patch.object(self, "watch_argv", lambda: [a for a in real() if not a.startswith("--account-change-cmd=")]):
            self.tick(MENU)
        self.assertEqual(self.asked, [])

    def test_a_worker_on_its_own_folder_follows_that_folders_sign_in_only(self):
        import worker_claude_folder
        own = worker_claude_folder.folder(self.cfg, WID)
        own.mkdir(parents=True)
        (own / ".credentials.json").write_text("{}")  # its own folder's fallback, checked separately
        self.sign_in("A", own)
        self.start_run("s0")
        self.tick(MENU)
        self.assertEqual(self.hold()["account"], self.digest("A", own))
        self.sign_in("B")  # the core's folder: not this worker's sign-in
        self.tick(MENU)
        self.assertEqual(self.asked, [])
        self.sign_in("B", own)
        self.tick(MENU)
        self.assertEqual(self.spawned, ["s0"])


class NoStoredSignin(Seat):
    """With no stored sign-in file the session picks the new sign-in up by itself: the seat is sent
    continue once per account, never restarted."""

    STORED_SIGNIN = False

    def test_a_parked_seat_is_sent_continue_once_and_not_restarted(self):
        self.tick(BANNER)
        self.sign_in("B")
        self.tick(BANNER)
        self.assertEqual(len(self.asked), 1, "the watcher ran the pool's command")
        self.assertEqual((self.kills, self.spawned), ([], []))
        self.assertEqual(self.typed, [(self.session, "continue")])
        for _ in range(3):
            self.tick(BANNER, advance=clh.SEAT_RESTART_RETRY_S * 4)
        self.assertEqual(len(self.typed), 1, "once per account")
        self.assertEqual((self.kills, self.spawned), ([], []))


class NoStoredSigninBackAndForth(Seat):
    STORED_SIGNIN = False

    def test_a_switch_back_to_the_launch_account_sends_one_more(self):
        self.tick(BANNER)
        self.sign_in("B")
        self.tick(BANNER)
        self.sign_in("A")
        self.tick(BANNER)
        self.tick(BANNER, advance=clh.SEAT_RESTART_RETRY_S * 4)
        self.assertEqual(self.typed, [(self.session, "continue")] * 2)
        self.sign_in("B")
        self.tick(BANNER)
        self.assertEqual(len(self.typed), 3)
        self.assertEqual((self.kills, self.spawned), ([], []))


class ThePoolsOwnChecks(Seat):
    """`retry --parked-only` re-reads everything under the pool's lock, right before the kill."""

    def park(self, pane=MENU):
        self.tick(pane)
        self.sign_in("B")

    def test_a_turn_that_started_since_is_left_alone(self):
        self.park()
        self.pane = WORKING
        out = self.retry()
        self.assertEqual((out["result"], self.kills, self.spawned), ("skipped", [], []))
        self.assertIn(self.session, self.alive)

    def test_a_skipped_try_is_not_spent_but_the_next_still_waits(self):
        self.park()
        started = []

        def ask(at):
            clh.hold_while_wedged(self.ws, MENU, at, seat=self.session, seat_label=LABEL)
            return clh.restart_seat_on_account_change(self.ws, self.session, ["restart"], now=at,
                                                      spawn=lambda *a: started.append(at) or True)
        t0 = self.now
        for n in range(20):  # each try is skipped at the pool: a turn is running
            self.now = t0 + n * 300
            if ask(self.now):
                self.pane = WORKING
                self.assertEqual(self.retry()["result"], "skipped")
            self.assertFalse(ask(self.now + 100), "never sooner than its wait")
        self.assertEqual(len(started), clh.SEAT_RESTART_MAX_SKIPS + clh.SEAT_RESTART_MAX,
                         "skipped tries do not use up the three, until a seat always skipped is let be")
        self.assertEqual(self.kills, [])

    def test_an_owner_stop_after_the_first_check_is_kept_and_nothing_is_taken_down(self):
        self.park()
        real = sw.session_state

        def stopped_meanwhile(*a, **kw):  # read after retry()'s own pause check, before the take-down
            sup.set_paused(self.ws, WID, True)
            return real(*a, **kw)
        with patch.object(sw, "session_state", side_effect=stopped_meanwhile):
            out = self.retry()
        self.assertEqual((out["result"], self.kills, self.spawned), ("skipped", [], []))
        self.assertTrue(sup.is_paused(self.ws, WID), "the owner's stop stands")

    def test_a_retired_worker_is_left_alone(self):
        self.park()
        roster = self.ws / "state" / "roster.json"
        real = sw.session_state

        def retired_meanwhile(*a, **kw):
            roster.write_text(json.dumps({"workers": {WID: {"state": "retired", "runtime": "claude", "label": LABEL}}}))
            return real(*a, **kw)
        with patch.object(sw, "session_state", side_effect=retired_meanwhile):
            out = self.retry()
        self.assertEqual((out["result"], self.kills), ("skipped", []))

    def test_a_take_down_that_raises_leaves_the_pause_as_it_was_found(self):
        self.park()
        for found in (False, True):
            states = []
            with patch.object(pm, "_not_parked", return_value=None), \
                    patch.object(sup, "is_paused", return_value=found), \
                    patch.object(sup, "set_paused", side_effect=lambda ws, wid, v: states.append(v)), \
                    patch.object(pm, "stop_sessions", side_effect=OSError("tmux broke")):
                with self.assertRaises(OSError):
                    pm._parked_take_down(self.ws, WID, self.runner)
            self.assertEqual(states, [True, found], "the take-down's own pause, then the state it found")
        with patch.object(pm, "stop_sessions", side_effect=OSError("tmux broke")):
            out = self.retry()
        self.assertEqual((out["result"], self.spawned), ("failed", []))
        self.assertFalse(sup.is_paused(self.ws, WID))

    def test_an_owner_stop_between_the_take_down_and_the_start_is_kept(self):
        self.park()
        real = rem.restart

        def stopped_first(*a, **kw):
            sup.set_paused(self.ws, WID, True)
            return real(*a, **kw)
        with patch.object(rem, "restart", side_effect=stopped_first):
            out = self.retry()
        self.assertEqual((out["result"], self.spawned), ("skipped", []))
        self.assertTrue(sup.is_paused(self.ws, WID), "the owner's stop stands; the seat is theirs to start")
        self.assertEqual(self.notes(), [], "and nothing is announced")

    def test_a_busy_pool_never_lifts_a_pause(self):
        self.park()

        def busy(*a, **kw):
            sup.set_paused(self.ws, WID, True)  # the owner's stop is what holds the lock
            raise rem.PoolBusy("another change holds the pool")
        with patch.object(rem, "pool_lock", side_effect=busy):
            out = self.retry()
        self.assertEqual((out["result"], self.kills, self.notes()), ("skipped", [], []))
        self.assertTrue(sup.is_paused(self.ws, WID))

    def test_another_dialog_is_left_alone(self):
        self.park()
        self.pane = f"{DONE}Do you want to proceed?\n❯ 1. Yes\n  2. No\nEnter to confirm · Esc to cancel\n"
        self.assertEqual((self.retry()["result"], self.kills), ("skipped", []))

    def test_a_pane_that_cannot_be_read_is_left_alone(self):
        self.park()
        self.pane = ""
        self.assertEqual((self.retry()["result"], self.kills), ("skipped", []))

    def test_a_pane_whose_read_fails_is_left_alone(self):
        self.park()
        real = self.runner

        def runner(argv, **kw):
            if "capture-pane" in argv:
                raise subprocess.TimeoutExpired(argv, 10)
            return real(argv, **kw)
        with patch.object(self, "runner", runner):
            out = self.retry()
        self.assertEqual((out["result"], self.kills), ("skipped", []))

    def test_a_seat_with_no_open_run_or_no_session_is_left_alone(self):
        self.park()
        rem.close_dead_runs(self.ws, WID)
        self.assertEqual((self.retry()["result"], self.kills), ("skipped", []))
        self.alive.discard(self.session)
        self.assertEqual((self.retry()["result"], self.kills, self.spawned), ("skipped", [], []),
                         "a seat that is gone is the death ladder's to start")

    def test_the_same_account_again_is_left_alone(self):
        self.park()
        self.sign_in("A")
        self.assertEqual((self.retry()["result"], self.kills), ("skipped", []))

    def test_a_seat_with_no_hold_is_left_alone(self):
        self.pane = MENU
        self.sign_in("B")
        self.assertEqual((self.retry()["result"], self.kills), ("skipped", []))

    def test_a_suspended_pool_is_left_alone(self):
        self.park()
        with patch.object(rem, "suspension", return_value={"by": "app-quit"}):
            out = self.retry()
        self.assertEqual((out["result"], self.kills), ("skipped", []))

    def test_a_suspension_written_while_the_pane_is_read_still_stops_the_kill(self):
        self.park()
        real, marks = self.runner, []

        def runner(argv, **kw):
            if "capture-pane" in argv:
                marks.append("suspended")
            return real(argv, **kw)
        with patch.object(rem, "suspension", side_effect=lambda ws: {"by": "app-quit"} if marks else None), \
                patch.object(self, "runner", runner):
            out = self.retry()
        self.assertEqual((out["result"], self.kills), ("skipped", []))

    def test_a_skip_leaves_the_owners_pause_alone(self):
        self.park()
        self.pane = WORKING
        seen = []
        with patch.object(sup, "set_paused", side_effect=lambda *a: seen.append(a)):
            self.retry()
        self.assertEqual(seen, [])

    def test_a_stopped_worker_is_not_started(self):
        self.park()
        sup.set_paused(self.ws, WID, True)
        self.assertEqual((self.retry()["result"], self.kills, self.spawned), ("failed", [], []))
        self.assertTrue(sup.is_paused(self.ws, WID))

    def test_a_seat_whose_start_fails_after_the_kill_still_reads_as_dead(self):
        self.park()
        self.owe("task-1")
        self.spawn_error = sw.SpawnRefused("the launcher failed")
        out = self.retry()
        self.assertEqual(out["result"], "failed")
        self.assertEqual(wi.incarnations(self.ws, WID)[-1]["end_reason"], "crashed")
        self.assertIs(sup.probe_session(self.ws, WID, runner=self.runner), False,
                      "supervision sees a dead seat and starts it again")
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertTrue((rem.pd.deliveries_dir(self.ws, WID) / "task-1.txt").exists())

    def test_a_seat_tmux_cannot_confirm_gone_is_left_running_and_unpaused(self):
        self.park()
        self.kill_works = False
        out = self.retry()
        self.assertEqual((out["result"], self.spawned), ("failed", []))
        self.assertFalse(sup.is_paused(self.ws, WID))
        self.assertIsNone(wi.incarnations(self.ws, WID)[-1].get("ended_at"), "its run stays open")


class BoundedTries(Seat):
    def setUp(self):
        super().setUp()
        self.tick(MENU)
        self.sign_in("B")
        self.started = []

    def ask(self, at):
        clh.hold_while_wedged(self.ws, MENU, at, seat=self.session, seat_label=LABEL)  # as each watcher pass does
        return clh.restart_seat_on_account_change(
            self.ws, self.session, ["restart"], now=at, spawn=lambda *a: self.started.append(at) or True)

    def test_a_restart_that_keeps_failing_is_tried_three_times_each_later_than_the_last(self):
        t0 = self.now
        for step in range(0, 4000, 50):
            self.ask(t0 + step)
        self.assertEqual([at - t0 for at in self.started], [0, 300, 900])

    def test_a_try_that_cannot_be_counted_is_not_started(self):
        with patch.object(clh, "write_status", side_effect=OSError("disk full")):
            self.assertFalse(self.ask(self.now))
        self.assertEqual(self.started, [])

    def test_a_seat_that_keeps_failing_through_the_watcher_stops_at_three(self):
        self.kill_works = False
        for _ in range(40):
            self.tick(MENU, advance=120.0)
        self.assertEqual(len(self.asked), clh.SEAT_RESTART_MAX)
        self.assertEqual(self.spawned, [])
        self.assertEqual(len(self.cards()), 1, "its card stays up for the owner")


class NothingIdentifying(Seat):
    def test_the_records_and_the_log_carry_a_digest_never_the_email_or_the_id(self):
        self.tick(MENU)
        self.sign_in("B")
        self.tick(MENU)
        self.tick()
        written = "".join(p.read_text(errors="replace") for p in self.ws.rglob("*") if p.is_file())
        self.assertIn(self.digest("B"), written)
        for uuid, email in ACCOUNTS.values():
            for secret in (uuid, email):
                self.assertNotIn(secret, written)
                self.assertNotIn(secret, self.logged)
                self.assertNotIn(secret, self.printed.getvalue())


class TheSpawnRecordsTheAccount(unittest.TestCase):
    def test_an_unreadable_account_replaces_the_last_runs_record(self):
        with tempfile.TemporaryDirectory() as td:
            ws, cfg = Path(td) / "ws", Path(td) / "claude"
            (ws / "state").mkdir(parents=True)
            cfg.mkdir()
            clh.record_launch_account(ws, "acct-old", seat="sutando-worker-x", config_dir=str(cfg))
            with patch.dict(os.environ, seat_env(cfg, ws)):
                sw.record_launch_account(ws, "sutando-worker-x", sw.launch_account(WID))
            self.assertIsNone(clh.running_account(ws, "sutando-worker-x"))
            self.assertIsNone(clh.running_account(ws), "the core's own record is another file")

    def test_an_account_that_cannot_be_read_or_kept_never_stops_the_launch(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(clh, "launch_config_dir", side_effect=OSError("unreadable")):
                self.assertEqual(sw.launch_account(WID), (None, None))
            with patch.object(clh, "record_launch_account", side_effect=OSError("disk full")):
                sw.record_launch_account(Path(td), "sutando-worker-x", ("acct", td))
            self.assertIsNone(clh.running_account(Path(td), "sutando-worker-x"))


    def test_the_record_names_the_model_the_run_starts_on_for_that_run_only(self):
        with tempfile.TemporaryDirectory() as td:
            ws, cfg = Path(td) / "ws", Path(td) / "claude"
            (ws / "state" / "workers" / WID).mkdir(parents=True)
            cfg.mkdir()
            (cfg / "settings.json").write_text(json.dumps({"model": "opus"}))
            with patch.dict(os.environ, seat_env(cfg, ws)):
                self.assertEqual(sw.launch_model(ws, WID, str(cfg)), "opus", "no pick: the folder's default")
                (ws / "state" / "workers" / WID / "model").write_text("claude-sonnet-5\n")
                started = sw.launch_model(ws, WID, str(cfg))
                self.assertEqual(started, "claude-sonnet-5", "the owner's pick, which the launcher passes")
                sw.record_launch_account(ws, "sutando-worker-x", ("acct", str(cfg)), "run-1", started)
            (ws / "state" / "workers" / WID / "model").write_text("claude-haiku-5\n")
            self.assertEqual(clh.seat_launch_run(ws, "sutando-worker-x", "run-1"),
                             ("acct", str(cfg), "claude-sonnet-5"), "a later pick never rewrites the launch")
            self.assertEqual(clh.seat_launch_run(ws, "sutando-worker-x", "run-0"), (None, None, None))
            with patch.object(clh, "launch_model", side_effect=OSError("unreadable")):
                self.assertIsNone(sw.launch_model(ws, "not a worker id!", str(cfg)))


if __name__ == "__main__":
    unittest.main()
