#!/usr/bin/env python3
"""Interrupt the turn a Stop names: one Escape to the core's pane, only when that pane's open turn
is on exactly the stopped task. Every other case stays cooperative (the queued CANCEL_INSTRUCTION
is read when the turn ends).

The pane names its open turn (`turns.PANE_OPTION`, stamped by this skill's hook), and the turn's
record says which tasks its prompt named and which dialog it is parked on. The Escape goes when
the turn is on the stopped task alone and the pane is mid-turn or showing a dialog. Anything
unreadable or unrecorded sends nothing. The key is fenced on the same turn id, so a turn that
ended meanwhile gets no key.
One Escape per task, ever (a try whose key was withheld is none); each decision is logged to stderr and as an owner row.
A stop for a task the server closed as terminal because it was answered sends no Escape: the
turn is finishing that answer, and Claude Code would take the Escape as the person's Stop and refuse
every plugin prompt until someone types. A close with no reason counts as answered (the reply
landing is what closes a task mid-turn); any other reason, an expiry among them, is escaped as
before, since fencing its result does not stop the local work. The control task is still read.
A stop that only ends a run because the server issued a newer run of the same task sends no Escape either:
the turn is doing that very task. That holds only when the newer run comes to the same holder within
REPLACED_WAIT_S; in another agent's hands, or on another computer, two would do the work, so this turn is stopped.
The turn's record goes on naming the run it began with: a later stop for the newer run is for that turn too.

After its own Escape this types the next announcement, the control task's, through the shared sender:
Claude Code refuses every plugin prompt after an Escape until something is typed. An own-stop mark tells
the task-watch Mod that this one was no person's; it is confirmed only once the key went out.

The stop is then ruled, from a durable record this skill's hook re-checks at every turn end: once
the core has answered the control task, a stopped task with no result is CANCELLED, one with a
ready result is left to delivery, and one whose result is still pending waits. Unanswered for an
hour, it is CANCELLED as it would be with the switch off. A task a pool worker holds gets its stop
routed to that worker's inbox, where the worker's own watcher runs this.

The skill's `on_stop_requested` handler: exit 0 takes the stop, 1 leaves it to the watcher.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import turns
from activity_bus import ActivityStore, LifecycleTransition, trusted_cancel_target
from activity_rows import append as append_row
from activity_rows import task_from_file
from delivery.pane_gate import AWAIT_HINT, deliver, live_tail, turn_status
from delivery.session_account_gate import shown as account_screen_shown
from delivery.task_dispatch import has_ready_result, is_wake_turn, worker_holds
from file_lock import locked_file
from local_task_protocol import RUN_SEPARATOR, iter_result_candidates, split_run_id, valid_local_task_id
from safe_number import finite
from skill_config import enabled as config_enabled
from host_bash import bash_exe  # noqa: E402
from tmux_pane_keys import fence_keys_argv
from workspace_default import resolve_workspace

ESC_PROMPT = re.compile(r"esc to interrupt", re.I)
# The exact text the bridge writes for a `task_already_terminal` close (no structured field carries it):
# remote_gateway_bridge._closed_why, inside task_attempts.cancel_task_text's "(<reason>)".
SERVER_CLOSED = re.compile(r"^task: CANCEL_INSTRUCTION: stop processing \S+ if still in flight "
                           r"\(closed on the server \(task_already_terminal(?:, ([^()\n]*))?\)\)", re.M)
# The broker's terminal reasons that mean the task was answered; any other one is escaped.
ANSWERED_REASONS = frozenset({"completed", "complete", "answered", "replied", "succeeded", "done"})
# The bridge's words for a run a newer one replaces (remote_gateway_bridge._stop_run), and for one the server calls stale
# (_fence_owes), which comes first. The newer run is still on its way then, to this session or to another holder.
REPLACED = re.compile(r"^task: CANCEL_INSTRUCTION: stop processing \S+ if still in flight \((?:(a newer generation of this task "
                      r"runs as its own run)|stale_execution_generation)\)", re.M)
REPLACED_WAIT_S = 30.0
# With a worker pool the router hands a new task on within this long; until then nobody holds it.
ROUTED_S = 3.0
# How long our line is tried again after our own Escape, while something stands in its way.
RESUME_EVERY_S, RESUME_MAX_S = 10.0, 300.0
OWN_STOP = "own-stop."
CONFIRM_POLL_S = 2.0
CONFIRM_MAX_S = 3600.0
MARKER_DIR = ("state", "stop-interrupts")
RULING = ".ruling.json"
ENABLE_KEY = "SUTANDO_STOP_INTERRUPT"
_CONTROL_ID = re.compile(r"task-ctl-[0-9]+-[0-9a-f]{6}(-[A-Za-z0-9_-]{1,64})?")
MANIFEST = Path(__file__).resolve().parents[1] / "manifest.json"
CONFIG_SH = Path(__file__).resolve().parents[3] / "scripts" / "sutando-config.sh"


def enabled(environ=None) -> bool:
    """The skill's switch: environment, then this manifest; off when unreadable."""
    return config_enabled(ENABLE_KEY, MANIFEST, environ)


