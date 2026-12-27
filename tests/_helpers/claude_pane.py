"""A stand-in Claude Code on a real tmux server, and the shared sender run against it (tests/tmux-send-line-*.test.py).

SEND_LINE_UNDER_TEST names another tmux-send-line.sh to run instead of the repo's.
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

REPO = Path(__file__).resolve().parents[2]
SENDER = os.environ.get("SEND_LINE_UNDER_TEST") or str(REPO / "scripts" / "tmux-send-line.sh")
HAS_TMUX = bool(shutil.which("tmux"))
RULE, MODE = "─" * 60 + "\n", "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
# A stand-in Claude Code, stopped at its limit. argv: a folder with say.json {late, ignore, busy}: seconds until typed
# text is drawn, Enters it does not take, whether typing starts a turn; `hint`: the grey suggestion of an empty box, which an
# Enter alone takes; `deaf`: typed text is swallowed. Each line it takes is appended to `taken`.
PANE = r'''
import json, os, select, sys, termios, textwrap, time, tty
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
began = time.time()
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
    go_on = turn or os.path.exists(d + "/go_on")       # a turn that something else started
    top = say.get("above", []) + ["● done.", "✻ Worked for 27s · done 6:54 PM"]
    top += ["✳ Thinking… (2s · esc to interrupt)"] if go_on else [
        "  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue"]
    if say.get("continued"):        # a full screen, on which "continue" was sent once before: what is taken now moves it up
        sent = open(d + "/taken").read().splitlines() if os.path.exists(d + "/taken") else []
        above = ["  an old line"] * 30 + ["❯ continue"] + ["  what came of it"] * 9 + top[:2] + ["❯ " + t for t in sent]
        top = (above + top[2:])[-26:]
    if say.get("limit"): top = [r if say["limit"] != "Fable" or i != 1 else FABLE for i, r in enumerate(REFUSED)] + (["✳ Thinking… (2s · esc to interrupt)"] if go_on else [])
    rows = top + model + ["  a line of work"] * (int((time.time() - began) / 2 + 1).bit_length() % 3 if say.get("moves") else 0) + [RULE, "❯\xa0" + (text or "\x1b[38;5;246m" + say["hint"] + "\x1b[39m") if say.get("hint") else "❯ " + text, RULE, "  ⏵⏵ bypass permissions on"]
    prompt = len(rows) - 2
    # Claude Code 2.1.353 breaks a longer line between words, and goes on under the first letter.
    broken = textwrap.wrap(text, os.get_terminal_size(0).columns - 3) if say.get("wraps") else []
    if len(broken) > 1:
        rows[prompt - 1:prompt] = ["❯ " + broken[0]] + ["  " + b for b in broken[1:]]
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
                elif text or say.get("hint"):
                    text = text or say["hint"]
                    open(d + "/taken", "a").write(text + "\n")
                    if text == "/model": models = True
                    elif text.startswith("/model"):
                        name = (text.split("claude-")[-1] if "claude-" in text else text.split()[-1] + "-5-5").split("-", 1)
                        model += ["❯ " + text, "  \u23bf  Set model to " + name[0].capitalize() + " " + name[-1].replace("-", ".") + " and saved as your default"]
                    else: turn = True
                    text = ""
            elif ch in "\x7f\x08": text = text[:-1]
            elif not say.get("deaf"): text += ch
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
    said = ""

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

    def until(self, true, within=60):
        end = time.time() + within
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

    def each(self, todo, cases):
        """`todo(pane, case)` for every case, three at a time, each on a tmux server of its own: [(case, result, said)]."""
        def one(case):
            pane = type(self)(self._testMethodName)
            try:
                return case, todo(pane, case), pane.said
            except AssertionError as exc:
                raise AssertionError(f"{case}: {exc}") from exc
            finally:
                pane.doCleanups()
        with ThreadPoolExecutor(3) as pool:
            return list(pool.map(one, cases))


def drawn(path) -> str:
    """A captured screen, its colour codes kept in the file as the text \\x1b."""
    return Path(path).read_text(encoding="utf-8").replace("\\x1b", "\x1b")
