"""argparse without the words that were typed: a line it refuses can hold a login or a message, and its output can end in
a start log. Everything else is argparse's: the usage, and the exit code 2."""
from __future__ import annotations

import argparse
import re
import sys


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
