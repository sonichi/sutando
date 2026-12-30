#!/usr/bin/env python3
"""One account switch moves every Claude session on the core's sign-in folder onto the new account.

With no stored sign-in file in the folder, sessions pick the new sign-in up by themselves (class
Adoption): nothing restarts, and a worker stopped at its usage limit is sent continue once. With one,
a running session keeps the sign-in it started with, so the pool falls back to restarting each worker
at a safe moment (every class with STORED_SIGNIN True). Driven through the production pieces with
only tmux, the seat start and the detached spawn faked: the pool's pass (pool_account_move.run_pass),
the pool's own restart (`pool_manage.py retry --account-move`, run in place as its detached child
would), the launch records (core_limit_hold) and the HITL card with its projector.

- an idle worker on the shared folder is moved once, into the same conversation;
- a busy worker waits and is moved after its turn ends;
- a worker with background work waits, its card says why and offers Move now, which moves it;
- a worker parked at a usage limit is moved at once;
- a Codex worker and a worker on its own folder are untouched;
- an account that cannot be read restarts nothing;
- an owner's stop that lands before the take-down is kept, and nothing is taken down;
- the card is one message, edited as sessions move; nothing names an email or an account id.

Run: python3 tests/skills/worker-pool/account-move-all-sessions.test.py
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
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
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
pam = _load("pool_account_move", SCRIPTS / "pool_account_move.py")
_REAL_CORE_RUNS_CLAUDE = pam.core_runs_claude
rem = pm.rem
sup, wi, sw = rem.sup, rem.wi, rem.sw
import core_limit_hold as clh  # noqa: E402
import worker_claude_folder  # noqa: E402

from hitl.cards import manager_for  # noqa: E402
from hitl.projector import WIRE_FIELD, pending_ids, project_pass  # noqa: E402

from hitl.schema import ActionReply  # noqa: E402

RULE = "─" * 40 + "\n"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
DONE = "● Sent a cross-session message.\n✻ Worked for 27s · done 6:54 PM\n"
MENU = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
IDLE = f"{DONE}{RULE}❯ \n{RULE}{FOOTER}"
WORKING = f"● Reading the task.\n✳ Thinking… (12s · esc to interrupt)\n{RULE}❯ \n{RULE}{FOOTER}"
# Idle at the prompt, a turn done, but shells it started still run (Claude Code's footer count).
BACKGROUND = f"{DONE}{RULE}❯ \n{RULE}  ⏵⏵ bypass permissions on · 2 shells, 1 monitor · ← for agents\n"
# Idle, and the one thing in the footer is a monitor.
ONE_MONITOR = f"{DONE}{RULE}❯ \n{RULE}  ⏵⏵ bypass permissions on · 1 monitor · ← for agents\n"
# Parked at its usage limit, with a shell it started still running.
PARKED_SHELL = MENU.rstrip("\n") + "\n  ⏵⏵ bypass permissions on · 1 shell\n"
ACCOUNTS = {"A": ("uuid-aaaa-1111", "first@example.test"), "B": ("uuid-bbbb-2222", "second@example.test"),
            "C": ("uuid-cccc-3333", "third@example.test")}
# Parked on the wait banner, its composer empty (the form the CLI shows when set to continue by itself).
BANNER = ("❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
          f"{RULE}❯ \n{RULE}  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n{FOOTER}")
# The limit menu closed with Escape: the limit line above an empty prompt.
AFTER_MENU = ("❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
              f"{RULE}❯ \n{RULE}{FOOTER}")
# The same seat once its session saw the sign-in change: the automatic continue is stopped.
LOGIN_STOPPED = (f"{DONE}  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n"
                 f"{RULE}❯ \n{RULE}{FOOTER}")
W1, W2, W3, W4 = "1" * 32, "2" * 32, "3" * 32, "4" * 32
LABELS = {W1: "Mars", W2: "Venus", W3: "Ceres", W4: "Pluto"}
DM = "!owner-dm:example.test"


class Pool(unittest.TestCase):
    """A core and Claude workers on one fake tmux server, the core's folder signed in to account A."""

    WORKERS = {W1: "claude"}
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
        core = patch.object(pam, "core_runs_claude", return_value=True)
        core.start()
        self.addCleanup(core.stop)
        self.sign_in("A")
        if self.STORED_SIGNIN:  # the restart fallback: sessions keep the old sign-in
            (self.cfg / ".credentials.json").write_text("{}")
        clh.record_launch_account(self.ws, self.digest())  # the core launched on A
        (self.ws / "state" / "roster.json").write_text(json.dumps({"workers": {
            w: {"state": "live", "runtime": rt, "label": LABELS[w]} for w, rt in self.WORKERS.items()}}))
        self.socket = str(self.ws / "tmux.sock")
        self.alive, self.panes, self.kills, self.spawned, self.dispatched = set(), {}, [], [], []
        self.sent, self.printed, self.typed, self.send_code = [], "", [], None
        # Escapes that reached a pane; what one leaves on the menu (None: no redraw yet); the sender's exit;
        # a pane change just before it runs; the seat's continue record as each key went out.
        self.escapes, self.after_escape, self.escape_code = [], AFTER_MENU, 0
        self.before_keys, self.at_dispatch = None, []
        self.before_screen, self.fences = None, []
        settle = patch.object(pam, "MENU_SETTLE_S", 0.0)
        settle.start()
        self.addCleanup(settle.stop)
        # How each seat's launcher hosted its task watcher (its tmux env), and who holds its inbox.
        self.watch_mod, self.holders = {}, {}
        for w, rt in self.WORKERS.items():
            wi.record_session(self.ws, w, "s-" + w[:4], runtime=rt, relation=wi.RELATION_NEW)
            rem.pd.deliveries_dir(self.ws, w).mkdir(parents=True)
            self.start_run(w, "s-" + w[:4], runtime=rt)
        self.now = 1_000_000.0
        self.manager = manager_for(self.ws)

    # ---- the stand-ins ----------------------------------------------------------

    def sign_in(self, which, folder=None):
        uuid, email = ACCOUNTS[which]
        ((folder or self.cfg) / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"accountUuid": uuid, "emailAddress": email, "organizationUuid": f"org-{which}"}}))

    def digest(self, folder=None):
        return clh.account_fingerprint(str(folder or self.cfg))

    def session(self, w):
        return wi.tmux_session_name(w)

    def start_run(self, w, session_id, runtime="claude"):
        """What spawn_worker.spawn does around the launcher: the run, and the account it launches under."""
        name = self.session(w)
        wi.start_incarnation(self.ws, w, session_id, tmux_socket=self.socket, tmux_session=name)
        if runtime == "claude":
            sw.record_launch_account(self.ws, name, sw.launch_account(w))
        self.alive |= {name, name + "-watcher", name + "-input"}
        self.panes[name] = IDLE

    def runner(self, argv, **kwargs):
        if argv[:1] == ["bash"] and argv[1].endswith("tmux-send-line.sh"):
            # The pool's guarded sender: what it was asked to type, and the exit code it gives.
            self.typed.append((argv[2], argv[3], tuple(a for a in argv[4:] if a.startswith("--require")
                                                       or a.startswith("--refuse"))))
            if isinstance(self.send_code, BaseException):
                raise self.send_code
            code = self.send_code
            if code is None:  # the sender's own checks on the live pane, with the real pane_gate readers
                pane, gate = self.panes.get(argv[2], ""), sup.pane_gate
                line = gate.prompt_line(pane, gate.CLAUDE)
                code = 5 if line is None or line.text else 0 if (
                    gate.limit_holds(pane, gate.CLAUDE) or gate.stopped_by_sign_in(pane, gate.CLAUDE)) else 8
            return subprocess.CompletedProcess(argv, code, "", "")
        name = argv[argv.index("-t") + 1].lstrip("=").split(":")[0] if "-t" in argv else ""
        if argv[:1] == ["bash"] and argv[1].endswith("tmux-pane-keys.sh"):
            self.assertIn("--fence-keys", argv, "Escape only through the fenced sender")
            name = name.lstrip("%")
            self.at_dispatch.append(pam.continued_for(self.ws, next(w for w in self.WORKERS
                                                                    if self.session(w) == name)))
            if self.before_keys:
                self.before_keys()
            if isinstance(self.escape_code, BaseException):
                raise self.escape_code
            if not self.fence_holds(name, argv[argv.index("--fence-keys") + 1]):
                return subprocess.CompletedProcess(argv, 1, "", "")  # the screen moved: nothing sent
            self.escapes.append((name, tuple(argv[argv.index("--") + 1:])))
            if self.after_escape is not None and self.panes.get(name) == MENU:
                self.panes[name] = self.after_escape
            return subprocess.CompletedProcess(argv, self.escape_code, "", "")
        if "display-message" in argv:
            if self.before_screen:
                self.before_screen()
            return subprocess.CompletedProcess(argv, 0, " ".join(self.screen(name, argv[-1])) + "\n", "")
        if "capture-pane" in argv:
            return subprocess.CompletedProcess(argv, 0, self.panes.get(name, "") if name in self.alive else "", "")
        if "has-session" in argv:
            if name in self.alive:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", f"can't find session: {name}")
        if "show-environment" in argv:
            value = self.watch_mod.get(name, "SUTANDO_TASK_WATCH_MOD=1")
            return subprocess.CompletedProcess(argv, 0 if value else 1, (value or "") + "\n", "")
        if "inbox-holders" in argv:
            inbox = argv[argv.index("--inbox") + 1]
            return subprocess.CompletedProcess(argv, 0, self.holders.get(inbox, ""), "")
        if "kill-session" in argv:
            self.kills.append(argv[argv.index("-t") + 1])
            self.alive.discard(name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected process operation: {argv}")

    # The fake pane's id, process, cursor and history size: the same whatever it draws.
    SCREEN = ["4242", "0", "7", "0"]

    WIDTH = 80

    def drawn_on(self, name, search, nocase=""):
        """tmux's `#{C/r:…}` (`ri`: any case): the first drawn row the pattern matches (1-based), 0 for none.
        tmux searches each row as drawn, its trailing blanks (no-break spaces too) trimmed, not `-J` lines."""
        drawn = [ln[i:i + self.WIDTH] for ln in sup.plain_text(self.panes.get(name, "")).splitlines()
                 for i in range(0, max(len(ln), 1), self.WIDTH)]
        rows = [r.rstrip(" \t\u00a0") for r in drawn]
        return next((i for i, ln in enumerate(rows, 1) if re.search(search, ln, re.I if nocase else 0)), 0)

    def screen(self, name, fmt=""):
        return [f"%{name}", *self.SCREEN,
                *(str(self.drawn_on(name, r, i)) for i, r in re.findall(r"#\{C/r(i?):(.*?)\}", fmt))]

    def fence_holds(self, name, fence):
        """The server's reading of the fence: every metadata term and every menu-row term as it is now."""
        rows = re.findall(r"#\{==:#\{C/r(i?):(.*?)\},(\d+)\}", fence)
        meta = dict(re.findall(r"#\{==:#\{(\w+)\},(\d+)\}", fence))
        self.fences.append((meta, rows))
        return meta == dict(zip(("pane_pid", "cursor_x", "cursor_y", "history_size"), self.SCREEN)) and \
            all(self.drawn_on(name, r, i) == int(at) for i, r, at in rows)

    def spawn(self, workspace, repo, **kw):
        w = next(w for w in self.WORKERS if "s-" + w[:4] == kw.get("resume"))
        self.spawned.append((w, kw.get("resume")))
        self.start_run(w, kw.get("resume"))
        return {"runtime_session_id": kw.get("resume")}

    def popen(self, argv, **kw):
        """The detached `retry --in-place` child, recorded; `self.run_children()` runs it."""
        self.dispatched.append(list(argv))

        class P:
            pid = 4242
        return P()

    def run_children(self, before=None):
        """Each dispatched child, as it runs on its own (the handoff wait dropped)."""
        children, self.dispatched = self.dispatched, []
        for argv in children:
            if before:
                before(argv)
            args = list(argv[2:])
            i = args.index("--after")
            del args[i:i + 2]
            with self.pool():
                pm.main(args, runner=self.runner)

    @contextlib.contextmanager
    def pool(self):
        with patch.object(sw, "spawn", side_effect=self.spawn), \
                patch.object(rem, "ensure_supervisor", return_value={"outcome": "supervised"}), \
                patch.object(rem, "ensure_input_watch", return_value={"outcome": "watching"}), \
                patch("sys.stdout", new=io.StringIO()) as out:
            yield out
        self.printed += out.getvalue()

    def run_pass(self, advance=60.0):
        self.now += advance
        out = pam.run_pass(self.ws, REPO, runner=self.runner, popen=self.popen, now=self.now,
                           manager=self.manager)
        self.printed += json.dumps(out)
        self.project()
        return out

    def cycle(self, advance=60.0, before=None):
        """One pass, then the children it dispatched."""
        out = self.last = self.run_pass(advance)
        self.run_children(before)
        return out

    def project(self):
        def sender(payload):
            self.sent.append(payload)
            return {"ok": True, "event_id": f"$m{len(self.sent)}"}
        project_pass(self.manager, sender, DM)

    def card(self):
        cards = [r for r in self.manager.store.all() if (r.subject or {}).get("source") == pam.SOURCE]
        switches = [(r.subject or {}).get("switch") for r in cards if (r.subject or {}).get("switch")]
        self.assertEqual(len(set(switches)), len(switches), "one card per switch")
        self.assertLessEqual(len([r for r in cards if not r.terminal]), 1, "one open card")
        return max(cards, key=lambda r: (r.created_at, not r.terminal)) if cards else None

    def row(self, w):
        """The worker's line: on the card, or in the pass's own answer when it raised none."""
        last = getattr(self, "last", None) or {}
        text = last["rows"] if last.get("result") == "adopting" else self.card().message
        return next(ln for ln in text.splitlines() if ln.startswith(LABELS[w] + ":"))

    def on(self, w):
        return clh.running_account(self.ws, self.session(w))

    def press(self, action_id):
        req = self.card()
        self.manager.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision,
                                              action_id=action_id, guard=req.guard), now=self.now)


