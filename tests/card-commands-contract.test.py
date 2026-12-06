#!/usr/bin/env python3
"""card_commands.v1 (contracts/card_commands.v1/): the copy is pinned, its cases follow its own rules, and
every command an engine card builder emits for a kind the contract lists is a verb the contract names.

Run: python3 tests/card-commands-contract.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import hashlib
import importlib.util
import json
import re
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "packages" / "ag2-sparrow")]

import agent_card as ac  # noqa: E402

CONTRACT = ROOT / "contracts" / "card_commands.v1"
HASHES = {
    "README.md": "602724c903e6d26748d213307f672b19f490f621f7cedc0a3c244b1de5a5c221",
    "cases.json": "71539cfbb0e1d0e30000dd67ec4e30e4f332b9dc42595411f01337049ab2a57a",
    "commands.json": "2ee6cfeeecab862ee13bf5548d4cd447a72aa4cc25414d3d8d5f7408a00d5416",
}
SPEC = json.loads((CONTRACT / "commands.json").read_text(encoding="utf-8"))
CASES = json.loads((CONTRACT / "cases.json").read_text(encoding="utf-8"))
KEY, OTHER, NONCE = "0123456789abcdef", "fedcba9876543210", "00112233445566ff"
SEAL = {"alg": ac.SEAL_ALG, "key": "B" + "k" * 86}
# Every file that builds a command of a kind the contract lists; a new one is added here with its builders below.
EMITTERS = {
    "packages/ag2-sparrow/ag2_sparrow/account_switch.py",
    "packages/ag2-sparrow/ag2_sparrow/adapters/antigravity/agy_account.py",
    "packages/ag2-sparrow/ag2_sparrow/adapters/claude_code/account_card.py",
    "packages/ag2-sparrow/ag2_sparrow/adapters/codex/device_login.py",
    "packages/ag2-sparrow/ag2_sparrow/model_switch.py",
    "skills/account-switch/scripts/account_card.py",
    "skills/model-switch/scripts/model_card.py",
    "skills/runtime-switch/scripts/runtime_card.py",
}
_EMITS = re.compile(r"\breply\(\s*(?:self\.KIND|KIND|RUNTIME_KIND|\"(?:%s)\")\s*," % "|".join(SPEC["kinds"]))


def load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _names(entries: list, verb: str) -> list:
    return [e for e in entries if verb in e.get("verbs", ()) or ("pattern" in e and re.fullmatch(e["pattern"], verb))]


def treatment(command: str, uses_input: bool = False, confirm: bool = False, offered=None) -> tuple:
    """(what a client does with the tap, whether the contract names its verb): the README's rule."""
    parsed = ac.parse_reply(command)
    kind = SPEC["kinds"].get(parsed.kind) if parsed else None
    if kind is None:
        return "pass", False
    acts, passes = _names(kind["in_place"], parsed.verb), _names(kind["pass"], parsed.verb)
    named = bool(acts or passes)
    barred = (uses_input and "uses_input" in SPEC["never_in_place_with"]) or (
        confirm and "confirm" in SPEC["never_in_place_with"])
    if barred or parsed.target not in kind["targets"] or not acts:
        return "pass", named
    if acts[0].get("offered") and parsed.verb not in (offered or ()):
        return "pass", named
    return acts[0]["action"], named


def offered_on(card: dict, kind: str, target: str) -> list:
    """The verbs of `kind` commands for `target` on the card's enabled controls."""
    out = []
    for leaf in leaves(card):
        parsed = ac.parse_reply(leaf.get("command") or "")
        if parsed and not leaf.get("disabled") and (parsed.kind, parsed.target) == (kind, target):
            out.append(parsed.verb)
    return out


def of_leaf(card: dict, leaf: dict) -> tuple:
    """treatment() of one of a card's own controls."""
    parsed = ac.parse_reply(leaf.get("command") or "")
    offered = offered_on(card, parsed.kind, parsed.target) if parsed else []
    return treatment(leaf.get("command") or "", bool(leaf.get("uses_input")), bool(leaf.get("confirm")), offered)


