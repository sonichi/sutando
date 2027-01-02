#!/usr/bin/env python3
"""The one reader of a CLI's input box (its composer) from a captured tmux pane: the prompt row, the text typed in it, and whether the box's frame is on screen.

Pure text in, answers out; nothing here captures a pane or sends a key. Two callers
share it so they cannot disagree on what is typed text:

    src/delivery/pane_gate.py     the core's gate; it re-exports every name below
    src/claude_model_switch.py    typing /model, for the model-switch skill and for
                                  ag2-sparrow's claude-local adapter (bundled verbatim)

A runtime is DATA: any object with `glyph`, `alternate_glyphs`, `idle_ready` and
`composer_requires_single_line` (pane_gate's RuntimeAdapter, or a Composer here).

    prompt_index                 the row that is the prompt: no row of the command list below the box
    prompt_line / pending_text   that prompt row only (styled capture: hints dropped)
    composer_text                the whole box, dewrapped: '' empty, None no prompt row
    composer_frame_visible       the frame below the box is on screen
    composer_boxed               a rule sits right above the prompt row and one below it
    box_text                     what is typed in either CLI's box, a shell-mode `!` included
    frame_plain                  a styled capture as composer_text reads one
    styled_cells                 each character with its own style, whatever codes came before it

Imports nothing outside the standard library: the package bundles this file alone.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional, Tuple

#: A CSI SGR run (colon or semicolon params, newer tmux emits both) or an OSC
#: hyperlink (BEL- or ST-terminated) -- anything else is left as real content.
_SGR = re.compile(r"\x1b\[[0-9:;]*m|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

#: Public alias for strip-to-plain outside this module (core-input-watch.py's
#: own derivation) -- one pattern, not a second copy that can drift.
SGR_STRIP = _SGR


@dataclass(frozen=True)
class Style:
    """How one character is drawn, as far as anybody here asks: `fg` is None for the default colour,
    "31", "5;246" or "2;153;153;153"."""
    dim: bool = False
    inverse: bool = False
    fg: Optional[str] = None

    def after(self, params: str) -> "Style":
        """This style after one SGR run's parameters, separated by `;` or, inside one, by `:`."""
        dim, inverse, fg = self.dim, self.inverse, self.fg
        codes = params.split(";")
        while codes:
            code = codes.pop(0)
            if ":" in code:
                head, *rest = code.split(":")
                rest = [v for v in rest if v]           # 38:2::r:g:b leaves the colour space out
                if head == "38" and rest[:1] in (["2"], ["5"]):
                    fg = ";".join(rest)
                continue
            if code in ("38", "48", "58") and codes[:1] in (["2"], ["5"]):
                n = 2 if codes[0] == "5" else 4
                fg, codes = (";".join(codes[:n]) if code == "38" else fg), codes[n:]
            elif code.strip("0") == "":
                dim, inverse, fg = False, False, None
            elif code in ("2", "22"):
                dim = code == "2"
            elif code in ("7", "27"):
                inverse = code == "7"
            elif code == "39":
                fg = None
            elif re.fullmatch(r"[39][0-7]", code):
                fg = code
        return Style(dim, inverse, fg)

    def codes(self) -> str:
        """The SGR run that gives this style from the default one, "" for the default."""
        on = ["2"] * self.dim + ["7"] * self.inverse + ["38;" + self.fg if self.fg and ";" in self.fg else self.fg] * bool(self.fg)
        return "\x1b[%sm" % ";".join(on) if on else ""

    @property
    def hint(self) -> bool:
        """Dim, or a grey between black and white: how both CLIs draw what nobody typed. Typed text is in
        the default colour, a typed command in one of its own."""
        kind, _, value = (self.fg or "").partition(";")
        if kind == "5":
            return self.dim or 232 <= int(value or 0) <= 255
        if kind == "2":
            rgb = [int(v or 0) for v in value.split(";")]
            return self.dim or (len(set(rgb)) == 1 and 8 <= rgb[0] <= 238)
        return self.dim


def styled_cells(capture: str) -> "list[list[Tuple[str, Style]]]":
    """Every row's characters, each with the style that all codes before it leave it in. tmux writes a code
    only where the style changes, in its own order and across rows, never as the program wrote it."""
    rows, style = [], Style()
    for raw in capture.split("\n"):
        cells, at = [], 0
        for m in _SGR.finditer(raw):
            cells += [(ch, style) for ch in raw[at:m.start()]]
            at = m.end()
            if m.group().startswith("\x1b["):
                style = style.after(m.group()[2:-1])
        rows.append(cells + [(ch, style) for ch in raw[at:]])
    return rows


