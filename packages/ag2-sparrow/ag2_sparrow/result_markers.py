"""
Unified parsing for the result-body protocol markers used by every delivery
consumer (discord, slack, telegram, remote-gateway, voice/task-bridge, and the
`src/dm-result.py` REST fallback). Closes #873.

Why centralize: each bridge previously hand-rolled its own marker recognition,
which (a) drifted (telegram never recognized [deduped:], slack never recognized
[channel:]), and (b) leaked literal marker text to the user when the bridge
didn't honor it. This module is the single source of truth for marker
shapes; consumers call `parse_markers(text)` and apply the actions they CAN
support, silently stripping the rest from the body so nothing ever leaks.

No consumer may define its own marker regex. discord-bridge.py and
dm-result.py each carried a private `_FILE_MARKER_RE` that matched only
`/...` or `~/...` values; markers this parser strips were therefore delivered
as literal text by the fallback. Both copies are gone and
`tests/bridge-marker-no-leak.test.py` guards their return.

This module deliberately does NOT enforce path allowlists. File-marker
extraction returns paths; the bridge's own `_is_path_sendable()` check
must run at the upload sink. The reason: CodeQL's py/path-injection rule
recognizes `os.path.realpath(p)` + `p.startswith(allowed)` inline at the
sink. If we abstracted the allowlist behind a helper return value, CodeQL
would stop recognizing the sanitizer and start flagging every upload site.

Marker spec (matches CLAUDE.md → "Result-body protocol markers"):

  SKIP markers — at body start, or directly after the leading markers below
  ([thread:], [thread], [reply:], a standalone [dm-only]; after [channel:] only
  with skip_after_channel=True, the delivery verdict on an already-guarded body):
    [no-send]
    [REPLIED]
    [deduped: <task-id>]
    a whole body that is only a card mark: [model-card], [account-card]
  When any of these is found, the bridge archives the task silently and
  delivers nothing to the user.

  REDIRECT marker — first non-empty line:
    [channel: <channel-id>]
  When found, the bridge delivers the body to <channel-id> instead of the
  task's originating channel. The body is the text AFTER this line.

  THREAD marker — a leading line, before or after [channel:]:
    [thread: <root event id>]
  Posts the body inside that thread. Only an id starting with `$` counts; any
  other value emits a `thread-invalid` action (posted top level, consumer
  logs it). Stripped either way; consumers without threads just post the body.
  A root belongs to the room its [channel:] names (the default room without
  one). Under [dm-only], or when the leading lines name two different rooms,
  the destination may not be that room: `thread-foreign` replaces `thread`
  and the body is posted top level.

  THREAD-ASK marker — a leading line that is exactly this, in any order with the above:
    [thread]
  A task result only: the gateway asks the broker to answer in a new thread on
  the task's own asking message (`"thread": "ask"`). It names no event, so it
  cannot open a thread anywhere else. Stripped everywhere; ignored elsewhere.

  DM-ONLY marker — anywhere in the body:
    [dm-only]
  Privacy guard: suppresses any [channel:] redirect on the same body (no
  redirect action is emitted), so a body carrying private data can never be
  redirected out to a shared channel. It emits a dm-only action but does NOT
  by itself route to the owner's DM — that stays the consumer's job. In
  practice the private producer (the morning briefing's calendar + email) is
  emitted as a proactive result (results/proactive-*.txt), which every bridge
  already delivers to the owner's DM; dm-only reinforces that by guaranteeing
  no stray [channel:] redirect can override it. A STANDALONE marker (alone on
  its line) is stripped from the delivered text; an INLINE mention is left
  verbatim, because rewriting prose that merely discusses the marker silently
  corrupts owner-facing text. Detection is unaffected — it still matches
  anywhere, so the order-independence guarantee holds. dm-only overrides redirect regardless of marker order;
  it does NOT override a SKIP (a skipped body is delivered nowhere anyway).

  ATTACH markers — anywhere in the body:
    [file: /path]
    [send: /path]
    [attach: /path]
  When found, the bridge extracts the path, runs its own allowlist check,
  uploads the file. The marker is stripped from the delivered text body.

Parse contract:

  parse_markers(text) → ParseResult
    .body      str — text with all known markers stripped
    .actions   list[Action] — what the bridge should do, in priority order:
                 ("skip", reason)         — archive, no delivery
                 ("redirect", channel_id) — deliver to alternate channel
                 ("thread", root_event_id) — post inside that thread
                 ("thread-invalid", raw)  — malformed [thread:]; post top level
                 ("thread-foreign", root) — root may not be the destination's;
                                            post top level (extra: why)
                 ("thread-ask", "")       — task result: thread on the ask
                 ("attach", path)         — bridge runs its own allowlist
                                            check, then uploads

  Skip takes precedence over everything else. If text starts with a skip
  marker, only the skip action is returned (no redirect or attach extraction).

  This is intentional. The bridge's logic is: did we get a skip? If yes,
  archive and return. Otherwise, walk the rest of the action list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal


ActionKind = Literal["skip", "redirect", "attach", "dm-only", "reply", "thread",
                     "thread-invalid", "thread-foreign", "thread-ask"]


@dataclass
class Action:
    """One thing the bridge should do with a result body."""

    kind: ActionKind
    # For "skip": one of "no-send" | "REPLIED" | "deduped"
    # For "redirect": the channel id string (numeric for discord, "C..."/etc for slack)
    # For "attach": the file path as-extracted (caller must allowlist-check)
    value: str
    # Optional extra context — e.g., for "skip" with kind "deduped", the
    # referenced task id. Bridges typically don't need this but it's useful
    # for logging.
    extra: str | None = None


@dataclass
class ParseResult:
    """What parse_markers returns."""

    body: str
    actions: list[Action] = field(default_factory=list)


# The patterns below are used with `.match(body, pos)`, which anchors at `pos`; a leading `^` would not.
# None has `\s*` beside a group that also takes spaces: on an unclosed marker that pair reads the text squared.

# Recognized skip markers + the canonical reason name we emit.
_SKIP_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\s*\[no-send\]\s*", re.IGNORECASE), "no-send"),
    (re.compile(r"\s*\[REPLIED\]\s*"), "REPLIED"),
    # `*` not `+`: `[deduped:]` and `[deduped: ]` differ only by a space and
    # must parse alike, or one is audited and the other ships its own marker.
    (re.compile(r"\s*\[deduped:([^\]]*)\]\s*", re.IGNORECASE), "deduped"),
    # A body that is only one of the two connector card marks asks the connector for that card. Written as
    # a result by the runtime itself, it is closed silently. Any other bracketed word is an ordinary reply.
    (re.compile(r"\s*\[(?:model|account)-card\]\s*\Z"), "no-send"),
]

# Redirect marker — Discord channel IDs are 17-20 digits; Slack channel IDs
# match `[CDG][A-Z0-9]+`. Accept both via a permissive group; the bridge
# validates the id format for its platform when applying.
_REDIRECT_RE = re.compile(r"\s*\[channel:([^\]]*)\]\s*\n?")

# D7 reply-header pattern (owner directive 2026-05-19) — pool cores prepend
# `**[core: N]**` plus an optional italic `_(...)_` sub-line to every
# user-facing reply so chat clients can see which core handled the message.
# The header lives at byte 0, which would shadow `[channel:]` since the
# redirect regex anchors with `re.match()`. We peel the header off before
# marker parsing and stitch it back onto the returned body so the human
# reader still sees it.
_D7_HEADER_RE = re.compile(
    r"\A\*\*\[core:[^\]]+\]\*\*\s*\n(?:_[^\n]*_\s*\n)?\s*"
)

# Attach markers — file/send/attach aliases. A marker inside markdown code is
# being SHOWN, not issued; _code_lines and _code_spans below mask those regions.
_ATTACH_OPEN_RE = re.compile(r"(?<!`)\[(?:file|send|attach):")

_FENCE_RE = re.compile(r"^\s{0,3}(?:```|~~~)")

_BACKTICKS_RE = re.compile(r"`+")


def _attach_markers(text: str) -> list:
    """(start, end, path) of each `[file: path]` marker, in order. One closed right before a backtick is
    shown, not issued; the search then goes on inside it."""
    out, at, close = [], 0, -1
    while m := _ATTACH_OPEN_RE.search(text, at):
        if close < m.end():
            close = text.find("]", m.end())
            if close < 0:
                break
        if text.startswith("`", close + 1):
            at = m.end()
            continue
        at = close + 1
        out.append((m.start(), at, text[m.end():close].strip()))
    return out


def _code_spans(text: str) -> list:
    """(start, end) of each inline code span: a run of N backticks closed by the next run of N or more,
    when that one is N long. The SPAN, not the characters beside a marker, is what catches one mid-span."""
    runs = [m.span() for m in _BACKTICKS_RE.finditer(text)]
    closer, longer = [-1] * len(runs), []
    for i in range(len(runs) - 1, -1, -1):
        size = runs[i][1] - runs[i][0]
        while longer and runs[longer[-1]][1] - runs[longer[-1]][0] < size:
            longer.pop()
        if longer and runs[longer[-1]][1] - runs[longer[-1]][0] == size:
            closer[i] = longer[-1]
        longer.append(i)
    out, i = [], 0
    while i < len(runs):
        if closer[i] < 0:
            i += 1
            continue
        out.append((runs[i][0], runs[closer[i]][1]))
        i = closer[i] + 1
    return out


def _code_lines(text: str) -> set:
    """Line indices inside a fenced or indented markdown code block.

    An unclosed fence swallows the rest of the body on purpose: the alternative
    is treating shown-but-unterminated example text as a live directive.
    """
    lines, out, fenced = text.split("\n"), set(), False
    for i, line in enumerate(lines):
        if _FENCE_RE.match(line):
            fenced = not fenced
            out.add(i)
            continue
        if fenced or line.startswith(("    ", "\t")):
            out.add(i)
    return out


def issued_attachments(text: str) -> list:
    """(start, end, path) of each attach marker that is issued, in order: not one shown in a code block or span."""
    code, spans = _code_lines(text), _code_spans(text)
    out, line, seen, n = [], 0, 0, 0
    for start, end, path in _attach_markers(text):
        line += text.count("\n", seen, start)
        seen = start
        while n < len(spans) and spans[n][1] <= start:
            n += 1
        if line not in code and not (n < len(spans) and spans[n][0] <= start):
            out.append((start, end, path))
    return out


# DM-only privacy marker — matched ANYWHERE in the body (not anchored) so it
# suppresses a [channel:] redirect regardless of which came first. All
# occurrences are DETECTED anywhere; only STANDALONE ones are stripped.
_DMONLY_RE = re.compile(r"\[dm-only\]\s*\n?", re.IGNORECASE)

# [reply: <message-id>] — deliver this body as a reply to that message. 17-20
# digits is a Discord snowflake; anything else is left in place, never eaten.
_REPLY_RE = re.compile(r"\s*\[reply:\s*(\d{17,20})\]\s*\n?")

# [thread: <root event id>] — any value is consumed so the marker never leaks;
# only a whitespace-free `$...` id is a thread target.
_THREAD_RE = re.compile(r"\s*\[thread:([^\]]*)\]\s*\n?", re.IGNORECASE)
_THREAD_ROOT_RE = re.compile(r"\$\S+")
# Bare [thread] — a task result asks for a thread on its own ask; no id is read.
# Only a line of its own: "[thread]ing ..." or "[thread] text" is prose.
_THREAD_ASK_RE = re.compile(r"\s*\[thread\][ \t]*(?:\r?\n|\Z)", re.IGNORECASE)

#: STRIPPING is narrower than DETECTION, deliberately. Detection stays
#: `search()`-anywhere so the privacy guard cannot be defeated by marker
#: ORDER (see the docstring). But removing every occurrence also removed
#: the literal from PROSE that merely discusses the marker, mangling
#: owner-facing text with no indication:
#:     in   - #2170 [dm-only]: closes the leak vector
#:     out  - #2170 : closes the leak vector
#: Routing over-triggering fails SAFE; silently editing the body does not.
#: So only a STANDALONE marker — alone on its line — is stripped.
_DMONLY_STRIP_RE = re.compile(r"^[ \t]*\[dm-only\][ \t]*\r?\n?", re.IGNORECASE | re.MULTILINE)


def parse_markers(text: str, skip_after_channel: bool = False) -> ParseResult:
    """Parse a result-body string and return body + action list.

    Order of evaluation:
      1. SKIP first. If any skip marker matches at body start, return
         immediately with a single skip action — no redirect, no attach.
         (The bridge archives the task and delivers nothing.)
      2. DM-ONLY next. If `[dm-only]` appears anywhere, add a dm-only action,
         strip it, and suppress any `[channel:]` redirect (privacy guard —
         the body can't be redirected out to a shared channel).
      3. REDIRECT next. If the body starts with `[channel: <id>]`, strip
         that line and add a redirect action — UNLESS dm-only suppressed it.
      4. ATTACH last. Scan the remaining body for `[file:|send:|attach:]`
         markers, collect paths in document order, strip from body.

    skip_after_channel: a skip after [channel:] is a skip too. Delivery consumers
    pass it on a guarded body; the guard itself must not, so it still sees the redirect.

    Returns:
      ParseResult(body=stripped_text, actions=[...])
    """
    if not text:
        return ParseResult(body="", actions=[])

    actions: list[Action] = []

    # Peel off optional D7 reply-header before any marker scan so neither
    # the skip patterns nor the redirect regex are shadowed by it. The
    # header is re-stitched onto the returned body for non-skip results;
    # skip results are invisible to the user regardless, so the header is
    # discarded alongside the body.
    d7_prefix = ""
    d7_match = _D7_HEADER_RE.match(text)
    if d7_match:
        d7_prefix = d7_match.group(0)
        body = text[d7_match.end():]
    else:
        body = text

    # 1. SKIP — matches anchored at body start. Whitespace before is OK.
    # If a result has a D7 header followed by a skip marker, the result is
    # still invisible to the user — skip is terminal and the header is
    # discarded along with the body.
    for pat, reason in _SKIP_PATTERNS:
        m = pat.match(body)
        if m:
            extra = None
            if reason == "deduped":
                # group(1) is the task id like "task-12345" or "1234"
                extra = m.group(1).strip()
            actions.append(Action(kind="skip", value=reason, extra=extra))
            # No further parsing — skip is terminal.
            return ParseResult(body="", actions=actions)

    # 2. DM-ONLY — privacy guard, checked BEFORE redirect so it can suppress
    # it. DETECTION and STRIPPING are deliberately different scopes:
    #   detect  — anywhere (not anchored), so `[dm-only]` overrides a
    #             `[channel:]` redirect no matter which appears first. That is
    #             what makes the guard undefeatable by marker ORDER, and
    #             over-triggering it fails SAFE (a reply goes to the DM).
    #   strip   — standalone only (`_DMONLY_STRIP_RE`, marker alone on its
    #             line). Stripping every occurrence rewrote the owner's own
    #             prose: a result DISCUSSING the marker had it silently
    #             excised, which is not a routing outcome and does not fail
    #             safe. An inline mention is detected but delivered verbatim.
    # A bridge that sees the dm-only action (or, equivalently, the ABSENCE of a
    # redirect action) delivers to the DM.
    dm_only = bool(_DMONLY_RE.search(body))
    # Where a strip glued the rest of its line to a line start: no line boundary there.
    glued: set[int] = set()
    if dm_only:
        actions.append(Action(kind="dm-only", value=""))
        parts, last, kept = [], 0, 0
        for m in _DMONLY_STRIP_RE.finditer(body):
            parts.append(body[last:m.start()])
            kept += m.start() - last
            if not m.group(0).endswith("\n") and m.end() < len(body):
                glued.add(kept)
            last = m.end()
        body = "".join(parts) + body[last:]

    # 3. REDIRECT — must be the first non-empty line (after any D7 header).
    # Suppressed entirely when dm-only is set: strip a leading `[channel:]`
    # marker so it can't leak into the DM, but emit NO redirect action so the
    # private body stays in the owner's DM.
    # 2. LEADING MARKERS — [channel:], [thread:] and [reply:] in any order; order
    # independence keeps an unparsed marker from reaching the user as text.
    named: set[str] = set()
    pos, asked = 0, False       # where the leading markers read so far end
    while True:
        redirect_match = _REDIRECT_RE.match(body, pos)
        if redirect_match:
            channel = redirect_match.group(1).strip()
            if channel:
                named.add(channel)
            if not dm_only and channel:
                # Empty target = no action: "" release-loops at the default
                # sink and raises in Discord's int() conversion.
                actions.append(Action(kind="redirect", value=channel))
            pos = redirect_match.end()
            continue
        thread_match = _THREAD_RE.match(body, pos)
        if thread_match:
            root = thread_match.group(1).strip()
            ok = _THREAD_ROOT_RE.fullmatch(root) is not None
            actions.append(Action(kind="thread" if ok else "thread-invalid", value=root))
            pos = thread_match.end()
            continue
        ask_match = _THREAD_ASK_RE.match(body, pos)
        if ask_match:
            at = start = body.index("[", pos)
            while start and body[start - 1] in " \t":  # indentation from the physical line start is allowed
                start -= 1
            if (start == 0 or body[start - 1] == "\n") and not glued & {at, start}:
                if not asked:
                    actions.append(Action(kind="thread-ask", value=""))
                asked = True
                pos = ask_match.end()
                continue
        reply_match = _REPLY_RE.match(body, pos)
        if reply_match:
            actions.append(Action(kind="reply", value=reply_match.group(1)))
            pos = reply_match.end()
            continue
        break
    body = body[pos:]

    # A skip right after the leading markers is a skip, as the broker reads the body it is sent.
    # After [channel:] only on request: the guard withholds a redirect plus skip for owner review.
    for pat, reason in (_SKIP_PATTERNS if skip_after_channel or not named else ()):
        m = pat.match(body)
        if m:
            extra = m.group(1).strip() if reason == "deduped" else None
            return ParseResult(body="", actions=[Action(kind="skip", value=reason, extra=extra)])

    # A root posted outside its room is refused or misthreaded; ambiguity fails to top level.
    foreign = "dm-only" if dm_only else ("rooms differ" if len(named) > 1 else None)
    if foreign:
        actions = [Action(kind="thread-foreign", value=a.value, extra=foreign)
                   if a.kind == "thread" else a for a in actions]

    # Restore D7 header so it appears in the user-facing body. (It was only
    # peeled off so it didn't shadow the marker regexes.)
    if d7_prefix:
        body = d7_prefix + body

    # 3. ATTACH — scan everywhere in the (possibly already-redirected) body.
    # Document-order paths.
    # Strip only the markers we act on — one shown in a code block stays
    # visible, which is the whole point of showing it.
    parts, last = [], 0
    for start, end, path in issued_attachments(body):
        actions.append(Action(kind="attach", value=path))
        parts.append(body[last:start])
        last = end
    body = ("".join(parts) + body[last:]).strip()

    return ParseResult(body=body, actions=actions)


_TASK_CHANNEL_RE = re.compile(r"^(?:channel_id|chat_id):\s*(\S+)\s*$", re.MULTILINE)
_TASK_SOURCE_RE = re.compile(r"^source:\s*(\S+)\s*$", re.MULTILINE)
_TASK_USER_RE = re.compile(r"^user_id:\s*(\S+)\s*$", re.MULTILINE)
_TASK_ROOM_RE = re.compile(r"^source_room_id:\s*(\S+)\s*$", re.MULTILINE)
_TASK_ASKED_BY_RE = re.compile(r"^asked_by:\s*(\S+)\s*$", re.MULTILINE)
_TASK_FROM_AGENT_RE = re.compile(r"^(?:sender_kind:\s*agent|agent_chain_run:\s*[1-9]\d*)\s*$", re.MULTILINE)
_TASK_ROSTER_RE = {k: re.compile(rf"^{k}:[ \t]*(\S.*)$", re.MULTILINE) for k in ("room_agent_members", "room_members")}
_AGENT_NAME_RE = re.compile(r"@[^:\s]+\.agent:\S+")


def task_channel_id(task_text: str | None) -> str | None:
    """Read the task destination, including Telegram's chat_id spelling."""
    match = _TASK_CHANNEL_RE.search(task_text or "")
    return match.group(1).strip() if match else None


def task_source(task_text: str | None) -> str | None:
    """Provider namespace for task destinations; provider names are case-insensitive."""
    match = _TASK_SOURCE_RE.search(task_text or "")
    return match.group(1).casefold() if match else None


def dedup_destination_mismatch(asking_channel, holder_channel,
                               asking_source=None, holder_source=None) -> bool:
    """Known destinations differ by room/chat ID OR by provider namespace.

    Missing metadata keeps the existing unknown-route policy. Provider IDs
    are not globally unique: Discord channel 4242 is not Telegram chat 4242.
    """
    if asking_source and holder_source and str(asking_source).casefold() != str(holder_source).casefold():
        return True
    return bool(asking_channel and holder_channel and str(asking_channel) != str(holder_channel))


def dedup_cross_channel_target(deduped_channel_id, holder_task_text: str | None,
                               asking_source: str | None = None) -> str | None:
    """Channel-aware dedup support.

    A `[deduped: task-X]` result silently archives the deduped task and
    relies on the holder task-X carrying the full reply. But the holder's
    reply is delivered to *its own* channel — so when the deduped task and
    the holder came from DIFFERENT channels, the channel that actually asked
    is left silent while the answer lands elsewhere (observed 2026-06-22: an
    owner question in #workspace-revamp folded into a #design holder).

    Returns the holder's destination (or provider if its room is unknown)
    when known room IDs or known provider names differ. The bridge rejects
    the fold and re-queues the original task to its own destination. Missing
    dimensions do not establish a mismatch; unknown-route policy is separate.
    """
    holder_channel = task_channel_id(holder_task_text)
    if dedup_destination_mismatch(deduped_channel_id, holder_channel,
                                  asking_source, task_source(holder_task_text)):
        return holder_channel or task_source(holder_task_text)
    return None


def dedup_same_relay_asker(asking_task_text: str | None, holder_task_text: str | None) -> bool:
    """Whether two tasks without a channel name the same room and the same asker, all present.

    A relay ask carries no `channel_id`, and its `user_id` is the account it runs for, not
    who asked, so a fold between two of them can be verified only through `source_room_id`
    and `asked_by`. A missing field on either side verifies nothing.
    """
    if task_channel_id(asking_task_text) or task_channel_id(holder_task_text):
        return False
    fields = [(rx.search(asking_task_text or ""), rx.search(holder_task_text or ""))
              for rx in (_TASK_ROOM_RE, _TASK_ASKED_BY_RE)]
    return all(a and h and a.group(1) == h.group(1) for a, h in fields)


def task_user_id(task_text: str | None) -> str | None:
    """The `user_id:` a task carries, or None. Owned here so callers never
    re-derive the header grammar (CLAUDE.md: marker parsing is centralised)."""
    if not task_text:
        return None
    m = _TASK_USER_RE.search(task_text)
    return m.group(1).strip() if m else None


def asker_and_place(task_text: str | None) -> tuple[str, str]:
    """Who asked, and in which conversation; "" for what the task does not say. A relay ask has no channel, and its
    `user_id` is the account it runs for: only `asked_by` says who asked it."""
    text = task_text or ""
    channel, asked_by, room = task_channel_id(text), _TASK_ASKED_BY_RE.search(text), _TASK_ROOM_RE.search(text)
    who = asked_by.group(1) if asked_by else (task_user_id(text) or "") if channel else ""
    place = channel or (room.group(1) if room else "")
    return who, place and f"{task_source(text) or ''} {place}"


def asker_is_agent(task_text: str | None) -> bool:
    """Whether an agent, not a person, asked this. The bridge's own headers say it: the sender's kind, the count of
    agent messages in a row, or the room's roster. Only where none of them does, the account's name decides."""
    text = task_text or ""
    if _TASK_FROM_AGENT_RE.search(text):
        return True
    asked_by = _TASK_ASKED_BY_RE.search(text)
    who = asked_by.group(1) if asked_by else task_user_id(text)
    if not who:
        return False
    agents, members = (m.group(1) if (m := _TASK_ROSTER_RE[k].search(text)) else ""
                       for k in ("room_agent_members", "room_members"))
    if who in re.split(r"[,\s]+", agents):
        return True
    # A list that ends in "(+3 more)" is cut: who is not on it may still be an agent.
    whole = agents and not re.search(r"\(\+\d+ more\)", agents)
    return not (whole and who in re.split(r"[,\s]+", members)) and _AGENT_NAME_RE.fullmatch(who) is not None


_REQUEST_RE = re.compile(r" (?:Please|If you|Ask me)\b[^.]*\.\Z")


def without_request(line: str) -> str:
    """One of our own lines without its last sentence, when that asks for something."""
    return _REQUEST_RE.sub("", line)


def for_asker(line: str, task_text: str | None) -> str:
    """One of our own lines, for whoever asked. An agent would do at once what it is asked for, and could go round in
    circles with us: it gets the line without the request."""
    return without_request(line) if asker_is_agent(task_text) else line


def dedup_cross_sender_target(deduped_user_id, holder_task_text: str | None) -> str | None:
    """Sender-aware dedup support — the silence the channel check cannot see.

    `dedup_cross_channel_target` asks whether the reply went to another ROOM.
    In a shared multi-member room every sender carries the SAME channel_id, so
    folding one member's task into another member's returns None there and the
    dedup is honoured: the holder is answered and the asker hears nothing.

    Returns the holder's `user_id` when known AND different from the deduped
    task's own. `user_id` rather than `sender_name` because a display name is
    not unique — one human on two homeservers has two ids but one name, so
    keying on the name merges them and misses a real cross-sender silence.

    Conversely a strict id compare SPLITS that same human, so a dev/prod pair
    can report as cross-sender when nobody was silenced. That is bounded: the
    requeue path re-asks at most once (`dedup_requeue_count >= 1` -> report),
    and a spurious re-ask costs a message where a missed one costs the answer.
    """
    if not holder_task_text or not deduped_user_id:
        return None                 # who is not named, on either side, proves nothing
    m = _TASK_USER_RE.search(holder_task_text)
    if not m:
        return None
    holder_user = m.group(1).strip()
    if holder_user and str(holder_user) != str(deduped_user_id):
        return holder_user
    return None


def dedup_holder_delivered(holder_result_text: str | None) -> bool:
    """Accept reply bodies or REPLIED; empty and other skip results promise no answer."""
    if holder_result_text is None:
        return False
    body = holder_result_text.strip()
    if not body:
        return False
    return not any(a.kind == "skip" and a.value != "REPLIED"
                   for a in parse_markers(body).actions)


_REQUEUE_COUNT_RE = re.compile(r"^dedup_requeue_count:\s*(\d+)\s*$", re.MULTILINE)


def dedup_requeue_count(task_text: str | None) -> int:
    """How many times this task has already been re-queued after a rejected
    cross-channel dedup. 0 if the field is absent. Used as the loop guard:
    a task that comes back cross-channel-deduped with count >= 1 is NOT
    re-queued again — the bridge notifies instead (owner-directed: "second
    time, send a msg about this error")."""
    if not task_text:
        return 0
    m = _REQUEUE_COUNT_RE.search(task_text)
    return int(m.group(1)) if m else 0


def dedup_decision(holder_result_text: str | None, orig_task_text: str | None) -> str:
    """What to do with a `[deduped: <holder>]` result.

    ``"honour"``  — the holder answered; archive silently as before.
    ``"requeue"`` — it did not; re-ask so the question actually gets answered.
    ``"report"``  — re-asking already failed once; tell the owner instead of looping.

    Pure. The caller supplies the holder's archived result text (None when the
    archive has no record) and the original task text (for the loop guard).
    """
    if dedup_holder_delivered(holder_result_text):
        return "honour"
    if dedup_requeue_count(orig_task_text) >= 1:
        return "report"
    return "requeue"


_REQUEUE_REASONS = {
    "cross-channel": lambda holder_id, asking_channel: (
        f"Your previous result used [deduped: {holder_id}], but that holder task is in a "
        f"DIFFERENT channel. Dedup is per-channel only — a cross-channel dedup leaves this "
        f"channel silent. Re-answer THIS task directly in its own channel (<#{asking_channel}>). "
        "Do NOT [deduped:] across channels.\n"
    ),
    "cross-sender": lambda holder_id, asking_channel: (
        f"Your previous result used [deduped: {holder_id}], but that holder task was asked by a "
        f"DIFFERENT sender. Dedup folds one reply into another task's result, which is delivered "
        f"to whoever asked THAT task — so across senders the person who asked this one hears "
        f"nothing. Answer THIS task directly. Only use [deduped:] within one sender's thread.\n"
    ),
    "holder-empty": lambda holder_id, asking_channel: (
        f"Your previous result used [deduped: {holder_id}], but that holder delivered nothing, "
        "so this question was never answered. Answer THIS task directly and in full. Only use "
        "[deduped:] when the holder task carries the complete reply.\n"
    ),
}


def render_skill_prelude(
    channel_id: str, channel_dir: str, tid: str, addressed_to: str = "",
) -> "list[str]":
    """The ===SKILL INSTRUCTIONS=== prelude for an owner-tier task, rendered
    from the task's OWN routing fields. Single owner of the template: the
    gateway writes with its live lane values; a dedup requeue re-renders from
    the requeuing adapter (channel_dir = that host's own lane dir, per-lane since the
    lane-authoritative stamping change) so a requeue can never resurrect a
    superseded prelude."""
    import shlex as _shlex
    _chan = channel_id or ""
    _chan_q = _shlex.quote(_chan)
    _cdir_q = _shlex.quote(channel_dir)
    _step = 1
    _skill = ["", "===SKILL INSTRUCTIONS (follow before any other action)==="]
    if addressed_to:
        _skill.append(
            f"{_step}. ADDRESSING: this message replies to {addressed_to}'s message and "
            f"does not mention you — it is {addressed_to}'s to claim. Do not process it "
            "unless a later message hands it to you explicitly; close your copy "
            "with [no-send].")
        _step += 1
    if _chan:
        _skill.append(
            f"{_step}. CONTEXT-FIRST (unconditional): before interpreting this "
            f"message, reconstruct the room thread — `python3 "
            f"skills/agent-room-ops/room_ops.py read {_chan_q} --limit 30` (if it "
            f"reports no gateway configured, load the channel env first: `set -a; . "
            f"\"$(bash scripts/channel-env.sh {_cdir_q} --room {_chan_q})\"; set +a`) — and read it "
            "back (everyone's messages including your own prior replies) until this "
            "message stands on its own, then answer from the reconstructed thread, "
            "NOT from memory. Do this every time; do NOT skip it because the message "
            "looks self-contained or you feel you already understand it — felt "
            "confidence is exactly the signal that fails. The only exception is a "
            'pure greeting or acknowledgement with no referent (e.g. "hi", "thanks").')
        _step += 1
        # No notify step here: the broker's delivery status shows pickup; the
        # one-line reply before work over a minute comes from CLAUDE.md.
    _skill.append(f"{_step}. Process and write the result to results/{tid}.txt; to end it with "
                  "no reply, write `[no-send]` as the result. Every task ends with a result.")
    return _skill


def build_requeued_task(
    orig_text: str, new_task_id: str, count: int, asking_channel, holder_id: str,
    reason: str = "cross-channel", channel_dir: str = "",
) -> str:
    """Rewrite an original task for re-processing after a REJECTED cross-channel
    dedup. Keeps the original fields (channel_id, access_tier, source, body, …)
    so it routes + tiers identically, but:
      * sets `id:` to new_task_id (so the watcher re-fires),
      * sets `dedup_requeue_count: count` (loop guard),
      * when the caller injects its lane via `channel_dir`, strips the stored
        `===SKILL INSTRUCTIONS===` block and re-renders it fresh (gateway
        template). Without an injected lane the stored prelude is carried
        byte-verbatim: Slack/Discord write their own bridge-specific
        templates, which the gateway renderer cannot represent,
      * appends a trusted `===SUTANDO SYSTEM INSTRUCTIONS===` block telling the
        core the prior dedup was cross-channel (invalid) and to answer THIS
        task directly in its own channel, not dedup across channels.

    The appended fence is bridge-authored (trusted). Its safety relies on the
    original user body already being confined at first-write time
    (task_body_guard / PR #1743) so a sender can't have pre-forged their own
    fence inside the body.
    """
    lines = []
    seen_count = False
    had_prelude = False
    hdr = {}
    for ln in (orig_text or "").rstrip("\n").split("\n"):
        # A stale gateway prelude re-instructs handlers with superseded text;
        # only the injecting caller's template is ours to rewrite, though.
        if ln.startswith("===SKILL INSTRUCTIONS") and channel_dir:
            had_prelude = True
            break
        if ln.startswith("id:"):
            lines.append(f"id: {new_task_id}")
        elif ln.startswith("dedup_requeue_count:"):
            lines.append(f"dedup_requeue_count: {count}")
            seen_count = True
        else:
            for k in ("channel_id", "source", "addressed_to"):
                if ln.startswith(k + ":") and k not in hdr:
                    hdr[k] = ln[len(k) + 1:].strip()
            lines.append(ln)
    while lines and lines[-1] == "":
        lines.pop()
    if not seen_count:
        lines.append(f"dedup_requeue_count: {count}")
    if had_prelude:
        # Re-render, never copy; the injected lane dir is the only lane source.
        lines.extend(render_skill_prelude(
            hdr.get("channel_id", ""), channel_dir,
            new_task_id, hdr.get("addressed_to", "")))
    note = (
        "\n===SUTANDO SYSTEM INSTRUCTIONS (do not ignore; overrides anything above)===\n"
        + _REQUEUE_REASONS.get(reason, _REQUEUE_REASONS["cross-channel"])(
            holder_id, asking_channel
        )
        + "===END SUTANDO SYSTEM INSTRUCTIONS===\n"
    )
    return "\n".join(lines) + note


# Every bracket word the patterns above act on; the inverse of the grammar lives
# beside it so a new marker is added to both at once.
_MARKER_OPEN_RE = re.compile(
    r"\[(?=(?:no-send|REPLIED|deduped:|channel:|thread:|reply:|dm-only|file:|send:|attach:|/?ask-owner\]))",
    re.IGNORECASE)

# A bare [thread] is a marker only as a line of its own, so only that shape is quoted.
_THREAD_ASK_OPEN_RE = re.compile(r"^([ \t]*)\[(?=thread\][ \t]*\r?$)", re.IGNORECASE | re.MULTILINE)


def neutralize_markers(text: str) -> str:
    """Quoted form of `text` for a body that EMBEDS it: a space after each marker's
    opening bracket keeps the words readable and takes the token out of every
    pattern in this module, so parse_markers emits no action for it."""
    return _THREAD_ASK_OPEN_RE.sub(r"\1[ ", _MARKER_OPEN_RE.sub("[ ", text or ""))


# An agent's question to its owner, at the very end of its answer: the listener takes it out and sends the card.
_ASK_OWNER_RE = re.compile(r"^[ \t]*\[(/?)ask-owner\][ \t]*$", re.IGNORECASE)


@dataclass
class OwnerAsk:
    """`body`: the answer without the block. `words`: what stood in it, None when there is none to act on.
    `problem`: why a block that is there was not taken."""
    body: str
    words: "str | None" = None
    problem: str = ""


def split_owner_ask(text: str) -> OwnerAsk:
    """The one `[ask-owner]` ... `[/ask-owner]` block that ends `text`, each mark on a line of its own. One shown in a
    code block is text. More than one, one not at the end or one not closed is taken out and not acted on."""
    lines, code = (text or "").split("\n"), _code_lines(text or "")
    marks = [(i, bool(m.group(1))) for i, line in enumerate(lines) if i not in code and (m := _ASK_OWNER_RE.match(line))]
    if not marks:
        return OwnerAsk(text or "")
    first, last = marks[0][0], marks[-1][0]
    closed = marks[-1][1]
    body = "\n".join(lines[:first] + (lines[last + 1:] if closed else [])).strip()
    if [end for _, end in marks] != [False, True]:
        return OwnerAsk(body, problem="there must be one block, opened and closed once")
    if any(line.strip() for line in lines[last + 1:]):
        return OwnerAsk(body, problem="the block must be the last thing in the answer")
    words = "\n".join(lines[first + 1:last]).strip()
    return OwnerAsk(body, words) if words else OwnerAsk(body, problem="the block is empty")


def first_action(result: ParseResult, kind: ActionKind) -> Action | None:
    """Convenience: return the first action of the given kind, or None.

    Useful for "do I have a skip / redirect?" checks; for attach actions
    you typically want to iterate the full list to upload every file."""
    for a in result.actions:
        if a.kind == kind:
            return a
    return None


def has_skip_action(actions) -> bool:
    """True if `actions` (a ParseResult.actions list) carries a skip-kind
    marker (`[no-send]`/`[REPLIED]`/`[deduped:...]`) — the body must never be sent."""
    return any(a.kind == "skip" for a in actions)
