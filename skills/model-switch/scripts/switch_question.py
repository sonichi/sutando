#!/usr/bin/env python3
"""Whether Claude Code's own "Switch model?" question stands open on a screen, and the tmux condition that it still does.

    switch_question.py [--model M] [--answer]     # stdin: "<pane id> <pid> <x> <y> <mode>", then the screen

Prints the condition for a key that answers or closes it, exit 0; exit 1 with nothing printed when it is not there. The
question is the last thing on the screen while it is open. `--answer`: "Yes" must be the marked choice; `--model`: it must ask
about this model.
"""
import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

import claude_model_switch as cms  # noqa: E402
import runtime_models  # noqa: E402

YES = re.compile(rf"^\s*(?P<mark>❯)?\s*1\. (?P<words>{cms.MODEL_CONFIRM}\b.*)$")
NO = re.compile(r"^\s*(?P<mark>❯)?\s*2\. No, go back$")
FOOT = re.compile(r"^\s*enter to confirm\s*·\s*esc to cancel$", re.I)


def asked_about(words: str, model: str) -> bool:
    """"Yes, switch to Haiku 5.5" is about `haiku`: the rule of its "Set model to" line. `default` names no model."""
    return model == "default" or bool(re.search(cms.accept_pattern(model).replace(cms.MODEL_SET, cms.MODEL_CONFIRM + " to", 1), words, re.I))


def fence(at: str, screen: str, model: str = "", answer: bool = False):
    """The tmux condition: same pane, process and cursor, nobody scrolling, and both choices on their rows; else None."""
    pane = at.split()
    lines = [ln.rstrip() for ln in screen.splitlines()]
    shown = [i for i, ln in enumerate(lines) if ln]
    if shown and FOOT.match(lines[shown[-1]]):
        shown.pop()
    if len(pane) != 5 or pane[4] != "0" or len(shown) < 2 or shown[-1] != shown[-2] + 1:
        return None
    yes, no = YES.match(lines[shown[-2]]), NO.match(lines[shown[-1]])
    if not yes or not no or bool(yes["mark"]) == bool(no["mark"]) or (answer and not yes["mark"]) \
            or (model and not asked_about(yes["words"], model)):
        return None
    rows = runtime_models.rows_fence(lines, shown[-2:])
    return rows and "#{&&:#{&&:#{==:#{pane_id} #{pane_pid},%s %s},#{==:#{cursor_x} #{cursor_y},%s %s}},#{&&:#{==:#{pane_in_mode},0},%s}}" % (
        *pane[:4], rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", default="")
    ap.add_argument("--answer", action="store_true")
    a = ap.parse_args()
    at, _, screen = sys.stdin.read().partition("\n")
    got = fence(at, screen, a.model, a.answer)
    if got:
        print(got)
    return 0 if got else 1


if __name__ == "__main__":
    sys.exit(main())
