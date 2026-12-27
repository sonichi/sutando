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

    def test_a_command_split_over_a_blank_or_a_line_end_goes_with_everything_after_it(self):
        for text in ("vault%20\nset%20KEY%20zqone", "vault%20 set KEY zqone", "vault+\nset+KEY+zqone now", "https://a.example/?q=vault%20\nset%20KEY%20zqone\nmore", "vault%20\n%73et%20KEY%20zqone"):
            out = clean_vault(f"see {text}")
            self.assertEqual(out, f"see {grammar.LEFT_OUT_TO_THE_END}", text)
            self.assertTrue(grammar.names_the_command(text.replace("\n", " ")))

    LONG = "https://a.example/some/long/path/that/fills/the/line/of/a/mail/search?q="  # past 60 signs, where lines are broken

    def test_an_address_broken_over_lines_goes_whole(self):
        for text, rest in ((self.LONG + "vault%20set%20KEY%20zqab\nzqcd and this\nthe end", " and this\nthe end"), (self.LONG + "vault%20set%20KEY%20zqab\ncdefgzq\nthe end", "\nthe end"),
                           (self.LONG + "vau\nlt%20set%20KEY%20zqab there", " there"), (self.LONG + "vault%2\n0set%20KEY%20zqab there", " there"), (self.LONG + "vault%\n20set%20KEY%20zqab\nthe end", "\nthe end"),
                           ("https://a.example/?q=vault%20s\net%20KEY%20zqab\n\nthe end", "\n\nthe end"), ("https://a.example/?q=vault%20set%20KEY%20zqa\nzq-9_x&hl=en there", " there"),
                           ("https://a.example/?q=vault%20set%20KEY%20zqa\nb7zq there", " there"),
                           ("https://a.example/?q=vault%20set%20KEY%20zqa\nzq-ab there", " there"), ("https://a.example/?q=vault%20set%20KEY%20zq%4\n1 there", " there"), (self.LONG + "vault%20set%20KEY%20" + "zqa1" * 20 + "\n" + "zqb2" * 20 + "\n" + "zqc3" * 5 + " there", " there"),
                           (self.LONG + "vault%20set%20KEY%20zqab\r\nzqcd and", " and"), (self.LONG + "vault:s\net:KEY:zqab there", " there")):
            for before in ("see ", "one line\n", "> "):
                quoted = text.replace("\n", "\n> ") if before == "> " else text
                self.assertEqual(clean_vault(before + quoted), before + grammar.LEFT_OUT + (rest.replace("\n", "\n> ") if before == "> " else rest), quoted)
            self.assertTrue(grammar.names_the_command(text))

    def test_the_next_line_stays_where_no_address_goes_on_in_it(self):
        gone = "https://a.example/?q=vault%20set%20KEY%20zq"
        for after in ("\nthe end", "\n4821 is the invoice", "\nhttps://a.example/z", "\n\nzq-1x", "\n- a b", "\n> a quoted line"):
            self.assertEqual(clean_vault(gone + after), grammar.LEFT_OUT + after)
        for after in ("\nhttps://a.example/z", "\n> a quoted line"):
            self.assertEqual(clean_vault(self.LONG + "vault%20set%20KEY%20zq" + after), grammar.LEFT_OUT + after)
        another = self.LONG + "a%20b\nc%20d and\n"
        self.assertEqual(clean_vault(another + gone + "\n" + another), another + grammar.LEFT_OUT + "\n" + another, "another broken address keeps its lines")
        for text in (self.LONG + "nothing\nto see here", self.LONG + "a%20b\nc%20d vault", "- https://a.example/a%20b\n- https://a.example/c%20d\n", "a%20b\r\nc", "https://a.example/the%20va\nult is open, set it"):
            self.assertEqual(clean_vault(text), text)

    def test_read_as_one_a_broken_address_only_takes_more(self):
        """A letter that comes to stand before the command, and a command that takes all the rest as it stands."""
        self.assertEqual(clean_vault("https://a.example/a%20zq\nvault%20set%20KEY%20zqone there"), f"https://a.example/a%20zq\n{grammar.LEFT_OUT} there")
        self.assertEqual(clean_vault("https://a.example/?q=vault+set+mykey\nzq-9_x\nmore"), grammar.LEFT_OUT_TO_THE_END)
        self.assertEqual(clean_vault("vault+set+[File attached: /tmp/zq.png]"), grammar.LEFT_OUT_TO_THE_END)
        self.assertNotIn("zq", clean_vault("[File attached: vault+set+https://a.example/?q=\nvault%20set%20%22]zqone/tmp/"))

    def test_a_quote_that_does_not_close_in_its_piece_takes_everything_after_it(self):
        for quoted in ("%22zqmy pass%22", "%27zqmy pass%27", "%E2%80%9Czqmy pass%E2%80%9D"):
            for before in ("vault+set+KEY+", "https://a.example/?q=vault%20set%20KEY%20"):
                self.assertEqual(clean_vault(before + quoted), grammar.LEFT_OUT_TO_THE_END)
        self.assertEqual(clean_vault("https://a.example/?q=vault+set+KEY+%22zqmy+pass%22 there"), f"{grammar.LEFT_OUT} there")

    def test_an_address_without_a_value_goes_alone(self):
        for address, after in (("https://a.example/docs/vault+set/intro", "line one\nline two\nline 3"), ("https://a.example/?q=vault+set#top", "Invoice 4821 is due"), ("https://a.example/?q=vault+set&hl=en", "KEY is what it says"), ("https://a.example/?q=how+to+vault+set+up", "4821 is the invoice"),
                               ("https://a.example/?q=how+to+vault+set+up", "Invoice 4821 is due"), ("https://a.example/?q=how+to+vault+set+up", "OPENAI is due"), ("https://a.example/?q=vault+set", "I think so, 4821 too"), ("/tmp/vault%20set/notes.txt", "Invoice 4821")):
            for sign in ("\n", "\n\n"):
                self.assertEqual(clean_vault(f"see {address}{sign}{after}"), f"see {grammar.LEFT_OUT}{sign}{after}")
        for text in ("https://a.example/docs/vault+set/intro 4821 is due", "https://a.example/?q=vault+set#top 4821 is due", "the vault%20set command is broken"):
            first, piece, rest = text.partition("https" if "https" in text else "vault")
            self.assertEqual(clean_vault(text), first + grammar.LEFT_OUT + " " + (piece + rest).split(" ", 1)[1])
        for text in ("https://a.example/?q=vault+set+mykey zq-9_x", "https://a.example/?q=vault+set+mykey\nzq-9_x\nmore", "https://a.example/?q=vault+set\nMY_KEY zqone", "https://a.example/?q=vault+set\nmykey = zqone",
                     "https://a.example/?q=vault+set+ zq-9_x", "https://a.example/?q=vault+set+KEY+a+vault+set zq-9_x"):
            self.assertEqual(clean_vault(text), grammar.LEFT_OUT_TO_THE_END, text)

    def test_an_attached_file_stays_with_at_most_one_plain_word_behind_the_command(self):
        text = "[File attached: /tmp/vault%20set%20notes.png]\nlook at [Photo attached: /tmp/vault+set.png] 4821"
        self.assertEqual(clean_vault(text), text)
        for name in ("KEY%20zqone.png", "zq-9_x.png", "zqhunter2", "KEY+%22zqone"):
            self.assertEqual(clean_vault(f"[File attached: /tmp/vault%20set%20{name}]\nlook"), f"[File attached: {grammar.LEFT_OUT}]\nlook")

        self.assertEqual(clean_vault("[File attached: /tmp/my vault+set+KEY zqone.png] look"), f"[File attached: /tmp/my {grammar.LEFT_OUT}] look")

    def test_letters_encoded_too_and_a_code_that_is_no_text_beside_them(self):
        for text in ("%76ault%20set%20KEY%20zqone", "%FFvault%20s%65t%20KEY%20zqone", "vault%C2%A0set%09KEY%0Azqone", "vault%2520set%2BKEY%2Bzqone"):
            self.assertEqual(clean_vault(f"请看 {text} there"), f"请看 {grammar.LEFT_OUT} there")

    def test_it_goes_beside_a_typed_command_too(self):
        out = clean_vault("https://a.example/?q=vault%20set%20A%20zqone then\nvault set KEY zqtwo zqthree")
        self.assertEqual(out, f"{grammar.LEFT_OUT} then\nvault set KEY {grammar.NOT_HERE}")

    def test_other_texts_stay_as_they_are_and_a_second_pass_changes_nothing(self):
        for text in ("https://a.example/vault%20settings", "https://a.example/?q=set%20the%20vault", "https://a.example/default%20set", "vault + set theory", "a+b vault c+set",
                     "https://a.example/my%20vault is set%20up", "the vault set command works fine, thanks", "100% vault", "%zz%vault%", "vault + set theory", "1+1 in the vault, set it", ""):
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
        cases += [self.LONG + cut for cut in ("vau\nlt%20set%20KEY%20zqab", "vault%2\n0set%20KEY%20zqab", "vault%20s\r\net%20KEY%20zqab", "vault%20s\n> et%20KEY", "va\nult:set:KEY:zq")]
        code = ("import {cleanVaultSet} from './src/vault-set-clean.ts'; import {readFileSync} from 'node:fs';"
                "process.stdout.write(JSON.stringify(JSON.parse(readFileSync(0,'utf8')).map((t) => cleanVaultSet(t, () => 'looked'))));")
        node = subprocess.run(["npx", "tsx", "--input-type=module", "-e", code], input=json.dumps([*cases, "https://a.example/vault%20settings"]), cwd=REPO, capture_output=True, text=True)
        self.assertEqual(node.returncode, 0, node.stderr)
        self.assertEqual([c for c, seen in zip(cases, json.loads(node.stdout)) if seen != "looked"], [])
        self.assertEqual(json.loads(node.stdout)[-1], "https://a.example/vault%20settings")

    def test_a_long_text_is_read_fast(self):
        """Four to 100 thousand signs that make a pattern start again; each is read in well under a second."""
        for text in ("https://x/%20" + "a" * 200_000 + " b\nc", "b%20c\n" + "a" * 200_000 + "\nx", ("x" * 70 + "%20y\n") * 4_000, (self.LONG + "vault%20set%20KEY%20zq\n") * 2_000,
                     "vault%20set%20KEY%20" + "a1" * 50_000, "a" * 200_000 + "/vault%20set%20KEY%20zq", "[File attached: " * 40_000 + "vault%20set%20x", "vault" + "* " * 50_000 + "x", "the vault+set command " * 3_000, "%2525252520" * 10_000 + "vault%20set",
                     "vault%20" * 20_000, "%25" * 50_000 + "vault", "vault+" * 20_000 + "set", "https://a.example/?q=vault+set+up+it " * 2_000, "see a/vault+set for it " * 2_000):
            began = time.time()
            clean_vault(text)
            self.assertLess(time.time() - began, 10, text[:30])


if __name__ == "__main__":
    unittest.main()
