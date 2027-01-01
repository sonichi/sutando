#!/usr/bin/env python3
"""The models the core's runtime itself offers, read from its own model picker, by exact name.

A recovery card's Switch buttons are this list and nothing else: the entries the runtime's
picker showed (Claude Code's `/model` menu, Codex's model list), labelled as the runtime labels
them with the model and version they run, minus the one in use and the one that hit its limit.
The executor accepts a switch only to a key in the same list, so the allowlist is the list shown.

The list is recorded whenever the monitor sees the picker on the core's pane (a picker a person
opened, or one this module opens). Only on the owner's Refresh options tap (`request_probe`)
does `probe_step` type `/model` into a core that sits idle after a limit refused its turn; it
reads the picker on the next tick and dismisses it with Escape. Nothing is chosen; no setting
changes.

Record: state/runtime-models.<runtime>.json  {"v": 1, "runtime", "at", "entries": [entry...]}
A worker's own menu goes to runtime-models.<runtime>.<its session>.json, with the "account" it was read on; its cards
use that list while it is fresh and of that account, else the core's.
  entry: {"key", "label", "model", "arg", "current"}
    key    a slug of the runtime's own label, the click id's argument
    label  the runtime's wording, with the model it runs when the row names none ("Haiku 4.5")
    model  the "<Family> <version>" the row runs, else null
    arg    what `scripts/switch-model.sh` sends so the CLI sets that row's model, else null
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workspace_default import status_path, status_read_path, write_status  # noqa: E402

VERSION = 1
MAX_ENTRIES = 12

_PICKER_HEAD = {"claude": re.compile(r"^\s*Select model\s*$", re.M),
                "codex": re.compile(r"^\s*Select Model and Effort\s*$", re.M)}
_ROW = re.compile(r"^\s*(?:[❯›»>]\s*)?(\d{1,2})\.\s+(.+?)\s*$")
_MODEL = re.compile(r"\b(Opus|Sonnet|Haiku|Fable)\s+(\d+(?:\.\d+)*)\b")
_FAMILY = re.compile(r"^(Opus|Sonnet|Haiku|Fable)\b")
_CODEX_ID = re.compile(r"^(gpt-[\w.-]+|o\d[\w.-]*|codex[\w.-]*)")
_KEY_JUNK = re.compile(r"[^a-z0-9]+")


def _key(label: str) -> str:
    return _KEY_JUNK.sub("-", label.lower()).strip("-")[:24] or "model"


def _claude_entry(text: str) -> Dict:
    parts = re.split(r"\s{2,}", text.strip(), maxsplit=1)
    label, desc = parts[0].removesuffix("✔").strip(), (parts[1] if len(parts) > 1 else "")
    own = _MODEL.search(label)
    runs = own or _MODEL.search(desc)
    model = f"{runs.group(1)} {runs.group(2)}" if runs else None
    if own or not model:
        shown = label
    elif _FAMILY.match(label):
        shown = model
    else:
        shown = f"{label.split(' (')[0]} ({model})"
    if label.lower().startswith("default"):
        arg = "default"
    elif model:
        fam, ver = runs.group(1).lower(), runs.group(2).replace(".", "-")
        arg = f"claude-{fam}-{ver}" + ("[1m]" if "1m" in label.lower() else "")
    else:
        arg = None
    return {"key": _key(label), "label": shown, "model": model, "arg": arg, "current": False}


def _codex_entry(text: str) -> Dict:
    current = "(current)" in text
    head = text.replace("(current)", "").strip()
    m = _CODEX_ID.match(head)
    name = m.group(1) if m else head.split("  ")[0].strip()
    return {"key": _key(name), "label": name, "model": name, "arg": None, "current": current}


def parse_picker(pane: Optional[str], runtime: Optional[str]) -> List[Dict]:
    """The rows of the runtime's model picker live at the bottom of `pane`; [] when none is up.
    Only the last picker heading counts, and only when nothing but its rows, blank lines and its
    own footer follow it, so picker-shaped text in the scrollback (anything the core printed or
    relayed) is never read. A row whose label names a purchase, or is not plain text, is dropped."""
    head = _PICKER_HEAD.get(runtime or "claude")
    if not pane or head is None:
        return []
    heads = list(head.finditer(pane))
    if not heads:
        return []
    rows: List[Dict] = []
    leading: List[str] = []  # the picker's own subtitle, above its rows
    trailing: List[str] = []  # its footer, below them
    for line in pane[heads[-1].end():].splitlines():
        hit = _ROW.match(line)
        if runtime != "codex" and not trailing and (_SCROLL.match(line) or _MORE_ROW.match(line)):
            continue
        if hit and not trailing:
            # A row whose own description says it is billed apart (extra usage, credits) is a
            # purchase however its label reads: it never becomes a button.
            row = (_codex_entry if runtime == "codex" else _claude_entry)(hit.group(2))
            rows.append(dict(row, text=hit.group(2)))
        elif rows and not trailing and line.startswith(" " * 6) and line.strip():
            rows[-1]["text"] += " " + line.strip()  # wrapped: its billing may stand here
        elif not line.strip():
            continue
        else:
            (trailing if rows else leading).append(line.strip())
    footer = _FOOTER.get(runtime or "claude")
    if (not rows or len(leading) > 2 or len([t for t in trailing if t != _MAX_NOTE and not _FAST_HINT.fullmatch(t)]) > 2
            or (footer is not None and not any(footer.search(t) for t in trailing))):
        return []
    seen, out = set(), []
    known = runtime == "codex" or free_models(pane) is not None
    for row in rows[:MAX_ENTRIES]:
        text = row.pop("text")
        billed = bool(_BILLED.search(text))
        if runtime != "codex" and not (known and _free_row(text)):
            row["unclear"] = True  # not known to be free: a button for it says so, nothing picks it by itself
        if row["key"] not in seen and _plain(row["label"]) and not billed:
            seen.add(row["key"])
            out.append(row)
    return out


#: Claude Code's own words for a row that costs nothing extra, read off 2.1.353 and 2.1.358, and for one that does. A
#: menu with a row in any other words is unclear as a whole until they are added here.
_FREE_WORDS = ("Most efficient for simpler tasks", "For your toughest challenges", "For complex work and everyday tasks",
               "Fastest for quick answers")
_DEFAULT_WORDS = ("Best for everyday, complex tasks",)      # seen on the Default row only
_PAID_WORDS = ("Billed as extra usage",)
_FAMILIES = "Opus|Sonnet|Haiku|Fable"


def _one_of(words) -> str:
    return "(?:%s)" % "|".join(map(re.escape, words))


def _rows_in(words, default=()) -> "re.Pattern":
    """A row in these words, as either menu writes it: "Opus  Opus 5.5 · words", or "Opus 5.5  words"."""
    return re.compile(rf"Default \(recommended\)(?: ✔)?\s{{2,}}(?:{_FAMILIES}) \d+(?:\.\d+)* · {_one_of((*words, *default))}"
                      rf"|(?P<label>{_FAMILIES})(?P<wide> \(1M context\))?(?: ✔)?\s{{2,}}(?P=label) \d+(?:\.\d+)* · {_one_of(words)}"
                      rf"|(?:{_FAMILIES}) \d+(?:\.\d+)*(?: ✔)?\s{{2,}}{_one_of(words)}")


_FREE_ROW, _PAID_ROW = _rows_in(_FREE_WORDS, _DEFAULT_WORDS), _rows_in(_PAID_WORDS)
#: The row Claude Code adds for a model picked by its id: known in exactly this form, and never free by itself.
_BY_ID_ROW = re.compile(r"(Opus|Sonnet|Haiku|Fable) (\d+(?:\.\d+)*)(?: ✔)?\s{2,}Efficient for routine tasks \((claude-[a-z0-9-]+)\)")
#: The row of the model in use when it was picked by its id and Claude Code has no name for it: no price, and never a target.
_CUSTOM_ROW = re.compile(r"claude-(?:opus|sonnet|haiku|fable)-\d+(?:-\d+)* ✔\s{2,}Custom model")
#: In a low window the list scrolls and says how much is out of view; its last row, which has no number, opens more.
_SCROLL = re.compile(r"^\s*([↑↓]) (\d+) more\s*$")
_MORE_ROW = re.compile(r"^\s*(?:[❯›»>]\s*)?▸\s+More models\s*$")
_CARET = re.compile(r"^\s*[❯›»>]\s")
#: The only words that may stand in the menu beside its rows: over them, and at its foot.
_TITLE_WORDS = "Your pick is the default for new sessions. For other models, use --model."
#: What stands under the rows about the marked one's effort, as 2.1.353 writes it.
_EFFORT = re.compile(r"(?:○ Low|◐ Medium|● High|◉ xHigh|◈ Max) effort(?: \(default\))? ←/→ to adjust"
                     rf"|○ Effort not supported for (?:{_FAMILIES}) \d+(?:\.\d+)*")
_MAX_NOTE = "May use excessive tokens resulting in long response times or overthinking. Use sparingly for the hardest tasks."
#: Only a hint, under every row, on an account that may use fast mode. While it is on, which costs extra, other words stand there.
_FAST_HINT = re.compile(rf"Use /fast to turn on fast mode \((?:{_FAMILIES}) \d+(?:\.\d+)*\)\.")
_FOOT_LINE = re.compile(r"(?:↑/↓ to navigate · )?s to use this session only · [Ee]nter to save · [Ee]sc to cancel")
_FOOT = re.compile(rf"(?:(?:{_EFFORT.pattern}) )?(?:(?<=adjust ){re.escape(_MAX_NOTE)} )?(?:{_FAST_HINT.pattern} )?{_FOOT_LINE.pattern}")
_FOOT_END = re.compile(r"\benter to (?:save|expand) · esc to cancel$", re.I)
#: The foot while "More models" is marked. Enter would open that row, so it is never pressed.
_MORE_LINE = re.compile(r"(?:↑/↓ to navigate · )?[Ee]nter to expand · [Ee]sc to cancel")
_MORE_FOOT = re.compile(rf"(?:{_FAST_HINT.pattern} )?{_MORE_LINE.pattern}")
MORE = "more"


def _free_row(text: str) -> bool:
    m = _FREE_ROW.fullmatch(text.strip())
    return bool(m) and not m.group("wide")


def _by_id_row(text: str) -> bool:
    m = _BY_ID_ROW.fullmatch(text.strip())
    return bool(m) and m.group(3) == f"claude-{m.group(1).lower()}-{m.group(2).replace('.', '-')}"


def _known_row(text: str) -> bool:
    return any(p.fullmatch(text.strip()) for p in (_FREE_ROW, _PAID_ROW, _CUSTOM_ROW)) or _by_id_row(text)


def menu_open(pane: Optional[str]) -> bool:
    """Whether Claude Code's model menu stands open at the bottom of `pane`."""
    heads = list(_PICKER_HEAD["claude"].finditer(pane or ""))
    last = [ln for ln in pane[heads[-1].end():].splitlines() if ln.strip()][-2:] if heads else []
    return any(_FOOTER["claude"].search(ln) for ln in last)