def kept(items: list) -> list:
    """The items of a menu a drawn account block keeps: all but the picks the client makes itself and the
    disabled, command-less mark of the one in use."""
    def replaced(item):
        if not item.get("command"):
            return bool(item.get("disabled"))
        return treatment(item["command"], bool(item.get("uses_input")), bool(item.get("confirm")))[0] != "pass"
    assert SPEC["substitute_account_block"]["replaces"] == "in_place" and SPEC["substitute_account_block"]["keeps"] == "pass"
    return [item for item in items if not replaced(item)]


def leaves(card: dict) -> list:
    """Every button, row action and menu item of a card."""
    out, todo = [], list(card.get("buttons") or [])
    for group in card.get("groups") or []:
        for row in group.get("rows") or []:
            todo += row.get("actions") or []
    while todo:
        leaf = todo.pop()
        out.append(leaf)
        todo += leaf.get("items") or []
    return out


def may_substitute(card: dict) -> bool:
    rule = SPEC["substitute_account_block"]
    never = rule["never_with"]
    barred = ("input" in never and "input" in card) or any(
        ("uses_input" in never and leaf.get("uses_input"))
        or ("in_place_confirm" in never and leaf.get("confirm") and treatment(leaf.get("command") or "")[0] != "pass")
        for leaf in leaves(card))
    return isinstance(card.get(rule["requires"]), dict) and not barred


def engine_cards() -> dict:
    """{name: card} from each builder of the core's account, model and runtime cards, with every control on."""
    account = load("skills/account-switch/scripts/account_card.py", "account_card_contract")
    model = load("skills/model-switch/scripts/model_card.py", "model_card_contract")
    runtime = load("skills/runtime-switch/scripts/runtime_card.py", "runtime_card_contract")
    api = account.api_keys.PREFIX + OTHER
    others = [{"key": OTHER, "label": "bob@example.com", "current": False},
              {"key": api, "label": "API key …1234", "current": False}]
    names = {KEY: "alice@example.com", OTHER: "bob@example.com", api: "API key …1234"}
    cards = {}
    for rt in ("claude", "codex"):
        cur = {"runtime": rt, "signed_in": True, "shown": "alice@example.com", "email": "alice@example.com", "key": KEY,
               "local": rt == "claude", "replace": "", "note": ""}
        cards[f"account menu ({rt})"] = account.menu_card(cur, others, names=names)[1]
        cards[f"account menu, sign-in not saved ({rt})"] = account.menu_card(dict(cur, replace=KEY), others, names=names)[1]
        cards[f"account menu, limit ({rt})"] = account.menu_card(cur, others, retry=True, names=names)[1]
    cards["sign-in code box"] = account.code_card("https://claude.ai/oauth/authorize?x=1", NONCE, SEAL, 2e9)[1]
    cards["Anthropic key box"] = account.key_card(NONCE, SEAL, 2e9)[1]
    cards["OpenAI key box"] = account.key_card(NONCE, SEAL, 2e9, account.codex_keys.KIND)[1]
    cards["worker switch confirmation"] = account.confirm_card("bob@example.com", NONCE, 2e9)[1]
    with mock.patch.object(account, "worker_shares", lambda ws: True), \
            mock.patch.object(account, "worker_switches", lambda ws: True):
        cur = {"runtime": "claude", "signed_in": True, "shown": "alice@example.com", "email": "alice@example.com", "key": KEY}
        cards["worker account menu"] = account.worker_card(ROOT, cur, others[:1])[1]
    picks = [("claude-sonnet-5[1m]", "Sonnet 5 (1M)", "sonnet-1m"), ("claude-opus-5", "Opus 5", "opus")]
    cards["model menu"] = model.menu_card("claude-opus-5", picks)[1]
    cards["runtime menu"] = runtime.menu_card("claude")[1]
    return cards


def adapter_commands() -> list:
    """The commands the local-agent adapters build, from their own verb names."""
    from ag2_sparrow import account_switch, model_switch
    from ag2_sparrow.adapters.antigravity import agy_account
    from ag2_sparrow.adapters.claude_code import account_card as claude_card
    from ag2_sparrow.adapters.codex import device_login
    verbs = [KEY, "add", "switch", account_switch.HERE, *device_login.VERBS, agy_account.SWITCH, agy_account.KEY,
             agy_account.UNKEY, agy_account.KEEP, agy_account.ALL + KEY, f"{claude_card.CODE}.{NONCE}"]
    out = [ac.reply("account", "agent", v) for v in verbs]
    return out + [ac.reply("model", "agent", model_switch.model_verb(m)) for m in ("gpt-6-sol", "models/gemini-pro")]


