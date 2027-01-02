#!/usr/bin/env python3
"""On Windows the Claude notifier asks again before every key and presses Enter at most once."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from _helpers.windows_delivery import Delivery, DeliverySuite, REPO, SEAT, TASK, TMUX, core_limit_hold as hold, task_dispatch


class LaunchAccount(unittest.TestCase):
    def test_custom_core_and_worker_have_separate_records(self):
        with tempfile.TemporaryDirectory() as top, mock.patch.dict(os.environ, {"SUTANDO_TMUX_SESSION": "cclive-123"}, clear=True), \
                mock.patch.object(hold, "_launch_config_dir", return_value=top):
            ws = Path(top, "ws")
            (ws / "state").mkdir(parents=True)
            Path(top, ".claude.json").write_text('{"oauthAccount":{"accountUuid":"one","emailAddress":"one@example.com"}}')
            account = hold.account_fingerprint(top)
            with mock.patch.object(hold, "resolve_workspace", return_value=ws), \
                    mock.patch.object(hold, "handle_owner_actions"), mock.patch.object(hold, "_projects_dir"), \
                    mock.patch.object(hold, "launch_identity", return_value=(None, account)), \
                    mock.patch.object(hold, "decide", return_value=mock.Mock(launch=True)):
                self.assertEqual(hold.main(["gate"]), 0)

            def check(session):
                return hold.main(["on-launch-account", "--workspace", str(ws), "--session", session])

            self.assertEqual(check("cclive-123"), 0)
            for unknown in ("sutando-core", "unrecorded", ""):
                self.assertEqual(check(unknown), 1)
            with mock.patch.dict(os.environ, {"SUTANDO_INSTANCE_ID": "w"}):
                self.assertEqual(check("cclive-123"), 1)
                hold.record_launch_account(ws, account, seat="sutando-core", config_dir=top)
                self.assertEqual(check("sutando-core"), 0)
                hold.record_launch_account(ws, None, seat="cclive-123", config_dir=top)
                self.assertEqual(check("cclive-123"), 1)


@unittest.skipUnless(TMUX, "tmux not installed")
class Claude(Delivery, unittest.TestCase):
    runtime = "claude"

    def test_another_account(self):
        self.start()
        self.sign_in("two")
        self.deliver()
        self.assertEqual(self.got(), b"", self.said)
        self.assertIn("account", self.said)

    def test_account_changes_between_chunks(self):
        self.start("switch")
        self.deliver()
        self.assertIn("account", self.said)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.got(), self.calls()[0][-1].encode())
        partial = self.ws / "state/task-notifier-partial-paste" / TASK
        self.assertTrue(partial.exists())
        self.assertFalse(self.marker.exists())

    def test_answered_task_drops_partial_record(self):
        self.start()
        partial = self.ws / "state/task-notifier-partial-paste" / TASK
        task_dispatch.mark_partial_paste(partial.parent, TASK, "prior")
        (self.ws / "results" / TASK).write_text("done")
        self.deliver()
        self.assertFalse(partial.exists())

    def test_wrapped_leftover_erases_only_verified_characters(self):
        self.start("drop")
        self.deliver()
        erases = [c for c in self.calls() if c[-1] == "BSpace"]
        self.assertEqual(len(erases), 1, self.said)
        held = self.calls()[0][-1][28:]
        self.assertEqual(int(erases[0][-2]), len(held))
        self.assertIn("--look-again", erases[0])
        self.assertEqual(self.got().count(b"\x7f"), len(held))

    def test_refused_nudge_chunk_is_cleaned_up(self):
        self.start()
        (self.top / "stop-chunk").touch()
        self.assertEqual(self.deliver("--nudge"), 1)
        prefix = self.calls()[0][-1].encode()
        self.assertEqual(self.got(), prefix + b"\x7f" * len(prefix), self.said)
        self.assertIn("--look-again", self.calls()[-1])
        self.assertFalse((self.ws / "state/task-notifier-partial-paste" / f"nudge-{SEAT}").exists())

    def test_nudge_hung_box(self):
        self.start("hang")
        self.assertEqual(self.deliver("--nudge"), 1)
        self.assertIn("not known whether it arrived", self.said)
        self.assert_guarded()
        marker = self.marker.parent / f"nudge-{SEAT}"
        self.assertTrue(marker.exists())
        supervisor = REPO / "src/agent/codex/cli/task-notifier-supervisor.sh"
        watcher = self.top / "watcher.py"
        watcher.write_text('print("yes")')
        command = 'source "$1"; sutando_host_windows() { return 0; }; WATCHER_IDENTITY="$2"; session_role_verdict'
        ready = subprocess.run(["bash", "-c", command, "_", str(supervisor), str(watcher)], text=True,
                               env=dict(self.env, SUTANDO_SUPERVISOR_SOURCE_ONLY="1"), capture_output=True, timeout=10)
        self.assertEqual(ready.stdout.strip(), "yes", ready.stderr)
        self.assertFalse(marker.exists())


class Supervisor(unittest.TestCase):
    def erase(self, text, takes_two=""):
        """A box that, like the real reader, shows no spaces at its end; one Backspace takes all of `takes_two`."""
        script = """REPO="$1"; source "$1/src/composer-keys.sh"; DRAW_S=0 STEP=0; BOX="$2" TWO="$3"
