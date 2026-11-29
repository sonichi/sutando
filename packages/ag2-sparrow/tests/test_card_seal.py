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
from ag2_sparrow import agent_card, card_seal as cs, card_seal_stdlib as crypto  # noqa: E402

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
        with mock.patch.object(crypto, "gcm_decrypt", return_value=b"\xff\xfe"):
            self.assertIsNone(cs.open_value(self.key, value, BOUND))

    def test_it_seals_and_opens_with_no_third_party_package_at_all(self):
        # The app installs this package offline with no dependencies: `cryptography` is not there.
        blocked = {name: None for name in ("cryptography", "cryptography.exceptions", "cryptography.hazmat")}
        with mock.patch.dict(sys.modules, blocked):
            seal = cs.new_key(self.key)
            value = cs.seal(seal["key"], "ABCD-12345", BOUND)
            self.assertEqual(cs.open_value(self.key, value, BOUND), "ABCD-12345")
        self.assertFalse(self.key.exists())


H = bytes.fromhex
try:
    import cryptography  # noqa: F401
    HAVE_CRYPTOGRAPHY = True
except ImportError:
    HAVE_CRYPTOGRAPHY = False


class Primitives(unittest.TestCase):
    """card_seal_stdlib against values published for each primitive, so it is checked where `cryptography`
    is not installed too."""

    def test_hkdf_sha256_gives_rfc_5869_test_case_1(self):
        okm = crypto.hkdf(H("0b" * 22), H("000102030405060708090a0b0c"), H("f0f1f2f3f4f5f6f7f8f9"), 42)
        self.assertEqual(okm.hex(), "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                                    "34007208d5b887185865")
        self.assertEqual(len(crypto.hkdf(b"k", b"", b"", 70)), 70, "no salt, and more than two blocks")

    def test_aes_256_gcm_gives_the_gcm_specs_test_cases_13_and_14(self):
        self.assertEqual(crypto.gcm_encrypt(bytes(32), bytes(12), b"", b"").hex(), "530f8afbc74536b9a963b4f1c4cb738b")
        sealed = crypto.gcm_encrypt(bytes(32), bytes(12), bytes(16), b"")
        self.assertEqual(sealed.hex(), "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")
        self.assertEqual(crypto.gcm_decrypt(bytes(32), bytes(12), sealed, b""), bytes(16))

    def test_p256_gives_rfc_5903s_256_bit_exchange(self):
        i = int("C88F01F510D9AC3F70A292DAA2316DE544E9AAB8AFE84049C62A9C57862D1433", 16)
        r = int("C6EF9C5D78AE012A011164ACB397CE2088685D8F06BF9BE0B283AB46476BEE53", 16)
        gi, gr = crypto.public_key(i), crypto.public_key(r)
        self.assertEqual(gi.hex().upper(), "04DAD0B65394221CF9B051E1FECA5787D098DFE637FC90B9EF945D0C3772581180"
                                           "5271A0461CDB8252D61F1C456FA3E59AB1F45B33ACCF5F58389E0577B8990BB3")
        self.assertEqual(gr.hex().upper(), "04D12DFB5289C8D4F81208B70270398C342296970A0BCCB74C736FC7554494BF63"
                                           "56FBF3CA366CC23E8157854C13C58D6AAC23F046ADA30F8353E74F33039872AB")
        shared = "D6840F6B42F6EDAFD13116E0E12565202FEF8E9ECE7DCE03812464D04B9442DE"
        self.assertEqual(crypto.ecdh(i, gr).hex().upper(), shared)
        self.assertEqual(crypto.ecdh(r, gi).hex().upper(), shared)

    def test_a_point_off_the_curve_a_scalar_out_of_range_or_a_bad_tag_is_refused(self):
        for raw in (b"\x04" + b"\x01" * 64, b"\x04" + bytes(64), b"\x02" + b"\x01" * 64, b"", b"\x04" + b"\x01" * 63):
            with self.assertRaises(ValueError, msg=raw[:4]):
                crypto.decode_point(raw)
        for scalar in (0, crypto.N, -1):
            with self.assertRaises(ValueError):
                crypto.multiply(scalar, crypto.G)
        self.assertEqual(crypto.multiply(crypto.N - 1, crypto.G), (crypto.G[0], crypto.P - crypto.G[1]))
        self.assertTrue(1 <= crypto.new_scalar() < crypto.N)
        sealed = crypto.gcm_encrypt(bytes(32), bytes(12), b"code", b"card")
        for wrong, aad, iv in ((sealed[:-1] + bytes((sealed[-1] ^ 1,)), b"card", bytes(12)), (sealed, b"other", bytes(12)),
                               (sealed, b"card", bytes(11)), (sealed[:15], b"card", bytes(12))):
            with self.assertRaises(ValueError):
                crypto.gcm_decrypt(bytes(32), iv, wrong, aad)
        for key, iv in ((bytes(31), bytes(12)), (bytes(32), bytes(16))):
            with self.assertRaises(ValueError):
                crypto.gcm_encrypt(key, iv, b"", b"")

    def test_ci_never_skips_the_comparison_with_cryptography(self):
        if os.environ.get("CI"):
            self.assertTrue(HAVE_CRYPTOGRAPHY, "CI installs `cryptography` so AgainstCryptography runs; it is missing")


@unittest.skipUnless(HAVE_CRYPTOGRAPHY, "`cryptography` is not installed here; CI's publish gate installs it")
class AgainstCryptography(unittest.TestCase):
    """The same inputs through `cryptography` (OpenSSL): every result must be identical."""

    def test_random_keys_values_and_bindings_agree_with_cryptography(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        def raw(key):
            return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        for _ in range(25):
            a, b = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
            d = a.private_numbers().private_value
            self.assertEqual(crypto.public_key(d), raw(a.public_key()))
            self.assertEqual(crypto.ecdh(d, raw(b.public_key())), a.exchange(ec.ECDH(), b.public_key()))
        for n in list(range(40)) + [127, 128, 129, 600]:
            key, iv, text, aad = os.urandom(32), os.urandom(12), os.urandom(n), os.urandom(n % 23)
            theirs = AESGCM(key).encrypt(iv, text, aad)
            self.assertEqual(crypto.gcm_encrypt(key, iv, text, aad), theirs, n)
            self.assertEqual(crypto.gcm_decrypt(key, iv, theirs, aad), text, n)
            salt, info = os.urandom(n), os.urandom(n % 19)
            self.assertEqual(crypto.hkdf(key, salt, info, 32),
                             HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(key), n)

    def test_a_value_cryptography_seals_opens_here_and_one_sealed_here_opens_there(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        tmp = Path(tempfile.mkdtemp())
        seal = cs.new_key(tmp / "seal")
        agent = cs.unb64url(seal["key"])
        mine = ec.generate_private_key(ec.SECP256R1())
        sender = mine.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        shared = mine.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), agent))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=sender + agent, info=cs.INFO).derive(shared)
        iv = os.urandom(12)
        value = ".".join((cs.PREFIX, cs.b64url(sender), cs.b64url(iv), cs.b64url(AESGCM(key).encrypt(iv, b"WXYZ-98765", BOUND))))
        self.assertEqual(cs.open_value(tmp / "seal", value, BOUND), "WXYZ-98765")
        # The other way: sealed here for a key `cryptography` holds.
        theirs = ec.generate_private_key(ec.SECP256R1())
        card_key = cs.b64url(theirs.public_key().public_bytes(serialization.Encoding.X962,
                                                               serialization.PublicFormat.UncompressedPoint))
        _, sent, nonce, locked = cs.seal(card_key, "ABCD-12345", BOUND).split(".")
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), cs.unb64url(sent))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=cs.unb64url(sent) + cs.unb64url(card_key),
                   info=cs.INFO).derive(theirs.exchange(ec.ECDH(), peer))
        self.assertEqual(AESGCM(key).decrypt(cs.unb64url(nonce), cs.unb64url(locked), BOUND), b"ABCD-12345")


if __name__ == "__main__":
    unittest.main()