def self_contained(capture: str) -> str:
    """`capture` with each row opened by the style it begins in, so that a row says the same on its own."""
    rows, style = [], Style()
    for raw in capture.split("\n"):
        rows.append(style.codes() + raw)
        for m in _SGR.finditer(raw):
            if m.group().startswith("\x1b["):
                style = style.after(m.group()[2:-1])
    return "\n".join(rows)


_FG_ARGS = re.compile(r"\b38[;:](5[;:]\d+|2[;:]+\d+[;:]\d+[;:]\d+)")
_OTHER_ON = re.compile(r"(^|;)0?([134-689]|21|4[0-8]|5[1-58]|10[0-7])(?![0-9])")     # bold, italic, a line, blinking, a background


def without_spent_resets(capture: str) -> str:
    """`capture` without the resets that change nothing. psmux writes one before and after a row's text and opens every
    style with one (`0;38;5;151`); tmux writes neither, and a row with one is not read as an empty row or a footer."""
    rows, style, other = [], Style(), False     # other: bold, a background or the like is on, which Style leaves out
    for raw in capture.split("\n"):
        kept, at = [], 0
        for m in _SGR.finditer(raw):
            kept.append(raw[at:m.start()])
            at = m.end()
            if not m.group().startswith("\x1b["):
                kept.append(m.group())
                continue
            codes = m.group()[2:-1]
            reset, _, rest = codes.partition(";")
            spent = reset.strip("0") == "" and not other and style == Style()
            if rest or not spent:
                kept.append(f"\x1b[{rest}m" if spent else m.group())
            style = style.after(codes)
            other = (other and reset.strip("0") != "") or bool(_OTHER_ON.search(_FG_ARGS.sub("", codes)))
        rows.append("".join(kept) + raw[at:])
    return "\n".join(rows)


def _typed(cells) -> "Tuple[str, bool]":
    """(the typed characters of `cells`, whether a hint stands among them). The cursor is drawn inverse: on
    the first character of a hint it is part of that hint. Claude Code can leave the spaces of a typed line grey,
    so grey spaces between two typed characters are typed."""
    text, spaces, hint, after_typed = [], [], False, False
    for i, (ch, style) in enumerate(cells):
        if not (style.hint or (style.inverse and i + 1 < len(cells) and cells[i + 1][1].hint)):
            text += [*spaces, ch] if after_typed else [ch]
            spaces, after_typed = [], True
        elif ch == " " and after_typed:
            spaces.append(ch)
        else:
            spaces, hint, after_typed = [], True, False
    return "".join(text), hint or bool(spaces)


def _rows_below(rows) -> list:
    """The text of the rows below the first of `rows` (cells). A hint is dropped there only where it goes on from
    the row above: any other row in the box is somebody's text, in whatever colour."""
    out, goes_on = [], bool(rows and rows[0]) and rows[0][-1][1].hint
    for row in rows[1:]:
        out.append(_typed(row)[0] if goes_on else "".join(ch for ch, _style in row))
        goes_on = goes_on and bool(row) and row[-1][1].hint
    return out


def _behind_glyph(cells, glyph: str) -> list:
    """The cells of a prompt row behind its glyph and the one space that belongs to it."""
    at = next(i for i, (ch, _style) in enumerate(cells) if ch == glyph) + 1
    return cells[at + 1:] if cells[at:at + 1] and cells[at][0] in (" ", "\u00a0") else cells[at:]


# Claude Code's idle footer; pane_gate and core-input-watch.py read it from here.
CLAUDE_IDLE = re.compile(r"⏵⏵\s*bypass permissions on|←\s*for agents\b", re.I)
# Codex's composer glyph varies by CLI version; its model row is the idle footer.
CODEX_IDLE = re.compile(
    rf"{CLAUDE_IDLE.pattern}|^[ \t]*(?:gpt-[\w.-]+|codex[\w.-]*|o[1-9][\w.-]*)\b[^\n]*[·•]",
    re.I | re.M,
)


@dataclass(frozen=True)
class Composer:
    """What reading one runtime's input box needs, and no more."""
    glyph: str
    idle_ready: "re.Pattern[str]"
    alternate_glyphs: Tuple[str, ...] = ()
    composer_requires_single_line: bool = False


CLAUDE_COMPOSER = Composer(glyph="❯", idle_ready=CLAUDE_IDLE)


@dataclass(frozen=True)
class PromptLine:
    text: str
    placeholder: bool


