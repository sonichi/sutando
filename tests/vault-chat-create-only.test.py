#!/usr/bin/env python3
"""A `vault set` typed in a chat only creates: an existing name and a name Sutando's own services write are
refused, through each bridge's real entry point down to the task file it writes.

`security` is the stand-in of _helpers/fake_security.py, first on PATH; HOME, the workspace and the channel
config are temp folders. No real Keychain is opened and nothing is sent.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow"), str(REPO / "skills" / "worker-pool" / "scripts")]

from _helpers import fake_security

BOX = Path(tempfile.mkdtemp(prefix="vault-chat-"))
WS, STORE = BOX / "ws", BOX / "keychain"
os.environ["CLAUDE_CONFIG_DIR"] = str(BOX / "claude")
fake_security.install(BOX / "bin", STORE)
for folder in ("state", "tasks", "results"):
    (WS / folder).mkdir(parents=True)
_slack = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "slack"
_slack.mkdir(parents=True)
(_slack / "access.json").write_text(json.dumps({"allowFrom": ["U1"], "tierMap": {"U1": "owner"}}))
_telegram = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "telegram"
_telegram.mkdir(parents=True)
(_telegram / "access.json").write_text(json.dumps({"allowFrom": ["101"]}))
_discord = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "discord"
_discord.mkdir(parents=True)
(_discord / "access.json").write_text(json.dumps({"allowFrom": ["999"]}))
os.environ.update({
    "PATH": f"{BOX / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(BOX / "home"), "SUTANDO_TEST_MODE": "1",
    "SUTANDO_WORKSPACE": str(WS), "SUTANDO_TELEMETRY": "0",
    "SUTANDO_PROGRESS_STREAM": "0", "SLACK_BOT_TOKEN": "xoxb-test-not-real", "SLACK_APP_TOKEN": "xapp-test-not-real",
    "DISCORD_BOT_TOKEN": "test-token-not-real", "TELEGRAM_BOT_TOKEN": "synthetic-telegram-token",
    "REMOTE_TASK_URL": "http://127.0.0.1:9", "REMOTE_TASK_TOKEN": "testtoken"})

import vault_intercept as vault
import vault_reserved

COMMAND = "python3 skills/secret-vault/secret-vault.py set"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, REPO / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def slack():
    passes = lambda self, *a, **k: (lambda fn: fn)
    app = type("App", (), {"__init__": lambda self, **kw: None, "event": passes, "message": passes, "client": MagicMock()})
    sys.modules["slack_bolt"] = types.ModuleType("slack_bolt")
    sys.modules["slack_bolt"].App = app
    sys.modules["slack_bolt.adapter"] = types.ModuleType("slack_bolt.adapter")
    socket_mode = sys.modules["slack_bolt.adapter.socket_mode"] = types.ModuleType("slack_bolt.adapter.socket_mode")
    socket_mode.SocketModeHandler = MagicMock
    bridge = load("chat_slack", "src/slack-bridge.py")
    bridge._resolve_username = lambda user: "owner"
    return lambda text, n: bridge.handle_message(
        {"channel_type": "im", "channel": "D1", "user": "U1", "text": text, "ts": f"17000000{n:02}.000100"}, None)


def discord():
    stub = sys.modules["discord"] = types.ModuleType("discord")
    stub.Intents = type("Intents", (), {"default": staticmethod(lambda: types.SimpleNamespace(message_content=False))})
    stub.Client = type("Client", (), {"__init__": lambda self, **kw: None, "event": staticmethod(lambda fn: fn)})
    stub.File, stub.DMChannel = type("File", (), {}), type("DMChannel", (), {})
    stub.Object = lambda id: types.SimpleNamespace(id=id)
    stub.MessageType = types.SimpleNamespace(default=0, reply=19)
    bridge = load("chat_discord", "src/discord-bridge.py")

    async def nothing(_message):
        pass
    bridge._observe_for_mod, bridge._plugin_message_reply = nothing, lambda *a, **k: (False, None)
    bridge.load_allowed, bridge.load_policy = lambda: {"999"}, lambda: "allowlist"
    bridge.load_tier_map, bridge.ensure_tier_map_seeded = lambda: {"999": "owner"}, lambda: True
    bridge.client.user = types.SimpleNamespace(id=1)

    def send(text, n):
        channel = stub.DMChannel()
        channel.id, channel.typing = 777, lambda: contextlib.nullcontext()
        author = types.SimpleNamespace(id=999, bot=False)
        asyncio.run(bridge._handle_discord_message(types.SimpleNamespace(
            author=author, content=text, channel=channel, id=5000 + n, embeds=[], attachments=[], reference=None,
            guild=None, message_snapshots=[], type=0, mentions=[], role_mentions=[])))
    return send


def telegram():
    bridge = load("chat_telegram", "src/telegram-bridge.py")
    bridge._single_instance_acquire = lambda *a: None  # main() runs once per message here

    def send(text, n):
        updates = [[{"update_id": 1000 + n, "message": {
            "message_id": n, "from": {"id": 101, "username": "owner"}, "chat": {"id": 101, "type": "private"},
            "text": text}}]]

        def urlopen(req, **kw):
            method = req.full_url.rsplit("/", 1)[1].split("?")[0]
            if method == "getUpdates" and not updates:
                raise SystemExit("no more updates")
            result = updates.pop() if method == "getUpdates" else {"message_id": 9, "username": "bot"}
            return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())
        with patch.object(urllib.request, "urlopen", side_effect=urlopen), contextlib.suppress(SystemExit):
            bridge.main()
    return send


def sspace(path):
    def loaded():
        bridge = load("chat_" + re.sub(r"\W", "_", path), path) if path.startswith("src/") else \
            importlib.import_module("ag2_sparrow.remote_gateway_bridge")
        bridge.LOCAL_TIER = "owner"
        return lambda text, n: bridge._write_task({
            "id": f"task-CHAT{len(path)}N{n}", "timestamp": "2026-01-01T00:00:00Z", "task": text, "source": "remote-gateway",
            "channel_id": "!room:example.org", "user_id": "@owner:example.org", "access_tier": "owner", "priority": "normal"})
    return loaded


class EachBridge(unittest.TestCase):
    """One message in at the bridge's own handler; the task file is what the agent answers from."""

    def ask(self, bridge, send, text, n):
        before = set((WS / "tasks").rglob("*.txt"))
        with contextlib.redirect_stdout(io.StringIO()):
            send(text, n)
        written = [p for p in (WS / "tasks").rglob("*.txt") if p not in before]
        self.assertEqual(len(written), 1, bridge)
        return written[0].read_text()

    def held(self, key):
        path = fake_security.item(STORE, "sutando", key)
        return path.read_text() if path.exists() else None

    def drive(self, bridge, send):
        key = f"{bridge.upper()}_KEY"
        body = self.ask(bridge, send, f'vault set {key} "first-value"', 1)
        self.assertIn(f"vault set {key} [STORED-IN-KEYCHAIN]", body)
        self.assertEqual(self.held(key), "first-value")
        saved = vault.vault_save_id(key)

        body = self.ask(bridge, send, f'vault set {key} "second-value"', 2)
        self.assertEqual((self.held(key), vault.vault_save_id(key)), ("first-value", saved), "left as it was")
        self.assertIn(f"{key} already exists", body)
        self.assertIn(f"{COMMAND} {key}", body)
        self.assertNotIn("second-value", body)
        self.assertNotIn("STORED-IN-KEYCHAIN", body)

        body = self.ask(bridge, send, 'vault set REMOTE_TASK_TOKEN "third-value"', 3)
        self.assertIsNone(self.held("REMOTE_TASK_TOKEN"))
        self.assertIn("REMOTE_TASK_TOKEN is reserved", body)
        self.assertIn(f"{COMMAND} REMOTE_TASK_TOKEN", body)
        self.assertNotIn("third-value", body)

    def test_slack(self):
        self.drive("slack", slack())

    def test_discord(self):
        self.drive("discord", discord())

    def test_telegram(self):
        self.drive("telegram", telegram())

    def test_sspace_bridge(self):
        self.drive("sspace", sspace("src/remote-gateway-bridge.py")())

    def test_sspace_bridge_from_the_package(self):
        self.drive("package", sspace("packages")())


