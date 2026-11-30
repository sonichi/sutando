#!/usr/bin/env python3
"""One account switch moves every Claude session on the core's sign-in folder, each at a safe moment.

A running Claude Code session keeps the sign-in it started with, so a new sign-in in the shared
folder reaches a worker only when the pool restarts it. Driven through the production pieces with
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

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util as u
import io
import json
import os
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
pam = _load("pool_account_move", SCRIPTS / "pool_account_move.py")
rem = pm.rem
sup, wi, sw = rem.sup, rem.wi, rem.sw
import core_limit_hold as clh  # noqa: E402
import worker_claude_folder  # noqa: E402

from hitl.cards import manager_for  # noqa: E402
from hitl.projector import WIRE_FIELD, project_pass  # noqa: E402

from hitl.schema import ActionReply  # noqa: E402

RULE = "─" * 40 + "\n"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
DONE = "● Sent a cross-session message.\n✻ Worked for 27s · done 6:54 PM\n"
MENU = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
IDLE = f"{DONE}{RULE}❯ \n{RULE}{FOOTER}"
WORKING = f"● Reading the task.\n✳ Thinking… (12s · esc to interrupt)\n{RULE}❯ \n{RULE}{FOOTER}"
# Idle at the prompt, a turn done, but shells it started still run (Claude Code's footer count).
BACKGROUND = f"{DONE}{RULE}❯ \n{RULE}  ⏵⏵ bypass permissions on · 2 shells, 1 monitor · ← for agents\n"
ACCOUNTS = {"A": ("uuid-aaaa-1111", "first@example.test"), "B": ("uuid-bbbb-2222", "second@example.test")}
W1, W2, W3, W4 = "1" * 32, "2" * 32, "3" * 32, "4" * 32
LABELS = {W1: "Mars", W2: "Venus", W3: "Ceres", W4: "Pluto"}
DM = "!owner-dm:example.test"


class Pool(unittest.TestCase):
    """A core and Claude workers on one fake tmux server, the core's folder signed in to account A."""

    WORKERS = {W1: "claude"}

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.ws = Path(self.td.name) / "ws"
        for d in ("state", "results", "tasks", "logs"):
            (self.ws / d).mkdir(parents=True)
        self.cfg = Path(self.td.name) / "claude"
        self.cfg.mkdir()
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)
        core = patch.object(pam, "core_runs_claude", return_value=True)
        core.start()
        self.addCleanup(core.stop)
        self.sign_in("A")
        clh.record_launch_account(self.ws, self.digest())  # the core launched on A
        (self.ws / "state" / "roster.json").write_text(json.dumps({"workers": {
            w: {"state": "live", "runtime": rt, "label": LABELS[w]} for w, rt in self.WORKERS.items()}}))
        self.socket = str(self.ws / "tmux.sock")
        self.alive, self.panes, self.kills, self.spawned, self.dispatched = set(), {}, [], [], []
        self.sent, self.printed = [], ""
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
        name = argv[argv.index("-t") + 1].lstrip("=").split(":")[0] if "-t" in argv else ""
        if "capture-pane" in argv:
            return subprocess.CompletedProcess(argv, 0, self.panes.get(name, "") if name in self.alive else "", "")
        if "has-session" in argv:
            if name in self.alive:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", f"can't find session: {name}")
        if "kill-session" in argv:
            self.kills.append(argv[argv.index("-t") + 1])
            self.alive.discard(name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected process operation: {argv}")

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
        out = self.run_pass(advance)
        self.run_children(before)
        return out

    def project(self):
        def sender(payload):
            self.sent.append(payload)
            return {"ok": True, "event_id": f"$m{len(self.sent)}"}
        project_pass(self.manager, sender, DM)

    def card(self):
        cards = [r for r in self.manager.store.all() if (r.subject or {}).get("source") == pam.SOURCE]
        self.assertLessEqual(len(cards), 1, "one card for the switch")
        return cards[0] if cards else None

    def row(self, w):
        return next(ln for ln in self.card().message.splitlines() if ln.startswith(LABELS[w] + ":"))

    def on(self, w):
        return clh.running_account(self.ws, self.session(w))

    def press(self, action_id):
        req = self.card()
        self.manager.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision,
                                              action_id=action_id, guard=req.guard))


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

    def test_no_email_or_account_id_anywhere(self):
        self.panes[self.session(W2)] = BACKGROUND
        self.sign_in("B")
        self.cycle()
        self.cycle()
        files = "".join(p.read_text(errors="replace") for p in self.ws.rglob("*") if p.is_file())
        said = files + self.printed + json.dumps(self.sent)
        for uuid, email in ACCOUNTS.values():
            for secret in (uuid, email, "org-A", "org-B"):
                self.assertNotIn(secret, said)


if __name__ == "__main__":
    unittest.main()