def _prompt_glyph(raw: str, adapter, allow_indent: bool = True) -> Optional[str]:
    plain = _SGR.sub("", raw)
    if allow_indent:
        plain = plain.lstrip(" \t")
    return next((glyph for glyph in (adapter.glyph, *adapter.alternate_glyphs)
                 if plain.startswith(glyph)), None)


#: A row of the list Claude Code opens for a typed "/", its first one marked with the prompt's own glyph; a name may have
#: words, or another name in brackets, stand without a description, or be cut at its start ("…rest-of-name").
COMMAND_ROW = re.compile(r"^\s*(?:[❯›]\s*)?(?:[/…][\w:@.-][^\s/]*(?: \S+)*?\s{2,}(?=\S)|/[\w:@.-]+(?: \([^)]*\))?\s*$)")
#: What stands there when nothing matches.
NO_COMMAND = re.compile(r'^\s+No commands match "/[^"]*"\s*$')


def _command_list_of(plain, box: int, at: int) -> bool:
    """Whether row `at` belongs to the command list right below the input box at row `box`: the box's glyph stands in the
    first column between two rules, and from the lower one to `at` is nothing but the list."""
    if not plain[box].startswith("❯") or box and not BORDER_LINE.match(plain[box - 1]):
        return False
    end = next((i for i in range(box + 1, at) if BORDER_LINE.match(plain[i])), None)
    if end is None or not (plain[at][:1].isspace() and COMMAND_ROW.match(plain[at])):
        return False
    return all(not row.strip() or COMMAND_ROW.match(row) or row.startswith(" " * 8) for row in plain[end + 1:at])


def prompt_index(rows, adapter, allow_indent: bool = True) -> Optional[int]:
    """The row of `rows` that is the prompt: the last one with the runtime's glyph (scrollback holds old ones), but the
    input box itself where the marked row of its own command list stands below it. None when no row has the glyph."""
    found = [i for i, raw in enumerate(rows) if _prompt_glyph(raw, adapter, allow_indent) is not None]
    if len(found) > 1 and adapter.glyph == "❯" and _command_list_of([_SGR.sub("", raw) for raw in rows], found[-2], found[-1]):
        return found[-2]
    return found[-1] if found else None


def prompt_line(capture: str, adapter, width: int = 0) -> Optional[PromptLine]:
    """The prompt row (prompt_index):
    its input is what follows the glyph and one optional space/nbsp, with any
    styled hint (dim placeholder, grey ghost suggestion) dropped first -- typed
    text is unstyled on both runtimes, so a styled run after the glyph is never
    pending. None = no prompt seen."""
    lines_, cells = capture.split("\n"), styled_cells(capture)
    glyphs = [_prompt_glyph(raw, adapter) for raw in lines_]
    last_i = prompt_index(lines_, adapter)
    if last_i is None:
        return None
    row = _behind_glyph(cells[last_i], glyphs[last_i])
    # A line longer than the pane wraps onto rows with no glyph.
    for i in range(last_i + 1, len(lines_)):
        if width <= 0 or len(cells[i - 1]) < width or glyphs[i] is not None:
            break
        row = row + cells[i]
    text, hint = _typed(row)
    return PromptLine(text.rstrip(), hint)


def unstyled(text: str) -> str:
    """`text` without its colours."""
    return _SGR.sub("", text)


def pending_text(capture: str, adapter, width: int = 0) -> Optional[str]:
    """Text typed at the current prompt; "" when the composer is empty; None when no prompt is seen."""
    line = prompt_line(capture, adapter, width)
    return None if line is None else line.text


# What Codex moves to the next row in one piece (Unicode line breaking): a word, and behind a blank also a closing sign,
# a comma, a "/" and the like with what hangs on it, or the word behind an opening bracket.
_CODEX_PIECE = re.compile(
    r"""[^ ]*(?:\ +(?=[/}!?)\],.:;\u3001\u3002\uff01\uff09\uff0c\uff1a\uff1b\uff1f])[^ ]*|(?<=[(\[{])\ +[^ ]*
    |(?<=["'\u00ab\u00bb\u2018-\u201d])\ +(?=[(\[{])[^ ]*)*""", re.X)
