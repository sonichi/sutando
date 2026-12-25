#!/usr/bin/env python3
"""The account-switch "continue" on a pane that draws late, and what a model switch does with one left there,
on a real tmux server.

Claude Code draws what was typed in its own time. After an account switch every seat draws at once, and a
sender that read the pane back a single time withheld Enter for good and left the word in the input box.

Run: python3 tests/tmux-send-line-late-draw.test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SENDER = os.environ.get("SEND_LINE_UNDER_TEST") or str(REPO / "scripts" / "tmux-send-line.sh")
# A stand-in Claude Code, stopped at its limit. argv: a folder with say.json {late, ignore, busy}: seconds until typed
# text is drawn, Enters it does not take, whether typing starts a turn. Each line it takes is appended to `taken`.
PANE = r'''
import json, os, select, sys, termios, time, tty
d = sys.argv[1]; say = json.load(open(d + "/say.json"))
FABLE = "  ⎿  \x1b[38;5;211mYou've reached your Fable limit. Run /usage-credits to continue or switch models with /model.\x1b[39m"
REFUSED = ["❯ check the inbox", "  ⎿  You've hit your usage limit · resets 3am", "✻ Cooked for 0s · done 1:53 PM"]
# Claude Code 2.1.353's own screen once its limit menu is closed: the limit named by the model, no completion line.
if say.get("limit") == "own": REFUSED = REFUSED[:1] + ["  ⎿ \xa0\x1b[38;5;211mYou've hit your Fable limit · resets Dec 26 at 10:59pm (America/Los_Angeles)\x1b[39m"]
MENU = ["❯ check the inbox", FABLE,
        "❯ /rate-limit-options", "─" * 60, "  What do you want to do?", "❯ 1. Stop and wait for limit to reset",
        "  2. Wait here, then continue automatically at Nov 15 at 6am", "  3. Add funds to continue with usage credits",
        "  Enter to confirm · Esc to cancel"]
menu = bool(say.get("menu"))
models, down = False, 0      # its own /model menu, as 2.1.353 drew it, and how often Down came
RULE = "─" * 60
tty.setraw(0)
pending = redraw = None
text, ignore, turn, due = say.get("draft", ""), say.get("ignore", 0), False, None
model = []
def draw():
    if models:
        rows = open(d + "/models").read().rstrip().split("\n"); at = [i for i, r in enumerate(rows) if r[4:6].strip(".").isdigit()]
        for i in at: rows[i] = ("  ❯ " if i == at[(2 + down) % len(at)] else "    ") + rows[i][4:]
        sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(rows)); sys.stdout.flush(); return
    if menu:
        sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(MENU)); sys.stdout.flush(); return
    top = ["● done.", "✻ Worked for 27s · done 6:54 PM"]
    top += ["✳ Thinking… (2s · esc to interrupt)"] if turn else [
        "  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue"]
    if say.get("limit"): top = [r if say["limit"] != "Fable" or i != 1 else FABLE for i, r in enumerate(REFUSED)] + (["✳ Thinking… (2s · esc to interrupt)"] if turn else [])
    rows = top + model + ["  a line of work"] * (int(time.time() * 2) % 3 if say.get("moves") else 0) + [RULE, "❯ " + text, RULE, "  ⏵⏵ bypass permissions on"]
    prompt = len(rows) - 2
    if say.get("helpers"):          # as with running helpers: clocks, token counts and the length of the list change all the time
        n = int(time.time() * 5)
        rows += ["", "  ⏺ main"] + ["  ◯ general-purpose  waiting on %d shells · Rebase a branch      %dm %ds · ↓ %d.%dk tokens" % (n % 7, i, n % 60, n % 900, n % 10) for i in range(2 + n % 4)] + ["  ↓ %d more" % (n % 5)]
    if say.get("below") == "banner": rows.insert(-1 - (len(rows) - prompt - 2 if say.get("helpers") else 0), "  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel")
    rows += {"banner": [], "picker": ["", " Select a worker", "   1. one", "   2. two", " Enter to confirm · Esc to cancel"], None: []}[say.get("below")]
    # What stands below the box, from a file: another one once the word is typed, or once an Enter came.
    late = say.get("then") and (os.path.exists(d + "/enters") if say["then"] == "enter" else text)
    if say.get("rows") or late: rows = rows[:prompt] + open(d + ("/late" if late else "/below")).read().rstrip("\n").split("\n")
    sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(rows) + "\x1b[%d;%dH" % (prompt, 3 + len(text)))
    sys.stdout.flush()
draw(); open(d + "/up", "w").close()
while True:
    alive = say.get("helpers") or say.get("moves")
    wait = min([max(0, t - time.time()) for t in (due, pending, redraw, alive and time.time() + 0.15) if t], default=None)
    if select.select([0], [], [], wait)[0]:
        for ch in os.read(0, 1024).decode().replace("\x1b[B", "\x0e").replace("\x1bOB", "\x0e"):
            if models and ch == "\x0e": down += 1; continue
            if models:
                if ch == "\x1b": models = False; model += ["❯ /model", "  \u23bf  Kept model as Fable 5.2"]
                else: open(d + "/answered", "a").write("x")
                continue
            if menu:
                if ch == "\r": open(d + "/answered", "a").write("x")
                menu = ch != "\x1b"
                continue
            if ch == "\r":
                open(d + "/enters", "a").write("x")
                if say.get("menu_after"):
                    pending = time.time() + say["menu_after"]
                elif ignore:
                    ignore -= 1
                    redraw = time.time() + 1.2
                elif text:
                    open(d + "/taken", "a").write(text + "\n")
                    if text == "/model": models = True
                    elif text.startswith("/model"):
                        name = (text.split("claude-")[-1] if "claude-" in text else text.split()[-1] + "-5-5").split("-", 1)
                        model += ["❯ " + text, "  \u23bf  Set model to " + name[0].capitalize() + " " + name[-1].replace("-", ".") + " and saved as your default"]
                    else: turn = True
                    text = ""
            elif ch in "\x7f\x08": text = text[:-1]
            else: text += ch
        if say.get("busy"): turn = True
        if not (say.get("frozen") and text and ignore < say["ignore"]) and not pending: due = due or time.time() + say.get("late", 0)
    if pending and time.time() >= pending:
        pending, menu = None, True; draw()
    if redraw and time.time() >= redraw and not say.get("frozen"):
        redraw = None; draw()
    if redraw and say.get("frozen"): redraw = None
    if due is not None and time.time() >= due:
        draw(); due = None
    elif alive and due is None and not redraw: draw()
'''


class OnTmux(unittest.TestCase):
    SEAT = "sutando-core"

    def pane(self, rows="", then_rows="", **say):
        self.dir = Path(tempfile.mkdtemp(prefix="ld", dir="/tmp"))
        self.sock = str(self.dir / "s")
        (self.dir / "say.json").write_text(json.dumps({**say, "rows": bool(rows)}))
        (self.dir / "below").write_text(rows)
        (self.dir / "late").write_text(then_rows)
        (self.dir / "pane.py").write_text(PANE)
        (self.dir / "models").write_text((REPO / "tests/fixtures/claude-model-menu/2.1.353-80-columns.txt").read_text())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(subprocess.run, ["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        subprocess.run(["tmux", "-S", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", self.SEAT, "-e", "SUTANDO_CORE_RUNTIME=claude", "-x", str(say.get("columns", 100)), "-y", "30",
                        f"exec '{sys.executable}' {self.dir}/pane.py {self.dir}"], check=True, capture_output=True)
        self.until((self.dir / "up").exists)
        self.until(lambda: ("What do you want" if say.get("menu") else "❯" if rows else "bypass permissions") in self.screen())

    def until(self, true):
        end = time.time() + 60
        while not true():
            if time.time() > end:
                state = sorted((self.dir / "ws/state").glob("*")) + sorted((self.dir / "ws/state").glob(".send*"))
                self.fail("never got there\n" + "\n".join(f"{p.name}: {p.read_text()[-600:]}" for p in
                          [q for q in [self.dir / "taken", self.dir / "monitor.log", *state] if q.is_file()]) + self.screen())
            time.sleep(0.05)

    def screen(self):
        return subprocess.run(["tmux", "-S", self.sock, "capture-pane", "-p", "-t", self.SEAT], capture_output=True,
                              text=True).stdout

    def send(self, *flags):
        r = subprocess.run(["bash", SENDER, self.SEAT, "continue", "--socket", self.sock,
                            *(flags or ("--refuse-if-pending", "--require-stopped"))], capture_output=True, text=True, timeout=120)
        self.said = r.stderr
        return r.returncode

    def got(self, name="taken"):
        p = self.dir / name
        return p.read_text() if p.exists() else ""

    def box(self):
        return [ln for ln in self.screen().splitlines() if ln.startswith("❯")][-1][1:].strip()


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class LateDraw(OnTmux):
    def test_a_pane_that_draws_at_once_or_late_gets_its_enter_once(self):
        for late in (0, 2.5):
            with self.subTest(late=late):
                self.pane(late=late)
                self.assertEqual(self.send(), 0, self.said)
                self.until(lambda: self.got() == "continue\n")
                self.until(lambda: "Thinking" in self.screen() and self.box() == "")

    def test_an_enter_that_is_not_taken_is_pressed_again(self):
        self.pane(ignore=2)
        self.assertEqual(self.send(), 0, self.said)
        self.assertEqual((self.got(), self.got("enters")), ("continue\n", "xxx"))

    def test_after_three_enters_only_our_own_word_is_removed_and_it_says_so(self):
        self.pane(ignore=99)
        self.assertEqual(self.send(), 10, self.said)
        self.assertIn("'continue' was removed again", self.said)
        self.assertEqual((self.got(), self.got("enters"), self.box()), ("", "xxx", ""))

    def test_a_menu_the_first_enter_opens_late_is_never_answered_by_a_second(self):
        self.pane(menu_after=5)
        self.send()
        self.until(lambda: "What do you want" in self.screen())
        time.sleep(1)
        self.assertEqual((self.got("enters"), self.got("answered")), ("x", ""), self.said)

    def test_a_window_that_never_draws_again_gets_no_second_enter(self):
        self.pane(ignore=99, frozen=True)
        self.assertIn(self.send(), (10, 125), self.said)
        self.assertEqual(self.got("enters"), "x")

    def test_a_pane_that_never_draws_it_gets_no_enter(self):
        self.pane(late=60)
        self.assertEqual(self.send(), 9, self.said)
        self.assertEqual(self.got("enters"), "")

    def test_a_turn_that_started_meanwhile_gets_no_enter(self):
        self.pane(busy=True)
        self.assertEqual(self.send(), 10, self.said)
        self.assertEqual((self.got("enters"), self.box()), ("", ""), "nothing left behind either")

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
        for draft, more, why in (("continue", {"below": "picker"}, "a dialog stands below it"),
                                 ("continue", {"below": "picker", "helpers": True}, "a dialog stands below it"),
                                 ("continue the report", {"helpers": True}, "does not hold exactly 'continue'"),
                                 ("Continue", {"helpers": True}, "does not hold exactly 'continue'")):
            with self.subTest(draft=draft, **more):
                self.pane(draft=draft, **more)
                self.assertEqual(self.send("--clear-own"), 5)
                self.assertIn(why, self.said)
                self.assertEqual((self.box(), self.got("enters")), (draft, ""))
        self.pane(draft="continue")
        subprocess.run(["tmux", "-S", self.sock, "copy-mode", "-t", self.SEAT], check=True)
        self.assertEqual(self.send("--clear-own"), 5)
        self.assertIn("it is not in focus", self.said)
        self.assertEqual(self.box(), "continue")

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
        for delay in (0.0, 0.1, 0.2, 0.4, 0.8, 1.2):
            with self.subTest(delay=delay):
                self.pane(helpers=True)
                sender = subprocess.Popen(["bash", SENDER, self.SEAT, "continue", "--socket", self.sock, "--refuse-if-pending", "--require-stopped"],
                                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                self.until(lambda: self.box() == "continue")
                time.sleep(delay)
                for ch in " with the":
                    subprocess.run(["tmux", "-S", self.sock, "send-keys", "-t", self.SEAT, "-l", ch], check=True)
                    time.sleep(0.05)
                self.said = sender.communicate(timeout=90)[1]
                if self.got():          # our Enter was first: the word alone went, and their letters are their next line
                    self.assertEqual((self.got(), sender.returncode, self.box()), ("continue\n", 0, "with the"), self.said)
                else:
                    self.assertEqual((sender.returncode, self.box(), self.got("enters")), (9, "continue with the", ""), self.said)
                    self.assertIn("somebody types behind 'continue'", self.said)

    def test_a_person_who_types_as_our_word_leaves_the_box_loses_no_letter(self):
        def after_a_failed_look(tmux):       # the box could not be reached at first, so it is looked at again
            tmux("copy-mode", "-t", self.SEAT)
            sender = self.clearing()
            time.sleep(2)
            self.assertIsNone(sender.poll())
            tmux("send-keys", "-t", self.SEAT, "-X", "cancel")
            return sender

        def at(delay):
            def start(tmux):
                sender = self.clearing()
                time.sleep(delay)
                return sender
            return start
        for what, start in [("looked at again", after_a_failed_look)] + [(d, at(d)) for d in (0.2, 0.4, 0.6, 0.8, 1.0)]:
            with self.subTest(what):
                self.assertEqual(self.while_a_person_types(start), "could you check", self.said)
                self.assertIn(self.got(), ("", "continue\n"))

    def switch(self, record):
        """switch-model.sh to haiku on this pane, with `record` as what is kept of the core's continue."""
        state = self.dir / "ws" / "state"
        state.mkdir(parents=True)
        (self.dir / "brain").mkdir()
        self.kept = state / "core-account-continue.json"
        if record is not None:
            self.kept.write_text(json.dumps(record))
        r = subprocess.run(["bash", str(REPO / "skills/model-switch/scripts/switch-model.sh"), "haiku", "--session", self.SEAT,
                            "--target", "core", "--socket", self.sock, "--state-dir", str(state), "--brain",
                            str(self.dir / "brain"), "--accept-timeout", "10"], capture_output=True, text=True, timeout=120)
        self.said = r.stderr
        return r.returncode

    def test_a_model_switch_removes_our_recorded_continue_and_goes_on(self):
        self.pane(draft="continue")
        self.assertEqual(self.switch({"key": "k:1", "at": time.time() - 480, "state": "unknown", "told": True}), 0, self.said)
        self.assertIn("removed the account switch's unsent 'continue'", self.said)
        self.assertEqual(self.got(), "/model haiku\n")
        self.assertTrue(json.loads(self.kept.read_text())["removed"], "once: a later one is not ours")

    def test_a_later_account_switch_does_not_lose_track_of_the_word(self):
        self.pane(draft="continue")
        self.assertEqual(self.switch({"key": "k:1", "at": time.time() - 480, "state": "superseded"}), 0, self.said)
        self.assertEqual(self.got(), "/model haiku\n")

    def test_a_model_switch_refuses_any_other_text_and_a_continue_nobody_recorded(self):
        ours = {"key": "k:1", "at": time.time() - 480, "state": "unknown"}
        for what, draft, record in (("more than our word", "continue please", ours), ("no record", "continue", None),
                                    ("one that was taken", "continue", {**ours, "state": "sent"})):
            with self.subTest(what):
                self.pane(draft=draft)
                self.assertEqual(self.switch(record), 5, self.said)
                self.assertIn(f"prompt carries pending text ({draft})", self.said)
                self.assertEqual((self.box(), self.got("enters")), (draft, ""))
                self.assertEqual(self.kept.exists() and json.loads(self.kept.read_text()), record or False)

    def monitor(self, record):
        """The core's own monitor on this pane, until stopped, with the owner's automatic switch on."""
        ws = self.dir / "ws"
        (ws / "state").mkdir(parents=True)
        (ws / ".claude-sutando").mkdir()
        kept = {"core-account-continue.json": record, "gateway-status.json": {"connected": True, "ts": time.time(), "last_ok_ts": time.time()}}
        for name, value in kept.items():
            (ws / "state" / name).write_text(json.dumps(value))
        (ws / "state" / "core-model").write_text("claude-fable-5-2\n")
        self.kept = ws / "state" / "core-account-continue.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SUTANDO_", "CLAUDE", "MODEL_SWITCH_"))}
        env.update(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws), SUTANDO_CORE_RUNTIME="claude")
        (ws / ".env").write_text("MODEL_SWITCH_AUTO_ON_LIMIT=on\n")
        self.log = open(self.dir / "monitor.log", "w+")
        self.addCleanup(self.log.close)
        proc = subprocess.Popen([sys.executable, str(REPO / "src/core-input-watch.py"), "--socket", self.sock, "--session", self.SEAT,
                                 "--out", str(ws / "state/core-supervisor.json"), "--interval", "0.3", "--no-chat-escalation",
                                 "--quota-card-script", ""], env=env, stdout=self.log, stderr=self.log)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

    def test_a_session_at_its_limit_with_our_continue_left_is_switched_without_a_tap(self):
        for screen in ({"limit": "usage"}, {"limit": "usage", "menu": True}, {"limit": "own"}, {"limit": "Fable"}):
            with self.subTest(screen):
                self.pane(draft="continue", **screen)
                self.monitor({"key": "k:1", "at": time.time() - 480, "state": "unknown", "told": True})
                self.until(lambda: self.got().count("\n") >= 3)
                self.assertEqual(self.got(), "/model\n/model claude-opus-5-5\ncontinue\n",
                                 "the menu is read and closed, the free model set, and the refused turn goes on")
                self.assertEqual(self.got("answered"), "", "nothing is chosen in a menu")
                self.assertTrue(json.loads(self.kept.read_text())["removed"])

    def test_a_session_at_its_limit_with_another_draft_is_left_alone(self):
        self.pane(draft="continue the report", limit="usage")
        self.monitor({"key": "k:1", "at": time.time() - 480, "state": "unknown"})
        self.until((self.dir / "ws/state/core-supervisor.json").exists)
        time.sleep(3)
        self.assertEqual((self.got("enters"), self.box()), ("", "continue the report"))