def mid_turn(pane_text: str | None) -> bool:
    """A turn is running: the pane's last turn row is a live spinner, and its status line (that row
    or the footer below it) says `esc to interrupt`. The same words printed above it are history."""
    lines = (pane_text or "").splitlines()
    status = turn_status(lines)
    return status is not None and any(ESC_PROMPT.search(ln) for ln in status)


def live_dialog(pane_text: str | None) -> bool:
    """A dialog below the pane's last turn row is waiting for a key; never the session-account screen,
    where Escape exits the CLI."""
    if not pane_text or account_screen_shown(pane_text):
        return False
    return any(AWAIT_HINT.search(ln) for ln in live_tail(pane_text.splitlines()))


def _session() -> str:
    return os.environ.get("SUTANDO_TMUX_SESSION") or "sutando-core"


def _tui_requirements(workspace: Path, session: str) -> tuple:
    """The manager and the session's open TUI requirements; (None, []) without a readable store."""
    try:
        from hitl.cards import manager_for
        manager = manager_for(workspace)
        return manager, [r for r in manager.active()
                         if (r.subject or {}).get("source") == "tui" and (r.subject or {}).get("session") == session]
    except Exception:
        return None, []


def _expire(manager, reqs: list) -> int:
    n = 0
    for r in reqs:
        try:
            manager.expire(r.id)
            n += 1
        except Exception:
            pass
    return n


def closed_as_answered(control_text: str | None) -> bool:
    """The stop is the bridge's for a task the broker closed as terminal with no reason, or with one
    that names an answer. An expiry, or any reason not listed, is not."""
    m = SERVER_CLOSED.search(control_text or "")
    return bool(m) and (m.group(1) is None or m.group(1).strip().lower() in ANSWERED_REASONS)


def replaced(control_text: str | None) -> str:
    """"known" when the bridge has the newer run this stop makes room for, "maybe" for a run the server calls stale,
    "" for every other stop."""
    m = REPLACED.search(control_text or "")
    return "" if not m else "known" if m.group(1) else "maybe"


def newer_run(tasks_dir: Path, target: str) -> str | None:
    """The latest run of the target's task in this inbox, waiting or taken; None without one after the target."""
    try:
        base, mine = split_run_id(target)
        names = [p.name.split(".", 1)[0] for p in tasks_dir.iterdir() if p.name.startswith(base + RUN_SEPARATOR)]
    except (OSError, ValueError):
        return None
    latest = None
    for name in names:
        try:
            of, seq = split_run_id(name)
        except ValueError:
            continue
        if of == base and seq > mine:
            latest, mine = name, seq
    return latest