class CreateOnly(unittest.TestCase):
    def chat(self, text):
        return vault.intercept_vault_commands(text)

    def test_an_item_this_index_does_not_list_exists_too(self):
        fake_security.item(STORE, "sutando", "ELSEWHERE").write_text("theirs")
        result = self.chat('vault set ELSEWHERE "mine"')
        self.assertEqual((result.stored, result.failed), ([], ["ELSEWHERE"]))
        self.assertIn("already exists", result.text)
        self.assertEqual(fake_security.item(STORE, "sutando", "ELSEWHERE").read_text(), "theirs")

    def test_the_second_of_two_for_one_name_in_one_message_is_refused(self):
        result = self.chat('vault set TWICE "a"\nvault set TWICE "b"')
        self.assertEqual((result.stored, result.failed), (["TWICE"], ["TWICE"]))
        self.assertEqual(vault.get_vault_key("TWICE"), "a")

    def test_a_deleted_name_can_be_created_again(self):
        self.chat('vault set AGAIN "a"')
        vault.delete_vault_key("AGAIN")
        self.assertEqual(self.chat('vault set AGAIN "b"').stored, ["AGAIN"])

    def test_a_keychain_that_does_not_answer_the_check_stores_nothing(self):
        (STORE / "hang-find").write_text("")
        try:
            with patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 1):
                result = self.chat('vault set UNSURE "a"')
        finally:
            (STORE / "hang-find").unlink()
        self.assertEqual(result.failed, ["UNSURE"])
        self.assertNotIn("already exists", result.text)
        self.assertFalse(fake_security.item(STORE, "sutando", "UNSURE").exists())

    def test_the_local_command_still_replaces_and_writes_a_reserved_name(self):
        cli = load("chat_cli", "skills/secret-vault/secret-vault.py")
        for key in ("LOCAL_KEY", "GATEWAY_TOKEN"):
            for value in ("one", "two"):
                with patch.object(sys, "stdin", io.StringIO(value + "\n")), contextlib.redirect_stdout(io.StringIO()):
                    cli.cmd_set(key)
                self.assertEqual(vault.get_vault_key(key), value)
        self.assertTrue((REPO / COMMAND.split()[1]).is_file(), "the command the answer names exists")

    def test_the_answer_is_not_read_as_another_command(self):
        for text, commands in (('vault set TWICE_READ "a"\nvault set TWICE_READ "b"', 2), ('vault set RELAY_TOKEN "a"', 1)):
            self.assertEqual(len(re.findall(r"vault\s+set", self.chat(text).text)), commands)


