#!/usr/bin/env python3
"""A core whose claude quits seconds after starting is started exactly once more, without plugins,
and a start that never holds is reported as failed, with a fixed reason and nothing from claude's screen.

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
LOGGED = "plugin_dir_refused: Claude Code refused a plugin folder (exit 1)"
NO_WORDS = "quit_at_start: Claude Code quit without a known reason (exit 1)"
# tmux closes a pane when its program ends, unread output and all, so words it must read get this long.
LINGER = "0.5"
# Records each start, answers mod-ready from the session's own env, then quits when QUIT matches.
STUB = r'''[ "$1" = --version ] && { echo "9.9.9 (Claude Code)"; exit 0; }
n=$(( $(cat "$HOME/starts" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$HOME/starts"
printf '%s\n' "$@" > "$HOME/argv.$n"
echo "mod=[$SUTANDO_TASK_WATCH_MOD]" > "$HOME/env.$n"
echo "$ANTHROPIC_BASE_URL" > "$HOME/route.$n"
echo $$ > "$HOME/claude.pid"
quit() { sleep "@DELAY@"; echo "@REFUSAL@ key sk-ant-abc123"; sleep "@LINGER@"; exit 1; }
case "@QUIT@" in
  always) quit ;;
  with-plugins) case " $* " in *" --plugin-dir "*) quit ;; esac ;;
esac
sleep 120
'''


def stub(quit_when: str, delay: str = "1.5") -> str:
    linger = "0" if delay == "0" else LINGER
    return (STUB.replace("@QUIT@", quit_when).replace("@DELAY@", delay).replace("@REFUSAL@", REFUSAL)
            .replace("@LINGER@", linger))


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

    def assert_retried(self, run, reasons=(LOGGED,)):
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
        notes = [f"core quit at start: {reason}; restarted without plugins" for reason in reasons]
        for place in (run.stderr, self.log()):
            self.assertTrue(any(note in place for note in notes), place)
        self.assertEqual(self.h.tm("list-panes", "-s", "-t", "=sutando-core", "-F", "#{pane_dead}").stdout.count("1"), 0)

    def assert_refused(self, run, why):
        """Exit 11 and exactly one refusal line: what the desktop shows as the reason the core did not start."""
        self.assertEqual(run.returncode, 11, run.stdout + run.stderr)
        lines = [line for line in run.stderr.splitlines() if line.startswith("start-cli: refusing to launch:")]
        self.assertEqual(lines, [f"start-cli: refusing to launch: {why}"])
        self.assertNotIn("start FAILED", run.stderr)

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
        # Words printed in the last instant can be lost; the retry and the exit status cannot.
        self.assert_retried(self.start("with-plugins", delay="0"), (LOGGED, NO_WORDS))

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
                self.assertEqual(self.starts(), 2)
                self.assert_refused(run, f"core quit at start: {LOGGED}; without plugins: {LOGGED}")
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

    def test_nothing_from_claudes_screen_reaches_stderr_or_the_log(self):
        for says, want in (
            ('echo "PRIVATE chat line"', "quit_at_start: "),
            ("true", "quit_at_start: "),
            ('echo "PRIVATE chat"; echo "Not starting: PRIVATE text in $HOME/x"', "start_refused: "),
            ('echo "Not starting: PRIVATE --plugin-dir $HOME/x"', "plugin_dir_refused: "),
        ):
            with self.subTest(says=says):
                h = self.h = _h.Harness(claude_body=f'[ "$1" = --version ] && exit 0\n{says}\nsleep {LINGER}\nexit 1\n')
                self.addCleanup(h.close)
                run = h.launch(extra_env=ROUTE)
                self.assertEqual(run.returncode, 11, run.stdout + run.stderr)
                self.assertIn(f"start-cli: refusing to launch: core quit at start: {want}", run.stderr)
                self.assertIn("(exit 1)", run.stderr)
                for text in ("PRIVATE", "Not starting"):
                    self.assertNotIn(text, run.stdout + run.stderr + self.log())

    def test_an_exit_status_tmux_missed_is_asked_for_again(self):
        """This tmux learns the status only once NEEDS children of its own have ended."""
        source = Path(__file__).resolve().parent.parent / "src/agent/claude/cli/session-launch.sh"
        script = r"""
eval "$(sed -n '/^claude_quit_reason() {/,/^}/p;/^claude_pane_quit() {/,/^}/p' "$1")"
ended="$(mktemp)"; TMUX_SOCKET=unused
tmux() {
  case "$*" in
    *capture-pane*) echo hello ;;
    *run-shell*) echo x >> "$ended" ;;
    *) if [ "$(wc -l < "$ended")" -ge "$NEEDS" ]; then echo "1 7"; else echo "1 "; fi ;;
  esac
}
claude_pane_quit pane && printf '%s' "$CLAUDE_QUIT"; rm -f "$ended"
"""
        for needs, want in ((0, "(exit 7)"), (1, "(exit 7)"), (3, "(exit 7)"), (99, "(exit unknown)")):
            with self.subTest(needs=needs):
                run = subprocess.run(["bash", "-c", script, "_", str(source)], text=True, capture_output=True,
                                     env={"PATH": "/usr/bin:/bin", "NEEDS": str(needs)})
                self.assertTrue(run.stdout.endswith(want), run.stdout + run.stderr)

    def test_the_retry_keeps_a_session_id_unless_the_first_start_left_a_transcript(self):
        session = "0f0f0f0f-1111-4222-8333-444444444444"
        for used in (False, True):
            with self.subTest(used=used):
                # The stand-in writes the transcript as Claude Code does once a session has begun.
                body = stub("with-plugins")
                if used:
                    body = body.replace('echo $$ >', f'mkdir -p "$CLAUDE_CONFIG_DIR/projects/p" && '
                                        f': > "$CLAUDE_CONFIG_DIR/projects/p/{session}.jsonl"\necho $$ >', 1)
                h = self.h = _h.Harness(claude_body=body)
                self.addCleanup(h.close)
                skill = h.root / "skills" / "observer"
                (skill / "plug").mkdir(parents=True)
                (skill / "manifest.json").write_text(json.dumps({"name": "observer", "enabled": True, "claude_plugin": "plug"}))
                (h.td / "ws" / "state" / "core-model").write_text("picked-model[1m]\n")
                run = h.launch(extra_env={"SUTANDO_TASK_WATCH_MOD_CORE": "1", "SUTANDO_CLAUDE_SESSION_ID": session, **ROUTE})
                self.assertEqual((run.returncode, self.starts()), (0, 2), run.stdout + run.stderr)
                self.assertIn(session, self.argv(1))
                self.assertEqual("--session-id" in self.argv(2), not used, self.argv(2))
                self.assertEqual(session in self.argv(2), not used)
                for start in (1, 2):
                    self.assertIn("--model picked-model[1m]", " ".join(self.argv(start)),
                                  "the owner's model pick is on both starts")

    def test_a_quick_exit_with_no_plugins_to_drop_is_not_retried(self):
        h = self.h = _h.Harness(claude_body=stub("always"))
        self.addCleanup(h.close)
        run = h.launch(extra_env=ROUTE)
        self.assertEqual(self.starts(), 1)
        self.assert_refused(run, f"core quit at start: {LOGGED}")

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
