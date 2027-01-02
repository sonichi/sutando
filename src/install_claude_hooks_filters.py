#!/usr/bin/env python3
"""The settings.json filters of src/install-claude-hooks.sh, for a host without jq.

Called with the installer's own jq command line (`[-e] [--arg NAME VALUE]... FILTER FILE`) and
keyed on the filter's text: a filter this module does not carry is refused, never approximated,
so an edit to the installer cannot leave the two disagreeing silently. Exit codes are jq's:
0, 1 (`-e` and a false or null result), 2 (usage or unreadable input), 3 (unknown filter),
5 (the filter failed on this document). Stdlib only.
"""

import json
import re
import sys


def _norm(text):
    """A filter's text without its comments and layout."""
    lines = [re.sub(r"(^|\s)#.*$", "", line) for line in text.splitlines()]
    return " ".join(" ".join(lines).split())


class FilterError(Exception):
    pass


def _or(value, default):
    """jq's `//`: only null and false are replaced; an empty list or string is a value."""
    return default if value is None or value is False else value


def _groups(doc, event):
    """`(.hooks // {})[$event] // []`."""
    hooks = _or(doc.get("hooks"), {})
    if not isinstance(hooks, dict):
        raise FilterError("hooks is not an object")
    groups = _or(hooks.get(event), [])
    if not isinstance(groups, list):
        raise FilterError("the event's value is not an array")
    return groups


def _entries(doc, event):
    """`... | map(.hooks // []) | flatten`."""
    out = []
    for group in _groups(doc, event):
        if not isinstance(group, dict):
            raise FilterError("a hook group is not an object")
        inner = _or(group.get("hooks"), [])
        if not isinstance(inner, list):
            raise FilterError("a group's hooks is not an array")
        out.extend(inner)
    return out


def _command(entry, default=""):
    if not isinstance(entry, dict):
        raise FilterError("a hook entry is not an object")
    return _or(entry.get("command"), default)


def _text(value):
    if not isinstance(value, str):
        raise FilterError("a command is not a string")
    return value


def _is_stale(command, a):
    command = _text(command)
    if a["marker"] not in command or command == a["cmd"]:
        return False
    return bool(re.search(a["shape"], command)
                or (a["legacy"] != "" and re.search(a["legacy"], command))
                or (a["guard"] != "" and re.search(a["guard"], command)))


def _drop(doc, event, unwanted):
    """Remove the entries `unwanted` selects from every group of the event, then the emptied groups."""
    hooks = _or(doc.get("hooks"), {})
    if not isinstance(hooks, dict):
        raise FilterError("hooks is not an object")
    if _or(hooks.get(event), None) is None:
        return doc
    kept = []
    for group in _groups(doc, event):
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise FilterError("a hook group has no hooks array")
        group["hooks"] = [e for e in group["hooks"] if not unwanted(_command(e))]
        if group["hooks"]:
            kept.append(group)
    hooks[event] = kept
    return doc


def stale_any(doc, a):
    return any([_is_stale(_command(e), a) for e in _entries(doc, a["event"])])     # all are looked at, as jq does


def stale_sweep(doc, a):
    return _drop(doc, a["event"], lambda command: _is_stale(command, a))


def command_index(doc, a):
    commands = [_command(e, None) for e in _entries(doc, a["event"])]
    return commands.index(a["cmd"]) if a["cmd"] in commands else None


def command_add(doc, a):
    doc["hooks"] = _or(doc.get("hooks"), {})
    hooks = doc["hooks"]
    if not isinstance(hooks, dict):
        raise FilterError("hooks is not an object")
    hooks[a["event"]] = _or(hooks.get(a["event"]), [{"matcher": "", "hooks": []}])
    groups = hooks[a["event"]]
    if not isinstance(groups, list):
        raise FilterError("the event's value is not an array")
    if not groups:
        groups.append({})
    first = groups[0]
    if not isinstance(first, dict):
        raise FilterError("a hook group is not an object")
    first["hooks"] = _or(first.get("hooks"), [])
    if not isinstance(first["hooks"], list):
        raise FilterError("a group's hooks is not an array")
    first["hooks"].append({"type": "command", "command": a["cmd"]})
    return doc