def menu_fence(pane: Optional[str]) -> Optional[str]:
    """The tmux condition that this very menu is still up: its title, and its foot line as the last thing on the screen
    (two lines where a low width breaks it), each on the row where `pane` shows it. None when no menu stands open there,
    or when the same line also stands further up, where tmux could not tell the two apart."""
    lines = [ln.rstrip() for ln in (pane or "").splitlines()]
    shown = [i for i, ln in enumerate(lines) if ln]
    title = max((i for i, ln in enumerate(lines) if _PICKER_HEAD["claude"].match(ln)), default=None)
    foot = next((shown[-n:] for n in (1, 2) if _FOOT_END.search(" ".join(lines[i].strip() for i in shown[-n:]))), None)
    if title is None or not foot or foot[0] <= title:
        return None
    return rows_fence(lines, (title, *foot))


def rows_fence(lines: List[str], rows) -> Optional[str]:
    """The tmux condition that each of `rows` (indexes into the screen's `lines`) still stands where it does; None when the
    same line also stands further up, where tmux could not tell the two apart."""
    out = "1"
    for at in rows:
        # Only letters, digits and spaces are taken literally: neither tmux nor its regex gives them a meaning.
        shape = "^" + re.sub(r"[^A-Za-z0-9 ]+", ".+", lines[at]) + "$"
        if next(i for i, ln in enumerate(lines) if re.search(shape, ln)) != at:
            return None
        out = "#{&&:#{==:#{C/r:%s},%d},%s}" % (shape, at + 1, out)
    return out