look() {
  local box="${BOX%"${BOX##*[! ]}"}"; COUNT="${#box}"
  case "$box" in "$1") SEEN=may ;; '') SEEN=empty ;; *) SEEN=other; [[ "$1" != "$box"* ]] || SEEN=part ;; esac
  [ "$SEEN" = may ]
}
key_when() {
  local n="$5"; echo "$n"
  while [ "$n" -gt 0 ] && [ -n "$BOX" ]; do
    if [ -n "$TWO" ] && [[ "$BOX" = *"$TWO" ]]; then BOX="${BOX%"$TWO"}"; else BOX="${BOX%?}"; fi; n=$((n - 1))
  done
}
erase_text "$2"; echo "rc=$? box=$BOX" """
        done = subprocess.run(["bash", "-c", script, "_", str(REPO), text, takes_two], capture_output=True, text=True,
                              env=dict(os.environ, LC_ALL="en_US.UTF-8"), timeout=20)
        self.assertEqual(done.stderr, "")
        return done.stdout.splitlines()

    def test_erases_exactly_the_line_in_one_step(self):
        self.assertEqual(self.erase("plain"), ["5", "rc=0 box="])
        self.assertEqual(self.erase("Read C:/A 李雷/a b"), ["16", "rc=0 box="])
        self.assertEqual(self.erase("Read e\u0301\u0301/x", "e\u0301\u0301"), ["10", "rc=0 box="])

    def test_says_it_is_stopping_before_it_signals(self):
        with tempfile.TemporaryDirectory() as top:
            command = ('source "$1"; STOP_FILE="$2/stop"; '
                       """( trap '[ -f "$0/stop" ] && echo told; exit' TERM; touch "$0/up"; while :; do sleep 0.05; done ) & """
                       'child_pid=$!; until [ -f "$2/up" ]; do sleep 0.05; done; stop_child; [ -f "$2/stop" ] || echo gone')
            done = subprocess.run(["bash", "-c", command, top, str(REPO / "src/agent/codex/cli/task-notifier-supervisor.sh"), top],
                                  env=dict(os.environ, SUTANDO_SUPERVISOR_SOURCE_ONLY="1"), capture_output=True, text=True, timeout=20)
            self.assertEqual(done.stdout.split(), ["told", "gone"], done.stderr)

    def test_only_windows_signals_the_notifier_alone(self):
        script = ('source "$1"; stop_child_group() { echo "only=${STOP_LEADER_ONLY:-}"; }; STOP_FILE=""; '
                  'child_pid=1; stop_child; STOP_FILE="$2/stop"; child_pid=1; stop_child')
        with tempfile.TemporaryDirectory() as top:
            done = subprocess.run(["bash", "-c", script, "_", str(REPO / "src/agent/codex/cli/task-notifier-supervisor.sh"), top],
                                  env=dict(os.environ, SUTANDO_SUPERVISOR_SOURCE_ONLY="1"), capture_output=True, text=True, timeout=20)
        self.assertEqual(done.stdout.split(), ["only=", f"only={top}/stop"], done.stderr)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([loader.loadTestsFromTestCase(LaunchAccount), loader.loadTestsFromTestCase(Supervisor),
                               DeliverySuite(loader.loadTestsFromTestCase(Claude))])


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
