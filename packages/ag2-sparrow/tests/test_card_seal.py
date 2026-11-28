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
        seal = cs.new_key(self.key)
        good = cs.seal(seal["key"], "00000000#00000000", BOUND)
        self.assertNotEqual(cs.seal(seal["key"], "00000000#00000000", BOUND), good, "a new key per click")
        other = cs.seal(cs.new_key(self.tmp / "other")["key"], "00000000#00000000", BOUND)
        head, sender, iv, locked = good.split(".")
        flipped = cs.b64url(bytes([cs.unb64url(locked)[0] ^ 1]) + cs.unb64url(locked)[1:])
        for value, bound in ((other, BOUND), (good, cs.binding(VECTOR["card_id"], "Another")),
                             (good, cs.binding("another-card", VECTOR["action"])),
                             (".".join((head, sender, iv, flipped)), BOUND),
                             (".".join((head, sender, "A" * 16, locked)), BOUND),
                             (".".join((head, VECTOR["client_public_key"], iv, locked)), BOUND),
                             ("00000000#00000000", BOUND), ("s2" + good[2:], BOUND), (None, BOUND),
                             (".".join((head, "B" + "A" * 86, iv, locked)), BOUND),     # not a point on the curve
                             (good + "A", BOUND)):                                      # not base64url whole
            cs.new_key(self.key) if not self.key.exists() else None
            self.assertIsNone(cs.open_value(self.key, value, bound), value)
            self.assertFalse(self.key.exists(), "any try uses the key up")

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


if __name__ == "__main__":
    unittest.main()
