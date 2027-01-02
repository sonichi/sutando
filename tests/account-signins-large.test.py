#!/usr/bin/env python3
"""Claude Code records of 1 to 60 KB, written by skills/account-switch/scripts/claude_signins.py with macOS's own
`security`: one that fits is written whole and the item's access list stays as it was; one that does not is
refused before anything runs, and the old one is still there, byte for byte.

Everything is made up. The keychain is a new file under a temporary home folder, named on every command, so the
person's own keychains and their search list are neither read nor changed. Skipped off macOS.

Run: python3 tests/account-signins-large.test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "account-switch" / "scripts")]

import claude_signins as signins  # noqa: E402

SERVICE, ACCOUNT, PASSWORD = "Made-up sign-in", "someone", "made-up"

# Held by tests/credential-proxy-keeps-record.test.ts as well, for the proxy's own copy of the quoting.
CASES = json.loads((REPO / "tests" / "fixtures" / "security-line.parity.json").read_text(encoding="utf-8"))["cases"]


def record(size: int) -> str:
    """A made-up record of exactly `size` bytes, shaped as Claude Code's: its own sign-in and those of connected apps."""
    data = {"claudeAiOauth": {"accessToken": "a" * 108, "refreshToken": "r" * 108, "expiresAt": 1, "scopes": ["one", "two"]},
            "mcpOAuth": {"app|1": {"serverName": "it's \"an\" app\\", "accessToken": ""}}}
    data["mcpOAuth"]["app|1"]["accessToken"] = "t" * (size - len(json.dumps(data, separators=(",", ":"))))
    return json.dumps(data, separators=(",", ":"))


class OneLine(unittest.TestCase):
    def test_a_line_is_never_longer_than_security_reads_whole(self):
        fits = [n for n in range(3500, 4300) if self.line(record(n))]
        self.assertEqual(fits, list(range(3500, max(fits) + 1)))
        self.assertGreater(max(fits), 3900, "JSON's quotes are not escaped")
        self.assertIn(len(self.line(record(max(fits)))), (signins.LINE_MAX - 1, signins.LINE_MAX))

    def line(self, secret: str) -> str:
        try:
            return signins._line(SERVICE, ACCOUNT, secret)
        except signins.TooLarge:
            return ""

    def test_the_line_is_the_one_the_credential_proxy_makes_too(self):
        for c in CASES:
            secret = c["secret"] if "secret" in c else c["repeat"][0] * c["repeat"][1]
            try:
                got = signins._line(c["service"], c["account"], secret)
            except signins.TooLarge:
                got = "too large"
            except signins.Unwritable:
                got = "bad name"
            with self.subTest(case=c["case"]):
                self.assertEqual(len(got.encode("utf-8")) if c.get("bytes") else got, c.get("bytes") or c["line"])

    def test_the_limit_is_4095_bytes_the_line_end_counted(self):
        empty = len(signins._line("Café sign-in", "someone", "").encode("utf-8"))
        line = signins._line("Café sign-in", "someone", "x" * (4095 - empty))
        self.assertEqual((len(line.encode("utf-8")), len(line)), (4095, 4094))
        with self.assertRaises(signins.TooLarge):
            signins._line("Café sign-in", "someone", "x" * (4096 - empty))

    def test_just_over_the_limit_the_sizes_are_told_in_bytes(self):
        most = max(n for n in range(3500, 4300) if self.line(record(n)))
        with self.assertRaises(signins.TooLarge) as e:
            signins._line(SERVICE, ACCOUNT, record(most + 1))
        self.assertRegex(str(e.exception), rf"^slightly too large to write safely \(it is {most + 1:,} bytes, 3\.\d KB of it "
                                           rf"sign-ins made with /mcp; about {most:,} fit\)$")

    def test_the_words_of_a_refusal_name_sizes_and_what_to_do_and_nothing_of_the_record(self):
        with self.assertRaises(signins.TooLarge) as e:
            signins._line(SERVICE, ACCOUNT, record(5400))
        words = f"{e.exception}{e.exception.way('a@example.com')}"
        self.assertRegex(words, r"it is 5\.4 KB, 5\.\d KB of it sign-ins made with /mcp; about \d\.\d KB fits")
        self.assertIn("sign in to a@example.com on the computer itself: type /login in the terminal this agent runs in", words)
        self.assertIn("use /mcp in that terminal", words)
        self.assertNotIn("ttt", words)
        with self.assertRaises(signins.TooLarge) as e:
            signins._line(SERVICE, ACCOUNT, "x" * 5400)
        self.assertNotIn("/mcp", e.exception.way("a@example.com"), "no connected app, none to clear")