RULE, MODE = "─" * 60 + "\n", "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
# Dialogs and pickers Claude Code might draw below its box, none of which it is known to.
SHAPES = (
    "  Delete it? (yes/no)\n",
    "  Delete it? [Y/n]\n",
    "  Do you want to proceed?\n  › Yes\n    No\n",
    "  Do you want to proceed?\n  ❯ Yes\n    No\n",
    "  Pick one\n  ◉ Opus\n  ○ Haiku\n",
    "  Pick some\n  [x] Opus\n  [ ] Haiku\n",
    "  ☐ Opus\n  ☑ Haiku\n",
    "  Press Enter to continue\n",
    "  Press any key to continue\n",
    "  Allow Bash(rm x)?\n  Yes    No\n  Tab to amend\n",
    "  a) once\n  b) always\n",
    "  Name the branch:\n  Enter to submit · Esc to go back\n",
    "  Search sessions\n  Type to filter\n  one\n  two\n",
    "  Background tasks\n  shell 1 running\n  esc to close\n",
    "  ↑/↓ to select · x to stop · Enter to view\n",
    "  Background tasks\n  ▸ shell 1 (running)\n    shell 2 (running)\n  ↑/↓ to select · Enter to view · x to stop · ← to go back\n",
    "  1: Yes\n  2: No\n",
    "  /model   Switch the model\n  /mcp     Manage servers\n",
    "  ║ Really? ║\n",
    "  ╭───────╮\n   Really?\n",
    "  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n  1. Stop\n",
    "  Password for keychain:\n",
)
PLACES = {"below the box": lambda shape: RULE + shape, "below the status line": lambda shape: RULE + MODE + shape,
          "above the status line": lambda shape: RULE + shape + MODE}


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class BelowTheBox(OnTmux):
    """Our word and its Enter go only while nothing but Claude Code's own rows stands below the input box."""

    def each(self, todo, cases):
        """`todo(pane, case)` for every case, three at a time, each on a tmux server of its own."""
        def one(case):
            pane = type(self)(self._testMethodName)
            try:
                return case, todo(pane, case), pane.said
            finally:
                pane.doCleanups()
        with ThreadPoolExecutor(3) as pool:
            return list(pool.map(one, cases))

    def test_with_an_unknown_shape_there_nothing_is_typed_and_nothing_is_pressed(self):
        def shapes(pane, place):
            out = []
            for shape in SHAPES:
                if not out:
                    pane.pane(rows=PLACES[place](shape), helpers=True)
                (pane.dir / "next").write_text(PLACES[place](shape))
                os.replace(pane.dir / "next", pane.dir / "below")
                last = shape.rstrip("\n").split("\n")[-1].strip()
                pane.until(lambda: last in pane.screen())
                code = pane.send()
                out.append((shape, code, pane.box() if "❯ Yes" not in shape else "", pane.got("enters"), pane.said))
            return out
        for place, results, _ in self.each(shapes, PLACES):
            self.assertEqual(len(results), 22)
            for shape, code, box, enters, said in results:
                with self.subTest(place, shape=shape):
                    self.assertIn(code, (5, 8, 11), said)       # 5, 8: its rows were read as a draft, or as no limit any more
                    self.assertEqual((box, enters), ("", ""))
                    self.assertIn("not sent", said)

    def test_one_that_comes_after_the_word_gets_no_enter_and_one_after_an_enter_no_second(self):
        def late(pane, case):
            shape, then = case
            pane.pane(then_rows=RULE + shape + MODE, then=then, helpers=True, ignore=99)
            code = pane.send()
            return code, pane.box(), pane.got("enters"), pane.got()
        cases = [(s, "word") for s in (SHAPES[0], SHAPES[4], SHAPES[8])] + [(SHAPES[0], "enter")]
        for (shape, then), got, said in self.each(late, cases):
            with self.subTest(shape, then=then):
                self.assertEqual(got, (10, "", "x" if then == "enter" else "", ""), said)
                self.assertIn(shape.split("\n")[0].strip(), said, "the first line it did not know is named")

    def test_with_what_real_sessions_drew_there_it_goes_out(self):
        seen = sorted((REPO / "tests/fixtures/claude-below-box").glob("*.txt"))
        self.assertGreaterEqual(len(seen), 9)

        notes = (REPO / "tests/fixtures/claude-below-box-notes.txt").read_text().splitlines()
        seen += [Path(f"/{i}") for i in range(len(notes))]

        def real(pane, path):
            text = path.read_text() if path.suffix else RULE + "  Opus 5.6 · 7d 3%\n  ⏵⏵ bypass permissions on · " + notes[int(path.name)] + "\n"
            rows = text.replace(" · esc to interrupt", "")     # drawn while a turn runs, and such a one gets no word
            pane.pane(rows=rows, helpers=True, columns=max(80, len(rows.split("\n")[0])) if path.suffix else 100)
            return pane.send(), pane.got(), pane.got("enters")
        for path, got, said in self.each(real, seen):
            with self.subTest(path.stem if path.suffix else notes[int(path.name)]):
                self.assertEqual(got, (0, "continue\n", "x"), said)


if __name__ == "__main__":
    unittest.main()
