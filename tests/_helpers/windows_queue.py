"""The Codex notifier's queue on Windows while a line it typed, but could not send, stands in the input box."""
import os
import re
import time

from _helpers.windows_delivery import TASK, Delivery
from delivery import codex_pickup

URGENT = "task-u.txt"


class Steps:
    """Runs the shipped queue functions in one notifier process, step by step; `worker` takes the other path."""
    runtime = "codex"
    worker = batch = False
    start, tmux, wait_ready, sign_in = Delivery.start, Delivery.tmux, Delivery.wait_ready, Delivery.sign_in
    deliver, got = Delivery.deliver, Delivery.got

    def begin(self, mode="normal"):
        self.start(mode, tracked=True)
        self.env.update(SUTANDO_NOTIFIER_BATCH="1" if self.batch else "0", SUTANDO_NOTIFIER_COMPOSER_READY_TIMEOUT="0")
        (self.ws / "tasks" / URGENT).write_text("task: now\n")
        if self.worker:
            inbox = self.ws / "deliveries/w"
            inbox.mkdir(parents=True)
            (self.top / "writer.py").write_text("")
            self.env.update(SUTANDO_INSTANCE_ID="w", SUTANDO_TASKS_DIR=str(inbox),
                            SUTANDO_POOL_DELIVERY_SCRIPT=str(self.top / "writer.py"))
            self.marker = codex_pickup.inflight_dir(self.ws, "w") / TASK
        self.staged = self.marker.parent.with_name(self.marker.parent.name + "-staged")
        source = self.notifier.read_text()
        head, rest = source.split('event_dir="$(mktemp -d', 1)
        body = rest.split("watcher_pid=$!\n", 1)[1].split("# `read || rc=$?`, NOT", 1)[0]
        self.notifier.write_text(head + f'''
event_dir="{self.top}/events"; queue_dir="$event_dir/queue"; PAYLOAD_DIR="$event_dir/payload"
mkdir -p "$queue_dir" "$PAYLOAD_DIR"; watcher_pid=""
{body}
trap - EXIT
put() {{ printf '%s' "$2" > "$queue_dir/$1"; printf '%s' "{self.ws}/tasks/$1" > "$PAYLOAD_DIR/$1"; }}
turn() {{ process_announced_queue; }}
answered() {{ echo done > "{self.ws}/results/$1"; }}
refuse() {{ printf 75 > "{self.top}/refuse"; }}
allow() {{ rm "{self.top}/refuse"; }}
for step in "$@"; do eval "$step"; done
''')

    def sent(self):
        """Every text the box took with Enter; `taken out` for one that went out again."""
        out, line = [], ""
        for char in self.got().decode():
            if char == "\x7f":
                line = line[:-1]
                if not line:
                    out.append("taken out")
            elif char == "\r":
                out.append(re.match(r"Sutando task ready: (\S+)\.", line).group(1))
                line = ""
            else:
                line += char
        return out + (["in the box"] if line else [])

    def stuck(self, *more):
        """A normal line whose Enter was refused, with an urgent task behind it."""
        self.deliver("refuse", f"put {TASK} normal", "turn", f"put {URGENT} urgent", *more)