class AppNames(unittest.TestCase):
    AT = "|" + "0123456789abcdef"

    def named(self, *keys) -> str:
        """The names told for a record with these keys, biggest first."""
        apps = {k: {"accessToken": "t" * (100 * (len(keys) - n))} for n, k in enumerate(keys)}
        return signins._apps_named(json.dumps({"mcpOAuth": dict(reversed(apps.items()))}))

    def test_at_most_three_biggest_first_and_each_once(self):
        self.assertEqual(self.named(*(n + self.AT for n in ("Slack", "plugin:team:Linear", "my drive", "Notion"))),
                         "the largest: Slack, Linear, my drive")
        self.assertEqual(self.named("Slack" + self.AT, "Slack|" + "f" * 16, "Notion" + self.AT), "the largest: Slack, Notion")

    def test_a_key_with_no_safe_name_is_left_out(self):
        for bad in ("https://mcp.example.com/sse", "mcp.example.com", "3f2b8c1d-0000-4000-8000-1234567890ab",
                    "srv-9f8e7d6c5b4a", "a1b2c3d4e", "user@example.com", "scope:read", "x" * 25, "[x](http", ""):
            with self.subTest(bad=bad):
                self.assertEqual(self.named(bad + self.AT), "")
                self.assertEqual(self.named(bad + self.AT, "Slack" + self.AT), "among the largest: Slack")
        self.assertEqual(self.named("Slack"), "", "not a key as Claude Code makes them")

    def test_a_record_of_another_shape_names_nothing(self):
        for blob in (None, "", "[]", "{not json", '{"mcpOAuth":[1]}', '{"mcpOAuth":null}', "{}"):
            self.assertEqual(signins._apps_named(blob), "", blob)


@unittest.skipUnless(sys.platform == "darwin", "needs macOS's own `security`")
class RealKeychain(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        # Under Library/Keychains, as the login keychain is: only there does macOS keep a partition list per item.
        folder = Path(home.name) / "Library" / "Keychains"
        folder.mkdir(parents=True)
        (Path(home.name) / "Library" / "Preferences").mkdir()
        self.env, self.keychain = {**os.environ, "HOME": home.name}, str(folder / "t.keychain-db")
        for args in (["create-keychain", "-p", PASSWORD], ["set-keychain-settings"], ["unlock-keychain", "-p", PASSWORD]):
            self.assertEqual(self.security([*args, self.keychain]).returncode, 0, args)
        self.addCleanup(self.security, ["delete-keychain", self.keychain])
        self.lines = []
        patch = mock.patch.object(signins, "_security", self.on_this_keychain)
        patch.start()
        self.addCleanup(patch.stop)

    def security(self, args, stdin=None):
        return subprocess.run(["/usr/bin/security", *args], input=stdin, env=self.env, capture_output=True, text=True,
                              timeout=20)

    def on_this_keychain(self, args, stdin=None):
        """The product's own command, with the throwaway keychain named last."""
        if stdin is None:
            return self.security([*args, self.keychain])
        self.lines.append(stdin)
        line = f'{stdin[:-1]} "{self.keychain}"\n'
        self.sent = len(line.encode("utf-8"))
        return self.security(args, line)

    def access(self) -> str:
        """The item's access list and partition list; no secret is printed."""
        out = self.security(["dump-keychain", "-a", self.keychain]).stdout
        return "\n".join(l for l in out[out.index("access:"):].splitlines())

    def test_what_fits_is_written_whole_and_the_rest_leaves_the_old_one(self):
        signins._write(SERVICE, ACCOUNT, record(600), new=True)
        access = self.access()
        self.assertIn("/usr/bin/security (OK)", access)
        self.assertIn("apple-tool:", access)
        for size in (1000, 3500):
            signins._write(SERVICE, ACCOUNT, record(size))
            self.assertEqual(signins._read(SERVICE, ACCOUNT), record(size))
            self.assertEqual(self.access(), access, size)
        # The longest line there is, the throwaway keychain's name counted in it.
        room = signins.LINE_MAX - len(f' "{self.keychain}"')
        full = next(r for r in map(record, range(3500, 4300)) if len(signins._line(SERVICE, ACCOUNT, r)) == room)
        signins._write(SERVICE, ACCOUNT, full)
        self.assertEqual(self.sent, signins.LINE_MAX)
        self.assertEqual((signins._read(SERVICE, ACCOUNT), self.access()), (full, access))
        for c in CASES:     # the real reader takes each shared line as it was meant
            if c.get("secret") and c["line"] not in ("too large", "bad name") and c["secret"].isascii() and c["secret"].isprintable():
                with self.subTest(case=c["case"]):
                    signins._write(SERVICE, ACCOUNT, c["secret"])
                    self.assertEqual(signins._read(SERVICE, ACCOUNT), c["secret"])
        signins._write(SERVICE, ACCOUNT, full)
        asked = len(self.lines)
        for size in (5400, 12000, 60000):
            with self.subTest(size=size), self.assertRaises(signins.TooLarge):
                signins._write(SERVICE, ACCOUNT, record(size))
            self.assertEqual(signins._read(SERVICE, ACCOUNT), full)
        self.assertEqual((len(self.lines), self.access()), (asked, access))


if __name__ == "__main__":
    unittest.main()
