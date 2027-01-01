"""Which pane keys may confirm or cancel a dialog, and Claude Code's account screen that must never get one.

Stdlib only, with no imports from this repo, so the pane classifier and the key sender (tmux_pane_keys,
vendored byte-identical into ag2-sparrow) share it without one importing the other.

`send_needs_guard(args)` reads a `send-keys` argument list the way tmux parses one: its flags, then each
key, where a key name is matched without case after `C-`/`M-`/`S-` prefixes (any case) or a `^` prefix,
`0x..` is a key code, a single character is itself, and anything else is literal text. A send is guarded
(withheld while the account screen is drawn) unless every key is plainly harmless: a navigation key, a
printable character, or text with no control character that cannot be a key name. Anything it cannot
read that way is guarded.
"""
import re

# Claude Code's "This session belongs to another account" screens (the first, its copy question, and the
# "Continue this session as" question after its "don't ask again" row), as a title alone on its row (POSIX
# ERE, the tmux server's #{C/r:} matcher). Escape there exits the CLI; Enter answers it.
ACCOUNT_SCREEN_TITLES = (r"^[^A-Za-z0-9]*This session belongs to another (account|organization)[^A-Za-z0-9]*$",
                         r"^[^A-Za-z0-9]*Copy this session to [^ ]+@[^ ]+( \([^)]*\))?\?[^A-Za-z0-9]*$",
                         r"^[^A-Za-z0-9]*Continue this session as [^ ]+@[^ ]+( \([^)]*\))?[^A-Za-z0-9]*$")
_DRAWN = ["#{!=:#{C/r:%s},0}" % t for t in ACCOUNT_SCREEN_TITLES]
ACCOUNT_SCREEN_SHOWN = _DRAWN[-1]
for _t in reversed(_DRAWN[:-1]):
    ACCOUNT_SCREEN_SHOWN = "#{||:%s,%s}" % (_t, ACCOUNT_SCREEN_SHOWN)

# Keys that move or edit and never confirm or cancel; any other key name is guarded.
SAFE_KEY_NAMES = frozenset({"up", "down", "left", "right", "bspace", "home", "end", "dc", "delete",
                            "ic", "insert", "npage", "pagedown", "pgdn", "ppage", "pageup", "pgup"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NAME_SHAPED = re.compile(r"[A-Za-z][A-Za-z0-9]*")
# tmux send-keys flags: -N and its count may be sent; any other flag changes what a key means, or where.
_COUNT_FLAG, _LITERAL_FLAG = "N", "l"
_PLAIN_FLAGS, _VALUE_FLAGS = "FHKlMRX", "Nct"
# Fenced actions that send nothing to the pane's program; any other action is guarded.
UNGUARDED_ACTIONS = frozenset({"kill-session", "kill-pane", "kill-window", "copy-mode", "display-message",
                               "wait-for"})


def key_needs_guard(key: str) -> bool:
    """True unless `key`, read as tmux reads one, is a navigation key, a printable character, or
    literal text with no control character."""
    s = str(key)
    if _CONTROL.search(s):
        return True
    # tmux reads one last ';' as the end of the command, so `Enter;` is Enter.
    return _confirms(s) or (len(s) > 1 and s.endswith(";") and _confirms(s[:-1]))


def _confirms(s: str) -> bool:
    modified = False
    while True:
        if len(s) > 1 and s[0] == "^":
            s, modified = s[1:], True
        elif len(s) > 2 and s[1] == "-" and s[0] in "CcMmSs":
            s, modified = s[2:], True
        else:
            break
    if modified or s[:2].lower() == "0x" or s[:2].lower() == "kp":
        return True
    if s.lower() in SAFE_KEY_NAMES:
        return False
    if len(s) == 1:
        return not s.isprintable()
    return bool(_NAME_SHAPED.fullmatch(s))


def refused_option(args) -> str:
    """The first option in `args`, as given to `send-keys` after its target, that tmux would refuse; "" when there is none."""
    args, i = [str(a) for a in args], 0
    while i < len(args) and args[i] != "--" and args[i].startswith("-") and len(args[i]) > 1:
        for j, c in enumerate(args[i][1:], 2):
            if c in _VALUE_FLAGS:
                if j == len(args[i]):       # its value is the next word
                    if i + 1 == len(args):
                        return args[i]
                    i += 1
                break
            if c not in _PLAIN_FLAGS:
                return args[i]
        i += 1
    return ""


def send_needs_guard(args) -> bool:
    """`args` as given to `send-keys` after its target: True when any key could confirm or cancel, or
    the list cannot be read (an unknown flag, `-H`, `-K`, `-F`, `-X`, `-M`, `-R`, `-c`, `-t`)."""
    args = [str(a) for a in args]
    literal, i = False, 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-") or a == "-":
            break
        j = 1
        while j < len(a):
            c = a[j]
            if c == _LITERAL_FLAG:
                literal = True
            elif c == _COUNT_FLAG:
                if j + 1 == len(a):
                    i += 1
                    if i >= len(args) or not args[i].isdigit():
                        return True
                elif not a[j + 1:].isdigit():
                    return True
                break
            else:
                return True
            j += 1
        i += 1
    keys = args[i:]
    if literal:
        return any(_CONTROL.search(k) for k in keys)
    return any(key_needs_guard(k) for k in keys)


def action_needs_guard(action: str) -> bool:
    """A fenced action is guarded unless each of its commands is one that sends the pane nothing."""
    commands = [c.split() for c in re.split(r"\s;\s|\s;$|^;\s", f" {action} ")]
    return any(c and c[0].strip("'\"") not in UNGUARDED_ACTIONS for c in commands)
