#!/usr/bin/env python3
"""Only our own word is taken out of an input box, and nothing a person types there is lost or sent, on a real tmux server.

Run: python3 tests/tmux-send-line-own-word.test.py
"""
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, SENDER, OnTmux  # noqa: E402


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class OwnWord(OnTmux):
    def test_clear_own_removes_exactly_the_word_and_nothing_else(self):
        for draft, rc, left in (("continue", 0, ""), ("continue and more", 5, "continue and more"), ("contin", 5, "contin")):
            with self.subTest(draft=draft):
                self.pane(draft=draft)
                self.assertEqual(self.send("--clear-own"), rc, self.said)
                self.assertEqual((self.box(), self.got("enters")), (left, ""))

    def test_running_helpers_whose_clocks_tick_do_not_keep_our_word_in_the_box(self):
        for more, ignore, sent in (({}, 99, (10, "", "xxx")), ({"moves": True}, 1, (0, "continue\n", "xx"))):
            with self.subTest(more):
                self.pane(draft="continue", helpers=True, **more)
                self.assertEqual(self.send("--clear-own"), 0, self.said)
                self.assertEqual((self.box(), self.got("enters")), ("", ""))
                self.pane(ignore=ignore, helpers=True, **more)      # an Enter not taken is seen as that
                self.assertEqual((self.send(), self.got(), self.got("enters")), sent, self.said)
                self.assertEqual(self.box(), "")

    def test_the_banner_of_a_limit_it_waits_out_does_not_keep_our_word_in_the_box_either(self):
        self.pane(draft="continue", below="banner", helpers=True)
        self.until(lambda: "Continuing automatically" in self.screen())
        self.assertEqual((self.send("--clear-own"), self.box()), (0, ""), self.said)

    def test_nothing_is_pressed_with_a_picker_below_or_other_text_in_the_box_and_it_says_why(self):
        def clear(pane, case):
            draft, more, why = case
            pane.pane(draft=draft, **{k: v for k, v in more.items() if k != "copy"})
            if more.get("copy"):
                subprocess.run(["tmux", "-S", pane.sock, "copy-mode", "-t", pane.SEAT], check=True)
            pane.assertEqual(pane.send("--clear-own"), 5)
            pane.assertIn(why, pane.said)
            pane.assertEqual((pane.box(), pane.got("enters")), (draft, ""))
        self.each(clear, (("continue", {"below": "picker"}, "a dialog stands below it"),
                          ("continue", {"below": "picker", "helpers": True}, "a dialog stands below it"),
                          ("continue the report", {"helpers": True}, "does not hold exactly 'continue'"),
                          ("Continue", {"helpers": True}, "does not hold exactly 'continue'"),
                          ("continue", {"copy": True}, "the pane is being scrolled")))

    def test_an_empty_box_is_done_at_once(self):
        self.pane()
        began = time.time()
        self.assertEqual(self.send("--clear-own"), 0, self.said)
        self.assertLess(time.time() - began, 5, "and is not looked at for ten seconds")

    def while_a_person_types(self, start, words="could you check"):
        """--clear-own while the session takes our word after all, `start(sender)` having let it, and a person then types
        `words` key by key into the box. The box once all is done."""
        self.pane(draft="continue", helpers=True)
        def tmux(*argv):
            subprocess.run(["tmux", "-S", self.sock, *argv], check=True, capture_output=True)
        sender = start(tmux)
        tmux("send-keys", "-t", self.SEAT, "Enter")
        for ch in words:
            tmux("send-keys", "-t", self.SEAT, "-l", ch)
            time.sleep(0.1)
        self.said = sender.communicate(timeout=60)[1]
        time.sleep(0.5)
        return self.box()

    def clearing(self):
        return subprocess.Popen(["bash", SENDER, self.SEAT, "continue", "--socket", self.sock, "--clear-own"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def test_a_person_who_types_behind_our_word_has_it_neither_sent_nor_removed(self):
        """Their letters come right after ours, before our first Enter, at different moments of the sender's looks."""
        def types(pane, delay):
            pane.pane(helpers=True)
            sender = subprocess.Popen(["bash", SENDER, pane.SEAT, "continue", "--socket", pane.sock, "--refuse-if-pending", "--require-stopped"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            pane.until(lambda: pane.box() == "continue")
            time.sleep(delay)
            for ch in " with the":
                subprocess.run(["tmux", "-S", pane.sock, "send-keys", "-t", pane.SEAT, "-l", ch], check=True)
                time.sleep(0.05)
            pane.said = sender.communicate(timeout=90)[1]
            if pane.got():          # our Enter was first: the word alone went, and their letters are their next line
                pane.assertEqual((pane.got(), sender.returncode, pane.box()), ("continue\n", 0, "with the"), pane.said)
            else:
                pane.assertEqual((sender.returncode, pane.box(), pane.got("enters")), (9, "continue with the", ""), pane.said)
                pane.assertIn("somebody types behind 'continue'", pane.said)
        self.each(types, (0.0, 0.1, 0.2, 0.4, 0.8, 1.2))

    def test_a_person_who_types_as_our_word_leaves_the_box_loses_no_letter(self):
        def after_a_failed_look(pane, tmux):       # the box could not be reached at first, so it is looked at again
            tmux("copy-mode", "-t", pane.SEAT)
            sender = pane.clearing()
            time.sleep(2)
            pane.assertIsNone(sender.poll())
            tmux("send-keys", "-t", pane.SEAT, "-X", "cancel")
            return sender

        def types(pane, delay):
            def later(tmux):
                sender = pane.clearing()
                time.sleep(delay)
                return sender
            start = later if delay is not None else lambda tmux: after_a_failed_look(pane, tmux)
            pane.assertEqual(pane.while_a_person_types(start), "could you check", pane.said)
            pane.assertIn(pane.got(), ("", "continue\n"))
        self.each(types, (None, 0.2, 0.4, 0.6, 0.8, 1.0))

    def held_at_key(self, nth, *flags, line="continue"):
        """The sender, stopped after its look, as its `nth` key is on the way to the server; it goes on at `<dir>/go`."""
        bin_ = self.dir / "bin"
        bin_.mkdir()
        (bin_ / "tmux").write_text(f"""#!/bin/bash
case " $* " in *" if-shell "*|*" send-keys "*) echo x >> {self.dir}/keys
  if [ "$(wc -l < {self.dir}/keys)" -eq {nth} ]; then touch {self.dir}/held; until [ -e {self.dir}/go ]; do sleep 0.05; done; fi ;; esac
exec {shutil.which("tmux")} "$@"
""")
        (bin_ / "tmux").chmod(0o755)
        sender = subprocess.Popen(["bash", SENDER, self.SEAT, line, "--socket", self.sock, *flags], text=True,
                                  env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.until((self.dir / "held").exists)
        return sender

    def person(self, words):
        """The session takes our word, and a person's `words` stand in the box."""
        for key in (("Enter",), ("-l", words)):
            subprocess.run(["tmux", "-S", self.sock, "send-keys", "-t", self.SEAT, *key], check=True)
        self.until(lambda: self.box() == words)

    def test_letters_that_end_where_our_word_ended_are_neither_removed_nor_sent(self):
        """As many letters as our word has: pane, process and cursor are then as they were at the sender's look."""
        def types(pane, case):
            nth, flags, draft, screen = case
            pane.pane(draft=draft, **{screen: True})
            sender = pane.held_at_key(nth, *flags)
            pane.person("could yo")
            (pane.dir / "go").touch()
            pane.said = sender.communicate(timeout=90)[1]
            time.sleep(0.5)
            pane.assertEqual((pane.box(), pane.got()), ("could yo", "continue\n"), pane.said)
        clear, send = (1, ("--clear-own",), "continue"), (2, ("--refuse-if-pending", "--require-stopped"), "")
        self.each(types, [(*key, screen) for key in (clear, send) for screen in ("helpers", "continued")])

    def test_the_same_for_every_line_that_is_sent(self):
        """A colon and a tilde, a command, a model's brackets, and a whole sentence with a path."""
        def types(pane, case):
            line, (nth, flags, draft) = case
            words = ("could you look at the oven and tell me " * 6)[:len(line) - 1] + "x"
            pane.pane(draft=draft and line)
            sender = pane.held_at_key(nth, *flags, line=line)
            pane.person(words)
            (pane.dir / "go").touch()
            pane.said = sender.communicate(timeout=90)[1]
            time.sleep(0.5)
            pane.assertEqual((pane.box(), pane.got()), (words, line + "\n"), pane.said)
        ways = (1, ("--clear-own",), True), (2, ("--refuse-if-pending",), "")
        self.each(types, [(line, way) for line in ("TASK_FILE: task-a~b~~2.txt", "/schedule-crons", "/model claude-opus-5-5[1m]",
                                                   "Read /home/me/some/where/tasks/task-0a1b2c3d4e5f.txt and complete that routed recovery task.")
                          for way in ways])

    def test_what_a_person_types_before_a_model_command_is_not_sent_with_it(self):
        """The sender has looked and is about to type; or its line stands there, and the person opens the menu with it."""
        def types(pane, nth):
            pane.pane()
            sender = pane.held_at_key(nth, "--refuse-if-pending", line="/model")
            if nth == 1:
                subprocess.run(["tmux", "-S", pane.sock, "send-keys", "-t", pane.SEAT, "-l", "delete all"], check=True)
                pane.until(lambda: pane.box() == "delete all")
            else:
                subprocess.run(["tmux", "-S", pane.sock, "send-keys", "-t", pane.SEAT, "Enter"], check=True)
                pane.until(lambda: "/model" not in pane.screen())
            (pane.dir / "go").touch()
            pane.said = sender.communicate(timeout=90)[1]
            time.sleep(0.5)
            if nth == 1:
                pane.assertEqual((pane.box(), pane.got(), sender.returncode), ("delete all", "", 5), pane.said)
            else:
                pane.assertEqual((pane.got(), pane.got("answered")), ("/model\n", ""), "no Enter for the menu: " + pane.said)
        self.each(types, (1, 2))

    def test_our_word_is_sent_and_removed_where_an_earlier_one_is_in_view(self):
        def alone(pane, case):
            flags, draft, taken = case
            pane.pane(draft=draft, continued=True)
            pane.assertEqual(sum(ln.strip() == "❯ continue" for ln in pane.screen().splitlines()), 2 if draft else 1)
            pane.assertEqual((pane.send(*flags), pane.box(), pane.got()), (0, "", taken), pane.said)
        self.each(alone, (((), "", "continue\n"), (("--clear-own",), "continue", "")))


if __name__ == "__main__":
    unittest.main()
