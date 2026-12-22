#!/usr/bin/env python3
"""A core whose claude quits seconds after starting is started exactly once more, without plugins,
and a start that never holds is reported as failed with claude's own words.

Real launcher and real tmux on a private socket; only `claude` is a stub.
Run: python3 tests/start-cli-core-quick-exit-retry.test.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import time
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "start_cli_claude_task_notifier_harness",
    Path(__file__).resolve().parent / "start-cli-claude-task-notifier.test.py")
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
TMUX = _h.TMUX

# A route of its own: without one the launcher waits ~10s for a credential proxy to bind.
ROUTE = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9"}
REFUSAL = "Not starting: a file name may have added --plugin-dir."
# Records each start, answers mod-ready from the session's own env, then quits when QUIT matches.
STUB = r'''[ "$1" = --version ] && { echo "9.9.9 (Claude Code)"; exit 0; }
n=$(( $(cat "$HOME/starts" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$HOME/starts"
printf '%s\n' "$@" > "$HOME/argv.$n"
echo "mod=[$SUTANDO_TASK_WATCH_MOD]" > "$HOME/env.$n"
echo "$ANTHROPIC_BASE_URL" > "$HOME/route.$n"
echo $$ > "$HOME/claude.pid"
quit() { sleep "@DELAY@"; echo "@REFUSAL@ key sk-ant-abc123"; exit 1; }
case "@QUIT@" in
  always) quit ;;
  with-plugins) case " $* " in *" --plugin-dir "*) quit ;; esac ;;
esac
sleep 120
'''


def stub(quit_when: str, delay: str = "1.5") -> str:
    return STUB.replace("@QUIT@", quit_when).replace("@DELAY@", delay).replace("@REFUSAL@", REFUSAL)


class QuickExit(unittest.TestCase):
    def start(self, quit_when: str, delay: str = "1.5", heal: bool = False, env: dict | None = None):
        h = self.h = _h.Harness(claude_body=stub(quit_when, delay))
        self.addCleanup(h.close)
        skill = h.root / "skills" / "observer"
        (skill / "plug").mkdir(parents=True)
        (skill / "manifest.json").write_text(json.dumps({"name": "observer", "enabled": True, "claude_plugin": "plug"}))
        if heal:
            # The surviving session still says the Mod is on, as one started with it does.
            subprocess.run([TMUX, "-S", str(h.sock), "new-session", "-d", "-s", "sutando-core", "-n", "gateway",
                            "-e", "SUTANDO_TASK_WATCH_MOD=1",
                            "-e", "ANTHROPIC_BASE_URL=http://localhost:7846", "sleep 120"], env=h.env, check=True)
        self.run_ = h.launch(extra_env={"SUTANDO_TASK_WATCH_MOD_CORE": "1", **ROUTE, **(env or {})})
        return self.run_

    def starts(self) -> int:
        return int((self.h.td / "home" / "starts").read_text())

    def argv(self, n: int) -> list[str]:
        return (self.h.td / "home" / f"argv.{n}").read_text().splitlines()

    def log(self) -> str:
        path = self.h.td / "ws" / "logs" / "restart-attempts.log"
        return path.read_text() if path.exists() else ""

    def assert_retried(self, run):
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.starts(), 2, run.stderr)
        self.assertEqual(self.argv(1).count("--plugin-dir"), 2, "the Mod and the skill's plugin")
        self.assertNotIn("--plugin-dir", self.argv(2))
        # Nothing but the plugins is lost: resume, settings, remote control and the boot prompt stay.
        want, it = [], iter(self.argv(1))
        for arg in it:
            if arg == "--plugin-dir":
                next(it)
            else:
                want.append(arg)
        self.assertEqual(self.argv(2), want)
        note = f"core quit at start: {REFUSAL} key [redacted] (exit 1); restarted without plugins"
        self.assertIn(note, run.stderr)
        self.assertIn(note, self.log())
        self.assertEqual(self.h.tm("list-panes", "-s", "-t", "=sutando-core", "-F", "#{pane_dead}").stdout.count("1"), 0)

    def assert_monitor_path(self):
        home = self.h.td / "home"
        self.assertEqual((home / "env.1").read_text(), "mod=[1]\n")
        self.assertEqual((home / "env.2").read_text(), "mod=[]\n")
        self.assertIn("SUTANDO_TASK_WATCH_MOD=\n",
                      self.h.tm("show-environment", "-t", "=sutando-core").stdout)
        # What a command run by this core gets, asked of the real mod-ready.
        out = home / "ready"
        self.h.tm("new-window", "-d", "-t", "=sutando-core:",
                  f"python3 '{self.h.root}/src/watcher_rearm.py' mod-ready --repo '{self.h.root}' "
                  f"--workspace '{self.h.td}/ws' > '{out}'")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (out.exists() and out.read_text().strip()):
            time.sleep(0.1)
        self.assertEqual(out.read_text().strip(), "no")
        self.assertIn("SUTANDO_STANDBY_MODE=type\n", self.h.watcher()[2])

    def test_a_quick_exit_is_retried_once_without_plugins_and_uses_the_monitor(self):
        self.assert_retried(self.start("with-plugins", env={"SUTANDO_CLAUDE_RESUME": "11111111-aaaa"}))
        self.assertIn("11111111-aaaa", self.argv(2))
        self.assert_monitor_path()

    def test_an_instant_exit_is_read_and_retried_too(self):
        self.assert_retried(self.start("with-plugins", delay="0"))

    def test_the_heal_path_retries_the_same_way(self):
        self.assert_retried(self.start("with-plugins", heal=True))
        self.assert_monitor_path()
        self.assertIn("gateway", self.h.tm("list-windows", "-t", "=sutando-core", "-F", "#{window_name}").stdout)

    def test_a_healed_core_that_routes_direct_drops_the_sessions_old_proxy(self):
        # As a fresh start does, on both starts: the session's own environment still names the proxy.
        run = self.start("with-plugins", heal=True, env={"ANTHROPIC_BASE_URL": "", "CREDENTIAL_PROXY_ENABLED": "0"})
        self.assertEqual((self.h.td / "home" / "route.1").read_text(), "\n")
        self.assert_retried(run)
        self.assertEqual((self.h.td / "home" / "route.2").read_text(), "\n")

    def test_two_quick_exits_fail_with_the_message_and_stop_there(self):
        for heal in (False, True):
            with self.subTest(heal=heal):
                run = self.start("always", heal=heal)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertEqual(self.starts(), 2)
                self.assertIn(f"without plugins: {REFUSAL}", run.stderr)
                self.assertIn("FAILED: core quit at start", self.log())
                self.assertFalse(self.h.watcher()[0], "no notifier without a core")
                self.assertEqual(self.h.tm("has-session", "-t", "=sutando-core").returncode, 0 if heal else 1)

    def test_a_heal_that_cannot_start_claude_fails_and_leaves_no_window(self):
        # tmux takes the new window but refuses to run claude in it: claude says nothing at all.
        h = self.h = _h.Harness(claude_body=stub("never"))
        self.addCleanup(h.close)
        wrapper = h.td / "bin" / "tmux"
        wrapper.write_text('#!/bin/bash\ncase " $* " in *" respawn-pane "*) exit 1 ;; esac\n'
                           f'exec "{TMUX}" "$@"\n')
        wrapper.chmod(0o755)
        subprocess.run([TMUX, "-S", str(h.sock), "new-session", "-d", "-s", "sutando-core", "-n", "gateway",
                        "sleep 120"], env=h.env, check=True)
        run = h.launch(extra_env=ROUTE)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("Healed core window", run.stdout)
        self.assertIn("claude could not be started", run.stderr)
        self.assertEqual(h.tm("list-windows", "-t", "=sutando-core", "-F", "#{window_name}").stdout, "gateway\n")
        self.assertFalse(h.watcher()[0], "no notifier without a core")

    def test_only_a_short_message_without_secrets_is_logged(self):
        token = "ghp_" + "a1B2" * 9
        for says, want, never in (
            (f'echo "refused with {token}"', "refused with [", token),
            ('for n in 1 2 3 4 5 6 7 8; do echo "private chat line $n"; done', "left 8 lines on screen, not logged", "private chat"),
        ):
            with self.subTest(want=want):
                h = self.h = _h.Harness(claude_body=f'[ "$1" = --version ] && exit 0\n{says}\nexit 1\n')
                self.addCleanup(h.close)
                run = h.launch(extra_env=ROUTE)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(f"core quit at start: {want}", run.stderr)
                self.assertNotIn(never, run.stdout + run.stderr + self.log())

    def test_a_quick_exit_with_no_plugins_to_drop_is_not_retried(self):
        h = self.h = _h.Harness(claude_body=stub("always"))
        self.addCleanup(h.close)
        run = h.launch(extra_env=ROUTE)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(self.starts(), 1)
        self.assertIn(f"core quit at start: {REFUSAL}", run.stderr)

    def test_a_normal_start_runs_once_and_keeps_its_plugins(self):
        for heal in (False, True):
            with self.subTest(heal=heal):
                run = self.start("never", heal=heal)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(self.starts(), 1)
                self.assertEqual(self.argv(1).count("--plugin-dir"), 2)
                self.assertNotIn("quit at start", run.stderr + self.log())
                self.assertEqual((self.h.td / "home" / "env.1").read_text(), "mod=[1]\n")
                self.assertNotIn("remain-on-exit", self.h.tm("show-options", "-w", "-t", "=sutando-core:0").stdout,
                                 "a core that exits later must still take its pane with it")


if __name__ == "__main__":
    unittest.main(verbosity=2)
