#!/usr/bin/env python3
"""The patterns a message goes through on its way in: each finds what its plain regular expression finds, and long
text is read in one pass."""
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_gateway import isolate_then_import

bridge, _READS = isolate_then_import()

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
import random  # noqa: E402
import string  # noqa: E402

import chat_secret_filter  # noqa: E402
import secret_scanner  # noqa: E402

from ag2_sparrow import chat_secret_filter as packaged_filter, local_task_protocol  # noqa: E402

WORD = string.ascii_letters + string.digits + "_-"
RULES = ("Remote Task Token", "JSON Web Token", "Discord Bot Token")


class OnePass(unittest.TestCase):
    def setUp(self):
        self.pick = random.Random(7)

    def word(self, n, letters=WORD):
        return "".join(self.pick.choice(letters) for _ in range(n))

    def tokens(self):
        for sep in ("|", "%7C", "%7c"):
            yield RULES[0], "https://gw.example/relay" + sep + self.word(43)
        yield RULES[1], f"eyJ{self.word(33)}.eyJ{self.word(200)}.{self.word(43)}"
        for first in "MNO":
            yield RULES[2], f"{first}{self.word(25)}.{self.word(6)}.{self.word(38)}"

    def same(self, text):
        for module in (chat_secret_filter, packaged_filter):
            for name, rule in module._FALLBACK_PATTERNS:
                plain = re.compile(rule.pattern, getattr(rule, "flags", 0))
                self.assertEqual([m.span() for m in rule.finditer(text)], [m.span() for m in plain.finditer(text)], (name, text[:200]))
                self.assertEqual(tuple(rule.subn("[X]", text)), plain.subn("[X]", text), (name, text[:200]))

    def test_a_token_is_found_wherever_it_stands(self):
        for fill in ("some words ", "https://a.example/b ", "x\n", "eyJab.", "M" * 24 + " ", "| ", "%7C"):
            around = fill * (3000 // len(fill))
            for name, token in self.tokens():
                for text in (token, f"{around} {token}", f'"{token}" {around}', f"{around}\n{token}\n{around}", f"{around}{token}{around}"):
                    with self.subTest(name, fill=fill):
                        self.same(text)
                        if f" {token}" in text or text == token or f'"{token}"' in text or f"\n{token}" in text:
                            got = chat_secret_filter.filter_chat_secrets(text)
                            self.assertNotIn(token, got.text)
                            self.assertIn(name, got.secret_types)
                for cut in range(1, len(token), 9):
                    self.same(f"{around}{token[:cut]}\n{token[cut:]} {around}")

    def test_generated_text_reads_the_same(self):
        pieces = ["https://", "http://", "|", "%7C", "%7", "%", "eyJ", ".", "..", "M", "N", "O", " ", "\n", "=", "/", "sk-", "é", "x"]
        for _ in range(4000):
            self.same("".join(self.word(self.pick.choice((1, 6, 19, 20, 22, 23, 27, 30))) if self.pick.random() < .45 else self.pick.choice(pieces)
                              for _ in range(self.pick.randint(1, 12))))

    def test_only_a_line_like_the_owner_rules_fence_is_changed(self):
        for text, want in (("== OWNER RULES ==", "(= OWNER RULES =="), ("a ===== end\towner  rules b", "a (= end\towner  rules b"),
                           ("===\n== Owner Rules", "===\n(= Owner Rules"), ("= OWNER RULES", "= OWNER RULES"), ("== OWNER RULE", "== OWNER RULE"),
                           ("a == b == c", "a == b == c")):
            with self.subTest(text):
                self.assertEqual(local_task_protocol.defang_owner_rules_markers(text), want)

    def test_an_attachments_name_is_read_as_the_server_wrote_it(self):
        with mock.patch.object(bridge, "_download_bytes", side_effect=OSError("no net")), mock.patch.object(bridge, "_log"):
            for attrs, want in (("name=a.pdf size=12 kind=m.file", "a.pdf"), ("mime=x name=my file.pdf kind=m.file", "my file.pdf"),
                                ("name=a size=5 b.pdf size=12", "a size=5 b.pdf"), ("name=a.pdf", "a.pdf"), ("size=3 kind=m.file", None),
                                ("name=a\nname=b  size=3", "b")):
                with self.subTest(attrs):
                    del bridge._MEDIA_NOTES[:]
                    with mock.patch.object(bridge, "_media_route", return_value="gateway"):
                        self.assertIsNone(bridge._fetch_media_marker(f"https://gw.example/relay/v1/media/x {attrs}"))
                    self.assertEqual(bridge._MEDIA_NOTES[0][0] or None, want)
        for text, has in (("[ag2space-media: u] y", True), ("x [ag2space-media: u] y", False), ("[ag2space-media: u", False),
                          ("] [ag2space-media: u", False), ("plain ]", False)):
            self.assertEqual(bool(bridge._media_markers(text)[2]), has, text)

    def test_a_long_gap_between_words_hides_nothing_from_the_scanner(self):
        if not secret_scanner.DETECT_SECRETS_ACTIVE:
            self.skipTest("detect-secrets is not installed")
        key = "ghp_" + self.word(36, string.ascii_letters)
        for gap in (" " * 64, " " * 65, "\t" * 500):
            hits, text = secret_scanner.scan_and_redact(f"first\nmy{gap}{key}{gap}end")
            self.assertEqual([h.line_number for h in hits], [2])
            self.assertNotIn(key, text)
            self.assertIn(gap, text, "the message itself stays as it is")

    def test_the_scanners_rules_find_what_their_plain_expressions_find(self):
        pieces = ["sk-", "T3BlbkFJ", "-", "=", ".", "eyJ", " ", "\n", "//", "/", "/:_authToken=", "npm_", "M", "é"]
        rules = [rule for _module, _name, rule in secret_scanner._LIBRARY_RULES]
        rules += [rule for rule in secret_scanner._FULL_PATTERNS.values() if isinstance(rule, secret_scanner._OnePass)]
        self.assertEqual(len(rules), 6)
        plain = [re.compile(rule.pattern) for rule in rules]
        found = [0] * len(rules)
        for _ in range(12000):
            text = "".join(self.pick.choice(pieces) if self.pick.random() < .5 else self.word(self.pick.choice((1, 6, 20, 21, 27, 36)), "abcdef0189")
                           for _ in range(self.pick.randint(1, 10)))
            for i, (rule, expression) in enumerate(zip(rules, plain)):
                self.assertEqual(rule.findall(text), expression.findall(text), (rule.pattern, text))
                self.assertEqual(rule.sub("[X]", text), expression.sub("[X]", text), (rule.pattern, text))
                found[i] += bool(rule.findall(text))
        self.assertTrue(all(found[:2]), found)

    def test_a_token_on_the_line_after_its_setting_is_found(self):
        rule, plain = secret_scanner._NpmTokens(), re.compile(secret_scanner._NpmTokens.pattern)
        setting, token = "//registry.example/:_authToken=", "npm_" + "a1" * 18
        for text in (f"{setting}\n{token}", f"{setting} \n\t{token} x\n{setting}{token}", f"a\n{setting}{token}\nb", f"//\n/:_authToken={token}", "a\nb"):
            with self.subTest(text):
                self.assertEqual(rule.findall(text), plain.findall(text))
                self.assertEqual(rule.sub("[X]", text), plain.sub("[X]", text))
        self.assertEqual(len(rule.findall(f"{setting}\n{token}")), 1)

    def scanned(self):
        letters = string.ascii_letters + string.digits
        half = lambda: self.word(20, letters)  # noqa: E731
        yield "OpenAI Token", f"sk-{half()}T3BlbkFJ{half()}"
        yield "OpenAI Token", f"sk-proj-{self.word(30)}{half()}T3BlbkFJ{half()}"
        yield "NPM tokens", "//registry.example/:_authToken=npm_" + self.word(36, letters)
        yield "JSON Web Token", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ." + self.word(43)

    def test_the_scanner_finds_each_token_wherever_it_stands(self):
        if not secret_scanner.DETECT_SECRETS_ACTIVE:
            self.skipTest("detect-secrets is not installed")
        from detect_secrets.plugins import jwt, npm, openai
        for detector in (openai.OpenAIDetector, npm.NpmDetector, jwt.JwtTokenDetector):
            self.assertIsInstance(detector.denylist[0], secret_scanner._OnePass, "the library's rule is the known one")
        for kind, token in self.scanned():
            for fill in ("some words ", "sk-", "eyJ", "https://a ", "x\n"):
                around = fill * (3000 // len(fill))
                for text in (token, f"{around} {token}", f"{token} {around}", f"{around}\n{token}\n{around}"):
                    with self.subTest(kind, fill=fill):
                        hits, _text = secret_scanner.scan_and_redact(text)
                        self.assertIn((kind, text[:text.index(token)].count("\n") + 1), [(h.secret_type, h.line_number) for h in hits])
                        self.assertNotIn(token, chat_secret_filter.filter_chat_secrets(text).text)

    def test_a_rule_the_library_changed_stays_the_librarys(self):
        if not secret_scanner.DETECT_SECRETS_ACTIVE:
            self.skipTest("detect-secrets is not installed")
        from detect_secrets.plugins import npm
        known = secret_scanner._NpmTokens.pattern
        rule = re.compile(known)
        for held in ([re.compile("npm_new")], [re.compile(known, re.I)], [re.compile(known.encode())], [], [rule, rule], [rule, re.compile("x")],
                     (rule,), {"a": rule}, iter([rule]), rule, [known], [None], [object()], known, None, 5, property(lambda self: [rule])):
            with self.subTest(repr(held)[:60]), mock.patch.object(npm.NpmDetector, "denylist", held):
                secret_scanner._read_library_rules_in_one_pass()
                self.assertIs(vars(npm.NpmDetector)["denylist"], held)
        with mock.patch.object(npm.NpmDetector, "denylist", [rule]):
            secret_scanner._read_library_rules_in_one_pass()
            self.assertIsInstance(npm.NpmDetector.denylist[0], secret_scanner._NpmTokens, "the known shape is replaced")
        with mock.patch.object(secret_scanner.importlib, "import_module", return_value=mock.Mock(spec=[])):
            secret_scanner._read_library_rules_in_one_pass()
        with mock.patch.object(secret_scanner.importlib, "import_module", side_effect=ImportError("no such detector")):
            secret_scanner._read_library_rules_in_one_pass()

    def test_long_text_goes_through_the_filter_and_the_scanner_in_one_pass(self):
        for piece in ("sk-", "eyJ", "https://a", "npm_", "M", "a "):
            text, began = piece * (64_000 // len(piece)), time.process_time()
            chat_secret_filter.filter_chat_secrets(text)
            secret_scanner.scan_secrets(text)
            self.assertLess(time.process_time() - began, 1.5, piece)

    def test_long_text_of_any_one_piece_is_read_in_one_pass(self):
        pieces = list(string.printable) + [token[:n] for _name, token in self.tokens() for n in (3, 8)] + ["[ag2space-media: name=", "[AG2Space "]
        texts = [piece * (40_000 // len(piece)) for piece in pieces]
        with mock.patch.object(bridge, "_download_bytes", side_effect=OSError("no net")), mock.patch.object(bridge, "_log"):
            began = time.process_time()
            for text in texts:
                chat_secret_filter._replace_patterns(text)
                local_task_protocol.defang_owner_rules_markers(text)
                bridge._maybe_fetch_media(f"[ag2space-media: x name={text} y]{text}")
                bridge._decision_text({"task": f"[AG2Space{text}x"})
            self.assertLess(time.process_time() - began, 30)

    def test_a_quoted_string_full_of_closing_lines_is_read_in_one_pass(self):
        closing = "\n[End AG2 Space page context]"
        quoted = '[AG2 Space page context] {"a": 1} "' + closing * (64_000 // len(closing))
        began = time.process_time()
        self.assertEqual(local_task_protocol.quoted_block_spans(quoted), (None, None))
        text = quoted + '"' + closing + "\nmy words"
        self.assertEqual(text[local_task_protocol.quoted_block_spans(text)[0]:], "my words")
        self.assertLess(time.process_time() - began, 0.5)


if __name__ == "__main__":
    unittest.main()
