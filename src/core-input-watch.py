#!/usr/bin/env python3
"""core-input-watch.py — the core supervisor MONITOR (M1).

The detached bundled core runs Claude Code's interactive TUI with no TTY. Most
first-run gates are pre-seeded so the core never stops on them, but some
interactions inherently need the user (/login) or can't be predicted (a
mid-session permission request, a model/selection prompt, an unknown dialog).
With no TTY the core silently BLOCKS, "alive but stuck".

This is the MONITOR layer of the core supervisor (design: notes/design-core-
supervisor.md). Each tick it writes a single `state/core-supervisor.json` the
desktop app reads for BOTH its status display AND the "Action needed" banner. It
never acts; PREVENT (seeds), AUTO-ANSWER, ESCALATE (the banner), and RECOVER
(restart) are the other layers.

Relationship to runtime-health.py (#2092) — ONE derivation core, no drift.
------------------------------------------------------------------------------
`runtime-health.py` is the owner-designed coarse health signal the desktop
Console renders as a plain-English status strip: {offline, needs_login, working,
idle, unknown}. This supervisor does NOT re-derive liveness independently — that
would give two tmux/process derivations that drift (the review's `naming_conflict`
on #2100). Instead it CONSUMES `runtime_health.derive()` as its base and REFINES
those 5 coarse states into the 8 supervisor states, adding only what escalation
needs (which gate, the prompt text, can-we-auto-answer). The refinement is a pure
mapping, so the two vocabularies provably agree on "is it running / logged in /
idle / wedged":

    runtime-health health   →   supervisor state
    ---------------------       ----------------
    offline                 →   crashed
    needs_login             →   logged-out        (unless an ACTIVE gate shows, below)
    working                 →   running
    idle                    →   idle-ready
    blocked (queue held)    →   blocked-known     (never hung: a restart is not the remedy)
    unknown (status stale)  →   hung              (only when the process probe SAW a session)
    unknown (unobserved)    →   unobserved        (probe could not run: hold, never RECOVER)
    (any, + gateway down)   →   gateway-down       (gateway probe is bundled-specific)
    (any, + active gate)    →   blocked-known / blocked-human   (net-new: pane classify)
    (idle, + refused turn)  →   blocked-human (turn-rejected)   (net-new: refused_turn)
    (any, + hook record)    →   a fresh hook "clear" voids only an ambiguous pane reading (unknown,
                                or a selection with no focused row); a hook "blocked" is
                                blocked-human (src/core_block_signal.py)

runtime-health.json stays the Console's coarse view (unchanged, its consumers
untouched); core-supervisor.json is the escalation-facing refinement of the same
derivation. Net-new here vs runtime-health = the gate classifier (classify),
the auto-answer decision (auto_answer), and the escalation state machine.

Signal schema (state/core-supervisor.json):
  { "state": "<state>", "detail": "<human string>",
    "prompt": "<pane excerpt if blocked, else null>",
    "kind": "<gate kind if blocked, else null>",
    "session": "sutando-core" }

How this runs (the launch + consumer live in the desktop bundle):
  * On-demand one-shot (in-repo, mirrors runtime-health.py's invocation model):
      core-input-watch.py --socket <sock> --out <ws>/state/core-supervisor.json --once
  * Continuous supervision loop: launched by the Tauri desktop bundle
    (ag2space-cinny-desktop #62) alongside the detached core; the "Action needed"
    banner + login button that CONSUME core-supervisor.json are #64 / cinny #130.

Usage:
  core-input-watch.py --socket <tmux.sock> --session sutando-core \
      --out <workspace>/state/core-supervisor.json [--app-data <dir>] \
      [--interval 3] [--stable 2] [--once]
"""
from __future__ import annotations

import os.path as _osp
import sys as _sys
_sys.path.insert(0, _osp.dirname(_osp.abspath(__file__)))
from gateway_serving import read_verdict as read_gateway_verdict, status_path as gateway_status_path  # noqa: E402
from worker_auth_state import authenticated_turn, idle_since_sign_in, login_expired, refusal_answered  # noqa: E402
import agents_room_notice  # noqa: E402
import cli_wedge  # noqa: E402
import pane_composer  # noqa: E402
import core_block_signal  # noqa: E402
import core_gate_notice  # noqa: E402
import core_limit_hold  # noqa: E402
import core_quota_notice  # noqa: E402
import core_recovery_state  # noqa: E402
import self_opened_gate  # noqa: E402
import tmux_probe  # noqa: E402
from delivery import session_account_gate as sag  # noqa: E402

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path as _Path


def _ensure_tmux_on_path():
    """Both this monitor (capture) and runtime-health (its liveness probes) call
    bare `tmux`. In a bundled/detached spawn the ambient PATH may lack Homebrew
    (/opt/homebrew/bin on Apple Silicon, /usr/local/bin on Intel) — where tmux
    actually lives — so bare `tmux` fails and a perfectly HEALTHY core reads as
    offline → 'crashed', which would trigger a false RECOVER restart. Mini-verified
    2026-07-14: over a non-Homebrew PATH the live idle core mis-reported 'crashed';
    prepending the tmux dir fixed it. Resolve tmux once and prepend its dir so the
    bare calls succeed regardless of how the app spawned us. Mutating PATH (vs.
    threading a tmux path everywhere) also transparently fixes the imported
    runtime-health probes, which share this process env."""
    if shutil.which("tmux"):
        return
    found = tmux_probe.tmux_binary()
    if os.path.isabs(found):
        os.environ["PATH"] = os.path.dirname(found) + os.pathsep + os.environ.get("PATH", "")


# ---- Shared derivation core: runtime-health.py (#2092). -------------------- #
# Loaded via importlib because the filename has a dash. This is THE single
# liveness/health derivation both the Console and this supervisor read from —
# reusing it (rather than re-implementing tmux/process probes here) is what keeps
# the two state vocabularies from drifting.
def _load_runtime_health():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime-health.py")
    spec = importlib.util.spec_from_file_location("runtime_health", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Claude Code's weekly Fable-consent dialog (title / body); Enter is safe there only
# with the caret on its "Switch to <fallback> and continue" row.
from delivery.pane_gate import (  # noqa: E402
    ADAPTERS, AWAIT_HINT, BORDER_LINE, CLAUDE, CLAUDE_GATE_SIGNATURES, CLAUDE_IDLE,
    COMPOSER_PLACEHOLDER, FABLE_TEXT, SGR_STRIP as _ANSI_SGR, TURN_DONE, TURN_SHORT,
    classify_pane as _pg_classify_pane, composer_text as _pg_composer_text, gate_evidence,
    slash_menu_gate_rows,
    is_usage_limit, limit_banner, limit_baseline, limit_holds, limit_step, live_tail, stopped_by_sign_in, unknown_below,
    deliver as _pg_deliver, send_verdict,
    prompt_line as _pg_prompt_line, refusal_line, strip_limit_banners, turn_running,
)

_FABLE_TEXT = FABLE_TEXT
#: Lines allowed between the nearest Fable text and the focused switch row (body may wrap).
_FABLE_CARET_GAP = 3
#: Lines allowed between "hit your session limit" and the "Continuing automatically" under it.
_LIMIT_WAIT_GAP = 4

# ---- ESCALATE-detection: interactive-prompt signatures. First match classifies.
# Specific so the idle "❯ " prompt (ready for a task) is NEVER flagged. This is
# the net-new layer over runtime-health: it identifies WHICH gate the core is
# stuck at so ESCALATE can show the prompt and AUTO-ANSWER can decide.
# The list (with the caret-on-the-Fable-switch-row entry classify() leans on) and the
# affordance hint that gates it are src/delivery/pane_gate.py's, shared with the notifiers.
_SIGNATURES = list(CLAUDE_GATE_SIGNATURES)
_AWAIT_HINT = AWAIT_HINT
_IDLE = CLAUDE_IDLE
#: A pane-border/rule row (box-drawing chars only) -- never legitimate composer text.
_BORDER_LINE = BORDER_LINE

_refusal_line = refusal_line

_TURN_DONE = TURN_DONE
_TURN_SHORT = TURN_SHORT
_PROMPT_LINE = re.compile(r"^\s*❯")
# The CLI's hint in an EMPTY composer (`❯ Try "refactor <filepath>"`); it vanishes
# on the first typed character, so it is never a draft. Plain capture loses its dimming.
_COMPOSER_PLACEHOLDER = COMPOSER_PLACEHOLDER
#: Non-empty pane lines searched for the nearest completed turn (a result line may wrap).
_TURN_WINDOW = 40

# Gates that need a human (can't be auto-answered): login + any unrecognized
# selection/permission. The rest (trust/bypass/press-enter) are known-safe.
# session-limit is a spend/wait decision: never auto-answered, never a login.
_HUMAN_GATES = {"login", "selection", "permission", "session-limit", "usage-limit", "fable-limit-unfocused",
                "turn-rejected", "unknown", sag.KIND}

#: A selection is positively identified only by a focused numbered row (Claude's ❯, Codex's ›/»);
#: a bare "Select" word under a key hint is a guess, like "unknown".
_FOCUSED_ROW = re.compile(r"^\s*[❯›»]\s*\d+\.\s", re.M)
_HOOK_KIND = {"permission": "permission", "question": "selection"}

# --- M4 AUTO-ANSWER (Layer 2): the safe key per gate; `answer_step` in the loop sends it
# once per prompt instance (`--no-auto-answer` disables). Unlisted → None → ESCALATE.
_AUTO_ANSWER = {
    # "Press Enter to continue…" — purely informational (e.g. the post-login
    # confirmation). Pressing Enter only proceeds; it grants nothing and is not
    # destructive.
    "press-enter": "Enter",
    # Matched only with the caret ON "Switch to <fallback> and continue" under the Fable
    # text, so Enter is that switch and spends nothing (owner 2026-09-02).
    "fable-limit": "Enter",
}

#: Typed only once a later tick reads the pane idle-ready again, so a picker or a slow
#: switch never receives it; `continue` resumes the refused turn.
_FOLLOW_UP = {"switched": ("continue", "Enter")}
FOLLOW_UP_WINDOW_S = 120.0

#: A typed answer re-arms only after this long: a switch that did not take would otherwise
#: be refused again, re-detected and re-typed on every tick.
TYPED_ANSWER_COOLDOWN_S = 600.0
#: A line that the sender refused is tried again after this long, not at every tick.
SEND_RETRY_S = 30.0
#: A re-type within this long of the last one continues its episode: a switch that did not
#: take is re-typed each cooldown, and the owner hears about the episode once.
TYPED_EPISODE_GAP_S = 2 * TYPED_ANSWER_COOLDOWN_S


#: After a /login the core sits idle and nothing re-runs the boot ceremony its refused turn
#: missed (watcher, crons); the boot prompt is idempotent, so it is typed once per sign-in.
RESUME_AFTER_SIGN_IN = ("/startup", "Enter")


def resume_step(state, pane, runtime, seat, resumed_at, now, enabled=True):
    """The boot prompt to type now, or None: the core's own seat sits idle-ready with an
    empty composer and nothing has run since "Login successful". Once per cooldown."""
    if not enabled or seat or runtime == "codex" or state != "idle-ready":
        return None
    if resumed_at is not None and now - resumed_at < TYPED_ANSWER_COOLDOWN_S:
        return None
    if not _composer_is_empty(pane) or not idle_since_sign_in(pane, runtime):
        return None
    return RESUME_AFTER_SIGN_IN


# Set by --hold-file: while that file exists no key reaches the pane (core_input_hold.py).
_HOLD_FILE = None


def _held(what):
    """An early no under --hold-file. The sender itself (tmux_pane_keys.hold_gate, which every
    child script reaches too) is what locks and re-reads the hold as each key goes."""
    import core_input_hold
    if not core_input_hold.held(_HOLD_FILE):
        return False
    print(f"hold file present: not sending {what}", file=_sys.stderr, flush=True)
    return True


@contextlib.contextmanager
def _hold_open(what):
    """The gate on a recovery tap's claim: True when it may be claimed now. Under --hold-file
    the launcher's lock is held for the block and the hold re-read in it; one claim, never a
    handler or a wait on a child."""
    if not _HOLD_FILE:
        yield True
        return
    import core_input_hold
    with core_input_hold.locked(_HOLD_FILE, wait=False) as mine:
        ok = bool(mine) and not core_input_hold.held(_HOLD_FILE)
        if not ok:
            print(f"{'hold file present' if mine else 'hold lock not had'}: not sending {what}",
                  file=_sys.stderr, flush=True)
        yield ok


# Typed once into the core's own pane after a sign-in change, while it is stopped at its usage limit.
CONTINUE_AFTER_ACCOUNT_CHANGE = ("continue", "Enter")


def account_continue_step(workspace, styled, runtime, seat, enabled=True, now=None):
    """(key, switch) to type into the core's own pane, else (None, None): it waits on its usage limit
    at an empty composer (or shows the CLI's stopped-continue line) after its folder's sign-in switched
    to an account its session picks up by itself, once per switch
    (core_limit_hold.claim_account_continue). The core is never restarted for it."""
    if not enabled or seat or runtime not in (None, "claude") or not styled:
        return None, None
    stopped = stopped_by_sign_in(styled, CLAUDE)
    if not (stopped or limit_holds(styled, CLAUDE)) or unknown_below(styled, CLAUDE):
        return None, None       # the sender refuses the second too; the claim is kept for when it is gone
    key = core_limit_hold.claim_account_continue(workspace, now, stopped_line=stopped)
    return (CONTINUE_AFTER_ACCOUNT_CHANGE, key) if key else (None, None)


def send_account_continue(socket, session) -> str:
    """Type the core's continue through the one guarded sender (scripts/tmux-send-line.sh): under
    its send lock it re-reads the pane and types only into an empty composer that still waits on
    the limit or shows the stopped-continue line, then Enter. Its pane_gate.send_verdict, or "removed": typed, not submitted, and taken out again."""
    if _held("the account continue"):
        return "refused"
    try:
        out = _pg_deliver(CONTINUE_AFTER_ACCOUNT_CHANGE[0], session, "claude", socket_path=socket,
                          refuse_if_pending=True, require_stopped=True)
    except subprocess.TimeoutExpired:
        return "unknown"
    except OSError:
        return "refused"
    return "removed" if out.code == 10 else send_verdict(out.code)


def _box_row(pane):
    """(rows, index of the input box's row, its text), the last two None when no row shows one."""
    lines = (pane or "").splitlines()
    at = next((i for i in range(len(lines) - 1, -1, -1) if _PROMPT_LINE.match(lines[i])), None)
    return lines, at, None if at is None else lines[at].strip().lstrip("❯").strip()


def limit_under_left_continue(pane, styled=None):
    """Whether `pane` stands at a turn refused for a limit with exactly our own unsent "continue" in its input
    box, which hides the refusal from every reading that needs an empty composer."""
    lines, at, text = _box_row(pane)
    if text != CONTINUE_AFTER_ACCOUNT_CHANGE[0]:
        return False
    drawn = (styled or "").splitlines()
    bare, drawn = ("\n".join(rows[:at] + ["❯ "] + rows[at + 1:]) for rows in (lines, drawn))
    refused = refused_turn(bare, drawn)
    return bool(fable_refusal(bare, drawn) or (refused and is_usage_limit(*refused)))


def forget_left_continue(workspace, record, pane, now=None):
    """The word seen gone from the input box is gone for good: a "continue" standing there later is a person's."""
    text = _box_row(pane)[2]
    if text is None or text == CONTINUE_AFTER_ACCOUNT_CHANGE[0] or not _is_idle_ready(pane):
        return
    if core_limit_hold.left_continue(workspace, record, now=now, older_than=LEFT_DRAWN_S):
        core_limit_hold.left_continue(workspace, record, removed=True, now=now)


#: Longer than Claude Code takes to draw a typed word, so a box still without it is not taken for one it left.
LEFT_DRAWN_S = 60.0


def left_continue_step(workspace, socket, session, pane, runtime, seat, enabled=True, styled=None, stood=None, now=None):
    """Take the account switch's own "continue", recorded as never seen taken, out of the box (the sender removes it
    only from a box that holds exactly it): at once from a session that stands at a limit, and from any other once it
    has stood there for LEFT_DRAWN_S (`stood`, kept by the caller), so that nobody is typing it now. True when it was
    removed: the limit is then read, switched or carded as on any other session."""
    record = session if seat else None
    if enabled and runtime in (None, "claude"):
        forget_left_continue(workspace, record, pane)
    if not enabled or runtime not in (None, "claude"):
        return False
    if not limit_under_left_continue(pane, styled):
        stood, now = {} if stood is None else stood, time.time() if now is None else now
        if _box_row(pane)[2] != CONTINUE_AFTER_ACCOUNT_CHANGE[0]:
            stood.clear()
        elif now - stood.setdefault("since", now) >= LEFT_DRAWN_S:
            stood["since"] = now        # not removed for a dialog, say: looked at again as long after
        else:
            return False
        if not stood:
            return False
    if not core_limit_hold.left_continue(workspace, record) or _held("removing the unsent continue"):
        return False
    try:
        out = _pg_deliver(CONTINUE_AFTER_ACCOUNT_CHANGE[0], session, "claude", socket_path=socket, clear_own=True)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.code == 0 and core_limit_hold.left_continue(workspace, record, removed=True)


ACCOUNT_LOOKUP_TIMEOUT_S = 20


def _pair_args(account):
    return ["--start", account.start, "--dest", account.email, "--org", account.org] if account else []


def expected_account(script, workspace, seat_session, account=None, runner=subprocess.run):
    """The account-switch skill's word on the account this seat is meant to be on (its
    `session-account`), from the script the launcher injected, with whether the owner approved copying a
    session between `account`'s pair (`approved`); {"status": "none", ...} otherwise."""
    if not script or not os.path.isfile(script):
        return {"status": "none", "why": "no-skill"}
    argv = [_sys.executable, script, "--workspace", str(workspace), "session-account", "--seat", seat_session or "",
            *_pair_args(account)]
    try:
        r = runner(argv, capture_output=True, text=True, timeout=ACCOUNT_LOOKUP_TIMEOUT_S, stdin=subprocess.DEVNULL)
        data = json.loads(((r.stdout or "").strip().splitlines() or ["{}"])[-1])
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"status": "none", "why": "unread"}
    return data if isinstance(data, dict) else {"status": "none", "why": "unread"}


