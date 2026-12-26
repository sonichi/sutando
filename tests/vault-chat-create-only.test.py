#!/usr/bin/env python3
"""A `vault set` typed in a chat only creates: an existing name, a name Sutando's own services write and a name
the local command could not change are refused, and an outcome that is not certain is said as that.

Each case goes in at every bridge's own handler (_helpers/chat_bridges.py) and is read from the task file. No
real Keychain is opened and nothing is sent.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import io
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from _helpers import chat_bridges as chat
from _helpers import fake_security
from _helpers.chat_bridges import Message, deliver, held

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "worker-pool" / "scripts"))

import vault_intercept as vault
import vault_reserved
import vault_set_grammar as grammar

CLI = REPO / "skills" / "secret-vault" / "secret-vault.py"


@contextlib.contextmanager
def fault(*names):
    for name in names:
        (chat.STORE / name).write_text("")
    try:
        yield
    finally:
        for name in {*names, "hang-find"}:
            (chat.STORE / name).unlink(missing_ok=True)


class EachBridge(unittest.TestCase):
    def tearDown(self):
        for path in chat.STORE.glob("item.*"):
            path.unlink()

    def answers(self, text, answer, rest_stays=True):
        """What each bridge's task says; nothing of a value stays, and a line after an accepted form does."""
        for name in chat.BRIDGES:
            with self.subTest(bridge=name):
                task, rest = deliver(name, Message(f"{text}\nAlso call Bob at 3"))
                self.assertIn(answer, task)
                self.assertEqual("Also call Bob at 3" in task, rest_stays)
                self.assertNotIn("zq", task + rest)
                yield name

    def test_a_new_name_is_stored_and_the_same_name_again_is_refused(self):
        for name in chat.BRIDGES:
            key = f"{name.upper().replace('-', '_')}_KEY"
            self.assertIn(f"vault set {key} {grammar.STORED}", deliver(name, Message(f'vault set {key} "zqfirst"'))[0])
            saved = vault.vault_save_id(key)
            task, _rest = deliver(name, Message(f'vault set {key} "zqsecond"'))
            self.assertIn(f"vault set {key} {grammar.EXISTS}", task)
            self.assertIn(grammar.COMPUTER, task)
            self.assertEqual((held(key), vault.vault_save_id(key)), ("zqfirst", saved), "left as it was")

    def test_a_name_another_writer_makes_after_the_check_is_refused_by_the_keychain(self):
        for name in chat.BRIDGES:
            key = f"RACED_{name.upper().replace('-', '_')}"
            with fault("another-writer"):
                task, _rest = deliver(name, Message(f'vault set {key} "zqmine"'))
            self.assertIn(f"vault set {key} {grammar.EXISTS}", task)
            self.assertEqual(held(key), "theirs", name)

    def test_a_reserved_name_is_refused_whether_or_not_it_exists(self):
        for key in ("REMOTE_TASK_TOKEN", "AG2_CLOUD_TOKEN", "AG2_CLOUD_TOKEN_X"):
            for _ in self.answers(f'vault set {key} "zqvalue"', f"vault set {key} {grammar.RESERVED}"):
                self.assertIsNone(held(key))

    def test_a_name_the_local_command_could_not_change_is_refused_with_the_rule(self):
        for key in ("my-key", "9KEY", "K\u00c9Y", "a.b", "a/b"):
            for _ in self.answers(f'vault set {key} "zqvalue"', grammar.NOT_A_NAME, rest_stays=False):
                self.assertEqual(list(chat.STORE.glob("item.sutando.*")), [])
            with self.assertRaises(ValueError):
                vault.set_vault_key(key, "x")

    def test_an_outcome_that_is_not_certain_is_said_as_that(self):
        with patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 1):
            for name in chat.BRIDGES:
                key = f"UNSURE_{name.upper().replace('-', '_')}"
                with fault("hang-find-after-add"):
                    task, rest = deliver(name, Message(f'vault set {key} "zqvalue"\nAlso call Bob at 3'))
                self.assertIn(f"vault set {key} {grammar.UNCERTAIN}", task)
                self.assertIn(grammar.CHECK, task)
                self.assertIn("Also call Bob at 3", task)
                self.assertNotIn(grammar.FAILED, task)
                self.assertNotIn("zq", task + rest)
                self.assertEqual(held(key), "zqvalue")

    def test_stored_but_not_listed_says_how_to_check(self):
        blocked = chat.INDEX.with_name(chat.INDEX.name + ".tmp")
        blocked.mkdir(parents=True)
        self.addCleanup(blocked.rmdir)
        for n, _ in enumerate(self.answers('vault set ONLY_ONE "zqvalue"', grammar.STORED)):
            chat.fake_security.item(chat.STORE, "sutando", "ONLY_ONE").unlink()
        self.assertIn(grammar.CHECK, grammar.NOT_LISTED)

    def test_a_keychain_that_does_not_answer_the_check_stores_nothing(self):
        with patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.5), fault("hang-find"):
            for name in chat.BRIDGES:
                (chat.STORE / "hang-find").write_text("")
                self.assertIn(f"{grammar.FAILED} {grammar.NOTHING_WRITTEN}", deliver(name, Message('vault set UNREAD "zqvalue"'))[0])
        self.assertIsNone(held("UNREAD"))


