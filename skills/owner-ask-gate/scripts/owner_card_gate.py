#!/usr/bin/env python3
"""The owner-card gate: a lint on the shape of a question for the owner, off until OWNER_CARD_GATE=on.

Declared as this skill's `owner_question_gate` (skills/MANIFEST.md); `scripts/ask-owner.py` calls
`refusal(question, context, card)` before it sends or records anything. With the gate on, a card
that links a pull request, or is declared a merge ask, is refused when its form breaks the workspace's
asking rules, with one line per broken rule saying what to change; any card with more buttons than
can be shown is refused; an ordinary question over the length target is sent, with a warning.

It is not a security or authority check. It reads the text the owner would see and what the sender
declared, and cannot tell whether the changes, versions or approvals are real, or who may act.
Limits and wording are this skill's manifest `config`.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

PR_URL = re.compile(r"https?://[\w.-]+/([\w.-]+/[\w.-]+)/pull/(\d+)", re.I)
# The commit id written with a link: `<link> at 1a2b3c4`, `<link>@1a2b3c4`, `<link>/commits/1a2b3c4`.
VERSION_AFTER = re.compile(r"(?:/commits/|[^\s]*\s*(?:\bat\s+|@\s*|\s))`?([0-9a-f]{7,40})\b", re.I)
MERGE_WORD = re.compile(r"\bmerg(?:e|es|ed|ing)\b", re.I)
# A file in plain text ends in a name with a letter and an extension; in backticks any one token is.
FILE = re.compile(r"^(?:[\w.~-]+/)*(?=[\w.-]*[A-Za-z])[\w-]{2,}(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,4}$")
TICKED = re.compile(r"`([^`\s]+)`")
# Scripts written without spaces between words: Thai, Lao, Myanmar, Khmer, kana, Han.
UNSPACED = re.compile("[฀-໿က-႟ក-៿぀-ヿ㐀-䶿一-鿿豈-﫿]+")
UNSPACED_PER_WORD = 2
UNCHECKED = ("This checks the card's shape only. Still yours: whether the owner needs to be asked at all, "
             "that nobody has asked already, and that what the card says is true.")


def _config(key: str) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, manifest=MANIFEST)


def _number(key: str) -> int:
    return int(_config(key))


def _plain(text) -> str:
    return " ".join(str(text or "").replace("’", "'").split()).casefold()


def word_count(text: str) -> int:
    """Words in any script: space-separated tokens that hold a letter or digit, plus one word per
    UNSPACED_PER_WORD characters of a script written without spaces."""
    unspaced = sum(-(-len(run) // UNSPACED_PER_WORD) for run in UNSPACED.findall(text or ""))
    return unspaced + sum(1 for t in UNSPACED.sub(" ", text or "").split() if re.search(r"\w", t))


def card_text(card: dict) -> str:
    """Everything the owner would read: question, context, reason, each choice, and the card's fields."""
    parts = [card.get("question"), card.get("changes"), card.get("context"), card.get("reason"), card.get("default"),
             card.get("users_get_it"), card.get("work_together")]
    for label, what in card.get("options") or ():
        parts += [label, what]
    return "\n".join(str(p) for p in parts if p)


def pull_requests(text: str) -> dict:
    """Each pull request the text links, as owner/name#N, with whether some link to it carries a commit id."""
    found: dict = {}
    for m in PR_URL.finditer(text or ""):
        key = f"{m.group(1).casefold()}#{m.group(2)}"
        v = VERSION_AFTER.match(text, m.end())
        versioned = bool(v and re.search(r"\d", v.group(1)) and re.search(r"[a-f]", v.group(1), re.I))
        found[key] = found.get(key, False) or versioned
    return found


def is_merge_ask(card: dict, prs) -> bool:
    """What --kind says; without it, a card that links a pull request and whose question says merge."""
    kind = (card.get("kind") or "").strip()
    if kind:
        return kind == "merge"
    return bool(prs) and bool(MERGE_WORD.search(card.get("question") or ""))


def buttons(card: dict) -> int:
    labels = [str(label).strip() for label, _ in card.get("options") or () if str(label).strip()]
    if (card.get("default") or "").strip():
        return 1 + sum(1 for label in labels if label.casefold() != "approve")
    return len(labels)


def _changed_pattern(prefix: str):
    name = re.escape(prefix.replace("*", "").strip().rstrip(":：").strip())
    return re.compile(rf"^\s*(?:[-*•]\s+)?\**\s*{name}\s*\**\s*[:：]\s*\**\s*(.*)$", re.I)


def names_a_file(lines) -> bool:
    text = " ".join(lines)
    if any("://" not in t for t in TICKED.findall(text)):
        return True
    return any(FILE.match(t.strip("*'\"()[]<>,;:.!?")) for t in text.split() if "://" not in t)


def changed_problem(card: dict, prefix: str) -> str:
    """Why the context's what-was-changed block fails, or "": it leads, says something, names a file."""
    label = prefix.replace("*", "").strip()
    pattern = _changed_pattern(prefix)
    every = [x.strip() for x in (card.get("context") or "").strip().splitlines()]
    block = every[:every.index("")] if "" in every else every
    lines = [x for x in every if x]
    found = [(i, m.group(1)) for i, m in ((i, pattern.match(x)) for i, x in enumerate(lines)) if m]
    if not found:
        return (f"no line says what was changed: start --context with a line `{label} …` that says in "
                "plain words what was added, edited or removed, and in which part")
    at, said = found[0]
    if at != 0:
        return f"the `{label}` line comes after other details: make it the first line of --context"
    if not re.search(r"\w", said):
        return f"the `{label}` line says nothing: say what was added, edited or removed, and in which part"
    if not names_a_file(block):
        return (f"no file is named under `{label}`: name the main files changed, one line each, with "
                "what was edited in each (tests and docs may share a line), before any blank line")
    return ""