class Contract(unittest.TestCase):
    def test_contract_bytes_are_pinned(self):
        got = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(CONTRACT.iterdir())}
        self.assertEqual(got, HASHES)

    def test_the_spec_is_well_formed(self):
        self.assertEqual((SPEC["contract"], SPEC["otherwise"], SPEC["part"]),
                         ("card_commands.v1", "pass", "^%s$" % ac._PAYLOAD_PART.pattern))
        for name, kind in SPEC["kinds"].items():
            self.assertTrue(ac._PAYLOAD_PART.fullmatch(name) and kind["targets"], name)
            for entry in kind["in_place"] + kind["pass"]:
                self.assertEqual(len({"verbs", "pattern"} & set(entry)), 1, entry)
                re.compile(entry.get("pattern", ""))
                self.assertTrue(all(ac._PAYLOAD_PART.fullmatch(v) for v in entry.get("verbs", ())), entry)
            self.assertTrue(all(isinstance(e.get("action"), str) and e["action"] for e in kind["in_place"]), name)
            listed = [v for e in kind["in_place"] + kind["pass"] for v in e.get("verbs", ())]
            self.assertEqual(len(listed), len(set(listed)), f"{name}: a verb is listed twice")

    def test_every_case_gets_the_treatment_the_rule_gives(self):
        for case in CASES["commands"]:
            flags = (bool(case.get("uses_input")), bool(case.get("confirm")))
            with self.subTest(case["command"], flags=flags):
                self.assertEqual(treatment(case["command"], *flags, case.get("offered"))[0], case["expect"])
        expected = {c["expect"] for c in CASES["commands"]}
        actions = {e["action"] for k in SPEC["kinds"].values() for e in k["in_place"]}
        self.assertEqual(expected, actions | {"pass"}, "an action has no case")
        for case in CASES["rows"]:
            with self.subTest(case["name"]):
                self.assertEqual([item["label"] for item in kept(case["items"])], case["kept"])
        self.assertEqual({bool(c["kept"]) for c in CASES["rows"]}, {True, False})
        for case in CASES["cards"]:
            with self.subTest(case["name"]):
                self.assertEqual(may_substitute(case["card"]), case["substitute"])
        self.assertEqual({c["substitute"] for c in CASES["cards"]}, {True, False})


