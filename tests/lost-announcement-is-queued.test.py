#!/usr/bin/env python3
"""An announcement that never reached the notifier is made good after a time-out, and nothing runs twice.

The watcher writes each announcement into a log before it sends it; what is in the log and never arrived is queued. Each
case runs both notifiers' own loop and their own way of queueing, with the real checks for a claim, a worker and a
result, for a background agent and for work in progress. Only the typing into the core is replaced: a queued task whose
file is still there is noted, and stays in the queue without an answer, so that queueing it again would run it again.

Run: python3 tests/lost-announcement-is-queued.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env
from _helpers.process_group import popen_bound
from _helpers.tmux_screen import shown

import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"
if WINDOWS:
    sys.path.insert(0, str(REPO / "src"))
    from host_bash import bash_exe
BASH = bash_exe() if WINDOWS else "/bin/bash"     # named by variables the isolation takes away
isolate_os_environ()
PY, ROOT = Path(sys.executable).as_posix(), REPO.as_posix()     # as the shell writes them
NOTIFIERS = {name: REPO / "src" / "agent" / name / "cli" / "task-notifier.sh" for name in ("claude", "codex")}
OWN = ("has_result", "filename_is_worker_held", "filename_is_claimed", "enqueue_announced_task")
LOG, SEND = "SUTANDO_ANNOUNCED_LOG", "emit_dispatch_task_file task-1.txt"
LOSE = f"{SEND} >/dev/null"

WORKER = ("mkdir -p \"$DELIVERIES_DIR/w1\"; TASKS_DIR=\"$DELIVERIES_DIR/w1\"; SUTANDO_INBOX_KIND=deliveries; "
          "SUTANDO_INBOX_RESOLVER=x")
NOTE = "note_announced \"$WORKSPACE_DIR/tasks/task-1.txt\""

DELEGATE = "\"$NOTIFIER_PY\" \"$REPO/src/task_delegation.py\" {} task-1 --workspace \"$WORKSPACE_DIR\" >/dev/null"
ROW = ("printf '{{\"kind\":\"working\",\"ts\":%s,\"task\":{{\"id\":\"task-1\"}}}}\\n' {} > \"$WORKSPACE_DIR/state/agent-activity.jsonl\"")
ENGAGED = ("mkdir -p \"$WORKSPACE_DIR/state/activity\"; \"$NOTIFIER_PY\" \"$REPO/src/activity_bus.py\" transition RUNNING --task-id task-1 "
           "--workspace \"$WORKSPACE_DIR\"; " + ROW.format("$(date +%s)"))
QUEUED, REFUSED, WAITS = "; queued now", "; not queued: ", "; it waits: "
IN_QUEUE, ANSWERED, GONE = REFUSED + "it is in the queue already", REFUSED + "it is answered", REFUSED + "it is no longer in this inbox"
HELD = REFUSED + "somebody else has it, or its name could not be checked"
TURN, AGENT, WORKING = WAITS + "a turn is running", WAITS + "a background agent has it", WAITS + "the core is working on it"
BLIND, DRAFT = WAITS + "the core's screen can't be read", WAITS + "a draft is on the screen"
WINDOW = WAITS + "a question or a menu is on the screen"

# What the watcher does, what else is there, what runs in the end, and what the log says of a line that never came.
# `looks N` waits for N more time-outs of the notifier, one a second; while the file "hold" is there, it stands still after one.
CASES = {
    "the line is lost": (LOSE, "", ["task-1.txt"], [QUEUED]),
    "the line arrives": (SEND, "", ["task-1.txt"], []),
    "it arrives, and a time-out lies between the note and the arrival": (f"touch \"$WORKSPACE_DIR/hold\"; {LOSE}; looks 1; echo 'TASK_FILE: task-1.txt'; rm \"$WORKSPACE_DIR/hold\"", "", ["task-1.txt"], []),
    "announced twice, and both arrive": (f"{SEND}; {SEND}", "", ["task-1.txt"], []),
    "announced twice, one of them lost": (f"{SEND}; {LOSE}", "", ["task-1.txt"], [IN_QUEUE]),
    "two are lost, and one between them arrives": (f"{LOSE}; emit_dispatch_task_file task-2.txt; emit_dispatch_task_file task-3.txt >/dev/null", "", ["task-1.txt", "task-2.txt", "task-3.txt"], [QUEUED, QUEUED]),
    "lost, and still in the queue": (LOSE, "printf typed > \"$queue_dir/task-1.txt\"; printf %s \"$TASKS_DIR/task-1.txt\" > \"$PAYLOAD_DIR/task-1.txt\"", [], [IN_QUEUE]),
    "lost, and claimed by a handler": (LOSE, "mkdir -p \"$CLAIMS_DIR/task-1.txt\"", [], [HELD]),
    "lost, and handed to a worker": (LOSE, "mkdir -p \"$DELIVERIES_DIR/w1\"; : > \"$DELIVERIES_DIR/w1/task-1.txt\"", [], [HELD]),
    "lost, and answered but not archived": (LOSE, "echo done > \"$RESULTS_DIR/task-1.txt\"", [], [ANSWERED]),
    "lost, and gone since": (LOSE, "mv \"$TASKS_DIR/task-1.txt\" \"$TASKS_DIR/archive/\"", [], [GONE]),
    "lost, and a turn is running": (f"{LOSE}; looks 4", "show 'a turn'", [], [TURN]),
    "lost, and the turn has ended": (f"{LOSE}; looks 3; show 'nothing typed'", "show 'a turn'", ["task-1.txt"], [TURN, QUEUED]),
    "lost twice, with a turn each time": (f"{LOSE}; looks 3; show 'nothing typed'; looks 3; touch \"$WORKSPACE_DIR/drop\"; looks 2; show 'a turn'; {LOSE}; looks 4",
                                          "show 'a turn'", ["task-1.txt"], [TURN, QUEUED, TURN]),
    "lost twice, while another one waits all along": (f"{LOSE}; {LOSE.replace('task-1', 'task-2')}; looks 3; show 'nothing typed'; looks 3; touch \"$WORKSPACE_DIR/drop\"; looks 2; show 'a turn'; {LOSE}; looks 4",
                                                     f"{DELEGATE.format('mark').replace('task-1', 'task-2')}; show 'a turn'", ["task-1.txt"], [TURN, TURN, QUEUED, AGENT, TURN]),
    "lost, and the core found it itself": (f"{LOSE}; looks 3; echo done > \"$RESULTS_DIR/task-1.txt\"; show 'nothing typed'", "show 'a turn'", [], [TURN, ANSWERED]),
    "lost, and a draft is on the screen": (f"{LOSE}; looks 4", "show 'a draft'", [], [DRAFT]),
    "lost, and the draft is gone": (f"{LOSE}; looks 3; show 'nothing typed'; looks 3", "show 'a draft'", ["task-1.txt"], [DRAFT, QUEUED]),
    "lost, and the draft gives way to a suggestion": (f"{LOSE}; looks 3; show 'a grey suggestion'", "show 'a draft'", ["task-1.txt"], [DRAFT, QUEUED]),
    "lost, and a question is on the screen": (f"{LOSE}; looks 4", "show 'the trust question'", [], [WINDOW]),
    "lost, and the question is answered": (f"{LOSE}; looks 3; show 'nothing typed'", "show 'the trust question'", ["task-1.txt"], [WINDOW, QUEUED]),
    "lost, and the screen can't be read for a while": (f"{LOSE}; looks 3; show 'nothing typed'", "show nothing", ["task-1.txt"], [BLIND, QUEUED]),
    "lost, and a background agent has it": (LOSE, DELEGATE.format("mark"), [], [AGENT]),
    "lost, and nobody can say whether a background agent has it": (
        LOSE, "printf '#!/bin/bash\\ncase \"$*\" in *task_delegation.py*) exit 3 ;; esac\\nexec \"%s\" \"$@\"\\n' \"$NOTIFIER_PY\" > \"$WORKSPACE_DIR/py\"; "
              "chmod +x \"$WORKSPACE_DIR/py\"; NOTIFIER_PY=\"$WORKSPACE_DIR/py\"", [], [AGENT]),
    "lost, and the background agent's time is over": (f"{LOSE}; looks 3; {DELEGATE.format('clear')}", DELEGATE.format("mark"), ["task-1.txt"], [AGENT, QUEUED]),
    "lost, and the core is on it between two turns": (LOSE, ENGAGED, [], [WORKING]),
    "lost, and the core was on it an hour ago": (LOSE, ENGAGED + "; " + ROW.format("$(( $(date +%s) - 3600 ))"), ["task-1.txt"], [QUEUED]),
    "lost on its way to a worker": (NOTE, f"{WORKER}; : > \"$DELIVERIES_DIR/w1/task-1.txt\"", ["task-1.txt"], [QUEUED]),
    "announced to a worker, and taken back from it since": (NOTE, WORKER, [], [GONE]),
    "announced to a worker, and accepted since": (NOTE, f"{WORKER}; : > \"$DELIVERIES_DIR/w1/task-1.accepted\"", [], [GONE]),
    "never announced: held, routed elsewhere, or another worker's": (":", "", [], []),
    "still being written": (":", "mv \"$TASKS_DIR/task-1.txt\" \"$TASKS_DIR/.task-1.txt.tmp\"", [], []),
}


# What each core shows. A suggestion is grey, and nobody typed it.
FOOT = "\n" + "─" * 40 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle){} · ← for agents\n"
TOP = "─" * 28 + " sutando-core ─\n"
DIM = "\x1b[38;5;246m❯\xa0\x1b[39m\x1b[2mrun the tests\x1b[22m"
GREY = "\x1b[38;5;246m❯\xa0\x1b[39m\x1b[38;5;246mrun the tests\x1b[39m"
CODEX = "\n\n\x1b[1m›\x1b[0m {}\n\n  gpt-5 · 90% left\n"
LIMIT = "  Usage limit reached · resets 5pm\n\n"
DIALOG = "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n  Esc to cancel · Tab to amend\n"
BELOW = "────────\n❯ {}\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n  Usage limit reached · Continuing automatically at 5pm\n"
MENU = "  You've hit your session limit · resets 5pm\n  What do you want to do?\n  ❯ 1. Stop and wait for limit to reset\n    2. Switch to usage credits\n  Enter to confirm · Esc to cancel\n"
TRUST = (REPO / "tests/fixtures/pane-claude-trust-question.txt").read_text(encoding="utf-8")      # captured from Claude Code 2.1.303
# Drafts of more than one row. The box grows with them, so its lower rule stands further down.
TYPED = {
    "two lines": "first line\n  second line",
    "many lines, some empty": "\n".join(["one", "", "  two", "", ""] + [f"  row {n}" for n in range(12)]),
    "an empty first line": "\n  a second line",
    "a rule of its own": "above\n  ────────────\n  below",
    "a pasted block, folded": "[Pasted text #1 +48 lines]",
    "words before and after a pasted block": "look at this: [Pasted text #1 +48 lines] and\n  tell me what is wrong",
    "a pasted block, spelled out": "def f(x):\n      return x + 1\n\n  print(f(2))",
    "yes and no": "Yes\n  No",
}
LONG = "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n" + "".join(f"    a file it would change: {n}\n" for n in range(20))
SCREENS = {
    "claude": {"nothing typed": TOP + "❯ " + FOOT.format(""), "a grey suggestion": TOP + GREY + FOOT.format(""),
               "a dim suggestion": TOP + DIM + FOOT.format(""), "a hint": TOP + DIM.replace("run the tests", "Press up to edit queued messages") + FOOT.format(""),
               "a draft behind a grey mark": TOP + DIM.replace("\x1b[2m", "") + FOOT.format(""), "a draft": TOP + "❯ a draft of the owner" + FOOT.format(""),
               "a limit": LIMIT + TOP + "❯ " + FOOT.format(""), "a draft under a limit": LIMIT + TOP + "❯ a draft of the owner" + FOOT.format(""), "nothing": "",
               "a limit below": BELOW.format(""), "a draft over a limit": BELOW.format("a draft of the owner"), "a limit's menu": MENU, "a dialog": DIALOG,
               **{f"typed: {what}": TOP + "❯ " + rows + FOOT.format("") for what, rows in TYPED.items()}, "the trust question": TRUST, "a question under a long list": LONG, "a page nobody knows": "Loading\n",
               "a turn": TOP + "❯ " + FOOT.format(" · esc to interrupt")},
    "codex": {"nothing typed": CODEX.format(""), "a grey suggestion": CODEX.format("\x1b[2mAsk Codex to do anything\x1b[0m"),
              "a draft": CODEX.format("a draft of the owner"), "left by automation": CODEX.format("/startup"), "a page nobody knows": "Loading\n", "nothing": "",
              "a turn": "• Working (3s • esc to interrupt)" + CODEX.format("")},
}
# As a real tmux gives them back, which is not as they are written here.
SCREENS = {name: shown(screens) for name, screens in SCREENS.items()}
HOLDS = {"a draft behind a grey mark": "a draft is on the screen", "a turn": "a turn is running", "a draft": "a draft is on the screen", "a draft under a limit": "a draft is on the screen", "a draft over a limit": "a draft is on the screen",
         **{f"typed: {what}": "a draft is on the screen" for what in TYPED}, "nothing": "the core's screen can't be read", "the trust question": "a question or a menu is on the screen",
         "a question under a long list": "a question or a menu is on the screen"}


def _function(source: str, name: str) -> str:
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}$", source, re.M | re.S).group(0)


class Lost(unittest.TestCase):
    def ran(self, name: str, does: str, there: str, interval: int = 1) -> "tuple[list[str], list[str], str]":
        source = NOTIFIERS[name].read_text(encoding="utf-8")
        loop = re.search(r"^while :; do\n(?:(?!^done).*\n)*?.*read_event.*\n(?:(?!^done).*\n)*^done < \"\$event_dir/events\"$", source, re.M).group(0)
        own = "\n".join(_function(source, n) for n in OWN)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for d in ("tasks/archive", "results", "state/inflight", "claims", "deliveries", "ev/queue", "ev/payload"):
                (ws / d).mkdir(parents=True)
            for n in (1, 2, 3):
                (ws / "tasks" / f"task-{n}.txt").write_text(f"id: task-{n}\nsource: x\ntask: hi\n")
            (ws / "screens").mkdir()
            for screen, pane in SCREENS[name].items():
                (ws / "screens" / screen).write_text(pane, encoding="utf-8")
            at = ws.as_posix()
            script = f'''set -euo pipefail
. "{ROOT}/src/read-event.sh"
eval "real_$(declare -f queue_lost_announcements)"
REPO="{ROOT}" LOOKS="{at}/looks"; : > "$LOOKS"
queue_lost_announcements() {{ real_queue_lost_announcements; echo >> "$LOOKS"; while [ -e "$WORKSPACE_DIR/hold" ]; do sleep 0.05; done; }}
looks() {{ local want=$(( $(wc -l < "$LOOKS") + $1 )); while [ "$(wc -l < "$LOOKS")" -lt "$want" ]; do sleep 0.05; done; }}
NOTIFIER_PY="{PY}" DISPATCH_PY="{ROOT}/src/delivery/task_dispatch.py" WORKSPACE_DIR="{at}" TASKS_DIR="{at}/tasks"
RESULTS_DIR="{at}/results" INFLIGHT_DIR="{at}/state/inflight" CLAIMS_DIR="{at}/claims" DELIVERIES_DIR="{at}/deliveries"
event_dir="{at}/ev" queue_dir="{at}/ev/queue" PAYLOAD_DIR="{at}/ev/payload" RETRY_POLL_SEC=1 RETRY_INTERVAL={interval} CORE_RUNTIME={name}
PANE_GATE_PY="{ROOT}/src/delivery/pane_gate.py" TMUX_SOCKET=x SESSION=x
show() {{ cp "$WORKSPACE_DIR/screens/$1" "$WORKSPACE_DIR/next"; mv "$WORKSPACE_DIR/next" "$WORKSPACE_DIR/screen"; }}
show "nothing typed"
core_screen() {{ echo "log: screen" >&3; cat "$WORKSPACE_DIR/screen"; }}; exec 3>&1
log_notifier() {{ echo "log: $*"; }}; mark_worker_stage() {{ :; }}; pickup_event() {{ :; }}; queue_retry_interval() {{ echo 1; }}; notifier_batch_enabled() {{ return 1; }}
{own}
process_announced_queue() {{
  local f
  [ ! -e "$WORKSPACE_DIR/drop" ] || rm "$WORKSPACE_DIR/drop" "$queue_dir"/*
  for f in "$queue_dir"/*; do
    [ -e "$f" ] || continue
    f="${{f##*/}}"
    [ ! -e "$RESULTS_DIR/$f" ] || continue
    if "$NOTIFIER_PY" "$DISPATCH_PY" head-abandoned "$RESULTS_DIR" "$f" "$(cat "$PAYLOAD_DIR/$f")"; then rm -f "$queue_dir/$f"; continue; fi
    [ "$(cat "$queue_dir/$f")" != typed ] || continue
    echo "ran: $f"; printf typed > "$queue_dir/$f"
  done
}}
{there or ":"}
ANNOUNCED_LOG="$event_dir/announced"; : > "$ANNOUNCED_LOG"; : > "$ANNOUNCED_LOG.read"
mkfifo "$event_dir/events"
( set +e; export {LOG}="$ANNOUNCED_LOG"; TASKS_DIR=""; . "{ROOT}/src/task-emit.sh"; {does}; looks 3 ) > "$event_dir/events" &
watcher_pid=$!
{loop}
'''
            done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.stderr, "")
        return [line[5:] for line in done.stdout.split("\n") if line.startswith("ran: ")], \
            re.findall(r"never arrived(; .*)", done.stdout), done.stdout

    def test_the_task_file_is_asked_for_where_it_is(self):
        for task, named, asked in (("task-1", "task-1.txt", "/in/box/task-1.txt"),
                                   ("task-1", "/ws/tasks/task-1.txt", "/ws/tasks/task-1.txt"),
                                   ("task-1", "C:/ws/tasks/task-1.txt", "C:/ws/tasks/task-1.txt"),
                                   ("task-1", "c:\\\\ws\\\\task-1.txt", "c:\\\\ws\\\\task-1.txt"),
                                   ("a\\task-1", "a\\task-1.txt", "/in/box/a\\task-1.txt")):     # a plain character outside Windows
            script = f'''. "{ROOT}/src/read-event.sh"
REPO=x WORKSPACE_DIR=x TASKS_DIR=/in/box NOTIFIER_PY=py
py() {{ printf '%s\\n' "$*" >&3; return 1; }}
exec 3>&2
core_has_lost_task "$1" || :
'''
            done = subprocess.run([BASH, "-c", script, "x", named], capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertIn(f" holder {task} --task-file {asked} --workspace", done.stderr, named)

    def test_every_case_for_claudes_notifier(self):
        self.every_case("claude", list(CASES))

    def test_every_case_for_codexs_notifier(self):
        # Codex draws no box, so there a question of its own is read as before.
        self.every_case("codex", [case for case in CASES if WINDOW not in CASES[case][3]])

    def every_case(self, name: str, cases: "list[str]") -> None:
        with ThreadPoolExecutor(8) as pool:                     # each only waits for time-outs
            done = list(pool.map(lambda case: self.ran(name, *CASES[case][:2]), cases))
        for case, (ran, said, out) in zip(cases, done):
            with self.subTest(notifier=name, case=case):
                self.assertEqual(sorted(ran), CASES[case][2], out)
                self.assertEqual(said, CASES[case][3], out)

    def test_a_line_that_waits_is_looked_at_less_and_less(self):
        nine, more = f"{LOSE}; looks 9", f"{LOSE}; looks 8; emit_dispatch_task_file task-2.txt; looks 9"
        gone = f"{LOSE}; looks 6; show 'nothing typed'; looks 6"
        with ThreadPoolExecutor(3) as pool:                     # the interval of 1000 seconds never passes here
            done = list(pool.map(lambda c: self.ran("codex", c[0], "show 'a draft'", interval=c[1]), ((nine, 1000), (more, 1000), (gone, 4))))
        for (ran, said, out), looks in zip(done, (4, 8)):
            self.assertEqual((said, out.count("log: screen")), ([DRAFT], looks), out)
        self.assertEqual(done[2][:2], (["task-1.txt"], [DRAFT, QUEUED]), "it is looked at again after the interval")

    def test_only_a_line_that_waits_alone_counts_for_the_owners_notice(self):
        """The count is kept for one task: behind another one in the queue it would start again at every look."""
        for queued, counted in (("", ["task-1.txt 77"]), ("task-2.txt", [])):
            with self.subTest(queued=queued), tempfile.TemporaryDirectory() as td:
                if queued:
                    (Path(td) / queued).touch()
                done = subprocess.run([BASH, "-c", f'queue_dir="{td}"; core_incarnation() {{ echo 77; }}; note_composer_block() {{ echo "$*"; }}\n'
                                       + _function(NOTIFIERS["claude"].read_text(encoding="utf-8"), "lost_line_meets_draft") + "\nlost_line_meets_draft task-1.txt"],
                                      capture_output=True, text=True, encoding="utf-8", timeout=60)
                self.assertEqual((done.returncode, done.stdout.split("\n")[:-1]), (0, counted), done.stderr)

    def test_what_on_the_screen_holds_a_lost_line_back(self):
        for name, screens in SCREENS.items():
            for screen, pane in screens.items():
                with self.subTest(notifier=name, screen=screen), tempfile.TemporaryDirectory() as td:
                    (Path(td) / "pane").write_text(pane, encoding="utf-8")
                    source = NOTIFIERS[name].read_text(encoding="utf-8")
                    own = re.search(r"^CORE_RUNTIME=.*$", source, re.M).group(0) + "\n" + (
                        _function(source, "capture_view_esc") + "\ncore_screen() { capture_view_esc; }" if name == "claude" else _function(source, "core_screen"))
                    done = subprocess.run([BASH, "-c", f'. "{ROOT}/src/read-event.sh"\n'
                                           f'tmux() {{ echo "$*" >> "{td}/asked"; cat "{td}/pane"; }}; core_target() {{ echo x; }}\n'
                                           f'NOTIFIER_PY="{PY}" PANE_GATE_PY="{ROOT}/src/delivery/pane_gate.py" WORKSPACE_DIR="{td}"\n'
                                           f'TMUX_SOCKET=x SESSION=x TARGET=x\n{own}\nscreen_holds_lost_line'], capture_output=True, text=True, encoding="utf-8", timeout=60)
                    self.assertEqual((done.stdout.strip(), done.returncode), (HOLDS[screen], 0) if screen in HOLDS else ("", 1), done.stderr)
                    self.assertIn(" -e ", (Path(td) / "asked").read_text(encoding="utf-8"), "without its colours a grey suggestion reads as a draft")

    @unittest.skipIf(WINDOWS, "it needs process groups and links")
    def test_each_whole_notifier_queues_a_lost_line_once_no_draft_is_there(self):
        def one(case):
            with tempfile.TemporaryDirectory() as td:
                try:
                    self.whole(*case, Path(td).resolve())
                except AssertionError as exc:
                    raise AssertionError(f"{case}: {exc}") from exc
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(one, [(name, screen) for name in NOTIFIERS for screen in ("nothing typed", "a grey suggestion", "a draft")]
                          + [("claude", "a dim suggestion")]))

    def until(self, notifier, there, ws: Path) -> None:
        end = time.monotonic() + 60
        while not there() and notifier.poll() is None and time.monotonic() < end:
            time.sleep(0.1)
        self.assertTrue(there(), (ws / "out").read_text(encoding="utf-8"))

    def whole(self, name: str, screen: str, ws: Path) -> None:
        for d in ("repo/src", "tasks", "results", "state", "bin", "tmp"):
            (ws / d).mkdir(parents=True)
        (ws / "tasks" / "task-1.txt").write_text("id: task-1\nsource: x\ntask: hi\n")
        (ws / "pane").write_text(SCREENS[name][screen], encoding="utf-8")
        (ws / "keys").touch(), (ws / "watcher").touch()
        for entry in REPO.iterdir():
            if entry.name != "src":
                (ws / "repo" / entry.name).symlink_to(entry)
        for entry in (REPO / "src").iterdir():
            if entry.name != "watch-tasks-stream.sh":
                (ws / "repo/src" / entry.name).symlink_to(entry)
        watch = ws / "repo/src/watch-tasks-stream.sh"      # it notes the line, and the line is lost
        watch.write_text(f"#!/bin/bash\necho $$ > '{ws}/watcher'\necho 'TASK_FILE: task-1.txt' >> \"$SUTANDO_ANNOUNCED_LOG\"\nexec sleep 100\n")
        tmux = ws / "bin/tmux"                             # like the real one, it leaves the colours out unless asked with -e
        tmux.write_text(f"""#!/bin/bash