class Reserved(unittest.TestCase):
    def test_every_name_the_services_build_is_reserved(self):
        import claude_setup_token
        import connections
        import pool_provision
        from ag2_sparrow import connect_bridge, gateway_credentials
        built = [connections.token_ref_for(""), connections.token_ref_for("some-server"),
                 connect_bridge.vault_key("seg"), connect_bridge.url_vault_key("seg"), pool_provision.claim_key("worker-1"),
                 claude_setup_token.service_for("0" * 16), *gateway_credentials.TOKEN_ALIAS_PRECEDENCE]
        self.assertEqual([name for name in built if not vault_reserved.is_reserved(name)], [])
        self.assertTrue(vault_reserved.is_reserved("remote_task_token"), "in any letter case")

    def test_names_people_use_are_not(self):
        for name in ("OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "TWILIO_AUTH_TOKEN", "MY_RELAY_TOKEN", "AG2_API_KEY"):
            self.assertFalse(vault_reserved.is_reserved(name), name)

    def test_a_name_the_connections_record_points_at_is_reserved(self):
        record = WS / "state" / "connections.json"
        self.addCleanup(lambda: record.unlink(missing_ok=True))
        record.write_text(json.dumps({"rows": [{"token_ref": "ODD_NAME", "instance": "odd"}]}))
        self.assertTrue(vault_reserved.is_reserved("ODD_NAME"))
        self.assertFalse(vault_reserved.is_reserved("odd"))
        for broken in ("{", "[]", '{"rows": 3}', '{"rows": [3, {"token_ref": 4}]}'):
            record.write_text(broken)
            self.assertFalse(vault_reserved.is_reserved("ODD_NAME"), broken)

    # Prefixes that name an environment variable, never a vault key.
    NOT_VAULT_KEYS = {"REMOTE_TASK_TOKEN_FILE_"}

    def test_a_new_secret_name_builder_must_be_reserved(self):
        """A literal like "SOME_TOKEN_" is how the services build a per-agent or per-account key."""
        prefix = re.compile(r"""["'`]([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|CLAIM|CREDENTIAL|PASSWORD|RELAY)[A-Z0-9_]*_)["'`]""")
        found = {}
        for root in ("src", "skills", "packages/ag2-sparrow/ag2_sparrow", "scripts"):
            for path in (REPO / root).rglob("*"):
                if path.suffix not in (".py", ".ts", ".sh") or ".test." in path.name or path.name.startswith("test_") \
                        or "node_modules" in path.parts or not path.is_file():
                    continue
                for name in prefix.findall(path.read_text(encoding="utf-8", errors="replace")):
                    found.setdefault(name, path.relative_to(REPO))
        self.assertGreaterEqual(len(found), 6, "the scan still sees the known builders")
        new = {name: str(path) for name, path in found.items()
               if name not in self.NOT_VAULT_KEYS and not vault_reserved.is_reserved(name + "X")}
        self.assertEqual(new, {}, "add it to src/vault_reserved.py, or to NOT_VAULT_KEYS when it is no vault key")


if __name__ == "__main__":
    unittest.main(verbosity=2)
