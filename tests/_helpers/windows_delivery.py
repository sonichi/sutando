"""What both task notifiers are tested with: a copy that believes it is on Windows, a real tmux and a CLI stand-in."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
# ruff: noqa: E402
import core_limit_hold
import process_incarnation
import runtime_observation
import tmux_pane_keys
from delivery import task_dispatch
from _helpers.codex_rows import IMPORT
from _helpers.hermetic_env import hermetic_env

TMUX = shutil.which("tmux") if os.name != "nt" else None
TASK = "task-a.txt"
SEAT = "sutando-worker-test"
WIDTH = 132
BOX = IMPORT + r'''
import os, signal, sys, textwrap, time, tty
from pathlib import Path

top, runtime, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
claude = runtime == "claude"
width = int(sys.argv[4])
def draw(typed):
    if mode == "missing":
        return "ready", 0
    if typed == "dialog":
        return "Would you like to run this command?\n› 1. Yes, proceed (y)\n  2. No (esc)", 1
    width = 100 if mode == "resize" and typed else os.get_terminal_size().columns
    rows = (textwrap.wrap(typed, width - 4, break_on_hyphens=False) if claude else codex_rows(typed, width)) or [""]
    rule = "─" * width
    body = "\n  ".join(rows)
    if claude:
        screen = f"ready\n{rule}\n❯ {body}\n{rule}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    else:
        body = body or "\x1b[2mAsk Codex to do anything\x1b[0m"
        screen = f"ready\n› {body}\n\n  gpt-5 · 90% left"
    if mode == "rule":        # Codex 0.179 draws its box between two
        rule = "\n\x1b[38;5;244m" + "─" * os.get_terminal_size().columns + "\x1b[39m\n"
        screen = screen.replace("\n\n  gpt", rule + "  gpt").replace("ready\n", "ready" + rule)
    if (top / "below").exists():
        screen = screen.replace("\n\n  gpt", "\n\n  and mine\n\n  gpt")
    if mode == "waiting":
        screen = "Send or clear your message to answer\n" + screen
    if typed and mode == "notice":
        screen += "\n  Press Enter to continue…"
    return screen, 0 if mode == "away" else len(rows) + int(claude) + int(mode in ("waiting", "rule"))

def receive(typed, keys):
    with (top / "got").open("ab") as out:
        out.write(keys)
    if mode == "below" and keys == b"~":        # a person's text under an empty row, the cursor back in the line
        (top / "below").touch()
        return typed
    if mode == "late" and not typed:
        time.sleep(2.5)
    if keys.strip(b"\x7f") == b"":
        return typed[:-len(keys)]
    if mode == "drop" and not (top / "dropped").exists():
        (top / "dropped").touch()
        keys = keys[28:]
    if mode == "switch":
        (top / ".claude.json").write_text("{}")
    if typed == "dialog" and keys == b"y":
        return ""
    if keys == b"\r":
        return typed if mode == "hang" else "dialog" if mode == "question" else ""
    return typed + keys.decode()

if __name__ == "__main__":
    tty.setraw(0)
    typed = "my draft" if mode == "draft" else ""
    if mode == "waiting":
        typed = "/startup"
    def show(*_):
        screen, y = draw(typed)
        up = screen.count("\n") - y
        os.write(1, ("\x1b[2J\x1b[H" + screen.replace("\n", "\r\n") + "\r" + (f"\x1b[{up}A" if up else "") + "\x1b[2C").encode())
    signal.signal(signal.SIGWINCH, show if mode in ("low", "below") else signal.SIG_DFL)
    while True:
        show()
        typed = receive(typed, os.read(0, 4096))
'''


def link_except(folder, dest, *exclude):
    dest.mkdir(parents=True, exist_ok=True)
    for path in folder.iterdir():
        if path.name not in exclude and path.name != "__pycache__":
            (dest / path.name).symlink_to(path)


class DeliverySuite(unittest.TestSuite):
    """Each case has its own tmux server, workspace and account."""
    def run(self, result, debug=False):
        if debug or result.buffer or result.failfast:
            return super().run(result, debug)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda case: case.run(result), self))
        return result


class Delivery:
    def start(self, mode="normal", windows=True, tracked=False):
        temp = tempfile.TemporaryDirectory(prefix="nt")
        self.addCleanup(temp.cleanup)
        self.top = top = Path(temp.name)
        repo = top / "repo"
        src = repo / "src"
        self.ws = top / "ws"
        for name in ("state", "tasks", "results"):
            (self.ws / name).mkdir(parents=True)
        (self.ws / "tasks" / TASK).write_text("task: test\n")
        directory = "codex-notifier-inflight" if self.runtime == "codex" else "task-notifier-inflight"
        self.mode = mode
        self.marker = self.ws / "state" / directory / TASK
        link_except(REPO / "src", src, "agent", "delivery", "tmux_pane_keys.py", "tmux-pane-keys.sh", "owner_notice.py")
        link_except(REPO / "src/delivery", src / "delivery", "codex_pickup.py", "codex_recovery.py")
        shutil.copy(REPO / "src/owner_notice.py", src)
        (src / "owner_room_access.py").unlink()
        (src / "owner_room_access.py").write_text(
            'def owner_routing(ws): return dict(identity="agent", owner="owner", private=True)\n'
            'def owner_dm(routing): return "!dm:test"\n')
        recovery = (REPO / "src/delivery/codex_recovery.py").read_text()
        if windows:
            recovery = recovery.replace('os.name == "nt"', "True").replace("BACKOFF_S = 30", "BACKOFF_S = 0")
        (src / "delivery/codex_recovery.py").write_text(recovery)
        (repo / "scripts").symlink_to(REPO / "scripts")
        self.notifier = src / "agent" / self.runtime / "cli/task-notifier.sh"
        self.notifier.parent.mkdir(parents=True)
        source = (REPO / self.notifier.relative_to(repo)).read_text()
        if tracked:
            # Exercise the managed delivery without starting a filesystem watcher.
            source = source.replace('submit_task "$2" || exit 1', 'submit_task "$2" 2 || exit 1')
        if mode == "waiting":
            # The normal queue only asks to clear a leftover after its own admission checks.
            if self.runtime == "claude":
                action = ('if declare -F notifier_pane >/dev/null; then notifier_pane "$TARGET" "$(core_incarnation)"; fi\n'
                          'clear_own_leftover task-a.txt "$(capture_raw)"')
            else:
                action = "clear_automation_leftover"
            source = source.split('if [ "${1:-}" = "--event" ]')[0] + action + ' || { echo "${WHY:-}" >&2; exit 1; }\n'
        self.notifier.write_text(source)
        (src / "agent/host-proc.sh").write_text("sutando_host_windows() { return %d; }\n" % (0 if windows else 1))
        pickup = (REPO / "src/delivery/codex_pickup.py").read_text()
        # Load the instrumented copy before imports through symlinks put the original src first.
        pickup = pickup.replace("from delivery.task_dispatch import", "import tmux_pane_keys\nfrom delivery.task_dispatch import")
        if windows:
            pickup = pickup.replace('os.name == "nt"', "True")
        (src / "delivery/codex_pickup.py").write_text(pickup)
        shutil.copy(REPO / "src/tmux_pane_keys.py", src)
        (src / "tmux-pane-keys.sh").write_text(f'''#!/bin/bash
if [ "$1" != --guarded ]; then
  printf '%s\\0' "$@" --end >> "{top}/calls"
  if [ "${{!#}}" = Enter ] && [ -f "{top}/refuse" ]; then exit "$(cat "{top}/refuse" || true)"; fi
  if [ -f "{top}/stop-chunk" ] && [ -f "{top}/got" ] && [[ " $* " == *" -l "* ]]; then exit 1; fi
fi
if [ -f "{top}/stop" ] && [[ " $* " == *" -l "* ]]; then
  # The supervisor's signal goes to the whole group, as often as it takes.
  bash "{REPO}/src/tmux-pane-keys.sh" "$@"; rc=$?
  cat "{top}/stop" > "{top}/stop-file"
  [ -s "{top}/stop-file" ] || rm "{top}/stop-file"
  kill -TERM 0
  exit $rc
fi
if [ "{mode}" = resize ] && [[ " $* " == *" -l "* ]] && [ ! -f "{top}/got" ]; then
  bash "{REPO}/src/tmux-pane-keys.sh" "$@" || exit $?
  "{TMUX}" -S "{top}/s" resize-window -x 100
  exit $?
fi
exec bash "{REPO}/src/tmux-pane-keys.sh" "$@"
''')
        self.sign_in("one")
        if self.runtime == "claude":
            core_limit_hold.record_launch_account(self.ws, core_limit_hold.account_fingerprint(str(top)),
                                                  seat=SEAT, config_dir=str(top))
        self.sock = str(top / "s")
        # Translate psmux's session-qualified pane id only at the real tmux boundary.
        mux = top / "tmux"
        mux.write_text(f'#!/bin/bash\nexec "{TMUX}" "${{@//={SEAT}:0.%/%}}"\n')
        mux.chmod(0o755)
        self.env = dict(PATH=f'{top}:{os.environ["PATH"]}', HOME=str(top), TMPDIR=str(top), LANG="en_US.UTF-8",
                        SUTANDO_PY=sys.executable, SUTANDO_WORKSPACE_DIR=str(self.ws),
                        SUTANDO_TASKS_DIR=str(self.ws / "tasks"), SUTANDO_TMUX_SESSION=SEAT,
                        SUTANDO_TMUX_SOCKET=self.sock, SUTANDO_NOTIFIER_POLL_INTERVAL="0.05",
                        SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT="1", SUTANDO_NOTIFIER_SUBMIT_RETRIES="2",
                        SUTANDO_NOTIFIER_COMPLETION_TIMEOUT="0", SUTANDO_NOTIFIER_CORE_READY_TIMEOUT="1",
                        SUTANDO_NOTIFIER_COMPOSER_READY_TIMEOUT="2")
        self.env["STANDBY_LOGGED"] = "1"
        if mode in ("hang", "question") and windows:
            self.env["SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT"] = "0"
        (top / "box.py").write_text(BOX)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", SEAT, "-x", str(WIDTH), "-y", "25",
                  sys.executable, str(top / "box.py"), str(top), self.runtime, mode, str(WIDTH))
        self.addCleanup(subprocess.run, [TMUX, "-S", self.sock, "kill-server"], env=self.env, capture_output=True, timeout=10)
        self.wait_ready()
        if tracked:
            pid = self.tmux("display-message", "-p", "#{pane_pid}").strip()
            now = time.time()
            runtime_observation.write(dict(schema=1, observer="codex-observer", observer_version="test",
                observer_id="test", observer_started_at=now-10, seat="core", session=SEAT, claude_session_id=None,
                seq=2, changed_at=now, condition_since=None, last_success_at=now, heartbeat_at=now, phase="idle",
                motion="idle", condition="healthy", reason=None, core_incarnation=process_incarnation.incarnation(pid)), self.ws)

    def tmux(self, *args):
        r = subprocess.run([TMUX, "-S", self.sock, *args], env=hermetic_env(self.top, **self.env),
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        if "new-session" in args:
            self.assertNotIn("error creating", r.stderr)
        return r.stdout

    def wait_ready(self):
        end = time.monotonic() + 5
        while "ready" not in self.tmux("capture-pane", "-p"):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)

    def sign_in(self, who):
        (self.top / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": who, "emailAddress": who + "@example.com"}}))

    def deliver(self, *args, ends=(0, 1)):
        done = subprocess.run(["bash", str(self.notifier), *(args or ("--event", TASK))],
                              env=hermetic_env(self.top, **self.env), capture_output=True, text=True, timeout=45,
                              start_new_session=True)
        self.assertIn(done.returncode, ends, done.stderr)
        self.said = done.stderr
        return done.returncode

    def got(self):
        path = self.top / "got"
        return path.read_bytes() if path.exists() else b""

    def calls(self):
        return [row.split("\0")[:-1] for row in (self.top / "calls").read_text().split("--end\0")[:-1]]

    def assert_guarded(self):
        prefix = ""
        for call in self.calls():
            target = call[call.index("-t") + 1]
            if self.runtime == "codex":
                self.assertRegex(target, rf"^={SEAT}:0\.%[0-9]+$")
            self.assertIn("--fence-keys", call, self.said)
            self.assertIn("#{pane_pid}", call[call.index("--fence-keys") + 1])
            asked, _, account = call[call.index("--look-again") + 1].partition(".")
            token = json.loads(base64.urlsafe_b64decode(asked))
            self.assertEqual(bool(account) and core_limit_hold.still_signed_in(account), self.runtime == "claude")
            width = 100 if prefix and self.mode == "resize" else WIDTH
            self.assertEqual(token[:3], [self.runtime, prefix, width])
            if "-l" in call:
                prefix += call[-1]
        self.assertGreater(len(prefix), WIDTH)
        self.assertEqual(self.got(), prefix.encode() + b"\r", self.said)
        self.assertEqual([c[-1] for c in self.calls() if "-l" not in c], ["Enter"])
        self.assertEqual(self.calls()[-1][-1], "Enter")

    def test_wrapped_delivery_after_resize(self):
        self.start("resize")
        self.assertEqual(self.deliver(), 0, self.said)
        self.assertNotIn("not known", self.said)
        self.assertTrue(self.marker.exists(), self.said)
        self.assert_guarded()
        self.assertGreater(len(self.calls()), 2 if self.runtime == "claude" else 1)
        call = self.calls()[0]
        token = call[call.index("--look-again") + 1]
        with mock.patch.object(tmux_pane_keys, "shutil") as lookup, mock.patch.object(tmux_pane_keys, "subprocess") as sender:
            lookup.which.return_value = "tmux.exe"
            sender.run.return_value = mock.Mock(returncode=0, stdout="2 1 100\nready\n› \n\n  gpt-5 · 90% left\n")
            self.assertFalse(tmux_pane_keys.windows_screen_check(self.sock, call, ("", ""), token))
            self.assertIn("#{cursor_x} #{cursor_y} #{pane_width}", sender.run.call_args.args[0])

    def test_hung_box_warns_once_after_restart(self):
        self.start("hang")
        self.deliver()
        self.assertIn("not known whether it arrived", self.said)
        self.assertNotIn("socket recovery", self.said)
        self.assertTrue(self.marker.exists())
        self.env["SUTANDO_NOTIFIER_COMPLETION_TIMEOUT"] = "60"
        self.deliver()
        self.assertFalse(list((self.ws / "results").glob("proactive*")))
        os.utime(self.marker, (time.time() - 70,) * 2)
        self.deliver()
        self.deliver()
        self.assert_guarded()
        notices = list((self.ws / "results").glob("proactive*"))
        self.assertEqual(len(notices), 1, self.said)
        message = notices[0].read_text()
        for part in (TASK, "don't know whether", "Check"):
            self.assertIn(part, message)

    def test_dialog_answered_before_restart(self):
        self.start("question")
        self.check_dialog_restart()
        task_dispatch.mark_inflight(self.marker.parent, TASK, "0:previous")
        before = self.got()
        self.deliver()
        self.assertEqual(self.got()[len(before):].count(b"\r"), 1, self.said)

    def check_dialog_restart(self):
        self.deliver()
        self.assertIn("not known whether it arrived", self.said)
        self.assert_guarded()
        self.tmux("send-keys", "-l", "y")
        self.wait_ready()
        before = self.got()
        self.deliver()
        self.assertEqual(self.got(), before)
        self.assertTrue(self.marker.exists())

    def test_rejects_a_draft_missing_box_or_cursor_elsewhere(self):
        for mode in ("draft", "missing", "away"):
            with self.subTest(mode=mode):
                self.start(mode)
                self.deliver()
                self.assertEqual(self.got(), b"", self.said)

    def test_no_cleanup_under_a_dialog_waiting_for_an_empty_box(self):
        self.start("waiting")
        self.deliver()
        self.assertEqual(self.got(), b"", self.said)
        self.assertIn("a dialog waits", self.said)

    def test_dialog_below_after_typing(self):
        self.start("notice")
        self.deliver()
        self.assertTrue(self.got(), self.said)
        self.assertNotIn(b"\r", self.got())
        self.assertFalse(self.marker.exists())
        self.assertIn("--look-again", self.calls()[0])

    def test_a_stop_while_typing_leaves_nothing_in_the_box(self):
        self.start()
        self.env["SUTANDO_NOTIFIER_STOP_FILE"] = str(self.top / "stop-file")
        (self.top / "stop").write_text("asked")
        self.deliver()
        typed = self.got().rstrip(b"\x7f")
        self.assertGreater(len(typed), WIDTH, self.said)
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)
        self.assertIn("is being stopped", self.said)
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.marker.parent.with_name(self.marker.parent.name + "-staged") / TASK).exists())
        # The next notifier starts from an empty box and sends the line once.
        (self.top / "stop").unlink()
        (self.top / "stop-file").unlink()
        before = self.got()
        self.assertEqual(self.deliver(), 0, self.said)
        sent = self.got()[len(before):]
        self.assertTrue(sent.startswith(typed), self.said)
        self.assertEqual((sent[-1:], sent.count(b"\r"), sent.count(b"\x7f")), (b"\r", 1, 0), self.said)

    def test_a_stop_takes_back_a_line_left_by_a_refused_enter(self):
        self.start()
        (self.top / "refuse").write_text("75")
        self.deliver()
        typed = self.got()
        (self.top / "refuse").unlink()
        self.env["SUTANDO_NOTIFIER_STOP_FILE"] = str(self.top / "stop-file")
        (self.top / "stop-file").touch()
        self.deliver()
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)
        self.deliver()
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)

    def test_a_stop_after_a_refused_enter_takes_the_line_back(self, started=False):
        started or self.start()
        (self.top / "refuse").write_text("75")
        source = self.notifier.read_text()
        # The stop comes once the delivery is over and the keyboard is free again.
        self.notifier.write_text(source.replace('if [ "${1:-}" = "--event" ]; then',
            f'if [ "${{1:-}}" = "--event" ]; then\n  trap \'touch "{self.top}/stop-file"; cleanup_notifier\' EXIT'))
        self.env["SUTANDO_NOTIFIER_STOP_FILE"] = str(self.top / "stop-file")
        self.deliver()
        typed = self.got().rstrip(b"\x7f")
        self.assertGreater(len(typed), WIDTH, self.said)
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)

    def test_a_line_left_in_a_low_window_is_taken_back_too(self):
        self.start("low")
        self.tmux("resize-window", "-y", "3")
        self.test_a_stop_after_a_refused_enter_takes_the_line_back(started=True)
        self.assertEqual(self.tmux("display-message", "-p", "#{window_height}").strip(), "3")

    def test_a_line_drawn_only_after_the_stop_is_taken_back(self):
        self.start("late")
        self.env.update(SUTANDO_NOTIFIER_STOP_FILE=str(self.top / "stop-file"), SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT="5")
        (self.top / "stop").write_text("asked")
        self.deliver()
        typed = self.got().rstrip(b"\x7f")
        self.assertTrue(typed, self.said)
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)

    def test_a_task_answered_while_this_one_waited_is_not_sent_again(self):
        self.start()
        source = self.notifier.read_text()
        done = f'touch_result() {{ echo done > "{self.ws}/results/{TASK}"; }}\n'
        at = "notifier_pane \"$3\"" if self.runtime == "codex" else "notifier_pane \"$TARGET\" \"$incarnation\" && notifier_may_submit \"$filename\" \"$incarnation\" || return 1"
        self.assertEqual(source.count(at), 1)
        self.notifier.write_text(source.replace("WINDOWS=\"\"\n", done + "WINDOWS=\"\"\n", 1).replace(at, "touch_result; " + at))
        self.deliver()
        self.assertEqual(self.got(), b"", self.said)

    def test_a_line_whose_task_was_answered_elsewhere_is_taken_back(self):
        self.start()
        (self.top / "refuse").write_text("75")
        source = self.notifier.read_text()
        at = '  submit_task "$2"'
        self.assertEqual(source.count(at), 1)
        self.notifier.write_text(source.replace(at, f'  submit_task "$2" || true\n  echo done > "{self.ws}/results/$2"\n{at}'))
        self.deliver()
        typed = self.got().rstrip(b"\x7f")
        self.assertGreater(len(typed), WIDTH, self.said)
        self.assertEqual(self.got(), typed + b"\x7f" * len(typed), self.said)
        self.assertIn("its task has its result", self.said)

    def test_a_keyboard_that_is_taken_costs_only_a_retry(self):
        import fcntl        # not on Windows, where these are skipped
        self.start()
        self.env["SUTANDO_NOTIFIER_LINE_WAIT"] = "0"
        with open(f"{self.sock}.line-{SEAT}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.deliver()
        self.assertEqual(self.got(), b"")
        self.assertIn("another sender has the composer", self.said)
        self.assertNotIn("unbound", self.said)

    def test_a_signal_alone_lets_the_line_go_out(self):
        self.start()
        (self.top / "stop").write_text("")
        self.assertEqual(self.deliver(), 0, self.said)
        self.assertEqual(self.got().count(b"\r"), 1, self.said)
        self.assertTrue(self.got().endswith(b"\r"), self.said)

    def test_refused_enter_resumes_only_the_staged_prompt(self, started=False):
        started or self.start()
        (self.top / "refuse").write_text("75")
        self.deliver()
        self.assertIn("Enter withheld", self.said)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(b"\r", self.got())
        proof = self.marker.parent.with_name(self.marker.parent.name + "-staged") / TASK
        self.assertTrue(proof.exists(), self.said)
        before = self.got()
        incarnation, digest = proof.read_text().splitlines()[:2]
        self.assertEqual(digest, hashlib.sha256(before).hexdigest())
        self.assertFalse(task_dispatch.prompt_marker("staged-match", self.marker.parent, TASK, "another", before.decode()))
        self.assertFalse(task_dispatch.prompt_marker("staged-match", self.marker.parent, TASK, incarnation, "different"))
        if self.runtime == "claude":
            partial = self.ws / "state/task-notifier-partial-paste" / TASK
            task_dispatch.mark_partial_paste(partial.parent, TASK, incarnation)
            proof.unlink()
        (self.top / "refuse").unlink()
        self.deliver()
        self.assertEqual(self.got(), before + b"\r", self.said)
        self.assertFalse(proof.exists())
        self.assertIn("--look-again", self.calls()[-1])
        if self.runtime == "claude":
            self.assertFalse(partial.exists())

    def test_only_windows_stops_after_one_enter(self):
        self.start("hang", windows=False)
        self.deliver()
        keys = [c[c.index("--") + 1:] for c in self.calls()]
        self.assertEqual(keys[-2:], [["C-m"], ["C-m"]], self.said)
        self.assertTrue(all(k[:2] == ["-l", "--"] for k in keys[:-2]))
        self.assertNotIn("--look-again", sum(self.calls(), []))
        self.assertTrue(self.got().endswith(b"\r\r"), self.said)