def menu_frame(pane: Optional[str]) -> Optional[Dict]:
    """What one look at the open model menu shows, None when it is not open: `rows` {number: text, joined with the
    indented lines under it}, `more` (its last row, "More models", is in view), `total` rows with those scrolled out,
    `at` (the marked row), `size` of the window, and `unknown`: the first words in it that are not recognized, ''
    when all are. Any line that is not recognized may qualify any row."""
    if not menu_open(pane):
        return None
    lines = pane[list(_PICKER_HEAD["claude"].finditer(pane))[-1].end():].splitlines()
    over: List[str] = []
    foot: List[str] = []
    rows: Dict[int, str] = {}
    hidden, more, at, last, odd = {"↑": 0, "↓": 0}, False, None, None, ""
    for line in lines:
        said = " ".join(line.split())
        scroll, hit = _SCROLL.match(line), _ROW.match(line)
        if not said:
            continue
        if scroll and not foot and not hidden[scroll.group(1)] and (scroll.group(1) == "↑") == (not rows and not more):
            hidden[scroll.group(1)] = int(scroll.group(2))
        elif (hit or _MORE_ROW.match(line)) and not foot and not hidden["↓"] and not more:
            number = int(hit.group(1)) if hit else MORE
            if hit and number != (last + 1 if last else hidden["↑"] + 1):
                odd = odd or said
            if hit:
                rows[number], last = hit.group(2), number
            else:
                more = True
            if _CARET.match(line):
                at = number if at is None else at
        elif not rows and not more and not hidden["↑"]:
            over.append(said)
        elif last and not more and not hidden["↓"] and not foot and line.startswith(" " * 6):
            rows[last] += " " + line.strip()
        else:
            foot.append(said)
    if " ".join(over) not in ("", _TITLE_WORDS):
        odd = next((ln for ln in over if ln not in _TITLE_WORDS), " ".join(over))
    odd = odd or next((" ".join(t.split()) for t in rows.values() if not _known_row(t)), "")
    foot_ok = bool((_MORE_FOOT if at == MORE else _FOOT).fullmatch(" ".join(foot)))
    if not odd and not foot_ok:
        known = (_EFFORT, _FAST_HINT, _FOOT_LINE, _MORE_LINE)
        odd = next((ln for ln in foot if not (ln in _MAX_NOTE or any(p.fullmatch(ln) for p in known))), " ".join(foot) or "no foot")
    if not odd and (at is None or not (rows or more)):
        odd = "no marked row"
    return {"rows": rows, "more": more, "total": hidden["↑"] + len(rows) + more + hidden["↓"], "at": at, "unknown": odd,
            "size": (len(pane.splitlines()), max((len(ln) for ln in pane.splitlines() if ln.startswith("▔")), default=0))}


