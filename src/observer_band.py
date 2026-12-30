#!/usr/bin/env python3
"""The one description of the claude-observer band: the line Sutando draws at column 0 over the input box.

It reads "Sutando: <state>" (idle, thinking, using a tool, compacting, starting, needs login, usage limit reached,
billing problem, API unavailable, waiting for permission, waiting for input, request failed) and then "[-]" or "[+]".
Pane readers that look for the end of the transcript use this, so that only this line may stand there unindented.
"""
from __future__ import annotations

import re

BAND_ROW = re.compile(r"^Sutando: (?P<state>[A-Za-z][A-Za-z ]{0,40}?)\s+\[[-+]\]$")


def above_band(text: str) -> str:
    """`text` up to the last line that is the band: it and the notices under it are not the transcript."""
    lines = text.split("\n")
    at = [i for i, ln in enumerate(lines) if BAND_ROW.match(ln.rstrip())]
    return "\n".join(lines[:at[-1]]) if at else text