# Where it also breaks inside a word: taken from textwrap 0.16.2, which Codex 0.144 to 0.179 uses, for every pair of ASCII
# signs and for the letters named here.
_LATIN, _CJK = r"A-Za-z\u00c0-\u024f\u0386-\u0481\u048a-\u052f", r"\u4e00-\u9fff\uac00-\ud7a3"
_CODEX_BREAK = re.compile("|".join(f"(?<=[{before}])(?=[{after}])" for before, after in (
    ("!?|", rf"#$%&(*+<=>@\[\\^_`{{~0-9{_LATIN}{_CJK}"), ("/", rf"#$%&(*+<=>@\[\\^_`{{~{_LATIN}{_CJK}"), ("}", rf"#&(*<=>@\[^_`{{~0-9{_LATIN}{_CJK}"),
    (",.:;", rf"$%(+\[\\{{{_CJK}"), ("%", _CJK), (r"$%+\\", r"$%+\\"), (r")\]", rf"(\[{{{_CJK}"), (_CJK, rf"#$&(*+<=>@\[\\^_`{{~0-9{_LATIN}{_CJK}"),
    (rf"#&*<=>@^_`~0-9{_LATIN}", _CJK))) + r"|(?<=[^\W_]-)(?=[^\W_])")
# Beside any other letter or sign it may break or not.
_CODEX_MAYBE = re.compile(rf"[^ -~{_LATIN}{_CJK}]")


def _codex_rows(text: str, room: int, seen=()) -> list:
    """`text` in the rows of `room` columns Codex gives it. `seen`: where rows start on the screen, which settles the breaks
    that are uncertain."""
    ends, at = [], 0
    while at < len(text):
        piece = _CODEX_PIECE.match(text, at).end()
        sure = {found.start() for found in _CODEX_BREAK.finditer(text, at, piece)}
        ends += sorted(end for end in sure.union(end for end in seen if end < piece and _CODEX_MAYBE.search(text[end - 1:end + 1]))
                       if end > at)
        at = len(text) - len(text[piece:].lstrip(" "))
        ends.append(at)
    if text.endswith("-"):      # such a line loses its last break that isn't behind a "-"
        lost = next((end for end in reversed(ends[:-1]) if text[end - 1] != "-"), None)
        ends = [end for end in ends if end != lost]
    rows, row, taken, start = [], "", 0, 0
    for end in ends:
        part, start = text[start:end], end
        while part:
            used = cut = 0      # of the word, what fits into an empty row
            word = len(part.rstrip(" "))
            while cut < word and used + _columns(part[cut]) <= room:
                used, cut = used + _columns(part[cut]), cut + 1
            if word and not cut:        # a letter wider than the row
                used, cut = _columns(part[0]), 1
            if row and taken + used > room:
                rows, row, taken = rows + [row], "", 0
            piece = part if cut == word else part[:cut]
            row, taken, part = row + piece, taken + _columns(piece), part[len(piece):]
    return [row.rstrip(" ") for row in rows + [row]]