class Engine(unittest.TestCase):
    def test_every_command_the_core_cards_carry_is_a_verb_the_contract_names(self):
        cards, seen = engine_cards(), set()
        for name, card in cards.items():
            for leaf in leaves(card):
                command = leaf.get("command")
                if not command:
                    continue
                does, named = of_leaf(card, leaf)
                if ac.parse_reply(command).kind not in SPEC["kinds"]:
                    continue    # a kind the contract does not list is passed through by its rule
                self.assertTrue(named, f"{name}: {command} is a verb the contract does not name")
                seen.add((ac.parse_reply(command).kind, does))
        self.assertLessEqual({("account", "add"), ("account", "use"), ("account", "pass"), ("model", "model"),
                              ("runtime", "runtime")}, seen)

    def test_a_card_with_an_input_is_never_one_a_client_may_replace_or_act_on_itself(self):
        boxes = {n: c for n, c in engine_cards().items() if "input" in c}
        self.assertEqual(sorted(boxes), ["Anthropic key box", "OpenAI key box", "sign-in code box"])
        for name, card in boxes.items():
            self.assertFalse(may_substitute(card), name)
            acts = [leaf["command"] for leaf in leaves(card)
                    if leaf.get("command") and of_leaf(card, leaf)[0] != "pass"]
            self.assertEqual(acts, [], f"{name}: a client would run these itself")

    def test_a_workers_account_menu_has_no_pick_a_client_makes_itself_or_asks_about(self):
        card = engine_cards()["worker account menu"]
        picks = [leaf for leaf in leaves(card) if leaf.get("command")]
        self.assertEqual([p["command"] for p in picks], [ac.reply("account", "core", "switch-ask." + OTHER)])
        for leaf in picks:
            self.assertEqual(of_leaf(card, leaf), ("pass", True), leaf["command"])
            self.assertNotIn("confirm", leaf)
        self.assertEqual([i["label"] for i in kept(card["groups"][0]["rows"][0]["actions"][0]["items"])],
                         ["bob@example.com"], "a drawn block keeps the pick as the engine sent it")

    def test_a_workers_switch_confirmation_is_only_ever_sent_to_the_engine(self):
        card = engine_cards()["worker switch confirmation"]
        commands = [leaf["command"] for leaf in leaves(card) if leaf.get("command")]
        self.assertEqual(sorted(commands),
                         sorted(ac.reply("account", "core", f"switch-{v}.{NONCE}") for v in ("confirm", "cancel")))
        for leaf in leaves(card):
            if leaf.get("command"):
                self.assertEqual(of_leaf(card, leaf), ("pass", True), leaf["command"])
        self.assertFalse(may_substitute(card))

    def test_the_account_menu_is_replaceable_only_through_the_engines_marker(self):
        cards = engine_cards()
        marked = cards["account menu (claude)"]
        self.assertTrue(may_substitute(marked))
        self.assertFalse(may_substitute({k: v for k, v in marked.items() if k != "account_controls"}))
        self.assertFalse(may_substitute(cards["model menu"]) or may_substitute(cards["runtime menu"]))

    def test_a_menu_that_asks_before_a_pick_is_drawn_as_sent_and_its_pick_is_passed_through(self):
        card = engine_cards()["account menu, sign-in not saved (claude)"]
        asking = [leaf for leaf in leaves(card) if leaf.get("confirm") and treatment(leaf["command"])[0] != "pass"]
        self.assertTrue(asking, "the engine asks before leaving a sign-in that is not saved")
        self.assertFalse(may_substitute(card))
        for leaf in asking:
            self.assertEqual(treatment(leaf["command"], confirm=True)[0], "pass", leaf["command"])
            self.assertEqual(treatment(leaf["command"])[0], "use", "the same pick without the question")

    def test_a_model_is_switched_here_only_when_the_card_offers_it(self):
        card = engine_cards()["model menu"]
        offered = offered_on(card, "model", "core")
        self.assertEqual(sorted(offered), ["opus", "sonnet-1m"])
        for verb in offered:
            self.assertEqual(treatment(ac.reply("model", "core", verb), offered=offered)[0], "model")
        self.assertEqual(treatment(ac.reply("model", "core", "haiku"), offered=offered)[0], "pass")
        self.assertEqual(treatment(ac.reply("model", "core", "opus"))[0], "pass", "no card: nothing is offered")

    def test_a_drawn_block_keeps_the_buttons_the_client_only_sends(self):
        cards = engine_cards()
        labels = lambda name: [b["label"] for b in kept(cards[name]["buttons"])]  # noqa: E731
        self.assertEqual(labels("account menu (claude)"), ["Add API key"])
        self.assertEqual(labels("account menu, limit (claude)"), ["Retry", "Add API key"])

    def test_a_drawn_block_keeps_the_engines_forget_and_its_question(self):
        card = engine_cards()["account menu (claude)"]
        items = [item for group in card["groups"] for row in group["rows"] for action in row["actions"]
                 for item in action.get("items") or []]
        stay = kept(items)
        self.assertTrue(stay and all(treatment(item["command"])[0] == "pass" for item in stay), stay)
        forget = [item for item in stay if item["label"].startswith("Forget")]
        self.assertTrue(forget and all(item.get("confirm") for item in forget))
        gone = [item["label"] for item in items if item not in stay]
        self.assertTrue(any("bob@example.com" in label for label in gone) and any("Add account" in label for label in gone))

    def test_every_verb_the_local_agent_adapters_build_is_one_the_contract_names(self):
        for command in adapter_commands():
            self.assertTrue(treatment(command)[1], f"{command} is a verb the contract does not name")
        self.assertEqual(treatment(ac.reply("account", "agent", "use"))[0], "pass")

    def test_no_other_file_builds_a_command_of_a_listed_kind(self):
        found = set()
        for top in ("src", "skills", "packages/ag2-sparrow/ag2_sparrow"):
            for path in (ROOT / top).rglob("*.py"):
                if "tests" not in path.parts and _EMITS.search(path.read_text(encoding="utf-8", errors="replace")):
                    found.add(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, EMITTERS, "a new builder of account, model or runtime commands: cover it in this test")


if __name__ == "__main__":
    unittest.main()
