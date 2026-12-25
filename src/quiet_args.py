"""argparse without the words that were typed: a line it refuses can hold a login or a message, and its output can end in
a start log. Everything else is argparse's: the usage, and the exit code 2."""
from __future__ import annotations

import argparse
import json
import re
import sys
from urllib.parse import quote, quote_plus

UNSAID = "(what was given)"


def unsaid(text, *given) -> str:
    """`text`, for a refusal another layer worded, with every word of the command line in `given` taken out: one of six
    characters or more wherever it stands, a shorter one where it is a word. A best effort: a word cut short still shows."""
    forms: dict = {}
    for word in (str(g) for g in given if g is not None and str(g).strip()):
        for form in (word, repr(word)[1:-1], json.dumps(word)[1:-1], json.dumps(word, ensure_ascii=False)[1:-1],
                     quote(word), quote(word, safe=""), quote_plus(word)):
            found = re.escape(form)
            forms[form] = f"(?i:{found})" if len(word) >= 6 else rf"(?<!\w){found}(?!\w)"
    if not forms:
        return str(text)
    return re.sub("|".join(forms[f] for f in sorted(forms, key=len, reverse=True)), lambda _m: UNSAID, str(text))


def unsaid_fields(out, fields, *given):
    """A copy of what will be printed as JSON, with `unsaid` applied to the strings under the keys in `fields`: those that
    carry other layers' words or the typed ones. Keys, code words, numbers and the shape stay."""
    def words(value):
        if isinstance(value, dict):
            return {k: words(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [words(v) for v in value]
        return unsaid(value, *given) if isinstance(value, str) else value
    if isinstance(out, dict):
        return {k: words(v) if k in fields else unsaid_fields(v, fields, *given) for k, v in out.items()}
    return [unsaid_fields(v, fields, *given) for v in out] if isinstance(out, (list, tuple)) else out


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
