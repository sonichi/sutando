#!/usr/bin/env python3
"""On Windows a line that the Claude notifier typed only in part goes first too, and no record outlives its line."""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.windows_delivery import TASK, TMUX, DeliverySuite, task_dispatch  # noqa: E402
from _helpers.windows_queue import URGENT, Steps  # noqa: E402


@unittest.skipUnless(TMUX, "needs a real tmux")
class HalfTyped(Steps, unittest.TestCase):
    runtime = "claude"

    def begin(self, mode="normal"):
        super().begin(mode)
        self.partial = self.ws / "state/task-notifier-partial-paste"

    def half(self, restart, *more):
        """Only the first chunk of a normal line got into the box, and an urgent task is behind it."""
        self.begin()
        stop = self.top / "stop-chunk"
        steps = (f'touch "{stop}"', f"put {TASK} normal", "turn", f"put {URGENT} urgent", "turn")
        if restart:
            self.deliver(*steps)
            self.assertEqual(self.sent(), ["in the box"], self.said)
            steps = ()
        self.deliver(*steps, f'rm "{stop}"', *more)

    def test_a_half_typed_line_goes_before_an_urgent_task(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.half(restart, "turn", f"answered {TASK}", "turn")
                self.assertEqual(self.sent(), [TASK, URGENT], self.said)

    def test_a_half_typed_line_of_a_finished_task_is_taken_out(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.half(restart, f"answered {TASK}", "turn", "turn")
                self.assertEqual(self.sent(), ["taken out", URGENT], self.said)

    def test_a_persons_text_behind_a_half_typed_line_gets_no_key(self):
        self.half(True)
        self.tmux("send-keys", "-l", " and mine")
        time.sleep(.3)
        before = self.got()
        self.deliver("turn", "turn", f"answered {TASK}", "turn")
        self.assertEqual(self.got(), before, self.said)

    def killed(self, moment, chunk):
        """A notifier that is killed hard just before or just after it typed this chunk, with an urgent task behind it."""
        self.begin()
        kill = '[ "$typing" != 1 ] || [ "$count" != {} ] || kill -9 $$'.format(chunk)
        sender = ('send_keys_now() { local typing=0 rc; case " $* " in *" -l "*) typing=1; count=$((count + 1)) ;; esac; '
                  + (kill + "; " if moment == "before" else "") + 'real_notifier_send_keys "$@"; rc=$?; '
                  + (kill + "; " if moment == "after" else "") + "return $rc; }")
        self.deliver('eval "real_$(declare -f notifier_send_keys)"', sender, "count=0", "KEY_SENDER=send_keys_now",
                     f"put {TASK} normal", "turn", ends=(-9,))
        # What was typed can still be on its way into the box.
        time.sleep(.3)

    MOMENTS = [(moment, chunk) for chunk in (1, 2) for moment in ("before", "after")]

    def test_a_hard_kill_while_typing_loses_no_task(self):
        for moment, chunk in self.MOMENTS:
            with self.subTest(moment=moment, chunk=chunk):
                self.killed(moment, chunk)
                empty = (moment, chunk) == ("before", 1)
                self.assertEqual(self.sent(), [] if empty else ["in the box"], self.said)
                self.deliver(f"put {TASK} normal", f"put {URGENT} urgent", "turn", f"answered {URGENT if empty else TASK}", "turn")
                self.assertEqual(self.sent(), [URGENT, TASK] if empty else [TASK, URGENT], self.said)
                self.assertEqual(list(self.partial.iterdir()), [], self.said)

    def test_a_hard_kill_while_typing_leaves_no_line_of_a_finished_task(self):
        for moment, chunk in self.MOMENTS[1:]:
            with self.subTest(moment=moment, chunk=chunk):
                self.killed(moment, chunk)
                self.deliver(f"answered {TASK}", f"put {URGENT} urgent", "turn", "turn")
                self.assertEqual(self.sent(), ["taken out", URGENT], self.said)

    def test_after_a_hard_kill_a_person_s_text_gets_no_key(self):
        for moment, chunk in self.MOMENTS[1:]:
            with self.subTest(moment=moment, chunk=chunk):
                self.killed(moment, chunk)
                self.tmux("send-keys", "-l", "x")
                time.sleep(.3)
                before = self.got()
                self.deliver(f"put {TASK} normal", "turn", f"answered {TASK}", "turn")
                self.assertEqual(self.got(), before, self.said)

    def test_a_refused_second_try_keeps_the_record_of_the_first(self):
        for known in (None, "", "what landed"):
            with self.subTest(known=known):
                self.begin()
                if known is not None:
                    pid = self.tmux("display-message", "-p", "#{pane_pid}").strip()
                    task_dispatch.mark_partial_paste(self.partial, TASK, pid, known)
                    os.utime(self.partial / TASK, (1000, 1000))
                self.deliver("key_when() { WHY=changed; return 1; }", f"put {TASK} normal", "turn")
                left = [p.read_text().partition("\n")[2] for p in self.partial.iterdir()]
                self.assertEqual(left, [] if known is None else [known], self.said)
                if known is not None:        # the newest record names the line in the box
                    self.assertEqual((self.partial / TASK).stat().st_mtime, 1000)

    def test_a_last_chunk_that_is_drawn_late_is_taken_out_too(self):
        self.killed("after", 2)
        # The first look still shows the box without that chunk.
        late = ('real=$(declare -f look)', 'look() { if [ -z "${seen:-}" ]; then seen=1; SEEN=other; return 1; fi; eval "$real"; look "$@"; }')
        self.deliver(f"answered {TASK}", 'rm "$queue_dir"/*', "line_recall", *late, "UNWANTED=test", "line_settle", f"put {URGENT} urgent", "turn")
        self.assertEqual(self.sent(), ["taken out", URGENT], self.said)

    TYPE_ON = (f'type_on() {{ TARGET="$(core_target)"; incarnation="$(pane_incarnation "$TARGET")"; notifier_pane "$TARGET" "$incarnation"; '
               f'DRAW_S="${{wait_s:-5}}"; type_prompt "$(task_prompt {TASK})" {TASK} 256 || echo "rc $?" >&2; }}', "type_on")

    def test_a_chunk_that_is_drawn_late_is_not_typed_twice(self):
        self.killed("after", 2)
        record = (self.partial / TASK).read_text()
        # The screen shows the box without that chunk until the new notifier asks for it a second time.
        late = (f'noted="$(tail -n +2 "{self.partial}/{TASK}")"', 'real=$(declare -f look)',
                'look() { [ "$1" != "$noted" ] || looks=$((looks + 1)); if [ "$1" = "$noted" ] && [ "$looks" -lt 2 ]; then '
                'SEEN=other; return 1; fi; eval "$real"; look "$@"; }', "looks=0")
        self.deliver(*late, *self.TYPE_ON)
        self.assertIn("rc 2\n", self.said)
        self.assertEqual((self.partial / TASK).read_text(), record, self.said)
        self.deliver(f"put {TASK} normal", "turn")
        self.assertEqual(self.sent(), [TASK], self.said)

    def test_a_chunk_drawn_only_at_its_second_key_keeps_its_record(self):
        self.killed("after", 2)
        record = (self.partial / TASK).read_text()
        self.deliver("key_when() { WHY=changed; return 1; }", "look() { SEEN=other; return 1; }", "wait_s=0", *self.TYPE_ON)
        self.assertIn("rc 2\n", self.said)
        self.assertEqual((self.partial / TASK).read_text(), record, self.said)

    def test_a_whole_line_without_its_last_part_is_a_person_s(self):
        self.begin()
        self.stuck()
        line = self.got().decode()
        self.tmux("send-keys", "-N", str(len(line) - 256), "BSpace")
        time.sleep(.3)
        before = self.got()
        self.deliver("allow", f"answered {TASK}", 'rm "$queue_dir"/*', "turn")
        self.assertEqual(self.got(), before, self.said)

    def test_the_text_before_the_last_chunk_has_no_space_at_its_end(self):
        self.begin()
        self.deliver('PASTE_CHUNK=4; for t in "abc def" "abcdef" "abc" "ab"; do echo "[$(text_before_last_chunk "$t")]" >&2; done')
        self.assertTrue(self.said.endswith("[abc]\n[abcd]\n[]\n[]\n"), self.said)

    def erase(self):
        """A person clears the box."""
        line = self.got().decode().rpartition("\r")[2]
        self.tmux("send-keys", "-N", str(len(line)), "BSpace")
        time.sleep(.3)

    def test_a_record_whose_text_is_gone_erases_no_later_text(self):
        self.half(True)
        text = self.got().decode()
        self.erase()
        self.deliver(f'rm "{self.ws}/tasks/{TASK}"', 'rm "$queue_dir"/*', "turn")
        self.assertEqual(list(self.partial.iterdir()), [], self.said)
        self.tmux("send-keys", "-l", text)        # the same words, now a person's own
        time.sleep(.3)
        before = self.got()
        self.deliver("turn", "turn")
        self.assertEqual(self.got(), before, self.said)

    def test_an_old_core_s_whole_line_does_not_pass_a_part_off_as_whole(self):
        self.half(True)
        task_dispatch.prompt_marker("staged-mark", self.marker.parent, TASK, "1", "a line of the core before")
        self.deliver("turn", f"answered {TASK}", "turn")
        self.assertEqual(self.sent(), [TASK, URGENT], self.said)
        line = self.got().decode().split("\r")[0]
        self.assertTrue(line.endswith('/tasks"'), line)

    def test_another_worker_s_half_typed_line_keeps_its_record(self):
        self.begin()
        task_dispatch.mark_partial_paste(self.partial, "task-other.txt", "1", "its first part")
        self.deliver(f"put {URGENT} urgent", "turn")
        self.assertEqual(self.sent(), [URGENT], self.said)
        self.assertTrue((self.partial / "task-other.txt").exists())

    def test_a_half_typed_line_goes_before_an_older_whole_one_that_was_erased(self):
        self.begin()
        self.stuck()
        self.erase()
        stop = self.top / "stop-chunk"
        # The second chunk is refused, and no later one is tried.
        self.deliver("allow", 'eval "typed_$(declare -f key_when)"', f'key_when() {{ typed_key_when "$@" && touch "{stop}"; }}',
                     f'deliver_prompt {URGENT} "$(task_prompt {URGENT})" || true', f'rm "{stop}"')
        self.assertEqual(self.sent(), ["taken out", "in the box"], self.said)
        self.deliver("turn", f"answered {URGENT}", "turn")
        self.assertEqual(self.sent(), ["taken out", URGENT, TASK], self.said)

    ONCE = ('real=$(declare -f look)',
            'look() { if [ -z "${seen:-}" ]; then seen=1; SEEN=empty; return 1; fi; eval "$real"; look "$@"; }')

    def test_a_box_that_is_empty_for_one_look_is_erased_all_the_same(self):
        self.half(True)
        self.deliver("line_recall", *self.ONCE, "DRAW_S=0", 'erase_text "$IN_BOX"; echo "rc $?" >&2')
        self.assertIn("rc ", self.said)
        self.assertEqual(self.sent(), ["taken out"], self.said)

    def test_a_box_that_is_empty_for_one_look_keeps_the_record(self):
        self.half(True)
        self.deliver('rm "$queue_dir"/*', *self.ONCE, "line_without_task", f"put {TASK} normal", "turn")
        self.assertEqual(self.sent(), [TASK], self.said)

    def test_a_nudge_that_was_not_sent_leaves_the_box_empty(self):
        self.begin()
        (self.top / "refuse").write_text("75")
        self.assertEqual(self.deliver("--nudge"), 1)
        self.assertEqual(self.sent(), ["taken out"], self.said)
        self.assertFalse(self.staged.exists() and list(self.staged.iterdir()))


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(HalfTyped))


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
