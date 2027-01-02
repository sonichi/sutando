#!/usr/bin/env python3
"""Pane idle-gate and line delivery for a core CLI pane — the consumer-side policy every external task-notifier shares.

A notifier answers two questions before it types into the core's tmux pane: is
the pane ready to receive a line, and how does the line get in. This module owns
both answers for every runtime; a notifier keeps only its own I/O (which pane it
captures, how often it polls, what it logs).

    classify_pane(text, ADAPTERS["codex"])   -> Verdict(state, reason, pending)
        state: idle-ready | busy | pending | abnormal | unknown   (unknown is never idle)
    deliver(line, session, "codex", ...)     -> Outcome mapped from tmux-send-line.sh's exit code

Runtime specifics are DATA on a RuntimeAdapter — prompt glyph, idle footer, gate
signatures, input-affordance hint, placeholder — never branches in the
policy. A gate signature counts only while a current input affordance is on screen
and no empty composer sits under it: a finished turn's prose may say "Select" or
"Press Enter to continue", and above the runtime's own empty prompt it is history.
The Claude constants live here and core-input-watch.py aliases them; the
prompt-line and composer parse is src/pane_composer.py's, re-exported here, and
scripts/tmux-send-line.sh calls it through this file.

Boundary: cli_wedge.py stays advisory — it reports idle/moving x healthy/abnormal
and never decides "send". This gate decides, and only deliver() reaches the one
sender, scripts/tmux-send-line.sh. Nothing here calls send-keys.

CLI:
    python3 src/delivery/pane_gate.py classify --runtime codex [--json] < capture.txt
    python3 src/delivery/pane_gate.py pending  --runtime codex < capture.txt
    python3 src/delivery/pane_gate.py composer-text --runtime claude < capture.txt
    python3 src/delivery/pane_gate.py leftover --runtime codex < capture.txt   # exit 0 = clearable
    python3 src/delivery/pane_gate.py healthy --runtime claude < capture.txt   # exit 0 = accepts input
    python3 src/delivery/pane_gate.py deliver <session> <line> --runtime codex
        [--socket PATH] [--refuse-if-pending] [--skip-if-queued WORD] [--require-limit] [--dry-run]
    python3 src/delivery/pane_gate.py limit-holds --runtime claude < capture.txt   # exit 0 = limit alone
    (--or-sign-in-stop: or the CLI's stopped-continue line at an empty composer)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, List, Optional, Tuple

_SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SRC))
from host_bash import bash_exe  # noqa: E402
from cli_wedge import (PROVIDER_LIMIT_PATTERNS, FrameAbnormal, capture_pane,  # noqa: E402
                       core_target, frame_abnormal, frame_working, needs_login_line, normalize,
                       state_id)
from file_lock import locked_file  # noqa: E402  (cross-platform; never fcntl directly)
from quiet_args import QuietParser, unsaid  # noqa: E402
from limit_wording import HIT_LIMIT, LIMIT_NOUN as _LIMIT_NOUN  # noqa: E402
# The input-box parse is src/pane_composer.py's (bundled for claude-local); re-exported for importers.
import pane_composer  # noqa: E402
from pane_composer import (BORDER_LINE, CLAUDE_COMPOSER, CLAUDE_IDLE, CODEX_IDLE, COMPOSER_PLACEHOLDER,  # noqa: E402,F401
                           SGR_STRIP, TIP_ROW, PromptLine, _SGR, _prompt_glyph, after_prompt,
                           composer_boxed, composer_frame_visible, composer_text, frame_plain, without_spent_resets,
                           pending_text, prompt_line, self_contained)
from quota_availability import provider_allows_now  # noqa: E402
from delivery.session_account_gate import KIND as SESSION_ACCOUNT, SIGNATURE as SESSION_ACCOUNT_TITLE  # noqa: E402
from workspace_default import resolve_workspace  # noqa: E402
# The completed-turn grammar (TURN_DONE) is the sign-in reading's: one copy for both.
from worker_auth_state import (TURN_DONE, VERB_MARKS, VERB_START, TurnPattern,  # noqa: E402,F401
                               login_result_in, signed_in_since)

REPO = _SRC.parent
SEND_LINE = REPO / "scripts" / "tmux-send-line.sh"

#: Non-blank lines a verdict reads — the same window core-input-watch.py reads.
TAIL_LINES = 14

STATES = ("idle-ready", "busy", "pending", "abnormal", "unknown")

# The one owner of "may something type into this pane"; callers ask, never restate.
# `unknown` refuses: a pane that could not be parsed may hold an unsent draft.
UNSAFE_STATES = ("pending", "busy", "abnormal", "unknown")

EXIT_UNSAFE = 3  # `safe` said no, or `pending` found no prompt at all


def state_is_unsafe(state: str) -> bool:
    """True when `state` must not be typed into. Unrecognised states refuse too."""
    return state in UNSAFE_STATES or state not in STATES

# ---- Claude Code pane text. core-input-watch.py imports these (CLAUDE_IDLE is pane_composer's).
FABLE_TEXT = re.compile(r"reached your Fable limit|included Fable usage for this week", re.I)
# The CLI's wait-for-the-reset banner ("Usage limit reached · …", "Continuing automatically at …"); near
# the reset its second row reads "Continuing shortly · Esc to cancel", often captured without the first.
LIMIT_WAIT = re.compile(r"Continuing automatically (?:at\b|shortly\b)|Continuing shortly\s*·\s*Esc to cancel"
                        rf"|\b{_LIMIT_NOUN} reached\b"
                        # The limit's own title row, "Weekly limit · resets Nov 28 at 1pm": at the row's start,
                        # so a sentence that names a limit and a reset elsewhere is not one.
                        rf"|^[ \t⎿⚠]*{_LIMIT_NOUN}\s*·\s*resets?\b", re.I | re.M)
_LIMIT_TITLE = re.compile(
    rf"^[ \t⎿⚠]*(?:You(?:'ve| have) (?:hit|reached|used|exceeded) (?:all of )?your {_LIMIT_NOUN}"
    rf"|{_LIMIT_NOUN} reached)[ \t]*(?:[.!]?[ \t]*$|·[ \t]*(?:limit )?resets?\b)"
    rf"|^[ \t⎿⚠]*{_LIMIT_NOUN}[ \t]*·[ \t]*resets?\b"
    r"|^[ \t⎿⚠]*Continuing (?:automatically at\b|shortly[ \t]*·[ \t]*Esc to cancel[ \t]*$)",
    re.I | re.M)
#: A turn this short (or with no duration) may be the CLI refusing it, not running it.
TURN_SHORT = re.compile(r"[01]s")
# A turn the CLI refuses outright is a FINISHED turn: the reason is its `⎿` result and the
# pane returns to the idle footer, so no gate is on screen. Explicit list, extended by hand.
LIMIT_REFUSAL = re.compile(
    rf"out of usage credits|/usage-credits|{HIT_LIMIT}|hit your monthly spend limit"
    # The CLI's own line: "You've used your weekly limit · resets …" opening its row and ending its clause.
    r"|(?:\A|(?<=\n)|(?<=⎿))[ \t⎿⚠]*You(?:'ve| have) (?:reached|used|exceeded) (?:all of )?your"
    rf" {_LIMIT_NOUN}(?=[ \t]*(?:[·.!\n]|\Z))", re.I)
REFUSAL = re.compile(
    LIMIT_REFUSAL.pattern
    # A bare "not logged in" is a refusal only as the CLI's own line-start `⎿` row.
    + r"|^⎿?\s*(?:you(?:'re| are) )?not logged in\b", re.I)


def refusal_line(line: str) -> bool:
    """A limit refusal, or the CLI's needs-login line (cli_wedge's one grammar)."""
    return bool(REFUSAL.search(line)) or needs_login_line(line)
# First match classifies; the idle "❯ " prompt matches none of them.
CLAUDE_GATE_SIGNATURES: List[Tuple[str, "re.Pattern[str]"]] = [
    ("fable-limit", re.compile(r"❯\s*Switch to .{1,80}? and continue", re.I)),
    ("fable-limit-unfocused", FABLE_TEXT),
    ("session-limit", re.compile(HIT_LIMIT, re.I)),
    ("usage-limit", LIMIT_WAIT),
    # Codex 0.160 asks "Trust this folder?"; Claude Code, "Do you trust the files in this folder?".
    ("folder-trust", re.compile(r"trust the files in this folder|Do you trust|Trust this folder\?", re.I)),
    ("bypass-permissions", re.compile(r"Bypass Permissions mode|Yes, I accept", re.I)),
    ("login", re.compile(r"Select login method|Paste code here|Browser didn'?t open", re.I)),
    (SESSION_ACCOUNT, SESSION_ACCOUNT_TITLE),
    ("press-enter", re.compile(r"Press Enter to continue", re.I)),
    ("selection", re.compile(r"(❯\s*\d+\.|\bSelect\b).*", re.S)),
    ("permission", re.compile(r"Do you want to (proceed|allow)|Allow this action|permission to", re.I)),
]
# The gate kinds above that are a usage limit (the wait banner, the limit menu).
LIMIT_GATES = frozenset({"session-limit", "usage-limit"})


def limit_line(line: str) -> bool:
    """One line of the limit's own words: the wait banner, the menu title or a refusal."""
    return bool(LIMIT_WAIT.search(line) or LIMIT_REFUSAL.search(line))


def limit_standing(pane: Optional[str], runtime: Optional[str] = None, outrun: bool = False) -> bool:
    """A limit line is on the pane and no turn did work after it. A delivery the limit
    refuses repaints the pane without ending the episode; only work or no limit text does.
    `outrun`: the caller judged the banner under the composer stale, so it is not evidence."""
    if not (pane and pane.strip()):
        return True  # no evidence either way: the episode stands
    lines = (strip_limit_banners(pane) if outrun else pane).splitlines()
    last = max((i for i, ln in enumerate(lines) if limit_line(ln)), default=None)
    return last is not None and not signed_in_since("\n".join(lines[last + 1:]), runtime)


