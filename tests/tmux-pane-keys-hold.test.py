#!/usr/bin/env python3
"""The one key sender (src/tmux_pane_keys.py behind tmux-pane-keys.sh) honours a host's hold.

With SUTANDO_CORE_INPUT_HOLD naming a hold file, every send takes the lock on `<hold>.lock`
and reads the hold inside it. That is the gate for every script that types into the core pane,
not only the monitor: a model switch a recovery tap started sends `/model` and its Enter through
this sender, in its own process, after the tap was claimed.

tmux is a PATH-free fake that records the keys it was asked to send.
Run: python3 tests/tmux-pane-keys-hold.test.py
"""
import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import core_input_hold  # noqa: E402
import tmux_pane_keys  # noqa: E402

FAKE_TMUX = """#!/usr/bin/env bash
. "$TMUX_FAKE_UNWRAP"
case " $* " in *" send-keys "*) printf '%s\\n' "$*" >> "$TMUX_LOG"; [ -z "${TMUX_ON_SEND:-}" ] || eval "$TMUX_ON_SEND";; esac
exit 0
"""


class SenderHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.tmux = root / "tmux"
        self.tmux.write_text(FAKE_TMUX)
        self.tmux.chmod(0o755)
        self.log, self.sock, self.hold = root / "keys.log", str(root / "t.sock"), str(root / "state" / "hold")
        self.env = {**os.environ, "TMUX_LOG": str(self.log),
                    "TMUX_FAKE_UNWRAP": str(REPO / "tests" / "lib" / "tmux-fake-unwrap.sh")}
        self.env.pop(tmux_pane_keys.HOLD_ENV, None)

    def send(self, *keys, hold=True, head=(), **env):
        e = {**self.env, **env}
        if hold:
            e[tmux_pane_keys.HOLD_ENV] = self.hold
        argv = tmux_pane_keys.argv(self.sock, "sutando-core", *keys, tmux=str(self.tmux))
        argv[argv.index("--"):argv.index("--")] = head
        return subprocess.run(argv, env=e, capture_output=True, text=True, timeout=60)

    def sent(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_a_send_goes_through_when_nothing_is_held(self):
        r = self.send("-l", "/model opus")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(os.path.exists(self.hold + ".lock"), "the lock's folder was created")

    def test_a_hold_withholds_the_key_and_fails(self):
        core_input_hold.set_hold(self.hold)
        for keys in (("-l", "/model opus"), ("Enter",)):
            r = self.send(*keys)
            self.assertEqual(r.returncode, tmux_pane_keys.WITHHELD, r.stderr)
            self.assertIn("input held", r.stderr)
        self.assertEqual(self.sent(), [])
        self.assertEqual(tmux_pane_keys.fence_status(self.sock), "clear", "a withheld send leaves no fence")
        core_input_hold.clear_hold(self.hold)
        self.assertEqual(self.send("Enter").returncode, 0)

    def test_a_lock_the_launcher_holds_withholds_the_key(self):
        os.makedirs(os.path.dirname(self.hold))
        fd = os.open(self.hold + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            r = self.send("Enter")
        finally:
            os.close(fd)
        self.assertEqual((r.returncode, self.sent()), (tmux_pane_keys.WITHHELD, []))

    def test_a_lock_that_cannot_be_opened_withholds_the_key_without_a_traceback(self):
        blocker = Path(self.tmp.name) / "a-file"
        blocker.write_text("")
        self.hold = str(blocker / "hold")
        r = self.send("Enter")
        self.assertEqual((r.returncode, self.sent()), (tmux_pane_keys.WITHHELD, []))
        self.assertNotIn("Traceback", r.stderr)

    def test_set_cannot_land_while_a_key_is_being_sent(self):
        """The fake tmux, mid-send, starts `set` and gives it a second: it must still be waiting."""
        probe = Path(self.tmp.name) / "probe"
        on_send = (f"'{sys.executable}' '{core_input_hold.__file__}' set '{self.hold}' & "
                   f"sleep 1; [ -e '{self.hold}' ] && echo early > '{probe}' || echo waited > '{probe}'")
        r = self.send("Enter", TMUX_ON_SEND=on_send)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(probe.read_text().strip(), "waited")
        for _ in range(100):
            if os.path.exists(self.hold):
                break
            subprocess.run(["sleep", "0.1"])
        self.assertTrue(os.path.exists(self.hold), "set landed once the send was over")
        self.assertEqual(self.send("Enter").returncode, tmux_pane_keys.WITHHELD)

    def test_the_gate_in_process(self):
        """The same three refusals without a child process, and the open case."""
        from unittest import mock
        with tmux_pane_keys.hold_gate("") as may:
            self.assertTrue(may, "no hold named: open, no lock")
        with tmux_pane_keys.hold_gate(self.hold) as may:
            self.assertTrue(may)
            with tmux_pane_keys.hold_gate(self.hold) as second:
                self.assertFalse(second, "the lock is another descriptor's")
        blocker = Path(self.tmp.name) / "a-file"
        blocker.write_text("")
        with tmux_pane_keys.hold_gate(str(blocker / "hold")) as may:
            self.assertFalse(may)
        core_input_hold.set_hold(self.hold)
        with mock.patch.dict(os.environ, {tmux_pane_keys.HOLD_ENV: self.hold}), \
                mock.patch.object(tmux_pane_keys, "_run_guarded", side_effect=AssertionError("sent")):
            self.assertEqual(tmux_pane_keys.run_guarded(self.sock, ["-t", "x", "--", "Enter"]),
                             tmux_pane_keys.WITHHELD)

    def test_both_copies_load_and_send_where_fcntl_does_not_exist(self):
        """health-check.py imports the sender at load on every platform; the lock comes from
        file_lock, which has its own Windows path. `fcntl = None` makes the import raise."""
        code = (
            "import sys, importlib\n"
            "sys.modules['fcntl'] = None\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "mod = importlib.import_module(sys.argv[2])\n"
            "assert 'fcntl' not in vars(mod), 'the sender names fcntl itself'\n"
            "with mod.hold_gate() as may:\n"
            "    assert may is True\n"
            "print(mod.SCRIPT)\n")
        for path, name in ((REPO / "src", "tmux_pane_keys"),
                           (REPO / "packages" / "ag2-sparrow", "ag2_sparrow.tmux_pane_keys")):
            with self.subTest(copy=name):
                r = subprocess.run([sys.executable, "-c", code, str(path), name], env=self.env,
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(r.stdout.strip().endswith("tmux-pane-keys.sh"))
        self.assertNotIn("import fcntl", (REPO / "src" / "tmux_pane_keys.py").read_text())
        r = self.send("-l", "hello", hold=False)
        self.assertEqual((r.returncode, len(self.sent())), (0, 1), r.stderr)

    def test_a_sender_with_no_hold_named_is_unchanged(self):
        core_input_hold.set_hold(self.hold)
        r = self.send("Enter", hold=False)
        self.assertEqual((r.returncode, len(self.sent())), (0, 1))

    def test_a_fenced_action_is_not_a_key_and_is_not_held(self):
        self.assertTrue(tmux_pane_keys._sends_keys(["-t", "x", "--fence-keys", "p", "--", "Enter"]))
        self.assertTrue(tmux_pane_keys._sends_keys(["-t", "x", "--", "--fence"]))
        self.assertFalse(tmux_pane_keys._sends_keys(["-t", "x", "--fence", "p", "respawn-pane"]))

    def test_the_line_sender_scripts_use_reaches_the_same_gate(self):
        """scripts/tmux-send-line.sh is what switch-model.sh and the notifiers type with."""
        core_input_hold.set_hold(self.hold)
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "tmux").write_text(FAKE_TMUX.replace('exit 0\n', 'case " $* " in *" list-windows "*) echo 0;; '
                                                                   '*" capture-pane "*) printf "────\\n❯ \\n────\\n";; esac\nexit 0\n'))
        (bindir / "tmux").chmod(0o755)
        env = {**self.env, "PATH": f"{bindir}:{os.environ['PATH']}", tmux_pane_keys.HOLD_ENV: self.hold}
        r = subprocess.run(["bash", str(REPO / "scripts" / "tmux-send-line.sh"), "sutando-core", "/model opus",
                            "--socket", self.sock], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    unittest.main()