def _holder(tasks_dir: Path, task_id: str) -> str:
    """Who holds a task of this inbox: the name its file carries, "a pool worker", or "" for the inbox's own session."""
    for p in tasks_dir.iterdir():
        stem, _, state = p.name.partition(".")
        if stem == task_id and state.startswith(("assigned-", "claimed-")):
            return state.split("-", 1)[1]
    pool = tasks_dir.parent / "deliveries"
    return "a pool worker" if tasks_dir.parent.name != "deliveries" and worker_holds(pool, f"{task_id}.txt") else ""


def wait_for_newer_run(tasks_dir: Path, target: str, *, sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> str | None:
    """The newer run of the target's task once it is here and its holder is the target's own; None when none came in
    time, when another agent holds it, or when that cannot be told."""
    deadline = clock() + REPLACED_WAIT_S
    while not (found := newer_run(tasks_dir, target)):
        if clock() >= deadline:
            return None
        sleep(1.0)
    try:
        if (tasks_dir.parent / "deliveries").is_dir() and not _holder(tasks_dir, found):
            sleep(ROUTED_S)
        return found if _holder(tasks_dir, found) == _holder(tasks_dir, target) else None
    except Exception:
        return None


def same_work(run: str, target: str) -> bool:
    """A turn on `run` is on the target's work: the same run, or an earlier run of the same task, which it replaced."""
    try:
        (base, mine), (of, last) = split_run_id(run), split_run_id(target)
    except ValueError:
        return run == target
    return base == of and mine <= last


def decide(target: str, *, turn, pane_text: str | None, held_elsewhere: bool = False,
           finished: str | None = None) -> tuple[bool, str]:
    """(send Escape?, why), before the at-most-once claim. `turn` is the pane's open turn record:
    None for no open turn, turns.UNKNOWN when it cannot be read or no hook recorded it."""
    if finished:
        return False, finished
    if held_elsewhere:
        return False, "a pool worker holds it; the stop is routed to that worker, whose watcher interrupts it"
    if turn is None:
        return False, "no turn is open in the pane"
    if not isinstance(turn, dict) or not isinstance(turn.get("tasks"), list):
        return False, "the pane's turn cannot be read"
    if turn.get("ended"):
        return False, "the pane's turn has ended"
    if pane_text is None:
        return False, "the pane could not be read"
    if account_screen_shown(pane_text):
        return False, "the pane asks which account the session belongs to, where Escape would close Claude Code"
    tasks = turn["tasks"]
    others = [t for t in tasks if not same_work(t, target)]
    if others:
        return False, f"the turn is on {others[0]}" + (" too" if len(others) < len(tasks) else "")
    if not tasks:
        return False, "the turn is on no task"  # a dialog naming the file may be any turn's
    if live_dialog(pane_text):
        return True, "a dialog in the pane holds this task's turn"
    if mid_turn(pane_text):
        return True, "the pane is mid-turn on this task"
    return False, "no turn is running in the pane"


def _held_elsewhere(workspace: Path, tasks_dir: Path, target: str) -> bool:
    deliveries = workspace / "deliveries"
    try:
        if tasks_dir.parent == deliveries:  # a worker's own inbox: it holds what it was handed
            return not any(p.name.startswith(target + ".") for p in tasks_dir.iterdir())
        return worker_holds(deliveries, f"{target}.txt")
    except Exception:
        return True                         # unreadable pool state: never Escape a pane that may not be on it


def _claim(workspace: Path, target: str) -> bool:
    """True the first time for this task: the marker makes the Escape at-most-once."""
    d = workspace.joinpath(*MARKER_DIR)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(d / target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except FileExistsError:
        return False


def _pane_target(sock: str, run: Callable) -> str | None:
    if os.environ.get("SUTANDO_TMUX_PANE"):
        return os.environ["SUTANDO_TMUX_PANE"]
    session = _session()
    window = os.environ.get("SUTANDO_TMUX_WINDOW") or ""
    if window.isdigit():                    # the launcher names the core's window: a heal may leave a sibling lower
        return f"={session}:{window}"
    out = run(["tmux", "-S", sock, "list-windows", "-t", f"={session}", "-F", "#{window_index}"])
    idx = sorted(int(x) for x in (out or "").split() if x.isdigit())
    return f"={session}:{idx[0]}" if idx else None


def _pane_turn(sock: str, pane: str, run: Callable):
    """The pane's open turn id; "" when none is open; None when the pane cannot be read."""
    out = run(["tmux", "-S", sock, "display-message", "-p", "-t", pane, "#{%s}" % turns.PANE_OPTION])
    return None if out is None else out.strip()


def _turn(workspace: Path, pid):
    if pid == "":
        return None
    return turns.read(workspace, pid) or turns.UNKNOWN if pid and turns.PROMPT_ID.match(pid) else turns.UNKNOWN


def _run(argv: list) -> str | None:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def _socket(run: Callable) -> str | None:
    """The core's tmux socket, resolved as the launcher resolves it: the canonical
    SUTANDO_TMUX_SOCKET, then the legacy SUTANDO_TMUX_SOCK, then the config helper."""
    for name in ("SUTANDO_TMUX_SOCKET", "SUTANDO_TMUX_SOCK"):
        if os.environ.get(name):
            return os.environ[name]
    out = run([bash_exe(), str(CONFIG_SH), "tmux-socket"])
    return (out.strip() or None) if out else None


def _where(sock: str, pane: str, run: Callable) -> "tuple[str, str, str, str] | None":
    """(the tmux server's pid, the pane's id, its session's name, the pid of the pane's own process)."""
    out = run(["tmux", "-S", sock, "display-message", "-p", "-t", pane, "#{pid}\t#{pane_id}\t#{session_name}\t#{pane_pid}"])
    parts = (out or "").strip().split("\t")
    return tuple(parts) if len(parts) == 4 and re.fullmatch(r"%\d+", parts[1]) else None


def mark_path(workspace: Path, where) -> Path:
    return workspace.joinpath(*MARKER_DIR) / f"{OWN_STOP}{where[0]}-{where[1][1:]}.json"


def _mark(workspace: Path, where, target: str, sent: bool) -> None:
    """Our own Escape for this pane: written before the key, confirmed after it. The Mod uses one up per stopped turn."""
    f = mark_path(workspace, where)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"server": where[0], "pane": where[1], "task": target, "sent": sent, "at": time.time()}), encoding="utf-8")
    os.replace(tmp, f)