_NUMBERED_ROW = re.compile(r"^\s*(?:❯\s*)?\d+\.\s")
_CARET_ROW = re.compile(r"^\s*❯\s*\d+\.\s")
# The CLI limit menu's own rows have one source, shared with claude-local (src/pane_composer.py).
_LIMIT_MENU_STOP, _LIMIT_MENU_MORE = pane_composer.LIMIT_MENU_STOP, pane_composer.LIMIT_MENU_MORE


def _dialog_names_limit(text: str) -> bool:
    """The live numbered dialog's own text, back to the turn above it, names a limit."""
    lines = (text or "").splitlines()
    rows = [i for i, ln in enumerate(lines) if _CARET_ROW.match(ln)] or \
        [i for i, ln in enumerate(lines) if _NUMBERED_ROW.match(ln)]
    if not rows:
        return False
    start = rows[-1]
    while start > 0 and _NUMBERED_ROW.match(lines[start - 1]):
        start -= 1
    end = rows[-1]
    while end + 1 < len(lines) and _NUMBERED_ROW.match(lines[end + 1]):
        end += 1
    # Only a live dialog's rows (a caret on one): a numbered list in a reply is not a menu.
    live = any(_CARET_ROW.match(ln) for ln in lines[start:end + 1])
    menu = lines[start:end + 1]
    if live and any(_LIMIT_MENU_STOP.match(ln) for ln in menu) and any(_LIMIT_MENU_MORE.match(ln) for ln in menu):
        return True
    for line in reversed(lines[:start]):
        core = line.strip()
        if not core:
            continue
        if core[0] in "✻⎿●⏺" or (core.startswith("❯") and core.lstrip("❯").strip()):
            return False  # the turn above the dialog: its words are not the dialog's
        if _LIMIT_TITLE.search(core):
            return True
    return False


def is_usage_limit(kind: Optional[str], text: Optional[str]) -> bool:
    """`kind` (a gate signature, or turn-rejected) on `text` waits on a usage limit: the
    wait banner, the limit menu (classified `selection`, its caret row being lowest) or a
    turn refused for a limit."""
    if kind in LIMIT_GATES:
        return True
    if kind == "turn-rejected":
        return bool(LIMIT_REFUSAL.search(text or ""))
    return kind in ("selection", "unknown") and _dialog_names_limit(text or "")


# A dialog that holds the input shows how to answer it: a caret on a numbered row or a key hint.
AWAIT_HINT = re.compile(
    r"Esc to cancel|Enter to confirm|Enter to select|to navigate|Press Enter|Paste code"
    r"|\b(?:tab|enter|space)\s+to\s+accept"
    r"|Continuing automatically|❯\s*\d+\.", re.I)
# A turn's spinner ("✳ Moonwalking… (15s · …)") or completion line: transcript above, live dialog
# below. Not "esc to interrupt": the busy footer carries it, under any live dialog.
_SPINNER_ROW = TurnPattern(rf"^\s*[·✢✳✶✻✽*]\s+{VERB_START}(?:[\w-]|[{VERB_MARKS}])*(?:…|\.\.\.)\s*\(")
_TURN_ROW = TurnPattern(rf"{_SPINNER_ROW.pattern}|{TURN_DONE.pattern}")


def turn_status(lines: List[str]) -> Optional[List[str]]:
    """The last turn row and the lines below it (its status line and footer) while that row is a
    live spinner; None when the last turn row is a completion line or there is none."""
    for i in range(len(lines) - 1, -1, -1):
        row = _SGR.sub("", lines[i])
        if _TURN_ROW.search(row):
            return lines[i:] if _SPINNER_ROW.search(row) else None
    return None


def live_tail(lines: List[str]) -> List[str]:
    """`lines` below the last turn spinner / completion row, else all of them. Tool output
    above that row may quote a dialog's caret or key hints; only a dialog below it is live."""
    for i in range(len(lines) - 1, -1, -1):
        if _TURN_ROW.search(_SGR.sub("", lines[i])):
            return lines[i + 1:]
    return lines


@dataclass(frozen=True)
class RuntimeAdapter:
    name: str
    glyph: str
    idle_ready: "re.Pattern[str]"
    gate_signatures: Tuple[Tuple[str, "re.Pattern[str]"], ...]
    await_hint: "re.Pattern[str]" = AWAIT_HINT
    alternate_glyphs: Tuple[str, ...] = ()
    idle_requires_prompt: bool = False
    # Composer text only automation ever types: a dispatcher may clear exactly these.
    automation_leftovers: Tuple[str, ...] = ()
    # The runtime's dispatcher waits for idle-ready, so a draft holds every queued task.
    pending_blocks_dispatch: bool = False
    composer_requires_single_line: bool = False
    # The CLI draws a running turn as a spinner row above the composer (turn_running reads it).
    spinner_turns: bool = False


CLAUDE = RuntimeAdapter(
    name="claude", glyph=CLAUDE_COMPOSER.glyph, idle_ready=CLAUDE_IDLE,
    gate_signatures=tuple(CLAUDE_GATE_SIGNATURES), spinner_turns=True,
)
CODEX_PICKER_ROW = re.compile(r"[›»]\s*\d+\.")
# The key hints Codex draws below its box come and go with the first letter typed (0.167, 0.179), whatever keys they
# name and wherever they stand in their row: they say nothing about a change there.
_CODEX_HINT = re.compile(r"(?:^| · | {2,})[^\s·+]+(?: ?\+ ?[^\s·+]+)* (?:for agents|for shortcuts|to queue(?: message)?)(?= · | {2,}|$)", re.M)
CODEX = RuntimeAdapter(
    name="codex", glyph="›", idle_ready=CODEX_IDLE,
    gate_signatures=(("session-limit", _LIMIT_TITLE),) + tuple(
        (kind, pattern) for kind, pattern in CLAUDE_GATE_SIGNATURES if kind not in LIMIT_GATES
    ) + (("selection", CODEX_PICKER_ROW),),
    await_hint=re.compile(f"{AWAIT_HINT.pattern}|{CODEX_PICKER_ROW.pattern}", re.I),
    alternate_glyphs=("»",),
    idle_requires_prompt=True,
    # Codex rejects Claude's /startup and leaves it in the composer.
    automation_leftovers=("/startup",),
    pending_blocks_dispatch=True,
    composer_requires_single_line=True,
)
ADAPTERS = {CLAUDE.name: CLAUDE, CODEX.name: CODEX}


@dataclass(frozen=True)
class Verdict:
    state: str
    reason: str
    pending: Optional[str] = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Outcome:
    status: str
    code: int
    message: str


def _tail_lines(capture: str) -> List[str]:
    """The last TAIL_LINES non-blank lines, attributes kept (the composer parse needs them)."""
    return [ln for ln in self_contained(capture).splitlines() if _SGR.sub("", ln).strip()][-TAIL_LINES:]


_SLASH_MENU_ROW = pane_composer.COMMAND_ROW     # one row of the composer's slash-command completion list


def _slash_menu_rows(rows: List[str]) -> set:
    """Indexes of slash-command completion rows and their wrapped description lines: command
    descriptions, never a dialog's words, though they may quote one ("…to accept it")."""
    out, col = set(), None
    for i, row in enumerate(rows):
        plain = _SGR.sub("", row)
        m = _SLASH_MENU_ROW.match(plain)
        if m:
            out.add(i)
            col = m.end()
        elif col is not None and plain.strip() and len(plain) - len(plain.lstrip(" ")) >= col:
            out.add(i)
        else:
            col = None
    return out


def _slash_menu(tail: str, styled_tail: Optional[str], adapter: RuntimeAdapter):
    """(rows, prompt line, composer index, completion-list row indexes) of `tail`."""
    rows = tail.splitlines()
    line = prompt_line(styled_tail if styled_tail is not None else tail, adapter)
    composer_i = pane_composer.prompt_index(rows, adapter)
    menu = set()
    if composer_i is not None and line is not None and line.text.lstrip().startswith("/"):
        below = composer_i + 1      # the list stands above the box in the full-screen mode, below it in the other
        menu = _slash_menu_rows(rows[:composer_i]) | {below + i for i in _slash_menu_rows(rows[below:])}
    return rows, line, composer_i, menu


def slash_menu_gate_rows(tail: str, styled_tail: Optional[str] = None,
                         adapter: RuntimeAdapter = CLAUDE) -> List[str]:
    """Wrapped description lines of a completion list, per contiguous run, whose run holds a
    gate signature and an await hint (on one line or split). Indentation cannot tell such a
    run from a dialog's, so it is never an answerable gate: callers surface it to a human,
    and never send a key for it."""
    rows, _, _, menu = _slash_menu(tail, styled_tail, adapter)
    runs: List[List[int]] = []
    for i in sorted(menu):
        if _SLASH_MENU_ROW.match(_SGR.sub("", rows[i])):
            continue
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    out: List[str] = []
    for run in runs:
        text = "\n".join(rows[i] for i in run)
        if adapter.await_hint.search(text) and any(rx.search(text) for _, rx in adapter.gate_signatures):
            out.extend(rows[i] for i in run)
    return out


