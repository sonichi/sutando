"""The rows Codex wraps a typed line onto, for the stand-ins that draw its input box."""
import os
import re
import textwrap

# For the top of a stand-in that runs as a program of its own.
IMPORT = f"import sys\nsys.path.append({os.path.dirname(os.path.abspath(__file__))!r})\nfrom codex_rows import codex_rows\n"


class _Codex(textwrap.TextWrapper):
    # Besides a blank (not one before "/") it breaks a path behind "/", a word behind "-" and "C:" before "\", as seen in
    # 0.144, 0.167 and 0.179.
    wordsep_simple_re = re.compile(r"( +)(?![/)\]}!?,.:;])|(?<=/)(?=[^\W\d]|~)|(?<=[^\W_]-)(?=[^\W_])|(?<=[,.:;\\$+%])(?=[\\$+%])")

    def _handle_long_word(self, pieces, row, length, width):
        if not row:         # a piece longer than a row starts on a row of its own
            super()._handle_long_word(pieces, row, length, width)


def codex_rows(text: str, width: int) -> list:
    """`text` as Codex lays it out in a window of `width` columns, without the sign before the first row. For letters one
    column wide."""
    return _Codex(width - 3, break_on_hyphens=False).wrap(text)