#: tmux_pane_keys' fenced-send exits that mean no key was sent.
_FENCE_NOT_SENT = (1, 2, 75)
#: How long an answer's key waits for another session's sender on this tmux server: after a switch the core
#: and every worker ask at once, and each send holds the one guard for that server.
_SENDER_WAIT_S, _SENDER_RETRY_S = 20.0, 0.2
_PANE_IDENT = "#{pane_id} #{pane_pid} #{pane_current_command}"
_PANE_IDENT_DRAWN = " ".join([_PANE_IDENT] + ["#{%s}" % name for name in sag.DRAWN])


def read_identified(socket, session, runner=subprocess.run):
    """(plain capture, the pane incarnation it was taken from) or None. The identity is read before
    and after the capture in one tmux command list; a pane replaced in between gives None."""
    target = cli_wedge.core_target(socket, session)
    if not target:
        return None
    try:
        r = runner(["tmux", "-S", socket, "display-message", "-p", "-t", target, _PANE_IDENT_DRAWN, ";",
                    "capture-pane", "-p", "-t", target, ";", "display-message", "-p", "-t", target, _PANE_IDENT_DRAWN],
                   capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (r.stdout or "").splitlines() if r.returncode == 0 else []
    if len(lines) < 2 or lines[0] != lines[-1]:
        return None
    m = re.fullmatch(r"(%\d+) (\d+) (\S{1,64}) (\d+) (\d+) (\d+) (\d+) (\d+)", lines[0])
    if not m:
        return None
    return "\n".join(lines[1:-1]), sag.Pane(m.group(1), int(m.group(2)), m.group(3), tuple(map(int, m.groups()[3:])))


_PANE_IDENT_W = _PANE_IDENT + " #{pane_width}"


def read_with_width(socket, session, runner=subprocess.run):
    """(plain capture, the pane incarnation, its width in columns) from one tmux command list, or None. The
    identity and width are read before and after the capture and must match, so a resize or a split in between
    gives None, never the width of another moment."""
    target = cli_wedge.core_target(socket, session)
    if not target:
        return None
    try:
        r = runner(["tmux", "-S", socket, "display-message", "-p", "-t", target, _PANE_IDENT_W, ";",
                    "capture-pane", "-p", "-t", target, ";", "display-message", "-p", "-t", target, _PANE_IDENT_W],
                   capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (r.stdout or "").splitlines() if r.returncode == 0 else []
    if len(lines) < 2 or lines[0] != lines[-1]:
        return None
    m = re.fullmatch(r"(%\d+) (\d+) (\S{1,64}) (\d{1,5})", lines[0])
    if not m:
        return None
    return "\n".join(lines[1:-1]), sag.Pane(m.group(1), int(m.group(2)), m.group(3)), int(m.group(4))


def send_fenced(socket, pane, predicate, key, answer=False):
    """`key` to the pane `pane` names, only while tmux finds `predicate` true in the same command:
    "sent", "not-sent" or "unknown". Through the shared sender's fenced mode, never a bare key. While another
    sender is busy no key was sent, so it is tried again, `predicate` checked anew by tmux each time."""
    import tmux_pane_keys
    end = time.monotonic() + _SENDER_WAIT_S
    while True:
        if _held(repr(key)):
            return "not-sent"
        try:
            r = subprocess.run(tmux_pane_keys.fence_keys_argv(socket, pane.pane_id, predicate, key, account_answer=answer),
                               capture_output=True, timeout=tmux_pane_keys.TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return "unknown"
        except OSError:
            return "not-sent"
        if r.returncode != tmux_pane_keys.BUSY or time.monotonic() >= end:
            break
        time.sleep(_SENDER_RETRY_S)
    return "sent" if r.returncode == 0 else "not-sent" if r.returncode in _FENCE_NOT_SENT else "unknown"


def approve_account_pair(script, workspace, account, runner=subprocess.run):
    """Keep the owner's "Always" for `account`'s pair through the account-switch skill; True when kept."""
    if not script or not os.path.isfile(script) or account is None:
        return False
    argv = [_sys.executable, script, "--workspace", str(workspace), "session-account", "--approve",
            *_pair_args(account)]
    try:
        r = runner(argv, capture_output=True, text=True, timeout=ACCOUNT_LOOKUP_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def answer_account(socket, session, account, dont_ask=None, lone_second=False, trace=None):
    """The verified answer (session_account_gate.answer) on this pane, for `account`; `dont_ask` False
    copies the session this once where the screen also draws "don't ask again". `lone_second`: a second
    screen of a flow this seat has open may be answered on its own. `trace` collects why it stopped short."""
    trace = [] if trace is None else trace
    got = sag.answer(lambda: read_identified(socket, session),
                     lambda pane, pred, key, ans: send_fenced(socket, pane, pred, key, ans), account,
                     dont_ask=dont_ask, lone_second=lone_second, trace=trace)
    LAST_TRACE[:] = trace
    return got


#: Why the last answer stopped short, for the log (set by `answer_account`).
LAST_TRACE: list = []


#: A try that stopped short (the selection or the screen could not be confirmed) is looked at again this often,
#: this many times, and its one card follows when the minute is up.
RETRY_S, MAX_TRIES, CARD_AFTER_S = 8.0, 6, 60.0
_RETRYABLE = (sag.UNVERIFIED, sag.UNCONFIRMED)


_CLAUDE_VERSION: list = []


def _claude_version():
    if not _CLAUDE_VERSION:
        try:
            out = subprocess.run([shutil.which("claude") or "claude", "--version"], capture_output=True, text=True, timeout=5).stdout
            _CLAUDE_VERSION.append(out.strip()[:60] or None)
        except (OSError, subprocess.SubprocessError, ValueError):
            _CLAUDE_VERSION.append(None)
    return _CLAUDE_VERSION[0]


def record_account_screen(workspace, seen, prompt, decided, now=None):
    """Keep one masked, local-only copy of the drawn account screen (delivery.account_screen_record). `seen` is
    `read_with_width` taken before the answer: its width goes with its own text, and only when that text shows the
    screen; otherwise the width is unknown. Never raises."""
    try:
        from delivery import account_screen_record
        same = seen is not None and sag.shown(seen[0])
        account_screen_record.record(workspace, seen[0] if same else prompt, width=seen[2] if same else None,
                                     version=_claude_version, decided=decided, now=now)
    except Exception:  # noqa: BLE001 - never let the record take down the monitor
        pass


def account_dialog_step(memo, workspace, script, socket, session, seat, runtime, state, kind, prompt,
                        enabled=True, lookup=None, answer=None, now=None, readable=True):
    """(answered this tick, memo, what a card for it needs or None). On a settled session-account
    screen: answer it when the skill expects the account it names and either the owner's confirmed switch
    covers it (the screen's addresses, never its wording of the organisation) or the owner approved its
    pair. A second screen is answered too when this seat has a flow open under the switch
    (session_account_gate.open_flow), also after a restart, since the record is on disk. A try that stopped
    short (unverified, unconfirmed) is looked at again every RETRY_S, MAX_TRIES times; its card is held
    back until CARD_AFTER_S after the screen was first seen. An unreadable capture changes nothing."""
    now = time.time() if now is None else now
    if kind != sag.KIND or state != "blocked-human" or runtime == "codex":
        return False, (memo if not readable else {"tried": list(memo.get("tried", ()))}), None
    retry = memo.get("retry") or {}
    due = bool(retry) and retry.get("n", 0) < MAX_TRIES and now - retry.get("at", 0) >= RETRY_S
    waiting = bool(retry) and retry.get("n", 0) < MAX_TRIES and now - retry.get("since", now) < CARD_AFTER_S
    d = sag.parse(prompt)
    seat_name = seat or sag.CORE
    if memo.get("prompt") == prompt and memo.get("card") and not due:
        if d is not None and d.stage not in sag.SECOND:
            sag.close_flow(workspace, memo["card"].get("ref"), seat_name, now=now)
        card = {**memo["card"], "retrying": waiting} if retry else memo["card"]
        return False, memo, card  # this screen was handled: no lookup or key until it changes (or a retry is due)
    if d is None:
        # `prompt` went through the composer filters, which drop a caret row drawn grey: read the pane itself.
        fresh = read_with_width(socket, session)
        d = sag.parse(fresh[0]) if fresh else None
    second = d is not None and d.stage in sag.SECOND
    org = sag.org_of(d) if d else None
    account = sag.Account("", d.email, org) if second and org is not None else sag.account_of(d) if d else None
    info = (lookup or expected_account)(script, workspace, session if seat else "", account)
    ref = str(info.get("ref") or "") if info.get("status") == "expected" else ""
    if not ref:
        # No move on record: the folder's own last sign-in change keys this seat's one card.
        switch = core_limit_hold.observe_session_switch(workspace, session if seat else None, now)
        ref = f"folder:{switch['key']}" if switch else ""
    key = f"{ref}|{d.stage if d else ''}"
    def pane_now():
        return cli_wedge.pane_identity(socket, cli_wedge.core_target(socket, session) or session) or ""

    card = {"info": info, "ref": ref, "email": d.email if d else "", "why": memo.get("why", ""),
            "account": account.__dict__ if account else None, "shown": d.shown if d else "",
            "dont_ask": bool(d and sag.picks_dont_ask(d))}
    if d is not None and not second and ref:
        sag.close_flow(workspace, ref, seat_name, now=now)  # a first screen is only ever answered under its own flow
    if key in memo.get("tried", ()) and not due:
        card["retrying"] = waiting
        return False, {**memo, "prompt": prompt, "card": card}, card
    seen = read_with_width(socket, session)  # width and text of one read, before any key is pressed
    trace: list = []
    via = info.get("via")
    if not enabled:
        why = "off"
    elif d is None or account is None:
        why = "unreadable"
    elif info.get("status") != "expected":
        why = str(info.get("why") or "no-record")
    elif not sag.same_email(d.email, info.get("email")):
        why = sag.MISMATCH
    elif info.get("approved") is not True:
        why = LONE_SECOND if second else NEW_PAIR
    else:
        extra = {k: v for k, v in (("dont_ask", False if via == "switch" else None), ("lone_second", second or None)) if v is not None}
        LAST_TRACE.clear()
        why = sag.answer_and_close(workspace, ref, seat_name, lambda: (answer or answer_account)(socket, session, account, **extra),
                                   second=second, pane=pane_now(), now=now, trace_of=lambda: list(LAST_TRACE))
        trace = list(LAST_TRACE)
        if why is None:
            why = LONE_SECOND
    record_account_screen(workspace, seen, prompt, why if d is not None else f"{why} (not parsed)", now)
    label = str(info.get("label") or "")
    sag.note(workspace, ref, seat_name, why, label, now=now, detail=",".join(trace))
    card["why"] = why
    if why in _RETRYABLE and enabled:
        since = retry.get("since", now) if memo.get("prompt") == prompt or retry else now
        tries = retry.get("n", 0) + 1
        card["retrying"] = tries < MAX_TRIES and now - since < CARD_AFTER_S
        memo = {"tried": [*memo.get("tried", ()), key][-4:], "why": why, "prompt": prompt, "card": card,
                "retry": {"at": now, "n": tries, "since": since}}
    else:
        done = why == sag.ANSWERED  # an answered screen is over: the same kind of screen later is another session's
        tried = [*memo.get("tried", ()), *([] if done else [key])][-4:]
        memo = {"tried": tried, "why": why, "prompt": prompt, "card": card}
    return why == sag.ANSWERED, memo, card


#: The account pair on screen is not one the owner has said a session may be copied between.
NEW_PAIR = "new-pair"
#: A second screen met on its own: it names no start account, so its confirmation is the owner's.
LONE_SECOND = "second-screen-alone"
ACCOUNT_WHY = {
    "off": "Automatic answers are off for this session.",
    "unreadable": "I could not read the screen's options exactly, so I did not answer it.",
    NEW_PAIR: ("I did not answer it because the switch you confirmed does not cover a session started on {start} "
               "continuing on {dest}, and you have not said it may be copied."),
    LONE_SECOND: ("I did not answer it because I have no confirmed switch of this sign-in that covers it, or I "
                  "did not see the first question of this session. Answer it in its terminal."),
    sag.MISMATCH: "I did not answer it because the account I last switched to is {label}, not {email}.",
    sag.UNVERIFIED: "I tried to answer it but could not confirm the selection on screen, so I stopped.",
    sag.UNCONFIRMED: "I answered it but the screen did not move on as expected, so I stopped.",
    sag.NOT_SHOWN: "The question had gone when I went to answer it.",
}
ACCOUNT_WHY_NO_RECORD = ("I did not answer it because I have no current record of switching its sign-in "
                         "to {email}.")


def account_card_copy(card):
    """(title, message) for a session-account card, in plain words: what happened, the two accounts, and
    what copying does."""
    account = card.get("account") or {}
    dest = card.get("shown") or card.get("email") or "another account"
    start = account.get("start") or "another account"
    label = str((card.get("info") or {}).get("label") or "")
    why = ACCOUNT_WHY.get(card.get("why"), ACCOUNT_WHY_NO_RECORD).format(
        email=card.get("email") or dest, label=label or "another account", start=start, dest=dest)
    copies = f"this copies the session's history and the files it read to {dest}"
    if account.get("org"):
        copies += "; that organisation's admins may be able to read it"
    again = (("picks that row on the screen and confirms it, and I remember the pair, so neither Claude Code nor I "
              "will ask again") if card.get("dont_ask") else
             ("copies the session and continues, and I remember the pair: Claude Code may still ask, and I "
              "answer it for you"))
    body = (f"After an account switch, Claude Code is asking whether this session should continue on {dest}. "
            f"It will not take any work until this is answered.\n\n{why}\n\n"
            f"Continue, and don't ask again: {again}. This covers every session on this computer, the core and "
            f"its workers, that started on {start} and continues on {dest}; {copies}. "
            "Continue this once: copies this session only, and you are asked again next time. "
            "Leave it: nothing is pressed. "
            "Escape on that screen would close Claude Code, so it is never pressed.")
    return "Confirm the account this session continues on", body


def typed_episode(prev_at, prev_episode, now):
    """The episode a typed answer at `now` belongs to: the previous one's when it was typed
    within TYPED_EPISODE_GAP_S, else a new episode named by `now`."""
    if prev_at is not None and prev_episode is not None and now - prev_at <= TYPED_EPISODE_GAP_S:
        return prev_episode
    return now


def auto_answer(kind):
    """M4 decision: the safe keystroke to auto-dismiss `kind`, or None → ESCALATE.

    SAFETY INVARIANT: only strictly non-destructive, capability-granting-nothing
    gates are answerable. A human gate (login/selection/permission/unknown) or any
    kind not in the allowlist ALWAYS returns None — the supervisor escalates,
    never guesses. Notably folder-trust + bypass-permissions are handled by the
    PREVENT seeds; if they ever surface at runtime they ESCALATE — we never
    auto-accept a trust / dangerous-mode prompt without the operator's explicit
    per-install opt-in.
    """
    if kind in _HUMAN_GATES:
        return None
    return _AUTO_ANSWER.get(kind)


def _live_tails(pane: str, styled_pane: "str | None" = None):
    """(plain, styled) text of the rows `classify()` reads: the last 14 non-empty rows below
    the last turn spinner or completion line, the styled one from the same capture."""
    plain_lines = pane.splitlines()
    kept = [i for i, ln in enumerate(plain_lines) if ln.strip()][-14:]
    kept = kept[len(kept) - len(live_tail([plain_lines[i] for i in kept])):]
    tail = "\n".join(plain_lines[i] for i in kept)
    styled_lines = pane_composer.self_contained(styled_pane).splitlines() if styled_pane is not None else None
    styled_tail = ("\n".join(styled_lines[i] for i in kept)
                   if styled_lines is not None and kept and max(kept) < len(styled_lines)
                   else tail)
    return tail, styled_tail


def classify(pane: str, styled_pane: "str | None" = None):
    """Return (kind, excerpt) if the pane is awaiting user input, else None.

    `styled_pane` supplies placeholder evidence to the shared filter. It must be
    the SAME capture as `pane` (e.g. `pane = _ANSI_SGR.sub("", styled_pane)`),
    so stripping never shifts a line out of the window the two share.
    Only rows below the last turn spinner / completion line are read (pane_gate.live_tail)."""
    tail, styled_tail = _live_tails(pane, styled_pane)
    menu_gates = slash_menu_gate_rows(tail, styled_tail, CLAUDE)
    tail = gate_evidence(tail, styled_tail, CLAUDE)
    if not _AWAIT_HINT.search(tail):
        # Phrase text inside a completion list may be help text: a human looks, no key is sent.
        return ("unknown", "\n".join(menu_gates)) if menu_gates else None
    # Two gates in one pane (one in scrollback): the live one is nearest the bottom.
    hits = [(m.start(), i, kind) for i, (kind, rx) in enumerate(_SIGNATURES)
            for m in [max(rx.finditer(tail), key=lambda m: m.start(), default=None)] if m]
    if hits:
        start, _, kind = max(hits, key=lambda h: (h[0], -h[1]))
        # The wait line under "You've hit your session limit" is that screen's, not a new banner.
        if kind == "usage-limit" and any(
                k == "session-limit" and tail.count("\n", s, start) <= _LIMIT_WAIT_GAP
                for s, _, k in hits):
            kind = "session-limit"
        # A focused switch row is Enter-safe only right under the Fable text (title, body,
        # caret); a resolved Fable dialog higher up must not vouch for some other dialog's row.
        if kind == "fable-limit" and not any(
                m.start() < start and tail.count("\n", m.start(), start) <= _FABLE_CARET_GAP
                for m in _FABLE_TEXT.finditer(tail)):
            return "unknown", tail
        return kind, tail
    # No signature, no idle ghost composer: an unforeseen prompt, surfaced rather
    # than a silent dead-end (owner's no-dead-end rule 2026-07-14).
    return "unknown", tail


def _ambiguous_gate(kind: str, excerpt: str) -> bool:
    """A reading the screen only guesses: no named gate, or a selection with no focused row."""
    return kind == "unknown" or (kind == "selection" and not _FOCUSED_ROW.search(excerpt or ""))


def _under_the_box(pane, styled_pane=None):
    """(pane, styled) from the input box down when a framed, empty box stands over the idle footer, else both whole. A
    dialog takes the box's place and the wait line stands under it, so a dialog's words above it are quoted ones."""
    lines, at, text = _box_row(pane)
    rule = lambda i: 0 <= i < len(lines) and lines[i].strip().startswith("─")  # noqa: E731
    if at is None or text or not rule(at - 1) or not rule(at + 1) or not _IDLE.search("\n".join(lines[at:])):
        return pane, styled_pane
    drawn = pane_composer.self_contained(styled_pane or "").splitlines()
    return "\n".join(lines[at - 1:]), "\n".join(drawn[at - 1:]) if len(drawn) == len(lines) else None


def _live_gate(pane: str, styled_pane: "str | None" = None, hook=None):
    """`classify()`, less a guess the CLI's hooks have just said is not a dialog. A gate the
    screen names (signature and key hint) stands whatever the hooks say, and so does gate text
    under a completion-menu row, which classify() sends to a human on purpose."""
    hit = classify(pane, styled_pane)
    if hit and (hit[0].startswith("fable-limit") or is_usage_limit(*hit)):
        hit = classify(*_under_the_box(pane, styled_pane))
    if hit and hook and hook[0] == core_block_signal.CLEAR and _ambiguous_gate(*hit) \
            and not slash_menu_gate_rows(*_live_tails(pane, styled_pane), CLAUDE):
        return None
    return hit


def _is_idle_ready(pane: str, runtime: "str | None" = None, hook=None) -> bool:
    """True when the pane POSITIVELY shows the idle-ready prompt (the bypass /
    for-agents footer) and no gate signature — the core is sitting ready for a
    task. Distinct from `classify(pane) is None`, which is ALSO None for a
    no-affordance pane (mid-processing / blank / frozen); that must NOT be read as
    idle. Mirrors classify()'s idle-footer suppression.

    `runtime` is the session's own stamp. A non-Claude pane draws a different idle
    footer, which pane_gate's adapter for that runtime reads; None keeps Claude's.
    The capture is unstyled, so a dim placeholder reads as a draft: under the footer
    both are a composer at rest, as Claude's footer rule already treats them."""
    tail = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-14:])
    adapter = ADAPTERS.get(runtime or "")
    if adapter is not None and adapter is not CLAUDE:
        state = _pg_classify_pane(pane, adapter).state
        return state == "idle-ready" or (state == "pending" and bool(adapter.idle_ready.search(tail)))
    return bool(_IDLE.search(tail)) and _live_gate(pane, hook=hook) is None


def _composer_is_empty(pane: str) -> bool:
    """True iff the composer carries no unsent draft, on any of its rows; no ❯ line at all is
    not verifiably empty. An idle-ready footer and a draft are not mutually exclusive, so
    `_is_idle_ready` does not say this. In a plain capture a grey suggestion reads as a draft:
    give this one with its colours."""
    return _pg_composer_text(pane_composer.frame_plain(pane)) == ""


# Aliases src/delivery/pane_gate.py's composer_text(), the one parser also
# reachable via `pane_gate.py composer-text` for task-notifier.sh's staging checks.
def _composer_text(pane: str) -> "str | None":
    return _pg_composer_text(pane)


def _plain(styled):
    """A styled capture's text without the grey suggestion in its composer: nobody typed it, and
    without the colours nothing tells it from a draft. Row for row the same as `styled`."""
    rows = _ANSI_SGR.sub("", pane_composer.frame_plain(styled)).split("\n")
    at = next((i for i in range(len(rows) - 1, -1, -1) if _PROMPT_LINE.match(rows[i])), None)
    if at is None or not _composer_is_empty(styled):
        return _ANSI_SGR.sub("", styled)
    rows[at] = "❯ "
    return "\n".join(rows)


# The CLI's line when a turn is refused at the Fable weekly limit without its dialog.
_FABLE_REFUSAL = re.compile(r"(?:You'?ve\s+)?reached your Fable limit\b.{0,120}?switch models with /model\.?", re.I | re.S)
_MARKED = re.compile(r"^\s*[⏺●⎿✻]")
_TOOL_HEADER = re.compile(r"^\s*[⏺●]\s+[\w-]+\(")
_AUTOCOMPACT = re.compile(r"^\s*\d+% until auto-compact\s*$")


#: The effort level Claude Code draws at the right, over the input box ("● high · /effort"): no part of any turn.
_EFFORT_ROW = re.compile(r"^ {20,}\S \w+ · /effort[ \t]*$", re.M)


def fable_refusal(pane: str, styled_pane: "str | None" = None):
    """The Fable-limit refusal line when it is the last thing the pane printed above an idle,
    empty composer, else None. A worker's turns open on `⏺ Monitor event`, not on a `❯`
    line, so `refused_turn`'s turn bounds never isolate it there. A tool's output that
    quotes the line is excluded by its `⏺ Tool(` header, and any other quote (a command's output, a reply, a paste)
    by its colour in `styled_pane`, the same capture with its colours (drawn_as_own_error)."""
    pane = _EFFORT_ROW.sub("", pane or "")
    if not (_is_idle_ready(pane) and _composer_is_empty(pane)):
        return None
    rows = [i for i, ln in enumerate(pane.splitlines()) if ln.strip()][-_TURN_WINDOW:]
    lines = [pane.splitlines()[i] for i in rows]
    prompt = next((i for i in range(len(lines) - 1, -1, -1) if _PROMPT_LINE.match(lines[i])), None)
    if prompt is None:
        return None
    # The composer's top border may carry a session label (`──── sutando-core ──`).
    rows = [i for i, ln in zip(rows, lines[:prompt]) if not (ln.strip().startswith("─") or _AUTOCOMPACT.match(ln))]
    body = [pane.splitlines()[i] for i in rows]
    if body and _TURN_DONE.match(body[-1]):
        dur = _TURN_DONE.match(body[-1]).group("dur")
        if dur and not _TURN_SHORT.fullmatch(dur):
            return None
        body.pop()
    # The turn's last paragraph (its marked line plus unmarked wrap lines) must BE the
    # refusal: a subagent's error quoting it mid-line is not this session refused.
    start = next((i for i in range(len(body) - 1, max(len(body) - 4, 0) - 1, -1) if _MARKED.match(body[i])), None)
    if start is None:
        return None
    tail = body[start:]
    text = " ".join(ln.strip().lstrip("⎿⏺●").strip() for ln in tail)
    m = _FABLE_REFUSAL.fullmatch(text)
    if not m:
        return None
    header = next((ln for ln in reversed(body[:start + 1]) if ln.strip()[:1] in "⏺●"), "")
    if _TOOL_HEADER.match(header) or not drawn_as_own_error(pane, styled_pane, rows[start:len(body)]):
        return None
    return text


def _is_error_colour(fg):
    """A colour, neither the default one nor black, white or a grey."""
    if fg is None or fg in ("30", "37", "90", "97"):
        return False
    kind, _, rest = fg.partition(";")
    if kind == "5":
        return not (rest in ("0", "7", "8", "15", "16", "231") or 232 <= int(rest) <= 255)
    if kind == "2":
        rgb = [int(v) for v in rest.split(";")]
        return max(rgb) - min(rgb) > 40
    return True


def drawn_as_own_error(pane, styled, rows):
    """Whether Claude Code drew `rows` (indexes into the capture's lines) as an error of its own: everything after the
    first row's marker in one error colour. The one check that tells a refusal from the same words printed by a
    command, said in a reply or pasted; False without the same capture's colours."""
    plain, drawn = (pane or "").splitlines(), (styled or "").splitlines()
    if not rows or len(plain) != len(drawn) or any(_ANSI_SGR.sub("", drawn[i]) != plain[i] for i in rows):
        return False
    cells, colours = pane_composer.styled_cells(styled), set()
    for i in rows:
        shown = [(ch, style.fg) for ch, style in cells[i] if not ch.isspace()]
        colours |= {c for n, (ch, c) in enumerate(shown) if not (i == rows[0] and n == 0 and ch in "⎿⏺●∷")}
    return len(colours) == 1 and _is_error_colour(colours.pop())


def _refused_without_completion(pane, styled):
    """The refusal of a last turn that ended with no completion line (Claude Code 2.1.353, once its limit menu is
    closed), else None: from the prompt row to the empty composer nothing but one `⎿` result, drawn as the CLI's own
    error. Without the same capture's colours, or with any other result there, it is not told from quoted words."""
    plain = pane.splitlines()
    if turn_running(pane, CLAUDE):
        return None
    at = [i for i, ln in enumerate(plain) if re.match(r"^\s*[❯!]", ln)]
    if len(at) < 2 or not _PROMPT_LINE.match(plain[at[-2]]) or not plain[at[-2]].strip().lstrip("❯").strip() \
            or plain[at[-1]].strip().lstrip("❯").strip():
        return None
    turn = [i for i in range(at[-2] + 1, at[-1]) if plain[i].strip() and not plain[i].strip().startswith("─")]
    if not turn or any(plain[i].strip()[:1] in "●⏺✻⎿" for i in turn[1:]):
        return None
    said = plain[turn[0]].strip().lstrip("⎿").strip()
    return said if plain[turn[0]].strip().startswith("⎿") and _refusal_line(said) \
        and drawn_as_own_error(pane, styled, turn[:1]) else None


def refused_turn(pane: str, styled_pane: "str | None" = None):
    """(kind, line) when the pane sits at the idle footer and the turn that ended there —
    the last completed one, with nothing newer below it — was refused: a short turn (≤1s
    or no duration) whose only content is a `⎿` result carrying a _refusal_line. Else
    None — a long turn that merely mentions the words, a turn that ran (any `●`/`⏺`
    line, so a tool result that quoted a refusal stays the tool's), a completion with a
    newer prompt or active turn below it, or a pane not at the footer all stay as they were.
    With `styled_pane`, the same capture with its colours, a refusal that left no completion line is one too."""
    pane = _EFFORT_ROW.sub("", pane or "")
    if not _is_idle_ready(pane):
        return None
    lines = [ln for ln in pane.splitlines() if ln.strip()][-_TURN_WINDOW:]
    bare = _refused_without_completion(pane, styled_pane)
    if bare:
        return "turn-rejected", bare
    done = next((i for i in range(len(lines) - 1, -1, -1) if _TURN_DONE.match(lines[i])), None)
    if done is None:
        return None
    # Only the footer may follow the completion: a typed prompt, a spinner or any turn
    # glyph below it means a newer turn owns the pane and the old refusal is history.
    for ln in lines[done + 1:]:
        core = ln.strip()
        if core[:1] in "●⏺⎿✻" or (_PROMPT_LINE.match(ln) and core.lstrip("❯").strip()):
            return None
    dur = _TURN_DONE.match(lines[done]).group("dur")
    if dur and not _TURN_SHORT.fullmatch(dur):
        return None
    start = next((i for i in range(done - 1, -1, -1) if _PROMPT_LINE.match(lines[i])), -1)
    turn = [ln.strip() for ln in lines[start + 1:done]]
    # A refused turn prints nothing but its `⎿` result. Agent output (`●`) or a tool call
    # (`⏺`) means the turn ran, and any `⎿` in it is that tool's result, not the CLI's.
    if any(core[:1] in "●⏺" for core in turn):
        return None
    in_result = False
    for core in turn:
        if core.startswith("⎿"):
            in_result = True
        if in_result and _refusal_line(core):
            return "turn-rejected", core.lstrip("⎿").strip()
    return None


# runtime-health health string → supervisor state, for the non-gate branches.
_BASE_TO_STATE = {
    "offline": ("crashed", "core process/session not found"),
    "needs_login": ("logged-out", "core not authenticated (needs a sign-in)"),
    "idle": ("idle-ready", "ready for a task"),
    "working": ("running", "actively processing"),
    # Queued tasks held by the pane (a draft, an abnormal frame): visible, never a restart.
    "blocked": ("blocked-known", "tasks queued but held by the pane (composer text or abnormal frame)"),
    # "unknown" = runtime-health saw a live session but a stale/absent core-status
    # ("running" that never advanced) → wedged. That IS the supervisor's `hung`.
    "unknown": ("hung", "core alive but stalled (status stale, no recognized prompt)"),
    # Held by the launcher for a provider limit: visible, resumes by itself, never a restart.
    "paused": ("blocked-known", "core paused for a provider limit; it resumes by itself"),
}


#: How long a worker seat's `--owes-work-cmd` answer is reused before the command runs again.
OWES_CMD_TTL_S = 30.0
_OWES_ANSWERS = {"true": True, "false": False}


def run_owes_cmd(cmd):
    """The pool's answer for a worker seat: True, False, or None for "unknown", a failed
    run or any other output."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = (r.stdout or "").strip().splitlines()
    return _OWES_ANSWERS.get(lines[-1].strip().lower()) if r.returncode == 0 and lines else None


def owes_work(seat, workspace, owes_cmd=None, memo=None, now=None):
    """Whether the seat holds work: True, False, or None when that cannot be read. The core
    reads its own queue. A worker seat's queue is its pool's: it asks the pool's injected
    `owes_cmd` (answers reused for OWES_CMD_TTL_S from when the run ended, through `memo`,
    whose `asked` counts the runs), and is False without one."""
    if seat:
        if not owes_cmd:
            return False
        fixed_now = now is not None
        now = time.monotonic() if now is None else now
        if memo is not None and memo.get("at") is not None and now - memo["at"] < OWES_CMD_TTL_S:
            return memo["owes"]
        owes = run_owes_cmd(owes_cmd)
        if memo is not None:
            memo.update(at=now if fixed_now else time.monotonic(), owes=owes, asked=memo.get("asked", 0) + 1)
        return owes
    queued = core_gate_notice.queued_count(workspace)
    return None if queued is None else queued > 0


def compose_state(pane, base_health, gateway_alive, process=True, prev_pane=None, runtime=None,
                  styled_pane: "str | None" = None, limit_stale=False, still_s=None, hook=None):
    """Refine runtime-health's coarse `base_health` into a supervisor state.

    `base_health` ∈ {offline, needs_login, working, idle, unknown} comes from
    runtime_health.derive() — the SHARED derivation. This function adds only the
    escalation-specific refinements: an active gate in the pane (finest signal),
    and the bundled-gateway-down state. Returns (state, detail, prompt, kind).

    `process` is runtime-health's `signals.process` tri-state: True (session
    seen), False (server answered "no session"), None (the probe could not run).
    `prev_pane` is the previous poll's capture, the only evidence a turn is moving.
    `runtime` is the runtime stamped on the core session (see `session_runtime`).
    `styled_pane` is the same capture taken WITH escapes, when the caller has one
    (see `classify()`); omitted it changes nothing else here.
    `limit_stale` (from `limit_step`) drops a limit banner the seat has outrun.
    `still_s` is how long the normalised pane has been unchanged (see `still_step`).
    `hook` is `core_block_signal.verdict()` for this pane: ("blocked", reason), ("clear", None),
    or None when no fresh hook record speaks for it (then the pane alone decides, as before).
    """
    if limit_stale and pane:
        pane = strip_limit_banners(pane)
    if base_health == "offline":
        return "crashed", _BASE_TO_STATE["offline"][1], None, None
    # An ACTIVE interactive gate in the pane is the finest signal — it distinguishes
    # "sitting at a prompt waiting for input" from the coarse health (e.g. the live
    # /login MENU, which runtime-health's needs_login markers don't match). Check it
    # first so we carry the prompt text + kind for ESCALATE / AUTO-ANSWER.
    hit = _live_gate(pane, styled_pane, hook) if pane else None
    if hit:
        kind, excerpt = hit
        if kind in _HUMAN_GATES:
            return "blocked-human", f"awaiting user: {kind}", excerpt, kind
        return "blocked-known", f"at known gate: {kind}", excerpt, kind
    # A refused login leaves no gate and the idle footer, and the shared health can read a
    # seat off the CORE's status file: the pane's own refusal stands until it shows a turn ran.
    expired = login_expired(pane, runtime) if pane else None
    if expired:
        return ("logged-out", "core not authenticated (login expired; no signed-in turn since)",
                expired, "login")
    if base_health == "needs_login":
        return "logged-out", _BASE_TO_STATE["needs_login"][1], None, None
    # A refused turn leaves the core at its idle footer, which every branch below reads
    # as healthy; the refusal line is the only evidence and it is finished, not a gate.
    fable = fable_refusal(pane, styled_pane) if pane else None
    if fable:
        return "blocked-known", "at known gate: fable-limit-refused", fable, "fable-limit-refused"
    refused = refused_turn(pane, styled_pane) if pane else None
    if refused:
        kind, line = refused
        return "blocked-human", f"awaiting user: {kind}", line, kind
    # After the pane: a live core held at its limit screen still shows that screen.
    if base_health == "paused":
        return "blocked-known", _BASE_TO_STATE["paused"][1], None, None
    # A sign-in, refusal or limit (on screen, or a paused queue) outranks a held dialog.
    if (hook and hook[0] == core_block_signal.BLOCKED and pane
            and not _is_idle_ready(pane, runtime) and not _turn_moving(pane, prev_pane, still_s, runtime)):
        kind = _HOOK_KIND.get(hook[1], "permission")
        tail = "\n".join([ln for ln in pane.splitlines() if ln.strip()][-14:])
        return "blocked-human", f"awaiting user: {kind} (hook)", tail or None, kind
    if not gateway_alive:
        return "gateway-down", "core up but relay gateway not running", None, None
    state, detail = _BASE_TO_STATE.get(base_health, _BASE_TO_STATE["unknown"])
    if state == "hung":
        # #2112: base_health "unknown" (live session, stale/absent core-status)
        # maps to "hung" — but an idle core writes core-status rarely, so a
        # perfectly healthy core sitting at its idle prompt routinely goes
        # "unknown" and would be FALSELY flagged hung (→ spurious ESCALATE /
        # RECOVER). If the pane POSITIVELY shows the idle-ready prompt, trust that
        # direct evidence over the stale status file: it's idle, not wedged. Only
        # a positive idle match overrides — a no-affordance pane (mid-work or truly
        # frozen) still reads hung, preserving genuine wedge detection.
        if pane and _is_idle_ready(pane, runtime, hook):
            return "idle-ready", _BASE_TO_STATE["idle"][1], None, None
        if pane and _turn_moving(pane, prev_pane, still_s, runtime):
            return "running", _BASE_TO_STATE["working"][1], None, None
        tail = "\n".join([ln for ln in (pane or "").splitlines() if ln.strip()][-14:])
        if process is None:  # no session observed = no wedge evidence; never RECOVER
            return ("unobserved", "core liveness unobserved (process probe unavailable); holding",
                    tail or None, "unknown")
        return "hung", detail, tail or None, "unknown"
    return state, detail, None, None


#: A turn in flight is frozen only once its pane has stood still this long: one quiet poll is a
#: model thinking or a long command running. The same bound cli_wedge holds a static pane to.
FROZEN_TURN_S = cli_wedge.PROVISIONAL_THRESHOLDS["static_high_conf_s"]


def _turn_moving(pane, prev_pane, still_s=None, runtime=None):
    """A turn in flight whose pane changed since the last poll, or within FROZEN_TURN_S. Clocks
    and spinners are normalised away, so a frozen CLI whose timer still ticks is not motion."""
    if not (cli_wedge.frame_working(pane) or turn_running(pane, ADAPTERS.get(runtime or "", CLAUDE))):
        return False
    if still_s is not None and still_s < FROZEN_TURN_S:
        return True
    return prev_pane is not None and cli_wedge.state_id(pane) != cli_wedge.state_id(prev_pane)


def still_step(pane, prev, now):
    """((frame id, unchanged since), seconds unchanged) after one capture; `prev` is the last
    call's pair, None at start. `now` is a monotonic clock, so a wall-clock jump moves no age.
    A missing capture is no frame, so its age is None."""
    if not pane:
        return None, None
    fid = cli_wedge.state_id(pane)
    since = prev[1] if prev and prev[0] == fid else now
    return (fid, since), now - since


# ---- Bundled-context probes (NOT part of runtime-health's coarse health). --- #
def _pgrep(pattern):
    try:
        return subprocess.run(["pgrep", "-f", pattern],
                              capture_output=True, timeout=6).returncode == 0
    except Exception:
        return False


# A healthy bridge rewrites gateway-status.json after every successful poll
# round-trip, and its long-poll is REMOTE_TASK_POLL_WAIT (default 25s) with a
# +10s request timeout — so ~35s is the worst-case gap between writes on a
# working connection. 90s leaves room for a slow round-trip without letting a
# genuinely stalled bridge read as alive.
GATEWAY_STATUS_MAX_AGE_S = 90.0

# How long a reconnecting link may go without a SUCCESSFUL poll before it reads
# down. Independent of the staleness bound above; equal today, retune separately.
GATEWAY_OUTAGE_MAX_AGE_S = 90.0


def _gateway_status(state_dir):
    """Read the bridge's own liveness sidecar. Returns True/False if the file
    is present and fresh, else None (meaning: no opinion, fall back to pgrep).

    `connected: false` covers three different conditions and only two are down.
    A retryable transport failure (`network: …` / `HTTP 5xx`) writes a growing
    `backoff_s`; the initial auth rejection writes 0; a sustained outage ages
    `last_ok_ts` past the window while backoff grows. So a retry whose last
    success is still inside GATEWAY_OUTAGE_MAX_AGE_S is a reconnecting-but-
    serving link, not a dead one — the sidecar preserves `last_ok_ts` across
    reconnect writes specifically so a consumer can tell.

    Known bound: the bridge's auth re-check loop ALSO writes a non-zero
    `backoff_s`, so a mid-session token revocation reads alive until
    `last_ok_ts` ages past the window, then reads down.
    """
    if not state_dir:
        return None
    try:
        now = time.time()
        # Serving verdict is gateway_serving's; the freshness window and the
        # reconnect grace below are this reader's. Stale -> None, as before.
        v = read_gateway_verdict(
            gateway_status_path(state_dir),
            now=now,
            max_age=GATEWAY_STATUS_MAX_AGE_S,
        )
        if v is None:
            return None
        if v.serving:
            return True
        # Reconnect grace: a lane that HAS served and is backing off stays alive
        # until its last success ages out. A never-polled lane has none to age.
        if v.backoff_s and v.last_ok_ts is not None:
            return now - v.last_ok_ts <= GATEWAY_OUTAGE_MAX_AGE_S
        return False
    except Exception:
        return None


def gateway_alive(app_data, state_dir=None):
    """Whether the relay gateway is up.

    Prefer the bridge's OWN status sidecar (the active lane's, else the primary connection's), which
    remote_gateway_bridge rewrites on every poll outcome. It reports whether the
    connection is *serving*; the pgrep paths below only ever answered "is there a
    process whose argv looks right", which is a proxy for the wrong thing.

    That proxy was also wrong in practice: on a bundled install the pattern is the
    app-data interpreter, so a bridge started under system python (as startup.sh
    does with a bare `python3`) matched nothing. Observed 2026-07-21 — the bridge
    was connected and writing a 3s-old status file while the supervisor pinned the
    core at `gateway-down`, which surfaces as a standing health-check warning.

    Falls back to the pgrep probes when the sidecar is missing or stale, so hosts
    running a bridge too old to emit it keep their previous behavior.
    """
    verdict = _gateway_status(state_dir)
    if verdict is not None:
        return verdict
    # The bundled gateway runs from the app-data interpreter (see console_status:
    # keepalive cd's into $ENGINE so the argv is relative — match the app-unique
    # runtime-python dir, which uniquely scopes to THIS app's gateway). Gateway
    # liveness is a supervisor concern the Console's coarse health folds into a
    # detail string; here it is elevated to its own state, so it stays local.
    if app_data:
        return _pgrep(os.path.join(app_data, "engine", "runtime", "python"))
    # KNOWINGLY PRIMARY-ONLY (#2503): identity-blind pgrep — a live named
    # GATEWAY_INSTANCE secondary matches this pattern and can mask a dead
    # primary. Same reasoning as startup.sh's launcher P1; instance-aware
    # probing tracked separately.
    return _pgrep("remote-gateway-bridge")


def session_runtime(socket, session):
    """The runtime the start-cli launcher stamped on the core session, or None.

    Read every poll: a runtime switch relaunches the core on the same socket, so a
    monitor started for the previous runtime keeps watching the new one."""
    try:
        r = subprocess.run(["tmux", "-S", socket, "show-environment", "-t", f"={session}",
                            "SUTANDO_CORE_RUNTIME"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").strip() if r.returncode == 0 else ""
    return out.split("=", 1)[1].strip() or None if out.startswith("SUTANDO_CORE_RUNTIME=") else None


def hook_verdict(socket, session, state_dir, now):
    """`core_block_signal.verdict()` for the core pane, or None when no record speaks for it.
    With no record for this tmux server (no hooks installed) it makes no tmux call at all."""
    if not core_block_signal.has_records(state_dir, socket):
        return None
    target = cli_wedge.core_target(socket, session)
    ident = core_block_signal.pane_identity(socket, target) if target else None
    if ident is None:
        return None
    _, pane_id, pane_pid = ident
    return core_block_signal.verdict(core_block_signal.read(state_dir, socket, pane_id), pane_pid, now)


def hook_commands(socket, session, state_dir):
    """Full commands the core pane's session may be asking about: the hook's pending permission
    request, and the unanswered Bash calls in the session's transcripts. Candidates, not a verdict."""
    if not core_block_signal.has_records(state_dir, socket):
        return []
    target = cli_wedge.core_target(socket, session)
    ident = core_block_signal.pane_identity(socket, target) if target else None
    if ident is None:
        return []
    rec = core_block_signal.read(state_dir, socket, ident[1])
    out = [c for c in [core_block_signal.pending_command(rec, ident[2])] if c]
    transcript = core_block_signal.transcript_of(rec, ident[2])
    if transcript:
        import transcript_pending
        out += [(c, "record") for c in transcript_pending.pending_commands(transcript)]
    return out


def capture(socket, session):
    """Plain capture. Kept for its own direct tests; the main loop now calls
    `capture_styled()` once and derives this text from it instead (below)."""
    target = cli_wedge.core_target(socket, session)
    return cli_wedge.capture_pane(socket, target) if target else None


def capture_history(socket, session, lines=300):
    """The pane with `lines` of scrollback above the screen; a dialog's long command may start there."""
    target = cli_wedge.core_target(socket, session)
    return cli_wedge.capture_pane(socket, target, history=lines) if target else None


def capture_styled(socket, session):
    """Styled capture (escapes kept) -- the one tmux call the main loop makes;
    its plain text is derived via `_plain()`, not a second capture."""
    target = cli_wedge.core_target(socket, session)
    return cli_wedge.capture_pane(socket, target, escapes=True) if target else None


def _hold_pane(socket, target):
    """(pane_id, pane_pid) of the target's active pane, or None. The id names one pane for
    good; the pid is what `respawn-pane` changes while the id stays."""
    try:
        r = subprocess.run(["tmux", "-S", socket, "display-message", "-p", "-t", target,
                            "#{pane_id} #{pane_pid}"], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    m = re.fullmatch(r"(%\d+) (\d+)", (r.stdout or "").strip()) if r.returncode == 0 else None
    return (m.group(1), int(m.group(2))) if m else None


def _send_step(socket, target, keys, expected_pid=None):
    import tmux_pane_keys
    try:
        r = subprocess.run(tmux_pane_keys.argv(socket, target, *keys, expected_pid=expected_pid),
                           capture_output=True, timeout=tmux_pane_keys.TIMEOUT_S)
    except Exception:
        return False
    return r.returncode == 0


def _send_step_held(socket, pane, keys):
    """One key to the pane read at the start: the sender locks and re-reads the hold, and tmux
    compares the pane's pid as it sends, so a held or replaced pane gets nothing."""
    return not _held(repr(keys[-1])) and _send_step(socket, pane[0], keys, expected_pid=pane[1])


#: The sender's exits after which nothing of the line stands in the composer and no Enter went.
_NOTHING_WENT = frozenset({2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 75, 124})
#: (socket, session, line) -> when it was last refused; the same line waits SEND_RETRY_S, whoever asks for it.
_refused_at = {}


def _send_line(socket, session, line):
    """Type `line` and Enter through the one guarded sender: Enter goes only while the composer holds
    exactly `line`. An Enter alone would run the grey suggestion Claude Code may show there.
    True sent, None nothing went, False it may stand there or have gone."""
    at = (socket, session, line)
    if _held(repr(line)) or time.monotonic() - _refused_at.get(at, -SEND_RETRY_S) < SEND_RETRY_S:
        return None
    pid = None
    if _HOLD_FILE:
        target = cli_wedge.core_target(socket, session)
        pane = _hold_pane(socket, target) if target else None
        if pane is None:
            return None
        pid = pane[1]
    try:
        out = _pg_deliver(line, session, session_runtime(socket, session) or "claude", socket_path=socket,
                          refuse_if_pending=True, read_back=True, expected_pid=pid, runner=subprocess.run)
        code, why = out.code, out.message
    except Exception as exc:  # noqa: BLE001 - as for a single key: a failed send never ends the monitor
        code, why = -1, type(exc).__name__
    if code == 0:
        _refused_at.pop(at, None)
        return True
    _refused_at[at] = time.monotonic()
    print(f"{line!r} was not sent: {why}", file=_sys.stderr, flush=True)
    return None if code in _NOTHING_WENT else False


def send_keys(socket, session, key):
    """Press one key in the core pane, or type a line: (text, "Enter"). True only when tmux took all of
    it. Else False; of a line, None when nothing of it went. A hold that was seen never gives True."""
    if isinstance(key, tuple):
        if len(key) != 2 or key[1] != "Enter":
            raise ValueError(f"not a line with its Enter: {key!r}")
        return _send_line(socket, session, key[0])
    target = cli_wedge.core_target(socket, session)
    if not target:
        return False
    pane = _hold_pane(socket, target) if _HOLD_FILE else None
    if _HOLD_FILE and pane is None:
        return False
    return _send_step_held(socket, pane, [key]) if _HOLD_FILE else _send_step(socket, target, [key])


def follow_up_step(pending, state, now, pane):
    """(key to send now or None, pending to keep). A follow-up waits for idle-ready with an
    empty composer, so a typed draft is never submitted with it; dropped after FOLLOW_UP_WINDOW_S.
    The caller keeps a given key when its send let nothing go."""
    if not pending or now - pending["at"] > FOLLOW_UP_WINDOW_S:
        return None, None
    if state == "idle-ready" and _composer_is_empty(pane):
        return pending["key"], None
    return None, pending


def answer_step(state, kind, prompt, answered_prompt, enabled=True):
    """The AUTO-ANSWER actor's pure half: the key to send now, or None.

    One send per prompt instance: the same prompt still on screen after a send is
    the gate not clearing, and typing again would answer whatever replaced it.
    """
    if not enabled or state != "blocked-known" or prompt == answered_prompt:
        return None
    return auto_answer(kind)


def gate_clock(clock, state, prompt, now):
    """(first_seen, prompt_since, prompt) for the gate on screen: when it appeared, and
    since when it has been unchanged. Any other state resets it; a changed prompt (a
    caret moved, a dialog replaced) restarts only the second clock."""
    if state not in ("blocked-human", "blocked-known"):
        return (None, None, None)
    first, since, last = clock
    if first is None:
        return (now, now, prompt)
    return (first, since if prompt == last else now, prompt)


def dismiss_step(state_dir, session, state, kind, prompt, clock, now, enabled=True):
    """The key to dismiss a picker Sutando opened itself (self_opened_gate), or None.
    No attribution record, no key: a picker a human opened is never touched."""
    if not enabled:
        return None
    return self_opened_gate.dismiss_key(
        self_opened_gate.load(state_dir, session), session=session, state=state, kind=kind,
        prompt=prompt, gate_first_seen=clock[0], prompt_since=clock[1], now=now)


#: How long a completed auto-answer stays in the signal file, so a relay that
#: polls slower than the monitor still sees it exactly once.
AUTO_ANSWER_CARRY_S = 120.0


# ESCALATE (Layer 3): a blocked core IS a HumanRequirement, so it goes through
# `src/hitl` — the Manager dedups, the projector renders the card.
from hitl.core_card import CARD_STATES as _CHAT_ESCALATE_STATES  # noqa: E402  (read by the relay too)
#: How long a signed-out reading must hold before it is carded. A refusal or 401 banner
#: the CLI recovers from on its own (a token refresh, a boot race) clears well inside it.
LOGIN_CONFIRM_S = 60.0
HITL_KIND = "core-blocked"
_TUI_SOURCE = "tui"
#: a driven click that has not moved the core by then expires as "did not take".
DRIVE_SETTLE_S = 15.0


from prompt_excerpt import prompt_excerpt  # noqa: E402  (shared with core-supervisor-relay)


def escalation_message(state, detail, kind, prompt, session=None, runtime=None, controls=None):
    """The card body. The core is blocked, so this is the only thing that will
    reach the owner until they act. `controls`: the recovery ids the card carries, so the
    copy names those buttons instead of a terminal; a limit's screen is then not quoted, since
    the CLI's own text there names commands and a purchase the card offers as its own button."""
    head = ("I am blocked and cannot continue without you."
            if state == "blocked-human" else
            "I am signed out and cannot continue without you.")
    lines = [head, "", f"State: {state} — {detail}"]
    if kind and kind != "unknown":
        lines.append(f"Gate: {kind}")
    limit = is_usage_limit(kind, prompt)
    excerpt = prompt_excerpt(prompt) if prompt and not (limit and controls) else []
    if excerpt:
        # Plain lines, not a code fence: the card renders text, and the prompt is what the owner
        # needs to read, not the pane's chrome around it.
        lines += ["", "What the terminal is showing:"] + [f"  {ln}" for ln in excerpt]
    if limit:
        from hitl.tui_gate import limit_unblock, parse_options, safe_limit_options
        options, caret = parse_options(prompt)
        menu = bool(controls is not None and caret is not None and safe_limit_options(options))
        lines += ["", limit_unblock(session, runtime, controls=controls, menu=menu)]
    elif controls and "restart_core" in controls:
        lines += ["", "Tap Restart core to start it fresh. To answer the prompt itself, use the "
                      "Runtime panel in the s.space app on the Mac it runs on."]
    else:
        lines += ["", _CORE_TERMINAL_LINE]
    return "\n".join(lines)


def _hitl_manager(out_path):
    """The shared requirement store, or None when `src/hitl` is unavailable —
    the monitor must keep writing its state file either way."""
    try:
        here = _osp.dirname(_osp.abspath(__file__))
        if here not in _sys.path:
            _sys.path.insert(0, here)
        from hitl.manager import HitlManager, HitlStore, default_store

        ws = _osp.dirname(_osp.dirname(_osp.abspath(out_path)))
        return HitlManager(HitlStore(default_store(_Path(ws))))
    except Exception as exc:  # noqa: BLE001
        # A store that cannot be BUILT is as optional as one that cannot import.
        print(f"hitl unavailable ({exc}); no card will be raised", file=_sys.stderr)
        return None


def _name_seat(req, session, seat):
    """Say which seat is asking: a card from one of several watched panes must
    name its own, and its terminal jump must name that pane's session."""
    from hitl.schema import Action
    req.title = f"{seat} · {req.title}"
    req.message = f"{seat} (tmux session {session})\n\n{req.message}"
    req.device = {"id": session, "name": seat}
    req.subject = {**(req.subject or {}), "seat": seat}
    if (req.subject or {}).get("recovery"):
        from hitl.recovery import SEAT_MODEL_SWITCH, SWITCH_MODEL
        from hitl.tui_gate import RETRY_LINE, RETRY_SEAT_LINE
        req.message = req.message.replace(RETRY_LINE, RETRY_SEAT_LINE)
        if not any(a.id.startswith(SWITCH_MODEL + ":") for a in req.actions):
            req.message = f"{req.message} {SEAT_MODEL_SWITCH}"
    req.actions = [Action(id=a.id, kind=a.kind, label=f"Open terminal ({session})")
                   if a.kind == "open_terminal" else a for a in req.actions]
    return req


#: A limit episode's automatic-switch memo outlives a pane that stopped showing the limit this long.
AUTO_SWITCH_KEEP_S = 120.0

def session_model(workspace, seat=None):
    """The model the core (`seat` None) or the worker in tmux session `seat` runs, or None."""
    import recovery_actions
    return recovery_actions.session_model(workspace, seat)


def own_offer(state, detail, kind, off=None):
    """((state, detail, kind), own): Claude Code's own Fable refusal is a turn refused for a limit like any other, and
    `own` says the automatic switch may answer it while nobody said off (limit_auto_switch). Its "Switch to ... and
    continue" row is pressed as before, unless the owner said off: then it is his."""
    human = {"fable-limit-refused": "turn-rejected", "fable-limit": "fable-limit-unfocused"}.get(kind)
    if kind == "fable-limit":
        import limit_auto_switch
        human = human if (off or limit_auto_switch.turned_off)() else None
    if not human:
        return (state, detail, kind), False
    return ("blocked-human", f"awaiting user: {human}", human), kind == "fable-limit-refused"


def auto_switch_step(memo, workspace, socket, session, runtime, seat, state, kind, prompt, now,
                     enabled=True, step=None, send=None, pane=None, own=False, look=None, press=None, moving=False):
    """(what limit_auto_switch did this tick or None, memo to keep). Runs while the settled pane stands at a
    usage limit the CLI offers no fallback of its own for (none in _AUTO_ANSWER), and after an Escape it
    sent there once this session is idle-ready, or while the model menu it opened is up; the memo is dropped once the limit is gone for AUTO_SWITCH_KEEP_S.
    A settled one is still asked at a limit: a change of the account (`moving`, or one on record) starts it anew."""
    at_limit = state in ("blocked-human", "blocked-known") and is_usage_limit(kind, prompt) \
        and auto_answer(kind) is None
    resume = memo.get("escaped") and not memo.get("settled") and state == "idle-ready"
    if at_limit:
        memo = dict(memo, seen=now)
    elif not resume and (memo.get("asked_at") is None or memo.get("settled")):
        return None, ({} if now - memo.get("seen", now) > AUTO_SWITCH_KEEP_S else memo)
    if not enabled or (memo.get("settled") and not at_limit):
        return None, memo
    import limit_auto_switch
    from hitl import tui_gate
    current = session_model(workspace, session if seat else None)
    env = dict(os.environ, SUTANDO_TMUX_SOCKET=socket, SUTANDO_TMUX_SESSION=session)
    env.pop("SUTANDO_CORE_SESSION", None)
    env.pop("SUTANDO_CORE_RUNTIME", None)
    try:
        did = (step or limit_auto_switch.step)(
            memo, workspace, socket, session, runtime, prompt if at_limit else None, seat=seat, current=current,
            menu=at_limit and tui_gate.parse_options(prompt)[1] is not None,
            send_key=send or (lambda k: send_keys(socket, session, k)), env=env, now=now, pane=pane, own=own,
            look=look or (lambda: _plain(capture_styled(socket, session) or "")), press=press,
            ready=bool(at_limit or state == "idle-ready"), moving=moving)
    except Exception as exc:  # noqa: BLE001 - the card follows as before
        print(f"limit auto-switch failed: {exc}", file=_sys.stderr, flush=True)
        memo["settled"] = True
        return None, memo
    return did, memo


def cut_short_step(pending, workspace, session, seat, state, kind, prompt, pane, now, enabled=True, tell=None):
    """Whether this monitor, started a moment ago, still has to look for a model switch the last one left in the middle
    (limit_auto_switch.cut_short). It looks once: when the session is first idle, or never when a limit is on screen,
    whose own card follows."""
    if not pending or not enabled:
        return False
    if state in ("blocked-human", "blocked-known") and is_usage_limit(kind, prompt):
        return False
    if state != "idle-ready":
        return True
    import limit_auto_switch
    if limit_auto_switch.account_change(workspace, session, seat, now).get("waits"):
        return True             # its account has just changed: a continue may be on its way
    try:
        (tell or limit_auto_switch.cut_short)(workspace, session, seat, pane, now)
    except Exception as exc:  # noqa: BLE001 - only the line is lost
        print(f"limit auto-switch: a switch left in the middle was not looked at: {exc}", file=_sys.stderr, flush=True)
    return False


def auto_switch_outcome(did, now):
    """(follow-up owed, acted): a switch of the model here, or of the account meanwhile, owes `continue` once idle; a
    switch or its menu's Escape is this tick's one action, so no other key and no card follows it, nor within the
    moment after an account change, when the limit on screen may be over."""
    follow = {"key": _FOLLOW_UP["switched"], "at": now} if did in ("switched", "moved") else None
    return follow, did in ("switched", "moved", "waits", "escaped", "unavailable", "asked", "read")


def host_reports(state, kind, states=(), kinds=()):
    """True when the host said (--no-card-state / --no-card-kind) it reports this block itself."""
    return state in states or (kind is not None and kind in kinds)


#: Prompts of a worker whose card says first where to answer; a limit, a sign-out and a refused turn have their own words.
_PROMPT_KINDS = ("permission", "selection", "press-enter", "unknown")
_CORE_TERMINAL_LINE = ("Open the Runtime panel (or the core's terminal) and answer it. "
                       "Nothing else I do can clear this one.")


def escalate(manager, state, detail, kind, prompt, session, seat=None, queued=0, runtime=None,
             workspace=None, account=None, history=None, command=None, note="", pane=None):
    """Raise ONE requirement per episode. The Manager dedups on
    (runtime, kind, device) + guard, so the prompt IS the episode key: the same
    prompt returns the same record, a different one mints a new card. A usage
    limit is keyed on the session instead, whatever its screen shows.
    With `workspace`, the card carries recovery buttons for its session (core or seat),
    and a worker's usage limit or sign-out is shown on the card it shares with the other workers at it.

    Returns the requirement, or None when nothing could be raised.
    """
    if manager is None:
        return None
    try:
        from hitl import core_card, tui_gate
        from hitl.manager import AUTH_KIND
        limit = core_card.is_limit_episode(kind, prompt)
        controls = None
        if workspace is not None:
            import recovery_actions
            controls = recovery_actions.card_controls(workspace, runtime, seat=session if seat else None, kind=kind,
                                                      prompt=prompt, limit=limit)
        req = tui_gate.requirement_for(state, kind, prompt, session, detail,
                                       escalation_message(state, detail, kind, prompt, session, runtime,
                                                          controls=controls),
                                       runtime=runtime,
                                       episode=tui_gate.LIMIT_EPISODE if limit else None,
                                       guard=(sag.card_guard(session, (account or {}).get("ref"))
                                              if kind == sag.KIND else
                                              core_card.episode_guard(session, state, kind, prompt)),
                                       controls=controls, history=history, command=command,
                                       model_names=recovery_actions.model_names(workspace, runtime) if controls else None)
        if kind == sag.KIND:
            req.title, req.message = account_card_copy(account or {})
            pair = (account or {}).get("account") or {}
            req.subject = {**(req.subject or {}), "account_email": (account or {}).get("email") or "",
                           "account_ref": (account or {}).get("ref") or "", "account_start": pair.get("start", ""),
                           "account_org": pair.get("org", ""), "account_paired": bool(pair),
                           "account_dont_ask": bool((account or {}).get("dont_ask"))}
        if controls and limit and not seat:
            line = recovery_actions.models_line(workspace, runtime, prompt)
            if line:
                req.message = f"{req.message}\n\n{line}"
        if note and limit:
            req.message = f"{note}\n\n{req.message}"
        if queued:
            req.message = f"{req.message}\n\n{core_gate_notice.card_line(queued)}"
        if seat:
            req = _name_seat(req, session, seat)
            if kind in _PROMPT_KINDS and not limit and workspace is not None and session.startswith(recovery_actions.WORKER_SESSION):
                import worker_prompt_advice
                here = bool(req.subject.get("option_for_action")) or any(a.kind == "continue" for a in req.actions)
                body = req.message.replace(_CORE_TERMINAL_LINE, "").rstrip()
                req.message = f"{worker_prompt_advice.lead(seat, prompt, here)}\n\n{body}"
        if limit and seat and workspace is not None and session.startswith(recovery_actions.WORKER_SESSION):
            import worker_limit_card
            got = worker_limit_card.raise_member(manager, workspace, req, seat, prompt, pane)
        elif req.kind == AUTH_KIND and seat and workspace is not None and session.startswith(recovery_actions.WORKER_SESSION):
            import worker_sign_in_card
            got = worker_sign_in_card.raise_member(manager, workspace, req, seat)
        else:
            got = manager.create(req)
        if got.id == req.id:
            if kind == sag.KIND and workspace is not None:
                sag.note(workspace, (account or {}).get("ref") or "", seat or sag.CORE, "carded",
                         str(((account or {}).get("info") or {}).get("label") or ""))
            return got
        # A limit card kept open after a tap is rewritten from this screen, as the same message.
        import recovery_actions as _ra
        return _ra.reread_card(manager, got, req)
    except Exception as exc:  # noqa: BLE001 — never let the card take down the monitor
        print(f"hitl escalation failed: {exc}", file=_sys.stderr)
        return None


def idle_seat_guess(seat, state, kind, prompt, owes):
    """A worker seat known to owe no work whose screen only might be a prompt: nobody waits on it, and the
    guess has been wrong about a seat that was fine, so the owner gets no card for it. `owes()` is asked last."""
    return bool(seat and state in ("blocked-human", "blocked-known") and _ambiguous_gate(kind, prompt)
                and owes() is False)


def login_confirm_step(since, state, kind, now, confirm_s=LOGIN_CONFIRM_S):
    """(settling, since) for a signed-out reading: it settles until it has held for
    `confirm_s`; any other reading resets the clock."""
    if state != "logged-out" and kind != "login":
        return False, None
    since = now if since is None else since
    return now - since < confirm_s, since


def card_step(pane_present, state, idle_ticks, stable, settling=False):
    """One tick's verdict for the session's cards: ("hold"|"escalate"|"resolve", idle_ticks).
    A failed capture is no evidence (hold); a prompt still settling (a dialog re-rendering
    under the entry debounce) is blocked, not idle (hold); leaving the blocked set resolves
    only after `stable` consecutive ticks, the same debounce entering it needs (P1-24)."""
    if not pane_present or settling:
        return "hold", idle_ticks
    if state in _CHAT_ESCALATE_STATES:
        return "escalate", 0
    idle_ticks += 1
    return ("resolve" if idle_ticks >= max(1, int(stable)) else "hold"), idle_ticks


def resolve_escalations(manager, session, pane=None, runtime=None, workspace=None):
    """Clear THIS session's requirements once its core is no longer blocked —
    the card says answered because the core moved, not because anyone clicked.

    Scoped by session: one worker recovering must not clear a sibling's card.
    A signed-out card clears only on positive proof in `pane` that the CLI is signed in:
    a turn that ran, or output after the refusal (worker_auth_state). A newer prompt, a
    spinner, an empty capture or a health verdict read off another session's status
    file is not "Sutando has continued its work". A usage-limit card clears only once
    `tui_gate.limit_card_holds` says the limit no longer holds the pane. A recovery click
    still owed its receipt is the executor's to close (recovery_actions).
    """
    if manager is None:
        return []
    try:
        from hitl.manager import AUTH_KIND
        from hitl.tui_gate import limit_card_holds
        signed_in = authenticated_turn(pane, runtime) or refusal_answered(pane, runtime)
        done = []
        for r in manager.active():
            subj = r.subject or {}
            if subj.get("source") != _TUI_SOURCE or subj.get("session") != session:
                continue
            if r.kind == AUTH_KIND and not signed_in:
                continue
            if limit_card_holds(r, pane, runtime):
                continue
            if workspace is not None and _awaiting_recovery(workspace, r):
                continue
            manager.resolve(r.id)   # returns blocked task ids, not a verdict
            done.append(r.id)
        if done:
            import worker_limit_card
            import worker_sign_in_card
            worker_limit_card.sync(manager)
            worker_sign_in_card.sync(manager)
        return done
    except Exception as exc:  # noqa: BLE001
        print(f"hitl resolve failed: {exc}", file=_sys.stderr)
        return []


def _card_open(manager, session):
    """Whether this session has an open session-account card."""
    try:
        return any((r.subject or {}).get("session") == session and (r.subject or {}).get("gate") == sag.KIND
                   for r in manager.active())
    except Exception:  # noqa: BLE001 - unread: let the manager dedup decide
        return True


def _pressed(manager, session):
    """Whether an open card of this session holds an answer that is still to be typed or checked."""
    try:
        return any((r.subject or {}).get("session") == session and r.status != "pending" for r in manager.active())
    except Exception:  # noqa: BLE001 - unread: go on as with a pressed card
        return True


def _awaiting_recovery(workspace, req):
    import recovery_actions
    return recovery_actions.awaiting_executor(workspace, req)


def shared_limit_step(manager, workspace):
    """worker_limit_card.step, apart from this session's own taps: its failure must not keep those from running."""
    try:
        import worker_limit_card
        worker_limit_card.step(manager, workspace)
    except Exception as exc:  # noqa: BLE001
        print(f"shared limit card failed: {exc}", file=_sys.stderr)


def recovery_step(manager, workspace, socket, session, runtime, seat, enabled=True, retry_cmd=None, script=None):
    """Run each accepted recovery tap on this session's cards; the core's monitor also keeps the
    paused card. Returns the keys owed once the pane is idle, or None. Never fatal."""
    if manager is None or not enabled:
        return None
    try:
        import recovery_actions
        shared_limit_step(manager, workspace)
        pending = recovery_actions.has_pending(workspace)
        brain = recovery_actions.session_env(socket, session, "CLAUDE_CONFIG_DIR") if seat and pending else None
        target = recovery_actions.Target(workspace, socket, session, seat=seat or None,
                                         send_key=lambda k: send_keys(socket, session, k), brain=brain,
                                         retry_cmd=retry_cmd, read_pane=lambda: capture_styled(socket, session),
                                         answer_account=lambda acct, dont_ask: answer_account(socket, session, acct, dont_ask),
                                         approve_pair=lambda acct: approve_account_pair(script, workspace, acct))
        owed = []
        # A tap can run a script that types (a model switch): the hold is read as it is claimed.
        recovery_actions.run_pending(manager, target, follow_ups=owed,
                                     admit=lambda: _hold_open("a recovery tap"))
        if not seat:
            recovery_actions.hold_card_step(manager, workspace, session, runtime,
                                            queued=core_gate_notice.queued_count(workspace) or 0)
        return owed[-1] if owed else None
    except Exception as exc:  # noqa: BLE001
        print(f"recovery actions failed: {exc}", file=_sys.stderr)
        return None


def models_step(manager, workspace, socket, session, runtime, seat, state, kind, prompt, pane):
    """Read the runtime's own model list off its picker (runtime_models), opening it once on a
    core a limit refused, and give the open limit card its model buttons. Never fatal."""
    try:
        import recovery_actions
        import runtime_models
        got = runtime_models.probe_step(workspace, session, runtime, bool(seat), state,
                                        is_usage_limit(kind, prompt) and kind == "turn-rejected", pane,
                                        lambda k: send_keys(socket, session, k))
        if got in ("ours", "read") and not seat and manager is not None:
            recovery_actions.refresh_limit_card(manager, workspace, session, runtime)
        return got
    except Exception as exc:  # noqa: BLE001
        print(f"runtime model list failed: {exc}", file=_sys.stderr)
        return ""


#: A session in one of these still needs the owner; anything else is the block having lifted.
_BLOCKED_STATES = ("blocked-human", "blocked-known", "logged-out", "hung")


def verify_step(manager, workspace, session, blocked, state=None, socket=None, seat=None, retry_cmd=None):
    """After a recovery action, the same card says whether the session is working again (and the
    waiting work resumed) or still blocked (recovery_actions.verify_step); never a new card. A
    worker seat passes its pool's `retry_cmd`, the restart an Escape that did not unblock falls back to.
    Never fatal."""
    if manager is None:
        return []
    try:
        import recovery_actions
        target = (recovery_actions.Target(workspace, socket, session, seat=seat, retry_cmd=retry_cmd)
                  if seat and retry_cmd and socket else None)
        return recovery_actions.verify_step(manager, workspace, session, blocked, state=state, target=target)
    except Exception as exc:  # noqa: BLE001
        print(f"recovery verify failed: {exc}", file=_sys.stderr)
        return []


def crash_loop_step(manager, workspace, session, runtime, last_pane, now):
    """The core's crash-loop card (core_crash_loop); never fatal to the monitor."""
    try:
        import core_crash_loop
        return core_crash_loop.step(manager, workspace, session, runtime, last_pane, now)
    except Exception as exc:  # noqa: BLE001
        print(f"crash-loop card failed: {exc}", file=_sys.stderr)
        return []


# The pane states that show the runtime carried on after a driven answer. A blocked state is not
# one: it is also a refused turn, a usage limit and a paused queue, so it closes the card neutral.
_CARRIED_ON_STATES = ("idle-ready", "running")


def settle_driven(manager, session, prompt, state):
    """Resolve each driven card whose dialog has left the screen: its keys took, so a later
    prompt, even an identical one, mints a new card instead of deduping onto the answered one."""
    if manager is None:
        return []
    try:
        from hitl import tui_gate
        from hitl.schema import STATUS_IN_PROGRESS
        done = []
        for r in manager.active():
            subj = r.subject or {}
            if (subj.get("source") != _TUI_SOURCE or subj.get("session") != session
                    or r.status != STATUS_IN_PROGRESS or not subj.get("driven_at")
                    or tui_gate.limit_card(r)):
                continue
            if tui_gate.guard_for(session, prompt, state) != r.guard:
                if state in _CARRIED_ON_STATES:
                    # Only a runtime seen carrying on is success; a crash or a stall closes neutral.
                    with manager.store.locked():
                        cur = manager.get(r.id)
                        if cur is not None:
                            cur.subject = {**(cur.subject or {}), "driven_settled": time.time()}
                            manager.store.save(cur)
                manager.resolve(r.id)
                done.append(r.id)
        return done
    except Exception as exc:  # noqa: BLE001 — never let the settle take down the monitor
        print(f"hitl settle failed: {exc}", file=_sys.stderr)
        return []


def _ask_again(manager, req_id, note):
    import recovery_actions
    return recovery_actions.ask_again(manager, req_id, note)


def drive_escalations(manager, session, prompt, state, send):
    """Realise a click as keys against the dialog on screen NOW, once; a dialog that
    changed since the click expires the card (a usage-limit card asks again instead).
    Returns [(req_id, keys or None)]."""
    if manager is None:
        return []
    acted = []
    try:
        from hitl import recovery, tui_gate
        from hitl.manager import POLICY_DECIDER
        from hitl.schema import STATUS_IN_PROGRESS

        def _expire(req_id, note):
            # A limit card is one message per episode: it asks again with the note, never a new card.
            if _ask_again(manager, req_id, note):
                return
            with manager.store.locked():
                cur = manager.get(req_id)
                if cur is not None:
                    cur.answer = {"note": note}
                    # The driver's own words, apart from `answer`: the card's result line shows only these.
                    cur.subject = {**(cur.subject or {}), "driver_note": note}
                    manager.store.save(cur)
            manager.expire(req_id)

        for r in manager.active():
            subj = r.subject or {}
            if (subj.get("source") != _TUI_SOURCE or subj.get("session") != session
                    or r.status != STATUS_IN_PROGRESS or not r.chosen_action
                    or r.decided_by == POLICY_DECIDER or recovery.is_recovery(r.chosen_action)):
                continue  # a recovery click is no keystroke: recovery_step runs it
            keys = tui_gate.keys_for(r, prompt, state)
            if subj.get("driven_at"):
                # Still the same dialog after the settle window: the keys did not take.
                # A different dialog: the core moved, resolve_escalations closes it.
                if keys is not None and time.time() - subj["driven_at"] > DRIVE_SETTLE_S:
                    _expire(r.id, tui_gate.DID_NOT_TAKE_NOTE)
                    acted.append((r.id, None))
                continue
            if keys is None:
                _expire(r.id, tui_gate.STALE_NOTE)
                acted.append((r.id, None))
                continue
            sent = []
            for k in keys:
                if not send(k):
                    break
                sent.append(k)
            if len(sent) < len(keys):
                # A half-walked caret is a dialog nobody can reason about: never
                # finish it later. Record what went in, then hand it to the human.
                with manager.store.locked():
                    cur = manager.get(r.id)
                    if cur is not None:
                        cur.subject = {**(cur.subject or {}), "driven_keys": sent, "driven_partial": True}
                        manager.store.save(cur)
                _expire(r.id, tui_gate.DID_NOT_TAKE_NOTE)
                acted.append((r.id, None))
                continue
            with manager.store.locked():
                cur = manager.get(r.id)
                if cur is not None:
                    cur.subject = {**(cur.subject or {}), "driven_at": time.time(), "driven_keys": sent}
                    manager.store.save(cur)
            acted.append((r.id, sent))
    except Exception as exc:  # noqa: BLE001 — never let the driver take down the monitor
        print(f"hitl drive failed: {exc}", file=_sys.stderr)
    return acted


_REPO = _Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root


_LIMIT_LINE = tuple(rx for name, rx in cli_wedge.ABNORMAL_PATTERNS if name in cli_wedge.PROVIDER_LIMIT_PATTERNS)


def limit_reset(text, now=None):
    """(words, epoch or None): when the limit banner's own line says it resets; ('', None) when it does
    not. No other line of the pane is read: none of it may reach the DM."""
    now = time.time() if now is None else now
    lines = str(text or "").splitlines()
    for line in reversed(lines):
        if any(rx.search(line) for rx in _LIMIT_LINE):
            at = core_limit_hold.parse_reset(line, now)
            words = core_quota_notice.reset_from_epoch(at, now) if at else core_quota_notice.reset_from_text(line)
            if words:
                return words, at
            break
    # The limit menu's own option names the time when the banner does not:
    # "Wait here, then continue automatically at Nov 28 at 1pm".
    for line in reversed(lines):
        if _MENU_RESUME.search(line):
            at = core_limit_hold.parse_reset(line, now)
            if at:
                return core_quota_notice.reset_from_epoch(at, now), at
    return "", None


_MENU_RESUME = re.compile(r"\bcontinue automatically at\b", re.I)


def quota_step(quota, limited, text, now=None, note="", switched=False):
    """The core's quota notice (core_quota_notice): the account card once per limit, cleared once the
    pane shows the core idle or working again. Never fatal to the monitor."""
    if quota is None:
        return ""
    try:
        done = quota.hit(*limit_reset(text, now), tasks=core_quota_notice.owner_waiting(quota.workspace),
                         credits=core_quota_notice.credits_offered(text, quota.workspace), note=note,
                         **({"switched": True} if switched else {})) \
            if limited else quota.cleared(by_screen=True)
    except Exception as exc:  # noqa: BLE001
        done = f"quota-failed ({type(exc).__name__})"
    if done:
        print(f"quota: {done}", file=_sys.stderr, flush=True)
    return done


def is_signed_out(state, kind):
    """A settled reading of the core signed out: its login refused, or Claude's login menu on screen."""
    return state == "logged-out" or (state in ("blocked-human", "blocked-known") and kind == "login")


def signed_out_step(quota, state, kind, runtime, now=None):
    """While the core (Claude Code) stands signed out, the owner gets the account card the way a usage
    limit sends it: once when it starts, then once for each owner message that arrives meanwhile
    (core_quota_notice, why SIGNED_OUT). The episode ends where a limit's does: the pane idle or
    working again (limit_reply_step). Returns what was done, or ''."""
    if quota is None or runtime not in (None, "claude") or not is_signed_out(state, kind):
        return ""
    try:
        done = quota.hit(tasks=core_quota_notice.owner_waiting(quota.workspace),
                         why=core_quota_notice.SIGNED_OUT)
    except Exception as exc:  # noqa: BLE001 - never let the card take down the monitor
        done = f"signed-out-card-failed ({type(exc).__name__})"
    if done:
        print(f"signed out: {done}", file=_sys.stderr, flush=True)
    return done


def card_replaces_notice(quota, kind, prompt, now=None):
    """Whether the core's usage-limit screen is told by the account card, posted, in place of the
    paused notice and the monitor's limit card. A rate limit keeps its notice."""
    if quota is None or not is_usage_limit(kind, prompt):
        return False
    limit = core_limit_hold.classify_text(prompt or "", time.time() if now is None else now)
    return (limit is None or limit.kind == "usage-limit") and quota.carded()


def _clock(at):
    return time.strftime("%-I:%M %p", time.localtime(at))


def stuck_menu_card(hitl, workspace, seat, label, runtime, prompt, move, since=None, limit=""):
    """The one card for a worker that is still on its usage-limit menu a minute after its account moved:
    which worker stands still, since when, and that one tap on Continue makes it go on (the existing Retry now
    for a seat: Escape through the guarded sender, then continue, checked, restarted if still blocked). One per
    seat and move (its guard), cleared when the seat leaves the menu. Never raises. True only when the card is
    posted (or already open for this screen); False when it could not be, or another card of the seat is open.
    `limit`: "new" when it is known to be the new account's own limit, "unknown" when it may be either's."""
    try:
        import hashlib
        from hitl import recovery, tui_gate
        from hitl.schema import Action
        guard = "stuck-menu-" + hashlib.sha256(f"{seat}|{move}".encode()).hexdigest()[:12]
        if any((r.device or {}).get("id") == seat and not (r.guard or "").startswith("stuck-menu-")
               for r in hitl.active()):
            return False
        who = label or seat
        when = f" since {_clock(since)}" if since else ""
        why = {"new": "the account it moved to is at its usage limit too. Continue tries again now; it goes on once that limit "
                      "resets, or on another account.",
               "unknown": "after its account moved it still stands at a usage limit, which may be the previous account's. "
                          "One tap on Continue makes it try again."}.get(
            limit, "after its account moved it is still on its usage-limit menu. One tap on Continue makes it go on.")
        text = (f"{who} has stood still{when}: {why} If it is still stuck after that, it is restarted; "
                "the restart keeps its conversation and its waiting tasks.")
        req = tui_gate.requirement_for("blocked-human", "limit-menu-after-switch", prompt, seat, "awaiting user: usage-limit menu",
                                       text, runtime=runtime, guard=guard, controls=[recovery.RETRY_NOW])
        req.actions = [Action(id=a.id, kind=a.kind, label="Continue") if a.id == recovery.RETRY_NOW else a
                       for a in req.actions]
        if label:
            req = _name_seat(req, seat, label)
        hitl.create(req)
        return True
    except Exception as exc:  # noqa: BLE001 — a card that cannot be posted never takes down the monitor
        print(f"stuck-menu card failed: {exc}", file=_sys.stderr)
        return False


def limit_reply_step(workspace, settled, seen, pane, runtime, now=None, repo=_REPO, styled=None,
                     seat=None, label=None, retry_cmd=None, card_surface=False, quota=None,
                     account_cmd=None, auto=None, hitl=None, note=""):
    """While a live seat stands at a provider-limit screen, hold it and act on the owner's bare
    "switch to <model>" / "retry now" replies (core_limit_hold). Once its pane shows it idle or
    working again, a hold that screen caused is lifted. `settled` and `seen` are (state, kind,
    prompt) after and before the debounce. The core's seat is `seat` None; a worker seat (its tmux
    session) acts only with the `retry_cmd` argv its pool injected. The core's `quota` notice, when
    given, sends the account card for a usage limit in place of the paused notice; a card that cannot
    be posted leaves the notice to tell it. A held worker seat whose folder is signed in to another
    account than the one it runs on is restarted with the `account_cmd` argv its pool injected
    (core_limit_hold.restart_seat_on_account_change). With `auto` (core_quota_notice.AutoSwitch), a
    usage limit is first offered to the account command's own switch: while that deals with it, nothing
    is held or carded. A model's own limit (limit_auto_switch.model_only) is never offered to it.
    Returns the reply ids acted on."""
    if runtime not in (None, "claude"):
        return []  # the hold, its replies and the model aliases are Claude Code's
    if seat and not retry_cmd:
        return []
    relaunch = ({"command": list(retry_cmd)} if seat else
                {"launcher": str(repo / "src" / "agent" / "start-cli.sh"),
                 "switch": str(repo / "scripts" / "switch-model.sh")})
    try:
        if not seat and core_limit_hold.release_on_account_change(workspace, now, live=True):
            print("limit hold lifted: the core is signed in to another account", file=_sys.stderr, flush=True)
        state, kind, prompt = settled
        if state == "blocked-human" and is_usage_limit(kind, prompt):
            carded, tried = False, note
            limit = core_limit_hold.classify_text(prompt or "", time.time() if now is None else now)
            usage = limit is None or limit.kind == "usage-limit"
            if auto is not None and usage:
                import limit_auto_switch
                model = limit_auto_switch.model_only(workspace, runtime, prompt, session_model(workspace, seat),
                                                     pane)
                if model:
                    note = limit_auto_switch.model_only_note(model)
                else:
                    held, note = auto.step(*limit_reset(prompt, now), now=now)
                    if held:
                        return []
                note = " ".join(filter(None, (tried, note)))
            if not seat and quota is not None and usage:
                unsure = core_limit_hold.account_change(workspace, None, now).get("waits")
                quota_step(quota, True, prompt, now, note=note, **({"switched": True} if unsure else {}))
                carded = card_replaces_notice(quota, kind, prompt, now)
                if not carded:
                    quota.yield_to_notice()
            if core_limit_hold.hold_while_wedged(workspace, prompt, now, seat=seat, seat_label=label,
                                                 card_surface=card_surface, account_card=carded) is None:
                return []
            if seat and account_cmd:
                owed = core_limit_hold.seat_move_due(workspace, seat, now)
                if owed:
                    at = time.time() if now is None else now
                    waited = core_limit_hold.note_seat_waiting(workspace, seat, owed, at)
                    change = core_limit_hold.account_change(workspace, seat, at)
                    if hitl is not None and not change.get("quiet") and at - waited >= core_limit_hold.SEAT_WAITING_CARD_S \
                            and core_limit_hold.seat_card_due(workspace, seat, at):
                        if stuck_menu_card(hitl, workspace, seat, label, runtime, prompt, str(int(waited)), waited,
                                           limit="unknown" if change.get("waits") else "new" if change else ""):
                            core_limit_hold.mark_seat_carded(workspace, seat)
                        else:
                            core_limit_hold.note_seat_card_tried(workspace, seat, at)
                if core_limit_hold.restart_seat_on_account_change(workspace, seat, account_cmd, now):
                    print("seat restart asked: it is signed in to another account", file=_sys.stderr, flush=True)
                    return []
            return core_limit_hold.handle_owner_actions(workspace, now, relaunch=relaunch, seat=seat)
        seen_state, seen_kind, seen_prompt = seen
        if pane and pane.strip() and not (seen_state == "blocked-human" and is_usage_limit(seen_kind, seen_prompt)) \
                and not is_signed_out(seen_state, seen_kind) \
                and ((_is_idle_ready(pane, runtime) and refused_turn(pane, styled) is None) or cli_wedge.frame_working(pane)):
            core_limit_hold.release_pane_hold(workspace, now, seat=seat)
            if seat:
                core_limit_hold.clear_seat_waiting(workspace, seat)
            if auto is not None:
                auto.clear()
            if not seat:
                quota_step(quota, False, "", now)
    except Exception as exc:  # noqa: BLE001 — never let the hold take down the monitor
        print(f"limit reply step failed: {exc}", file=_sys.stderr)
    return []


def notice_queued(manager, req, workspace, state, kind):
    """Tell each queued task why it is on hold (core_gate_notice); never fatal to the monitor."""
    try:
        return core_gate_notice.notice_queued(manager, req, workspace, state, kind)
    except Exception as exc:  # noqa: BLE001
        print(f"queued-task notice failed: {exc}", file=_sys.stderr)
        return []


def _atomic_write(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def _hold_tick(tick, seconds):
    """Take the seat's `tick` lock (core_monitor_reload.TickLock). When it cannot be had, the state file says
    so before this monitor acts again, after one more wait: the pool's sweep may just have read the old word."""
    if tick.take() or tick.told:
        return
    try:
        with open(tick.out, encoding="utf-8") as fh:
            reading = json.load(fh)
    except (OSError, ValueError):
        reading = {}
    _atomic_write(tick.out, {**(reading if isinstance(reading, dict) else {}), "tick_lock": tick.reading()})
    tick.told = True
    print("the tick lock could not be taken; running without it", file=_sys.stderr, flush=True)
    _sleep(seconds)


def _rest(seconds, tick):
    """The wait between ticks; a worker seat's `tick` lock is free only here."""
    if tick is None:
        _sleep(seconds)
        return
    tick.drop()
    try:
        _sleep(seconds)
    finally:
        _hold_tick(tick, seconds)


def _sleep(seconds):
    """The loop's own wait. A test stubs this one, not time.sleep: libraries the loop calls sleep too."""
    time.sleep(seconds)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--session", default="sutando-core")
    ap.add_argument("--out", required=True)
    ap.add_argument("--app-data", default="", help="app-support dir (for gateway probe)")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--stable", type=int, default=2,
                    help="consecutive identical prompt polls before escalating (debounce)")
    ap.add_argument("--login-confirm-s", type=float, default=LOGIN_CONFIRM_S,
                    help="seconds a signed-out reading must hold before it is carded")
    ap.add_argument("--once", action="store_true", help="one tick then exit (for tests/probes)")
    ap.add_argument("--no-auto-answer", dest="auto_answer", action="store_false",
                    help="report allowlisted gates without typing their safe answer")
    ap.add_argument("--no-chat-escalation", dest="chat_escalation", action="store_false",
                    help="write the supervisor state but never raise a card for a block")
    ap.add_argument("--seat", default="",
                    help="who this pane is, named on every card it raises (default: none)")
    ap.add_argument("--helper-receipt-dir", help="publish an external-helper startup receipt")
    ap.add_argument("--retry-cmd", default="",
                    help="a worker seat's restart, as one shell-quoted argv its pool injects; with it "
                         "the owner's \"retry now\" reply to the seat's limit pause restarts that seat")
    ap.add_argument("--account-change-cmd", default="",
                    help="a worker seat's restart for a sign-in to another account, as one shell-quoted "
                         "argv its pool injects; without it a seat is never restarted for that")
    ap.add_argument("--owes-work-cmd", default="",
                    help="a worker seat's \"does it owe work\" check, as one shell-quoted argv its pool "
                         "injects, printing true, false or unknown; without it a seat owes none")
    ap.add_argument("--quota-card-script", default=str(_REPO / "skills" / "account-switch" / "scripts" / "account_card.py"),
                    help="the core's account card script (default: this checkout's), so a usage-limit "
                         "screen sends the owner that card whichever launcher started this monitor (one "
                         "started while the core ran on Codex outlives a switch to Claude Code); '' for none")
    ap.add_argument("--no-card-state", action="append", default=[], metavar="STATE",
                    help="raise no card for this state: the host reports it itself (repeatable)")
    ap.add_argument("--no-card-kind", action="append", default=[], metavar="KIND",
                    help="raise no card for this gate kind: the host reports it itself (repeatable)")
    ap.add_argument("--hold-file", default="",
                    help="send no keys to the pane while this file exists; a host re-launching the core sets "
                         "it with `core_input_hold.py set`, which waits out a key being sent")
    ap.add_argument("--launch-stamp", default="",
                    help="the launcher's version of the code this monitor loads; read from this "
                         "process's arguments by a later launch (core_monitor_reload.py) or the pool's sweep, unused here")
    a = ap.parse_args()
    global _HOLD_FILE
    _HOLD_FILE = a.hold_file or None
    if _HOLD_FILE:
        import tmux_pane_keys
        os.environ[tmux_pane_keys.HOLD_ENV] = _HOLD_FILE  # every sender this monitor starts
    if a.helper_receipt_dir:
        from external_core_helpers import publish
        from workspace_default import resolve_workspace
        publish(a.helper_receipt_dir, "monitor", __file__, resolve_workspace(),
                a.socket, a.session, passive=not (a.once or a.auto_answer or a.chat_escalation),
                output=a.out)

    # Make bare `tmux` resolvable before ANY probe (ours or runtime-health's) —
    # else a detached spawn without Homebrew on PATH reads a healthy core as crashed.
    _ensure_tmux_on_path()

    # Point the SHARED runtime-health derivation at THIS core's socket/session so
    # the supervisor and the Console's status strip read the same liveness core.
    os.environ["SUTANDO_TMUX_SOCKET"] = a.socket
    rh = _load_runtime_health()
    rh.TMUX_SOCKET = a.socket
    rh.SESSION = a.session

    last_sig = None
    hitl = _hitl_manager(a.out) if a.chat_escalation else None
    stable_prompt = 0
    last_prompt = None
    answered_prompt = None
    last_answered = None
    typed_at = {}
    typed_episodes = {}
    follow_up = None
    auto_memo = {}
    just_started = True
    account_memo = {}
    resumed_at = None
    idle_ticks = 0
    stood = {}
    login_since = None
    prev_pane = None
    still = None
    banner_baseline = None
    owes_cmd = shlex.split(a.owes_work_cmd) if a.owes_work_cmd else None
    owes_memo = {}
    clock = (None, None, None)
    last_runtime = None  # a failed tmux read keeps the last runtime, not "claude"
    last_live_pane = None
    state_dir = os.path.dirname(os.path.abspath(a.out))
    workspace = _Path(os.path.dirname(state_dir))
    quota = None
    if a.quota_card_script and not a.seat and os.path.isfile(a.quota_card_script):
        def _log(*parts):
            print(*parts, file=_sys.stderr, flush=True)
        quota = core_quota_notice.QuotaNotice(
            workspace, "Claude Code",
            core_quota_notice.card_sender([_sys.executable, a.quota_card_script], workspace, _log), _log,
            runtime="claude", signin=lambda: core_limit_hold.account_fingerprint(core_limit_hold.launch_folder(workspace)))
    auto_account = None
    if a.quota_card_script and os.path.isfile(a.quota_card_script):
        auto_account = core_quota_notice.AutoSwitch(core_quota_notice.auto_asker(
            [_sys.executable, a.quota_card_script], workspace, a.session if a.seat else "",
            lambda *parts: print(*parts, file=_sys.stderr, flush=True)),
            lambda *parts: print(*parts, file=_sys.stderr, flush=True))
    tick = None
    if a.seat and not a.once:
        import core_monitor_reload
        tick = core_monitor_reload.TickLock(a.out)
        _hold_tick(tick, a.interval)
    while True:
        # Before the capture, so this tick reads the pane a recovery action left.
        if a.chat_escalation:
            owed = recovery_step(hitl, workspace, a.socket, a.session, last_runtime, a.seat,
                                 retry_cmd=shlex.split(a.retry_cmd) if a.retry_cmd else None,
                                 script=a.quota_card_script)
            if owed:
                follow_up = {"key": owed, "at": time.time()}
        # One capture, not two: deriving `pane` from `styled_pane` guarantees
        # both views describe the exact same frame (no plain/styled race).
        styled_pane = capture_styled(a.socket, a.session)
        pane = _plain(styled_pane) if styled_pane is not None else None
        base = rh.derive()  # shared: offline|needs_login|working|idle|unknown
        runtime = session_runtime(a.socket, a.session) or last_runtime
        last_runtime = runtime
        # Asked only under a banner: limit_step reads nothing else of it.
        asked = owes_memo.get("asked")
        owes = owes_work(a.seat, workspace, owes_cmd, owes_memo) if limit_banner(pane or "") else None
        if owes_memo.get("asked") != asked:
            continue  # the query took time: act only on a frame captured after it, with its answer cached
        if left_continue_step(workspace, a.socket, a.session, pane, runtime, a.seat, a.auto_answer,
                              styled=styled_pane, stood=stood):
            continue  # read again without the word
        limit_stale, banner_baseline = limit_step(pane, banner_baseline, workspace, a.socket, a.session,
                                                   owes_work=owes)
        still, still_s = still_step(pane, still, time.monotonic())
        state, detail, prompt, kind = compose_state(
            pane or "", base.get("health", "unknown"),
            gateway_alive(a.app_data, os.path.dirname(os.path.abspath(a.out))),
            process=(base.get("signals") or {}).get("process", True), prev_pane=prev_pane,
            runtime=runtime, styled_pane=styled_pane, limit_stale=limit_stale, still_s=still_s,
            hook=hook_verdict(a.socket, a.session, state_dir, time.time()))
        (state, detail, kind), own = own_offer(state, detail, kind)
        prev_pane = pane
        if pane and pane.strip():
            last_live_pane = pane
        if a.chat_escalation and a.auto_answer and models_step(hitl, workspace, a.socket, a.session, runtime,
                                                               a.seat, state, kind, prompt, pane) == "ours":
            # The model picker on screen is the one read for the card's model list; it is no gate.
            if a.once:
                return
            _rest(a.interval, tick)  # pragma: no cover - daemon heartbeat (tests use --once)
            continue
        if a.chat_escalation and not a.seat:
            crash_loop_step(hitl, workspace, a.session, runtime, last_live_pane, time.time())
        clock = gate_clock(clock, state, prompt, time.time())
        seen_state, seen_prompt, seen_kind = state, prompt, kind  # before the debounce masks a new dialog

        # Debounce prompt escalation: only surface once the SAME prompt persists
        # (not a menu the core is actively navigating through).
        settling = False
        login_settling, login_since = login_confirm_step(login_since, state, kind, time.time(),
                                                         a.login_confirm_s)
        if state in ("blocked-human", "blocked-known"):
            # A limit's screen repaints (a clock, a refused delivery); the episode is what settles.
            seen = "usage-limit" if is_usage_limit(kind, prompt) else prompt
            stable_prompt = stable_prompt + 1 if seen == last_prompt else 1
            last_prompt = seen
            if stable_prompt < a.stable:
                settling = True
                state, detail, prompt, kind = "running", "processing (prompt settling)", None, None
        else:
            stable_prompt = 0
            last_prompt = None
        if self_opened_gate.attended(self_opened_gate.load(state_dir, a.session), session=a.session, kind=seen_kind,
                                     now=time.time()):
            settling = True  # a menu Sutando opened and is reading: no question to anybody
            state, detail, prompt, kind = "running", "reading a menu it opened", None, None
        if login_settling:
            settling = True
            state, detail, prompt, kind = "running", "processing (sign-in check settling)", None, None
        if state != "blocked-known":
            answered_prompt = None
        # A session-account screen after a switch this skill made is answered here, before any card.
        account_acted, account_memo, account_card = account_dialog_step(
            account_memo, workspace, a.quota_card_script, a.socket, a.session, a.seat, runtime, state, kind,
            prompt, a.auto_answer, readable=bool(pane and pane.strip()))
        if account_acted:
            last_answered = {"kind": kind, "key": "continue-account", "at": time.time()}
        just_started = cut_short_step(just_started, workspace, a.session, a.seat or None, state, kind, prompt, pane,
                                      time.time(), a.auto_answer)
        # The owner's automatic switch on a usage limit, before any card or hold for it.
        auto_did, auto_memo = auto_switch_step(auto_memo, workspace, a.socket, a.session, runtime, a.seat or None,
                                               state, kind, prompt, time.time(), a.auto_answer, pane=pane, own=own,
                                               moving=auto_account is not None and auto_account.held())
        auto_follow, auto_acted = auto_switch_outcome(auto_did, time.time())
        follow_up = auto_follow or follow_up
        # A passive monitor acts on nothing; a worker seat acts only with its pool's restart.
        # In the moment after an account change a seat is still looked after there: that is what sends its continue.
        if a.auto_answer and (not auto_acted or (a.seat and auto_did == "waits")):
            limit_reply_step(workspace, (state, kind, prompt), (seen_state, seen_kind, seen_prompt),
                             pane, runtime, styled=styled_pane, seat=a.session if a.seat else None, label=a.seat or None,
                             retry_cmd=shlex.split(a.retry_cmd) if a.retry_cmd else None,
                             card_surface=a.chat_escalation, quota=quota,
                             account_cmd=shlex.split(a.account_change_cmd) if a.account_change_cmd else None,
                             auto=auto_account, hitl=hitl, note=auto_memo.get("note", ""))
            if not a.seat:
                signed_out_step(quota, state, kind, runtime)

        # The actor: only a settled, allowlisted gate is typed at, once per instance.
        key = answer_step(state, kind, prompt, answered_prompt, a.auto_answer)
        if isinstance(key, tuple) and time.time() - typed_at.get(kind, 0.0) < TYPED_ANSWER_COOLDOWN_S:
            key = None
        attempted = bool(key)
        sent = False
        if key and send_keys(a.socket, a.session, key):
            sent = True
            answered_prompt = prompt
            last_answered = {"kind": kind, "key": key, "at": time.time()}
            if isinstance(key, tuple):
                typed_episodes[kind] = typed_episode(typed_at.get(kind), typed_episodes.get(kind),
                                                     last_answered["at"])
                typed_at[kind] = last_answered["at"]
                last_answered["episode"] = typed_episodes[kind]
            if kind in _FOLLOW_UP:
                follow_up = {"key": _FOLLOW_UP[kind], "at": last_answered["at"]}
        elif follow_up:
            owed = follow_up
            then, follow_up = follow_up_step(owed, state, time.time(), pane or "")
            if then:
                attempted = True
                sent = send_keys(a.socket, a.session, then)
                if sent is None:
                    follow_up = owed    # nothing went: it is still owed for the rest of its time
        if a.auto_answer and runtime in (None, "claude"):
            core_limit_hold.observe_session_switch(workspace, a.session if a.seat else None)  # every switch counts
        # Any typed input, even a send that failed part-way, makes this capture stale.
        rkey = None if attempted else resume_step(state, pane or "", runtime, a.seat, resumed_at, time.time(), a.auto_answer)
        if rkey and send_keys(a.socket, a.session, rkey):
            resumed_at = time.time()
            last_answered = {"kind": "signed-in", "key": rkey, "at": resumed_at}
        ckey, cto = (None, None) if attempted or rkey else account_continue_step(
            workspace, styled_pane, runtime, a.seat, a.auto_answer)
        if ckey:
            verdict = send_account_continue(a.socket, a.session)
            core_limit_hold.settle_account_continue(workspace, cto, verdict)
            if verdict == "sent":
                last_answered = {"kind": "account-continue", "key": ckey, "at": time.time()}
        if a.auto_answer and not a.seat and runtime in (None, "claude") and styled_pane:
            core_limit_hold.confirm_account_continue(workspace, turn_running(styled_pane, CLAUDE)
                                                     and _box_row(pane)[2] != CONTINUE_AFTER_ACCOUNT_CHANGE[0])
        dkey = dismiss_step(state_dir, a.session, state, kind, prompt, clock, time.time(), a.auto_answer)
        if dkey and send_keys(a.socket, a.session, dkey):
            self_opened_gate.clear(state_dir, a.session)
            last_answered = {"kind": kind, "key": dkey, "at": time.time(), "self_opened": True}
        if last_answered and time.time() - last_answered["at"] > AUTO_ANSWER_CARRY_S:
            last_answered = None

        sig = (state, prompt, last_answered and last_answered["at"])
        if sig != last_sig:
            payload = {"state": state, "detail": detail,
                       "prompt": prompt, "kind": kind, "session": a.session}
            if a.seat:
                payload["seat"] = a.seat
            if tick is not None:
                payload["tick_lock"] = tick.reading()
            if last_answered:
                payload["auto_answered"] = last_answered
            _atomic_write(a.out, payload)
            last_sig = sig
        # The core's own recovery record; a worker seat's state is the pool's to report.
        if not a.seat:
            core_recovery_state.update(workspace, {"state": state, "kind": kind, "prompt": prompt},
                                       runtime=runtime, pane=pane)

        # The Manager owns per-episode dedup; leaving the blocked set resolves
        # the card, so the owner sees it close without clicking anything.
        if a.chat_escalation:
            # A blank capture is no evidence either: "" is what a capture of an
            # emptied pane returns, and it must not resolve a card nobody answered.
            if pane and pane.strip():
                settle_driven(hitl, a.session, seen_prompt, seen_state)
                verify_step(hitl, workspace, a.session, seen_state in _BLOCKED_STATES, seen_state,
                            socket=a.socket, seat=a.seat or None,
                            retry_cmd=shlex.split(a.retry_cmd) if a.retry_cmd else None)
            verdict, idle_ticks = card_step(bool(pane and pane.strip()), state, idle_ticks, a.stable, settling)
            if verdict == "escalate" and auto_account is not None and auto_account.held() \
                    and is_usage_limit(kind, prompt):
                pass  # the account was switched for this limit: no card while the session moves
            elif verdict == "escalate" and not a.seat and (
                    card_replaces_notice(quota, kind, prompt)
                    or (is_signed_out(state, kind) and quota is not None
                        and quota.carded(core_quota_notice.SIGNED_OUT))):
                pass  # the account card is this limit's (or sign-out's) one message
            elif verdict == "escalate" and not _pressed(hitl, a.session) and idle_seat_guess(
                    a.seat and owes_cmd, state, kind, prompt, lambda: owes_work(a.seat, workspace, owes_cmd, owes_memo)):
                pass  # an idle worker with a screen that only might ask something
            elif verdict == "escalate" and account_card and account_card.get("retrying"):
                pass  # still being answered: its one card follows if it is not answered within the minute
            elif verdict == "escalate" and (account_acted or (account_card and sag.carded(
                    workspace, account_card["ref"], a.seat or sag.CORE) and not _card_open(hitl, a.session))):
                pass  # answered, or this seat's one card for this switch has been and gone
            elif verdict == "escalate" and not auto_acted:  # a switch on the owner's setting raises no card
                drive_escalations(hitl, a.session, prompt, state,
                                  lambda k: send_keys(a.socket, a.session, k))
                # Only the core's own seat owns tasks/; a worker's queue lives elsewhere.
                queued = 0 if a.seat else (core_gate_notice.queued_count(workspace) or 0)
                req = None if host_reports(state, kind, a.no_card_state, a.no_card_kind) else escalate(
                    hitl, state, detail, kind, prompt, a.session, seat=a.seat or None,
                    queued=queued, runtime=runtime, workspace=workspace, account=account_card,
                    history=lambda: capture_history(a.socket, a.session),
                    command=lambda: hook_commands(a.socket, a.session, state_dir), note=auto_memo.get("note", ""), pane=pane)
                if not a.seat:
                    notice_queued(hitl, req, workspace, state, kind)
            elif verdict == "resolve":
                # A banner judged outrun is not standing evidence, for the card as for the state.
                resolve_escalations(hitl, a.session,
                                    strip_limit_banners(pane) if limit_stale and pane else pane, runtime,
                                    workspace=workspace)
                if not a.seat:
                    core_gate_notice.end_outage(workspace)
            # A question that is being answered right now is neither: only one that stays goes to the agents room.
            stands = verdict == "escalate" and kind == sag.KIND
            agents_room_notice.account_question(workspace, a.seat, asked=(
                (True if account_card and not account_acted and not account_card.get("retrying") else None) if stands
                else False if verdict == "resolve" and state in ("running", "idle-ready") else None),
                serving=gateway_alive(a.app_data, state_dir) is not False)
        if a.once:
            return
        _rest(a.interval, tick)  # pragma: no cover - daemon heartbeat (tests use --once)


if __name__ == "__main__":
    main()