def gate_evidence(tail: str, styled_tail: Optional[str] = None,
                  adapter: RuntimeAdapter = CLAUDE) -> str:
    """Exclude idle chrome, verified ghost suggestions, completed conditional recaps and the
    completion list a slash command in the composer opens."""
    rows, line, composer_i, menu = _slash_menu(tail, styled_tail, adapter)
    completed = (composer_i is not None and line is not None and not line.text.strip()
                 and any(row.strip() == "Nothing needs you this round."
                         for row in rows[:composer_i]))
    kept = []
    for i, row in enumerate(rows):
        if i in menu:
            continue
        signatures = any(rx.search(row) for _, rx in adapter.gate_signatures)
        if adapter.idle_ready.search(row) and not signatures:
            continue
        # A dialog's caret row styles its option number grey, which reads as a ghost composer.
        if i == composer_i and line and line.placeholder and not line.text.strip() and not signatures:
            continue
        # A marker alone cannot distinguish a live instruction from completed output.
        if (completed and i < composer_i and not signatures
                and re.fullmatch(r"\s*※ recap: if .+, press Enter there to send it\.\s*", row)
                and len(list(adapter.await_hint.finditer(row))) == 1):
            continue
        kept.append(row)
    return "\n".join(kept)


def _newer_gate(newer: str, adapter: RuntimeAdapter) -> Optional[str]:
    """The dialog or picker drawn in `newer`, the rows below a composer line; None when they hold none."""
    menu_gates = slash_menu_gate_rows(newer, adapter=adapter)
    newer = gate_evidence(newer, adapter=adapter)
    if not newer or not adapter.await_hint.search(newer):
        return "unlisted" if menu_gates else None
    for kind, rx in adapter.gate_signatures:
        if rx.search(newer):
            return kind
    # An await hint we cannot name is an UNRECOGNISED dialog, not the absence of one.
    # Falling through to "no gate" let a stale empty composer vouch for a live dialog.
    return "unlisted"


# What a dialog or picker looks like even without a key hint: a numbered choice, a drawn box, a yes/no question.
_DIALOG_SHAPE = re.compile(r"^\s*(?:[❯›»>]\s*)?\d{1,2}[.)]\s+\S|^\s*[╭╰┌└│┃]|[(\[]y/n[)\]]", re.I | re.M)


def _without_command_list(capture: str, adapter: RuntimeAdapter) -> str:
    """`capture` with the command list below its input box left blank, when a command is typed there: the list is that
    line's own. A description that reads like a dialog stays (slash_menu_gate_rows)."""
    rows = capture.split("\n")
    at, line = pane_composer.prompt_index(rows, adapter), prompt_line(capture, adapter)
    if at is None or line is None or not line.text.startswith("/"):
        return capture
    below = rows[at + 1:]
    end = next((i for i, raw in enumerate(below) if BORDER_LINE.match(_SGR.sub("", raw))), None)
    if end is None:
        return capture
    shown = below[end + 1:]
    asks = slash_menu_gate_rows("\n".join([rows[at], below[end], *shown]), adapter=adapter)
    listed = _slash_menu_rows(shown)
    kept = [raw if raw in asks or i not in listed and not pane_composer.NO_COMMAND.match(_SGR.sub("", raw)) else "" for i, raw in enumerate(shown)]
    return "\n".join([*rows[:at + 1], *below[:end + 1], *kept])


def dialog_below(capture: str, adapter: RuntimeAdapter, width: int = 0, frame: bool = True) -> Optional[str]:
    """Why keys may not go to the composer although it is the last prompt line: the dialog or picker drawn
    below it, or that its frame is not on screen. None when only the runtime's own chrome stands there,
    whose clocks, counters and list of helpers change all the time and say nothing."""
    capture = _without_command_list(capture, adapter)
    if frame and not composer_frame_visible(frame_plain(capture, adapter), adapter):       # a coloured rule is read as one too
        return "its frame is not on the screen"
    # The banner of a limit it waits out by itself carries a key hint of its own, and is no dialog.
    below = "\n".join(ln for ln in after_prompt(capture, adapter, width).splitlines() if not LIMIT_WAIT.search(ln))
    kind = _newer_gate(below, adapter) or ("unlisted" if _DIALOG_SHAPE.search(below) else None)
    return f"a dialog stands below it ({kind})" if kind else None


# What Claude Code draws below its input box while nothing there takes keys, as real screens showed it. The mode row is
# known by its start: its hints change with every version and moment, and a narrow window cuts it anywhere.
_MODE_ROW = re.compile(r"(?:⏵⏵|⏸) (?:(?:bypass permissions|accept edits|auto mode|plan mode) on\b.*|(?P<cut>[a-z ]*)…)|\? for shortcuts\b.*")
_MODES = ("bypass permissions on", "accept edits on", "auto mode on", "plan mode on")
# Only right below the box: the status line Sutando sets, the model first, else a share of a limit or the account.
_STATUS_ROW = re.compile(r"(?:Opus|Sonnet|Haiku|Fable) ?(?:\d.*|…)|claude-[a-z]+-\d.*|(?:[^·?:]{2,40} · )?(?:5h|7d) [\d.]+%.*"
                         r"|previous account\b.*|[^\s@]+@[^\s@]+(?: · .*)?")
_LIMIT_ROW = re.compile(rf"⚠ [^?]*?(?:{LIMIT_WAIT.pattern})[^?]*|⚠ /usage-credits to continue now", re.I)
# The end of that row where the window is too narrow for it: known only right under it.
_LIMIT_ROW_END = re.compile(r"(?:/ )?/usage-credits to keep using Claude Code")
_BELOW_ROWS = (
    re.compile(r"─+"),
    _LIMIT_ROW,
    re.compile(r"(?:⎿\s+)?Automatic continue stopped · your login changed or ended · send a prompt to continue"),
    re.compile(r"⧉\s+\S.*"),
    re.compile(r"(?:[✔✗✘⚠] ?)?(?:Update (?:installed|available)|Auto-update failed|Checking for updates|Updating"
               r"|\d+ MCP servers? \w+|\d+% until auto-compact|Context left until auto-compact)\b.*"),
    re.compile(r"⚠ task-watch: \d+ (?:tasks? )?waiting — type (?:anything|once more) to resume"),  # the task-watch Mod's own row
    re.compile(r"tmux focus-events off · add 'set -g focus-events on' to ~/\.tmux\.conf and reattach for focus tracking"),
)
# What a known row may not carry, to its right either: a choice or a question. One hint of its own ends in a question mark.
_ASKS = re.compile(r"[(\[] ?y(?:es)? ?/ ?no? ?[)\]]|[❯›◉○☐☑▸]|\[[ xX]\]|(?:^|\s)\d[.):] |\bpress (?:any|enter|a key)\b|\bpassword\b|(?<!wrong model)\?\s*$", re.I)
_HELPER_HEAD, _HELPER_ROW = re.compile(r"⏺ ma(?:in|…).*|↑ \d+ more.*"), re.compile(r"⏺ main.*|◯ [\w:.-]+(?: {2,}\S.*| ?…)|[↑↓] \d+ more.*")


def unknown_below(capture: str, adapter: RuntimeAdapter = CLAUDE, width: int = 0, staged: str = "") -> Optional[str]:
    """Why no key may be typed into, or sent from, the composer: a dialog below it (dialog_below), or the first row there
    that is not one Claude Code draws with its composer in use. A picker nobody has seen yet is thus never answered.
    `staged`: the line a sender typed there, whose wrapped rows are its own."""
    capture = _without_command_list(capture, adapter)
    capture = (_unstaged(capture, adapter, staged, width) if staged else None) or capture
    why = dialog_below(capture, adapter, width)
    if why:
        return why
    helpers, first, over = False, True, ""
    for raw in after_prompt(capture, adapter, width).splitlines():
        above, row = over, _SGR.sub("", raw).strip()
        over = row
        if _LIMIT_ROW_END.fullmatch(row) and _LIMIT_ROW.fullmatch(above):
            continue
        asks = bool(_ASKS.search(row))
        if not row or not asks and any(rx.fullmatch(row) for rx in _BELOW_ROWS):
            continue
        status, first = first and not asks and _STATUS_ROW.fullmatch(row), False
        mode = None if asks else _MODE_ROW.fullmatch(row)
        if status or (mode and (mode["cut"] is None or any(m.startswith(mode["cut"].rstrip()) for m in _MODES))):
            continue
        helpers = helpers or bool(_HELPER_HEAD.fullmatch(row))
        if helpers and _HELPER_ROW.fullmatch(row) or _HELPER_HEAD.fullmatch(row):
            continue
        # Named for the owner's card, and logged: never an account or a usage figure off somebody's own status line.
        if re.search(r"@|\d\s*%", row):
            return "an unknown status line stands below its input box"
        return f"an unknown line stands below its input box: '{row.split(' · ')[0][:40]}'"
    return None


def _gate(capture: str, tail: str, line: Optional[PromptLine], adapter: RuntimeAdapter) -> Optional[str]:
    """The gate kind holding the pane, or None. An empty composer at the bottom means no
    dialog owns the input -- UNLESS a gate has appeared BELOW that composer line since it
    was drawn. A stale empty composer sitting above a freshly-printed gate is not proof the
    gate is gone (keweichen/round-4, 2026-09-17): a login/approval dialog can render under
    an already-idle footer within the same capture. Check after_prompt() for exactly that
    case -- everything below the current prompt line -- before trusting the composer."""
    if line is not None and not line.text:
        following = after_prompt(capture, adapter)
        # A live pane draws its footer last, so text after the LAST footer line is
        # newer than the footer: a dialog there is live even under a trailing glyph.
        footer_hits = list(adapter.idle_ready.finditer(tail))
        beyond_footer = tail[footer_hits[-1].end():] if footer_hits else ""
        newer = "\n".join(part for part in (following, beyond_footer) if part.strip())
        return _newer_gate(newer, adapter)
    styled = "\n".join(_tail_lines(capture))
    menu_gates = slash_menu_gate_rows(tail, styled, adapter)
    tail = gate_evidence(tail, styled, adapter)
    if not adapter.await_hint.search(tail):
        return "unlisted" if menu_gates else None
    for kind, rx in adapter.gate_signatures:
        if rx.search(tail):
            return kind
    return "unlisted" if menu_gates else None


