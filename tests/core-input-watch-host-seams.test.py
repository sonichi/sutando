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

    def test_no_key_is_sent_while_the_hold_file_exists(self):
        hold = os.path.join(self.tmp.name, "hold")
        self.tick("--hold-file", hold)
        sent = []

        def run(argv, **kw):
            sent.append(argv)
            return type("R", (), {"returncode": 0})()
        with patch.object(M.cli_wedge, "core_target", lambda s, sess: "%1"), \
                patch.object(M.cli_wedge, "pane_identity", lambda s, t: "41:1"), \
                patch.object(M.subprocess, "run", run):
            open(hold, "w").close()
            self.assertFalse(M.send_keys("/tmp/x.sock", "sutando-core", "Enter"))
            self.assertEqual(sent, [])
            os.remove(hold)
            self.assertTrue(M.send_keys("/tmp/x.sock", "sutando-core", "Enter"))
            self.assertEqual(len(sent), 1)

    TWO_LINES = ("/model opus", "Enter", "continue", "Enter")

    def _send(self, on_step, hold_file=True, identity=None):
        """Send TWO_LINES; `on_step(n, hold)` runs after tmux accepted the n-th step."""
        hold = os.path.join(self.tmp.name, "hold")
        if hold_file:
            self.tick("--hold-file", hold)
        sent, pane = [], ["41:1"]

        def run(argv, **kw):
            sent.append(argv[argv.index("--") + 1:])
            on_step(len(sent), hold, pane)
            return type("R", (), {"returncode": 0})()
        with patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"), \
                patch.object(M.cli_wedge, "pane_identity", identity or (lambda s, t: pane[0])), \
                patch.object(M.subprocess, "run", run), \
                patch.object(M.time, "sleep", lambda s: None):
            return M.send_keys("/tmp/x.sock", "sutando-core", self.TWO_LINES), sent

    def test_a_hold_that_arrives_after_the_first_enter_stops_the_second_line(self):
        ok, sent = self._send(lambda n, hold, pane: n == 2 and open(hold, "w").close())
        self.assertFalse(ok)
        self.assertEqual(sent, [["-l", "/model opus"], ["Enter"]])

    def test_a_pane_replaced_mid_send_stops_the_second_line(self):
        ok, sent = self._send(lambda n, hold, pane: n == 2 and pane.__setitem__(0, "97:1"))
        self.assertFalse(ok)
        self.assertEqual(sent, [["-l", "/model opus"], ["Enter"]])

    def test_a_pane_that_cannot_be_read_gets_no_key_on_a_hold_host(self):
        ok, sent = self._send(lambda n, hold, pane: None)
        self.assertTrue(ok)
        self.assertEqual(len(sent), 4)
        with patch.object(M.cli_wedge, "core_target", lambda s, sess: "=sutando-core:0"), \
                patch.object(M.cli_wedge, "pane_identity", lambda s, t: None), \
                patch.object(M.subprocess, "run", lambda *a, **k: sent.append("unread pane")):
            self.assertFalse(M.send_keys("/tmp/x.sock", "sutando-core", "Enter"))
        self.assertEqual(len(sent), 4)

    def test_without_a_hold_file_the_send_asks_tmux_nothing_extra(self):
        def boom(s, t):
            raise AssertionError("pane identity read on a host with no hold file")
        ok, sent = self._send(lambda n, hold, pane: None, hold_file=False, identity=boom)
        self.assertTrue(ok)
        self.assertEqual(len(sent), 4)


if __name__ == "__main__":
    unittest.main()