case "$*" in
  *send-keys*) echo "$*" >> '{ws}/keys' ;;
  *capture-pane*" -e"*) cat '{ws}/pane' ;;
  *capture-pane*) LC_ALL=C sed $'s/\\x1b\\[[0-9;]*m//g' '{ws}/pane' ;;
  *list-windows*) echo 0 ;;
  *pane_id*) echo %1 ;;
  *pane_pid*) echo {os.getpid()} ;;
  *window_height*) echo 40 ;;
esac
""")
        (ws / "bin/osascript").write_text("#!/bin/bash\n")   # no real notice from a test
        watch.chmod(0o755), tmux.chmod(0o755), (ws / "bin/osascript").chmod(0o755)
        env = isolated_child_env(PATH=f"{ws}/bin:/usr/bin:/bin", TMPDIR=f"{ws}/tmp", SUTANDO_WORKSPACE_DIR=str(ws), SUTANDO_TASKS_DIR=f"{ws}/tasks",
                                 SUTANDO_RESULTS_DIR=f"{ws}/results", SUTANDO_TMUX_SOCKET=f"{ws}/sock", SUTANDO_TMUX_SESSION="a-test",
                                 SUTANDO_NOTIFIER_RETRY_POLL_SEC="1", SUTANDO_NOTIFIER_RETRY_INTERVAL="1", SUTANDO_NOTIFIER_CORE_READY_TIMEOUT="2",
                                 SUTANDO_PY=sys.executable)
        if name == "codex":                                # a worker's: the core's own types only with a live observer beside it
            (ws / "deliver.py").touch()
            env.update(SUTANDO_INSTANCE_ID="w1", SUTANDO_POOL_DELIVERY_SCRIPT=f"{ws}/deliver.py")
        with open(ws / "out", "w", encoding="utf-8") as out:
            notifier = popen_bound([BASH, str(ws / "repo/src/agent" / name / "cli/task-notifier.sh")], env=env, stdout=out, stderr=out)
        try:
            if screen == "a draft":
                self.until(notifier, lambda: DRAFT in (ws / "out").read_text(encoding="utf-8"), ws)
                if name == "claude":                                # the owner's notice, as for a queued task
                    self.until(notifier, lambda: "delivery blocked" in (ws / "out").read_text(encoding="utf-8"), ws)
                time.sleep(4)                                       # a few more looks
                self.assertEqual((ws / "out").read_text(encoding="utf-8").count("delivery blocked"), int(name == "claude"))
                self.assertNotIn(QUEUED, (ws / "out").read_text(encoding="utf-8"))
                self.assertEqual((ws / "keys").read_text(encoding="utf-8"), "", "no key goes to a screen with a draft")
                (ws / "next").write_text(SCREENS[name]["nothing typed"], encoding="utf-8")
                os.replace(ws / "next", ws / "pane")
            self.until(notifier, lambda: "task-1.txt" in (ws / "keys").read_text(encoding="utf-8"), ws)
            self.assertEqual((ws / "out").read_text(encoding="utf-8").count("never arrived" + QUEUED), 1)
            self.assertEqual((ws / "out").read_text(encoding="utf-8").count(DRAFT), int(screen == "a draft"))
        finally:
            for pid in [notifier.pid] + [int(p) for p in (ws / "watcher").read_text(encoding="utf-8").split()]:     # each leads a group of its own
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            notifier.wait()

    @unittest.skipIf(WINDOWS, "it needs process groups and links")
    def test_the_watcher_keeps_the_log_to_itself(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for d in ("tasks", "results", "state", "bin"):
                (ws / d).mkdir()
            (ws / "tasks" / "task-1.txt").write_text("id: task-1\nsource: x\ntask: hi\n")
            (ws / "bin" / "fswatch").write_text(f"#!/bin/bash\nenv > '{ws}/env.tmp'; mv '{ws}/env.tmp' '{ws}/env'; exec sleep 60\n")
            (ws / "bin" / "fswatch").chmod(0o755)
            env = isolated_child_env(PATH=f"{ws}/bin:/usr/bin:/bin", TMPDIR=td, SUTANDO_WORKSPACE_DIR=td, SUTANDO_ANNOUNCED_LOG=f"{ws}/announced",
                                     SUTANDO_PY=sys.executable)
            watcher = popen_bound([BASH, str(REPO / "src/watch-tasks-stream.sh"), f"{ws}/tasks", "--role", "standby", "--inbox", f"{ws}/tasks"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
            try:
                end = time.monotonic() + 60
                while not (ws / "env").exists() and watcher.poll() is None and time.monotonic() < end:
                    time.sleep(0.05)
                self.assertTrue((ws / "env").exists(), "the watcher started its fswatch")
                self.assertNotIn("SUTANDO_ANNOUNCED_LOG", (ws / "env").read_text(encoding="utf-8"))
                self.assertEqual((ws / "announced").read_text(encoding="utf-8"), "TASK_FILE: task-1.txt\n", "it still notes what it announces")
            finally:
                os.killpg(watcher.pid, signal.SIGKILL)
                watcher.communicate()


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