# The model and its settings as the footer shows them before the folder. A setting not listed here only
# leaves the text in the box.
_FOOTER_MODEL = re.compile(
    r"\s*(?:gpt-|codex|o[1-9])[\w.-]*(?: (?:default|none|minimal|low|medium|high|xhigh|max|ultra))?(?: fast)?\s*", re.I)


def _is_wrapped_footer(rows: List[str], folder: Optional[str]) -> bool:
    """Whether `rows` (no colour), joined, are the model, "·" and `folder` (in full or under `~`), and
    nothing else. Blanks are left out: a wrap at one drops it."""
    if not folder or not os.path.isabs(folder):
        return False
    model, dot, _rest = rows[0].partition("·")
    if not dot or not _FOOTER_MODEL.fullmatch(model):
        return False
    folder, home = os.path.normpath(folder), os.path.normpath(os.path.expanduser("~"))
    inside = os.path.normcase(folder + os.sep).startswith(os.path.normcase(home + os.sep))
    names = [folder] + (["~" + folder[len(home):]] if inside else [])

    def bare(text: str) -> str:
        # Windows takes a path in any case and either slash; elsewhere normcase changes nothing.
        return os.path.normcase("".join(text.split()))
    return any(bare("".join(rows)) == bare(f"{model}·{name}") for name in names)


def automation_leftover(capture: Optional[str], adapter: RuntimeAdapter, workspace=None,
                        socket=None, session=None, verdict: Optional[Verdict] = None,
                        cwd: Optional[str] = None) -> Optional[str]:
    """The composer's text when it is EXACTLY one of the runtime's automation leftovers and
    nothing else, else None. Both parsers must agree: the prompt row alone misses a
    multi-line draft whose first row happens to read the same, and the composer's frame must
    be on screen so no row of it is hidden."""
    if not adapter.automation_leftovers or capture is None:
        return None
    v = verdict or classify_pane(capture, adapter, workspace, socket, session)
    if v.state != "pending" or v.pending not in adapter.automation_leftovers:
        return None
    capture = without_spent_resets(capture)     # the rest of the styling tells a draft from the frame
    if dialog_below(capture, adapter):
        return None
    if composer_boxed(capture, adapter):
        # A wrapped footer looks like any short question, unless the rows are wholly the model and the CLI's own folder.
        below = [row for row in after_prompt(capture, adapter).splitlines() if row and not BORDER_LINE.match(row)]
        if len(below) > 1 and not pane_composer.box_hint_row(below[1]) and not _is_wrapped_footer(below, cwd):
            return None
    else:
        rows = capture.split("\n")
        at = pane_composer.prompt_index(rows, adapter)
        if at and BORDER_LINE.match(_SGR.sub("", rows[at - 1])):
            return None  # a box whose lower rule is not on the screen
        if not composer_frame_visible(capture, adapter):
            return None  # the box runs off the screen bottom: more text may sit below
    return v.pending if composer_text(capture, adapter) == v.pending else None


# Dialogs only a person clears; a headless core shown one stays there, queued work or not.
# Approvals and pickers are absent: the core's own turn raises and answers those.
PERSON_ONLY_GATES = ("folder-trust", "bypass-permissions", "login")


def waits_for_a_person(verdict: Verdict) -> bool:
    """True when the pane is held by a dialog that no automation will answer."""
    return verdict.state == "busy" and verdict.reason in PERSON_ONLY_GATES


def blocks_dispatch(verdict: Verdict, adapter: RuntimeAdapter) -> bool:
    """True when this pane holds every queued task: an abnormal frame on any runtime, or a
    draft on a runtime whose dispatcher waits for idle-ready."""
    return verdict.state == "abnormal" or (verdict.state == "pending" and adapter.pending_blocks_dispatch)


# A working turn queues typed input (the Claude notifier delivers like the Monitor
# tool); a dialog, a parked banner or an unreadable pane does not.
def accepts_input(verdict: Verdict) -> bool:
    """True when a line typed now reaches the composer: idle, a draft, or a running turn."""
    if verdict.state in ("idle-ready", "pending"):
        return True
    return verdict.state == "busy" and verdict.reason == "working"


_TOOL_CALL = re.compile(r"^\s*[●⏺]\s*(?:[\w.:-]+(?: - [\w.:-]+)*(?: \(MCP\))?|[A-Z]\w*(?: [A-Z]\w*){1,3})\(")
_YOU = re.compile(r"^You(?:'ve| have|'re) (?=hit |out of )", re.I)
_SAID = re.compile(r"^\s*(?:[●⏺■]|⎿)[\s\xa0]*")


def _refusal_rows(rows: List[str]) -> List[bool]:
    """Which plain rows are the CLI refusing the turn. A row that quotes a refusal is none: one in a
    prompt, in the middle of a reply, or in a tool's output (the first `⎿` under its call, what follows, and
    any row further in: the CLI's own stand no deeper than that first one)."""
    out, call, edge = [], False, None
    for ln in rows:
        said = _SAID.match(ln)
        text = ln[said.end():] if said else ""
        result = bool(said) and "⎿" in said.group(0)
        at = len(ln) - len(ln.lstrip())
        inside = edge is not None and at > edge
        logged = (result and call) or inside
        refused = refusal_line(("⎿ " if result else "") + text) and not logged
        opens = bool(REFUSAL.match(_YOU.sub("", text)) or REFUSAL.match(text) or needs_login_line(text))
        out.append(refused and (result or opens))
        if inside or not ln.strip():
            continue
        if result:
            edge, call = (at if call else edge), False
        else:
            edge = None if said or ln.lstrip().startswith("❯") else edge
            call = bool(_TOOL_CALL.match(ln)) or (call and not said and not ln.lstrip().startswith("❯"))
    return out


def _turns(capture: str) -> List[Tuple[str, bool]]:
    """(key, ran) per completed turn on screen, oldest first. `ran`: longer than 1s and no
    refusal line in its output. Keyed by `✻ … done <time>` so a changing suffix is one turn."""
    turns, refused = [], False
    rows = [_SGR.sub("", ln) for ln in (capture or "").splitlines()]
    for plain, refusal in zip(rows, _refusal_rows(rows)):
        m = TURN_DONE.match(plain)
        if not m:
            # A prompt row starts the next turn; a refusal above it was the last one's.
            refused = (refused and not plain.lstrip().startswith("❯")) or refusal
            continue
        ran = bool(m.group("dur")) and not TURN_SHORT.fullmatch(m.group("dur")) and not refused
        turns.append((re.sub(r"(\bdone\s+\S+(?:\s*[AP]M)?).*", r"\1", m.group(0).strip()), ran))
        refused = False
    return turns


def finished_turns(capture: str) -> frozenset:
    """The completed turns on screen that ran (see `_turns`)."""
    return frozenset(key for key, ran in _turns(capture) if ran)


def _below_composer(capture: str) -> List[str]:
    """The rows under the last prompt row: where the CLI draws its status banners."""
    lines = (capture or "").splitlines()
    last = max((i for i, ln in enumerate(lines) if _SGR.sub("", ln).lstrip().startswith("❯")),
               default=len(lines) - 1)
    return lines[last + 1:]


# What still moves on a waiting pane's finished turns: a status glyph the CLI cycles and a
# bare count ("1 monitor still running"). cli_wedge keeps counts for its frozen-turn test.
_STATUS_GLYPH = re.compile(r"^(\s*)[✻✶✳✢✽✺✹✷✸✦✧∗]\s+", re.MULTILINE)
_COUNT = re.compile(r"\d+")


def progress_id(capture: str) -> str:
    """Identity of the work on screen: the rows above the composer, with clocks, durations,
    spinners, status glyphs and bare counts normalised away. Status rows under it (footer
    counters, a limit banner) are not work. Compared across ticks of a waiting pane, whose
    rows above the composer are finished turns: text that advances is progress, a counter
    that ticks is not."""
    lines = (capture or "").splitlines()
    above = normalize("\n".join(lines[:len(lines) - len(_below_composer(capture))]))
    return state_id(_COUNT.sub("#", _STATUS_GLYPH.sub(r"\1<glyph> ", above)))


def _limit_row(ln: str) -> bool:
    plain = _SGR.sub("", ln)
    abn = frame_abnormal(plain)
    return limit_line(plain) or (
        abn is not None and all(n in PROVIDER_LIMIT_PATTERNS for n in abn.names))


def limit_banner(capture: str) -> Optional[FrameAbnormal]:
    """The provider-limit verdict for the banner under the composer, else None. The CLI's
    "Usage limit reached" banner is not one of cli_wedge's whole-line banners, so its own
    signature vouches for the family here only; dispatch verdicts are unchanged."""
    below = "\n".join(_below_composer(capture))
    abn = frame_abnormal(below)
    if abn is not None:
        return abn if abn.kind == "provider-limit" else None
    return FrameAbnormal("provider-limit", ("quota-limit",), False) if LIMIT_WAIT.search(below) else None


@dataclass(frozen=True)
class LimitBaseline:
    banner: Tuple[str, ...]   # the banner rows, reset time included
    seen: frozenset           # every completed turn on screen when that banner was first seen
    outrun_at: Optional[float] = None  # when the screen last showed that the newest turn under it ran


def limit_baseline(capture: str) -> LimitBaseline:
    return LimitBaseline(tuple(_SGR.sub("", ln).strip() for ln in _below_composer(capture)
                               if _limit_row(ln)),
                         frozenset(key for key, _ in _turns(capture)))


# A spinner's clock: its first `·` field that is only a duration ("2m 37s"), never a
# suffix such as "thought for 4s".
_CLOCK = re.compile(r"\d+[hms](?:\s+\d+[hms])*")
_UNIT_S = {"h": 3600, "m": 60, "s": 1}


