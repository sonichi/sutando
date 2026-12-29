"""How a log names a text without the text itself: "12 characters", "80 characters in 3 lines".

Same words as src/text-size.ts, so a Python log line and a TypeScript one read alike.
"""
from __future__ import annotations


def text_size(text: object) -> str:
    text = "" if text is None else str(text)
    characters = len(text)
    lines = len(text.split("\n"))
    return f"{characters} character{'' if characters == 1 else 's'}" + (f" in {lines} lines" if lines > 1 else "")
