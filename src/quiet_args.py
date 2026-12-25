"""argparse without the words that were typed: a line it refuses can hold a login or a message, and its output can end in
a start log. Everything else is argparse's: the usage, and the exit code 2."""
from __future__ import annotations

import argparse
import json
import re
import sys

UNSAID = "(what was given)"


def unsaid(text, *given) -> str:
    """`text`, for a refusal another layer worded, with every word of the command line in `given` taken out."""
    text = str(text)
    forms = {f for g in given if g is not None and str(g).strip()
             for f in (str(g), repr(str(g))[1:-1], json.dumps(str(g))[1:-1], json.dumps(str(g), ensure_ascii=False)[1:-1])}
    for form in sorted(forms, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(form)}(?!\w)", UNSAID, text)
    return text


def why(exc: BaseException) -> str:
    """What went wrong, without the path or value an error's own text quotes."""
    return type(exc).__name__ + (f": {exc.strerror}" if isinstance(exc, OSError) and exc.strerror else "")


class QuietParser(argparse.ArgumentParser):
    """Its subcommands are parsed by the same class, as argparse does it."""

    def error(self, message: str):
        named = re.match(r"argument ([^:]+): ", message)      # the parser's own name of it, never what was typed
        if named:
            name = named.group(1)
            action = next((a for a in self._actions if name in ("/".join(a.option_strings), a.metavar, a.dest)), None)
            choices = ", ".join(map(str, action.choices)) if action is not None and action.choices else ""
            message = f"argument {name}: this value can't be used" + (f" (choose from {choices})" if choices else "")
        elif message.startswith(("unrecognized arguments", "ambiguous option")):
            message = "a word it does not know"
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")
