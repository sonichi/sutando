#!/usr/bin/env python3
"""The notifier past the gate: composer-block escalation, its notifications, and paste/submit
confirmation retries.

Split out of claude-task-notifier.test.py by behaviour (that file keeps the harness and
the smaller suites; claude-task-notifier-gate.test.py has the dispatch gate) so no single
CI file runs for minutes. Test names are unchanged.

Run: python3 tests/claude-task-notifier-submit.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path
import sys  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.process_group import popen_bound  # noqa: E402
from _helpers.macos_opt_in import macos_opt_in_env  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "claude_task_notifier_harness", Path(__file__).resolve().parent / "claude-task-notifier.test.py")
_h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h)
sys.path.insert(0, str(_h.REPO / "src"))
import outbox  # noqa: E402
import proactive_routing  # noqa: E402
import tmux_pane_keys  # noqa: E402
# Only the harness and its constants: the TestCase classes with tests stay
# collected from their own file.
FakeTmuxHarness = _h.FakeTmuxHarness
DRAFT_FOOTER = _h.DRAFT_FOOTER
RULE = "─" * 60
BOXED_DRAFT = f"{RULE}\n❯ owner draft\n{RULE}\n" + DRAFT_FOOTER.split("\n")[1]
IDLE_FOOTER = _h.IDLE_FOOTER
NOTIFIER = _h.NOTIFIER
REPO = _h.REPO


class EventDispatchTests(FakeTmuxHarness):
    """--event <filename>: block records, alerts, and staging/submit confirmation."""

    def run_event(self, filename, env_extra=None, timeout=60):
        # The alerts asserted here are the owner's opt-in (notifications.macos); default is off.
        env = {**macos_opt_in_env(self.tasks_dir.parent), **(env_extra or {})}
        return super().run_event(filename, env_extra=env, timeout=timeout)

    def test_a_persistent_draft_escalates_once_then_resets(self):
        # A silent retry loop behind a stale draft reads as a dead agent; the
        # owner, who alone can clear it, must be told exactly once per episode.
        calls = self.root / "osascript.calls"
        stub = self.bin / "osascript"
        stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{calls}"\n')
        stub.chmod(0o755)
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-e.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "3"}
        for attempt in range(1, 6):
            res = self.run_event("task-e.txt", env_extra=env)
            self.assertNotIn("No such file", res.stderr,
                             f"attempt {attempt}: a missing block record is the normal first case")
            fired = self._notifications(calls, 0 if attempt < 3 else 1)
            self.assertEqual(fired, 0 if attempt < 3 else 1,
                             f"attempt {attempt}: escalate at the 3rd refusal, never again")
        log = (self.logs_dir / "claude-task-notifier.log").read_text()
        self.assertEqual(log.count("delivery blocked:"), 1)
        counter = self._block_path()
        self.assertEqual(counter.read_text().split()[0], "5")
        # An empty composer ends the episode, so the next block escalates afresh.
        self.pane_file.write_text(IDLE_FOOTER + "\n")
        self.run_event("task-e.txt",
                       env_extra={**env, "SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "1"})
        self.assertFalse(counter.exists(), "an empty composer must reset the block count")

    def _owner_dm(self):
        """This workspace's connection has a verified owner and owner DM; what is queued for it."""
        ws = self.root / "workspace"
        (ws / "state" / "owner-routing.json").write_text(json.dumps(
            {"identity": "@agent:x", "owner": "@owner:x", "owner_dm": "!dm:x", "private": True}))
        return lambda: sorted((ws / "results").glob("proactive-owner-notice-*.txt"))

    def test_the_owner_hears_of_a_persistent_draft_in_the_dm_once(self):
        queued, ledger = self._owner_dm(), self.root / "workspace/state/owner-notices.json"
        self.pane_file.write_text(BOXED_DRAFT + "\n")
        self.write_task("task-e.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "2", "SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "1"}
        for attempt in range(1, 4):
            super().run_event("task-e.txt", env_extra=env)          # macOS notifications stay off, as by default
            self.assertEqual(len(queued()), int(attempt >= 2), attempt)
        said = queued()[0].read_text()
        self.assertEqual(said, "[dm-only]\nThere's text in my input box that wasn't sent, so a task is waiting. "
                               "Look at my window and send or clear it.\n")
        # It arrived: the bridge has taken the file and left its receipt. The entry is acknowledged, and nothing more goes.
        (entry,) = json.loads(ledger.read_text()).values()
        items = self.root / "workspace/results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME / outbox.ITEMS_DIR
        items.mkdir(parents=True)
        (items / "1.json").write_text(json.dumps({"item_id": entry["name"], "status": "DELIVERED", "destination": "!dm:x", "provider_ref": "$1"}))
        queued()[0].unlink()
        for _ in range(2):
            super().run_event("task-e.txt", env_extra=env)
            self.assertEqual((queued(), self._block_path().read_text().split()[3]), ([], "told"))
        self.assertEqual([e["state"] for e in json.loads(ledger.read_text()).values()], ["acked"])
        # The core restarts, twice, and the draft goes and another comes: this task has been told of.
        for pid in ("5151", "6161"):
            self.pane_pid_file.write_text(pid)
            super().run_event("task-e.txt", env_extra={**env, "SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1"})
            self.assertEqual((queued(), len(json.loads(ledger.read_text()))), ([], 1), pid)
            self._block_path().unlink()

    def test_a_restarted_core_does_not_queue_a_second_notice(self):
        queued = self._owner_dm()
        self.pane_file.write_text(BOXED_DRAFT + "\n")
        self.write_task("task-e.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1", "SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "1"}
        for pid in ("4242", "5151"):
            self.pane_pid_file.write_text(pid)
            super().run_event("task-e.txt", env_extra=env)
            self.assertEqual(len(queued()), 1, pid)
        # Another task behind the same draft is a notice of its own, and the first one is taken back.
        first = queued()
        self.write_task("task-f.txt")
        super().run_event("task-f.txt", env_extra=env)
        self.assertEqual(len(queued()), 1)
        self.assertNotEqual(queued(), first)

    def test_a_draft_of_several_rows_and_a_pasted_block_are_text(self):
        rows = {"several": "first line\n\n" + "".join(f"  row {n}\n" for n in range(9)) + "  last line", "pasted": "[Pasted text #1 +48 lines]"}
        for n, (what, typed) in enumerate(rows.items()):
            with self.subTest(what):
                queued = self._owner_dm()
                self.pane_file.write_text(BOXED_DRAFT.replace("owner draft", typed) + "\n")
                self.write_task(f"task-r{n}.txt")
                super().run_event(f"task-r{n}.txt", env_extra={"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1"})
                (said,) = queued()
                self.assertIn("There's text in my input box that wasn't sent", said.read_text())
                self.assertEqual(self.sendkeys_log_text(), "")
                said.unlink()
                (self.root / "workspace/state/owner-notices.json").unlink()

    def test_a_question_is_never_told_as_unsent_text(self):
        """Whoever sends such a "text" answers the question unseen. The first screen is a real capture."""
        long_list = "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n" + "".join(f"    file {n}\n" for n in range(20))
        for n, screen in enumerate(((REPO / "tests/fixtures/pane-claude-trust-question.txt").read_text(), long_list)):
            for worker, words in (("", "My window shows"), ("0123456789abcdef", "Worker 01234567's window shows")):
                with self.subTest(screen=n, worker=worker):
                    queued = self._owner_dm()
                    self.pane_file.write_text(screen)
                    self.write_task(f"task-q{n}.txt")
                    super().run_event(f"task-q{n}.txt", env_extra={"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1",
                                                                   **({"SUTANDO_INSTANCE_ID": worker} if worker else {})})
                    (said,) = queued()
                    self.assertEqual(said.read_text(), f"[dm-only]\n{words} a question or a menu, so a task is waiting. Have a look at it.\n")
                    self.assertEqual(self.sendkeys_log_text(), "", "no key goes to it")
                    said.unlink()
                    (self.root / "workspace/state/owner-notices.json").unlink()

    def test_a_notice_that_no_longer_holds_is_taken_back(self):
        queued = self._owner_dm()
        self.pane_file.write_text(BOXED_DRAFT + "\n")
        self.write_task("task-e.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1", "SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "1"}
        super().run_event("task-e.txt", env_extra={**env, "SUTANDO_INSTANCE_ID": "0123456789abcdef"})
        self.assertIn("There's text in worker 01234567's input box that wasn't sent", queued()[0].read_text())
        self.pane_file.write_text(IDLE_FOOTER + "\n")
        super().run_event("task-e.txt", env_extra={**env, "SUTANDO_INSTANCE_ID": "0123456789abcdef"})
        self.assertEqual(queued(), [])
        self.assertEqual(json.loads((self.root / "workspace/state/owner-notices.json").read_text()), {})

    def _block_path(self, env_extra=None):
        out = subprocess.run(
            ["python3", str(REPO / "src/util_paths.py"), "composer-block-path",
             str(self.root / "workspace" / "state")],
            env=self._env(env_extra), capture_output=True, text=True, check=True)
        return Path(out.stdout.strip())

    def test_block_counts_are_per_instance(self):
        # Pool workers share the core's workspace; one pane's draft must not
        # count toward, or reset, another pane's episode.
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-i.txt")
        envs = [{"SUTANDO_INSTANCE_ID": "w1", "SUTANDO_AGENT_ID": "@a:x"},
                {"SUTANDO_INSTANCE_ID": "w2", "SUTANDO_AGENT_ID": "@a:x"},
                {"SUTANDO_INSTANCE_ID": "w1", "SUTANDO_AGENT_ID": "@b:x"},
                {"SUTANDO_INSTANCE_ID": "w/1", "SUTANDO_AGENT_ID": "@a:x"}]
        paths = [self._block_path(e) for e in envs]
        self.assertEqual(len(set(paths)), len(envs), "each (actor, instance) needs its own record")
        state = self.root / "workspace" / "state"
        for env, path in zip(envs, paths):
            self.assertEqual(path.parent, state, "an instance id must not escape state/")
            self.run_event("task-i.txt", env_extra=env)
            self.assertEqual(path.read_text().split()[0], "1", env)
        self.assertFalse((state / "task-notifier-composer-block").exists())

    def test_an_unwritable_record_still_alerts_and_logs(self):
        calls = self._osascript_stub()
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-u.txt")
        self._block_path().mkdir(parents=True)
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "4"}
        res = self.run_event("task-u.txt", env_extra=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._notifications(calls, 1), 1,
                         "a count that cannot be kept must not silence the owner alert")
        log = (self.logs_dir / "claude-task-notifier.log").read_text()
        self.assertIn("could not persist composer-block count", log)

    def _incarnation(self, filename, env):
        self.run_event(filename, env_extra=env)
        return self._block_path().read_text().split()[1]

    def test_a_record_at_threshold_alerts_unless_already_alerted(self):
        calls = self._osascript_stub()
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-t.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "3"}
        inc = self._incarnation("task-t.txt", env)
        record = self._block_path()
        # A crash between persisting the count and alerting leaves n >= threshold unmarked.
        record.write_text(f"5 {inc} task-t.txt\n")
        self.run_event("task-t.txt", env_extra=env)
        self.assertEqual(self._notifications(calls, 1), 1)
        self.assertEqual(record.read_text().split(), ["6", inc, "task-t.txt", "alerted"])
        self.run_event("task-t.txt", env_extra=env)
        time.sleep(0.5)
        self.assertEqual(self._notifications(calls, 1), 1, "an alerted episode must not re-alert")

    def test_startup_survives_an_unremovable_block_record(self):
        # The startup reset is best-effort: under set -e a failed rm must not kill the notifier.
        self._block_path().mkdir(parents=True)
        proc = popen_bound(["/bin/bash", str(NOTIFIER)], env=self._env(), cwd=str(self.root),
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(3)
            self.assertIsNone(proc.poll(), proc.stderr.read() if proc.poll() is not None else "")
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)

    def _notifications(self, calls, expect):
        # The notification is backgrounded, so its stub may land just after the event returns.
        for _ in range(40):
            got = calls.read_text().count("display notification") if calls.exists() else 0
            if got >= expect:
                break
            time.sleep(0.05)
        return got

    def _osascript_stub(self, body=""):
        calls = self.root / "osascript.calls"
        stub = self.bin / "osascript"
        stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{calls}"\n{body}\n')
        stub.chmod(0o755)
        return calls

    def _block(self, filename, n, env):
        for _ in range(n):
            self.run_event(filename, env_extra=env)

    def test_a_new_episode_escalates_again_without_an_empty_read(self):
        # An episode can end with no empty-composer observation (the task is answered
        # another way, or the core restarts); the next one must still reach the owner.
        calls = self._osascript_stub()
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "2"}
        self.write_task("task-x.txt")
        self._block("task-x.txt", 3, env)
        self.assertEqual(self._notifications(calls, 1), 1)
        self.write_task("task-y.txt")
        self._block("task-y.txt", 2, env)
        self.assertEqual(self._notifications(calls, 2), 2, "a block on a different task is a new episode")
        self.pane_pid_file.write_text("5151")
        self._block("task-y.txt", 2, env)
        self.assertEqual(self._notifications(calls, 3), 3, "a restarted core is a new episode")

    def test_a_hung_notification_does_not_stall_delivery(self):
        # No clock: the notification, and the 2 s after which the notifier kills one, last until the notifier has ended.
        pidfile, go = self.root / "osascript.pid", self.root / "let-go"
        hold = f'while [ -d "{self.root}" ] && [ ! -e "{go}" ]; do /bin/sleep 0.05; done'
        calls = self._osascript_stub(f'echo $$ > "{pidfile}"\n{hold}')
        self.addCleanup(go.touch)
        (self.bin / "sleep").write_text(f'#!/bin/bash\n[ "$1" = 2 ] || exec /bin/sleep "$@"\n{hold}\n')
        (self.bin / "sleep").chmod(0o755)
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-h.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1"}
        result = self.run_event("task-h.txt", env_extra=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("delivery blocked:", (self.logs_dir / "claude-task-notifier.log").read_text())
        self._until(lambda: pidfile.exists() and pidfile.read_text().strip())
        self.assertEqual(self._notifications(calls, 1), 1)
        pid = int(pidfile.read_text())
        os.kill(pid, 0)     # it still hangs: the notifier did not wait for it to be killed either
        # It works in the temp dir: gone before that is removed.
        go.touch()
        self._until(lambda: not self._alive(pid))

    def _until(self, true, timeout=60):
        end = time.monotonic() + timeout
        while not true():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def test_a_notification_ignoring_term_is_killed(self):
        pidfile = self.root / "osascript.pid"
        calls = self._osascript_stub(f'trap "" TERM\necho $$ > "{pidfile}"\nexec sleep 30')
        self.pane_file.write_text(DRAFT_FOOTER + "\n")
        self.write_task("task-k2.txt")
        env = {"SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER": "1"}
        self.run_event("task-k2.txt", env_extra=env)
        self.assertEqual(self._notifications(calls, 1), 1)
        for _ in range(40):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            self.fail("an osascript that ignores TERM must still be killed")

    def test_ghost_text_suggestion_is_not_a_draft(self):
        # The CLI's suggested reply is dim ghost text in the EMPTY composer; a plain
        # capture shows it as typed, and every re-pick would stall on it.
        self.ghost_file.write_text("yes")
        self.write_task("task-g.txt")
        t = self.finish_on("task-g.txt", lambda log: "ENTER" in log)
        result = self.run_event("task-g.txt")
        t.join()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("composer not empty", result.stderr,
                         "ghost text must not read as an unsent draft")
        self.assertIn("TYPE", self.sendkeys_log_text(),
                      "the paste must proceed over ghost text")
        self.assertIn("ENTER", self.sendkeys_log_text(),
                      "the prompt must stage and submit once the ghost text is gone")

    def test_pane_change_after_enter_blocks_a_second_press(self):
        # After the first C-m, the pane changing to something other than
        # busy (e.g. the owner typing) must never get a second C-m.
        self.write_task("task-j.txt")
        self.owner_types_after_enter_flag.write_text("1")
        result = self.run_event("task-j.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sendkeys_log_text().count("ENTER"), 1,
                          "a pane that changed to something other than our own prompt "
                          "must not receive a second C-m")

    def test_dropped_paste_is_retyped(self):
        self.write_task("task-d.txt")
        self.swallow_flag.write_text("1")

        t = self.finish_on("task-d.txt", lambda log: "ENTER" in log)
        result = self.run_event("task-d.txt")
        t.join(timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        type_calls = self.sendkeys_log_text().count("TYPE Sutando task ready: task-d.txt")
        self.assertEqual(type_calls, 2,
                          "a paste that never staged must be retyped exactly once more")

    def test_owner_text_interleaved_with_our_paste_is_not_mistaken_for_staged(self):
        # Owner text alongside our marker used to satisfy a substring check.
        # Retyping never clears the composer, so a real mix can't self-heal.
        self.write_task("task-o.txt")
        self.interleaved_owner_flag.write_text("1")
        result = self.run_event("task-o.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.sendkeys_log_text()
        self.assertEqual(log.count("TYPE Sutando task ready: task-o.txt"), 1,
                          "the mix now occupies the composer; a retype would paste over owner text")
        self.assertNotIn("ENTER", log,
                          "Enter must never fire on a composer mixing our prompt with owner text")
        self.assertIn("composer not empty",
                      (self.logs_dir / "claude-task-notifier.log").read_text())

    def test_never_staged_returns_fast_instead_of_waiting_the_full_timeout(self):
        # Enter never sent -> give up, never wait for a result that can't ever appear. With a
        # completion timeout of 0 that wait logs its timeout on its first pass, on any machine.
        self.write_task("task-n.txt")
        self.swallow_always_flag.write_text("1")
        result = self.run_event("task-n.txt", env_extra={"SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "0"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ENTER", self.sendkeys_log_text(),
                          "Enter must never fire when staging never succeeded")
        log = (self.logs_dir / "claude-task-notifier.log").read_text()
        self.assertIn("task-n.txt never verifiably staged", log)
        self.assertNotIn("timed out waiting for result", log,
                         "a never-submitted prompt must not start the completion wait")

    def test_unconfirmed_submit_is_re_pressed(self):
        # A swallowed C-m leaves the prompt staged in the composer, so
        # deliver_prompt must re-press at least once after the confirm timeout.
        self.swallow_enter_flag.write_text("1")
        self.write_task("task-e.txt")

        t = self.finish_on("task-e.txt", lambda log: log.count("ENTER") >= 2)
        result = self.run_event("task-e.txt")
        t.join(timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(self.sendkeys_log_text().count("ENTER"), 2,
                                 "an unconfirmed submit must be re-pressed")

    def test_no_session_drops_without_hanging(self):
        self.session_flag.unlink()
        self.write_task("task-f.txt")
        result = self.run_event("task-f.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sendkeys_log_text(), "")

    def test_submit_confirms_when_the_prompt_leaves_the_composer(self):
        # The submitted text stays in scrollback; what confirms is the fresh
        # empty composer under it, not the pane going busy.
        self.write_task("task-h.txt")
        self.busy_after_enter_flag.write_text("1")
        t = self.finish_on("task-h.txt", lambda log: "ENTER" in log)
        result = self.run_event("task-h.txt")
        t.join(timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.sendkeys_log_text()
        self.assertEqual(log.count("ENTER"), 1,
                          "a prompt that left the composer is confirmed on the first attempt")
        self.assertIn("Sutando task ready: task-h.txt", self.pane_file.read_text(),
                       "the submitted text staying in scrollback is the exact case this pins")

    def test_the_line_is_owned_from_its_first_byte_to_its_enter(self):
        # A person takes the keyboard under this lock, so their Enter can never submit this prompt.
        lock, seen = tmux_pane_keys.line_lock_path(self.root / "fake.sock", "sutando-core-test"), self.root / "owned.log"
        fake = self.bin / "tmux"
        fake.write_text(fake.read_text().replace("#!/bin/bash\n", f"""#!/bin/bash
case "$*" in *send-keys*) "{sys.executable}" -c 'import fcntl, sys
f = open(sys.argv[1], "a")
try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); print("free")
except BlockingIOError: print("owned")' "{lock}" >> "{seen}";; esac
""", 1))
        self.write_task("task-own.txt")
        result = self.run_event("task-own.txt", timeout=30, env_extra={"SUTANDO_NOTIFIER_COMPLETION_TIMEOUT": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ENTER", self.sendkeys_log_text())
        self.assertEqual(set(seen.read_text().split()), {"owned"})
        with lock.open("ab") as line:
            self.assertTrue(tmux_pane_keys.wait_line(line.fileno(), 0), "given back while the task runs")

    def test_a_line_someone_else_owns_leaves_the_task_queued(self):
        self.write_task("task-held.txt")
        with tmux_pane_keys.line_lock_path(self.root / "fake.sock", "sutando-core-test").open("ab") as line:
            self.assertTrue(tmux_pane_keys.wait_line(line.fileno(), 0))
            result = self.run_event("task-held.txt", timeout=30, env_extra={"SUTANDO_NOTIFIER_LINE_WAIT": "0.2"})
        self.assertEqual((result.returncode, self.sendkeys_log_text()), (0, ""), result.stderr)
        self.assertIn("a person is taking it; not typing task-held.txt", result.stderr)

    def test_text_a_person_left_is_settled_even_while_the_pane_does_not_read_as_healthy(self):
        # Shell mode shows no idle footer, so waiting for a healthy pane first would hold the task for ever.
        asked = self.root / "asked.log"
        fake = self.bin / "tmux"
        fake.write_text(fake.read_text().replace("#!/bin/bash\n", f"""#!/bin/bash
case "$*" in *@sutando_typist*) echo x >> "{asked}";; esac
""", 1))
        self.pane_file.write_text("─" * 40 + "\n! ls\n" + "─" * 40 + "\n  ! for shell mode\n")
        self.write_task("task-left.txt")
        self.run_event("task-left.txt", timeout=30, env_extra={"SUTANDO_NOTIFIER_CORE_READY_TIMEOUT": "1"})
        self.assertTrue(asked.exists())
        self.assertEqual(self.sendkeys_log_text(), "")

    def test_a_novel_prompt_under_an_old_idle_footer_is_not_typed_into(self):
        # An unforeseen confirmation shares the window with a stale idle footer and
        # a blank bottom composer; the pane read alone must refuse.
        self.status_file.unlink()
        self.write_task("task-novel.txt")
        self.pane_file.write_text("\n".join([
            "❯", "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
            "Overwrite the existing config file?", "Enter to confirm · Esc to cancel", "❯", ""]))
        result = self.run_event("task-novel.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sendkeys_log_text(), "",
                         "a live prompt must never receive the task as its answer")


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