class Queue(Steps):
    """The cases that hold for both programs."""

    def test_the_unsent_line_goes_before_an_urgent_task(self):
        self.begin()
        self.stuck("allow", "turn", f"answered {TASK}", "turn")
        self.assertEqual(self.sent(), [TASK, URGENT], self.said)
        self.assertEqual(list(self.staged.iterdir()), [])

    def test_a_restarted_notifier_sends_it_too(self):
        self.begin()
        self.stuck()
        self.assertEqual(self.sent(), ["in the box"])
        self.deliver("allow", "turn", f"answered {TASK}", "turn")
        self.assertEqual(self.sent(), [TASK, URGENT], self.said)

    def test_the_log_says_once_why_it_cannot_go(self):
        self.begin()
        self.stuck("turn", "turn", "turn")
        self.assertEqual(self.sent(), ["in the box"], self.said)
        said = f"the typed line of {TASK} was not sent, and nothing else is typed until the input box is empty: "
        self.assertEqual(self.said.count(said + "another sender or a person has the keyboard\n"), 1, self.said)

    def test_the_log_has_a_reason_for_every_refusal(self):
        self.begin()
        self.stuck("allow", 'eval "real_$(declare -f notifier_send_keys)"', 'eval "real_$(declare -f notifier_prompt_marker)"',
                   "send_tracked_keys() { return $code; }", "notifier_send_keys() { return $code; }", "code=124", "turn", "code=2", "turn",
                   'notifier_prompt_marker() { [ "$1" != begin-enter ] && real_notifier_prompt_marker "$@"; }', "turn",
                   "notifier_enter() { return 1; }", "turn")
        for why in ("tmux did not answer in time", "the key was refused (exit code 2)", "its record could not be written",
                    "the screen allowed it, but a later check did not"):
            self.assertIn(f"until the input box is empty: {why}\n", self.said)
        self.assertEqual(self.sent(), ["in the box"], self.said)

    def finished(self, restart):
        """However the task is finished, its typed line goes out of the box and the urgent task goes."""
        for gone in (f"answered {TASK}", f'rm "{{ws}}/tasks/{TASK}"', f'rm "$queue_dir/{TASK}"'):
            with self.subTest(gone=gone):
                self.begin()
                steps = ("allow", gone.format(ws=self.ws), "turn", "turn")
                if restart:
                    self.stuck()
                    self.deliver(*steps)
                else:
                    self.stuck(*steps)
                self.assertEqual(self.sent(), ["taken out", URGENT], self.said)

    def test_a_finished_task_takes_its_line_along(self):
        self.finished(restart=False)

    def test_a_finished_task_takes_its_line_along_after_a_restart(self):
        self.finished(restart=True)

    def test_a_line_that_cannot_be_taken_out_yet_is_taken_out_later(self):
        self.begin()
        self.stuck()
        old = self.staged / "task-old.txt"        # left by an earlier Codex
        old.write_text("1:before\n" + "0" * 64 + "\n\nits line")
        # One try fails, as it does under a dialog; then another notifier comes.
        self.deliver("allow", "erase_text() { WHY=dialog; return 1; }", f'rm "{self.ws}/tasks/{TASK}"', "turn", "turn", "turn")
        self.assertEqual(self.sent(), ["in the box"], self.said)
        self.assertEqual(self.said.count("may still be in the input box: dialog"), 1, self.said)
        self.deliver("turn", "turn")
        self.assertEqual(self.sent(), ["taken out", URGENT], self.said)
        self.assertTrue(old.exists())

    def test_a_line_waits_while_another_program_is_in_the_window(self):
        self.begin()
        self.stuck("allow", "real=$(declare -f pane_incarnation)",
                   """pane_incarnation() { echo "$(tmux -S "$TMUX_SOCKET" display-message -p -t "$1" '#{pane_pid}'):another"; }""", "line_recall",
                   'echo "box:[$IN_BOX]" >&2', 'eval "$real"', "turn", f"answered {TASK}", "turn")
        self.assertIn("box:[]", self.said)
        self.assertEqual(self.sent(), [TASK, URGENT], self.said)

    def test_a_folder_that_cannot_be_listed_is_named_in_the_log(self):
        if os.geteuid() == 0:
            self.skipTest("root lists it all the same")
        self.begin()
        self.stuck()
        self.staged.chmod(0)
        try:
            self.deliver("allow", "turn", "turn")
        finally:
            self.staged.chmod(0o700)
        self.assertEqual(self.said.count("the record of a typed line can't be read"), 1, self.said)
        self.assertEqual(self.sent(), ["in the box"], self.said)

    def test_a_record_that_cannot_be_read_is_named_in_the_log_once(self):
        self.begin()
        self.stuck()
        record = self.staged / TASK
        text = record.read_bytes()
        record.unlink()
        record.mkdir()
        self.deliver("allow", "turn", "turn")
        self.assertEqual(self.said.count("the record of a typed line can't be read"), 1, self.said)
        self.assertEqual(self.sent(), ["in the box"], self.said)
        record.rmdir()
        record.write_bytes(text)
        self.deliver("turn", f"answered {TASK}", "turn")
        self.assertEqual(self.sent(), [TASK, URGENT], self.said)

    def test_a_result_that_comes_before_the_restarted_notifier_looks(self):
        self.begin()
        self.stuck()
        self.deliver("allow", f"answered {TASK}", 'rm "$queue_dir"/*', f"enqueue_announced_task {TASK}",
                     f"put {URGENT} urgent", "turn", "turn")
        self.assertEqual(self.sent(), ["taken out", URGENT], self.said)

    def test_a_record_without_its_line_keeps_nobody_waiting(self):
        self.begin()
        self.stuck()
        typed = self.got().decode()
        self.tmux("send-keys", "-N", str(len(typed)), "BSpace")
        time.sleep(.3)
        self.deliver("allow", "turn", f"answered {URGENT}", "turn")
        self.assertEqual(self.sent(), ["taken out", URGENT, TASK], self.said)

    def test_a_persons_text_behind_it_gets_no_key(self):
        self.begin()
        self.stuck()
        self.tmux("send-keys", "-l", " and mine")
        time.sleep(.3)
        before = self.got()
        self.deliver("allow", "turn", "turn", f"answered {TASK}", "turn")
        self.assertEqual(self.got(), before, self.said)
        self.assertIn("was not sent", self.said)
