"""A restart's forced stop on Windows ends the very processes noted before the pane closed.

Windows gives the number of an ended process to a new one, so the number alone proves nothing.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from host_bash import bash_exe  # noqa: E402

BASH = bash_exe() if sys.platform == "win32" else "bash"
OLD, NEW = "Tue Aug 5 10:00:00 2026", "Tue Aug 5 10:00:09 2026"

# `ps -W`, taskkill and the interpreter stand in; $T/alive lists numbers in use, $T/start.<pid> a start time.
STUBS = r'''
set -euo pipefail
OSTYPE=msys
. "$REPO/src/agent/host-proc.sh"
ps() { [ ! -f "$T/no-list" ] || return 1; echo "PID PPID PGID WINPID"; while read -r p; do echo "${LETTER:- } x x x $p"; done < "$T/alive"; }
taskkill() { [ ! -f "$T/refuse" ] || return 1; echo "$2" >> "$T/killed"; grep -vx "$2" "$T/alive" > "$T/left" || true; mv "$T/left" "$T/alive"; }
py() {
  # A start time that can be read only so many times: $T/reads.<pid>.
  if [ -f "$T/reads.$2" ]; then
    local n; n=$(cat "$T/reads.$2"); [ "$n" -gt 0 ] || return 1; echo $((n - 1)) > "$T/reads.$2"
  fi
  [ -f "$T/start.$2" ] || return 1; printf '%s:%s\r\n' "$2" "$(cat "$T/start.$2")"; }
sleep() { SECONDS=$((SECONDS + 60)); }
tmux() { [ ! -f "$T/on-close" ] || . "$T/on-close"; }
'''


def block(rel, start, end):
    text = (REPO / rel).read_text(encoding="utf-8")
    found = re.search(re.escape(start) + r".*?" + re.escape(end), text, re.S)
    assert found, (rel, start)
    return found.group(0)


CODEX = '''SESSION=core; WATCHER_SESSION=w; OBSERVER_SESSION=o; TMUX_SOCKET=s; _HB_PY=py
tmux_available() { return 0; }; core_window_target() { echo "=$SESSION:$1"; }
session_exists() { return 0; }; sutando_core_pane_pids() { echo 41; echo 42; }; sutando_core_window_ids() { return 1; }
''' + block("src/agent/codex/cli/start-cli.sh", '  _old_cores=""\n', "\n  # Hand the heartbeat over")
CLAUDE = '''SESSION=core; WATCHER_SESSION=w; TMUX_SOCKET=s; PY=py
claude_named_tmux_session_exists() { return 1; }; claude_named_pids_on_socket() { echo 41; }
claude_named_pids_of_checkout() { echo 42; }; claude_named_pids() { :; }
claude_named_process_running() { return 0; }; log_restart_attempt() { :; }; release_orchestrator_lock() { :; }
''' + block("src/agent/claude/cli/start-cli.sh", '  _own_cores=""\n', "\n    else\n") + "    :\n    fi\n  fi\n"


@unittest.skipIf(sys.platform == "win32", "the stand-ins replace what the real system answers; see RealProcess")
class ForcedStop(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.t = Path(self.dir.name)

    def restart(self, script, on_close="", starts=((41, OLD), (42, OLD)), alive=(41, 42)):
        for old in self.t.iterdir():
            old.unlink()
        (self.t / "alive").write_text("".join(f"{pid}\n" for pid in alive))
        for pid, start in starts:
            (self.t / f"start.{pid}").write_text(start)
        if on_close:
            (self.t / "on-close").write_text(on_close)
        done = subprocess.run([BASH, "-c", STUBS + script + "\necho went-on\n"], capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "REPO": str(REPO), "T": str(self.t)}, timeout=60)
        killed = self.t / "killed"
        return done, sorted(killed.read_text().split()) if killed.exists() else []

    def both(self):
        for name, script in (("codex", CODEX), ("claude", CLAUDE)):
            with self.subTest(name):
                yield script

    def test_a_core_that_outlives_its_pane_is_stopped(self):
        for script in self.both():
            done, killed = self.restart(script)
            self.assertEqual((killed, done.returncode), (["41", "42"], 0), done.stderr)
            self.assertIn("went-on", done.stdout)

    def test_a_paused_core_still_counts_as_running(self):
        # `ps -W` writes a status letter in front of a paused process's row.
        for script in self.both():
            done, killed = self.restart("LETTER=S\n" + script)
            self.assertEqual((killed, done.returncode), (["41", "42"], 0), done.stderr)
        for letter in (" ", "S", "I"):
            for pid, alive in (("41", 0), ("43", 1)):
                done = subprocess.run([BASH, "-c", STUBS + f"LETTER='{letter}'; sutando_proc_alive {pid}"], timeout=60,
                                      env={"PATH": os.environ["PATH"], "REPO": str(REPO), "T": str(self.write_alive(41))})
                self.assertEqual(done.returncode, alive, (letter, pid))

    def test_a_list_cut_short_proves_who_is_on_it_and_nobody_gone(self):
        self.write_alive(41)
        cut = 'ps() { echo "PID PPID PGID WINPID"; echo "  x x x 41"; return 1; }; rc=0; '
        for ask, codes in (("sutando_proc_alive", (0, 1)), ("_sutando_proc_seen", (0, 2))):
            for pid, code in zip((41, 42), codes):
                done = subprocess.run([BASH, "-c", STUBS + cut + f"{ask} {pid} || rc=$?; exit $rc"], timeout=60,
                                      env={"PATH": os.environ["PATH"], "REPO": str(REPO), "T": str(self.t)})
                self.assertEqual(done.returncode, code, (ask, pid))

    def test_the_watcher_s_owner_is_gone_only_on_two_whole_lists(self):
        text = (REPO / "src/watch-tasks-stream.sh").read_text(encoding="utf-8")
        look = text[text.index('        rows="$(sutando_proc_rows)"'):]
        look = look[:look.index("        esac\n") + len("        esac\n")]
        # One list per letter: a(live), g(one), c(ut short); the look at which the watcher ends, 0 for never.
        for lists, ends in (("gg", 2), ("gagg", 4), ("gcgg", 4), ("gcgcg", 0), ("ccc", 0), ("aaa", 0)):
            script = ('set -o pipefail; . "$HOST_PROC"; WATCHER_WINPID=41 WATCHER_OWNER_PID=42 WATCHER_TASK_SHELL=""; lists=%s; '
                      'sutando_proc_rows() { echo "x x x 41"; case "${lists:n:1}" in a) echo "x x x 42" ;; c) return 1 ;; esac; }\n'
                      'for ((n = 0; n < ${#lists}; n++)); do\n%s\necho "$look $((n + 1))"; exit 0\ndone; echo "never 0"' % (lists, look))
            done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "HOST_PROC": (REPO / "src/agent/host-proc.sh").as_posix()})
            self.assertEqual((done.stdout.split(), done.stderr, done.returncode),
                             (["owner" if ends else "never", str(ends)], "", 0), lists)

    def test_the_process_list_is_read_in_one_place(self):
        readers = [path.relative_to(REPO).as_posix() for path in sorted((REPO / "src").rglob("*.sh"))
                   if re.search(r"^[^#]*\bps -W", path.read_text(encoding="utf-8"), re.M)]
        self.assertEqual(readers, ["src/agent/host-proc.sh"])

    def write_alive(self, *pids):
        (self.t / "alive").write_text("".join(f"{pid}\n" for pid in pids))
        return self.t

    def test_a_core_that_cannot_be_listed_is_not_touched(self):
        for script, listed in ((CODEX, "{ echo 41; echo 42; }"), (CLAUDE, "{ echo 41; }"), (CLAUDE, "{ echo 42; }")):
            self.assertIn(listed, script)
            done, killed = self.restart('tmux() { : > "$T/closed"; }\n' + script.replace(listed, "{ return 1; }"))
            self.assertEqual((killed, done.returncode, (self.t / "closed").exists()), ([], 1, False), done.stderr)
            self.assertIn("nothing was stopped", done.stderr)
        # The second look, once the start times are read, fails.
        once = 'sutando_core_pane_pids() { echo 41; [ ! -f "$T/asked" ] || return 1; : > "$T/asked"; }'
        done, killed = self.restart('tmux() { : > "$T/closed"; }\n'
                                    + CODEX.replace("sutando_core_pane_pids() { echo 41; echo 42; }", once))
        self.assertEqual((killed, done.returncode, (self.t / "closed").exists()), ([], 1, False), done.stderr)

    def test_a_core_missed_at_the_first_question_is_not_closed_untracked(self):
        late = 'session_exists() { [ -f "$T/asked" ] || { : > "$T/asked"; return 1; }; }'
        script = CODEX.replace("session_exists() { return 0; }", late).replace(
            "sutando_core_window_ids() { return 1; }", 'sutando_core_window_ids() { : > "$T/closed"; }')
        done, killed = self.restart(script)
        self.assertEqual((killed, done.returncode, (self.t / "closed").exists()), ([], 0, False), done.stderr)

    def test_the_wait_takes_only_a_whole_number(self):
        for grace, said in (("08", "08s"), ("soon", "15s"), ("", "15s")):
            for script in (CODEX, CLAUDE):
                done, killed = self.restart(f"SUTANDO_RESTART_GRACE_S='{grace}'\n" + script)
                self.assertEqual((killed, done.returncode), (["41", "42"], 0), (grace, done.stderr))
                self.assertIn(f"still alive {said}", done.stderr)

    def test_a_core_without_a_session_is_stopped_though_a_later_look_fails(self):
        script = CLAUDE.replace("claude_named_process_running() { return 0; }", "claude_named_process_running() { return 1; }")
        self.assertNotEqual(script, CLAUDE)
        done, killed = self.restart(script)
        self.assertEqual((killed, done.returncode), (["41", "42"], 0), done.stderr)

    def test_a_core_that_ended_by_itself_needs_no_stop(self):
        for script in self.both():
            done, killed = self.restart(script, ': > "$T/alive"')
            self.assertEqual((killed, done.returncode), ([], 0), done.stderr)

    def test_a_new_process_with_an_old_number_is_left_alone(self):
        for script in self.both():
            done, killed = self.restart(script, f"printf '%s' '{NEW}' > \"$T/start.41\"")
            self.assertEqual((killed, done.returncode), (["42"], 0), done.stderr)

    def test_a_new_core_that_starts_while_the_old_one_ends_is_not_taken_for_it(self):
        done, killed = self.restart(CLAUDE.replace("{ echo 42; }", '{ [ ! -f "$T/closed" ] || echo 43; }'),
                                    f"touch \"$T/closed\"; printf '41\\n43\\n' > \"$T/alive\"; printf '%s' '{NEW}' > \"$T/start.43\"")
        self.assertEqual((killed, done.returncode), (["41"], 0), done.stderr)

    def test_the_other_runtimes_core_is_the_old_core_too(self):
        rows = '41 0 "C:/a/codex.exe" -C x\\n42 0 claude --name core\\n43 1 codex\\n44 0 bash gateway.sh\\nx 0 codex\\n'
        done = subprocess.run([BASH, "-c", STUBS + f"tmux() {{ printf '{rows}'; }}; SESSION=core; TMUX_SOCKET=s; sutando_core_pane_pids"],
                              capture_output=True, text=True, timeout=60,
                              env={"PATH": os.environ["PATH"], "REPO": str(REPO), "T": str(self.t)})
        self.assertEqual(done.stdout.split(), ["41", "42"], done.stderr)
        script = CLAUDE.replace("claude_named_tmux_session_exists() { return 1; }", "claude_named_tmux_session_exists() "
                                '{ [ ! -f "$T/asked" ] && : > "$T/asked"; }').replace("{ echo 42; }", "{ :; }")
        done, killed = self.restart("sutando_core_pane_pids() { echo 42; }\n" + script)
        self.assertEqual((killed, done.returncode), (["41", "42"], 0), done.stderr)

    def test_a_number_given_away_while_the_cores_are_listed_is_not_stopped(self):
        # 41 ends after the first listing; its number is another program's when the start time is read.
        for script, lister, old in ((CODEX, "sutando_core_pane_pids", "_old_cores"), (CLAUDE, "claude_named_pids_on_socket", "_own_cores")):
            again = f'{lister}() {{ [ -f "$T/asked" ] || echo 41; touch "$T/asked"; }}\n'
            script = script.replace(f"\n  {old}=\"\"", f"\n{again}  {old}=\"\"", 1).replace("{ echo 42; }", "{ :; }")
            self.assertIn(again, script)
            done, killed = self.restart(script)
            self.assertEqual((killed, done.returncode), ([], 1), done.stderr)
            self.assertIn("can't be verified", done.stderr)

    def test_a_start_time_that_fails_at_the_last_moment_stops_the_rest_too(self):
        for script in self.both():
            for reads in range(3, 9):
                done, killed = self.restart(script, f'[ -f "$T/reads.41" ] || echo {reads} > "$T/reads.41"')
                self.assertIn((killed, done.returncode), (([], 1), (["41"], 1), (["41", "42"], 0)), (reads, done.stderr))

    def test_an_unreadable_process_list_is_not_taken_for_an_ended_core(self):
        for script in self.both():
            done, killed = self.restart(script, 'touch "$T/no-list"')
            self.assertEqual((killed, done.returncode), ([], 1), done.stderr)
            self.assertNotIn("went-on", done.stdout)

    def test_an_ended_core_stays_ended_when_its_number_is_used_again(self):
        # 41 ends with its pane; during the wait its number goes to a process nobody may look into.
        later = 'sleep() { SECONDS=$((SECONDS + 5)); printf "41\\n" > "$T/alive"; rm -f "$T/start.41"; }'
        for script in self.both():
            done, killed = self.restart(script, 'printf "42\\n" > "$T/alive"; ' + later)
            self.assertEqual((killed, done.returncode), ([], 0), done.stderr)

    def test_a_core_that_ends_during_the_check_is_not_asked_about_again(self):
        # 41 is gone when looked at; by the time 42 has been, its number belongs to a process nobody may look into.
        script = STUBS + """py() { printf '%s:%s\\r\\n' "$2" "Tue Aug 5 10:00:00 2026"; }