def _columns(text: str) -> int:
    # An accent that is a letter of its own stands on the letter before it.
    return sum(0 if unicodedata.category(ch) == "Mn" else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _box_rows(shown, at: int, adapter) -> Optional[int]:
    """The row after the last one that belongs to the input box opened by the prompt row `at`; None when no whole box is
    seen: Claude Code's stands between two rules, Codex's too or else above its own footer."""
    if _prompt_glyph(shown[at], adapter, allow_indent=False) is None:
        return None
    if at > 0 and shown[at - 1].startswith("\u2500\u2500"):
        return next((i for i in range(at + 1, len(shown)) if shown[i].startswith("\u2500\u2500")), None)
    if not adapter.composer_requires_single_line:
        return None
    def footer(row):
        return adapter.idle_ready.search(row) or box_hint_row(row)
    end = next((i for i in range(at + 1, len(shown)) if not shown[i] or footer(shown[i])), len(shown))
    menu = _CODEX_CHOICE.match(shown[at]) and any(_NUMBERED_ROW.match(row) for row in shown[at + 1:end])
    return end if not menu and footer(next((row for row in shown[end:] if row), "")) else None


def typed_below(capture: str, adapter) -> bool:
    """Whether something typed stands in the input box below its first row, which may itself be empty."""
    rows = capture.split("\n")
    at = prompt_index(rows, adapter)
    try:
        cells = [[(ch, style.hint) for ch, style in row] for row in styled_cells(capture)]
    except ValueError:      # a code no terminal writes
        return False
    if at is None:
        return False
    shown = ["".join(ch for ch, _hint in row).rstrip() for row in cells]
    end = _box_rows(shown, at, adapter)
    ruled = at > 0 and shown[at - 1].startswith("\u2500\u2500")
    if adapter.composer_requires_single_line and not ruled and shown[at].strip() == _prompt_glyph(rows[at], adapter):
        # An empty Codex box shows its hint. Without it a draft starts with empty rows; only the last block can be the footer.
        last = max((i for i in range(at + 1, len(shown)) if shown[i]), default=at)
        end = next((i + 1 for i in range(last, at, -1) if not shown[i]), at + 1)
        if last > at and not (adapter.idle_ready.search(shown[end]) or _BOX_NOTE_IN.search(shown[end])):
            end = last + 1
    return end is not None and any(ch.strip() and not hint for row in cells[at + 1:end] for ch, hint in row)


def joined(capture: str, adapter, line: str, width: int = 0) -> tuple:
    """(`capture` with the rows a program wrapped `line` onto put back into its prompt row, how many rows went into it, how
    many rows below it the cursor may stand). Both programs wrap between words, indent the next row by two and cut a long
    word at their edge; the blanks at a break are gone. Only `line` can say what stood there. So every row of a whole box
    must be one of its pieces, and each break one the program itself makes there: anything else is left as it is."""
    asis, rows = (capture, 0, 0), capture.split("\n")
    at = prompt_index(rows, adapter)
    if at is None or not line or 0 < width < 5:
        return asis
    try:
        cells = [[(ch, style.hint) for ch, style in row] for row in styled_cells(capture)]
    except ValueError:      # a code no terminal writes
        return asis
    shown = ["".join(ch for ch, _hint in row).rstrip() for row in cells]
    end, glyph = _box_rows(shown, at, adapter), _prompt_glyph(rows[at], adapter)
    if end is None:
        return asis
    block, codex = shown[at:end], adapter.composer_requires_single_line
    full = width - (1 if codex else 2)
    while len(block) > 1 and not block[-1]:
        block.pop()
    under = at + len(block)
    spare = width > 0 and _columns(block[-1]) + 1 >= full and not shown[under]
    if under == end:        # no frame: a single blank row is the gap above Codex's footer, not the cursor's own row
        spare = spare and shown[under + 1:under + 2] == [""]
    if under + spare < end:
        block.append("")        # rows somebody opened below the text
    cells[at] = _behind_glyph(cells[at], glyph)
    hinted = [any(hint for ch, hint in row if ch.strip()) for row in cells[at:at + len(block)]]
    held = "".join(ch for ch, _hint in cells[at]).rstrip()
    whole, drawn, starts = held, [held], []
    lead = 0        # Claude Code starts a row with the blank behind an exactly full one, and does not show it
    for i, row in enumerate(block[1:], 1):
        rest = line[len(held):].lstrip(" ") if line.startswith(held) else ""
        gap, body = len(line) - len(held) - len(rest), row[2:]
        if codex:       # its row may begin with a blank; the comparison below sees it
            body = body.lstrip(" ")
        if not rest and held.startswith(line):
            if not (body and all(hint for ch, hint in cells[at + i] if ch.strip())):
                held += " \u23ce " + body      # somebody's row below ours
            continue
        word, room = _columns(rest.split(" ")[0]), full - lead - _columns(block[i - 1]) - gap
        # Claude Code may move a word down that would have ended at the very edge; one longer than a row only to save a cut.
        fits = word < room or word > full - 2 and gap and (word - room - 1) // (full - 2) < (word - 1) // (full - 2)
        # Elsewhere a word is cut only where the row is full.
        early = not gap and _columns(block[i - 1] + rest[:1]) <= full - lead
        if (hinted[i - 1] or hinted[i] or width <= 0 or not codex and (fits or early) or not (rest and body and row.startswith("  "))
                or not (rest.startswith(body) or body.startswith(rest))):
            return asis
        held += " " * gap + body
        whole, drawn, starts = held, drawn + [row[2:]], starts + [len(held) - len(body)]
        lead = int(not codex and gap > 0 and _columns(block[i - 1]) + lead == full)
    if codex and starts and drawn != _codex_rows(whole, full - 2, starts):
        return asis
    taken = len(block) - 1
    if taken or spare:
        rows = self_contained(capture).split("\n")
    if taken:
        rows[at:at + taken + 1] = [rows[at][:rows[at].find(glyph) + len(glyph)] + "\x1b[0m " + held]
    if spare:       # the cursor's own row, which a full one is given
        del rows[at + 1]
    return "\n".join(rows), taken, taken + spare


def holds_only(capture: str, adapter, line: str, cursor_row: int) -> bool:
    """Whether the input box holds nothing but `line`, or what came through of it: a beginning, or at least half of its
    letters, in their order, however it is wrapped. The cursor must stand in it, so that a key acts on this text."""
    rows = capture.split("\n")
    at = prompt_index(rows, adapter)
    shown = [_SGR.sub("", row).rstrip() for row in rows]
    end = None if at is None else _box_rows(shown, at, adapter)
    if end is None or not at <= cursor_row <= end:
        return False
    first = shown[at].split(_prompt_glyph(rows[at], adapter), 1)[1]
    if not first.strip():       # a typed line starts in the first row: below an empty one stands a person's draft
        return False
    held = first + "".join(shown[at + 1:end])
    held, whole = "".join(held.split()), "".join(line.split())
    if not held or whole.startswith(held):
        return bool(held)
    letters = iter(whole)
    return len(held) * 2 >= len(whole) and all(ch in letters for ch in held)


def after_prompt(capture: str, adapter, width: int = 0) -> str:
    """Everything BELOW the current prompt line, colour stripped -- a fingerprint of the
    rest of the pane. A prompt line matching a staged payload is not proof the composer
    is still live: it can be a stale line from before a gate appeared beneath it. Callers
    doing a delayed re-check (tmux-send-line.sh's Codex path) must also require this be
    unchanged, not just the prompt text. "" when no prompt line was found at all."""
    lines_ = capture.splitlines()
    last_i = prompt_index(lines_, adapter)
    if last_i is None:
        return ""
    end = last_i
    if width > 0:
        # A wrapped composer continues onto rows with no glyph; they are input, not content
        # below it, so the fingerprint must start after the last continuation row.
        prev_full = len(_SGR.sub("", lines_[last_i])) >= width
        for j in range(last_i + 1, len(lines_)):
            if not prev_full:
                break
            plain = _SGR.sub("", lines_[j])
            if _prompt_glyph(lines_[j], adapter) is not None:
                break
            end = j
            prev_full = len(plain) >= width
    return "\n".join(_SGR.sub("", x).strip() for x in lines_[end + 1:])


#: A pane-border/rule row (box-drawing chars only) -- never legitimate composer text.
BORDER_LINE = re.compile(r"^[\s─-╿]+$")
# The CLI's hint in an EMPTY composer (`❯ Try "refactor <filepath>"`); it vanishes
# on the first typed character, so it is never a draft. Plain capture loses its dimming.
COMPOSER_PLACEHOLDER = re.compile(
    r'^\s*❯\s*(?:Try "[^"\n]*"|Press up to edit queued messages)\s*$')
# A single hint line the CLI prints below its own idle footer; only the fixed
# "Tip:" lead-in is matched, since the tip text itself rotates release to release.
TIP_ROW = re.compile(r"Tip:\s")


# Codex's box rule runs from column 0; a rule typed in the box is indented under the glyph.
_BOX_RULE = re.compile(r"^─+$")
_BOX_NOTE = (r"(?:tab to queue(?: message)?|← for agents|\? for shortcuts|esc (?:twice )?to interrupt"
             r"|⚠ \d+ warnings?(?: · f2 to view)?|\d+% context left)")
#: The row Codex draws under its model footer, whole: key hints and status notes, nothing else.
_BOX_HINT_ROW = re.compile(rf"^\s*{_BOX_NOTE}(?:\s+(?:· )?{_BOX_NOTE})*\s*$")
_BOX_NOTE_IN = re.compile(rf"^\s*{_BOX_NOTE}|\(⇧tab to cycle\)")
_BOX_WRAPPED = re.compile(r"^(?:\x1b\[[0-9;]*m)*  \x1b\[38;[0-9;:]+m\S")


def box_hint_row(row: str) -> bool:
    """Whether `row` (no colour) is wholly the hint row Codex draws under its box's footer."""
    return bool(_BOX_HINT_ROW.match(row))


def _box_footer(rows, width: int, adapter) -> bool:
    """`rows` (styled, none blank) are what Codex draws under its box: the model footer, then at
    most its hint row or the footer's own wrapped tail (in a footer colour, its first word too
    long for the row above). Any other row is not a frame this can vouch for."""
    plain = [_SGR.sub("", row).rstrip() for row in rows]
    if not plain or len(plain) > 2 or not adapter.idle_ready.search(plain[0]):
        return False
    if len(plain) == 1 or _BOX_HINT_ROW.match(plain[1]):
        return True
    return bool(_BOX_WRAPPED.match(rows[1])) and len(plain[0]) + 1 + len(plain[1].split()[0]) > width


def _boxed_rows(rows, start: int, adapter) -> Optional[list]:
    """The input rows of the box the prompt row `start` opens, between its two equal rules and
    over the idle footer; None when the prompt row is not in such a box."""
    plain = [_SGR.sub("", row).rstrip() for row in rows]
    if start == 0 or not _BOX_RULE.match(plain[start - 1]):
        return None
    end = next((i for i in range(start + 1, len(plain)) if plain[i] == plain[start - 1]), None)
    if end is None:
        return None
    below = [row for row, text in zip(rows[end + 1:], plain[end + 1:]) if text]
    return rows[start:end] if _box_footer(below, len(plain[end]), adapter) else None


def composer_text(capture: str, adapter=CLAUDE_COMPOSER) -> Optional[str]:
    """The composer's full typed content, dewrapped, or None with no <glyph> line
    at all; "" for an empty composer. The ONE parser for task-notifier.sh's
    EXACT-equality staging checks -- core-input-watch.py's `_composer_text`
    aliases this rather than re-deriving it.

    Single-line adapters require a visible footer and preserve all typed bytes.
    From the bottommost prompt line to the end of the capture. Below an editable
    composer the CLI renders its own frame -- box rule(s), at most one idle-footer
    row, at most one hint/tip row -- so the strip removes exactly those, once each,
    from the back. It never re-classifies an interior row: an owner's own typed
    line that happens to read one of those rows' words survives, because only the
    LAST matching row of each kind is ever popped, and never a second time. The cut
    at the closing rule follows the same rule: the LAST rule row, never an interior one.
    """
    capture = self_contained(capture)
    if adapter.composer_requires_single_line:
        rows = capture.split("\n")
        start = prompt_index(rows, adapter, allow_indent=False)
        if start is None:
            return None
        block = _boxed_rows(rows, start, adapter)
        if block is None:
            footer = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].strip()), start)
            if footer <= start or not adapter.idle_ready.search(_SGR.sub("", rows[footer])):
                return None
            block = rows[start:footer]
            if len(block) > 1 and _SGR.sub("", block[-1]) == "":
                block.pop()
        if len(block) != 1:
            return None
        glyph = _prompt_glyph(block[0], adapter)
        raw = block[0][block[0].find(glyph) + len(glyph):]
        typed, hint = _typed(_behind_glyph(styled_cells(block[0])[0], glyph))
        if hint and typed in ("", " ", "\u00a0"):
            return ""
        raw = re.sub(rf"^(?:{_SGR.pattern})+|(?:{_SGR.pattern})+$", "", raw)
        text = raw[1:] if raw[:1] in (" ", "\u00a0") else raw
        return None if re.search(r"[\x00-\x1f\x7f]", text) else text
    lines = [ln for ln in capture.splitlines() if ln.strip()]
    start = prompt_index(lines, adapter)
    if start is None:
        return None
    block = lines[start:]
    # The CLI boxes the composer: everything past its closing rule is frame (footer, tip,
    # "⧉ <artifact>" strip). The LAST rule is the closing one; an interior rule is typed text.
    for i in range(len(block) - 1, 0, -1):
        if BORDER_LINE.match(block[i]):
            block = block[:i]
            break

    def _pop_borders():
        while len(block) > 1 and BORDER_LINE.match(block[-1]):
            block.pop()

    _pop_borders()
    # A tip row renders below the idle-footer row, so it is popped first --
    # else the idle-footer check below never reaches its own trailing row.
    if len(block) > 1 and TIP_ROW.search(block[-1]):
        block.pop()
    _pop_borders()
    if len(block) > 1 and adapter.idle_ready.search(block[-1]):
        block.pop()
    _pop_borders()
    if not block or (len(block) == 1 and COMPOSER_PLACEHOLDER.match(block[0])):
        return ""
    return "".join([prompt_line(block[0], adapter).text, *_rows_below(styled_cells("\n".join(block)))])


