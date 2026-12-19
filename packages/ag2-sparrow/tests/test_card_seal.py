#!/usr/bin/env python3
"""card_seal: a card field's value sealed for this agent alone (option B, owner 11-28). The shared v1 vector
(fixtures/seal-vector-v1.json, test keys and a placeholder code) opens; another key, binding or a tampered
value does not; the private key is 0600, made exclusively, and gone after one open or past its time."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import agent_card, card_seal as cs  # noqa: E402

VECTOR = json.loads((Path(__file__).resolve().parent / "fixtures" / "seal-vector-v1.json").read_text())
BOUND = cs.binding(VECTOR["card_id"], VECTOR["action"])


class Seal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.key = self.tmp / "seal"

    def vector_key(self):
        return cs.new_key(self.key, bytes.fromhex(VECTOR["agent_private_scalar_hex"]))

    def test_the_shared_vector_opens_and_seals_to_the_same_bytes(self):
        self.assertEqual(self.vector_key(), {"alg": VECTOR["alg"], "key": VECTOR["agent_public_key"]})
        self.assertEqual((cs.ALG, cs.INFO.decode(), BOUND.decode()), (VECTOR["alg"], VECTOR["info"], VECTOR["aad"]))
        self.assertEqual(cs.ALG, agent_card.SEAL_ALG)
        again = cs.seal(VECTOR["agent_public_key"], VECTOR["plaintext"], BOUND,
                        bytes.fromhex(VECTOR["client_private_scalar_hex"]), cs.unb64url(VECTOR["iv_b64url"]))
        self.assertEqual(again, VECTOR["value"])
        self.assertEqual(VECTOR["value"].split(".")[1], VECTOR["client_public_key"])
        self.assertEqual(cs.open_value(self.key, VECTOR["value"], BOUND), VECTOR["plaintext"])
        self.assertFalse(self.key.exists(), "one open, then the key is gone")
        self.assertIsNone(cs.open_value(self.key, VECTOR["value"], BOUND), "a replay finds no key")

    def test_the_key_file_is_owner_only_and_made_exclusively(self):
        seal = cs.new_key(self.key)
        self.assertTrue(cs.KEY_RE.fullmatch(seal["key"]))
        self.assertEqual(oct(self.key.stat().st_mode & 0o777), "0o600")
        self.assertEqual(len(self.key.read_bytes()), 32)
        with self.assertRaises(FileExistsError):
            cs.new_key(self.key)

    def test_another_key_binding_or_a_tampered_value_never_opens(self):
        code = "00000000#00000000"
        other_key = cs.new_key(self.tmp / "other")["key"]

        def part(value, at, change):
            parts = value.split(".")
            parts[at] = change(parts[at])
            return ".".join(parts)

        def flipped(text):
            raw = cs.unb64url(text)
            return cs.b64url(bytes([raw[0] ^ 1]) + raw[1:])
        # Each case is sealed afresh for the very key it is then opened with, so only the one thing named
        # is wrong: (what is wrong, the value from a good one, the binding it is opened under).
        cases = (
            ("sealed for another key", lambda good: cs.seal(other_key, code, BOUND), BOUND),
            ("another action", lambda good: good, cs.binding(VECTOR["card_id"], "Another")),
            ("another card", lambda good: good, cs.binding("another-card", VECTOR["action"])),
            ("a flipped ciphertext bit", lambda good: part(good, 3, flipped), BOUND),
            ("a flipped tag bit", lambda good: part(good, 3, lambda t: cs.b64url(cs.unb64url(t)[:-1] + bytes([cs.unb64url(t)[-1] ^ 1]))), BOUND),
            ("another iv", lambda good: part(good, 2, lambda t: "A" * 16), BOUND),
            ("another client key", lambda good: part(good, 1, lambda t: VECTOR["client_public_key"]), BOUND),
            ("plain text", lambda good: code, BOUND),
            ("another version", lambda good: "s2" + good[2:], BOUND),
            ("nothing", lambda good: None, BOUND),
            ("a client key off the curve", lambda good: part(good, 1, lambda t: "B" + "A" * 86), BOUND),
            ("not base64url whole", lambda good: good + "A", BOUND),
        )
        for what, wrong, bound in cases:
            seal = cs.new_key(self.key)
            good = cs.seal(seal["key"], code, BOUND)
            value = wrong(good)
            self.assertNotEqual(value, good) if bound == BOUND else self.assertEqual(value, good)
            self.assertIsNone(cs.open_value(self.key, value, bound), what)
            self.assertFalse(self.key.exists(), "any try uses the key up: " + what)
            # The control: with the same fresh key, the untouched value under its own binding does open.
            seal = cs.new_key(self.key)
            self.assertEqual(cs.open_value(self.key, cs.seal(seal["key"], code, BOUND), BOUND), code, what)
        seal = cs.new_key(self.key)
        self.assertNotEqual(cs.seal(seal["key"], code, BOUND), cs.seal(seal["key"], code, BOUND), "a new key per click")

    def test_a_key_past_its_time_or_broken_or_missing_opens_nothing(self):
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], "x" * 8, BOUND)
        os.utime(self.key, (1000.0, 1000.0))
        self.assertIsNone(cs.open_value(self.key, value, BOUND, now=1000.0 + cs.TTL_S + 1))
        self.assertFalse(self.key.exists(), "an expired key is removed when it is found")
        self.key.write_bytes(b"short")
        self.assertIsNone(cs.open_value(self.key, value, BOUND))
        self.assertIsNone(cs.open_value(self.tmp / "none", value, BOUND))
        cs.forget(self.tmp / "none")

    def test_text_that_is_not_utf8_opens_to_nothing(self):
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], "ok", BOUND)
        with mock.patch.object(cs, "_aead") as aead:
            aead.return_value.decrypt.return_value = b"\xff\xfe"
            self.assertIsNone(cs.open_value(self.key, value, BOUND))

    def test_without_cryptography_nothing_opens(self):
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], "ok", BOUND)
        with mock.patch.dict(sys.modules, {"cryptography.exceptions": None}):
            self.assertIsNone(cs.open_value(self.key, value, BOUND))
        self.assertFalse(self.key.exists())


class OneUse(unittest.TestCase):
    """Review of #6907 (Dot): a key opens one value however the callers race, and a transport-sized code fits."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.key = self.tmp / "seal"

    def test_of_many_callers_at_once_exactly_one_opens_the_value(self):
        import threading
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], "ABCD-12345", BOUND)
        opened, go = [], threading.Event()

        def take():
            go.wait()
            opened.append(cs.open_value(self.key, value, BOUND))
        threads = [threading.Thread(target=take) for _ in range(16)]
        for t in threads:
            t.start()
        go.set()
        for t in threads:
            t.join()
        self.assertEqual(sorted(o for o in opened if o), ["ABCD-12345"], "one caller, and only one")
        self.assertEqual(list(self.tmp.iterdir()), [], "no key and no claim is left behind")

    def test_a_claim_that_cannot_be_deleted_is_emptied_and_never_opens_again(self):
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], "ABCD-12345", BOUND)
        with mock.patch.object(os, "unlink", side_effect=PermissionError("held open")):
            self.assertEqual(cs.open_value(self.key, value, BOUND), "ABCD-12345")
        self.assertFalse(self.key.exists(), "the key is gone from where any caller looks")
        left = list(self.tmp.iterdir())
        self.assertTrue(left and all(p.stat().st_size == 0 for p in left), "what could not be deleted holds no key")
        self.assertIsNone(cs.open_value(self.key, value, BOUND))
        # Nothing to claim, or nothing readable after the claim: nothing opens.
        self.assertIsNone(cs.open_value(self.tmp / "none", value, BOUND))
        cs.new_key(self.key, bytes.fromhex(VECTOR["agent_private_scalar_hex"]))
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("unreadable")):
            self.assertIsNone(cs.open_value(self.key, VECTOR["value"], BOUND))
        self.assertFalse(self.key.exists())

    def test_the_longest_code_a_card_accepts_fits_what_a_click_may_carry(self):
        from ag2_sparrow.adapters.claude_code import account, account_card
        longest = "a" * 700 + "#" + "b" * 700
        self.assertTrue(account_card.CODE_WORDS.fullmatch(longest) and account.CODE_RE.fullmatch(longest))
        self.assertFalse(account_card.CODE_WORDS.fullmatch("a" * 701 + "#" + "b" * 700))
        self.assertFalse(account.CODE_RE.fullmatch("a" * 1402))
        seal = cs.new_key(self.key)
        value = cs.seal(seal["key"], longest, BOUND)
        self.assertLessEqual(len(value), agent_card.CLICK_INPUT_MAX, "never dropped on its way to the agent")
        self.assertEqual(agent_card.click_input({"code": value}), {"code": value})
        self.assertTrue(cs.sealed(value))
        self.assertEqual(cs.open_value(self.key, value, BOUND), longest)

    def test_only_the_sealed_shape_counts_as_sealed(self):
        self.assertTrue(cs.sealed(VECTOR["value"]))
        for plain in ("abcd1234#state99", "", None, 7, "s1.x.y.z", VECTOR["value"] + " ", VECTOR["value"].upper()):
            self.assertFalse(cs.sealed(plain), plain)