class CreateOnly(unittest.TestCase):
    def tearDown(self):
        for path in chat.STORE.glob("item.*"):
            path.unlink()

    def test_an_item_this_index_does_not_list_exists_too(self):
        fake_security.item(chat.STORE, "sutando", "ELSEWHERE").write_text("theirs")
        result = vault.intercept_vault_commands('vault set ELSEWHERE "mine"')
        self.assertEqual((result.stored, result.failed, result.unsure), ([], ["ELSEWHERE"], []))
        self.assertEqual(held("ELSEWHERE"), "theirs")

    def test_a_deleted_name_can_be_created_again(self):
        vault.intercept_vault_commands('vault set AGAIN "a"')
        vault.delete_vault_key("AGAIN")
        self.assertEqual(vault.intercept_vault_commands('vault set AGAIN "b"').stored, ["AGAIN"])

    def cli(self, *args, value=""):
        spec = importlib.util.spec_from_file_location("secret_vault_cli", CLI)
        program = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(program)
        said, code = io.StringIO(), 0
        with patch.object(sys, "argv", [str(CLI), *args]), patch.object(sys, "stdin", io.StringIO(value)), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                program.main()
            except SystemExit as e:
                code = e.code or 0
        return code, said.getvalue()

    def test_the_local_command_still_replaces_and_writes_a_reserved_name(self):
        for key in ("LOCAL_KEY", "GATEWAY_TOKEN"):
            for value in ("one", "two"):
                self.assertEqual(self.cli("set", key, value=value)[0], 0)
                self.assertEqual(held(key), value)

    def test_check_says_whether_a_secret_is_there_and_never_shows_it(self):
        self.assertEqual(self.cli("check", "CHECKED"), (1, "it is not in the Keychain\n"))
        self.cli("set", "CHECKED", value="zqvalue")
        self.assertEqual(self.cli("check", "CHECKED"), (0, "it is in the Keychain\n"))
        with patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.5), fault("hang-find"):
            self.assertEqual(self.cli("check", "CHECKED"), (2, "the Keychain gave no answer\n"))
        self.assertEqual(self.cli("check")[0], 2)


    def test_the_name_rule_holds_for_any_caller(self):
        with self.assertRaises(vault.NotCreated) as refused:
            vault._create_in_keychain("not-a-name", "zqvalue")
        self.assertEqual(refused.exception.answer, grammar.NOT_A_NAME)
        self.assertIsNone(held("not-a-name"))


class Reserved(unittest.TestCase):
    def test_every_name_the_services_build_is_reserved(self):
        import claude_setup_token
        import cloud_auth
        import connections
        import pool_provision
        from ag2_sparrow import connect_bridge, gateway_credentials
        built = [connections.token_ref_for(""), connections.token_ref_for("some-server"),
                 connect_bridge.vault_key("seg"), connect_bridge.url_vault_key("seg"), pool_provision.claim_key("worker-1"),
                 claude_setup_token.service_for("0" * 16), cloud_auth.origin_vault_key("https://example.org"),
                 *gateway_credentials.TOKEN_ALIAS_PRECEDENCE]
        self.assertEqual([name for name in built if not vault_reserved.is_reserved(name)], [])
        self.assertTrue(vault_reserved.is_reserved("remote_task_token"), "in any letter case")

    def test_names_people_use_are_not(self):
        for name in ("OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "TWILIO_AUTH_TOKEN", "MY_RELAY_TOKEN", "AG2_API_KEY"):
            self.assertFalse(vault_reserved.is_reserved(name), name)

    def test_a_name_the_connections_record_points_at_is_reserved(self):
        record = chat.WS / "state" / "connections.json"
        self.addCleanup(lambda: record.unlink(missing_ok=True))
        record.write_text(json.dumps({"rows": [{"token_ref": "ODD_NAME", "instance": "odd"}]}))
        self.assertTrue(vault_reserved.is_reserved("ODD_NAME"))
        self.assertFalse(vault_reserved.is_reserved("odd"))
        for broken in ("{", "[]", '{"rows": 3}', '{"rows": [3, {"token_ref": 4}]}'):
            record.write_text(broken)
            self.assertFalse(vault_reserved.is_reserved("ODD_NAME"), broken)

    # Prefixes that name an environment variable, never a vault key.
    NOT_VAULT_KEYS = {"REMOTE_TASK_TOKEN_FILE_"}
    # A literal like "SOME_TOKEN_", on its own or at the head of a formatted string.
    BUILDER = re.compile(r"""["'`]([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|CLAIM|CREDENTIAL|PASSWORD|RELAY)[A-Z0-9_]*_)(?=["'`]|\$?\{)""")

    def test_a_new_secret_name_builder_must_be_reserved(self):
        found = {}
        for root in ("src", "skills", "packages/ag2-sparrow/ag2_sparrow", "scripts"):
            for path in (REPO / root).rglob("*"):
                if path.suffix not in (".py", ".ts", ".sh") or ".test." in path.name or path.name.startswith("test_") \
                        or "node_modules" in path.parts or not path.is_file():
                    continue
                for name in self.BUILDER.findall(path.read_text(encoding="utf-8", errors="replace")):
                    found.setdefault(name, path.relative_to(REPO))
        self.assertGreaterEqual(len(found), 7, "the scan still sees the known builders")
        new = {name: str(path) for name, path in found.items()
               if name not in self.NOT_VAULT_KEYS and not vault_reserved.is_reserved(name + "X")}
        self.assertEqual(new, {}, "add it to src/vault_reserved.py, or to NOT_VAULT_KEYS when it is no vault key")

    def test_the_scan_sees_each_way_a_name_is_built(self):
        for code in ('"NEW_TOKEN_" + x', 'f"NEW_TOKEN_{x}"', "`NEW_TOKEN_${x}`", "'NEW_TOKEN_'"):
            self.assertEqual(self.BUILDER.findall(code), ["NEW_TOKEN_"], code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