def composer_frame_visible(capture: str, adapter=CLAUDE_COMPOSER) -> Optional[bool]:
    """Whether the CLI's frame below the composer (its closing rule, the idle footer) is
    on screen; None with no <glyph> line. False = the box is cut by the screen bottom, so
    its last rows are unseen and no capture can show where the typed text ends."""
    lines = [ln for ln in capture.splitlines() if ln.strip()]
    start = prompt_index(lines, adapter)
    if start is None:
        return None
    for row in lines[start + 1:]:
        if BORDER_LINE.match(row) or adapter.idle_ready.search(row):
            return True
    return False


def frame_plain(capture: Optional[str], adapter=CLAUDE_COMPOSER) -> str:
    """A styled capture (`capture-pane -e`) as composer_text reads one: styling kept on prompt
    rows, where it tells a hint from typed text, and dropped from every other row, where a
    coloured rule or footer would otherwise read as typed text. The rows a hint wraps onto lose it."""
    rows = self_contained(capture or "").split("\n")
    plain = [_SGR.sub("", raw) for raw in rows]
    at = prompt_index(rows, adapter)
    at = len(rows) if at is None else at
    end = next((i for i in range(at + 1, len(rows)) if BORDER_LINE.match(plain[i]) or TIP_ROW.search(plain[i])
                or adapter.idle_ready.search(plain[i])), len(rows))
    plain[at + 1:end] = _rows_below(styled_cells("\n".join(rows[at:end])))
    return "\n".join(raw + "\x1b[0m" * (styled_cells(raw + " ")[0][-1][1] != Style()) if _prompt_glyph(raw, adapter) is not None else plain[i]
                     for i, raw in enumerate(rows))


