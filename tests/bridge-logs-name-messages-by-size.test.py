#!/usr/bin/env python3
"""The chat bridges' logs name a message by its size, never by its words.

Reads every print/log call of the bridge files and fails when one logs a text variable (or a
slice of anything) instead of text_size(...). A fault is still traced by the ids, kinds and counts
on the same line.
"""
from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from text_size import text_size  # noqa: E402

FILES = [
    "src/discord-bridge.py",
    "src/telegram-bridge.py",
    "src/slack-bridge.py",
    "src/remote-gateway-bridge.py",
    "packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py",
]
LOGGER = re.compile(r"^(print|_log|log|_log_[a-z_]+)$")
# Names that hold what a person or the agent said.
TEXT_NAMES = {
    "text", "body", "reply_text", "clean_text", "safe_detail_log", "safe_log_text", "safe_snapshots",
    "content", "clean_content", "caption", "transcript", "message", "msg_text", "answer",
}


def _logged_values(call: ast.Call):
    for arg in list(call.args) + [k.value for k in call.keywords if k.arg not in ("file", "flush", "end", "sep")]:
        yield from _values(arg)


def _values(node: ast.AST):
    """The expressions a log argument prints, leaving out what text_size(...) wraps."""
    if isinstance(node, ast.JoinedStr):
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                yield from _values(part.value)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "text_size":
        return
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("len", "int", "bool", "getattr"):
        return
    elif isinstance(node, ast.Call):
        for a in list(node.args) + [k.value for k in node.keywords]:
            yield from _values(a)
        yield node
    elif isinstance(node, (ast.BinOp, ast.IfExp, ast.BoolOp)):
        for child in ast.iter_child_nodes(node):
            yield from _values(child)
    else:
        yield node


# Logged values that are no words of anybody: a server's error page, a path's first segments, an id in a marker.
GATEWAY = "packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py"
KNOWN_SAFE = {
    ("src/telegram-bridge.py", "body"),  # the chat API's own error reply
    (GATEWAY, "path.partition('?')[0].split('/')[:3]"),
    (GATEWAY, "a.value[:80]"),
    # what a helper program of this checkout said when it failed
    ("src/discord-bridge.py", "why[0][:300]"),
    ("src/discord-bridge.py", "(result.stderr or '').strip()[:200]"),
}


def _problem(expr: ast.AST, name: str) -> str | None:
    text = ast.unparse(expr)
    if (name, text) in KNOWN_SAFE:
        return None
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in ("len", "int", "bool", "getattr"):
        return None
    if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Slice) and isinstance(expr.slice.upper, ast.Constant):
        return "a cut of a value"
    if isinstance(expr, ast.Name) and expr.id in TEXT_NAMES:
        return f"the text in `{expr.id}`"
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Attribute) and sub.attr in TEXT_NAMES - {"message"}:
            return f"the text in `.{sub.attr}`"
    return None


def logged_words(source: str, name: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        callee = f.id if isinstance(f, ast.Name) else None
        if callee is None or not LOGGER.match(callee):
            continue
        for expr in _logged_values(node):
            why = _problem(expr, name)
            if why:
                found.append(f"{name}:{node.lineno}: logs {why}: {ast.unparse(expr)}")
    return found


class BridgeLogsHoldNoWords(unittest.TestCase):
    def test_no_bridge_log_call_carries_a_message(self):
        found = []
        for rel in FILES:
            found += logged_words((REPO / rel).read_text(), rel)
        self.assertEqual(found, [], "\n".join(found))

    def test_the_check_sees_a_message_in_a_log_line(self):
        for line in (
            'print(f"  Replied: {reply_text[:80]}...")',
            'print(f"  @{username}: {safe_detail_log}")',
            'print("sent", body)',
            '_log(f"task {tid}: {parsed.body}")',
        ):
            self.assertTrue(logged_words(line, "x"), line)

    def test_the_check_lets_a_size_and_ids_through(self):
        for line in (
            'print(f"  Replied: {text_size(reply_text)}")',
            'print(f"  [msg] #{channel_name} @{username}: {text_size(safe_log_text)} (is_dm: {is_dm})")',
            '_log(f"task {tid} from {channel_id}")',
        ):
            self.assertEqual(logged_words(line, "x"), [], line)


class TextSize(unittest.TestCase):
    def test_words_match_the_typescript_helper(self):
        self.assertEqual(text_size(""), "0 characters")
        self.assertEqual(text_size("a"), "1 character")
        self.assertEqual(text_size("x" * 42), "42 characters")
        self.assertEqual(text_size("ab\ncd\nef"), "8 characters in 3 lines")

    def test_it_never_returns_the_words(self):
        self.assertNotIn("secret", text_size("secret words"))


class BridgeLineShapeKept(unittest.TestCase):
    def test_an_inbound_telegram_line_still_starts_with_the_author(self):
        # health-check reads a line starting with "@" as an inbound message after a poller conflict.
        src = (REPO / "src/telegram-bridge.py").read_text()
        self.assertIn('print(f"  @{username}{forward_note}: {text_size(safe_detail_log)}")', src)


if __name__ == "__main__":
    unittest.main()