def spinner_elapsed(row: str) -> Optional[int]:
    """Seconds on a spinner row's own clock, else None."""
    inner = row.partition("(")[2].rpartition(")")[0]
    for field in inner.split("\u00b7"):
        if _CLOCK.fullmatch(field.strip()):
            return sum(int(t[:-1]) * _UNIT_S[t[-1]] for t in field.split())
    return None
#: A delivery the limit refuses ends within seconds; a turn running longer was served.
FLIGHT_MIN_S = 10
#: How long a banner stays outrun with no turn on screen to show it: past the start or end of a
#: turn, short of hiding a refusal that no poll saw.
OUTRUN_KEEP_S = 60.0
# A turn waiting rather than working: a limit, a retry or a cancellable wait on its rows.
_WAIT_TEXT = re.compile(r"\bretry(?:ing)?\b|\brate[ -]?limit|\boverloaded\b|\battempt \d+"
                        r"|esc to cancel|\b429\b", re.I)


def _waiting_row(plain: str) -> bool:
    return bool(limit_line(plain) or _WAIT_TEXT.search(plain) or frame_abnormal(plain))


def _live_spinner(capture: Optional[str]) -> Optional[List[str]]:
    """Plain rows from the newest turn row above the composer down, when that row is a spinner
    drawn at column 0, as the CLI draws its live one. Reply and tool text are indented."""
    lines = (capture or "").splitlines()
    rows = turn_status([_SGR.sub("", ln) for ln in lines[:len(lines) - len(_below_composer(capture))]])
    return rows if rows and not rows[0][:1].isspace() else None


def turn_running(capture: Optional[str], adapter: RuntimeAdapter = CLAUDE, waits: bool = True) -> bool:
    """A turn is running: the newest turn row above the composer is a spinner, drawn from the
    turn's first second (Claude Code 2.1.322 prints no "esc to interrupt" while a turn runs).
    `waits` False: a spinner that names a limit, a retry or a wait is waiting, not running."""
    rows = _live_spinner(capture) if adapter.spinner_turns else None
    return rows is not None and (waits or not any(_waiting_row(r) for r in rows))


def turn_in_flight(capture: Optional[str]) -> bool:
    """The newest turn row above the composer is a spinner that has run FLIGHT_MIN_S or more,
    and neither it nor a row under it names a limit, a retry or a wait: the seat is mid-turn,
    so a limit banner under the composer is from before it."""
    rows = _live_spinner(capture)
    if rows is None or any(_waiting_row(r) for r in rows):
        return False
    ran = spinner_elapsed(rows[0])
    return ran is not None and ran >= FLIGHT_MIN_S


def strip_limit_banners(capture: str) -> str:
    """`capture` without the limit banner under its composer, for a caller that has judged
    it stale. Rows inside turns (a refusal) are evidence and stay."""
    lines = capture.splitlines()
    first_below = len(lines) - len(_below_composer(capture))
    return "\n".join(ln for i, ln in enumerate(lines) if i < first_below or not _limit_row(ln))


def signed_in_after_limit(capture: Optional[str], runtime: Optional[str] = None) -> bool:
    """The CLI signed in again ("Login successful", or work it did) after the pane's last
    limit row: the limit belongs to the account /login replaced, not to the seat now."""
    lines = [_SGR.sub("", ln) for ln in (capture or "").splitlines()]
    last = max((i for i, ln in enumerate(lines) if _limit_row(ln)), default=None)
    return last is not None and signed_in_since("\n".join(lines[last + 1:]), runtime)


def limit_is_stale(abn, workspace, socket, session, probe=False, capture=None, baseline=None) -> bool:
    """A quota-only banner is a line from before the reset, scrollback, not a hold, when
    the seat shows it is not held: a turn is in flight above the composer, the CLI signed in
    again after the limit (signed_in_after_limit), the newest turn
    finished since `baseline` (limit_baseline of the first capture showing the banner) ran
    and no refusal stands below it that a sign-in has not answered,
    or a FRESH proxy record says accepted for a seat ROUTED through that proxy. A newest
    turn that was refused holds whatever the record says. Anything else keeps the hold --
    another abnormal family, no newer turn, an unrouted or unobserved seat, or a record
    absent, stale or rejected. A retry never reaches here: classify_pane returns on it
    before any gate."""
    if abn is None or abn.kind != "provider-limit":
        return False
    if any(n not in PROVIDER_LIMIT_PATTERNS for n in abn.names):
        return False
    if turn_in_flight(capture):
        return True
    if signed_in_after_limit(capture):
        return True
    if capture is not None and baseline is not None:
        new = [ran for key, ran in _turns(capture) if key not in baseline.seen]
        if new:
            return new[-1] and not _refusal_stands(capture)
    try:
        ws = workspace if workspace is not None else resolve_workspace()
        return provider_allows_now(ws, socket, session, probe=probe)
    except Exception:  # noqa: BLE001 -- an unreadable record is not permission
        return False


def _rows_below_refusal(capture: str) -> Optional[List[str]]:
    """The rows under a refusal below the last completed turn, None without one: the turn
    that hit it shows no finished row."""
    below = None
    rows = [_SGR.sub("", ln) for ln in capture.splitlines()[:-len(_below_composer(capture)) or None]]
    for plain, refusal in zip(rows, _refusal_rows(rows)):
        if TURN_DONE.match(plain):
            below = None
        elif refusal:
            below = []
        elif below is not None:
            below.append(plain)
    return below


def _refused_since_last_turn(capture: str) -> bool:
    return _rows_below_refusal(capture) is not None


def _refusal_stands(capture: str) -> bool:
    """Such a refusal, and no sign-in under it: a new login answers it."""
    below = _rows_below_refusal(capture)
    return below is not None and not login_result_in("\n".join(below))


def limit_step(pane, baseline, workspace=None, socket=None, session=None, owes_work=True, now=None):
    """(stale, baseline) for this poll's limit banner. The baseline is taken when a banner
    first shows, and again when its text changes; the newest turn since then decides, and
    is remembered for OUTRUN_KEEP_S once its row has scrolled away, or until a turn is refused.
    `now` is a monotonic time in seconds.
    A banner holds nothing on a seat that owes no work (`owes_work` False). An unknown
    queue (None) holds like an owed one: a count that could not be read is not zero.
    The seat monitor and the pool sweep both judge staleness here."""
    abn = limit_banner(pane or "")
    if abn is None:
        return False, None
    current = limit_baseline(pane)
    if baseline is None or baseline.banner != current.banner:
        baseline = current
    now = time.monotonic() if now is None else now
    new = [ran for key, ran in _turns(pane) if key not in baseline.seen]
    at = baseline.outrun_at
    if _refused_since_last_turn(pane) or (new and not new[-1]):
        at = None
    elif new or turn_in_flight(pane):
        at = now
    elif at is not None and now - at > OUTRUN_KEEP_S:
        at = None
    baseline = replace(baseline, outrun_at=at)
    if owes_work is False:
        return True, baseline
    only_limits = all(n in PROVIDER_LIMIT_PATTERNS for n in abn.names)
    return (at is not None and only_limits) or limit_is_stale(
        abn, workspace, socket, session, capture=pane, baseline=baseline), baseline


def classify_pane(capture: Optional[str], adapter: RuntimeAdapter, workspace=None,
                  socket=None, session=None, probe=False) -> Verdict:
    """One verdict for a captured pane. A failed or empty capture is UNKNOWN, never idle.
    `workspace` locates the proxy's quota record (None: the configured one); `socket`
    and `session` name the seat whose routing that record must vouch for."""
    if capture is None:
        return Verdict("unknown", "no capture")
    if not capture.strip():
        return Verdict("unknown", "empty pane")
    lines = _tail_lines(capture)
    tail = "\n".join(_SGR.sub("", ln) for ln in lines)
    # cli_wedge ranks abnormal text above motion. A retry keeps that rank against
    # a dialog too; a parked line may be the dialog's own text, so the gate reads first.
    abn = frame_abnormal(tail)
    if abn and abn.retrying:
        return Verdict("abnormal", ",".join(abn.names))
    # FULL capture, not the TAIL_LINES tail: a wrapped draft past that window
    # loses its own glyph line to truncation and the footer reads as empty.
    line = prompt_line(capture, adapter)
    # _gate's after_prompt() must see the same capture line was found in, or
    # it computes "below" from a view that never contained that line at all.
    gate = _gate(capture, "\n".join(_SGR.sub("", ln) for ln in live_tail(lines)), line, adapter)
    if gate in LIMIT_GATES and turn_in_flight(capture):
        return Verdict("busy", "working")
    if gate:
        return Verdict("busy", gate)
    if abn and not limit_is_stale(abn, workspace, socket, session, probe, capture=capture):
        return Verdict("abnormal", ",".join(abn.names))
    if frame_working(tail) or turn_running(capture, adapter):
        return Verdict("busy", "working")
    if line is not None and line.text:
        return Verdict("pending", "text at the prompt", line.text)
    if ((adapter.idle_ready.search(tail) and
         (not adapter.idle_requires_prompt or line is not None))
            or (line is not None and line.placeholder)):
        if line is not None and adapter.pending_blocks_dispatch and pane_composer.typed_below(capture, adapter):
            return Verdict("pending", "text below an empty row", "(below an empty row)")
        return Verdict("idle-ready", "idle footer or empty composer", "" if line else None)
    return Verdict("unknown", "no idle affordance")


