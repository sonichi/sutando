"""One `security -i` line that writes a Keychain item, so the secret travels on stdin and never on an argv.

`security -i` reads a command line from its stdin. Printable ASCII goes in double quotes with `\\` and `"`
escaped (`-w "..."`); anything else (a newline, a tab, a non-ASCII letter) goes as hex (`-X`), twice the room.
What does not fit one line is refused, never shortened and never put on an argv.
"""
from __future__ import annotations

import re

# `security -i` reads its stdin in 4096-byte lines; a longer line would run as two commands.
LINE_MAX = 4000
QUOTABLE = re.compile(r"[\x20-\x7e]*")
_SAFE_NAME = re.compile(r"[^\"\\\x00\n\r]{1,255}")


class Refused(RuntimeError):
    """The item cannot be written this way; `security` was not asked. The words name no secret."""


def add_line(service: str, account: str, secret: str, *, update: bool = True) -> str:
    """The line that creates or replaces the item, newline included; without `update` the Keychain itself refuses
    an item that exists. Refused when it cannot carry it."""
    if not (_SAFE_NAME.fullmatch(service) and _SAFE_NAME.fullmatch(account)):
        raise Refused("an item name it cannot quote")
    try:
        size = len(secret.encode("utf-8"))
        line = f'add-generic-password {"-U " if update else ""}-a "{account}" -s "{service}" {_secret_arg(secret)}\n'
        over = len(line.encode("utf-8")) - LINE_MAX
    except UnicodeEncodeError:
        raise Refused("it holds characters that are not valid text") from None
    if over > 0:
        # An estimate: it assumes each byte cut saves one, and a cut quote or backslash saves two.
        fits = size - (over if QUOTABLE.fullmatch(secret) else -(-over // 2))
        raise Refused(f"too large to write safely (it is {_kb(size)}; about {_kb(fits)} fits)")
    return line


def _kb(n: int) -> str:
    """A byte count as people read it: "4.6 KB"."""
    return f"{n / 1000:.1f} KB"


def _secret_arg(secret: str) -> str:
    if QUOTABLE.fullmatch(secret):
        return '-w "' + secret.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"-X {secret.encode('utf-8').hex()}"