def entries_of(texts: Dict[int, str]) -> List[Dict]:
    """The rows of a whole, recognized menu as list entries: a paid one left out, one not known to be free `unclear`."""
    out = []
    for _, text in sorted(texts.items()):
        if not _PAID_ROW.fullmatch(text.strip()):
            entry = _claude_entry(text)
            out.append(entry if _free_row(text) else {**entry, "unclear": True})
    return out


def unknown_in_menu(pane: Optional[str]) -> str:
    """What makes the menu in `pane` unclear, as the screen says it: '' when no menu is up or all of it is recognized."""
    frame = menu_frame(pane)
    return frame["unknown"] if frame else ""


def free_models(pane: Optional[str]) -> Optional[List[Dict]]:
    """The rows of the model menu in `pane` that are known to cost nothing extra. None when no menu is up, a line in it is
    not known, or not all of its rows are in view (src/model_menu.py reads such a list whole)."""
    frame = menu_frame(pane)
    if not frame or frame["unknown"] or len(frame["rows"]) + frame["more"] != frame["total"]:
        return None
    return [e for e in entries_of(frame["rows"]) if not e.get("unclear")]


_FOOTER = {"claude": re.compile(r"Esc to cancel", re.I), "codex": None}
_PURCHASE = re.compile(r"fund|credit|pay|purchase|upgrade|buy|billing|usage|tap|click|http", re.I)
# A description may say "uses your limits faster"; only billing apart from the plan drops the row.
_BILLED = re.compile(r"extra usage|\bbilled\b|\bcredits?\b|\bpay|purchase|\bbuy\b|\$\s?\d", re.I)


def _plain(label: str) -> bool:
    return 0 < len(label) <= 40 and label.isprintable() and not _PURCHASE.search(label)


#: How long a worker's own list stands before its cards go back to the core's.
SEAT_LIST_S = 24 * 3600.0


def _list_name(runtime: str, seat: Optional[str]) -> str:
    return f"runtime-models.{runtime}{'.' + re.sub(r'[^A-Za-z0-9_-]', '_', seat) if seat else ''}.json"


def _account(workspace: Path, seat: Optional[str]) -> str:
    import core_limit_hold
    return core_limit_hold.signed_in(workspace, seat)


