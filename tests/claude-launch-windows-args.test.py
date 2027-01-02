"""What the Claude launcher hands the Windows multiplexer, and which processes it calls its own.

Git Bash is imitated: OSTYPE, cygpath, the multiplexer and the process list are stand-ins.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

SETUP = r'''
OSTYPE=msys REPO=/x/engine SESSION=core TMUX_SOCKET=s BOOT_PROMPT=/startup HOME="/c/Users/O'Neil"
CLAUDE_CONFIG_DIR=/x/home CLAUDE_ROUTE_PREFIX=()
cygpath() { shift; case "$1" in /[a-z]/*) printf 'C:/%s\n' "${1#/?/}" ;; *) printf '%s\n' "$1" ;; esac; }
tmux() { case "$*" in *show-environment*ANTHROPIC*) [ -n "${URL:-}" ] && echo "ANTHROPIC_BASE_URL=$URL" ;; *set-environment*) echo "dropped" >> "$T/said" ;; *) return 1 ;; esac; }
. "$ROOT/src/agent/host-proc.sh"; . "$ROOT/src/agent/claude/cli/session-launch.sh"; . "$ROOT/src/claude_routing.sh"
'''


@unittest.skipIf(sys.platform == "win32", "imitates Git Bash; claude-core-windows-live runs there")
class LaunchArgs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)

    def bash(self, script):
        return subprocess.run(["bash", "-c", SETUP + script], capture_output=True, text=True, timeout=60,
                              env={"PATH": f"{self.t}{os.pathsep}{os.environ['PATH']}", "ROOT": str(REPO), "T": str(self.t)})

    def test_the_boot_prompt_survives_each_respelling_on_its_way(self):
        # A native CLI is started once by the multiplexer; a script starts it once more.
        for name, slashes in (("claude.exe", "//startup"), ("claude", "///startup")):
            with self.subTest(name):
                for old in self.t.iterdir():
                    old.unlink()
                (self.t / "claude").write_text("")
                (self.t / "claude").chmod(0o755)
                (self.t / name).touch()
                done = self.bash('claude_pane_path() { printf %s "$PATH"; }; resolve_claude_exec; '
                                 'printf "%s|" "${CLAUDE_EXEC[@]}" "$CLAUDE_BOOT_ARG" "$CLAUDE_HOME_ARG"')
                self.assertEqual(done.returncode, 0, done.stderr)
                words = done.stdout.split("|")[:-1]
                self.assertTrue(words[-3].endswith(f"/{name}"), words)
                self.assertEqual(words[-2:], [slashes, "C:/Users/O'Neil"])

    def test_windows_keeps_the_accounts_own_sign_in(self):
        (self.t / "py").write_text('#!/bin/bash\necho "x y" > "$T/launch"; echo "$T/launch"\n')
        (self.t / "py").chmod(0o755)
        for system, words in (("msys", "0"), ("linux-gnu", "3")):
            done = self.bash(f'REPO="$ROOT" PY="$T/py" OSTYPE={system}; resolve_claude_setup_token_env > /dev/null; '
                             'echo "${#SETUP_TOKEN_PREFIX[@]}"')
            self.assertEqual(done.stdout.split(), [words], done.stderr)

    def test_windows_gets_the_cursor_in_the_input_box(self):
        for before, want in (("", "-e CLAUDE_CODE_NATIVE_CURSOR=1"), ("CLAUDE_CODE_NATIVE_CURSOR=0;", "-e CLAUDE_CODE_NATIVE_CURSOR=0"),
                             ("OSTYPE=linux-gnu;", "")):
            done = self.bash(f'{before} ENV_ARGS=(); SUTANDO_BASH=C:/bash.exe forward_claude_bash; echo "${{ENV_ARGS[*]}}"')
            self.assertEqual(done.stdout.strip(), f"-e SUTANDO_BASH=C:/bash.exe {want}" if want else "", done.stderr)

    def test_only_a_local_proxy_address_is_dropped(self):
        for url, said in (("http://localhost:7846", True), ("https://proxy.example", False), ("", False)):
            (self.t / "said").unlink(missing_ok=True)
            self.bash(f"CLAUDE_ROUTE_PREFIX=(sh); URL='{url}'; resolve_claude_exec")
            self.assertEqual((self.t / "said").exists(), said, url)

    def test_the_cores_own_server_environment_is_read_and_cleared(self):
        # Windows: each session has its own "global" environment; unnamed, the newest session's is meant.
        fake = ('tmux() { echo "$*" >> "$T/said"; case "$*" in *" -t =core "*) who=core ;; *" -t "*) return 1 ;; *) who=newest ;; esac; '
                'case "$who $*" in *list-sessions*) printf "core\\ncore-watcher\\n" ;; '
                '"core "*show-environment*-g*ANTHROPIC*) echo "ANTHROPIC_BASE_URL=http://localhost:7846" ;; '
                '"core "*show-environment*-g*TOKEN*) echo "CLAUDE_CODE_OAUTH_TOKEN=${SUTANDO_SETUP_TOKEN_CLIENT_PREFIX}x" ;; '
                '*show-environment*-g*PATH*) echo "PATH=/$who" ;; *show-environment*) return 1 ;; esac; }; '
                'sutando_bash_path_list() { echo "$1"; }; REPO="$ROOT"; ')
        run = 'CLAUDE_ROUTE_PREFIX=(sh); claude_pane_path; echo; resolve_claude_exec; resolve_claude_setup_token_env; apply_claude_tmux_defaults'
        done = self.bash(fake + run)
        self.assertEqual(done.stdout.splitlines()[0], "/core", done.stderr)
        said = (self.t / "said").read_text().splitlines()
        for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
            self.assertIn(f"-S s set-environment -g -t =core -u {name}", said)
        for session in ("core", "core-watcher"):
            self.assertIn(f"-S s setenv -g -t ={session} -u SUTANDO_CORE_MODEL", said)
        # Elsewhere one server has one, and the calls stay as they were: a name that is not there would fail them.
        (self.t / "said").unlink()
        done = self.bash("OSTYPE=linux-gnu; " + fake + "SUTANDO_TEST_MODE=1; " + run)
        self.assertEqual(done.stdout.splitlines()[0], "/newest", done.stderr)
        said = (self.t / "said").read_text().splitlines()
        self.assertEqual([line for line in said if " -g -t " in line], [])
        self.assertIn("-S s show-environment -g CLAUDE_CODE_OAUTH_TOKEN", said)

    def test_a_core_is_ours_by_its_checkout_or_its_settings_file(self):
        rows = [r'11\t1\tclaude.exe\t"C:\\b\\claude.exe" --name core --settings C:/home/launch-settings-core.json',
                r'12\t1\tclaude.exe\tC:/b/claude.exe --name core --plugin-dir C:/engine/plugins/a',
                r'13\t1\tclaude.exe\tC:/b/claude.exe --name core --settings C:/other/launch-settings-core.json',
                r'14\t1\tclaude.exe\tC:/b/claude.exe --name core2 --settings C:/home/launch-settings-core.json']
        rows += [r'15\t1\tclaude.exe\tC:/b/claude.exe -p "Explain --name core in C:/engine/src/agent"',
                 r'16\t1\tclaude.exe\tC:/b/claude.exe -p "say \\"hi\\" --name core" --add-dir C:/engine/x',
                 r'17\t1\tclaude.exe\tC:/b/claude.exe --add-dir C:/engine/x -- --name core',
                 r'18\t1\tclaude.exe\t"C:/b/claude.exe" --add-dir "C:\\engine\\x\\\\" "--name" "core"',
                 r'20\t1\tclaude.exe\tC:/b/claude.exe --name  core --add-dir  C:/engine/x',
                 r'21\t1\tclaude.exe\tC:/b/claude.exe --\tC:/engine/x --name core',
                 r'19\t1\tclaude.exe\tC:/b/claude.exe --name="core" --add-dir C:/engine/x']
        table = "powershell() { printf '%b\\n' " + " ".join(f"'{row}'" for row in rows) + "; return $RC; }\n"
        self.assertEqual(self.bash("RC=0\n" + table + "claude_named_pids_of_checkout").stdout.split(),
                         ["11", "12", "18", "20", "19"])
        # Rows followed by a failure are not the whole list.
        cut = self.bash("RC=1\n" + table + "claude_named_pids_of_checkout")
        self.assertEqual((cut.stdout, cut.returncode), ("", 1), cut.stderr)

    def test_the_shared_default_socket_is_not_a_private_one(self):
        for value, private in (("", 1), ("/tmp/sutando-tmux.sock", 1), ("/c/app/t.sock", 0)):
            done = self.bash(f"SUTANDO_TMUX_SOCKET=$(sutando_native_path '{value}'); claude_private_socket_in_use")
            self.assertEqual(done.returncode, private, value)

    def test_without_node_the_settings_still_go_through_the_file(self):
        (self.t / "home").mkdir()
        done = self.bash('CLAUDE_CONFIG_DIR="$T/home"; cygpath() { echo "$2"; }; claude_session_outside_checkout() { return 1; }; '
                         'command() { [ "$2" != node ]; }; claude_guard_settings_json() { echo "{}"; }; '
                         'resolve_claude_settings_args >/dev/null 2>&1; printf "%s|" "${SETTINGS_ARGS[@]}"')
        self.assertEqual(done.stdout, f"--settings|{self.t}/home/launch-settings-core.json|", done.stderr)
        self.assertEqual((self.t / "home" / "launch-settings-core.json").read_text(), "{}\n")

    def test_a_start_that_cannot_read_what_runs_starts_nothing(self):
        text = (REPO / "src/agent/claude/cli/start-cli.sh").read_text(encoding="utf-8")
        first = text[text.index("refuse_unread_cores() {"):text.index("  record_confirmed_core_runtime claude")] + "echo attached; exit 0; fi\n"
        second = text[text.index('_orphans=""\n'):text.index("# Every launch below")]
        stubs = 'release_orchestrator_lock() { echo released; }; RESTART_REQUESTED="%s"; set -e\n'
        # The second look at the panes fails: the first answer stands.
        once = 'claude_named_pids_on_socket() { [ ! -f "$T/asked" ] || return 1; : > "$T/asked"; echo 41; }; '
        done = self.bash("claude_named_tmux_session_exists() { return 0; }; " + once + stubs % "" + first + "echo healed\n")
        self.assertEqual(done.stdout, "attached\n", done.stderr)
        for up, panes, table, restart, code in ((0, 1, 0, "", 1), (1, 1, 1, "", 1), (1, 0, 1, "1", 0), (0, 0, 0, "", 0)):
            done = self.bash(f"claude_named_tmux_session_exists() {{ return {up}; }}; claude_named_pids_on_socket() {{ return {panes}; }}; "
                             f"claude_named_pids() {{ return {table}; }}\n" + stubs % restart + first + second + "echo went-on\n")
            case = (up, panes, table, restart)
            self.assertEqual((done.returncode, "went-on" in done.stdout, "released" in done.stdout),
                             (code, code == 0, code == 1), (case, done.stderr))

    def test_a_window_option_is_set_on_the_window_of_a_pane(self):
        for pane, window in (("=core:1.%2", "=core:1"), ("%5", "%5"), ("=co.re:0.%12", "=co.re:0")):
            self.assertEqual(self.bash(f"claude_pane_window '{pane}'").stdout, window)
        fake = 'tmux() { echo "$*" >> "$T/said"; }; build_claude_cmd() { CLAUDE_CMD=(x); }; claude_named_session_running() { return 0; }; sleep() { :; }; '
        done = self.bash(fake + "respawn_claude_pane =core:1.%2; claude_pane_settles =core:1.%2")
        self.assertEqual(done.returncode, 0, done.stderr)
        said = [line for line in (self.t / "said").read_text().splitlines() if "remain-on-exit" in line]
        self.assertEqual(said, ["-S s set-option -w -t =core:1 remain-on-exit on",
                                "-S s set-option -wu -t =core:1 remain-on-exit"])

    def test_a_session_that_ends_at_once_is_opened_once_more(self):
        # $UP: for each look, in order, whether the session is there.
        fake = ('SUTANDO_SESSION_CHECK_S=0; tmux() { n=$(($(cat "$T/n" 2>/dev/null || echo 0) + 1)); echo $n > "$T/n"; '
                '[ "${UP:$((n - 1)):1}" = 1 ]; }; opened() { echo opened; return "$RC"; }; set -e; ')
        for up, rc, opened, warned in (("111", 0, 1, False), ("0111", 0, 2, False), ("10111", 1, 2, False),
                                       ("00", 1, 2, True)):
            (self.t / "n").unlink(missing_ok=True)
            done = self.bash(f"UP={up} RC={rc}; " + fake + "sutando_open_lasting_session s core-watcher opened; echo went-on")
            self.assertEqual(done.stdout, "opened\n" * opened + "went-on\n", (up, done.stderr))
            self.assertEqual("core-watcher did not stay up" in done.stderr, warned, up)
        # Elsewhere the command runs once and its own answer stands.
        done = self.bash("OSTYPE=darwin; UP=0 RC=3; " + fake + "sutando_open_lasting_session s core-watcher opened || echo $?")
        self.assertEqual((done.stdout, done.stderr), ("opened\n3\n", ""))

    def test_a_pane_whose_process_cannot_be_looked_up_fails_the_list(self):
        panes = "tmux() { echo '21 0 C:/b/claude.exe --name core'; }; "
        for ps, code, said in (("echo; echo '  x x x 21'", 0, "21\n"), ("echo; echo '  x x x 22'", 0, ""), ("return 1", 1, "")):
            done = self.bash(panes + "ps() { %s; }; _claude_named_pane_pids" % ps)
            self.assertEqual((done.returncode, done.stdout), (code, said), (ps, done.stderr))


if __name__ == "__main__":
    unittest.main()