def limit_holds(capture: Optional[str], adapter: RuntimeAdapter) -> bool:
    """The pane waits on a provider limit and nothing else: an empty composer, no turn
    running, no other dialog. The banner on screen is the evidence; no quota record is read."""
    if not capture or not capture.strip():
        return False
    lines = _tail_lines(capture)
    tail = "\n".join(_SGR.sub("", ln) for ln in lines)
    abn = frame_abnormal(tail)
    # Any age: a recovery line's own turn spins before any refusal returns.
    if (abn and abn.retrying) or frame_working(tail) or turn_running(capture, adapter, waits=False):
        return False
    line = prompt_line(capture, adapter)
    if line is None or line.text:
        return False
    gate = _gate(capture, "\n".join(_SGR.sub("", ln) for ln in live_tail(lines)), line, adapter)
    if gate:
        return gate in LIMIT_GATES
    return abn is not None and abn.kind == "provider-limit"


# Claude Code's line when a sign-in change cancels the automatic continue it set at a usage limit.
SIGN_IN_STOPPED = re.compile(r"Automatic continue stopped\s*·\s*your login changed or ended", re.I)


def stopped_by_sign_in(capture: Optional[str], adapter: RuntimeAdapter = CLAUDE) -> bool:
    """The CLI says a sign-in change stopped its automatic continue, below the last turn row, and
    the pane is at an empty composer with no turn running."""
    if not capture or not capture.strip():
        return False
    lines = _tail_lines(capture)
    tail = "\n".join(_SGR.sub("", ln) for ln in lines)
    if frame_working(tail) or turn_running(capture, adapter, waits=False):
        return False
    line = prompt_line(capture, adapter)
    if line is None or line.text:
        return False
    return bool(SIGN_IN_STOPPED.search("\n".join(_SGR.sub("", ln) for ln in live_tail(lines))))


def staged_stop_holds(capture: Optional[str], adapter: RuntimeAdapter, staged: str,
                      or_sign_in_stop: bool = True, width: int = 0) -> bool:
    """After a sender typed `staged`: the composer holds exactly that text, and with it taken out the
    pane still waits on the limit alone (or, with `or_sign_in_stop`, shows the stopped-continue line)."""
    blank = _unstaged(capture, adapter, staged, width)
    return blank is not None and (limit_holds(blank, adapter) or (or_sign_in_stop and stopped_by_sign_in(blank, adapter)))


def _unstaged(capture: Optional[str], adapter: RuntimeAdapter, staged: str, width: int = 0) -> Optional[str]:
    """`capture` with exactly `staged` taken out of its composer, None when that holds anything else."""
    line = prompt_line(capture, adapter, width) if capture else None
    if line is None or line.text != staged:
        return None
    rows = capture.splitlines()
    i = pane_composer.prompt_index(rows, adapter)
    glyph = _prompt_glyph(rows[i], adapter)
    rows[i] = rows[i][:rows[i].find(glyph) + len(glyph)] + " "
    # A line longer than the pane wraps onto rows of its own, which go with it.
    while width > 0 and i + 1 < len(rows) and staged and rows[i + 1].strip() and _SGR.sub("", rows[i + 1]).strip() in staged:
        del rows[i + 1]
    return "\n".join(rows)


# The last row of a Claude Code dialog that came up while text stood in the input box: once the text is gone, keys answer it.
_WAITS_FOR_THE_BOX = re.compile(r"\bSend or clear your message to answer\b")
#: What may_key answers when a key may go; every other word is a state no key goes in.
MAY = "may"


def _in_a_draft(capture: str, row: int) -> bool:
    """Whether the prompt row is a later row of somebody's draft that starts with the prompt's own glyph: both programs
    draw the box's own first row at the left edge and indent every row below it."""
    return pane_composer.unstyled(capture.splitlines()[row])[:1].isspace()


def may_key(capture: str, adapter: RuntimeAdapter = CLAUDE, holds: str = "", width: int = 0, limit: bool = False,
            or_sign_in_stop: bool = False, below: str = "known", cursor: Optional[tuple] = None,
            below_was: str = "") -> tuple:
    """(state, why, row, text): the one answer to whether a sender's key may go to the composer now, off one screen.
    MAY: it holds exactly `holds`, the pane still waits on the limit (asked with `limit`), below it stands only what
    Claude Code is known to draw (`below` "known"; "dialog": no dialog; "clear", to take the text out: none that waits for that either), or what stood there before (`below_was`, a
    below_mark), and the `cursor` (x, y) is in it. Else "unread",
    "empty", "part" (a beginning of `holds`), "more" (`holds` and letters behind it), "other", "ended" (the pane waits no
    more), "away" (the cursor is elsewhere) or "below"."""
    capture, wrapped, rows = pane_composer.joined(capture, adapter, holds, width)
    width = 0 if wrapped else width
    line, row = prompt_line(capture, adapter, width), prompt_row(capture, adapter)
    if line is None or row is None:
        return "unread", "no input box is seen", None, ""
    if cursor is not None and row < cursor[1] <= row + rows:
        cursor = (cursor[0], row)
    text = line.text
    if _in_a_draft(capture, row):
        return "other", "the input box holds other text above this row", row, text
    if not text and pane_composer.typed_below(capture, adapter):
        return "other", "the input box holds other text below an empty row", row, text
    if text != holds:
        state = ("other" if not holds else "empty" if not text else "more" if text.startswith(holds)
                 else "part" if holds.startswith(text) else "other")
        return state, "the input box holds other text" if text else "the input box is empty", row, text
    if limit and not (staged_stop_holds(capture, adapter, holds, or_sign_in_stop, width) if holds else
                      limit_holds(capture, adapter) or (or_sign_in_stop and stopped_by_sign_in(capture, adapter))):
        return "ended", "the pane no longer waits on the usage limit alone", row, text
    # Compared with what stood there before, Codex needs no footer: it can be switched off.
    why = (unknown_below(capture, adapter, width, holds) if below == "known" else
           dialog_below(capture, adapter, width, frame=not below_was))
    if not why and below == "clear" and _WAITS_FOR_THE_BOX.search(" ".join(_SGR.sub("", "\n".join(capture.splitlines()[:row])).split())):
        why = "a dialog waits for the box to be empty"
    if not why and below_was and below_mark(capture, adapter, width) != below_was:
        why = "what stands below it has changed"
    if why:
        return "below", why, row, text
    if cursor is not None and cursor[1] != row:
        return "away", "the cursor is not in the input box", row, text
    return MAY, "", row, text


def observe(socket_path: str, session: str, adapter: RuntimeAdapter, tmux_bin: str = "tmux",
            runner: Callable = subprocess.run, env: Optional[dict] = None, workspace=None,
            probe=False) -> Verdict:
    """Capture the core window through cli_wedge's one capture path, then classify it."""
    target = core_target(socket_path, session, tmux_bin, runner, env)
    if target is None:
        return Verdict("unknown", "no core window")
    # Both runtimes need attributes: Codex draws a dim placeholder, Claude a
    # grey ghost suggestion, and prompt_line() strips either before deciding pending.
    text = capture_pane(socket_path, target, tmux_bin, runner, env, escapes=True)
    return classify_pane(text, adapter, workspace, socket_path, session, probe)


# tmux-send-line.sh's contract; 2 is its own argument rejection.
EXIT_STATUS = {0: "sent", 2: "rejected", 3: "no-session", 4: "no-tmux", 5: "pending", 6: "queued", 7: "unknown",
               8: "not-limited", 9: "typed-not-sent",
               10: "typed-not-taken", 11: "not-clear-below"}


# The only exits after which tmux-send-line.sh typed nothing: every check it makes before the first
# key. What is found after the write has exits of its own (9, 10, 125), on either runtime.
REFUSED_BEFORE_TYPING = {"claude": frozenset({2, 3, 4, 5, 6, 7, 8, 11}), "codex": frozenset({2, 3, 4, 5, 6, 7, 8, 11})}


def prompt_row(capture: Optional[str], adapter: RuntimeAdapter) -> Optional[int]:
    """Row of the current prompt line in a visible-pane capture (pane_composer.prompt_index), the row tmux's cursor_y
    counts; None when there is none."""
    return pane_composer.prompt_index((capture or "").splitlines(), adapter)


def codex_below(below: str) -> str:
    """What stands below Codex's box (after_prompt), without the key hints that change as a line is typed."""
    return "\n".join(_CODEX_HINT.sub("", row).strip(" ·") for row in below.splitlines()).rstrip()


def below_mark(capture: str, adapter: RuntimeAdapter, width: int = 0) -> str:
    """What stands below the composer as one short word, for a later look to compare."""
    below = after_prompt(capture, adapter, width)
    if adapter is CODEX:        # a count and a rule's length change by themselves
        below = re.sub(r"\d+", "#", re.sub(r"─+", "─", codex_below(below)))
    return hashlib.sha256(below.encode("utf-8", "replace")).hexdigest()[:16]


def asked_again(token: str, capture: str, cursor: tuple, screen_width: Optional[int] = None) -> bool:
    """A may-key answer's question (its token), asked once more of a newer screen."""
    token, with_account, account = token.partition(".")
    runtime, holds, width, limit, or_stop, below, was = json.loads(base64.urlsafe_b64decode(token))
    if screen_width is not None and screen_width != width:
        return False
    if may_key(capture, ADAPTERS[runtime], holds, width, limit, or_stop, below, cursor, was)[0] != MAY:
        return False
    if not with_account:
        return True
    from core_limit_hold import still_signed_in
    return bool(account) and still_signed_in(account)


def text_is_in_box(capture: Optional[str], adapter: RuntimeAdapter = CLAUDE) -> bool:
    """The last prompt row opens Claude Code's own input box: its glyph stands in the first column, right under a rule
    (which may carry the session's name) and over another one. A dialog takes the box's place, and its caret row
    (`❯ No, exit`) then reads like typed text: only what stands in the box is a person's. Codex draws no box."""
    if adapter is not CLAUDE:
        return True
    rows = [_SGR.sub("", raw).rstrip() for raw in (capture or "").splitlines()]
    at = prompt_row(capture, adapter)
    return bool(at and rows[at].startswith(adapter.glyph) and rows[at - 1].endswith("─")
                and any(row.startswith("──") and BORDER_LINE.match(row) for row in rows[at + 1:]))


