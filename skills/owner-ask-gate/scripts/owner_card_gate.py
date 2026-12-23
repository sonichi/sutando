#!/usr/bin/env python3
"""The owner-card gate: a question for the owner is refused at send time when its form breaks the
written asking rules, with one line per broken rule saying what to change.

Declared as this skill's `owner_question_gate` (skills/MANIFEST.md); `scripts/ask-owner.py` calls
`refusal(question, context, card)` before it sends or records anything. It checks form only, on the
text the owner would read and on what the sender declared: length, the number of buttons, and, for a
card that links a pull request, the recommendation, the lines saying what was changed and in which files, and one pull
request per card; for a merge ask also the Approve wording, when users get the change, the link
with its version, and who acts. It never judges whether a card is true or worth asking. Limits and
wording are this skill's manifest `config`, so they can follow the rules page.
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
MERGE_WORD = re.compile(r"\bmerg(?:e|es|ed|ing)\b", re.I)
HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
WORD = re.compile(r"[a-z0-9]+")
# A file in plain text ends in a name with a letter and an extension; in backticks any one token is.
FILE = re.compile(r"^(?:[\w.~-]+/)*(?=[\w.-]*[A-Za-z])[\w-]{2,}(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,4}$")
TICKED = re.compile(r"`([^`\s]+)`")
UNCHECKED = ("Not checked here, and still yours: whether the owner needs to be asked at all, that nobody "
             "has asked already, that the example can happen, and what could go wrong and how to undo it.")


def _config(key: str) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, manifest=MANIFEST)


def _number(key: str) -> int:
    return int(_config(key))


def _plain(text) -> str:
    return " ".join(str(text or "").replace("’", "'").split()).casefold()


def _wording(text) -> str:
    """A sentence for comparison: no closing full stop, and "pull request's" read as "PR's"."""
    return _plain(text).replace("pull request's", "pr's").rstrip(". ")


def _words(text) -> list:
    return WORD.findall(_plain(text))


def card_text(card: dict) -> str:
    """Everything the owner would read: question, context, reason, each choice, and the card's fields."""
    parts = [card.get("question"), card.get("context"), card.get("reason"), card.get("default"),
             card.get("users_get_it"), card.get("work_together")]
    for label, what in card.get("options") or ():
        parts += [label, what]
    return "\n".join(str(p) for p in parts if p)


def pull_requests(text: str) -> list:
    """Each pull request the text links, once, as owner/name#N."""
    return list(dict.fromkeys(f"{repo.casefold()}#{n}" for repo, n in PR_URL.findall(text or "")))


def is_merge_ask(card: dict, prs: list) -> bool:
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
    name = re.escape(prefix.replace("*", "").strip().rstrip(":").strip())
    return re.compile(rf"^\s*(?:[-*•]\s+)?\**\s*{name}\s*\**\s*:\s*\**\s*(.*)$", re.I)


def names_a_file(lines) -> bool:
    text = " ".join(lines)
    if any("://" not in t for t in TICKED.findall(text)):
        return True
    return any(FILE.match(t.strip("*'\"()[]<>,;:.!?")) for t in text.split() if "://" not in t)


def changed_problem(card: dict, prefix: str, least: int, files: bool) -> str:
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
    said = _words(said)
    if len(said) < least:
        return (f"the `{label}` line has {len(said)} words, and needs at least {least}: say what was "
                "added, edited or removed, and in which part")
    if set(said) <= set(_words(card.get("question"))):
        return (f"the `{label}` line only repeats the question: say what was added, edited or removed, "
                "and in which part")
    if files and not names_a_file(block):
        return (f"no file is named under `{label}`: name the main files changed, one line each, with "
                "what was edited in each (tests and docs may share a line), before any blank line")
    return ""