def record(workspace: Path, runtime: str, entries: List[Dict], now: Optional[float] = None, seat: Optional[str] = None) -> None:
    """The one writer of a runtime's list. Each row's `key` (the id a card's button carries) is an
    opaque token bound to this read of the list: a later read, even of the same list, issues new
    ones, so a tap made against an older list finds no row and runs nothing. Labels are display only."""
    at = time.time() if now is None else now
    rows = [dict(e) for e in entries[:MAX_ENTRIES]]
    read_id = hashlib.sha256(json.dumps([runtime, at, [(e.get("key"), e.get("arg"), e.get("label")) for e in rows]],
                                        sort_keys=True).encode()).hexdigest()
    secret = _secret(Path(workspace))
    for i, e in enumerate(rows):
        e["key"] = "o" + hmac.new(secret, f"{read_id}\n{i}".encode(), hashlib.sha256).hexdigest()[:TOKEN_HEX]
    write_status(_list_name(runtime, seat), {"v": VERSION, "runtime": runtime, "at": at, "entries": rows,
                                             **({"account": _account(workspace, seat)} if seat else {})}, workspace=Path(workspace))


#: Hex digits of a row's token after its "o": enough that a guess never names a live row.
TOKEN_HEX = 12


def _secret(workspace: Path) -> bytes:
    """This host's key for row tokens (state/recovery/option-key, 0600), made on first use."""
    path = status_path("recovery", workspace) / "option-key"
    try:
        got = path.read_bytes()
        if len(got) >= 32:
            return got
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".option-key-")
    with os.fdopen(fd, "wb") as f:
        f.write(secrets.token_bytes(32))
    os.chmod(tmp, 0o600)
    try:
        os.link(tmp, path)  # first writer wins; a racing writer reads the winner's key
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp)
    return path.read_bytes()


def read(workspace: Path, runtime: Optional[str], seat: Optional[str] = None) -> Optional[Dict]:
    """The list of the core, or with `seat` (a worker's tmux session) that worker's own."""
    if runtime not in _PICKER_HEAD:
        return None
    try:
        data = json.loads(status_read_path(_list_name(runtime, seat), Path(workspace)).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != VERSION or not isinstance(data.get("entries"), list):
        return None
    return data


def entries(workspace: Path, runtime: Optional[str], seat: Optional[str] = None) -> List[Dict]:
    data = read(workspace, runtime, seat) if seat else None
    if not data or not 0 <= time.time() - float(data.get("at") or 0) <= SEAT_LIST_S or data.get("account") != _account(workspace, seat):
        data = read(workspace, runtime)
    rows = [e for e in (data or {}).get("entries") or [] if isinstance(e, dict) and e.get("key")]
    return _with_cores_model(workspace, seat, rows) if seat and runtime == "claude" else rows


def _with_cores_model(workspace: Path, seat: str, rows: List[Dict]) -> List[Dict]:
    """`rows` with the model the core's session reports it runs, first when they lack it: a menu opened before a model
    came out does not list it. Its cost is in doubt only where the worker is on another account."""
    import core_session_model
    arg = core_session_model.observed(Path(workspace)) or ""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+(?:-\d+)*)", arg)
    if not m:
        return rows
    known = _account(workspace, seat) == _account(workspace, None) != "none"
    if any(e.get("arg") == arg for e in rows):
        return [{**e, "unclear": False} if known and e.get("arg") == arg else e for e in rows]
    name = f"{m.group(1).capitalize()} {m.group(2).replace('-', '.')}"
    key = "o" + hmac.new(_secret(Path(workspace)), f"core\n{arg}".encode(), hashlib.sha256).hexdigest()[:TOKEN_HEX]
    return [{"key": key, "label": name, "model": name, "arg": arg, "current": False, "unclear": not known}, *rows]


def entry(workspace: Path, runtime: Optional[str], key: str, seat: Optional[str] = None) -> Optional[Dict]:
    return next((e for e in entries(workspace, runtime, seat) if e["key"] == key), None)


def _same(row: Dict, model: Optional[str]) -> bool:
    """Whether `row` runs `model` (an alias, a claude-* id or a display name)."""
    if not model:
        return False
    low = str(model).lower().replace("[1m]", "")
    runs = (row.get("model") or "").lower()
    if not runs:
        return low == row.get("key")
    fam, _sp, ver = runs.partition(" ")
    if low in (fam, runs):
        return True
    m = re.match(r"^claude-([a-z]+)-(\d+(?:-\d+)*)", low)
    return bool(m) and m.group(1) == fam and m.group(2).replace("-", ".") == ver


