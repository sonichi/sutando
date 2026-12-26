#!/usr/bin/env python3
"""A stand-in `tmux` for src/tmux-pane-keys.sh: it runs the exact server command the script builds
(if-shell, copy-mode, send-keys, run-shell) against a pane described in a JSON file, deciding every
`if-shell -F` with tests/_helpers/tmux_format.py. No tmux server is involved.

State file ($FAKE_TMUX_STATE): {"lines": [...], "vars": {"pane_pid": ..., ...}, "sent": [[keys]...],
"on_claim": {"lines": [...]} (optional: the screen redrawn after the claim, before the send)}.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmux_format  # noqa: E402

STATE = Path(os.environ["FAKE_TMUX_STATE"])


def load():
    return json.loads(STATE.read_text())


def save(state):
    STATE.write_text(json.dumps(state))


def commands(text):
    words, cur, out = shlex.split(text), [], []
    for w in words:
        if w == ";":
            out.append(cur)
            cur = []
        else:
            cur.append(w)
    out.append(cur)
    return [c for c in out if c]


def run(cmd):
    state = load()
    name, args = cmd[0], cmd[1:]
    if name == "copy-mode":
        state["vars"]["pane_in_mode"] = "0"
        save(state)
    elif name == "if-shell" and args and args[0] == "-F":
        rest = [a for a in args[1:]]
        if rest[0] == "-t":
            rest = rest[2:]
        fmt, then = rest[0], rest[1]
        other = rest[2] if len(rest) > 2 else None
        branch = then if tmux_format.holds(fmt, state["vars"], state["lines"]) else other
        if branch:
            for c in commands(branch):
                run(c)
    elif name == "send-keys":
        keys = args[2:] if args[:1] == ["-t"] else args
        state["sent"].append(keys)
        save(state)
    elif name == "run-shell":
        subprocess.run(["sh", "-c", args[0]])
    else:
        print(f"fake tmux: unsupported {name}", file=sys.stderr)
        sys.exit(2)


def main(argv):
    while argv and argv[0] in ("-u", "-S"):
        argv = argv[2:] if argv[0] == "-S" else argv[1:]
    if argv[:2] == ["display-message", "-p"] and argv[5:7] == [";", "capture-pane"]:     # a look: the pane, then its screen
        state = load()
        print(re.sub(r"#\{(\w+)\}", lambda m: str(state["vars"].get(m[1], "")), argv[4]))
        print("\n".join(state["lines"]))
        return 0
    if argv[:1] != ["if-shell"] or len(argv) != 3:
        print(f"fake tmux: unsupported call {argv!r}", file=sys.stderr)
        return 2
    if subprocess.run(["sh", "-c", argv[1]]).returncode != 0:
        return 1
    state = load()
    if state.get("on_claim"):
        state["lines"] = state["on_claim"]["lines"]
        save(state)
    for c in commands(argv[2]):
        run(c)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
