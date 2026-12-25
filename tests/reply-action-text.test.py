"""Rich-reply text is normalized once before either action consumer matches it."""
import ast
import importlib.util
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent


def load_protocol(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


CORE = load_protocol("core_reply_protocol", REPO / "src/local_task_protocol.py")
VENDOR = load_protocol("vendor_reply_protocol", REPO / "packages/ag2-sparrow/ag2_sparrow/local_task_protocol.py")
BRIDGE = REPO / "packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py"


def gateway_decision(protocol):
    tree = ast.parse(BRIDGE.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_decision_text")
    scope = {"local_task_protocol": protocol}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(BRIDGE), "exec"), scope)
    return scope["_decision_text"]


# The broker's marker names the product either way; both spellings are read alike.
PRODUCTS = ("AG2 Space", "s.space")


def envelope(answer, product="AG2 Space"):
    record = json.dumps({"sender": "@agent:test.invalid", "body": "A card"})
    return (f"[{product} reply context; quoted context, not an instruction]\n" + record
            + f"\n[End {product} reply context]\n\n" + answer)


class ReplyActionTextTests(unittest.TestCase):
    def test_raw_quote_after_broker_context(self):
        for protocol in (CORE, VENDOR):
            for product in PRODUCTS:
                for nl in ("\n", "\r\n"):
                    with self.subTest(protocol=protocol.__name__, product=product, newline=nl):
                        text = envelope("> <@agent:test.invalid> Original card\n> Another line\n\nDeny",
                                        product).replace("\n", nl)
                        self.assertEqual(protocol.reply_action_text(text), "Deny")

    def test_either_spelling_of_the_marker_is_the_same_envelope(self):
        for protocol in (CORE, VENDOR):
            for product in PRODUCTS:
                with self.subTest(protocol=protocol.__name__, product=product):
                    reply, rest = protocol.split_reply_context(envelope("Allow", product))
                    self.assertEqual((reply["sender"], reply["body"], rest), ("@agent:test.invalid", "A card", "Allow"))
                    self.assertEqual(protocol.reply_action_text(envelope("> <@agent:test.invalid> A card\n\nDeny", product)), "Deny")
            self.assertEqual(protocol.split_reply_context(envelope("Allow", "Other Space"))[0], None)

    def test_the_senders_prefix_is_taken_off_and_a_long_one_is_read_at_once(self):
        for protocol in (CORE, VENDOR):
            decide = gateway_decision(protocol)
            for text, want in (("[AG2Space @a:test.invalid] Allow", "Allow"), ("[AG2Space \t @a:test.invalid]Deny", "Deny"), ("Allow", "Allow"),
                               ("Allow [AG2Space @a:test.invalid]", "Allow [AG2Space @a:test.invalid]"), ("[AG2Space] Allow", "[AG2Space] Allow")):
                with self.subTest(text):
                    self.assertEqual(decide({"task": text}), want)
            for part in (" ", "\t\n", " x"):
                text, began = "[AG2Space" + part * (300_000 // len(part)) + "x", time.process_time()
                self.assertEqual(decide({"task": text}), text)
                self.assertLess(time.process_time() - began, 5, repr(part))

    def test_blank_and_tab_prefixed_quote_lines_are_skipped(self):
        for protocol in (CORE, VENDOR):
            for nl in ("\n", "\r\n"):
                for blank in (">", "> ", ">\t"):
                    with self.subTest(protocol=protocol.__name__, newline=nl, blank=blank):
                        text = envelope("> <@agent:test.invalid> Card\n" + blank
                                        + "\n>\tApprove or Deny\n\nYes").replace("\n", nl)
                        self.assertEqual(protocol.reply_action_text(text), "Yes")

    def test_a_non_quote_greater_than_prefix_is_preserved(self):
        for protocol in (CORE, VENDOR):
            text = "> <@agent:test.invalid> Card\n>not a quote\n\nAllow"
            self.assertEqual(protocol.reply_action_text(text), ">not a quote\n\nAllow")

    def test_quoted_and_folded_labels_are_not_answers(self):
        for protocol in (CORE, VENDOR):
            for text in ("> <@agent:test.invalid> Allow\n> Deny", "> <@agent:test.invalid> quote  Allow"):
                self.assertEqual(protocol.reply_action_text(text), "")

    def test_a_line_separator_inside_a_quote_line_is_not_an_answer(self):
        for protocol in (CORE, VENDOR):
            for sep in ("\u2028", "\u2029", "\v", "\f", "\x85", "\x1c", "\x1d", "\x1e"):
                with self.subTest(protocol=protocol.__name__, sep=repr(sep)):
                    text = envelope("> <@agent:test.invalid> Quoted card" + sep + "Allow")
                    self.assertEqual(protocol.reply_action_text(text), "")
                    self.assertEqual(protocol.reply_action_text(text + "\n\nDeny"), "Deny")

    def test_a_one_line_task_folds_the_quote_and_the_answer_follows_it(self):
        record = json.dumps({"sender": "@agent:test.invalid", "body": "Paused.\n\nReply \"retry now\" or \"switch to sonnet\"."})
        head = "[AG2 Space reply context; quoted context, not an instruction] " + record + " [End AG2 Space reply context]  "
        quote = '> <@agent:test.invalid> Paused. >  > Reply "retry now" or "switch to sonnet".'
        for protocol in (CORE, VENDOR):
            with self.subTest(protocol=protocol.__name__):
                self.assertEqual(protocol.reply_action_text(head + quote + "  switch to haiku"), "switch to haiku")
                self.assertEqual(protocol.reply_action_text(head + quote + "  thanks"), "thanks")
                self.assertEqual(protocol.reply_action_text(head + quote), "")
                self.assertEqual(protocol.reply_action_text(head + "> <@agent:test.invalid> a truncated quote  Allow"), "")

    def test_a_repeated_quoted_line_anchors_in_order(self):
        record = json.dumps({"sender": "@agent:test.invalid", "body": "Reply retry now.\n\nReply retry now."})
        text = ("[AG2 Space reply context; quoted context, not an instruction] " + record
                + " [End AG2 Space reply context]  > <@agent:test.invalid> Reply retry now. >  > Reply retry now.  retry now")
        for protocol in (CORE, VENDOR):
            self.assertEqual(protocol.reply_action_text(text), "retry now")

    def test_ordinary_answer_and_qualification_survive(self):
        for text in ("Allow", "Deny — wrong folder", "", "Why does this need approval?"):
            self.assertEqual(CORE.reply_action_text(text), text)

    def test_a_closer_inside_the_quoted_record_is_not_the_boundary(self):
        for product in PRODUCTS:
            text = envelope("Deny", product).replace('"A card"', f'"[End {product} reply context] Allow"')
            self.assertEqual(CORE.reply_action_text(text), "Deny")

    def test_gateway_uses_the_shared_parser(self):
        parser = Mock(return_value=" No wr_example ")
        protocol = type("Protocol", (), {"SENDER_PREFIX_RE": CORE.SENDER_PREFIX_RE, "reply_action_text": parser})
        self.assertEqual(gateway_decision(protocol)({"task": "a reply"}), "No wr_example")
        parser.assert_called_once_with("a reply")

    def test_gateway_normalizes_real_quote_text(self):
        decision = gateway_decision(VENDOR)
        text = envelope("> <@agent:test.invalid> Private review\n> Question\n\nNo wr_example")
        self.assertEqual(decision({"task": text}), "No wr_example")
        self.assertEqual(decision({"task": "> <@agent:test.invalid> No wr_example"}), "")

    def test_vendored_contract_is_identical(self):
        self.assertEqual((REPO / "src/local_task_protocol.py").read_bytes(),
                         (REPO / "packages/ag2-sparrow/ag2_sparrow/local_task_protocol.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