class Moves(Pool):
    WORKERS = {W1: "claude", W2: "claude"}

    def test_an_idle_worker_moves_once_into_the_same_conversation(self):
        self.cycle()
        self.assertEqual(self.kills, [], "the same account moves nothing")
        self.assertIsNone(self.card(), "and raises no card")

        self.sign_in("B")
        self.cycle()
        self.assertEqual(sorted(self.spawned), [(W1, "s-" + W1[:4]), (W2, "s-" + W2[:4])],
                         "each restarted into its own conversation")
        for w in (W1, W2):
            self.assertEqual(self.on(w), self.digest(), "it runs on the new account")
            self.assertFalse(sup.is_paused(self.ws, w), "never left stopped")
        self.assertIn("The core: still on the old account until it restarts", self.card().message)
        for _ in range(3):
            self.cycle(advance=900.0)
        self.assertEqual(len(self.spawned), 2, "moved once")
        self.assertIn("on the new account ✓", self.row(W1))

    def test_the_card_closes_once_the_core_is_on_the_new_account_too(self):
        self.sign_in("B")
        self.cycle()
        self.cycle()
        self.assertFalse(self.card().terminal, "the core is still on the old account")
        clh.record_launch_account(self.ws, self.digest())  # the core restarted through its own path
        self.cycle()
        self.assertTrue(self.card().terminal)
        self.assertIn("The core: on the new account ✓", self.card().message)

    def test_a_busy_worker_waits_and_moves_after_its_turn_ends(self):
        self.panes[self.session(W1)] = WORKING
        self.sign_in("B")
        self.cycle()
        self.assertNotIn(W1, [w for w, _ in self.spawned], "a turn in flight is never ended")
        self.assertIn("waiting (busy)", self.row(W1))
        self.assertIn("still on the old account", self.row(W1))
        self.assertNotEqual(self.on(W1), self.digest())
        self.cycle(advance=300.0)
        self.assertNotIn(W1, [w for w, _ in self.spawned])
        self.panes[self.session(W1)] = IDLE
        self.cycle()
        self.assertIn(W1, [w for w, _ in self.spawned], "moved once the turn ended")
        self.cycle()
        self.assertIn("on the new account ✓", self.row(W1))

    def test_a_worker_parked_at_its_limit_moves_at_once(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.cycle()
        self.assertIn(W1, [w for w, _ in self.spawned])

    def test_a_turn_that_starts_between_the_pass_and_the_take_down_is_left_alone(self):
        self.sign_in("B")

        def busy(argv):
            self.panes[self.session(W1)] = WORKING
        self.run_pass()
        self.run_children(before=busy)
        self.assertNotIn(f"={self.session(W1)}", self.kills, "the pool re-reads the pane under its lock")
        self.assertNotEqual(self.on(W1), self.digest())

    def test_a_move_already_asked_is_not_asked_again_before_its_restart(self):
        self.sign_in("B")
        self.run_pass()
        self.run_pass(advance=30.0)
        self.assertEqual(sum(W1 in a for a in self.dispatched), 1)
        self.assertIn("restarting into the same conversation", self.row(W1))
        self.assertIn("still on the old account", self.row(W1))

    def test_a_worker_already_on_the_new_account_when_its_move_runs_is_left_alone(self):
        self.sign_in("B")
        self.run_pass()
        sw.record_launch_account(self.ws, self.session(W1), sw.launch_account(W1))  # restarted meanwhile
        self.run_children()
        self.assertFalse(any(self.session(W1) in k for k in self.kills))

    def test_a_move_that_keeps_being_skipped_stops_after_its_tries(self):
        self.sign_in("B")
        asked = 0
        for _ in range(6):
            self.run_pass(advance=pam.MOVE_AGAIN_S + 1)
            asked += sum(W1 in a for a in self.dispatched)
            self.dispatched = [a for a in self.dispatched if W1 not in a]  # W1's child never gets to it
            self.run_children()
        self.assertEqual(asked, pam.MOVE_TRIES, "never a loop of restarts")
        self.assertIn(f"{pam.MOVE_TRIES} restarts did not move it", self.row(W1))
        self.assertIn(pam.MOVE + W1, [a.id for a in self.card().actions], "the owner can still move it")


class Background(Pool):
    def test_background_work_waits_names_the_reason_and_move_now_moves_it(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.assertEqual(self.spawned, [], "its shells are not ended without the owner")
        self.assertIn("waiting (background work: 2 shells, 1 monitor)", self.row(W1))
        self.assertIn(pam.MOVE + W1, [a.id for a in self.card().actions])
        self.cycle(advance=600.0)
        self.assertEqual(self.spawned, [])

        self.press(pam.MOVE + W1)
        self.cycle()
        self.assertEqual(self.spawned, [(W1, "s-" + W1[:4])], "moved on the owner's word")
        self.assertEqual(self.on(W1), self.digest())
        self.cycle()
        self.assertIn("on the new account ✓", self.row(W1))
        self.assertNotIn(pam.MOVE + W1, [a.id for a in self.card().actions])

    def test_the_footer_reading(self):
        self.assertEqual(pam.background_work(sup.plain_text(BACKGROUND)), "2 shells, 1 monitor")
        self.assertEqual(pam.background_work(IDLE), "")
        self.assertEqual(pam.background_work("❯ \n  ⏵⏵ auto mode on · esc to interrupt · ← 2 agents\n"), "2 agents")
        self.assertEqual(pam.background_work("❯ \n  ⏵⏵ bypass permissions on · 1 background task\n"),
                         "1 background task")
        self.assertEqual(pam.background_work("Ran 5 shell commands\n❯ \n" + FOOTER), "",
                         "the conversation above the prompt never counts")

    def test_a_reminder_once_after_a_long_wait(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        for _ in range(8):
            self.cycle(advance=600.0)
        notes = list((self.ws / "results").glob("proactive-account-move-*.txt"))
        self.assertEqual(len(notes), 1, "reminded once")
        self.assertIn("Mars", notes[0].read_text())


class ReviewFixes(Pool):
    """Each case a review found: a parked seat's background work, what Move now may end and onto
    which account, the seat's own watcher monitor, a skipped restart, a press after an automatic try."""

    def child(self, before=None):
        self.run_children(before)

    def actions(self):
        return [a.id for a in self.card().actions]

    def outcome(self, w=W1):
        p = self.ws / "state" / f"account-move-outcome.{self.session(w)}.json"
        return json.loads(p.read_text()) if p.exists() else {}

    # 1. parked is not safe while background work runs
    def test_a_parked_seat_with_background_work_waits_behind_move_now(self):
        self.panes[self.session(W1)] = PARKED_SHELL
        self.assertTrue(pam.parked(PARKED_SHELL))
        self.sign_in("B")
        self.cycle()
        self.assertEqual((self.spawned, self.kills), ([], []), "its shell is not ended without a tap")
        self.assertIn("waiting (background work: 1 shell)", self.row(W1))
        self.assertIn(pam.MOVE + W1, self.actions())
        self.press(pam.MOVE + W1)
        self.cycle()
        self.assertEqual(self.spawned, [(W1, "s-" + W1[:4])], "moved on the owner's word")

    def test_the_seat_watchers_parked_restart_skips_a_seat_with_background_work(self):
        self.sign_in("B")
        with patch.object(clh, "seat_account_change", return_value=self.digest()):
            for pane, want in ((PARKED_SHELL, "it still has background work running"), (MENU, None)):
                self.panes[self.session(W1)] = pane
                with rem.pool_lock(self.ws, 5):
                    self.assertEqual(pm._not_parked(self.ws, W1, self.runner), want)

    # 2. Move now: background work only, re-checked under the lock, bound to the card's account
    def test_move_now_is_never_offered_for_a_turn_or_a_dialog(self):
        self.sign_in("B")
        for pane in (WORKING, "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"):
            self.panes[self.session(W1)] = pane
            self.cycle()
            self.assertNotIn(pam.MOVE + W1, self.actions())

    def test_a_press_when_a_turn_has_started_does_not_move_and_the_card_says_so(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.press(pam.MOVE + W1)
        self.panes[self.session(W1)] = WORKING
        self.cycle()
        self.assertEqual((self.spawned, self.kills, self.dispatched), ([], [], []))
        self.assertIn("Move now was not done: a turn was running.", self.row(W1))

    def test_the_pool_re_checks_the_pane_under_its_lock_for_move_now(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.press(pam.MOVE + W1)

        def turn(argv):
            self.panes[self.session(W1)] = WORKING
        self.cycle(before=turn)
        self.assertEqual(self.kills, [], "a turn that started after the press is never ended")
        self.assertEqual(self.outcome()["result"], "skipped")
        self.cycle()
        self.assertIn("waiting (busy)", self.row(W1))
        self.assertIn("Move now was not done: a turn was running.", self.row(W1))

    def test_move_now_moves_only_onto_the_account_on_the_card(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        first = self.card().id
        self.press(pam.MOVE + W1)
        ACCOUNTS["C"] = ("uuid-cccc-3333", "third@example.test")
        self.addCleanup(ACCOUNTS.pop, "C")

        def switch(argv):
            self.sign_in("C")
        self.cycle(before=switch)
        self.assertEqual(self.kills, [], "the folder holds another account than the one confirmed")
        self.assertEqual(self.outcome()["why"], "the account changed again")
        self.run_pass()
        self.assertTrue(self.manager.get(first).terminal)
        self.assertIn("changed account again", self.manager.get(first).message)

    def test_a_press_on_a_card_whose_account_the_folder_no_longer_holds_is_not_done(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        first = self.card().id
        self.press(pam.MOVE + W1)
        ACCOUNTS["C"] = ("uuid-cccc-3333", "third@example.test")
        self.addCleanup(ACCOUNTS.pop, "C")
        self.sign_in("C")
        self.cycle()
        self.assertEqual((self.spawned, self.kills), ([], []))
        self.assertIn("Move now was not done: the account changed again.", self.manager.get(first).message)

    # 3. the seat's own task watcher
    def test_a_seat_whose_watcher_runs_as_a_monitor_moves_by_itself(self):
        self.panes[self.session(W1)] = ONE_MONITOR
        self.watch_mod[self.session(W1)] = "SUTANDO_TASK_WATCH_MOD="
        self.holders[str(rem.pd.deliveries_dir(self.ws, W1))] = "4242 session\n"
        self.sign_in("B")
        self.cycle()
        self.assertEqual(self.spawned, [(W1, "s-" + W1[:4])], "its own watcher is not background work")

    def test_a_monitor_is_counted_when_the_watcher_is_not_known_to_be_it(self):
        self.panes[self.session(W1)] = ONE_MONITOR
        self.sign_in("B")
        inbox = str(rem.pd.deliveries_dir(self.ws, W1))
        # The Mod hosts it; no watcher runs; the launch did not record how.
        for mod, holders in (("SUTANDO_TASK_WATCH_MOD=1", "4242 session\n"), ("SUTANDO_TASK_WATCH_MOD=", ""),
                             ("", "4242 session\n")):
            self.watch_mod[self.session(W1)], self.holders[inbox] = mod, holders
            self.cycle()
            self.assertEqual(self.spawned, [], mod)
            self.assertIn("waiting (background work: 1 monitor", self.row(W1))
        self.assertIn("its task watcher may be one of them", self.row(W1))
        self.assertEqual(pam.background_work("❯ \n · 2 shells, 2 monitors\n", own_watcher=True),
                         "2 shells, 1 monitor")

    # 4. a skipped restart is not a restart
    def test_a_skipped_restart_shows_the_wait_again_and_is_not_a_spent_try(self):
        self.sign_in("B")

        def turn(argv):
            self.panes[self.session(W1)] = WORKING
        for _ in range(pam.MOVE_TRIES + 2):
            self.panes[self.session(W1)] = IDLE
            self.cycle(before=turn)
            self.assertEqual(self.outcome()["result"], "skipped")
            self.cycle()
            self.assertIn("waiting (busy)", self.row(W1))
            self.assertNotIn("restarting", self.row(W1))
            self.assertNotIn("did not move it", self.row(W1))
        self.panes[self.session(W1)] = IDLE
        self.cycle()
        self.assertEqual(self.spawned, [(W1, "s-" + W1[:4])], "moved once its turn ended")

    # 5. an owner's press is never throttled by the automatic spacing
    def test_a_press_soon_after_an_automatic_try_is_carried_out(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        req = self.card()
        subj = dict(req.subject)
        subj["asked"] = {W1: {"at": self.now, "ref": "in-flight:safe", "mode": "safe"}}  # a child not yet run
        pam._set(self.manager, req, req.message, [{"id": a.id, "label": a.label, "kind": a.kind}
                                                  for a in req.actions], subj, reopen=False)
        self.press(pam.MOVE + W1)
        self.cycle(advance=30.0)
        self.assertEqual(self.spawned, [(W1, "s-" + W1[:4])], "the owner's press is never held back")


class Untouched(Pool):
    WORKERS = {W1: "claude", W2: "codex", W3: "claude"}

    def setUp(self):
        super().setUp()
        # W3 signs in from a folder of its own, already on account A.
        own = worker_claude_folder.folder(self.cfg, W3)
        own.mkdir(parents=True)
        self.sign_in("A", own)
        self.alive.discard(self.session(W3))
        self.start_run(W3, "s-" + W3[:4])

    def test_codex_and_own_folder_workers_are_never_restarted(self):
        self.sign_in("B")
        self.cycle()
        self.cycle()
        moved = {w for w, _ in self.spawned}
        self.assertEqual(moved, {W1})
        for w in (W2, W3):
            self.assertFalse(any(self.session(w) in k for k in self.kills))
            self.assertNotIn(LABELS[w], self.card().message, "not part of this switch")

    def test_an_account_that_cannot_be_read_restarts_nothing(self):
        (self.cfg / ".claude.json").write_text("{ not json")
        self.assertEqual(self.cycle()["result"], "unread")
        (self.cfg / ".claude.json").unlink()
        self.cycle()
        self.assertEqual((self.kills, self.spawned, self.dispatched), ([], [], []))
        self.assertIsNone(self.card())

    def test_a_worker_whose_launch_was_not_recorded_is_not_restarted(self):
        clh.record_launch_account(self.ws, None, seat=self.session(W1), config_dir=str(self.cfg))
        self.sign_in("B")
        self.cycle()
        self.assertEqual(self.spawned, [])
        self.assertIn("its account was not recorded at launch", self.row(W1))


class OwnerStop(Pool):
    def test_a_stop_before_the_take_down_is_kept_and_nothing_is_taken_down(self):
        self.sign_in("B")

        def stop(argv):
            sup.set_paused(self.ws, W1, True)
        self.run_pass()
        self.run_children(before=stop)
        self.assertEqual(self.kills, [])
        self.assertTrue(sup.is_paused(self.ws, W1), "the owner's stop is kept")

    def test_a_stop_while_the_pane_is_read_is_kept(self):
        self.sign_in("B")
        self.run_pass()
        real = self.runner

        def runner(argv, **kw):
            if "capture-pane" in argv:
                sup.set_paused(self.ws, W1, True)
            return real(argv, **kw)
        children, self.dispatched = self.dispatched, []
        args = list(children[0][2:])
        i = args.index("--after")
        del args[i:i + 2]
        with self.pool():
            pm.main(args, runner=runner)
        # The lock keeps the owner's stop out while the pool reads; one that lands anyway is put back.
        self.assertTrue(sup.is_paused(self.ws, W1))

    def test_a_stop_that_lands_just_before_the_lock_is_kept_and_nothing_is_taken_down(self):
        self.sign_in("B")
        self.run_pass()
        real = rem.pool_lock

        @contextlib.contextmanager
        def lock(*a, **kw):
            sup.set_paused(self.ws, W1, True)  # the owner's stop, between the retry's first look and the lock
            with real(*a, **kw):
                yield
        with patch.object(rem, "pool_lock", lock):
            self.run_children()
        self.assertEqual(self.kills, [])
        self.assertTrue(sup.is_paused(self.ws, W1))

    def test_move_now_is_refused_for_a_stopped_worker(self):
        self.panes[self.session(W1)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.press(pam.MOVE + W1)
        self.run_pass()
        sup.set_paused(self.ws, W1, True)
        self.run_children()
        self.assertEqual(self.kills, [])
        self.assertTrue(sup.is_paused(self.ws, W1))


class OneMessage(Pool):
    WORKERS = {W1: "claude", W2: "claude"}

    def test_the_card_is_one_message_edited_as_sessions_move(self):
        self.panes[self.session(W1)] = WORKING
        self.panes[self.session(W2)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.panes[self.session(W1)] = IDLE
        self.cycle()
        self.cycle()
        self.press(pam.MOVE + W2)
        self.project()
        self.cycle()
        self.cycle()
        clh.record_launch_account(self.ws, self.digest())
        self.cycle()
        ops = [(p["op"], p.get("event_id")) for p in self.sent if WIRE_FIELD in p["extra_content"]]
        self.assertGreater(len(ops), 3)
        self.assertEqual(ops[0], ("message", None), "posted once")
        self.assertEqual(set(ops[1:]), {("edit", "$m1")}, "every later change edits that one message")

    def test_no_account_id_anywhere_and_the_card_names_only_the_new_account(self):
        self.panes[self.session(W2)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.cycle()
        files = "".join(p.read_text(errors="replace") for p in self.ws.rglob("*") if p.is_file())
        said = files + self.printed + json.dumps(self.sent)
        for uuid, _ in ACCOUNTS.values():
            self.assertNotIn(uuid, said)
        self.assertIn(f"is now on {ACCOUNTS['B'][1]}", self.sent[0]["body"])
        for which, (_, email) in ACCOUNTS.items():
            if which != "B":
                self.assertNotIn(email, said)


class Edges(Pool):
    """Each refusal and fallback of the pass and the pool's re-check, one at a time."""

    WORKERS = {W1: "claude", W2: "codex"}

    def not_movable(self, w=W1, move="safe", runner=None):
        with pm.rem.pool_lock(self.ws, 5):
            return pm._not_movable(self.ws, w, runner or self.runner, move)

    def test_the_pools_re_check_refuses_each_case(self):
        self.sign_in("B")
        self.assertEqual(self.not_movable(W2), "it does not run on Claude Code")
        self.panes[self.session(W1)] = ""
        self.assertEqual(self.not_movable(), "its pane could not be read")

        def broken(argv, **kw):
            if "capture-pane" in argv:
                raise subprocess.TimeoutExpired(argv, 10)
            return self.runner(argv, **kw)
        self.assertEqual(self.not_movable(runner=broken), "its pane could not be read")
        self.panes[self.session(W1)] = IDLE
        rem.suspend(self.ws, "test")
        self.assertEqual(self.not_movable(), "the pool is suspended")
        self.assertEqual(self.cycle()["result"], "suspended")

    def test_a_worker_with_no_open_run_or_its_own_folder_is_refused(self):
        self.sign_in("B")
        own = worker_claude_folder.folder(self.cfg, W1)
        own.mkdir(parents=True)
        clh.record_launch_account(self.ws, self.digest(), seat=self.session(W1), config_dir=str(own))
        self.assertEqual(self.not_movable(), "it signs in from a folder of its own")
        with patch.object(sup, "_open_tmux", return_value=(None, self.session(W1))):
            self.assertEqual(self.not_movable(), "it has no open run")

    def test_shared_folder_fallback_for_a_run_with_no_launch_record(self):
        (self.ws / "state" / f"core-launch-account.{self.session(W1)}.json").unlink(missing_ok=True)
        self.assertTrue(pam.shares_folder(self.ws, W1, self.session(W1)))
        worker_claude_folder.folder(self.cfg, W1).mkdir(parents=True)
        self.assertFalse(pam.shares_folder(self.ws, W1, self.session(W1)))
        self.assertFalse(pam.shares_folder(self.ws, "../x", self.session(W1)))

    def test_core_runtime_reading(self):
        import sutando_config
        with patch.object(sutando_config, "resolve_core_runtime", return_value="codex"):
            self.assertFalse(_REAL_CORE_RUNS_CLAUDE())
        with patch.object(sutando_config, "resolve_core_runtime", side_effect=RuntimeError):
            self.assertTrue(_REAL_CORE_RUNS_CLAUDE())

    def test_a_codex_core_has_no_row(self):
        with patch.object(pam, "core_runs_claude", return_value=False):
            self.sign_in("B")
            self.cycle()
            self.assertNotIn("The core:", self.card().message)

    def test_pane_readings(self):
        self.assertEqual(pam.unsafe(""), (pam.UNREAD, ""))
        self.assertEqual(pam.unsafe("Do you want to proceed?\n❯ 1. Yes\n  2. No\n")[0], pam.DIALOG)
        row = "  ◯ general-purpose  Reviewing the diff · 3m 1s · ↓ 1.2k tokens\n"
        self.assertEqual(pam.background_work(row + "no prompt here\n"), "an agent")
        flow = "  ◯ nightly-report  ▰▰▰▰▰▰▰▰▰▰▱▱  ↓ 1.7m\n"
        self.assertEqual(pam.background_work("❯ \n" + FOOTER + flow), "an agent")
        # Rows quoted in the transcript above the composer are history: only the footer counts.
        self.assertEqual(pam.background_work(flow + row + IDLE), "")
        self.assertEqual(pam.capture("s", "x", lambda *a, **k: (_ for _ in ()).throw(OSError())), "")

    def test_rows_for_a_stopped_and_an_unanswering_worker(self):
        self.sign_in("B")
        self.panes[self.session(W1)] = WORKING
        self.cycle()
        with patch.object(rem.sw, "session_state", return_value="unknown"):
            self.cycle()
        self.assertIn("its screen shows something other than the prompt", self.row(W1))
        sup.set_paused(self.ws, W1, True)
        self.cycle()
        self.assertIn("not running", self.row(W1))

    def test_a_dispatch_that_cannot_start_is_looked_at_again(self):
        self.sign_in("B")
        with patch.object(pm, "dispatch_retry", side_effect=OSError):
            self.run_pass()
        self.assertEqual(self.dispatched, [])
        self.assertNotIn("restarting", self.row(W1))

    def test_a_reminder_that_cannot_be_written_is_tried_again(self):
        blocked = self.ws / "blocked"
        blocked.mkdir()
        (blocked / "results").write_text("a file where the folder should be")
        self.assertFalse(pam._remind(blocked, ["Mars"]))

    def test_a_card_for_an_older_account_is_withdrawn_and_one_gives_up_after_a_day(self):
        self.panes[self.session(W1)] = WORKING
        self.sign_in("B")
        self.cycle()
        first = self.card().id
        ACCOUNTS["C"] = ("uuid-cccc-3333", "third@example.test")
        self.addCleanup(ACCOUNTS.pop, "C")
        self.sign_in("C")
        self.run_pass()
        cards = [r for r in self.manager.store.all() if (r.subject or {}).get("source") == pam.SOURCE]
        self.assertTrue(next(r for r in cards if r.id == first).terminal)
        live = next(r for r in cards if not r.terminal)
        self.run_pass(advance=pam.CARD_GIVE_UP_S + 1)
        self.assertTrue(self.manager.get(live.id).terminal)
        self.assertIn("I stopped tracking this", self.manager.get(live.id).message)

    def test_the_card_carries_its_give_up_time_as_its_deadline(self):
        self.panes[self.session(W1)] = WORKING
        self.sign_in("B")
        self.cycle()
        card = self.card()
        self.assertEqual(card.expires_at, float(math.ceil(
            card.subject["started"] + pam.CARD_GIVE_UP_S + pam.CARD_DEADLINE_GRACE_S)))
        self.assertEqual(card.to_wire()["expires_at"], int(card.expires_at))

    def test_follow_and_the_command_line(self):
        clock = [0.0]

        def sleep(s):
            clock[0] += s
        self.sign_in("B")
        self.panes[self.session(W1)] = WORKING
        with patch.object(pam, "run_pass", side_effect=lambda *a, **k: {"result": "updated"}) as rp:
            out = pam.follow(self.ws, REPO, for_s=120, every_s=60, sleep=sleep, clock=lambda: clock[0])
        self.assertEqual((out["result"], rp.call_count), ("updated", 3))
        with patch.object(pam, "run_pass", return_value={"result": "settled"}), \
                patch("sys.stdout", new=io.StringIO()) as o:
            self.assertEqual(pam.main(["--workspace", str(self.ws), "pass"]), 0)
        self.assertEqual(json.loads(o.getvalue())["result"], "settled")
        with patch.object(pam, "follow", side_effect=OSError), patch("sys.stdout", new=io.StringIO()) as o:
            self.assertEqual(pam.main(["--workspace", str(self.ws), "follow", "--every", "1"]), 1)

    def test_the_sweep_step_reports_a_failure_and_goes_on(self):
        with patch.object(pam, "run_pass", side_effect=RuntimeError):
            self.assertEqual(rem.account_move_step(self.ws, REPO), {"result": "failed", "why": "RuntimeError"})


class Adoption(Pool):
    """No stored sign-in file in the folder: sessions pick the new sign-in up by themselves, so nothing
    restarts; a worker stopped at its usage limit is sent continue, once per worker and account."""

    WORKERS = {W1: "claude", W2: "claude"}
    STORED_SIGNIN = False

    def setUp(self):
        super().setUp()
        self.now = time.time()  # the launch records carry the real clock

    def continues(self, w=W1):
        return [t for t in self.typed if t[0] == self.session(w)]

    def test_idle_and_busy_workers_are_never_restarted(self):
        self.panes[self.session(W2)] = WORKING
        self.sign_in("B")
        for _ in range(4):
            self.cycle(advance=pam.MOVE_AGAIN_S + 1)
        self.assertEqual((self.kills, self.spawned, self.dispatched, self.typed), ([], [], [], []))
        for w in (W1, W2):
            self.assertEqual(self.row(w), f"{LABELS[w]}: will use the new account from its next request")
        msg = self.last["rows"]
        self.assertIn("The core: will use the new account from its next request", msg)
        for claim in ("restarting", "until it restarts", "on the new account ✓", "Move now"):
            self.assertNotIn(claim, msg)
        self.assertIsNone(self.card(), "sessions that follow by themselves ask the owner nothing: no card")

    def test_a_worker_parked_at_its_limit_is_sent_continue_exactly_once(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.cycle()
        self.assertEqual(self.continues(), [(self.session(W1), "continue",
                                             ("--refuse-if-pending", "--require-stopped"))])
        self.assertEqual(self.row(W1), "Mars: sent continue, and not seen to go on yet (was stopped at its limit)")
        for _ in range(4):  # still on the banner: it is not typed again
            self.cycle(advance=900.0)
        self.assertEqual(len(self.continues()), 1)
        self.assertEqual(self.continues(W2), [], "an idle worker is sent nothing")
        self.assertEqual((self.kills, self.spawned), ([], []))

    def test_a_seat_whose_automatic_continue_the_login_change_stopped_is_sent_continue(self):
        self.panes[self.session(W1)] = LOGIN_STOPPED
        self.sign_in("B")
        self.cycle()
        self.assertEqual(self.continues(), [(self.session(W1), "continue",
                                             ("--refuse-if-pending", "--require-stopped"))])

    def test_a_switch_back_to_the_launch_account_sends_one_more(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.cycle()
        self.cycle()  # at B's limit now: nothing more for this switch
        self.sign_in("A")
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.continues()), 2, "A to B, then B back to A")
        self.assertIn("sent continue", self.row(W1))
        self.assertNotIn("on the new account ✓", self.last["rows"], "its launch on A is from before")

    def test_switching_back_and_forth_sends_one_per_switch(self):
        self.panes[self.session(W1)] = BANNER
        for which in ("B", "A", "B"):
            self.sign_in(which)
            self.cycle()
            self.cycle()
        self.assertEqual(len(self.continues()), 3)
        self.assertEqual((self.kills, self.spawned), ([], []))

    def test_the_seat_watchers_command_after_a_switch_back(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        clh.observe_session_switch(self.ws, None)  # the core's monitor saw the switch
        out = pm._continue_instead(self.ws, REPO, W1, self.runner)
        self.sign_in("A")
        clh.observe_session_switch(self.ws, None)
        again = pm._continue_instead(self.ws, REPO, W1, self.runner)
        self.assertEqual((out["continue"], again["continue"]), ("sent", "sent"))
        self.assertEqual(pm._continue_instead(self.ws, REPO, W1, self.runner)["continue"], "already")
        self.assertEqual(len(self.continues()), 2)

    def test_a_worker_on_the_limit_menu_follows_the_switch(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.continues()), 1, "the menu closed, then one continue")
        self.assertEqual(self.escapes, [(self.session(W1), ("Escape",))])
        self.assertNotIn("usage-limit menu", self.row(W1))
        self.assertEqual(pm._continue_instead(self.ws, REPO, W1, self.runner)["continue"], "already")

    def test_a_banner_long_after_the_switch_is_not_its_doing(self):
        self.sign_in("B")
        self.cycle()  # seen; nobody parked
        self.panes[self.session(W1)] = BANNER
        self.cycle(advance=clh.SWITCH_FRESH_S + 1)
        self.assertEqual(self.continues(), [])
        self.panes[self.session(W1)] = LOGIN_STOPPED  # the CLI's own word that the switch stopped it
        self.cycle()
        self.assertEqual(len(self.continues()), 1)

    def test_a_card_left_open_by_one_switch_is_withdrawn_by_the_next(self):
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5  # it stays to send, so the card stays open
        self.sign_in("B")
        self.cycle()
        self.cycle()
        first = self.card()
        self.assertFalse(first.terminal)
        self.sign_in("A")
        self.cycle()
        self.assertTrue(self.manager.get(first.id).terminal)
        self.assertIn("changed account again", self.manager.get(first.id).message)
        with patch.object(clh, "observe_switch", return_value=None):
            self.assertEqual(self.cycle()["result"], "unread")

    def test_a_second_switch_sends_one_more(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.cycle()
        self.cycle()
        self.sign_in("C")
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.continues()), 2)

    def test_a_refused_send_is_tried_again_and_the_card_says_so(self):
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5  # a draft at its prompt
        self.sign_in("B")
        self.cycle()
        self.assertIn("Mars: stopped at its limit; continue not sent yet (pending)", self.row(W1))
        self.cycle()
        self.assertFalse(self.card().terminal, "the card waits while one is left to send")
        self.send_code = None
        self.cycle()
        self.assertEqual(len(self.continues()), 3)
        self.assertIn("sent continue", self.row(W1))
        self.cycle(advance=900.0)
        self.assertEqual(len(self.continues()), 3, "sent once it went through")

    def test_the_pass_and_the_seat_watcher_send_one_continue_between_them(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.cycle()
        out = pm._continue_instead(self.ws, REPO, W1, self.runner)
        self.assertEqual((out["result"], out["continue"]), ("continued", "already"))
        self.assertEqual(len(self.continues()), 1)

    def test_the_card_closes_once_nothing_is_left_to_send_and_is_not_raised_again(self):
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5  # the sender refuses: the worker stays stopped, which the owner is shown
        self.sign_in("B")
        self.assertEqual(self.cycle()["result"], "carded")
        self.send_code = None
        self.assertEqual(self.cycle()["result"], "updated")
        self.assertFalse(self.card().terminal, "sent, and still standing at its limit: not resolved")
        self.assertIn("Mars: sent continue, and not seen to go on yet", self.row(W1))
        self.panes[self.session(W1)] = WORKING
        self.assertEqual(self.cycle()["result"], "closed")
        self.assertTrue(self.card().terminal)
        self.assertEqual(self.row(W1), "Mars: was stopped at its limit and has gone on")
        asked = len(self.continues())
        for _ in range(3):
            self.assertEqual(self.cycle(advance=900.0)["result"], "settled")
        self.assertEqual(len(self.continues()), asked, "nothing typed once it went through")

    def test_a_switch_every_session_follows_by_itself_raises_no_card(self):
        self.panes[self.session(W1)] = BANNER
        self.panes[self.session(W2)] = WORKING
        self.sign_in("B")
        for _ in range(3):
            self.assertEqual(self.cycle()["result"], "adopting")
        self.assertIsNone(self.card(), "one continue went through; nothing is asked of the owner")
        self.assertEqual(len(self.continues()), 1)
        self.project()
        self.assertEqual(self.sent, [], "nothing is posted")

    def test_with_a_stored_signin_file_it_falls_back_to_restarting(self):
        (self.cfg / ".credentials.json").write_text("{}")
        self.panes[self.session(W2)] = BANNER
        self.sign_in("B")
        self.cycle()
        self.assertEqual(sorted(w for w, _ in self.spawned), [W1, W2], "the safe-moment restart")
        self.assertEqual(self.typed, [], "no continue on the fallback")
        self.assertIn(pam.FALLBACK_WHY, self.card().message)

    def test_the_seat_watchers_command_restarts_only_with_a_stored_signin_file(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        with self.pool():
            pm.retry(self.ws, REPO, W1, runner=self.runner, parked_only=True)
        self.assertEqual((self.kills, len(self.continues())), ([], 1))


class AdoptionEdges(Pool):
    """The adoption path's refusals and fallbacks, one at a time."""

    STORED_SIGNIN = False

    def go(self, **kw):
        return pam.continue_parked(self.ws, REPO, W1, kw.pop("to", self.digest()), runner=self.runner, **kw)

    def test_continue_refusals(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.assertEqual(pam.continue_parked(self.ws, REPO, W1, None)["result"], "refused")
        with patch.object(sup, "_open_tmux", return_value=(None, self.session(W1))):
            self.assertEqual(self.go()["why"], "it has no open run")
        sup.set_paused(self.ws, W1, True)
        self.assertIn("stopped", self.go()["why"])
        sup.set_paused(self.ws, W1, False)
        self.panes[self.session(W1)] = IDLE
        self.assertEqual(self.go()["result"], "not-stopped")
        self.panes[self.session(W1)] = BANNER
        with patch.object(clh, "write_status", side_effect=OSError):
            self.assertEqual(self.go()["why"], "its record could not be written")
        with patch.object(sup.pane_gate, "deliver", side_effect=OSError):
            self.assertEqual(self.go()["why"], "the sender could not be run")
        self.assertEqual(pam.continued_for(self.ws, W1), {}, "a send that did not happen gives its claim back")
        self.assertEqual(self.typed, [])
        self.assertEqual(self.go()["result"], "sent")
        self.assertEqual(self.go()["result"], "already")

    def test_an_unconfirmed_send_is_typed_once_more_at_most_and_never_shown_as_sent(self):
        for outcome in (125, 1, 9, 75, 124, 42, -9, subprocess.TimeoutExpired("tmux-send-line.sh", 60)):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.panes[self.session(W1)] = BANNER
                self.sign_in("B")
                self.send_code = outcome
                self.cycle(advance=0)
                self.cycle(advance=clh.CONTINUE_AGAIN_S - 1)
                self.assertEqual(len(self.typed), 1, "the session gets a moment to answer")
                for _ in range(3):
                    self.cycle()
                self.assertEqual(len(self.typed), 2, "still standing there: once more, and that is all")
                self.assertIn("continue may not have gone through", self.row(W1))
                self.assertNotIn("sent continue", self.row(W1))
                self.assertFalse(self.card().terminal, "the card stays while it is still stopped")
                self.assertEqual(pm._continue_instead(self.ws, REPO, W1, self.runner)["result"], "skipped")
                self.panes[self.session(W1)] = IDLE  # it left the limit
                self.cycle()
                self.assertEqual(self.row(W1), "Mars: was stopped at its limit and has gone on")
                self.assertTrue(self.card().terminal)

    def test_a_worker_with_our_unsent_word_in_its_box_still_stands_there(self):
        """As it happened: the word was typed and its Enter not taken; the box then hid the limit from the card."""
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.send_code = 125
        self.cycle(advance=0)
        self.send_code = None
        for held in (BANNER, AFTER_MENU, LOGIN_STOPPED):
            self.panes[self.session(W1)] = held.replace("❯ \n", "❯ continue\n")
            self.cycle()
            self.assertIn("still stopped at its limit", self.row(W1))
            self.assertFalse(self.card().terminal)
        self.assertEqual(len(self.typed), 1, "nothing is typed beside it")
        self.panes[self.session(W1)] = LOGIN_STOPPED        # its monitor took the word out
        self.cycle()
        self.assertEqual(len(self.typed), 2)
        self.assertIn("sent continue, and not seen to go on yet", self.row(W1))
        self.assertFalse(self.card().terminal)
        self.panes[self.session(W1)] = WORKING
        self.cycle()
        self.assertEqual((self.row(W1), self.card().terminal), ("Mars: was stopped at its limit and has gone on", True))

    def test_a_worker_that_ran_nothing_since_the_change_is_sent_it_once_more_though_it_was_seen_sent(self):
        self.panes[self.session(W1)] = LOGIN_STOPPED
        self.sign_in("B")
        for _ in range(4):
            self.cycle()
        self.assertEqual(len(self.typed), 2, "the CLI's own line below its last turn says that none ran since")

    def test_a_dialog_or_an_unread_screen_is_not_taken_for_gone_on(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.send_code = 5
        self.cycle()
        self.send_code = None
        self.cycle()
        self.panes[self.session(W1)] = ""
        self.cycle()
        self.assertNotIn("has gone on", self.row(W1))
        self.assertFalse(self.card().terminal)

    def test_the_card_waits_for_the_core_too(self):
        self.alive.add("sutando-core")
        self.panes["sutando-core"] = BANNER
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5
        self.sign_in("B")
        self.cycle()
        self.send_code = None
        self.cycle()
        self.panes[self.session(W1)] = WORKING
        self.cycle()
        self.assertIn("The core: stopped at its limit", self.card().message)
        self.assertFalse(self.card().terminal)
        self.panes["sutando-core"] = WORKING
        self.cycle()
        self.assertTrue(self.card().terminal)
        self.assertEqual([t for t in self.typed if t[0] == "sutando-core"], [], "its own monitor sends the core's")

    def test_a_dialog_below_the_box_is_named_on_the_card_and_counts_as_not_continued(self):
        said = "tmux-send-line: not sent: an unknown line stands below its input box: 'Delete it? (yes/no)'"
        real = self.runner

        def runner(argv, **kw):
            done = real(argv, **kw)
            return subprocess.CompletedProcess(argv, 11, "", said + "\n") if argv[1:2] and argv[1].endswith("tmux-send-line.sh") else done
        self.alive.add("sutando-core")
        self.panes["sutando-core"] = AFTER_MENU + "  Delete it? (yes/no)\n"
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        with patch.object(self, "runner", runner):
            for _ in range(3):
                self.cycle()
        why = "stopped at its limit; continue is not typed while an unknown line stands below its input box: 'Delete it? (yes/no)'"
        self.assertEqual(self.row(W1), f"Mars: {why}")
        self.assertIn(f"The core: {why}", self.card().message)
        self.assertEqual(pam.continued_for(self.ws, W1), {}, "its one continue is not spent")
        self.panes[self.session(W1)] = BANNER
        self.cycle()
        self.assertIn("sent continue", self.row(W1))

    # What a session that stood at its limit may turn into without going on: its screen (None: closed), and its row.
    LEFT_STANDING = (
        ("closed", None, "closed while it stood at its limit"),
        ("signed out", f"{DONE}  ⎿  Please run /login · API Error: 401\n{RULE}❯ \n{RULE}{FOOTER}", "signed out while it stood"),
        ("login menu", "Select login method:\n❯ 1. Claude account with subscription\n  2. Anthropic Console account\n", "signed out while it stood"),
        ("a shell", "me@mac work % \n", "its window no longer shows Claude Code"),
        ("their words, limit", BANNER.replace("❯ \n", "❯ could you check\n"), "with unsent words in its input box"),
        ("their words, sign-in", LOGIN_STOPPED.replace("❯ \n", "❯ could you check\n"), "with unsent words in its input box"),
        ("their words behind ours", AFTER_MENU.replace("❯ \n", "❯ continue with the\n"), "with unsent words in its input box"),
        ("a question", "Do you want to proceed?\n❯ 1. Yes\n  2. No\n", "its screen now asks something"),
        ("no answer", "", "its screen cannot be read now"))

    def carded(self, *stopped):
        """A card open for the switch to B, with these sessions and Venus stopped at their limit."""
        self.setUp()
        self.WORKERS = {W1: "claude", W2: "claude"}
        self.setUp()
        self.alive.add("sutando-core")
        self.panes["sutando-core"] = IDLE
        for name in (*stopped, self.session(W2)):
            self.panes[name] = BANNER
        self.sign_in("B")
        self.send_code = 5
        self.cycle()                    # Venus's send is refused, which raises the card
        self.send_code = None
        self.cycle()
        self.panes[self.session(W2)] = WORKING

    def becomes(self, name, pane):
        if pane is None:
            self.alive.discard(name)
        else:
            self.panes[name] = pane

    def test_the_card_is_never_resolved_while_a_worker_that_stood_did_not_go_on(self):
        for what, pane, row in self.LEFT_STANDING:
            with self.subTest(what):
                self.carded(self.session(W1))
                self.becomes(self.session(W1), pane)
                for _ in range(2):
                    self.cycle()
                    self.assertFalse(self.card().terminal)
                    self.assertIn(row, self.row(W1))
                self.assertEqual(self.row(W2), "Venus: was stopped at its limit and has gone on")
                self.becomes(self.session(W1), WORKING)
                self.alive.add(self.session(W1))
                self.cycle()
                self.assertTrue(self.card().terminal, "at work again")
                self.assertNotIn("stopped tracking", self.card().message)

    def test_the_card_is_never_resolved_while_the_core_that_stood_did_not_go_on(self):
        for what, pane, row in self.LEFT_STANDING:
            with self.subTest(what):
                self.carded("sutando-core")
                self.becomes("sutando-core", pane)
                for _ in range(2):
                    self.cycle()
                    self.assertFalse(self.card().terminal)
                    self.assertIn("The core: ", self.card().message)
                    self.assertIn(row, next(ln for ln in self.card().message.splitlines() if ln.startswith("The core:")))
                self.becomes("sutando-core", IDLE)
                self.alive.add("sutando-core")
                self.cycle()
                self.assertTrue(self.card().terminal, "at its prompt with nothing in the way")

    def test_one_that_went_on_and_is_closed_or_asks_later_holds_nothing_open(self):
        self.carded(self.session(W1), "sutando-core")
        self.panes[self.session(W2)] = BANNER       # keeps the card open meanwhile
        self.panes[self.session(W1)] = self.panes["sutando-core"] = WORKING
        self.cycle()
        self.alive.discard(self.session(W1))
        self.panes["sutando-core"] = "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"
        self.panes[self.session(W2)] = WORKING
        self.cycle()
        self.assertTrue(self.card().terminal)

    def test_one_that_stood_and_was_sent_continue_before_the_card_is_remembered_too(self):
        self.setUp()
        self.WORKERS = {W1: "claude", W2: "claude"}
        self.setUp()
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.cycle()
        self.assertIsNone(self.card())
        self.alive.discard(self.session(W1))        # closed before the card another session raises
        self.panes[self.session(W2)] = BANNER
        self.send_code = 5
        self.cycle()
        self.panes[self.session(W2)] = WORKING
        self.cycle()
        self.assertFalse(self.card().terminal)
        self.assertIn("closed while it stood at its limit", self.row(W1))

    def test_one_no_longer_in_the_pool_is_said_as_that(self):
        self.carded(self.session(W1))
        roster = self.ws / "state" / "roster.json"
        kept = json.loads(roster.read_text())
        kept["workers"][W1]["state"] = "retired"
        roster.write_text(json.dumps(kept))
        self.cycle()
        self.assertIn("no longer one of the sessions", self.row(W1))
        self.assertFalse(self.card().terminal)

    def test_a_worker_restarted_onto_the_new_account_and_stopped_there_is_not_gone_on(self):
        self.carded(self.session(W1))
        sw.record_launch_account(self.ws, self.session(W1), sw.launch_account(W1))
        self.cycle()
        self.assertEqual(self.row(W1), "Mars: restarted on the new account, and stopped at a usage limit")
        self.assertFalse(self.card().terminal)
        self.panes[self.session(W1)] = IDLE
        self.cycle()
        self.assertEqual((self.row(W1), self.card().terminal), ("Mars: on the new account ✓", True))

    def test_the_adoption_card_carries_its_give_up_time_as_its_deadline(self):
        self.carded(self.session(W1))
        card = self.card()
        self.assertEqual(card.expires_at, float(math.ceil(
            card.subject["started"] + pam.CARD_GIVE_UP_S + pam.CARD_DEADLINE_GRACE_S)))

    def swept(self):
        """The bridge's drive got to the deadline before this script's pass: expired, shown, archived."""
        card = self.card()
        self.now = card.expires_at
        for _ in range(2):
            if pending_ids(self.manager, clock=lambda: self.now):
                self.project()
        self.assertEqual(self.manager.get(card.id).status, "expired")
        return card

    def test_a_card_its_deadline_closed_first_is_not_raised_again(self):
        self.carded(self.session(W1))
        card = self.swept()
        self.panes[self.session(W1)] = BANNER     # stuck again, where a card would be raised
        self.assertEqual(self.cycle()["result"], "settled")
        self.assertEqual(self.cycle()["result"], "settled")
        self.assertEqual([r.id for r in self.manager.store.all()], [], "no second card")
        self.assertEqual(self.manager.get(card.id).status, "expired")

    def stuck(self):
        """Mars on the limit banner with its continue refused: the state a card is raised for."""
        self.alive.add("sutando-core")
        self.panes["sutando-core"] = IDLE
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5

    def open_card_for(self, which):
        """The one open card, which is for the account the folder holds now."""
        card, = [r for r in self.manager.active() if (r.subject or {}).get("source") == pam.SOURCE] or [None]
        self.assertIsNotNone(card, f"no open card for {which}")
        self.assertEqual(card.subject["to"], self.digest(), which)
        return card

    def shown(self):
        """What the room was sent: ({card id: how often it was posted as a new message}, {card id: its last wire})."""
        posts, last = {}, {}
        for p in self.sent:
            wire = p["extra_content"].get(WIRE_FIELD)
            if wire:
                posts[wire["id"]] = posts.get(wire["id"], 0) + (p["op"] != "edit")
                last[wire["id"]] = wire
        return posts, last

    def one_card_is_shown(self, new, *old):
        """In the room: `new` is the one open card, posted once; each of `old` was edited to a closed one."""
        posts, last = self.shown()
        self.assertEqual(posts, {r.id: 1 for r in (new, *old)}, "each card is one message")
        self.assertEqual([i for i, w in last.items() if w["status"] in ("pending", "in_progress")], [new.id])
        stored = self.manager.get(new.id)
        self.assertEqual((last[new.id]["revision"], last[new.id]["message"]), (stored.revision, stored.message),
                         "shown as it is stored")
        for r in old:
            self.assertEqual((last[r.id]["status"], self.manager.get(r.id).terminal), (self.manager.get(r.id).status, True))

    def restarted(self):
        """The card drive and the script after a restart: a manager read from the disk anew."""
        self.manager = type(self.manager)(type(self.manager.store)(self.manager.store.root))
        for _ in range(2):
            if pending_ids(self.manager, clock=lambda: self.now):
                self.project()
            self.cycle()

    def test_a_sign_in_that_changes_as_a_pass_starts_still_gets_its_card(self):
        self.stuck()
        self.sign_in("B")
        real, calls = clh.observe_switch, []

        def changes_first(*a, **kw):
            if not calls:
                self.sign_in("C")  # after the pass read the account, before the switch is recorded
            calls.append(1)
            return real(*a, **kw)
        with patch.object(clh, "observe_switch", side_effect=changes_first):
            first = self.cycle()
        self.assertEqual(first["result"], "carded")
        early = self.manager.get(first["hitl_id"])
        self.assertNotEqual(early.subject["to"], self.digest(), "raised for the account read before the change")
        self.cycle()
        self.cycle()
        self.assertEqual(self.manager.get(early.id).status, "cancelled")
        new = self.open_card_for("the account the folder holds")
        self.assertNotEqual(new.id, early.id)
        self.one_card_is_shown(new, early)
        self.restarted()
        self.assertEqual(self.open_card_for("the same card after a restart").id, new.id)
        self.one_card_is_shown(new, early)

    def test_a_switch_history_written_anew_still_gets_its_card(self):
        self.stuck()
        seen = []
        for which in ("B", "C"):  # two switches, each card closed after its day
            self.sign_in(which)
            self.cycle()
            self.cycle(advance=pam.CARD_GIVE_UP_S + 1)
            seen.append(self.card().id)
            self.assertTrue(self.card().terminal, which)
        closed = set(seen)
        clh.status_read_path(clh.SWITCH_FILE, self.ws).write_text("{broken")
        self.sign_in("B")
        self.cycle()
        self.cycle()
        new = self.open_card_for("the switch after the history was lost")
        self.assertNotIn(new.id, closed)
        old = [self.manager.get(i) for i in seen]
        self.one_card_is_shown(new, *old)
        self.restarted()
        self.assertEqual(self.open_card_for("the same card after a restart").id, new.id)
        self.one_card_is_shown(new, *old)

    def test_inside_the_grace_this_scripts_pass_closes_the_card_not_its_deadline(self):
        self.carded(self.session(W1))
        card = self.card()
        self.now = card.subject["started"] + pam.CARD_GIVE_UP_S + pam.CARD_DEADLINE_GRACE_S - 1
        self.assertEqual(pending_ids(self.manager, clock=lambda: self.now), [])
        self.assertEqual(self.manager.get(card.id).status, "pending", "the drive leaves it inside the grace")
        self.cycle(advance=0)
        closed = self.manager.get(card.id)
        self.assertEqual(closed.status, "resolved")
        self.assertIn("I stopped tracking this", closed.message)

    def test_after_a_day_it_says_that_it_stopped_tracking(self):
        self.carded(self.session(W1))
        self.cycle(advance=pam.CARD_GIVE_UP_S - 600)
        self.assertFalse(self.card().terminal)
        self.cycle(advance=600)
        self.assertTrue(self.card().terminal)
        self.assertIn("I stopped tracking this", self.card().message)
        self.assertEqual(self.cycle()["result"], "settled", "and no second card")

    def test_an_enter_that_was_never_taken_is_said_as_that_and_typed_once_more(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.send_code = 10
        self.cycle()
        self.assertEqual(len(self.typed), 1)
        self.assertIn("continue was typed, but its Enter was not taken, so it was removed again", self.row(W1))
        self.assertFalse(clh.left_continue(self.ws, self.session(W1)), "a continue standing there later is a person's")
        self.send_code = None
        for _ in range(3):
            self.cycle()
        self.assertEqual(len(self.typed), 2)

    def test_the_record_a_model_switch_reads_is_the_one_written_here(self):
        self.assertEqual(clh.SEAT_CONTINUE_FILE, pam.CONTINUE_FILE)
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        seat = self.session(W1)
        self.assertFalse(clh.left_continue(self.ws, seat))
        self.send_code = 9
        self.assertEqual(self.go()["result"], "unknown")
        at = pam.continued_for(self.ws, W1)["at"]
        self.assertTrue(clh.left_continue(self.ws, seat, now=at + 480))
        self.assertFalse(clh.left_continue(self.ws, None, now=at + 480), "the core's is its own")
        self.assertTrue(clh.left_continue(self.ws, seat, now=at + 7 * 3600), "it is ours however long it stands there")
        self.assertTrue(clh.left_continue(self.ws, seat, removed=True, now=at + 480))
        self.assertFalse(clh.left_continue(self.ws, seat, now=at + 480))
        self.assertEqual(clh.main(["left-continue", "--workspace", str(self.ws), "--seat", seat]), 1)
        self.assertEqual(self.go(now=at + 5)["result"], "already", "its one continue stays spent for now")

    def test_an_unconfirmed_send_whose_record_cannot_be_kept_still_reports_unknown(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.send_code = 125
        real = clh.write_status

        def second_fails(name, *a, **k):
            if name.startswith("account-move-continue") and getattr(second_fails, "n", 0):
                raise OSError("disk full")
            second_fails.n = getattr(second_fails, "n", 0) + (name.startswith("account-move-continue"))
            return real(name, *a, **k)
        with patch.object(clh, "write_status", side_effect=second_fails):
            self.assertEqual(self.go()["result"], "unknown")
        self.assertEqual(self.go()["result"], "already", "its claim stands")
        self.assertEqual(pam.stopped_at_limit(""), "")

    def test_a_sender_that_could_not_run_is_tried_again(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        self.send_code = OSError("no bash")
        self.assertEqual(self.go()["result"], "refused")
        self.send_code = None
        self.assertEqual(self.go()["result"], "sent")

    def test_the_limit_menu_is_closed_with_escape_and_never_typed_into(self):
        self.assertEqual(pam.stopped_at_limit(MENU), "menu")
        gate = sup.pane_gate
        self.assertFalse(gate.limit_holds(MENU, gate.CLAUDE) or gate.stopped_by_sign_in(MENU, gate.CLAUDE),
                         "the sender's own guard refuses this frame")
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.assertEqual(self.go()["result"], "sent")
        self.assertEqual(self.escapes, [(self.session(W1), ("Escape",))])
        self.assertEqual([t[1] for t in self.typed], ["continue"], "typed only once the menu was gone")
        self.assertEqual(self.go()["result"], "already")
        self.assertEqual(len(self.escapes), 1)

    def test_a_limit_menu_on_a_stale_switch_is_left_to_its_card(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.assertEqual(self.go(fresh=False)["result"], "menu")
        self.assertEqual((self.escapes, self.typed), ([], []))
        self.assertIn("usage-limit menu, which takes no typed continue",
                      pam.line("Mars", pam.MENU))

    def test_a_delivered_escape_with_a_late_redraw_is_never_sent_again(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.after_escape = None  # the key landed; the menu is still drawn when the pane is read
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual(pam.continued_for(self.ws, W1)["state"], pam.ESCAPED, "a visible menu is not a lost key")
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual((len(self.escapes), self.typed), (1, []), "one Escape per switch")
        self.panes[self.session(W1)] = AFTER_MENU  # the redraw arrives
        self.assertEqual(self.go()["result"], "sent")
        self.assertEqual((len(self.escapes), [t[1] for t in self.typed]), (1, ["continue"]))
        self.assertEqual(self.go()["result"], "already")

    def test_an_uncertain_escape_keeps_its_claim_and_is_never_sent_again(self):
        for outcome in (125, 124, 42, subprocess.TimeoutExpired("tmux-pane-keys.sh", 22)):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.panes[self.session(W1)] = MENU
                self.sign_in("B")
                self.escape_code, self.after_escape = outcome, None
                self.assertEqual(self.go()["result"], "menu")
                self.assertEqual(pam.continued_for(self.ws, W1)["state"], pam.ESCAPE_UNKNOWN)
                self.escape_code = 0
                self.assertEqual(self.go()["result"], "menu")
                self.assertEqual(len(self.at_dispatch), 1, "never dispatched a second time")
                self.assertEqual(self.typed, [])

    def test_a_refused_continue_after_the_escape_keeps_the_escape_spent(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        with patch.object(sup.pane_gate, "deliver", side_effect=OSError):
            self.assertEqual(self.go()["why"], "the sender could not be run")
        self.assertEqual(pam.continued_for(self.ws, W1)["state"], pam.ESCAPED)
        write = clh.write_status

        def claim_only(n, data, **kw):
            if data.get("state") != "claimed":
                raise OSError("read-only")
            return write(n, data, **kw)
        with patch.object(sup.pane_gate, "deliver", side_effect=OSError), \
                patch.object(clh, "write_status", side_effect=claim_only):
            self.assertEqual(self.go()["result"], "refused")
        self.assertEqual(len(self.escapes), 1, "one Escape for the switch")

    def test_a_menu_closed_before_dispatch_gets_no_key(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")

        def resumes():
            self.panes[self.session(W1)] = WORKING
        self.before_keys = resumes
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual((self.escapes, self.typed), ([], []), "no key reaches the working screen")
        self.assertEqual(pam.continued_for(self.ws, W1), {}, "the fence refused: no key, so the claim goes back")
        self.before_keys = None
        self.assertEqual(self.go()["result"], "not-stopped")
        self.assertEqual(len(self.at_dispatch), 1)

    def test_a_screen_redrawn_in_place_before_dispatch_gets_no_key(self):
        # Another dialog drawn over the menu: same process, cursor and history size, different rows.
        other = MENU.replace("Stop and wait for limit to reset", "Yes, and don't ask again")
        self.assertNotEqual(other, MENU)
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")

        def redraws():
            self.panes[self.session(W1)] = other
        self.before_keys = redraws
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual((self.escapes, self.typed), ([], []), "no key reaches the screen drawn over the menu")
        meta, rows = self.fences[0]
        self.assertEqual(len(meta), 4)
        self.assertGreaterEqual(len(rows), 2, "the fence names the menu's own rows")
        self.assertEqual(pam.continued_for(self.ws, W1), {}, "the fence refused: no key, so the claim goes back")

    def test_a_menu_whose_caret_moved_before_dispatch_gets_no_key(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        moved = MENU.replace("❯ 1.", "  1.").replace("\n2.", "\n❯ 2.")
        self.assertNotEqual(moved, MENU)
        self.before_keys = lambda: self.panes.__setitem__(self.session(W1), moved)
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual((self.escapes, pam.continued_for(self.ws, W1)), ([], {}))

    def test_a_menu_panel_under_transcript_with_no_blank_line_gets_its_one_escape(self):
        long_row = "  " + "transcript text " * 8
        self.assertGreater(len(long_row), self.WIDTH, "a line the CLI wraps and capture-pane -J joins")
        screen = ("● Picked up the task.\n  ⎿\u00a0\n" + long_row + "\n  QUEUE: 5 pending after this\n"
                  "3 background updates waiting while this panel is open\n" + "▔" * self.WIDTH + "\n"
                  "  What do you want to do?\n"
                  "  ❯ 1. Stop and wait for limit to reset\n"
                  "    2. Wait here, then continue automatically at Dec 19 at 1am\n"
                  "    3. Add funds to continue with usage credits\n"
                  "  Enter to confirm · Esc to cancel\n")
        self.assertEqual(pam.stopped_at_limit(screen), "menu")
        self.assertEqual(pam.menu_context(screen), ["  What do you want to do?", "  Enter to confirm · Esc to cancel"])
        self.panes[self.session(W1)] = screen
        self.sign_in("B")
        self.go()
        self.assertEqual(self.escapes, [(self.session(W1), ("Escape",))])

    def test_what_is_drawn_under_the_key_hint_is_not_part_of_the_menu(self):
        wide = "  " + "status text " * 10
        for under in (RULE + "❯ \n" + RULE + wide + "\n", wide + "\n"):
            self.assertEqual(pam.menu_context(MENU + under), pam.menu_context(MENU), under[:20])
        no_hint = MENU.replace("Enter to confirm · Esc to cancel\n", "")
        self.assertNotIn(wide, pam.menu_context(no_hint + RULE + wide + "\n"), "a rule ends the panel too")
        self.panes[self.session(W1)] = MENU + wide + "\n"
        self.sign_in("B")
        self.go()
        self.assertEqual(self.escapes, [], "anything drawn under the hint means the rows are not holding the input")

    def test_an_escape_not_sent_says_why_on_the_card_and_in_each_pass(self):
        rows, around = ["❯ 1. a", "  2. b"], ["heading", "hint"]
        ok = ["%1", "9", "0", "0", "0", "3", "4", "2", "5", "0"]
        for want, args in {
            "": (rows, around, ok),
            "the menu was gone when it was read again": ([], [], []),
            "tmux could not read the pane": (rows, around, []),
            "choice 2 is not drawn as one screen row": (rows, around, ok[:6] + ["0"] + ok[7:]),
            "line 1 around the menu is not drawn as one screen row": (rows, around, ok[:7] + ["0"] + ok[8:]),
            "a running turn's line is on the screen": (rows, around, ok[:-1] + ["7"]),
        }.items():
            self.assertEqual(pam._undrawn(*args), want)
        self.assertEqual(pam._undrawn(rows, [], ok), "", "the rows alone identify the menu")
        self.panes[self.session(W1)] = MENU

        def cannot_run(argv, **kw):
            if argv[:1] == ["bash"]:
                raise OSError("no bash")
            return self.runner(argv, **kw)
        self.assertEqual(pam.send_menu_escape(self.socket, self.session(W1), cannot_run),
                         ("not-sent", "the key sender could not be run"))

    def test_a_menu_whose_heading_or_working_state_changed_before_dispatch_gets_no_key(self):
        # The numbered choices stay drawn where they were; only what surrounds them changes.
        heading = MENU.replace("What do you want to do?", "Allow this command to run?")
        hint = MENU.replace("Enter to confirm · Esc to cancel", "Enter to confirm · Esc to go back")
        working = MENU + "\n✳ Thinking… (2s · Esc to interrupt)\n"
        self.assertEqual(pam.menu_context(MENU), ["❯ /rate-limit-options", "What do you want to do?",
                                                  "Enter to confirm · Esc to cancel"])
        self.assertEqual(pam.menu_context(IDLE), [])
        for name, after in (("heading", heading), ("key hint", hint), ("turn in flight", working)):
            with self.subTest(case=name):
                self.setUp()
                self.assertNotEqual(after, MENU)
                self.assertEqual(pam.menu_rows(after), pam.menu_rows(MENU), "the choices are as they were")
                self.panes[self.session(W1)] = MENU
                self.sign_in("B")
                self.before_keys = lambda: self.panes.__setitem__(self.session(W1), after)
                self.assertEqual(self.go()["result"], "menu")
                self.assertEqual((self.escapes, self.typed, pam.continued_for(self.ws, W1)), ([], [], {}))

    def test_a_screen_redrawn_between_the_read_and_the_fence_is_never_dispatched(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.before_screen = lambda: self.panes.__setitem__(self.session(W1), WORKING)
        self.assertEqual(self.go()["result"], "menu")
        self.assertEqual((self.at_dispatch, self.escapes, self.typed), ([], [], []))

    def test_a_heading_or_hint_redrawn_between_the_read_and_the_fence_is_never_dispatched(self):
        for name, after in (("heading", MENU.replace("What do you want to do?", "Allow this command to run?")),
                            ("key hint", MENU.replace("Enter to confirm · Esc to cancel", "Enter to confirm"))):
            with self.subTest(case=name):
                self.setUp()
                self.assertEqual(pam.menu_rows(after), pam.menu_rows(MENU), "the choices are as they were")
                self.panes[self.session(W1)] = MENU
                self.sign_in("B")
                self.before_screen = lambda: self.panes.__setitem__(self.session(W1), after)
                self.go()
                self.assertEqual(self.escapes, [])

    def test_a_menu_read_with_no_heading_or_hint_beside_it_gets_the_key(self):
        bare = "\n".join(pam.menu_rows(MENU)) + "\n"
        self.assertEqual((pam.stopped_at_limit(bare), pam.menu_context(bare)), ("menu", []))
        self.panes[self.session(W1)] = bare
        self.sign_in("B")
        self.go()
        self.assertEqual(self.escapes, [(self.session(W1), ("Escape",))])

    def test_only_a_live_numbered_menu_has_rows_to_fence(self):
        self.assertEqual(pam.menu_rows(""), [])
        self.assertEqual(pam.menu_rows(IDLE), [])
        self.assertEqual(pam.menu_rows("What next?\n❯ 1. Stop and wait for limit to reset\n"), [], "one row")
        self.assertEqual(pam.menu_rows("  1. Stop and wait\n  2. Add funds\n"), [], "no caret: not live")
        rows = pam.menu_rows(MENU)
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            search = pam._row_search(row)
            self.assertRegex(search, r"^#\{C/r:\^(?:[A-Za-z0-9 .]|\[\^ \]\+)* \*\$\}$", "no format or quoting syntax in a row")
        self.assertEqual(pam._row_search("  2. a,b #{x} 'q'  "), "#{C/r:^  2. a.b ..x. .q. *$}")
        self.assertEqual(pam._row_search("❯ 1. Stop"), "#{C/r:^[^ ]+ 1. Stop *$}")
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        with patch.object(pam, "menu_rows", return_value=[]):
            self.assertEqual(self.go()["result"], "menu")
        self.assertEqual(self.at_dispatch, [])

    def test_a_menu_gone_at_the_send_time_read_is_never_dispatched(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        reads = []
        real = self.runner

        def closes_on_second_read(argv, **kw):
            if "capture-pane" in argv:
                reads.append(argv)
                if len(reads) == 2:
                    self.panes[self.session(W1)] = WORKING
            return real(argv, **kw)
        self.assertEqual(pam.continue_parked(self.ws, REPO, W1, self.digest(), runner=closes_on_second_read)["result"],
                         "menu")
        self.assertEqual((self.at_dispatch, self.escapes, self.typed), ([], [], []))

    def test_a_busy_sender_or_one_that_cannot_start_sends_no_key_and_gives_the_claim_back(self):
        for outcome in (75, 2, OSError("no bash")):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.panes[self.session(W1)] = MENU
                self.sign_in("B")
                self.escape_code = outcome
                self.assertEqual(self.go()["result"], "menu")
                self.assertEqual(pam.continued_for(self.ws, W1), {})

    def test_the_claim_is_written_before_the_escape_and_a_failed_claim_sends_none(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        with patch.object(clh, "write_status", side_effect=OSError("read-only")):
            self.assertEqual(self.go()["why"], "its record could not be written")
        self.assertEqual((self.at_dispatch, self.escapes), ([], []))
        self.assertEqual(self.go()["result"], "sent")
        self.assertEqual(self.at_dispatch[0]["state"], "claimed", "claimed before the key went out")
        self.assertEqual(self.at_dispatch[0]["key"], self.digest())

    def test_an_unread_screen_sends_no_key(self):
        session = self.session(W1)

        def broken(argv, **kw):
            raise OSError("no tmux")
        self.assertEqual(pam._screen(self.socket, session, broken), [])
        self.assertEqual(pam._screen(self.socket, session, lambda a, **k: subprocess.CompletedProcess(a, 0, "x y", "")),
                         [])
        self.panes[session] = MENU
        self.sign_in("B")
        with patch.object(pam, "_screen", return_value=[]):
            self.assertEqual(self.go()["result"], "menu")
        self.assertEqual(self.at_dispatch, [])

    def test_an_escape_that_cannot_run_and_records_that_cannot_be_kept(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")

        def no_keys(argv, **kw):
            if argv[:1] == ["bash"] and argv[1].endswith("tmux-pane-keys.sh"):
                raise OSError("no bash")
            return self.runner(argv, **kw)
        self.assertEqual(pam.continue_parked(self.ws, REPO, W1, self.digest(), runner=no_keys)["result"], "menu")
        self.assertEqual(self.typed, [])
        record = self.ws / "state" / f"account-move-continue.{self.session(W1)}.json"
        write, calls = clh.write_status, []

        def claim_only(*a, **kw):
            calls.append(a)
            if len(calls) > 1:
                raise OSError("read-only")
            return write(*a, **kw)
        for after, code, want in ((None, 0, "menu"), (IDLE, 0, "unknown"), (AFTER_MENU, 75, "menu")):
            self.panes[self.session(W1)], self.after_escape, self.escape_code = MENU, after, code
            record.unlink(missing_ok=True)
            calls.clear()
            with patch.object(clh, "write_status", side_effect=claim_only):
                self.assertEqual(self.go()["result"], want)
        self.assertEqual(self.typed, [])

    def test_a_menu_that_closes_onto_no_limit_is_never_typed_into(self):
        self.panes[self.session(W1)] = MENU
        self.sign_in("B")
        self.after_escape = IDLE
        self.assertEqual(self.go()["result"], "unknown")
        self.assertEqual(self.typed, [])
        self.assertEqual(self.go()["result"], "already", "never escaped or typed into again")
        self.assertEqual((len(self.escapes), self.typed), (1, []))


    def test_records_that_cannot_be_read(self):
        (self.ws / "state" / f"account-move-continue.{self.session(W1)}.json").write_text("[]")
        self.assertEqual(pam.continued_for(self.ws, W1), {})
        (self.ws / "state" / pam.ADOPTED_FILE).write_text("[]")
        self.assertEqual(pam._adopted(self.ws), "")

    def test_the_folder_a_worker_signs_in_from(self):
        self.assertEqual(pam.signin_folder(self.ws, W1), str(self.cfg))
        (self.ws / "state" / f"core-launch-account.{self.session(W1)}.json").unlink()
        self.assertEqual(pam.signin_folder(self.ws, W1), str(self.cfg), "no record and no folder of its own")
        own = worker_claude_folder.folder(self.cfg, W1)
        own.mkdir(parents=True)
        self.assertEqual(pam.signin_folder(self.ws, W1), str(own))
        self.assertEqual(pam.signin_folder(self.ws, "../x"), str(self.cfg))

    def test_the_seat_watchers_command_with_no_account_change_sends_nothing(self):
        self.panes[self.session(W1)] = BANNER
        out = pm._continue_instead(self.ws, REPO, W1, self.runner)
        self.assertEqual(out["result"], "skipped")
        self.assertEqual(self.typed, [])

    def test_a_press_and_the_give_up(self):
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5
        self.sign_in("B")
        self.cycle()
        self.press(pam.CHECK)
        self.cycle()
        self.assertFalse(self.card().terminal, "still one left to send")
        self.cycle(advance=pam.CARD_GIVE_UP_S)
        self.assertTrue(self.card().terminal)

    def test_a_worker_on_the_new_account_or_continued_by_its_watcher(self):
        self.panes[self.session(W1)] = BANNER
        self.sign_in("B")
        pm._continue_instead(self.ws, REPO, W1, self.runner)  # the seat's watcher got there first
        self.panes[self.session(W1)] = IDLE
        self.cycle()
        self.assertIn("has gone on", self.row(W1))
        sw.record_launch_account(self.ws, self.session(W1), sw.launch_account(W1))  # restarted since
        self.cycle()
        self.assertEqual(self.row(W1), "Mars: on the new account ✓")
        self.assertEqual(len(self.continues_typed()), 1)

    def test_nothing_to_show_and_records_that_cannot_be_written(self):
        self.sign_in("B")
        clh.record_launch_account(self.ws, self.digest())  # the core started on B
        sw.record_launch_account(self.ws, self.session(W1), sw.launch_account(W1))
        self.assertEqual(self.cycle()["result"], "settled", "every session is on it already")
        self.sign_in("C")
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5
        self.assertEqual(self.cycle()["result"], "carded")
        self.panes[self.session(W1)] = IDLE
        with patch.object(clh, "write_status", side_effect=OSError):
            self.assertEqual(self.cycle()["result"], "closed", "an unkept close record still closes it")
        self.assertEqual(self.card().subject["workers"][W1]["why"], "", "the new reading is kept")
        self.panes[self.session(W1)] = BANNER
        self.send_code = 5
        real = clh.write_status

        def first_only(name, *a, **k):  # the claim is written, giving it back fails
            if getattr(first_only, "done", False):
                raise OSError("disk full")
            first_only.done = True
            return real(name, *a, **k)
        with patch.object(clh, "write_status", side_effect=first_only):
            self.assertEqual(self.go(to=self.digest())["result"], "refused")

    def continues_typed(self):
        return [t for t in self.typed if t[1] == "continue"]


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealMenuFence(unittest.TestCase):
    """send_menu_escape against a private tmux server: the fence is tmux's own reading of the screen."""
    OTHER = MENU.replace("Stop and wait for limit to reset", "Yes, and don't ask again")
    # Draws $1 over the screen line by line and parks the cursor: no scroll, so no history.
    PANE = ("draw() { printf '\\033[H'; while IFS= read -r l; do printf '\\033[2K%s\\r\\n' \"$l\"; done < \"$1\";"
            " printf '\\033[12;1H'; }\n"
            "stty raw -echo; draw {d}/menu\n"
            "( while [ ! -e {d}/swap ]; do sleep 0.05; done; draw {d}/other; touch {d}/swapped ) &\n"
            "cat > {d}/bytes\n")

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pk", dir="/tmp"))
        self.sock = str(self.dir / "s")
        (self.dir / "menu").write_text(MENU)
        (self.dir / "other").write_text(self.OTHER)
        (self.dir / "pane.sh").write_text(self.PANE.replace("{d}", str(self.dir)))
        subprocess.run(["tmux", "-S", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "120",
                        "-y", "30", f"sh {self.dir}/pane.sh"], check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(subprocess.run, ["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        self.wait(lambda: pam.stopped_at_limit(pam.capture(self.sock, "w", subprocess.run)) == "menu")

    def wait(self, ready):
        end = time.time() + 10
        while not ready():
            self.assertLess(time.time(), end, "the pane never got there")
            time.sleep(0.05)

    def got(self):
        time.sleep(0.5)
        return (self.dir / "bytes").read_bytes()

    def test_escape_reaches_the_menu_still_drawn(self):
        self.assertEqual(pam.send_menu_escape(self.sock, "w"), ("sent", ""))
        self.wait(lambda: (self.dir / "bytes").read_bytes() == b"\x1b")

    def test_a_line_drawn_under_the_menu_gets_no_key_however_wide(self):
        # Anything under the key hint (here a line wider than the 120-wide pane) means the rows are not holding the input.
        shown = MENU + "  " + "status text " * 14 + "\n"
        (self.dir / "other").write_text(shown)
        (self.dir / "swap").touch()
        self.wait(lambda: "status text" in pam.capture(self.sock, "w", subprocess.run))
        self.assertEqual(pam.stopped_at_limit(pam.capture(self.sock, "w", subprocess.run)), "menu")
        self.assertEqual(pam.send_menu_escape(self.sock, "w")[0], "not-sent")
        self.assertEqual((self.dir / "bytes").read_bytes(), b"")

    def test_a_screen_redrawn_in_place_with_the_same_metadata_gets_no_key(self):
        self.redrawn_before_the_send("ask again")

    def test_a_heading_redrawn_over_the_same_choices_gets_no_key(self):
        (self.dir / "other").write_text(MENU.replace("What do you want to do?", "Allow this command to run?"))
        self.redrawn_before_the_send("Allow this command")

    def test_a_turn_in_flight_drawn_beside_the_same_choices_gets_no_key(self):
        (self.dir / "other").write_text(MENU + "\n(2s · Esc to interrupt)\n")
        self.redrawn_before_the_send("to interrupt")

    def redrawn_before_the_send(self, shows):
        seen = []

        def runner(argv, **kw):
            if argv[:1] == ["bash"]:  # the fenced sender: the screen changes just before it runs
                seen.append(pam._screen(self.sock, "w", subprocess.run))
                (self.dir / "swap").touch()
                self.wait((self.dir / "swapped").exists)
                self.wait(lambda: shows in pam.capture(self.sock, "w", subprocess.run))
                seen.append(pam._screen(self.sock, "w", subprocess.run))
            return subprocess.run(argv, **kw)
        self.assertEqual(pam.send_menu_escape(self.sock, "w", runner), ("not-sent", "the key sender withheld it (exit 1)"))
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1], "process, cursor and history size did not change with the screen")
        self.assertTrue(seen[0])
        self.assertEqual(self.got(), b"", "no key reached the screen drawn over the menu")


class CardWording(unittest.TestCase):
    def rows(self, mode, status, **w):
        state = {"mode": mode, "core": None,
                 "workers": {W1: {"label": "Mars", "status": status, "why": "", "detail": "", **w}}}
        return pam.render(state)[0].splitlines()[-1]

    def test_each_state(self):
        A = pam.ADOPT
        self.assertEqual(self.rows(A, pam.ADOPTING), "Mars: will use the new account from its next request")
        self.assertEqual(self.rows(A, pam.CONTINUED),
                         "Mars: sent continue, and not seen to go on yet (was stopped at its limit)")
        self.assertEqual(self.rows(A, pam.WENT_ON), "Mars: was stopped at its limit and has gone on")
        self.assertEqual(self.rows(A, pam.STOPPED, detail="pending"),
                         "Mars: stopped at its limit; continue not sent yet (pending)")
        self.assertEqual(self.rows(A, pam.ON_NEW), "Mars: on the new account ✓")
        self.assertIn("from its next request", self.rows(A, pam.UNKNOWN))
        R = pam.RESTART
        self.assertIn("restarting into the same conversation", self.rows(R, pam.MOVING))
        self.assertIn("until it restarts", self.rows(R, pam.OLD))
        self.assertIn(pam.FALLBACK_WHY, pam.render({"mode": R, "core": None, "workers": {}})[0])
        self.assertNotIn("restart", pam.render({"mode": A, "core": pam.OLD, "workers": {}})[0].replace(
            "nothing restarted", ""))

    def test_the_card_names_the_account_it_moves_to(self):
        for mode in (pam.ADOPT, pam.RESTART):
            head = pam.render({"mode": mode, "core": None, "workers": {}, "to_label": "a@x.ai · X"})[0]
            self.assertIn("is now on a@x.ai · X.", head)
            self.assertIn("now on another account", pam.render({"mode": mode, "core": None, "workers": {}})[0])

    def test_the_label_never_carries_an_organisation_id(self):
        acct = {"accountUuid": "u-1", "emailAddress": "a@x.ai", "organizationUuid": "0f1e2d3c-4b5a-6978"}
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
            import claude_account
            key = claude_account.account_digest(acct)
            with patch("core_limit_hold.launch_config_dir", return_value=td):
                self.assertEqual(pam._label(key), "a@x.ai")
                acct["organizationName"] = "X"
                (Path(td) / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
                self.assertEqual(pam._label(key), "a@x.ai \u00b7 X")


class StoredSigninCheck(unittest.TestCase):
    def test_the_check_reads_existence_and_never_opens_the_file(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            self.assertTrue(pam.adopts(folder))
            f = folder / ".credentials.json"
            f.write_text("{}")
            f.chmod(0)
            real_open, real_os_open = open, os.open

            def refuse(path, *a, **k):
                if str(path).endswith(".credentials.json"):
                    raise AssertionError("the stored sign-in file was opened")
                return real_open(path, *a, **k)

            def refuse_os(path, *a, **k):
                if str(path).endswith(".credentials.json"):
                    raise AssertionError("the stored sign-in file was opened")
                return real_os_open(path, *a, **k)
            with patch("builtins.open", refuse), patch("io.open", refuse), patch("os.open", refuse_os):
                self.assertTrue(pam.stored_signin(folder))
                self.assertFalse(pam.adopts(folder))
            f.chmod(0o600)
            f.unlink()
            f.symlink_to(folder / "elsewhere")  # a link to nothing still counts
            self.assertFalse(pam.adopts(folder))
        self.assertFalse(pam.adopts(None), "an unknown folder is not assumed to adopt")


class Launch(unittest.TestCase):
    def test_a_core_with_no_launch_record_or_folder_is_never_changed(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(clh.launch_account_change(Path(td)))
            clh.record_launch_account(Path(td), "abc")
            with patch.object(clh, "_launch_config_dir", return_value=None):
                self.assertIsNone(clh.launch_account_change(Path(td)))


if __name__ == "__main__":
    unittest.main()
