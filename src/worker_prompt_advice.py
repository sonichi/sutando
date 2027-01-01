"""What the owner's card about a pool worker waiting at a prompt recommends first.

It says where to answer and what the worker waits for, never which answer to give. The owner's sentences
are the constants below, and only there.
"""
from __future__ import annotations

from typing import Optional

HERE = "I recommend answering here: read what {who} asks, then tap your choice."
TERMINAL = "I recommend opening {who}'s terminal and answering there."
WAITS_FOR = "It is waiting for: {what}"

WHAT_MAX = 300


def waits_for(prompt: Optional[str]) -> str:
    """The question on the screen in one line, secrets redacted; "" when it can't be read for certain."""
    from chat_redaction import redact_chat_body
    from hitl import tui_gate
    options, caret = tui_gate.parse_options(prompt)
    if not options or caret is None:
        return ""
    try:
        said = tui_gate.command_message(prompt) or redact_chat_body(tui_gate.question(prompt, ""))
    except Exception:  # noqa: BLE001 - what can't be redacted is not quoted
        return ""
    said = " ".join(said.split())
    return said if len(said) <= WHAT_MAX else said[:WHAT_MAX - 1] + "…"


def lead(name: str, prompt: Optional[str], here: bool) -> str:
    """The card's first lines. `here`: the card has the prompt's own answers as buttons, and its text."""
    import worker_limit_card
    who = worker_limit_card.seat_name(name)
    if here:
        return HERE.format(who=who)
    what = waits_for(prompt)
    return TERMINAL.format(who=who) + (f"\n\n{WAITS_FOR.format(what=what)}" if what else "")