def approve_matches(default, sentence: str) -> bool:
    """The Approve text starts with the required sentence, then ends, runs on with ", and …", or
    goes on to another sentence; words before it, or a different continuation, do not match."""
    def norm(text):
        return _plain(text).replace("pull request's", "pr's")
    want, said = norm(sentence).rstrip(". "), norm(default)
    if not said.startswith(want):
        return False
    return bool(re.fullmatch(r"(?:\.(?:\s.*)?|,\s+and\s.*)?", said[len(want):], re.S))


def length_problem(text: str, prs, together: bool) -> str:
    """Why the text is over the length target, or ""."""
    further = max(len(prs) - 1, 0) if together else 0
    count = word_count(text)
    limit = _number("OWNER_CARD_MAX_WORDS") + further * _number("OWNER_CARD_WORDS_PER_FURTHER_PR")
    if count <= limit:
        return ""
    scope = f" for a card with {len(prs)} pull requests" if further else ""
    return (f"too long: {count} words ({len(text)} characters), and the limit is {limit} words{scope}: "
            "leave out history, test logs, rule names and anything the owner would have to look up")


def problems(card: dict) -> "tuple[list, list]":
    """(what refuses the card, what only warns), one line per rule, each with its fix."""
    refuse, warn = [], []
    text = card_text(card)
    prs = pull_requests(text)
    merge = is_merge_ask(card, prs)
    together = bool((card.get("work_together") or "").strip())
    long = length_problem(text, prs, together and merge)
    if long:
        (refuse if prs or merge else warn).append(long)
    most = _number("OWNER_CARD_MAX_BUTTONS")
    if buttons(card) > most:
        refuse.append(f"{buttons(card)} buttons, and the most is {most}: keep your recommendation and at "
                      f"most {most - 1} other choices")
    has_default = bool((card.get("default") or "").strip())
    if prs or merge:
        if not has_default:
            refuse.append("no recommendation: give the action you recommend as --default; it is shown "
                          "first, as Approve")
        elif not (card.get("reason") or "").strip():
            refuse.append("the recommendation has no reason: add --reason, one clause saying why you recommend it")
    if prs:
        why = changed_problem(card, _config("OWNER_CARD_CHANGED_PREFIX"))
        if why:
            refuse.append(why)
    if merge:
        refuse += _merge_problems(card, prs, has_default, together)
    return refuse, warn


def _merge_problems(card: dict, prs: dict, has_default: bool, together: bool) -> list:
    out = []
    # ask-owner.py itself refuses a declared merge ask without them.
    if not card.get("kind"):
        missing = [flag for flag in ("--changes", "--code", "--code-short") if not card.get(flag[2:].replace("-", "_"))]
        if missing:
            out.append(f"it does not say what changes: pass --kind merge with {', '.join(missing)}")
    if len(prs) > 1 and not together:
        out.append(f"{len(prs)} pull requests on one merge card ({', '.join(prs)}): send one card each, "
                   "or, if they only work together, pass --work-together '<why, and the order>'")
    sentence = _config("OWNER_CARD_MERGE_APPROVE")
    if has_default and not approve_matches(card.get("default"), sentence):
        out.append(f"Approve says \"{' '.join(card['default'].split())}\": for a merge, --default must "
                   f"start with \"{sentence}\"; only \", and …\" or a further sentence may follow it")
    when = _plain(card.get("users_get_it"))
    if not when:
        out.append("it does not say when users get the change: pass --users-get-it, such as 'live on "
                   "merge', 'next release' or 'not in a release yet'")
    elif when == _plain(_config("OWNER_CARD_TEST_SITE_ONLY")):
        out.append("this reaches the test site only, which does not need the owner's card: use the "
                   "authorised driver and the normal gates. This is not permission to merge. If the "
                   "owner's approval is required for it anyway, keep the card and say why in "
                   "--users-get-it, as in 'test site only; it changes who can sign in'")
    if not prs:
        out.append("no link to the pull request: put its full link in --context")
    for pr in (p for p, versioned in prs.items() if not versioned):
        out.append(f"the link to {pr} has no version: put that pull request's commit id right after "
                   "its link, as in `<link> at 1a2b3c4`")
    if (card.get("acts_on_answer") or "").strip() != "self":
        out.append("it does not say that you merge it: pass --acts-on-answer self; if another agent "
                   "drives the pull request, that agent sends the card")
    if out and not card.get("kind"):
        out.append("it is read as a merge ask, because it links a pull request and its question says merge. "
                   "If this does not ask to merge, pass --kind other")
    return out


def refusal(question: str, context, card=None) -> str:
    """Why this card may not go to the owner, or "" when it may; a warning goes to stderr."""
    import skill_config  # noqa: PLC0415
    if not skill_config.enabled("OWNER_CARD_GATE", MANIFEST):
        return ""
    refuse, warn = problems({**(card or {}), "question": question, "context": context})
    page = _config("OWNER_CARD_RULES_PAGE")
    if not refuse:
        for w in warn:
            print(f"ask-owner: warning, sent anyway (the page \"{page}\"): {w}", file=sys.stderr)
        return ""
    lines = [f"ask-owner: this card breaks the asking rules (the page \"{page}\"). Nothing was sent or "
             "recorded. Change each of these, then ask again:"]
    lines += [f"- {p}" for p in refuse + warn]
    return "\n".join(lines + [UNCHECKED])