sutando_proc_mark_state() {
  case "$2" in 41:*) if [ -f "$T/asked" ]; then echo unproven; else touch "$T/asked"; echo gone; fi ;; *) echo same ;; esac; }
sutando_proc_kill_marked py 41:x 42:x"""
        (self.t / "alive").write_text("42\n")
        done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                              env={"PATH": os.environ["PATH"], "REPO": str(REPO), "T": str(self.t)})
        self.assertEqual((done.returncode, (self.t / "killed").read_text()), (0, "42\n"), done.stderr)

    def test_a_core_that_survives_the_forced_stop_ends_the_restart(self):
        for script in self.both():
            done, killed = self.restart(script, 'touch "$T/refuse"')
            self.assertEqual((killed, done.returncode), ([], 1), done.stderr)
            self.assertNotIn("went-on", done.stdout)

    def test_without_a_start_time_nothing_is_stopped_and_the_restart_ends(self):
        for script in self.both():
            for case in ({"starts": ()}, {"starts": ((41, OLD),)}, {"on_close": 'rm -f "$T"/start.*'}):
                done, killed = self.restart(script, **case)
                self.assertEqual((killed, done.returncode), ([], 1), (case, done.stderr))
                self.assertIn("can't be verified", done.stderr)
                self.assertIn("aborting restart", done.stderr)
                self.assertNotIn("went-on", done.stdout)


@unittest.skipUnless(sys.platform == "win32", "real Windows processes")
class RealProcess(unittest.TestCase):
    def run_bash(self, script, *args):
        lib = (REPO / "src/agent/host-proc.sh").as_posix()
        return subprocess.run([BASH, "-c", f'. "{lib}"\n{script}', "x", Path(sys.executable).as_posix(), *args],
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_only_the_process_with_the_noted_start_time_is_stopped(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        mark = self.run_bash('sutando_proc_marks "$1" "$2"', str(child.pid)).stdout.strip()
        self.assertRegex(mark, rf"^{child.pid}:\w{{3}}_\w{{3}}_\d+_\d\d:\d\d:\d\d_\d{{4}}$")
        other = mark[:-4] + "2001"
        paused = self.run_bash('sleep 60 & p=$!; w="$(cat /proc/$p/winpid)"; kill -STOP $p; sleep 1; ps -W | grep -w "$w"; '
                               'sutando_proc_alive "$w" && _sutando_proc_seen "$w" && echo running; kill -KILL $p')
        self.assertIn("running", paused.stdout, paused.stderr)
        for noted, state in ((mark, "same"), (other, "gone"), (str(child.pid), "unproven")):
            self.assertEqual(self.run_bash('sutando_proc_mark_state "$1" "$2"', noted).stdout.strip(), state)
        self.assertEqual(self.run_bash('sutando_proc_kill_marked "$1" "$2"', other).returncode, 0)
        self.assertEqual(self.run_bash('sutando_proc_kill_marked "$1" "$2"', str(child.pid)).returncode, 1)
        self.assertIsNone(child.poll())
        self.assertEqual(self.run_bash('sutando_proc_kill_marked "$1" "$2"', mark).returncode, 0)
        child.wait(30)
        self.assertEqual(self.run_bash('sutando_proc_mark_state "$1" "$2"', mark).stdout.strip(), "gone")


if __name__ == "__main__":
    unittest.main()