def box_holds(capture: Optional[str], staged: str, width: int = 0, below: str = "") -> str:
    """What Codex's input box holds next to the line `staged`: "exact", "part" (a beginning of it), "more" (it and something
    else), "other", "empty" or "unread" (no box seen), as may_key reads it. A row under the box that did not stand in
    `below`, the rows there before the typing, is something else too. A paste over Codex's limit shows as its length."""
    capture = capture or ""
    for line in (staged, "[Pasted Content %d chars]" % len(staged)):
        if may_key(capture, CODEX, line, width, below="dialog")[0] == MAY:
            shown, wrapped, _rows = pane_composer.joined(capture, CODEX, line, width)
            now, before = (codex_below(text).splitlines()
                           for text in (after_prompt(shown, CODEX, 0 if wrapped else width), below))
            if not any(CODEX.idle_ready.search(row) for row in before):      # a starting Codex draws its box before its footer
                last = max((i for i, row in enumerate(now) if row and not pane_composer.box_hint_row(row)), default=None)
                if last is not None and CODEX.idle_ready.search(now[last]):
                    now = now[:last]
            now, before = ({re.sub(r"\d+", "#", row) for row in rows} for rows in (now, before))
            return "more" if now - before - {""} else "exact"
    state = may_key(capture, CODEX, staged, width, below="dialog")[0]
    return "more" if state == "below" else state


def what_stands(capture: Optional[str], adapter: RuntimeAdapter = CLAUDE, width: int = 0) -> str:
    """What a line would meet at the last prompt row: "empty", "text" (somebody's, in the box), "dialog" (a question or a
    menu in the box's place, whose caret row only reads like text) or "unseen" (no input box can be read)."""
    line = prompt_line(capture or "", adapter, width)
    if line is not None and not line.text:
        return "text" if pane_composer.typed_below(capture, adapter) else "empty"
    gate = classify_pane(capture, adapter)
    if line is not None and adapter is CLAUDE and text_is_in_box(capture, adapter):
        return "text"
    if gate.state == "busy" and gate.reason != "working":
        return "dialog"
    if line is None:
        return "unseen"
    if adapter is not CLAUDE:
        return "text"
    # A dialog without numbers indents its caret; a box cut by the screen keeps its glyph in the first column.
    row = _SGR.sub("", capture.splitlines()[prompt_row(capture, adapter)])
    return "unseen" if row.startswith(adapter.glyph) else "dialog"


def send_verdict(code: Optional[int], runtime: str = "claude") -> str:
    """"sent" for exit 0; "refused" only for an exit the sender gives before it types anything;
    "unknown" for every other outcome (9: typed, Enter withheld; 10: typed, not submitted, removed;
    1, 75, 124, 125; an exit no one documented; a sender that did not finish: `code` None), since keys
    may have reached the pane."""
    if code == 0:
        return "sent"
    return "refused" if code in REFUSED_BEFORE_TYPING.get(runtime, frozenset()) else "unknown"