def problems(card: dict) -> list:
    """One line per broken rule, each with its fix; [] for a card that may go."""
    out = []
    text = card_text(card)
    prs = pull_requests(text)
    together = bool((card.get("work_together") or "").strip())
    further = max(len(prs) - 1, 0) if together else 0
    count = len(text.split())
    limit = _number("OWNER_CARD_MAX_WORDS") + further * _number("OWNER_CARD_WORDS_PER_FURTHER_PR")
    if count > limit:
        scope = f" for a card with {len(prs)} pull requests" if further else ""
        out.append(f"too long: {count} words ({len(text)} characters), and the limit is {limit} words{scope}: "
                   "leave out history, test logs, rule names and anything the owner would have to look up")
    most = _number("OWNER_CARD_MAX_BUTTONS")
    if buttons(card) > most:
        out.append(f"{buttons(card)} buttons, and the most is {most}: keep your recommendation and at "
                   f"most {most - 1} other choices")
    merge = is_merge_ask(card, prs)
    has_default = bool((card.get("default") or "").strip())
    everywhere = _config("OWNER_CARD_RECOMMENDATION_SCOPE").casefold() == "all"
    if prs or merge or (everywhere and card.get("options")):
        if not has_default:
            out.append("no recommendation: give the action you recommend as --default; it is shown "
                       "first, as Approve")
        elif not (card.get("reason") or "").strip():
            out.append("the recommendation has no reason: add --reason, one clause saying why you recommend it")
    if prs:
        why = changed_problem(card, _config("OWNER_CARD_CHANGED_PREFIX"), _number("OWNER_CARD_CHANGED_MIN_WORDS"),
                              _config("OWNER_CARD_CHANGED_FILES").casefold() != "off")
        if why:
            out.append(why)
    if len(prs) > 1 and not together:
        out.append(f"{len(prs)} pull requests on one card ({', '.join(prs)}): send one card each, or, "
                   "if they only work together, pass --work-together '<why, and the order>'")
    if merge:
        out += _merge_problems(card, text, prs, has_default)
    return out


def _merge_problems(card: dict, text: str, prs: list, has_default: bool) -> list:
    out = []
    sentence = _config("OWNER_CARD_MERGE_APPROVE")
    if has_default and _wording(sentence) not in _wording(card.get("default")):
        out.append(f"Approve says \"{' '.join(card['default'].split())}\": for a merge, --default must "
                   f"say \"{sentence}\"")
    when = _plain(card.get("users_get_it"))
    if not when:
        out.append("it does not say when users get the change: pass --users-get-it, such as 'live on "
                   "merge', 'next release' or 'not in a release yet'")
    elif when == _plain(_config("OWNER_CARD_TEST_SITE_ONLY")):
        out.append("a merge that reaches only the test site does not need the owner: once it is approved "
                   "and the checks pass, merge it yourself and send no card")
    if not prs:
        out.append("no link to the pull request: put its full link in --context")
    elif not any(re.search(r"\d", h) and re.search(r"[a-f]", h) for h in HEX.findall(PR_URL.sub(" ", text))):
        out.append("the link has no version: put the commit id after it, as in `<link> at 1a2b3c4`")
    if (card.get("acts_on_answer") or "").strip() != "self":
        out.append("it does not say that you merge it: pass --acts-on-answer self; if another agent "
                   "drives the pull request, that agent sends the card")
    return out


def refusal(question: str, context, card=None) -> str:
    """Why this card may not go to the owner, or "" when it may."""
    import skill_config  # noqa: PLC0415
    if not skill_config.enabled("OWNER_CARD_GATE", MANIFEST):
        return ""
    found = problems({**(card or {}), "question": question, "context": context})
    if not found:
        return ""
    page = _config("OWNER_CARD_RULES_PAGE")
    lines = [f"ask-owner: this card breaks the asking rules (the page \"{page}\"). Nothing was sent or "
             "recorded. Change each of these, then ask again:"]
    lines += [f"- {p}" for p in found]
    return "\n".join(lines + [UNCHECKED])
