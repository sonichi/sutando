#!/usr/bin/env python3
"""A `vault set` typed in a chat leaves nothing of its value: not in the task file, a log, a reply or any other
file, whatever its shape, whoever sent it, and whatever fails while it is stored.

Each case goes in at every bridge's own handler (_helpers/chat_bridges.py). Every value is made up and carries
the mark `zq`, which nothing else does; no real Keychain is opened and nothing is sent.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import io
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers import chat_bridges as chat
from _helpers.chat_bridges import Message, deliver, held
from _helpers.vault_shapes import CODE, MARK, REFUSED

import owner_activity
import vault_set_grammar as grammar

REPO = Path(__file__).resolve().parent.parent
OWNER_ONLY = {"telegram"}  # everyone Telegram lets in is the owner

QUOTES = ["「", "」", '"', "'", "`", "\u201c", "\u201d", "\u2018", "\u2019", "", "", ""]
# One quoted text, so stored as typed.
STORED = {
    "straight": ('"zqmy pass phrase"', "zqmy pass phrase"),
    "curly": ("“zqmy pass phrase”", "zqmy pass phrase"),
    "curly single": ("‘zqmy pass phrase’", "zqmy pass phrase"),
    "low and high": ("„zqmy pass phrase“", "zqmy pass phrase"),
    "angle": ("«zqmy pass phrase»", "zqmy pass phrase"),
    "single": ("'zqmy pass phrase'", "zqmy pass phrase"),
    "backtick": ("`zqmy pass phrase`", "zqmy pass phrase"),
    "corner": ("「zqmy pass phrase」", "zqmy pass phrase"),
    "double corner": ("『zqmy 密码 phrase』", "zqmy 密码 phrase"),
    "full-width": ("＂zqmy pass phrase＂", "zqmy pass phrase"),
}
MENTION = "the vault set command works fine, thanks"
# Texts about the command, in which nothing can be a value; what follows them stays when it is ordinary text too.
MENTIONS = ("what does vault set do?", "What does the `vault set` command do?", "how does `vault set KEY` work?",
            "A cut inside `vault set KEY ` leaves the value in the task file (reproduced with a made-up value).",
            "It lost its words where it quoted `vault set KEY VALUE` in the middle.")
# Of these a next line stays as before, whatever it holds: other words stand after the name.
MENTIONS_BEFORE = ("What does the `vault set` command do?",)


@contextlib.contextmanager
def no_security():
    away = chat.BOX / "bin" / "security.away"
    program = chat.BOX / "bin" / "security"
    program.rename(away)
    try:
        with patch.dict(os.environ, {"PATH": str(chat.BOX / "bin")}):
            yield
    finally:
        away.rename(program)


class EveryBridge(unittest.TestCase):
    def nothing_left(self, name, message, words=()):
        task, rest = deliver(name, message)
        self.assertTrue(task, f"{name}: the message is still answered")
        for mark in (MARK, CODE):
            self.assertNotIn(mark, task, f"{name}: the task file")
            self.assertNotIn(mark, rest, f"{name}: a log, a reply or another file")
        for word in words:
            self.assertIn(word, task, name)
        return task

    def test_a_value_that_cannot_be_told_apart_is_refused_and_leaves_nothing(self):
        for name in chat.BRIDGES:
            for case, text in REFUSED.items():
                with self.subTest(bridge=name, case=case):
                    task = self.nothing_left(name, Message(f"first line\n{text}\nzqlast line"), ["first line"])
                    self.assertTrue(grammar.UNREADABLE in task or grammar.UNRECOGNISED in task, task)
        self.assertEqual([p.name for p in chat.STORE.glob("item.*")], [])

    def test_the_same_from_someone_who_is_not_the_owner(self):
        for name in set(chat.BRIDGES) - OWNER_ONLY:
            for case, text in {**REFUSED, **{k: f"vault set KEY {v}" for k, (v, _) in STORED.items()}}.items():
                with self.subTest(bridge=name, case=case):
                    self.nothing_left(name, Message(f"{text}\nzqlast line", owner=False), ["non-owner tier"])
        self.assertEqual([p.name for p in chat.STORE.glob("item.*")], [])

    def test_a_quoted_value_is_stored_whole_and_leaves_nothing(self):
        for name in chat.BRIDGES:
            for n, (case, (typed, value)) in enumerate(STORED.items()):
                with self.subTest(bridge=name, case=case):
                    key = f"{name.upper().replace('-', '_')}_{n}"
                    self.nothing_left(name, Message(f"vault set {key} {typed}\nand then restart"),
                                      [f"vault set {key} [STORED-IN-KEYCHAIN]", "and then restart"])
                    self.assertEqual(held(key), value)
        self.forget()

    def test_several_commands_are_each_handled_until_one_is_refused(self):
        for name in chat.BRIDGES:
            text = 'vault set A_KEY "zqone"\nkeep this\n`vault set B_KEY "zqtwo words".`\nand this\nvault set C_KEY zqa zqb\nvault set D_KEY "zqc"'
            task = self.nothing_left(name, Message(text), ["keep this", "and this", "vault set A_KEY [STORED-IN-KEYCHAIN]",
                                                          "vault set B_KEY [STORED-IN-KEYCHAIN]", "vault set C_KEY [VAULT-NOT-STORED]"])
            self.assertEqual((held("A_KEY"), held("B_KEY"), held("D_KEY"), "D_KEY" in task), ("zqone", "zqtwo words", None, False))
            self.forget()

    def test_a_sentence_that_mentions_the_command_stays(self):
        for name in chat.BRIDGES:
            for owner in (True, False):
                if owner or name not in OWNER_ONLY:
                    self.assertIn(MENTION, deliver(name, Message(MENTION, owner=owner))[0], name)

    def test_a_message_that_only_mentions_the_command_keeps_the_message_quoted_after_it(self):
        for name in chat.BRIDGES:
            for text in MENTIONS:
                for owner in (True, False):
                    if owner or name not in OWNER_ONLY:
                        with self.subTest(bridge=name, text=text, owner=owner):
                            task, _rest = deliver(name, Message(text, quoted="Please book the dentist", owner=owner))
                            self.assertIn(text, task)
                            self.assertIn("Please book the dentist", task)

    def test_a_quoted_or_earlier_message_is_cleaned(self):
        for name in chat.BRIDGES:
            for case, text in {**REFUSED, "a well formed command": 'vault set QUOTED_KEY "zqmy pass"'}.items():
                with self.subTest(bridge=name, case=case):
                    self.nothing_left(name, Message("yes, do that", quoted=f"quoted words\n{text}"),
                                      ["yes, do that", "quoted words"])
        self.assertIsNone(held("QUOTED_KEY"))

    def test_an_edited_message_is_handled_as_a_new_one(self):
        for name in ("discord", "sspace", "sspace-package"):  # Slack and Telegram drop edits
            for case, text in REFUSED.items():
                with self.subTest(bridge=name, case=case):
                    self.nothing_left(name, Message(text, edited=True), ["vault set "])

    def test_a_store_that_cannot_be_started_is_answered_and_leaves_nothing(self):
        for name in chat.BRIDGES:
            with self.subTest(bridge=name), no_security():
                self.nothing_left(name, Message('vault set KEY "zqmy pass"\nAlso call Bob at 3'),
                                  ["VAULT-STORE-FAILED", "nothing was written", "Also call Bob at 3"])

    def test_a_busy_store_loses_only_the_value(self):
        import vault_intercept
        with patch.object(vault_intercept, "_store_in_keychain", side_effect=vault_intercept.VaultBusy("zq")):
            for name in chat.BRIDGES:
                self.nothing_left(name, Message('vault set KEY "zqmy pass"\nAlso call Bob at 3'),
                                  ["nothing was written", "Also call Bob at 3"])

    def test_a_request_that_goes_with_the_value_is_said_to_be_gone(self):
        for name in chat.BRIDGES:
            task = self.nothing_left(name, Message("vault set KEY zqword1\nAlso call Bob at 3"),
                                     ["Everything after the command was removed too: say so"])
            self.assertNotIn("Bob", task)

    def test_an_empty_value_takes_what_follows_and_says_so(self):
        for name in chat.BRIDGES:
            self.nothing_left(name, Message('vault set KEY ""\nzqhunter2 again'), [grammar.EMPTY])
        self.assertIn("everything after the command was removed", grammar.EMPTY)

    def test_the_log_line_of_a_missing_scanner_says_no_name_that_may_be_the_value(self):
        import types
        import vault_intercept
        out, scanner = io.StringIO(), types.ModuleType("secret_scanner")
        scanner.DETECT_SECRETS_ACTIVE, scanner.install_hint, scanner.scan_secrets = False, lambda python: "a hint", None
        with patch.dict(sys.modules, {"secret_scanner": scanner}), contextlib.redirect_stdout(out):
            result = vault_intercept.intercept_vault_commands("vault set zqname1 zqword")
        self.assertIn("vault set [name]", out.getvalue())
        self.assertNotIn(MARK, out.getvalue() + result.text + str(result.failed))

    def test_a_names_list_that_cannot_be_written_says_stored_but_not_listed(self):
        blocked = chat.INDEX.with_name(chat.INDEX.name + ".tmp")
        blocked.mkdir(parents=True)
        self.addCleanup(blocked.rmdir)
        for name in chat.BRIDGES:
            with self.subTest(bridge=name):
                key = f"UNLISTED_{name.upper().replace('-', '_')}"
                self.nothing_left(name, Message(f'vault set {key} "zqmy pass"'), ["STORED-IN-KEYCHAIN", "not listed"])
                self.assertEqual(held(key), "zqmy pass")
        self.forget()

    def test_any_other_failure_leaves_nothing_either(self):
        import vault_intercept
        for error in (UnicodeError("zq"), KeyError("zq"), RuntimeError("zq")):
            with patch.object(vault_intercept, "_store_in_keychain", side_effect=error):
                for name in chat.BRIDGES:
                    self.nothing_left(name, Message('vault set KEY "zqmy pass"'), ["VAULT-STORE-FAILED"])

    def forget(self):
        for path in chat.STORE.glob("item.*"):
            path.unlink()


class Grammar(unittest.TestCase):
    def test_next_to_letters_outside_a_to_z_it_is_read_as_anywhere_else(self):
        for text, stays in (("请vault set KEY “zqmy pass”\n然后重启", "请vault set KEY {}\n然后重启"),
                            ("请ＶＡＵＬＴ　ＳＥＴ　ＫＥＹ　「zqmy pass」", "请vault set KEY {}"),
                            ("/vault-set KEY 'zqmy pass'", "/vault set KEY {}"),
                            ("これをvault: set KEY \"zqmy pass\"\nThanks", "これをvault set KEY {}\nThanks")):
            seen = []
            out = grammar.replace_commands(text, lambda c: seen.append((c.key, c.value)) or "vault set KEY {}")
            self.assertEqual((out, seen), (stays, [("KEY", "zqmy pass")]), text)
        for text in ("请问vault set怎么用？", "使用「vault set」保存", "请问什么是vault set。", "the vault-set command works fine",
                     "open tests/vault-set-whole-line.test.py and src/vault-set.py", "vault_set_grammar.py has it", "设置vault settings",
                     "the default vault: settings", "tests of secret-vault-set-up"):
            self.assertEqual(grammar.redact_vault_commands(text), text)

    def test_cleaning_a_cleaned_text_changes_nothing(self):
        import vault_intercept
        for text in [*REFUSED.values(), 'vault set K "a b"\nand more', "vault set KEY unknownvalue1", 'vault set K ""']:
            with patch.object(vault_intercept, "_store_in_keychain"):
                handled = vault_intercept.intercept_vault_commands(text)
                again = vault_intercept.intercept_vault_commands(handled.text)
            self.assertEqual((again.text, again.stored, again.failed), (handled.text, [], []), text)
            for cleaned in (handled.text, grammar.redact_vault_commands(text)):
                self.assertEqual(grammar.redact_vault_commands(cleaned), cleaned, text)

    def test_only_a_sentence_of_plain_words_that_names_no_secret_is_a_mention(self):
        for text in (MENTION, f"{MENTION}\nmy number is 5550100", "can the vault set command replace one?", "how do I use vault set KEY",
                     "how does vault set work?\nThanks", "I ran vault_set_grammar.py", "Is that a vault set?\nMy number is 5550100",
                     "I opened the vault\nset the table and sat down", "can you do a vault set?\nThanks", 'use "vault set" to store it', "how do I use vault set API_KEY_2", "is that a vault set", "read \U0001f468\u200d\U0001f4bb the vault set docs"):
            self.assertEqual(grammar.redact_vault_commands(text), text)
        for text in ("vault set thing zqworks", "@bot vault set thing zqworks", "- vault set thing zqworks", "user: vault set my zqwords",
                     "try vault set thing zqhunter2", "try vault set thing zqHuNtEr", "try vault set KEY zqword", "try vault set thing\nzqhunter2",
                     *(f"try vault set {name} zqplain zqwords" for name in ("password", "passphrase", "passcode", "pass", "pin", "secret", "token", "key", "code"))):
            self.assertNotIn(MARK, grammar.redact_vault_commands(text), text)

    def test_a_mention_keeps_the_ordinary_text_after_it(self):
        after = ("Please book the dentist", "Thanks", "It stores a secret in the Keychain, for you.", "assistant: It stores a secret.\nuser: Please book the dentist",
                 "[Replying to @owner: Please book the dentist]", "and at 10:30 we meet, see #12", "see `src/made-up.ts` and `renderItems()` in the call")
        for mention in MENTIONS:
            for text in after:
                self.assertEqual(grammar.redact_vault_commands(f"{mention}\n{text}"), f"{mention}\n{text}")

    def test_what_may_hand_over_a_value_after_a_mention_is_removed(self):
        after = ("zqhunter2", "KEY zqhunter2", "KEY zqcorrect", "OPENAI_API_KEY zqcorrect zqhorse", "wifi zqcorrect zqhorse", "zqcorrect zqhorse zqbattery zqstaple",
                 "user: KEY zqhunter2", "assistant: Which one?\nuser: zqcorrect zqhorse", "the password is zqcorrect zqhorse", "it is my secret zqcorrect",
                 'the thing is "zqcorrect zqhorse"', "use zqHuNtEr for the wifi", "the thing = zqcorrect", "for the wifi it is zq-9_x", "the thing is 84211234 zqcorrect",
                 "it is `zqcorrect` in the end", "zqcorrect it is", "the zqcorrect zqhorse", "`zqcorrect`", "[Replying to @owner: zqcorrect zqhorse]", "take `zqcorrect2` for the wifi", "the value is `zqcorrect`", f"I got the {CODE} today")
        for mention in set(MENTIONS) - set(MENTIONS_BEFORE):
            for text in after:
                if "`" not in mention and text in ("wifi zqcorrect zqhorse", "zqcorrect zqhorse zqbattery zqstaple", "assistant: Which one?\nuser: zqcorrect zqhorse",
                                                    "zqcorrect it is", "the zqcorrect zqhorse"):
                    continue  # after a sentence without code a next line of plain words stayed before, too
                out = grammar.redact_vault_commands(f"{mention}\n{text}")
                self.assertNotRegex(out, "zq|ZQ", f"{mention}\n{text}")
        for text in ("please use `vault set KEY` zqcorrect zqhorse", "please use `vault set KEY`: zqcorrect zqhorse", "please use `vault set KEY` with zqcorrect zqhorse",
                     "please use `vault set KEY`, zqcorrect zqhorse", "please use `vault set KEY` and zqcorrect", "please use `vault set KEY zqcorrect`", "please use `vault set KEY zqcorrect` in the chat",
                     "please use `vault set KEY` in zqcorrect zqhorse", "please use `vault set KEY` do zqcorrect?", "A cut inside `vault set KEY ` leaves zqhunter2 in the file", "please use vault set KEY zqcorrect zqhorse in the file",
                     "what does vault set KEY zqcorrect do?", "what if you vault set KEY zqcorrect?", "what does vault set do with zqhunter2?", "`vault set KEY` zqcorrect",
                     "what do you say, vault set wifi zqhunter2?"):
            self.assertNotRegex(grammar.redact_vault_commands(text), "zq|ZQ", text)

    def test_of_random_lines_a_copy_keeps_the_whole_or_nothing_after_the_command(self):
        """A command either stays, as a mention with no digit, bracket or equals sign on its line, or all after it goes."""
        import random
        pick = random.Random(11).choice
        words = ["zqword1", "zqplain", "zqPlain", "zq-9_x", "zqend.", "{", "[zq"]
        for _ in range(20000):
            text = "".join([
                pick(["", "please ", "can you do a ", "> ", "**", "`", 'use "', "the ", "1. ", "user: ", "请", "これを", "이것을", "/"]),
                "vault", pick([" ", "  ", "\u00a0", "\n", "** ", "-", ": ", "　"]), "set", pick([" ", " ", "　", "：", "密码", ": ", ":", ", ", "=", "** ", "` ", '" ', "\n", "-", "/"]),
                pick(["KEY", "API_KEY", "MY KEY", '"KEY"', "ZQNAME7", "password", "thing", "zqname1", "", "`KEY`"]), pick([" ", "=", " = ", "\n", "", "　", "＝", "为"]),
                pick(QUOTES), pick([" ", "\n"]).join(pick(words) for _ in range(pick([1, 2, 3]))), pick(QUOTES),
                pick(["", "\nzqlast line", "\nAPI_KEY zqvalue9", " vault set B_KEY zqb2", "\nset KEY zqset3", " and zqmore", "谢谢", "。", "\n然后重启zqend"])])
            text = text.replace("vault-set-", "vault-set ")  # that would be the name of a file
            out = grammar.redact_vault_commands(text)
            line = text[text.index("vault"):].split("set", 1)[1].split("\n")[0]
            kept = text[:text.index("vault")] + "vault" + text[text.index("vault") + 5:].split("set", 1)[0] + "set" + line
            if out.startswith(kept):
                self.assertNotRegex(line, r"[0-9{\[=]", text)
            answer = out.find(grammar.NOT_OWNER)
            self.assertNotRegex(out[answer:] if answer >= 0 else "", "zq|ZQ", text)
            self.assertTrue(answer >= 0 or out == text, text)
            self.assertEqual(grammar.redact_vault_commands(out), out, text)

    def test_formatting_closed_after_the_value_is_no_part_of_it(self):
        for text, value in (("`vault set KEY zqword`", "zqword"), ("**vault set KEY zqword**", "zqword"), ('_vault set KEY "zqa b"_', "zqa b"),
                            ("||vault set KEY zqword||", "zqword"), ("**`vault set KEY zqword`**", "zqword"), ("vault set KEY zqword*", "zqword*")):
            seen = []
            self.assertEqual(grammar.replace_commands(text, lambda c: seen.append(c) or "X"), "X", text)
            self.assertEqual([(c.key, c.value) for c in seen], [("KEY", value)], text)

    def test_a_name_that_may_be_the_value_is_not_said_back(self):
        for text in ("vault set zqhunter2", "vault set zqhunter2 again", "vault set sk-zq1 now", "vault set \u201czqa b\u201d",
                     "vault set KEY1 x", f"vault set {CODE}", "vault set ABCDEFGHIJKLM"):
            self.assertIn("vault set [name] ", grammar.redact_vault_commands(text))
        for name in ("KEY", "API_KEY", "OPENAI_KEY_2", "A_1"):
            self.assertIn(f"vault set {name} [", grammar.redact_vault_commands(f"vault set {name} zqword"))

    def test_an_attached_file_on_the_line_stays_and_is_no_part_of_the_value(self):
        for file in ("[File attached: /tmp/a b.pdf]", "[Photo attached: /tmp/a.png]", "[remote-media: https://example.org/m/1 mime=image/png]"):
            for text, value in ((f"vault set KEY zqword {file}", "zqword"), (f"vault set KEY zqtwo zqwords {file}", None),
                                (f'vault set KEY "zqnever {file}', None), (f'vault set KEY "zqa b" {file}', "zqa b")):
                seen = []
                out = grammar.replace_commands(text, lambda c: seen.append(c.value) or "X")
                self.assertEqual((out, seen), (f"X {file}", [value]), text)

    def test_a_long_message_is_read_in_time(self):
        import time
        began = time.monotonic()
        for text in ('vault set K "' * 4000, "@a" * 30000 + " vault set k v", "vault set K v " * 4000, "vault set k " + "a-" * 20000):
            grammar.redact_vault_commands(text)
        self.assertLess(time.monotonic() - began, 5)

    def test_the_package_has_the_same_file(self):
        self.assertEqual((REPO / "src/vault_set_grammar.py").read_text(),
                         (REPO / "packages/ag2-sparrow/ag2_sparrow/vault_set_grammar.py").read_text())

    def test_the_package_alone_uses_the_one_grammar(self):
        from ag2_sparrow import remote_gateway_bridge as bridge
        with patch.object(bridge, "_VAULT_INTERCEPT_FNS", (None, None)):
            for owner in ("owner", "guest"):
                for case, text in REFUSED.items():
                    self.assertNotRegex(bridge._vault_handled(text, owner), f"{MARK}|{CODE}", case)


class OwnerActivity(unittest.TestCase):
    """The owner's last activity: cleaned before it is written, and what an earlier version wrote is emptied once."""

    def setUp(self):
        self.ws = chat.BOX / self.id().rsplit(".", 1)[1]
        self.record = self.ws / "state" / owner_activity.RECORD
        self.record.parent.mkdir(parents=True)
        self.addCleanup(lambda: shutil.rmtree(self.ws))

    def clear(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                patch.dict(os.environ, {"SUTANDO_WORKSPACE": str(self.ws)}):
            return owner_activity.main(["clear-summary"]), out.getvalue()

    def test_the_writer_cleans_every_shape(self):
        for text in [*REFUSED.values(), *(f"vault set KEY {typed}" for typed, _ in STORED.values()), "x" * 60 + " vault set KEY zqabcdef"]:
            owner_activity.write_owner_activity(self.record, "slack", text, "D1")
            self.assertNotIn(MARK, self.record.read_text(), text)

    def test_the_text_an_earlier_version_wrote_is_emptied_once_and_never_shown(self):
        old = {"ts": 7, "channel": "telegram", "summary": "zqold text", "channel_id": "1"}
        for path in (self.record, self.ws / owner_activity.RECORD):
            path.write_text(json.dumps(old))
        half = self.record.with_name(owner_activity.RECORD + ".123.abc.tmp")
        half.write_text("zqhalf")
        self.assertEqual(self.clear(), (0, ""))
        for path in (self.record, self.ws / owner_activity.RECORD):
            self.assertEqual(json.loads(path.read_text()), {**old, "summary": ""})
        self.assertFalse(half.exists())
        owner_activity.write_owner_activity(self.record, "slack", "hello")
        self.clear()
        self.assertEqual(json.loads(self.record.read_text())["summary"], "hello", "once only")

    def test_a_record_that_cannot_be_read_is_removed_and_none_is_fine(self):
        self.assertEqual(self.clear(), (0, ""))
        (self.ws / "state" / "owner-activity-summary-cleared").unlink()
        self.record.write_text("{zq")
        self.assertEqual(self.clear(), (0, ""))
        self.assertFalse(self.record.exists())

    def test_one_that_cannot_be_cleared_is_tried_again_at_the_next_start(self):
        self.record.write_text(json.dumps({"summary": "zqold"}))
        with patch.object(owner_activity.os, "replace", side_effect=PermissionError("zq")):
            code, out = self.clear()
        self.assertEqual((code, MARK in out), (1, False))
        self.assertEqual(self.clear(), (0, ""))
        self.assertEqual(json.loads(self.record.read_text()), {"summary": ""})
        self.assertEqual(owner_activity.main([]), 2)

    def test_startup_runs_it_before_any_bridge(self):
        startup = (REPO / "src" / "startup.sh").read_text()
        self.assertLess(startup.index("owner_activity.py\" clear-summary"), startup.index("-bridge.py"))

    def test_the_voice_writer_cleans_it_too(self):
        source = (REPO / "src" / "task-bridge.ts").read_text()
        self.assertIn("summary: cleanVaultSet(summary).slice(0, 80)", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
