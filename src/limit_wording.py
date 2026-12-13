"""The words a CLI uses to name a usage limit ("session", "weekly", "5-hour"), as regex text shared by every reader of a refused turn or a limit banner."""

from __future__ import annotations

#: A usage window a limit line names: session, usage, weekly, or an hour window ("5-hour").
LIMIT_WINDOW = r"(?:session|usage|weekly|\d+-hour)"
#: "<window> limit", e.g. "5-hour limit".
LIMIT_NOUN = rf"{LIMIT_WINDOW} limit"
#: The CLI's refusal clause, e.g. "You've hit your 5-hour limit".
HIT_LIMIT = rf"hit your {LIMIT_NOUN}"
