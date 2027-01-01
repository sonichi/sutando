"""What the owner's card about a pool worker that stands still recommends first.

For a prompt it says where to answer and what the worker waits for, never which answer to give. The owner's sentences
are the constants below, and only there.
"""
from __future__ import annotations

from typing import Optional

HERE = "I recommend answering here: read what {who} asks, then tap your choice."
TERMINAL = "I recommend opening {who}'s terminal and answering there."
WAITS_FOR = "It is waiting for: {what}"

# A worker that stands still for another reason: what to do, then until when.
FROZEN = "I recommend sending Escape: it stops only the turn that hangs."
ERROR = "I recommend opening {who}'s terminal and, if it has not gone on after the error, sending it continue."
PROXY = "I recommend restarting the credential proxy."
UNDELIVERED = "I recommend opening {who}'s terminal to see why its task does not reach it."
FENCED = "I recommend clearing the block as shown below."
BACKGROUND = "I recommend opening {who}'s terminal and ending its background work if nobody needs it."
RESTART = "I recommend restarting {who}. The work it owes is kept."
UNTIL = "{who} can't continue until then."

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


def first(advice: str, name: str) -> str:
    """The first lines of a card that is not about a prompt: `advice`, one of the sentences above, and until when."""
    import worker_limit_card
    who = worker_limit_card.seat_name(name)
    return f"{advice.format(who=who)}\n\n{UNTIL.format(who=who)}"


def lead(name: str, prompt: Optional[str], here: bool) -> str:
    """The card's first lines. `here`: the card has the prompt's own answers as buttons, and its text."""
    import worker_limit_card
    who = worker_limit_card.seat_name(name)
    if here:
        return HERE.format(who=who)
    what = waits_for(prompt)
    return TERMINAL.format(who=who) + (f"\n\n{WAITS_FOR.format(what=what)}" if what else "")