def composer_boxed(capture: Optional[str], adapter=CLAUDE_COMPOSER) -> bool:
    """The last prompt row sits inside its frame: a rule on the row right above it and a rule
    somewhere below. composer_text alone reads a bare prompt row as an empty box; a caller
    that types on "empty" asks this too, so a box scrolled or cut out of its frame, or a
    dialog's caret row, is never typed into."""
    lines = [ln for ln in frame_plain(capture, adapter).splitlines() if ln.strip()]
    start = prompt_index(lines, adapter)
    if start is None or start == 0 or not BORDER_LINE.match(lines[start - 1]):
        return False
    return any(BORDER_LINE.match(row) for row in lines[start + 1:])


_CODEX_CHOICE = re.compile(r"[›»]\s*\d+\.\s")


def box_text(capture: str) -> Optional[str]:
    """What is typed in the input box of Claude Code or Codex, from a styled capture and without being told
    which: '' when empty, None when neither box is on screen (a dialog, another program). In shell mode it
    starts with the `!` that replaces the glyph, so an empty shell-mode box is not ''."""
    raw = [ln for ln in self_contained(capture).splitlines() if _SGR.sub("", ln).strip()]
    plain = [_SGR.sub("", ln) for ln in raw]
    rules = [i for i, ln in enumerate(plain) if ln.startswith("──")]
    rows = raw[rules[-2] + 1:rules[-1]] if len(rules) > 1 else []
    if not rows or _SGR.sub("", rows[0])[:1] not in ("❯", "!"):
        # Codex: everything below its prompt row is indented, a footer last. A working one's footer varies,
        # and without the model row a numbered prompt row is a dialog's.
        start = max((i for i, ln in enumerate(plain) if not ln.startswith("  ")), default=len(plain))
        if (start >= len(plain) - 1 or plain[start][0] not in "›»!"
                or (_CODEX_CHOICE.match(plain[start]) and not CODEX_IDLE.search(plain[-1]))):
            return None
        rows = raw[start:-1]
    glyph = _SGR.sub("", rows[0])[0]
    cells = styled_cells("\n".join(rows))
    first = _typed(_behind_glyph(cells[0], glyph))[0]
    return ("!" if glyph == "!" else "") + "".join([first, *_rows_below(cells)]).strip()


