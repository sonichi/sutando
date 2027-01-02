#!/usr/bin/env python3
"""A line longer than the window is wide, sent to a stand-in that wraps it as Claude Code and Codex do: between words, the
next rows indented by two, a word longer than a row cut. The sender must know its own line again, and only that one.

Run: python3 tests/tmux-send-line-long-line.test.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO / "src/delivery"), str(REPO / "tests")]
import pane_composer  # noqa: E402
import pane_gate as pg  # noqa: E402
from _helpers.codex_rows import IMPORT  # noqa: E402

TMUX = shutil.which("tmux") if os.name != "nt" else None
TASK = ("A new task has arrived: /Users/somebody/Library/Application Support/space.ag2.desktop/workspace/tasks/"
        "task-s_dspace~task-82fbdb65851f3cc807.txt please read it and answer it")
WIDTH = 80
# Each as the program itself drew it in a window of 80 columns.
CLAUDE_ROWS = ["A new task has arrived: /Users/somebody/Library/Application Support/space.ag",
               "2.desktop/workspace/tasks/task-s_dspace~task-82fbdb65851f3cc807.txt please", "read it and answer it"]
CODEX_ROWS = ["A new task has arrived: /Users/somebody/Library/Application Support/",
              "space.ag2.desktop/workspace/tasks/task-s_dspace~task-82fbdb65851f3cc807.txt", "please read it and answer it"]
RULE = "\u2500" * WIDTH


def claude(rows):
    return "\n".join(["hello", RULE, "\u276f\u00a0" + "\n  ".join(rows), RULE, "  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)"])


def codex(rows):
    return "\n".join(["hello", "\x1b[1m\u203a\x1b[0m " + "\n  ".join(rows), "", "  gpt-5 \u00b7 90% left \u00b7 /tmp"])


SCREENS = ((pg.CLAUDE, claude, CLAUDE_ROWS, 2), (pg.CODEX, codex, CODEX_ROWS, 1))


class ReadingAWrappedLine(unittest.TestCase):
    def ask(self, adapter, screen, line=TASK, cursor=None, width=WIDTH):
        return pg.may_key(screen, adapter, line, width, below="dialog", cursor=cursor)[0]

    def test_the_line_is_known_again_wherever_the_cursor_stands_in_it(self):
        for adapter, draw, rows, at in SCREENS:
            for row in range(at, at + 3):
                self.assertEqual(self.ask(adapter, draw(rows), cursor=(5, row)), "may", (draw.__name__, row))
            self.assertEqual(self.ask(adapter, draw(rows), cursor=(5, at + 3)), "away")
            self.assertEqual(self.ask(adapter, draw(rows), cursor=(5, at - 1)), "away")

    def test_another_line_is_never_taken_for_it(self):
        for adapter, draw, rows, _at in SCREENS:
            first = rows[0]
            for why, shown, want in (("a letter behind it", rows[:2] + [rows[2] + "x"], "more"),
                                     ("a row below it", rows + ["and mine"], "more"),
                                     ("a letter changed", [rows[0], "X" + rows[1][1:], rows[2]], "part"),
                                     ("not all of it yet", rows[:2], "part"),
                                     ("a break where the next word still fits", [first[:30], first[30:]] + rows[1:], "part")):
                self.assertEqual(self.ask(adapter, draw(shown)), want, (draw.__name__, why))

    def test_a_short_line_with_somebodys_row_below_it_is_more_than_ours(self):
        for adapter, draw, _rows, _at in SCREENS:
            self.assertEqual(self.ask(adapter, draw(["hello"]), "hello"), "may")
            self.assertEqual(self.ask(adapter, draw(["hello", "my own words"]), "hello"), "more")

    def test_the_cursor_may_stand_below_a_row_that_is_full(self):
        line = "x" * (WIDTH - 4)
        screen = codex([line]).replace("\n\n", "\n\n\n", 1)
        self.assertEqual(self.ask(pg.CODEX, screen, line, (2, 2)), "may")
        self.assertEqual(self.ask(pg.CODEX, screen, line, (2, 3)), "away")
        self.assertEqual(self.ask(pg.CODEX, codex(["short"]), "short", (2, 2)), "away")

    def test_wide_letters_count_for_two(self):
        name = "\u4efb\u52a1" * 30
        for (adapter, draw, _rows, _at), first in zip(SCREENS, (35, 36)):
            rows = ["new: " + name[:first], name[first:]]
            self.assertEqual(self.ask(adapter, draw(rows), "new: " + name), "may", draw.__name__)
        line = "\u8bfb /Users/somebody/\u6587\u4ef6\u5939 \u4e00/\u4efb\u52a1-\u540d\u5b57.txt and then"
        for adapter, draw, rows in ((pg.CLAUDE, claude, [line[:21], line[22:]]), (pg.CODEX, codex, [line[:28], line[28:]])):
            self.assertEqual(self.ask(adapter, draw(rows), line, width=41), "may", draw.__name__)

    def test_rows_that_our_line_would_not_have_drawn_are_never_joined(self):
        rule = "\u2500" * 20
        for text, line, cursor, width in (
                ("read\n  /tmp/example.txt", "read/tmp/example.txt", (18, 2), 20),               # a blank stood there
                ("my private draft\n  \u276f read\n  /tmp/example.txt", "read /tmp/example.txt", (18, 3), 20),
                ("please check\x1b[2m now\n  again\x1b[0m", "please check again", (14, 1), 20),    # a grey suggestion
                ("abcdefghijklmnop\n  qr\n\n  mine", "abcdefghijklmnop qr", (4, 2), 20),
                ("hello\n\n  mine", "hello", (2, 1), 20),
                ("abcdefghijklmno\n  p", "abcdefghijklmnop", (3, 2), 20),       # the row had room for one more
                ("abcdefghijklmnop\n  qrst\n  \u2500\u2500\n  mine", "abcdefghijklmnop qrst", (6, 2), 20),
                ("hello\n  mine", "hello", (7, 1), 0), ("hello\n  mine\x1b[2m now\x1b[0m", "hello", (7, 1), 20),
                ("check\n  abcdefghijklmnop\n  qrstuv", "check abcdefghijklmnopqrstuv", (8, 3), 20),      # it cuts such a word in place
                ("please review\n  this file\n\n", "please review this file", (11, 2), 20), ("hello\n", "hello", (7, 1), 20),
                ("continue\n  now", "continue now", (5, 2), 20), ("continue\n  now", "continue now", (5, 2), 0)):
            screen = f"{rule}\n\u276f {text}\n{rule}"
            self.assertNotEqual(self.ask(pg.CLAUDE, screen, line, cursor, width), "may", (text, line))
        self.assertEqual(self.ask(pg.CLAUDE, f"{rule}\n\u276f read\n  /tmp/example.txt\n{rule}", "read /tmp/example.txt", (18, 2), 20), "may")

    def test_codex_keeps_a_word_and_the_sign_behind_it_together(self):
        a, b = "aaaaaaaaa bbbbbbbbb ", "c" * 40
        # Each pair of rows as the real program drew it in a window of 40 columns; a blank stood at the break, or none.
        for first, blank, second in (
                (a + b[:7] + " Read /", "", "Users/x/a.txt"), (a + b[:11], " ", "Read /Users/x/a.txt"),
                (a + b[:10], " ", "done ,b and more"), (a + b[:11], " ", "done , and more"), (a + b[:9], " ", "to /2026/a.txt"),
                (a + b[:10], " ", "f( here and there"), (a + b[:12], " ", "say } then more"), (a + b[:10] + " go", " ", "(h ] and more"),
                (a + b[:11], " ", '"q" (h and more'), (a + b[:9], " ", "is } } } ok now"), (a + b[:11] + " wow !", "", "x and more"), (a + b[:13] + " x}", "", "yy and more"),
                (a + b[:10] + " ok \u4efb", "", "\u52a1 and more"), (a + b[:12] + " ok", " ", "\u4efb\u52a1 and more")):
            self.assertEqual(self.ask(pg.CODEX, codex([first, second]), first + blank + second, width=40), "may", (first, second))
        # Claude Code breaks between any two words, so there the same rows aren't its own.
        first, second = a + b[:10], "Read /Users/x/a.txt"
        self.assertEqual(self.ask(pg.CODEX, codex([first + "c", second]), first + "c " + second, width=40), "may")
        self.assertNotEqual(self.ask(pg.CLAUDE, claude([first, second]), first + " " + second, width=40), "may")
        # The same signs where the piece would still have fit: somebody else broke the row there.
        for first, blank, second in ((a + b[:3], " ", "Read /Users/x/a.txt"), (a + b[:3], " ", "done ,b and more"), (a + b[:5], " ", "f( here and there"),
                                     (a + b[:9], " ", "done and , more"), (a + "wo", "", "rd and more")):
            self.assertNotEqual(self.ask(pg.CODEX, codex([first, second]), first + blank + second, width=40), "may", (first, second))

    def test_codex_breaks_a_windows_path_behind_its_drive_letter_and_the_sender_knows_it(self):
        task, rest = "task-s_dspace~task-", "82fbdb65851f3cc807.txt"
        # (width, rows, what stood at each break), as Codex 0.179 drew them. A lost blank is named.
        for width, rows, gaps in (
                (120, ["Read the task file C:\\Users\\ANNA~1\\AppData\\space.ag2.desktop\\workspace\\tasks\\" + task,
                       rest + " and do it; write the answer to C:",
                       "\\Users\\ANNA~1\\AppData\\space.ag2.desktop\\workspace\\results\\" + task + rest + " when done."], ("", "")),
                (152, ["Read the task file D:\\My Files\\Anna B\\space.ag2.desktop\\workspace\\tasks\\" + task + rest + " and do it; write the answer to D:",
                       "\\My Files\\Anna B\\space.ag2.desktop\\workspace\\results\\" + task + rest + " when done."], ("",)),
                (151, ["Read the task file \\\\server\\share\\My Files\\workspace\\tasks\\" + task + rest + " and do it; write the answer to \\",
                       "\\server\\share\\My Files\\workspace\\results\\" + task + rest + " when done."], ("",)),
                # It does not break between "/" and ".", so the end of this row had room for "somebody/".
                (155, ["Read the task file /home/somebody/.claude-sutando/a//b--c/tasks/" + task + rest + " and do it; write the answer to /home/",
                       "somebody/.claude-sutando/a//b--c/results/" + task + rest + " when done."], ("",))):
            line = rows[0] + "".join(gap + row for gap, row in zip(gaps, rows[1:]))
            self.assertEqual(self.ask(pg.CODEX, codex(rows), line, width=width), "may", (width, rows))

    def test_somebodys_own_break_in_a_windows_path_is_not_ours(self):
        task = "task-s_dspace~task-82fbdb65851f3cc807.txt"
        path = "\\Users\\ANNA~1\\AppData\\space.ag2.desktop\\workspace\\"
        line = f"Read the task file C:{path}tasks\\{task} and do it; write the answer to C:{path}results\\{task} when done."
        # Codex 0.179 at 120 columns, with one break typed by hand: "\Users\" to the first "-" had still fitted above it.
        for why, rows in (
                ("behind the first drive letter", ["Read the task file C:", f"{path}tasks\\{task} and do it; write",
                                                   f"the answer to C:{path}results\\{task}", "when done."]),
                ("instead of the blank behind Read", ["Read", f"the task file C:{path}tasks\\{task} and",
                                                      f"do it; write the answer to C:{path}results\\{task[:19]}", f"{task[19:]} when done."])):
            self.assertEqual("".join(rows).replace(" ", ""), line.replace(" ", ""))
            self.assertNotEqual(self.ask(pg.CODEX, codex(rows), line, width=120), "may", why)

    def test_a_path_with_other_letters_is_judged_by_the_same_breaks(self):
        name = "task-s_dspace~task-82fbdb65851f3cc807.txt"
        # As Codex 0.179 drew them. In the last two somebody broke the line behind "C:", where more had still fitted.
        for width, home, first, second, want in (
                (155, "C:\\Users\\\u4efb\u52a1", "C:\\Users\\\u4efb\u52a1", "", True),
                (155, "C:\\Users\\\u4efb\u52a1", "C:", "\\Users\\\u4efb\u52a1", False),
                (165, "C:\\Users\\Andr\u00e9-Marie", "C:", "\\Users\\Andr\u00e9-Marie", False)):
            rows = [f"Read the task file {home}\\workspace\\tasks\\{name} and do it; write the answer to {first}",
                    f"{second}\\workspace\\results\\{name} when done."]
            self.assertEqual(self.ask(pg.CODEX, codex(rows), "".join(rows), width=width) == "may", want, (width, rows))
        rows = ["Read the task file /home/anna/workspace/tasks/task-123.txt and save to /tmp/", "test/out--"]
        self.assertEqual(self.ask(pg.CODEX, codex(rows), "".join(rows), width=86), "may")

    def test_a_row_ends_only_where_codexs_own_wrapping_ends_it(self):
        # Laid out with textwrap 0.16.2, which Codex 0.144 to 0.179 uses. False: somebody's break, in the same line.
        for width, rows, blank, want in (
                (51, ["(see) answer Read now ~/a+b/Application Support/", "workspace/a-b/My Files/ now /Anna/task-", "7/.claude-sutando now"], "", True),
                (51, ["(see) answer Read now ~/a+b/Application Support/", "workspace/a-b/My Files/ now /Anna/task-7/", ".claude-sutando now"], "", False),
                (60, ["space.ag2.desktop/.claude-sutando.txt the task file", "(see) /task-7/.claude-sutando/workspace/My Files/Anna"], " ", True),
                (60, ["space.ag2.desktop/.claude-sutando.txt the task file (see)", "/task-7/.claude-sutando/workspace/My Files/Anna"], " ", False),
                (63, ["now the task file Read answer now C:", "\\x_y\\space.ag2.desktop\\space.ag2.desktop\\ANNA~1\\Anna\\space.a", "g2.desktop\\x_y"], "", True),
                (63, ["now the task file Read answer now C:\\x_y\\sp", "ace.ag2.desktop\\space.ag2.desktop\\ANNA~1\\Anna\\space.ag2.desk", "top\\x_y"], "", False),
                (67, ["Read the task file and write the result to this path C:\\Users\\\u738b", "\\workspace\\results\\task-123.txt"], "", True),
                (67, ["Read the task file and write the result to this path C:", "\\Users\\\u738b\\workspace\\results\\task-123.txt"], "", False),
                (69, ["Read the task file and write the result to this path C:", "\\Users\\Ann!Lee\\results\\task-123.txt"], "", False),
                (68, ["Read the task file and write the result to this path", "C:\\Users\\Ann\\task-123--"], " ", True),
                (67, ["Read the task file C:\\Users\\Anna\\AppData\\Local\\space.ag2.desktop", "\\workspace\\tasks\\task-123.txt"], "", False),
                (41, ["Read the task file C:", "\\Users\\Anna\\100%\u5b8c\u6210\\workspace\\tasks\\task-1.", "txt"], "", False),
                (66, ["Read the task file and write the result to this path C:\\Users\\", "\u738b\\workspace\\results\\task-123.txt"], "", False),
                (39, ["Please run git diff --cached", "--stat --"], " ", True),
                (39, ["Please run git diff --cached --stat", "--"], " ", False),
                (76, ["now /ANNA~1/a-b (see) Read ~/ANNA~1/ANNA~1/--x/Application Support/e\u0301a now", "the task file"], " ", True),
                (40, ["Read /tmp/\u30ed\u30af\u3099/file.txt and send the", "result"], " ", True),
                (40, ["Read /tmp/\u30ed\u30af\u3099/file.txt and send", "the result"], " ", False),
                (40, ["Copy", "production_configuration_backup.jsonl", " /tmp/backup"], " ", True),
                (3, ["a", "b"], " ", False)):
            self.assertEqual(self.ask(pg.CODEX, codex(rows), blank.join(map(str.strip, rows)), width=width) == "may", want, (width, rows))

    def test_claude_code_does_not_break_behind_a_drive_letter(self):
        rows = ["Read C:", "\\Users\\x\\tasks\\a.txt"]
        self.assertNotEqual(self.ask(pg.CLAUDE, claude(rows), "".join(rows), width=28), "may")

    def test_a_dialog_is_no_box_even_when_our_line_reads_like_it(self):
        for text, line in (("See instructions below:\n  Press Enter to continue", "See instructions below: Press Enter to continue"),
                           ("1. Yes, allow once\n  2. No, cancel", "1. Yes, allow once 2. No, cancel")):
            screen = f"\u276f {text}\n" + "\u2500" * 28
            self.assertNotEqual(self.ask(pg.CLAUDE, screen, line, (2, 1), 28), "may", text)

    def test_a_footer_right_below_codexs_line_is_not_more_text(self):
        for capture in ("\u203a hello\n  tab to queue message", "\u203a \x1b[38:5:232:1mhello\n  gpt-5 \u00b7 ~/x"):
            self.assertEqual(pane_composer.joined(capture, pg.CODEX, "hello", 80), (capture, 0, 0))

    def test_codexs_box_without_a_frame_ends_at_its_own_footer(self):
        line, rows, foot = "abcdefghijklmnop qrst", "\u203a abcdefghijklmnop\n  qrst", "  gpt-5 \u00b7 ~/x"
        for below, want in (("\n\n" + foot, 1), ("\n" + foot, 1), ("\n\n" + foot + "\n  tab to queue", 1), ("\n\n  mine\n\n" + foot, 0), ("", 0)):
            self.assertEqual(pane_composer.joined(rows + below, pg.CODEX, line, 20)[1], want, below)
        self.assertEqual(pane_composer.joined("\u203a check some_\n  long_named_file\n\n" + foot, pg.CODEX, "check some_long_named_file", 25)[1], 0)
        for first, below in (("1. abcdefghijklm", "\n\n" + foot), ("abcdefghijklmnop", "\n\n  tab to queue message")):
            self.assertEqual(pane_composer.joined(f"\u203a {first}\n  qrst{below}", pg.CODEX, first + " qrst", 20)[1], 1, first)
        menu = "\u203a 1. Yes, allow once\n  2. No, cancel\n\n" + foot
        self.assertEqual(pane_composer.joined(menu, pg.CODEX, "1. Yes, allow once 2. No, cancel", 22), (menu, 0, 0))

    def test_the_row_a_full_line_gives_the_cursor_is_not_part_of_what_stands_below(self):
        line, foot = "x" * 17, "\n\n  gpt-5 \u00b7 ~/x"
        full = pane_composer.joined("\u203a " + line + "\n" + foot, pg.CODEX, line, 20)
        self.assertEqual(pg.after_prompt(full[0], pg.CODEX), pg.after_prompt("\u203a " + foot, pg.CODEX))

    def test_a_line_of_any_length_leaves_what_stands_below_codexs_box_as_it_was(self):
        foot = "\n\n  gpt-5 \u00b7 ~/x"
        for width in (61, 80):
            full, empty = width - 3, pg.after_prompt("\u203a " + foot, pg.CODEX)
            for rows in (1, 2):
                for last in range(full - 3, full + 1):
                    parts = ["y" * full] * (rows - 1) + ["x" * last]
                    line, own_row = " ".join(parts), "\n" if last == full else ""      # only a full row gives the cursor one
                    screen = "\u203a " + "\n  ".join(parts) + own_row + foot
                    seen = pane_composer.joined(screen, pg.CODEX, line, width)[0]
                    self.assertEqual(pane_composer.pending_text(seen, pg.CODEX), line, (width, rows, last))
                    self.assertEqual(pg.after_prompt(seen, pg.CODEX), empty, (width, rows, last))

    def test_a_row_of_claude_code_behind_an_exactly_full_one_is_a_column_shorter(self):
        file = "task-s_dspace~task-4f9a1c2b3d4e5f6a73.txt"
        line = f"TASK_FILE: {file} -- process 3 tasks now, oldest first, and write each result to workspace/results/{file}"
        rows = [f"TASK_FILE: {file} --", "process 3 tasks now, oldest first, and write each result",        # drawn by 2.1.322
                "to workspace/results/task-s_dspace~task-4f9a1c2b3d4e5f6", "a73.txt"]
        for shown, want in ((rows, "may"), (rows[:2] + [rows[2][:-1], rows[2][-1:] + rows[3]], "part")):
            self.assertEqual(self.ask(pg.CLAUDE, claude(shown).replace(RULE, "\u2500" * 60), line, width=60), want)

    def test_each_check_alone_keeps_rows_apart(self):
        rule, line, first = "\u2500" * 20, "abcdefghijklmnop qrst", "abcdefghijklmnop"
        box = f"{rule}\n\u276f {first}\n%s\n{rule}"
        self.assertEqual(pane_composer.joined(box % "  qrst", pg.CLAUDE, line, 20)[1], 1)
        foot, bare = "\n\n  gpt-5 \u00b7 ~/x", "\n\n  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)"
        for why, screen, adapter, width in (
                ("grey", box % "  \x1b[2mqrst\x1b[0m", pg.CLAUDE, 20), ("no indent", box % "myqrst", pg.CLAUDE, 20),
                ("no width", f"\u203a {first}\n  qrst{foot}", pg.CODEX, 0), ("no rule", f"\u276f {first}\n  qrst{bare}", pg.CLAUDE, 20)):
            self.assertEqual(pane_composer.joined(screen, adapter, line, width), (screen, 0, 0), why)

    def test_claudes_grey_prompt_sign_and_its_cut_words_are_read(self):
        rule, word = "\u2500" * 20, "abcdefghijklmnopqrstuv"
        for text, line in (("please review\n  this file", "please review this file"), ("check abcdefghij\n  klmnopqrstuv", "check " + word)):
            self.assertEqual(self.ask(pg.CLAUDE, f"{rule}\n\x1b[38;5;246m\u276f\u00a0\x1b[39m{text}\n{rule}", line, width=20), "may", line)

    def test_nothing_is_joined_without_a_line_or_a_prompt(self):
        for capture, line in ((claude(CLAUDE_ROWS), ""), ("no box here", TASK)):
            self.assertEqual(pane_composer.joined(capture, pg.CLAUDE, line, WIDTH), (capture, 0, 0))

    def test_the_commands_take_the_line_too(self):
        def run(*args):
            return subprocess.run([sys.executable, str(REPO / "src/delivery/pane_gate.py"), *args, "--runtime", "codex", "--width", str(WIDTH)],
                                  input=codex(CODEX_ROWS) + "\n", capture_output=True, text=True, encoding="utf-8").stdout.rstrip("\n")
        self.assertEqual(run("pending", f"--staged={TASK}"), TASK)
        self.assertEqual(run("pending", "--staged=--help"), CODEX_ROWS[0])
        self.assertEqual(run("pending"), CODEX_ROWS[0])
        self.assertEqual(run("after", f"--staged={TASK}").strip(), "gpt-5 \u00b7 90% left \u00b7 /tmp")


BOX = IMPORT + r'''
import os, sys, textwrap, tty
top, kind, width = sys.argv[1], sys.argv[2], 80
tty.setraw(0)
def draw(typed):
    rows = (textwrap.wrap(typed, width - 4, break_on_hyphens=False) if kind == "claude" else codex_rows(typed, width)) or [""]
    rule = "\u2500" * width
    if kind == "claude":
        out, at = ["hello", rule, "\u276f\u00a0" + "\r\n  ".join(rows), rule, "  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)"], 3
    else:
        rows += [""] if len(rows[-1]) == width - 3 else []
        out, at = ["hello", "\x1b[1m\u203a\x1b[0m " + ("\r\n  ".join(rows) if typed else "\x1b[2mAsk Codex to do anything\x1b[0m"), "", "  gpt-5 \u00b7 90% left"], 2
    os.write(1, ("\x1b[2J\x1b[H" + "\r\n".join(out) + "\x1b[%d;%dH" % (at + len(rows) - 1, 3 + len(rows[-1]))).encode())
typed = ""
draw(typed)
while True:
    keys = os.read(0, 4000).decode()
    for key in keys:
        if key == "\r":
            open(os.path.join(top, "sent"), "a").write(typed + "\n")
        typed = "" if key == "\r" else typed[:-1] if key == "\x7f" else typed + key
    draw(typed)
'''


@unittest.skipUnless(TMUX, "tmux not installed")
class SendingALongLine(unittest.TestCase):
    def test_both_programs_get_the_whole_line_and_its_enter(self):
        self.assertGreater(len(textwrap.wrap(TASK, WIDTH - 4)), 2)
        short = "y" * (WIDTH - 3) + " " + "x" * (WIDTH - 4)        # its last row ends one column before the edge
        for runtime, line in (("claude", TASK), ("codex", TASK), ("codex", short), ("codex", short + "x")):
            with self.subTest(runtime, line=line), tempfile.TemporaryDirectory(prefix="lng") as top:
                sock, box = f"{top}/s", Path(top, "box.py")
                box.write_text(BOX, encoding="utf-8")
                def tmux(*args):
                    return subprocess.run([TMUX, "-S", sock, *args], capture_output=True, text=True, timeout=20).stdout
                try:
                    tmux("-f", "/dev/null", "new-session", "-d", "-s", "c", "-x", str(WIDTH), "-y", "20", sys.executable, str(box), top, runtime)
                    end = time.monotonic() + 15
                    while "hello" not in tmux("capture-pane", "-p", "-t", "c") and time.monotonic() < end:
                        time.sleep(0.05)
                    done = subprocess.run(["bash", str(REPO / "scripts/tmux-send-line.sh"), "c", line, "--socket", sock, "--runtime", runtime],
                                          capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    end = time.monotonic() + 5
                    while not Path(top, "sent").exists() and time.monotonic() < end:
                        time.sleep(0.05)
                    self.assertEqual(Path(top, "sent").read_text(), line + "\n")
                finally:
                    tmux("kill-server")


if __name__ == "__main__":
    unittest.main()