def substring_any(doc, a):
    return any([a["sub"] in _text(_command(e, None)) for e in _entries(doc, a["event"])])


def substring_remove(doc, a):
    return _drop(doc, a["event"], lambda command: a["sub"] in _text(command))


def bare_cp_archiver(doc, a):
    return any([re.search(r"^cp .*sutando-conversations/", _text(_command(e)))
                for e in _entries(doc, "PreCompact")])


FILTERS = {
    _norm(text): fn for text, fn in (
        ('''(.hooks // {})[$event] // [] | map(.hooks // []) | flatten | map(.command // "")
            | map(contains($marker) and (. != $cmd)
                  and (test($shape) or ($legacy != "" and test($legacy)) or ($guard != "" and test($guard))))
            | any''', stale_any),
        ('''if (.hooks // {})[$event] then
              .hooks[$event] |= map(
                .hooks |= map(select(
                  ((.command // "") | contains($marker))
                  and ((.command // "") != $cmd)
                  and ((.command // "")
                       | test($shape) or ($legacy != "" and test($legacy)) or ($guard != "" and test($guard)))
                  | not
                ))
              )
              | .hooks[$event] |= map(select((.hooks // []) | length > 0))
            else . end''', stale_sweep),
        ('''(.hooks // {})[$event] // [] | map(.hooks // []) | flatten | map(.command) | index($cmd)''',
         command_index),
        ('''.hooks //= {}
            | .hooks[$event] //= [{"matcher": "", "hooks": []}]
            | (.hooks[$event][0].hooks //= [])
            | .hooks[$event][0].hooks += [{"type": "command", "command": $cmd}]''', command_add),
        ('''(.hooks // {})[$event] // [] | map(.hooks // []) | flatten | map(.command) | map(contains($sub)) | any''',
         substring_any),
        ('''if (.hooks // {})[$event] then
              .hooks[$event] |= map(
                .hooks |= map(select((.command // "") | contains($sub) | not))
              )
              | .hooks[$event] |= map(select((.hooks // []) | length > 0))
            else . end''', substring_remove),
        ('''(.hooks // {}).PreCompact // [] | map(.hooks // []) | flatten
            | map((.command // "") | test("^cp .*sutando-conversations/")) | any''', bare_cp_archiver),
    )
}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    exit_status, named, rest = False, {}, []
    while args:
        head = args.pop(0)
        if head == "-e":
            exit_status = True
        elif head == "--arg" and len(args) >= 2:
            name = args.pop(0)
            named[name] = args.pop(0)
        else:
            rest.append(head)
    if len(rest) != 2:
        print("install_claude_hooks_filters: expected [-e] [--arg NAME VALUE]... FILTER FILE", file=sys.stderr)
        return 2
    fn = FILTERS.get(_norm(rest[0]))
    if fn is None:
        print("install_claude_hooks_filters: not one of the installer's filters: " + _norm(rest[0]),
              file=sys.stderr)
        return 3
    try:
        with open(rest[1], encoding="utf-8-sig") as stream:
            doc = json.load(stream)
    except (OSError, ValueError) as exc:
        print(f"install_claude_hooks_filters: {rest[1]}: {exc}", file=sys.stderr)
        return 2
    try:
        if not isinstance(doc, dict):
            raise FilterError("settings is not an object")
        result = fn(doc, named)
    except (FilterError, KeyError, re.error) as exc:
        print(f"install_claude_hooks_filters: {exc}", file=sys.stderr)
        return 5
    sys.stdout.buffer.write((json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return 1 if exit_status and (result is None or result is False) else 0


if __name__ == "__main__":
    sys.exit(main())