_NUMBERED_ROW = re.compile(r"^\s*(?:❯\s*)?\d+\.\s")
_CARET_ROW = re.compile(r"^\s*❯\s*\d+\.\s")
# The CLI limit menu's own rows: its first option, and one of the others it always offers with it.
LIMIT_MENU_STOP = re.compile(r"^\s*(?:❯\s*)?1\.\s+Stop and wait for (?:the |your )?(?:session |usage |weekly )?"
                             r"limit to reset\s*$", re.I)
LIMIT_MENU_MORE = re.compile(r"^\s*(?:❯\s*)?\d\.\s+(?:(?:Switch to|Add funds to continue with) (?:extra usage|usage "
                             r"credits)|Wait here, then continue automatically\b)", re.I)


def limit_menu(text: str) -> bool:
    """Whether Claude Code's own usage-limit menu is the live dialog on a plain capture: the last run of
    numbered rows has the caret on one, the menu's first option and one of the others it always offers
    with it. Words that only read like the menu (a reply, a quoted message) have no such run."""
    lines = (text or "").splitlines()
    end = max((i for i, ln in enumerate(lines) if _NUMBERED_ROW.match(ln)), default=None)
    if end is None:
        return False
    start = end
    while start > 0 and _NUMBERED_ROW.match(lines[start - 1]):
        start -= 1
    menu = lines[start:end + 1]
    return (any(_CARET_ROW.match(ln) for ln in menu) and any(LIMIT_MENU_STOP.match(ln) for ln in menu)
            and any(LIMIT_MENU_MORE.match(ln) for ln in menu))