def deliver(line: str, session: str, runtime: str, socket_path: Optional[str] = None,
            refuse_if_pending: bool = False, skip_if_queued: Optional[str] = None, dry_run: bool = False,
            runner: Callable = subprocess.run, script: Path = SEND_LINE,
            require_limit: bool = False, require_stopped: bool = False, clear_own: bool = False,
            read_back: bool = False, expected_pid: Optional[int] = None) -> Outcome:
    """Type one line + Enter into the core pane via the ONE sender, scripts/tmux-send-line.sh.
    The prompt read, the queued-input policy and the lock are its; this only maps its exit code.
    `read_back`: Enter only while Claude Code's composer holds exactly `line`, else it is taken out again."""
    if runtime not in ADAPTERS:
        raise ValueError(f"unknown runtime {runtime!r} (expected one of {sorted(ADAPTERS)})")
    argv = [bash_exe(), str(script), session, line, "--runtime", runtime]
    if socket_path:
        argv += ["--socket", socket_path]
    if refuse_if_pending:
        argv.append("--refuse-if-pending")
    if skip_if_queued:
        argv += ["--skip-if-queued", skip_if_queued]
    if require_limit:
        argv.append("--require-limit")
    if require_stopped:
        argv.append("--require-stopped")
    if clear_own:
        argv.append("--clear-own")
    if read_back:
        argv += ["--only-while", "true"]      # the sender's strict way, here with nothing more to ask
    if expected_pid is not None:
        argv += ["--expected-pid", str(expected_pid)]
    if dry_run:
        argv.append("--dry-run")
    proc = runner(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    code = int(getattr(proc, "returncode", 1))
    message = ((getattr(proc, "stderr", "") or "") + (getattr(proc, "stdout", "") or "")).strip()
    return Outcome(EXIT_STATUS.get(code, "failed"), code, message)


def _read_stdin() -> str:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    return sys.stdin.read()


# A pane judged abnormal or not idle is kept for diagnosis: the live area a TUI
# redraws (a retry banner, a dialog) is gone from scrollback once it clears.
FRAMES_REL = Path("state") / "pane-frames"
FRAMES_KEEP = 5
_SEAT_NAME = re.compile(r"[^A-Za-z0-9._-]")


def save_frame(workspace, seat: str, kind: str, text: str, now: Optional[float] = None,
               keep: int = FRAMES_KEEP) -> Optional[Path]:
    """Write `text` to state/pane-frames/<seat>/<UTC stamp>-<kind>.txt and keep the newest
    `keep` per seat. Best effort: None when nothing was written; filesystem errors are swallowed."""
    if not text or not text.strip():
        return None
    seat_dir = _SEAT_NAME.sub("_", seat or "")
    if seat_dir in ("", ".", ".."):
        seat_dir = "unknown"
    try:
        d = Path(workspace) / FRAMES_REL / seat_dir
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
        base = f"{stamp}-{_SEAT_NAME.sub('_', kind) or 'frame'}"
        path, n = d / f"{base}.txt", 1
        while path.exists():  # a second frame in the same second sits beside the first
            path, n = d / f"{base}.{n}.txt", n + 1
        _write_atomic(path, text)
        frames = sorted(f for f in d.glob("*.txt") if f.is_file() and not f.is_symlink())
        for old in frames[:-keep] if keep > 0 else frames:
            old.unlink(missing_ok=True)
        return path
    except OSError:
        return None


# A notifier that times out waiting for idle restarts as a new process, so its rounds
# are counted on disk; the third surfaces once, and an idle pane clears the record.
STALLS_REL = Path("state") / "notifier-stalls"
STALL_ROUNDS = 3


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _stall_lock(path: Path):
    """One writer per seat: the count is read, bumped and replaced (or cleared) under it."""
    return locked_file(path.with_name(f".{path.name}.lock"))


def _stall_path(workspace, seat: str) -> Path:
    name = _SEAT_NAME.sub("_", seat or "")
    return Path(workspace) / STALLS_REL / f"{name if name not in ('', '.', '..') else 'unknown'}.json"


def note_idle_timeout(workspace, seat: str, now: Optional[float] = None) -> int:
    """Count one more idle-wait timeout for `seat`; returns the rounds so far (0 if unwritable)."""
    path = _stall_path(workspace, seat)
    now = time.time() if now is None else now
    try:
        with _stall_lock(path):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
                rec = rec if isinstance(rec, dict) else {}
            except (OSError, ValueError):
                rec = {}
            rec = {"seat": seat, "since": rec.get("since", now), "last": now,
                   "rounds": int(rec.get("rounds", 0) or 0) + 1}
            _write_atomic(path, json.dumps(rec))
    except OSError:
        return 0
    return rec["rounds"]


def clear_idle_timeouts(workspace, seat: str) -> bool:
    path = _stall_path(workspace, seat)
    if not path.exists():
        return False
    try:
        with _stall_lock(path):
            path.unlink()
        return True
    except OSError:
        return False


def idle_stalls(workspace) -> dict:
    """{seat: record} for every seat whose notifier has timed out STALL_ROUNDS times or more."""
    out = {}
    for f in sorted((Path(workspace) / STALLS_REL).glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and int(rec.get("rounds", 0) or 0) >= STALL_ROUNDS:
            out[str(rec.get("seat") or f.stem)] = rec
    return out


def _joined(a, adapter: RuntimeAdapter) -> tuple:
    """The capture on stdin for a command that was told the line a sender typed: its wrapped rows put together."""
    capture, wrapped, _rows = pane_composer.joined(_read_stdin(), adapter, a.staged, a.width)
    return capture, adapter, 0 if wrapped else a.width


def main(argv: Optional[List[str]] = None) -> int:
    ap = QuietParser(prog="pane_gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("safe-states")  # no --runtime: the state vocabulary is runtime-independent
    for name in ("classify", "pending", "after", "below-mark", "dialog-below", "unknown-below", "safe", "in-box", "what-stands"):
        p = sub.add_parser(name)
        p.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
        p.add_argument("--width", type=int, default=0)
        if name in ("pending", "after", "unknown-below"):
            p.add_argument("--staged", default="", help="the line already typed into the composer")
        if name == "classify":
            p.add_argument("--json", action="store_true")
        if name in ("classify", "safe"):
            p.add_argument("--workspace", default=None, help="where state/quota-state.json lives")
            p.add_argument("--socket", default=os.environ.get("SUTANDO_TMUX_SOCKET"))
            p.add_argument("--session", default=None, help="the seat the record must vouch for")
            p.add_argument("--probe", action="store_true", help="refresh a stale record through the proxy first")
    bh = sub.add_parser("box-holds", help="what Codex's input box holds next to --staged")
    bh.add_argument("--staged", required=True)
    bh.add_argument("--width", type=int, default=0)
    bh.add_argument("--below", default="", help="the rows under the box before the typing")
    bo = sub.add_parser("box-only", help="exit 0 when Codex's input box holds nothing but --staged, or what came through of it")
    bo.add_argument("--staged", required=True)
    bo.add_argument("--cursor-row", type=int, required=True)
    lo = sub.add_parser("leftover")
    lo.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    lo.add_argument("--workspace", default=None, help="where state/quota-state.json lives")
    lo.add_argument("--socket", default=os.environ.get("SUTANDO_TMUX_SOCKET"))
    lo.add_argument("--session", default=None, help="the seat the record must vouch for")
    lo.add_argument("--cwd", default=None, help="the folder the CLI runs in, which a wrapped footer ends in")
    pr = sub.add_parser("prompt-row")
    pr.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    ct = sub.add_parser("composer-text")
    ct.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    cf = sub.add_parser("composer-frame")
    cf.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    hp = sub.add_parser("healthy")
    hp.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    hp.add_argument("--workspace", default=None, help="where state/quota-state.json lives")
    hp.add_argument("--socket", default=os.environ.get("SUTANDO_TMUX_SOCKET"))
    hp.add_argument("--session", default=None, help="the seat the record must vouch for")
    hp.add_argument("--probe", action="store_true", help="refresh a stale record through the proxy first")
    lh = sub.add_parser("limit-holds")
    lh.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    lh.add_argument("--or-sign-in-stop", action="store_true",
                    help="also accept the CLI's stopped-continue line at an empty composer")
    lh.add_argument("--staged", default=None,
                    help="after a write: the composer must hold exactly this text (staged_stop_holds)")
    lh.add_argument("--width", type=int, default=0, help="pane width, to rejoin a wrapped staged line")
    mk = sub.add_parser("may-key", help="one screen (stdin) with its first line '<pane id> <pid> <x> <y> <mode>': may a key go?")
    mk.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    mk.add_argument("--holds", default="", help="what the composer must hold, exactly")
    mk.add_argument("--width", type=int, default=0)
    mk.add_argument("--limit", action="store_true", help="the pane must still wait on a usage limit")
    mk.add_argument("--or-sign-in-stop", action="store_true")
    mk.add_argument("--below", choices=("known", "dialog", "clear"), default="known")
    mk.add_argument("--below-was", default="", help="what `below-mark` said before the typing")
    sf = sub.add_parser("save-frame")
    sf.add_argument("--workspace", required=True)
    sf.add_argument("--seat", required=True)
    sf.add_argument("--kind", required=True)
    for name in ("idle-timeout", "idle-ok"):
        it = sub.add_parser(name)
        it.add_argument("--workspace", required=True)
        it.add_argument("--seat", required=True)
    d = sub.add_parser("deliver")
    d.add_argument("session")
    d.add_argument("line")
    d.add_argument("--runtime", required=True, choices=sorted(ADAPTERS))
    d.add_argument("--socket", default=os.environ.get("SUTANDO_TMUX_SOCKET"))
    d.add_argument("--refuse-if-pending", action="store_true")
    d.add_argument("--skip-if-queued", default=None)
    d.add_argument("--dry-run", action="store_true")
    d.add_argument("--require-limit", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "safe-states":
        # Emitting the SAFE set keeps a caller's membership test fail-closed: anything
        # absent -- a new state, a typo, an empty read -- refuses without being listed.
        print(" ".join(s for s in STATES if not state_is_unsafe(s)))
        return 0
    if a.cmd == "save-frame":
        path = save_frame(a.workspace, a.seat, a.kind, _read_stdin())
        print(path or "", end="\n" if path else "")
        return 0 if path else 1
    if a.cmd == "idle-timeout":
        # "surface N" exactly once, on the round that reaches STALL_ROUNDS; later rounds stay quiet.
        rounds = note_idle_timeout(a.workspace, a.seat)
        print(f"surface {rounds}" if rounds == STALL_ROUNDS else str(rounds))
        return 0
    if a.cmd == "idle-ok":
        clear_idle_timeouts(a.workspace, a.seat)
        return 0
    if a.cmd == "box-holds":
        print(box_holds(_read_stdin(), a.staged, a.width, a.below))
        return 0
    if a.cmd == "box-only":
        return 0 if pane_composer.holds_only(_read_stdin(), CODEX, a.staged, a.cursor_row) else 1
    adapter = ADAPTERS[a.runtime]
    if a.cmd == "classify":
        v = classify_pane(_read_stdin(), adapter, getattr(a, "workspace", None),
                          getattr(a, "socket", None), getattr(a, "session", None),
                          getattr(a, "probe", False))
        print(json.dumps(v.as_dict()) if a.json else v.state)
        return 0
    if a.cmd == "pending":
        # None (no prompt line) and "" (empty composer) are opposite answers; printing
        # both as "" let a caller's `[ -n "$PENDING" ]` authorize a send. Unknown exits 3.
        text = pending_text(*_joined(a, adapter))
        if text is None:
            print("pane_gate: no prompt line found — prompt unknown", file=sys.stderr)
            return EXIT_UNSAFE
        print(text)
        return 0
    if a.cmd == "healthy":
        # The notifier's pre-typing question, answered by the same verdict every
        # caller gets: exit 0 when typed input reaches the composer, else refuse.
        v = classify_pane(_read_stdin(), adapter, getattr(a, "workspace", None),
                          getattr(a, "socket", None), getattr(a, "session", None),
                          getattr(a, "probe", False))
        if not accepts_input(v):
            print(f"pane_gate: {v.state} ({v.reason}) — not accepting input", file=sys.stderr)
            return EXIT_UNSAFE
        print(v.state)
        return 0
    if a.cmd == "leftover":
        # Exit 0 + the text only when the composer holds an automation leftover and nothing
        # else; any other content, or no prompt, exits 1 and must be left alone.
        text = automation_leftover(_read_stdin(), adapter, a.workspace, a.socket, a.session, cwd=a.cwd)
        if text is None:
            return 1
        print(text)
        return 0
    if a.cmd == "prompt-row":
        row = prompt_row(_read_stdin(), adapter)
        if row is None:
            print("pane_gate: no prompt line found — prompt unknown", file=sys.stderr)
            return EXIT_UNSAFE
        print(row)
        return 0
    if a.cmd == "in-box":
        return 0 if text_is_in_box(_read_stdin(), adapter) else EXIT_UNSAFE
    if a.cmd == "what-stands":
        print(what_stands(_read_stdin(), adapter, a.width))
        return 0
    if a.cmd == "composer-text":
        # Same None/"" contract as "pending", via the frame-stripping parser
        # Claude's indented word-wrap needs instead of a terminal-wrap width.
        text = composer_text(frame_plain(_read_stdin(), adapter), adapter)
        if text is None:
            print("pane_gate: no prompt line found — prompt unknown", file=sys.stderr)
            return EXIT_UNSAFE
        print(text)
        return 0
    if a.cmd == "composer-frame":
        seen = composer_frame_visible(_read_stdin(), adapter)
        if seen is None:
            print("pane_gate: no prompt line found — frame unknown", file=sys.stderr)
            return EXIT_UNSAFE
        print("visible" if seen else "cut")
        return 0
    if a.cmd == "safe":
        v = classify_pane(_read_stdin(), adapter, getattr(a, "workspace", None),
                          getattr(a, "socket", None), getattr(a, "session", None),
                          getattr(a, "probe", False))
        if state_is_unsafe(v.state):
            print(f"pane_gate: {v.state} — not safe to type into", file=sys.stderr)
            return EXIT_UNSAFE
        print(v.state)
        return 0
    if a.cmd == "below-mark":
        print(below_mark(_read_stdin(), adapter, a.width))
        return 0
    if a.cmd == "after":
        below = after_prompt(*_joined(a, adapter))
        print(codex_below(below) if adapter is CODEX else below)
        return 0
    if a.cmd in ("dialog-below", "unknown-below"):
        text = _read_stdin()
        why = dialog_below(text, adapter, a.width) if a.cmd == "dialog-below" else unknown_below(text, adapter, a.width, a.staged)
        if why:
            print(why)
        return EXIT_UNSAFE if why else 0
    if a.cmd == "may-key":
        at, _, text = _read_stdin().partition("\n")
        at = at.split()
        cursor = (int(at[2]), int(at[3])) if len(at) == 5 and at[2].isdigit() and at[3].isdigit() else None
        state, why, _, held = (("unread", "the pane did not answer", None, "") if cursor is None else
                               may_key(text, adapter, a.holds, a.width, a.limit, a.or_sign_in_stop, a.below, cursor, a.below_was))
        asked = [a.runtime, a.holds, a.width, a.limit, a.or_sign_in_stop, a.below, a.below_was]
        print(state, len(held), base64.urlsafe_b64encode(json.dumps(asked).encode()).decode(), why)
        return 0 if state == MAY else EXIT_UNSAFE
    if a.cmd == "limit-holds":
        text = _read_stdin()
        if a.staged is not None:
            held = staged_stop_holds(text, adapter, a.staged, a.or_sign_in_stop, a.width)
        else:
            held = limit_holds(text, adapter) or (a.or_sign_in_stop and stopped_by_sign_in(text, adapter))
        if not held:
            print("pane_gate: the pane does not wait on a usage limit alone", file=sys.stderr)
            return EXIT_UNSAFE
        return 0
    out = deliver(a.line, a.session, a.runtime, a.socket, a.refuse_if_pending, a.skip_if_queued, a.dry_run,
                  require_limit=a.require_limit)
    said = unsaid(out.message, a.line, a.session, a.socket, a.skip_if_queued) if out.code else out.message
    print(f"{out.status}: {said}" if said else out.status, file=sys.stderr if out.code else sys.stdout)
    return out.code


if __name__ == "__main__":
    if sys.platform == "win32":     # its code page may lack what a draft holds, and then nothing is printed
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.exit(main())