def lists(workspace: Path, runtime: Optional[str], model: Optional[str]) -> bool:
    """Whether a row the runtime showed runs `model`."""
    return any(_same(e, model) for e in entries(workspace, runtime))


def offer(workspace: Path, runtime: Optional[str], current: Optional[str], limited: Optional[str],
          seat: Optional[str] = None) -> List[Dict]:
    """The rows a card may offer as switches: every row the runtime showed that names a model it
    can be switched to, but the one in use and the one that hit its limit."""
    return [e for e in entries(workspace, runtime, seat)
            if e.get("arg") and e.get("arg") != "default" and not _same(e, current) and not _same(e, limited)]


def shown_as(entry: Dict) -> str:
    """A row's name for a person: one whose cost its menu did not say in known words says so."""
    return entry["label"] + (" (may cost extra)" if entry.get("unclear") else "")


def summary(workspace: Path, runtime: Optional[str], current: Optional[str], limited: Optional[str]) -> Optional[str]:
    """One card line naming every model the runtime offers, the one in use and the capped one marked."""
    rows = entries(workspace, runtime)
    if not rows:
        return None
    names = []
    for e in rows:
        alias = e.get("arg") == "default"  # it follows whatever the runtime defaults to
        marks = [m for m, on in (("in use", e.get("current") or (not alias and _same(e, current))),
                                 ("hit its limit", not alias and _same(e, limited))) if on]
        names.append(shown_as(e) + (f" ({', '.join(marks)})" if marks else ""))
    return "This runtime offers: " + " · ".join(names) + "."


def _probe_path(workspace: Path, session: str) -> Path:
    return status_path(f"runtime-models-probe.{re.sub(r'[^A-Za-z0-9._-]', '_', session)}.json", Path(workspace))


#: A sent /model owns the next picker only this long; a request not acted on expires after REQUEST_TTL_S.
PROBE_TTL_S = 20.0
REQUEST_TTL_S = 120.0


def _abandoned(pending: Dict, now: float) -> bool:
    sent, asked = pending.get("sent_at"), pending.get("requested_at")
    if isinstance(sent, (int, float)):
        return not 0 <= now - sent <= PROBE_TTL_S
    return not (isinstance(asked, (int, float)) and 0 <= now - asked <= REQUEST_TTL_S)


def _drop(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def request_probe(workspace: Path, session: str, now: Optional[float] = None) -> None:
    """The owner asked for the current options: the next tick opens the picker to read them."""
    write_status(_probe_path(workspace, session).name,
                 {"session": session, "requested_at": time.time() if now is None else now},
                 workspace=Path(workspace))


def probe_step(workspace: Path, session: str, runtime: Optional[str], seat: bool, state: str,
               limit_refused: bool, pane: Optional[str], send, now: Optional[float] = None) -> str:
    """One monitor tick. "ours": the picker this module opened is up; it was read and dismissed,
    and the caller treats the tick as no gate. "read": a picker someone else opened was read.
    "probing": `/model` was typed, on the owner's request only. "": nothing done."""
    at = time.time() if now is None else now
    rt = runtime or "claude"
    if seat:
        return ""  # a worker's pane never writes the core's model list
    rows = parse_picker(pane, rt)
    probe = _probe_path(workspace, session)
    try:
        pending = json.loads(probe.read_text()) if probe.exists() else None
    except (OSError, ValueError):
        pending = None
    if pending is not None and _abandoned(pending, at):
        # A request nobody acted on, or a /model whose picker never came up: it owns nothing now,
        # so a picker the owner opens later is read as theirs, never dismissed by this monitor.
        _drop(probe)
        pending = None
    if rows:
        record(workspace, rt, rows, at)
        if pending and pending.get("sent_at"):
            if send("Escape"):
                _drop(probe)  # dismissed: the request is spent
            # Else the key did not land: not dismissed; retried while the probe owns it (PROBE_TTL_S).
            return "ours"
        return "read"
    if not pending or pending.get("sent_at") or not pending.get("requested_at"):
        return ""
    if rt != "claude" or seat or state != "blocked-human" or not limit_refused:
        # Nothing to open here: the pane's own menu is read every tick; the request is spent.
        probe.unlink()
        return ""
    if send(("/model", "Enter")):
        write_status(probe.name, dict(pending, sent_at=at), workspace=Path(workspace))
        return "probing"
    return ""