if __name__ == "__main__":
    unittest.main()


class BundledCrypto(unittest.TestCase):
    """A self-run core runs its card scripts with the desktop engine's own Python, which has no `cryptography`;
    the app ships it for that Python beside it (engine/runtime/sparrow-crypto), and card_seal takes it from there."""

    PACKAGE = str(Path(__file__).resolve().parents[1])

    def run_bare(self, body: str):
        """`body` in this Python with no site-packages (no `cryptography`), card_seal as `cs`; its stdout."""
        import subprocess
        code = "import sys; sys.path.insert(0, %r)\nfrom ag2_sparrow import card_seal as cs\n%s" % (self.PACKAGE, body)
        done = subprocess.run([sys.executable, "-S", "-I", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_the_folder_is_looked_for_beside_this_pythons_runtime_once(self):
        with mock.patch.object(cs.sys, "prefix", "/app/engine/runtime/python"), \
                mock.patch.object(cs.sys, "base_prefix", "/app/engine/runtime/python"), \
                mock.patch.object(cs.sys, "executable", "/app/engine/runtime/python/bin/python3"):
            self.assertEqual(cs._bundled_crypto_dirs(), ["/app/engine/runtime/sparrow-crypto"])
        with mock.patch.object(cs.sys, "prefix", "/agents/venv"), \
                mock.patch.object(cs.sys, "base_prefix", "/app/engine/runtime/python"), \
                mock.patch.object(cs.sys, "executable", "/agents/venv/bin/python3"):
            self.assertEqual(cs._bundled_crypto_dirs()[:2], ["/agents/sparrow-crypto", "/app/engine/runtime/sparrow-crypto"])

    def test_without_cryptography_a_key_is_made_with_the_bundled_folder(self):
        import cryptography
        shipped = os.path.dirname(os.path.dirname(cryptography.__file__))
        out = self.run_bare(
            "try:\n    import cryptography\n    print('had it')\nexcept ImportError:\n    print('none')\n"
            "cs._bundled_crypto_dirs = lambda: [%r]\n"
            "import tempfile, os\nd = tempfile.mkdtemp()\n"
            "k = cs.new_key(os.path.join(d, 'seal'))\n"
            "v = cs.seal(k['key'], 'code', cs.binding('c', 'a'))\n"
            "print(cs.open_value(os.path.join(d, 'seal'), v, cs.binding('c', 'a')))\n"
            "print(sys.path[-1] == %r)\n" % (shipped, shipped))
        self.assertEqual(out.split(), ["none", "code", "True"])

    def test_with_no_folder_it_is_still_an_import_error_and_nothing_is_left_on_the_path(self):
        out = self.run_bare(
            "import tempfile, os\nempty = tempfile.mkdtemp()\n"
            "broken = tempfile.mkdtemp(); os.makedirs(os.path.join(broken, 'cryptography'))\n"
            "open(os.path.join(broken, 'cryptography', '__init__.py'), 'w').write('raise ImportError(\"other python\")')\n"
            "cs._bundled_crypto_dirs = lambda: [empty, broken]\nbefore = list(sys.path)\n"
            "try:\n    cs.new_key(os.path.join(empty, 'seal'))\n    print('made')\n"
            "except ImportError as e:\n    print('refused', str(e).replace(' ', '_'))\n"
            "print(sys.path == before, any(m.startswith('cryptography') for m in sys.modules))\n")
        self.assertEqual(out.split(), ["refused", "other_python", "True", "False"])
