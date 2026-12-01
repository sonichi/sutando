#!/usr/bin/env python3
"""A host that runs the monitor beside its own launcher (a cloud pod) states its two
differences as flags, so it never wraps `escalate` or `send_keys` with a copied signature.

A pod wrapped `escalate` with the parameters it had when the wrapper was written; the
monitor later passed `runtime=`, the wrapper raised TypeError, and the monitor died. The
core then sat 7.5 hours on the --add-dir folder-trust dialog with nobody told.

Run: python3 tests/core-input-watch-host-seams.test.py
"""
import importlib.util as u
import inspect
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
spec = u.spec_from_file_location("ciw_host", SRC / "core-input-watch.py")
M = u.module_from_spec(spec)
spec.loader.exec_module(M)

# What the pod's core showed after its restart.
ADD_DIR_TRUST = (
    " Adding a new directory:\n"
    " /home/node\n"
    " This session hasn't worked here before. Is this a directory you created or one you trust?\n"
    "\n"
    " ❯ No, exit\n"
    "   Yes, add it\n"
    "\n"
    " Enter to confirm · Esc to cancel\n"
)


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle"}


class HostSeams(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "state", "core-supervisor.json")
        os.makedirs(os.path.dirname(self.out))
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, M, "_HOLD_FILE", None)

    def tick(self, *extra, escalate=None):
        calls = []

        def record(*args, **kwargs):
            calls.append((args, kwargs))
            return escalate(*args, **kwargs) if escalate else None
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", self.out, "--once",
                "--stable", "1", "--no-auto-answer", *extra]
        with patch.object(M, "capture_styled", lambda s, sess: ADD_DIR_TRUST), \
                patch.object(M, "_load_runtime_health", lambda: _RH()), \
                patch.object(M, "gateway_alive", lambda *a: True), \
                patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                patch.object(M, "session_runtime", lambda *a: "claude"), \
                patch.object(M, "escalate", record), \
                patch.object(sys, "argv", argv):
            M.main()
        with open(self.out) as f:
            return json.load(f), calls

    def test_the_add_dir_trust_dialog_reaches_the_owner_as_a_card(self):
        sig, calls = self.tick(escalate=M.escalate)
        self.assertEqual(sig["state"], "blocked-human", sig)
        self.assertEqual(len(calls), 1)
        [card] = M._hitl_manager(self.out).active()
        self.assertIn("/home/node", card.message)

    def test_the_monitor_calls_escalate_only_with_parameters_it_declares(self):
        """A wrapper must pass through what it does not name; this is every name it can meet."""
        _, [(args, kwargs)] = self.tick()
        inspect.signature(M.escalate).bind(*args, **kwargs)
        self.assertLessEqual({"runtime", "workspace", "queued", "seat"}, set(kwargs))

    def test_a_kind_the_host_reports_itself_raises_no_card(self):
        sig, _ = self.tick()
        _, calls = self.tick("--no-card-kind", "login", "--no-card-kind", sig["kind"])
        self.assertEqual(calls, [])

    def test_a_state_the_host_reports_itself_raises_no_card(self):
        _, calls = self.tick("--no-card-state", "logged-out", "--no-card-state", "blocked-human")
        self.assertEqual(calls, [])

    def test_other_blocks_still_raise_a_card_on_that_host(self):
        _, calls = self.tick("--no-card-state", "logged-out", "--no-card-kind", "login",
                             "--no-card-kind", "turn-rejected", "--no-card-kind", "session-limit")
        self.assertEqual(len(calls), 1)

    TWO_LINES = ("/model opus", "Enter", "continue", "Enter")

    def _send(self, key=TWO_LINES, on_probe=None, on_key=None, hold_file=True, pane="%12 4101"):
        """send_keys against a fake tmux. `on_probe(hold)` runs inside the pane lookup,
        `on_key(n, hold)` after the n-th key was accepted. Returns (ok, key argvs, probes)."""
        hold = os.path.join(self.tmp.name, "hold")
        if hold_file:
            self.tick("--hold-file", hold)
        sent, probes = [], []

        def run(argv, **kw):
            if "display-message" in argv:
                probes.append(argv)
                if on_probe:
                    on_probe(hold)
                return type("R", (), {"returncode": 0, "stdout": pane + "\n"})()
            sent.append(argv)
            if on_key:
                on_key(len(sent), hold)
            return type("R", (), {"returncode": 0})()
        with patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"), \
                patch.object(M.subprocess, "run", run), \
                patch.object(M.time, "sleep", lambda s: None):
            return M.send_keys("/tmp/x.sock", "sutando-core", key), sent, probes

    @staticmethod
    def _keys(argv):
        return argv[argv.index("--") + 1:]

    @staticmethod
    def _touch(path):
        open(path, "w").close()

    def test_no_key_is_sent_while_the_hold_file_exists(self):
        ok, sent, _ = self._send("Enter", on_probe=None, on_key=None)
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        self._touch(os.path.join(self.tmp.name, "hold"))
        ok, sent, _ = self._send("Enter")
        self.assertEqual((ok, sent), (False, []))

    def test_a_hold_set_during_the_pane_lookup_sends_nothing_and_fails(self):
        ok, sent, probes = self._send("Enter", on_probe=self._touch)
        self.assertEqual(len(probes), 1)
        self.assertEqual((ok, sent), (False, []))

    def test_a_hold_that_arrives_after_the_first_enter_stops_the_second_line(self):
        ok, sent, _ = self._send(on_key=lambda n, hold: n == 2 and self._touch(hold))
        self.assertFalse(ok)
        self.assertEqual([self._keys(a) for a in sent], [["-l", "/model opus"], ["Enter"]])

    def test_every_key_goes_to_the_pane_id_fenced_on_its_pid(self):
        """`respawn-pane` keeps the pane id and changes its pid: the id alone would still
        type into the re-launched core, so tmux compares the pid as it sends."""
        ok, sent, probes = self._send()
        self.assertTrue(ok)
        self.assertEqual(len(probes), 1, "the pane is read once, never re-resolved per key")
        self.assertEqual(len(sent), 4)
        for argv in sent:
            head = argv[:argv.index("--")]
            self.assertEqual(head[head.index("-t") + 1], "%12", argv)
            self.assertEqual(head[head.index("--expected-pid") + 1], "4101", argv)
            self.assertNotIn("=sutando-core:0", argv)

    def test_a_pane_tmux_refuses_ends_the_send(self):
        def run_refusing(n, hold):
            raise RuntimeError("stand-in for tmux withholding the keys (pid changed)")
        ok, sent, _ = self._send(on_key=run_refusing)
        self.assertFalse(ok)
        self.assertEqual(len(sent), 1)

    def test_a_pane_that_cannot_be_read_gets_no_key(self):
        ok, sent, _ = self._send("Enter", pane="")
        self.assertEqual((ok, sent), (False, []))
        ok, sent, _ = self._send("Enter", on_probe=lambda hold: 1 / 0)
        self.assertEqual((ok, sent), (False, []))

    @staticmethod
    def _launcher_lock(hold):
        """The lock as another process holds it: flock is per open file, so a second descriptor."""
        import fcntl
        fd = os.open(hold + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_a_lock_the_launcher_holds_blocks_the_send(self):
        hold = os.path.join(self.tmp.name, "hold")
        fd = self._launcher_lock(hold)
        try:
            ok, sent, _ = self._send("Enter")
        finally:
            os.close(fd)
        self.assertEqual((ok, sent), (False, []))
        ok, sent, _ = self._send("Enter")
        self.assertEqual((ok, len(sent)), (True, 1), "released: the next send goes through")

    def _continue(self):
        delivered = []

        def deliver(text, session, runtime, **kw):
            delivered.append(text)
            return type("Out", (), {"code": 0})()
        with patch.object(M, "_pg_deliver", deliver):
            return M.send_account_continue("/tmp/x.sock", "sutando-core"), delivered

    def test_the_account_continue_is_not_typed_under_a_hold(self):
        hold = os.path.join(self.tmp.name, "hold")
        self.tick("--hold-file", hold)
        self.assertEqual(self._continue(), ("sent", ["continue"]))
        self._touch(hold)
        self.assertEqual(self._continue(), ("refused", []), "refused gives the claim back for a later pass")
        os.remove(hold)
        fd = self._launcher_lock(hold)
        try:
            self.assertEqual(self._continue(), ("refused", []))
        finally:
            os.close(fd)

    def _taps(self, handler, has_pending=None):
        """recovery_step over the real run_pending, with one tap on disk and `handler` as the
        action it runs. Returns (step, tap path, handler calls)."""
        import recovery_actions
        from hitl import recovery
        ws = pathlib.Path(self.tmp.name)
        d = recovery.actions_dir(ws)
        d.mkdir(parents=True, exist_ok=True)
        tap = d / "tap-1.json"
        tap.write_text(json.dumps({"action_id": "retry_now", "hitl_id": "h1"}))
        ran = []

        def execute(*a, **k):
            ran.append(handler())
            return "done", None, "ok", {}
        admitted = type("Admitted", (), {"ok": True, "why": None})()
        patches = [patch.object(recovery_actions, n, v) for n, v in (
            ("_mine", lambda *a: True), ("_answered", lambda *a: False),
            ("_check", lambda *a: (None, None)), ("_gate_key", lambda data: "k"),
            ("issued_at", lambda data: 0.0), ("_execute", execute),
            ("_settle", lambda *a, **k: {}), ("hold_card_step", lambda *a, **k: None),
            ("_orphans", lambda *a: []))]
        patches += [patch.object(recovery_actions.recovery_gate, "admit", lambda *a: admitted),
                    patch.object(recovery_actions.recovery_gate, "finish", lambda *a: None)]
        if has_pending is not None:
            patches.append(patch.object(recovery_actions, "has_pending", has_pending))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return (lambda: M.recovery_step(object(), ws, "/tmp/x.sock", "sutando-core", "claude", "")), tap, ran

    def test_a_tap_is_not_claimed_under_a_hold(self):
        hold = os.path.join(self.tmp.name, "hold")
        self.tick("--hold-file", hold)
        step, tap, ran = self._taps(lambda: 1)
        self._touch(hold)
        step()
        self.assertEqual((ran, tap.exists()), ([], True), "the tap stays pending, unclaimed")
        os.remove(hold)
        step()
        self.assertEqual((ran, tap.exists()), ([1], False))

    def test_a_tap_that_lands_after_the_pending_read_is_still_held(self):
        """has_pending said no; the tap is on disk by the time run_pending lists it."""
        hold = os.path.join(self.tmp.name, "hold")
        self.tick("--hold-file", hold)
        step, tap, ran = self._taps(lambda: 1, has_pending=lambda ws: False)
        self._touch(hold)
        sent = []
        with patch.object(M, "send_keys", lambda *a: sent.append(a) or True):
            step()
        self.assertEqual((ran, sent, tap.exists()), ([], [], True))

    def test_a_handler_whose_child_sets_the_hold_does_not_deadlock(self):
        """A model switch can re-launch the core, and the launcher then calls `set`: the
        monitor must not be holding the lock while it waits on that child."""
        import subprocess
        import core_input_hold
        hold = os.path.join(self.tmp.name, "hold")
        self.tick("--hold-file", hold)

        def handler():
            return subprocess.run([sys.executable, core_input_hold.__file__, "set", hold],
                                  timeout=10).returncode
        step, tap, ran = self._taps(handler)
        step()
        self.assertEqual(ran, [0], "the child's set returned while the handler waited on it")
        self.assertTrue(os.path.exists(hold))

    def test_a_missing_lock_folder_is_created(self):
        hold = os.path.join(self.tmp.name, "not", "yet", "hold")
        M._HOLD_FILE = hold
        ok, sent, _ = self._send("Enter", hold_file=False)
        self.assertEqual((ok, len(sent)), (True, 1))
        self.assertTrue(os.path.exists(hold + ".lock"))

    def _unlockable(self):
        """A hold path whose folder can never exist: its parent is a regular file."""
        blocker = os.path.join(self.tmp.name, "a-file")
        self._touch(blocker)
        return os.path.join(blocker, "hold")

    def test_a_lock_that_cannot_be_opened_fails_the_send_without_raising(self):
        M._HOLD_FILE = self._unlockable()
        ok, sent, _ = self._send("Enter", hold_file=False)
        self.assertEqual((ok, sent), (False, []))
        self.assertEqual(self._continue(), ("refused", []))

    def test_a_monitor_tick_survives_a_lock_that_cannot_be_opened(self):
        sends = []
        real = M.send_keys

        def spy(*a):
            sends.append(real(*a))
            return sends[-1]

        def run(argv, **kw):
            if "display-message" in argv:
                return type("R", (), {"returncode": 0, "stdout": "%12 4101\n"})()
            self.assertNotIn("send-keys", " ".join(map(str, argv)))
            self.assertFalse(any("tmux-pane-keys" in str(x) for x in argv), "a key was sent")
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        with patch.object(M, "resume_step", lambda *a, **k: "Enter"), \
                patch.object(M, "send_keys", spy), \
                patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"), \
                patch.object(M.subprocess, "run", run):
            sig, _ = self.tick("--hold-file", self._unlockable())
        self.assertEqual(sends, [False], "the tick reached the sender, which failed closed")
        self.assertEqual(sig["state"], "blocked-human", "and the tick still wrote its state")

    def test_set_says_when_the_hold_is_not_exact(self):
        import core_input_hold
        self.assertEqual(core_input_hold.main(["x", "set", self._unlockable()]), 1)
        hold = os.path.join(self.tmp.name, "fresh", "hold")
        self.assertEqual(core_input_hold.main(["x", "set", hold]), 0)
        self.assertTrue(os.path.exists(hold))

    def test_the_launchers_set_waits_out_a_key_being_sent(self):
        """`core_input_hold.py set` cannot return, nor the hold exist, while a key is inside
        the lock. Which key it lands after is the scheduler's; that it lands between keys is not."""
        import subprocess
        import core_input_hold
        hold = os.path.join(self.tmp.name, "hold")
        seen = {"inside_a_key": []}

        def in_key(n, hold):
            if n == 1:
                seen["proc"] = subprocess.Popen([sys.executable, core_input_hold.__file__, "set", hold])
                with self.assertRaises(subprocess.TimeoutExpired):
                    seen["proc"].wait(timeout=1.0)
            seen["inside_a_key"].append((seen["proc"].poll(), os.path.exists(hold)))
        self._send(on_key=in_key)
        self.assertEqual(seen["proc"].wait(timeout=10), 0)
        self.assertEqual(set(seen["inside_a_key"]), {(None, False)})
        self.assertTrue(os.path.exists(hold))
        ok, sent, _ = self._send("Enter")
        self.assertEqual((ok, sent), (False, []))

    def test_clear_releases_the_hold(self):
        import core_input_hold
        hold = os.path.join(self.tmp.name, "hold")
        self.assertEqual(core_input_hold.main(["x", "set", hold]), 0)
        self.assertTrue(core_input_hold.held(hold))
        self.assertEqual(core_input_hold.main(["x", "clear", hold]), 0)
        self.assertEqual(core_input_hold.main(["x", "clear", hold]), 0)
        self.assertFalse(core_input_hold.held(hold))
        self.assertEqual(core_input_hold.main(["x", "toggle", hold]), 2)

    def test_without_a_hold_file_the_send_is_as_before(self):
        ok, sent, probes = self._send(hold_file=False)
        self.assertTrue(ok)
        self.assertEqual(probes, [], "no pane lookup on a host with no hold file")
        for argv in sent:
            self.assertIn("=sutando-core:0", argv)
            self.assertNotIn("--expected-pid", argv)


if __name__ == "__main__":
    unittest.main()
