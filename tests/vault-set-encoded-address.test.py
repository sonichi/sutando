#!/usr/bin/env python3
"""An address or a file name that names the vault command in encoded form is left out whole, in every text that is cleaned.

Every value is made up and carries the mark `zq`; no Keychain is opened.
Run: python3 tests/vault-set-encoded-address.test.py
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, quote_plus

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import vault_intercept, vault_set_grammar as grammar  # noqa: E401, E402
from task_body_guard import clean_vault  # noqa: E402

TYPED = ("vault set KEY zqone", "vault set KEY zqtwo zqwords", 'vault set KEY "zqmy pass"', "vault set KEY=zqone", "vault set: KEY zqone",
         "vault  set KEY zqone", "vault\nset KEY zqone", "Vault Set KEY zq(one)'s!", "please vault set KEY zqone", "请vault set KEY zqone", "ＶＡＵＬＴ　ｓｅｔ KEY zqone")
WAYS = {"%20": quote, "+": quote_plus, "%20 twice": lambda t: quote(quote(t)), "+ inside another address": lambda t: quote("https://b.example/?q=" + quote_plus(t), safe="")}
PLACES = ("https://a.example/search?q={}", "https://a.example/search?q={}&hl=en#top", "/Users/me/Downloads/{}.html", "{}")


class Encoded(unittest.TestCase):
    def setUp(self):
        """No test here may start `security`: the module that would has no way to start any program."""
        guard = patch.object(vault_intercept, "subprocess")
        self.addCleanup(guard.stop)
        self.started = guard.start()
        self.addCleanup(lambda: self.started.run.assert_not_called())

    def test_the_whole_piece_goes_and_the_text_around_it_stays(self):
        for typed in TYPED:
            for way, encode in WAYS.items():
                for place in PLACES:
                    piece = place.format(encode(typed))
                    with self.subTest(piece=piece, way=way):
                        self.assertEqual(clean_vault(f"look at\n{piece} and this\nthe end"), f"look at\n{grammar.LEFT_OUT} and this\nthe end")
                        self.assertTrue(grammar.names_the_command(piece))

    def test_it_may_stand_in_a_title_a_link_a_quote_or_a_list(self):
        for before, after in (("top_window_title: ", " - A Browser"), ("[Image: ", "]"), ("[a link](", ")"), ('"', '"'), ("<", ">"), ("看", ""), ("- one\n- ", "\n- three")):
            out = clean_vault(f"{before}https://a.example/?q=vault%20set%20KEY%20zqone{after}")
            self.assertNotIn("zq", out)
            self.assertTrue(out.startswith(before + grammar.LEFT_OUT), out)
        self.assertEqual(clean_vault("https://a.example/vault+set+A+zq1 x https://a.example/vault+set+B+zq2 y"), f"{grammar.LEFT_OUT} x {grammar.LEFT_OUT} y")

    def test_a_command_joined_to_an_address_behind_it_goes_with_it(self):
        for piece in ("vault%20set%20KEY%20zqone,https://a.example/", "vault+set+KEY+https://zqone:zqtwo@a.example/", "x=vault%20set%20KEY%20zq://zqone"):
            self.assertEqual(clean_vault(f"see {piece} there"), f"see {grammar.LEFT_OUT} there")

    def test_where_the_value_may_follow_the_address_everything_after_it_goes(self):
        for text in ("vault%20set KEY zqone\nzqtwo", "vault+set+KEY zqone", "https://a.example/?q=vault%20set%20KEY zqone zqtwo", 'vault+set+KEY+"zqone zqtwo"',
                     "https://a.example/?q=vault%20set\nKEY zqone", "vault%20set%20zqone zqtwo"):
            self.assertEqual(clean_vault(f"look: {text}"), f"look: {grammar.LEFT_OUT_TO_THE_END}", text)
        self.assertEqual(clean_vault("vault+set+KEY zqone\n[File attached: /tmp/a.png]"), f"{grammar.LEFT_OUT_TO_THE_END} [File attached: /tmp/a.png]")
        self.assertEqual(clean_vault("see https://a.example/docs/vault+set for how it works"), f"see {grammar.LEFT_OUT} for how it works")

    def test_it_goes_beside_a_typed_command_too(self):
        out = clean_vault("https://a.example/?q=vault%20set%20A%20zqone then\nvault set KEY zqtwo zqthree")
        self.assertEqual(out, f"{grammar.LEFT_OUT} then\nvault set KEY {grammar.NOT_HERE}")

    def test_other_texts_stay_as_they_are_and_a_second_pass_changes_nothing(self):
        for text in ("https://a.example/vault%20settings", "https://a.example/?q=set%20the%20vault", "https://a.example/default%20set", "vault + set theory", "a+b vault c+set",
                     "https://a.example/my%20vault is set%20up", "the vault set command works fine, thanks", "100% vault", "%zz%vault%", ""):
            self.assertEqual(clean_vault(text), text)
            self.assertFalse(grammar.names_the_command(text) and "command" not in text, text)
        for typed in TYPED:
            once = clean_vault(f"look https://a.example/?q={quote(typed)} there")
            self.assertEqual(clean_vault(once), once)

    def test_nothing_is_stored_from_an_address_and_a_typed_value_is_stored_as_typed(self):
        kept = {}
        with patch.object(vault_intercept, "_store_in_keychain", side_effect=lambda key, value: kept.update({key: value})) as store:
            out = vault_intercept.intercept_vault_commands("https://a.example/?q=vault%20set%20KEY%20zqone")
            self.assertEqual((out.text, out.stored, store.call_count), (grammar.LEFT_OUT, [], 0))
            out = vault_intercept.intercept_vault_commands('vault set HOOK "https://a.example/?q=vault%20set%20KEY%20zqone"')
        self.assertEqual((kept, out.stored), ({"HOOK": "https://a.example/?q=vault%20set%20KEY%20zqone"}, ["HOOK"]))
        self.assertNotIn("zq", out.text)

    def test_the_two_programs_that_call_it_from_outside_clean_it(self):
        piece = "https://a.example/?q=" + quote(TYPED[1])
        shell = subprocess.run([sys.executable, str(REPO / "src/task_body_guard.py"), "clean-vault"], input=piece, capture_output=True, text=True, check=True)
        self.assertEqual(shell.stdout, grammar.LEFT_OUT)
        cases = [place.format(encode(typed)) for typed in TYPED for encode in WAYS.values() for place in PLACES]
        code = ("import {cleanVaultSet} from './src/vault-set-clean.ts'; import {readFileSync} from 'node:fs';"
                "process.stdout.write(JSON.stringify(JSON.parse(readFileSync(0,'utf8')).map((t) => cleanVaultSet(t, () => 'looked'))));")
        node = subprocess.run(["npx", "tsx", "--input-type=module", "-e", code], input=json.dumps([*cases, "https://a.example/vault%20settings"]), cwd=REPO, capture_output=True, text=True)
        self.assertEqual(node.returncode, 0, node.stderr)
        self.assertEqual([c for c, seen in zip(cases, json.loads(node.stdout)) if seen != "looked"], [])
        self.assertEqual(json.loads(node.stdout)[-1], "https://a.example/vault%20settings")

    def test_a_long_text_is_read_fast(self):
        for text in ("vault%20" * 20_000, "%25" * 50_000 + "vault", "vault+" * 20_000 + "set", "https://a.example/?q=vault+set+up+it " * 2_000, "see a/vault+set for it " * 2_000):
            began = time.time()
            clean_vault(text)
            self.assertLess(time.time() - began, 5, text[:30])


if __name__ == "__main__":
    unittest.main()