def _careful(sock: str, where, stopped: str) -> Callable:
    """Runs the shared sender in its strict way: Enter only while the box holds exactly our line, since a person may begin
    to type right after our Escape. It takes a session's name, and types into the window in front: so right before each
    key that must still be the pane of the stopped turn, on the same tmux server, with no newer turn, and with the same process: a session started anew in the pane keeps the rest."""
    seen = "#{pid} #{pane_id} #{pane_pid} #{%s}" % turns.PANE_OPTION
    ours = "|".join(shlex.quote(f"{where[0]} {where[1]} {where[3]} {turn}") for turn in (stopped, ""))
    still = f'case "$(tmux -S {shlex.quote(sock)} display-message -p -t {shlex.quote(where[2])} {shlex.quote(seen)})" in {ours}) ;; *) exit 1 ;; esac'
    return lambda argv, **kw: subprocess.run([*argv, "--only-while", still], **kw)


def resume(control_id: str, target: str, *, stopped: str, workspace: Path, tasks_dir: Path, sock: str, where, send: Callable = deliver, run: Callable = _run,
           log: Callable[[str], None] = lambda m: print(m, file=sys.stderr),
           sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> bool:
    """After our own Escape: type the control task's announcement, which ends the engine's Stop and starts the next turn.
    Tried again while something stands in its way; given up once that task is answered or a new turn has begun. A turn
    stopped before its first output leaves its prompt in the input box: exactly the watcher's own line for the stopped
    task is taken out of it, once; any other text stays untouched. `stopped`: the turn the Escape ended, whose id the
    pane keeps; only another id is a new turn, never a read that failed."""
    deadline, cleared, careful = clock() + RESUME_MAX_S, False, _careful(sock, where, stopped)
    while True:
        if _result_state(workspace, control_id) is not None or _pane_turn(sock, where[1], run) not in (stopped, "", None):
            return True                     # somebody, or something else, went on already
        try:
            out = send(f"TASK_FILE: {control_id}.txt", where[2], "claude", socket_path=sock, refuse_if_pending=True, runner=careful)
            code, why = out.code, out.message
            if code == 5 and not cleared:
                # 0 took it out, 5 found other text; after anything else, as another window in front, it is asked again.
                end = send(f"TASK_FILE: {target}.txt", where[2], "claude", socket_path=sock, clear_own=True, runner=careful).code
                cleared = end in (0, 5)
                if end == 0:
                    continue
        except (OSError, subprocess.SubprocessError) as e:
            code, why = None, type(e).__name__
        if code == 0:
            log(f"stop-interrupt: {control_id}: typed as the next message")
            return True
        # After 9 and 125 it may stand there, or be sent: never a second one. After 10 it was taken out again, unsent.
        if code in (9, 125) or clock() >= deadline:
            log(f"stop-interrupt: {control_id}: could not be typed after the stop ({why})")
            return False
        sleep(RESUME_EVERY_S)


def interrupt(target: str, *, workspace: Path, tasks_dir: Path, run: Callable = _run,
              log: Callable[[str], None] = lambda m: print(m, file=sys.stderr),
              now: float | None = None, closed_as_answered: bool = False, replaced_by: str = "",
              then: "Callable[[str, tuple, str, str], None] | None" = None) -> bool:
    """Decide, send at most one fenced Escape, and log the decision. True when Escape was sent; `then` is called
    with the socket, the pane, the run the turn began with and the turn's id once it was. `replaced_by`: the newer run of the same task that ends this one."""
    now = time.time() if now is None else now
    sock = _socket(run)
    if not sock:
        log(f"stop-interrupt: {target}: no tmux socket resolved; left the turn to finish")
        return False
    finished = ("it already has its result, or one being written"
                if _result_state(workspace, target) is not None
                else "the server closed it as answered (task_already_terminal); the turn is finishing its answer"
                if closed_as_answered
                else f"a newer run of the same task takes its place ({replaced_by}); the turn goes on with it"
                if replaced_by else None)
    held = _held_elsewhere(workspace, tasks_dir, target)
    pane = _pane_target(sock, run) if not (finished or held) else None
    pid = _pane_turn(sock, pane, run) if pane else None
    turn = _turn(workspace, pid) if pane else None
    look = lambda: run(["tmux", "-S", sock, "capture-pane", "-p", "-J", "-t", pane])
    text = look() if pane else None
    send, why = decide(target, turn=turn, pane_text=text, held_elsewhere=held, finished=finished)
    if send and (_turn(workspace, pid) != turn or _result_state(workspace, target) is not None):
        send, why = False, "its turn changed while the pane was read"
    if send and not _claim(workspace, target):
        send, why = False, "already interrupted once for this task"
    on = turn["tasks"][0] if send else target
    if send:
        manager, reqs = _tui_requirements(workspace, _session())
        where = _where(sock, pane, run)
        if where:
            _mark(workspace, where, on, False)
        fence = "#{==:#{%s},%s}" % (turns.PANE_OPTION, pid)
        # A person's Escape leaves the pane's turn id: only the screen shows that the turn is over. One missed look is no sign of it.
        still = decide(target, turn=turn, pane_text=look() or look())[0]
        sent = still and run(fence_keys_argv(sock, pane, fence, "Escape")) is not None
        if where and sent:
            _mark(workspace, where, on, True)
        elif where:
            mark_path(workspace, where).unlink(missing_ok=True)
        if not sent:                        # no key went: the same stop, sent again, is decided anew
            workspace.joinpath(*MARKER_DIR, target).unlink(missing_ok=True)
        why = why if sent else f"{why}, but the key was not sent (the turn moved on, or tmux failed)"
        send = sent
        if send and reqs:
            why = f"{why}; {_expire(manager, reqs)} terminal prompt card(s) expired"
    line = f"Stop: {'interrupted the running turn' if send else 'left the turn to finish'} ({why})"
    log(f"stop-interrupt: {target}: {line}")
    _log_row(workspace, tasks_dir, target, line, now)
    if send and where and then:
        then(sock, where, on, pid)
    return send


def _log_row(workspace: Path, tasks_dir: Path, target: str, line: str, now: float) -> None:
    task, room = {"id": target}, None
    try:
        task, room = task_from_file(tasks_dir / f"{target}.txt")
    except OSError:
        pass
    try:
        append_row(line, kind="notice", room=room, task=task, workspace=workspace, audience="owner", ts=now)
    except (OSError, ValueError):
        pass


def _mtime(path) -> "float | None":
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _result_state(workspace: Path, task_id: str) -> "str | None":
    """"ready" when the task has a deliverable result (the shared readiness walk, live or archived,
    a wake turn's own only), "pending" when one of its turn exists but is not ready yet (blank,
    being written, or unreadable), None when it has none."""
    from connections import task_home
    home = task_home(task_id, workspace)
    results, task_file = home["results"], home["tasks"] / f"{task_id}.txt"
    if has_ready_result(results, f"{task_id}.txt", task_file=task_file):
        return "ready"
    since = _mtime(task_file) if is_wake_turn(task_file) else None
    for c in iter_result_candidates(results, task_id):
        written = _mtime(c)
        if since is None or written is None or written >= since:
            return "pending"
    return None


def _rulings(workspace: Path) -> Path:
    return workspace.joinpath(*MARKER_DIR)


def open_ruling(workspace: Path, target: str, control_id: str, now: float | None = None) -> None:
    """Record that the stop waits on its ruling; it outlives this process."""
    d = _rulings(workspace)
    d.mkdir(parents=True, exist_ok=True)
    rec = {"target": target, "control": control_id, "at": time.time() if now is None else now}
    tmp = d / f".{target}{RULING}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(rec), encoding="utf-8")
    os.replace(tmp, d / f"{target}{RULING}")


def valid_control_id(control) -> bool:
    """A control task's id: a local task id, or the bridge's `task-ctl-…` (an instance's name may
    carry `_`); either way one whose result can be looked up."""
    return type(control) is str and (valid_local_task_id(control) or bool(_CONTROL_ID.fullmatch(control)))


def _valid_ruling(rec, f: Path) -> bool:
    """Exactly the record open_ruling writes, under its own task's name."""
    return (type(rec) is dict and set(rec) == {"target", "control", "at"}
            and type(rec["target"]) is str and valid_local_task_id(rec["target"])
            and valid_control_id(rec["control"])
            and finite(rec["at"]) is not None
            and f.name == f"{rec['target']}{RULING}")


def rule(workspace: Path, rec: dict, now: float,
         log: Callable[[str], None] = lambda m: print(m, file=sys.stderr)) -> "str | None":
    """"cancelled" (CANCELLED on the bus), "finished" (left to delivery), or None to wait."""
    target = rec["target"]
    state = _result_state(workspace, target)
    if state == "ready":
        log(f"stop-interrupt: {target}: the core finished it despite the Stop")
        return "finished"
    late = now - finite(rec["at"]) >= CONFIRM_MAX_S
    if state == "pending" and not late:
        return None                         # an answer may be on its way: never ruled a stop yet
    if _result_state(workspace, rec["control"]) != "ready" and not late:
        return None
    from connections import task_home
    own = task_home(target, workspace)["own"]
    if not late and (own or _held_elsewhere(workspace, workspace / "tasks", target)):
        return None                         # a pool worker may still answer it
    reason = "stopped" if not late else "stopped; the stop was not answered within the hour"
    ActivityStore(workspace).apply(LifecycleTransition(target, "CANCELLED", reason=reason))
    log(f"stop-interrupt: {target}: {reason}")
    return "cancelled"


def sweep(workspace: Path, now: float | None = None, only: str | None = None,
          log: Callable[[str], None] = lambda m: print(m, file=sys.stderr)) -> "dict[str, str]":
    """Rule every waiting stop (or only one); a ruled stop's record is removed."""
    now = time.time() if now is None else now
    d, out = _rulings(workspace), {}
    if not d.is_dir():
        return out
    with locked_file(d / ".rulings.lock", create_mode=0o600):
        for f in sorted(d.glob(f"*{RULING}")):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
                if not _valid_ruling(rec, f):
                    raise ValueError("not a ruling this skill wrote")
                if only is not None and rec["target"] != only:
                    continue
                verdict = rule(workspace, rec, now, log)
            except (OSError, ValueError) as e:
                log(f"stop-interrupt: {f.name}: not ruled, left as it is ({e})")
                continue
            if verdict:
                out[rec["target"]] = verdict
                f.unlink(missing_ok=True)
    return out


def confirm(target: str, *, workspace: Path, sleep: Callable = time.sleep, clock: Callable = time.monotonic,
            max_s: float = CONFIRM_MAX_S) -> "str | None":
    """Poll this stop's ruling for a while; past that, the hook's sweep at each turn end rules it."""
    deadline = clock() + max_s
    while True:
        verdict = sweep(workspace, only=target).get(target)
        if verdict or clock() >= deadline:
            return verdict
        sleep(CONFIRM_POLL_S)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="stop_interrupt.py")
    ap.add_argument("target")
    ap.add_argument("--tasks-dir", required=True)
    ap.add_argument("--workspace")
    ap.add_argument("--control-file", required=True, help="the CANCEL_INSTRUCTION task: its answer rules the stop")
    ap.add_argument("--work", action="store_true", help="the detached half: interrupt, then rule")
    ap.add_argument("--closed-as-answered", action="store_true",
                    help="set by the first half: the stop is for a task the server closed as answered")
    ap.add_argument("--replaced", choices=("known", "maybe"), default="",
                    help="set by the first half: the stop is for a run a newer run of the same task replaces, or may")
    a = ap.parse_args(argv)
    workspace = Path(a.workspace) if a.workspace else resolve_workspace()
    if a.work:
        control, tasks_dir = Path(a.control_file).stem, Path(a.tasks_dir)
        try:
            by = wait_for_newer_run(tasks_dir, a.target) or "" if a.replaced else ""
            interrupt(a.target, workspace=workspace, tasks_dir=tasks_dir, closed_as_answered=a.closed_as_answered, replaced_by=by,
                      then=lambda sock, where, on, pid: resume(control, on, stopped=pid, workspace=workspace, tasks_dir=tasks_dir, sock=sock, where=where))
        except Exception as e:              # advisory: a Stop still completes cooperatively
            print(f"stop-interrupt: {a.target}: skipped ({e})", file=sys.stderr)
        confirm(a.target, workspace=workspace)
        return 0
    if not enabled() or not valid_local_task_id(a.target):
        return 1
    control = Path(a.control_file)
    try:
        text = control.read_text(encoding="utf-8", errors="replace")
        trusted = trusted_cancel_target(text, control.name)
    except OSError as e:
        print(f"stop-interrupt: {a.target}: not taken ({e})", file=sys.stderr)
        return 1
    if trusted != a.target or not valid_control_id(control.stem):
        print(f"stop-interrupt: {a.target}: not taken (not a stop from a trusted source)", file=sys.stderr)
        return 1
    open_ruling(workspace, a.target, control.stem)
    # Read here, from the file just trusted: the core may archive it before the detached half runs.
    closed = ["--closed-as-answered"] if closed_as_answered(text) else ["--replaced", replaced(text)] if replaced(text) else []
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *(argv or sys.argv[1:]), "--work", *closed,
                      "--workspace", str(workspace)], start_new_session=True, stdin=subprocess.DEVNULL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
