"""The three primitives of a card's sealed input (card_seal), in the standard library alone: ECDH on P-256,
HKDF-SHA-256 and AES-256-GCM.

Why not `cryptography`: the desktop app installs this package offline with no dependencies, and `cryptography`
stopped publishing Intel-Mac wheels with 49.0.0, so it cannot be bundled for every Mac the app runs on.
Without these a sign-in's key could not be made at all.

What this is for, and is not: one key per sign-in, used for one ECDH and one decryption of a short value, on
the owner's own computer, gone within ten minutes. It is not a general library. The scalar multiplication is a
Montgomery ladder over Jacobian coordinates and the tag is compared in constant time, but Python integers are
not constant-time: do not use this where an attacker can time many operations under one long-lived key.

Checked against the vector shared with the web and phone clients (tests/fixtures/seal-vector-v1.json), NIST's
AES-GCM and P-256 values, and `cryptography` itself where it is installed (tests/test_card_seal.py).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

# ── P-256 (secp256r1) ──
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)
_INF = (0, 1, 0)      # Jacobian (X, Y, Z): Z == 0 is the point at infinity


def on_curve(x: int, y: int) -> bool:
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def _double(pt):
    x, y, z = pt
    if z == 0 or y == 0:
        return _INF
    yy = y * y % P
    s = 4 * x * yy % P
    zz = z * z % P
    m = 3 * (x - zz) * (x + zz) % P       # a = -3
    nx = (m * m - 2 * s) % P
    return nx, (m * (s - nx) - 8 * yy * yy) % P, 2 * y * z % P


def _add(p1, p2):
    if p1[2] == 0:
        return p2
    if p2[2] == 0:
        return p1
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    z1z1, z2z2 = z1 * z1 % P, z2 * z2 % P
    u1, u2 = x1 * z2z2 % P, x2 * z1z1 % P
    s1, s2 = y1 * z2 * z2z2 % P, y2 * z1 * z1z1 % P
    if u1 == u2:
        return _double(p1) if s1 == s2 else _INF
    h, r = (u2 - u1) % P, (s2 - s1) % P
    hh = h * h % P
    hhh, v = h * hh % P, u1 * hh % P
    nx = (r * r - hhh - 2 * v) % P
    return nx, (r * (v - nx) - s1 * hhh) % P, h * z1 * z2 % P


def multiply(scalar: int, point) -> tuple:
    """`scalar` times the affine `point`, affine; a Montgomery ladder over all 256 bits. Raises ValueError for a
    scalar outside [1, N-1], a point off the curve, or a result at infinity."""
    if not 1 <= scalar < N or not on_curve(*point):
        raise ValueError("not a P-256 scalar and point")
    r0, r1 = _INF, (point[0], point[1], 1)
    for i in range(255, -1, -1):
        if (scalar >> i) & 1:
            r0, r1 = _add(r0, r1), _double(r1)
        else:
            r0, r1 = _double(r0), _add(r0, r1)
    x, y, z = r0
    if z == 0:
        raise ValueError("the result is the point at infinity")
    zi = pow(z, -1, P)
    zi2 = zi * zi % P
    return x * zi2 % P, y * zi2 * zi % P


def encode_point(point) -> bytes:
    """SEC1 uncompressed: 0x04, X, Y."""
    return b"\x04" + point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def decode_point(raw: bytes) -> tuple:
    """An uncompressed P-256 public key, checked to be on the curve. Raises ValueError for anything else."""
    if len(raw) != 65 or raw[0] != 4:
        raise ValueError("not an uncompressed P-256 point")
    point = int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:], "big")
    if not on_curve(*point):
        raise ValueError("the point is not on P-256")
    return point


def new_scalar() -> int:
    """A private scalar in [1, N-1] from the system's random source."""
    return secrets.randbelow(N - 1) + 1


def public_key(scalar: int) -> bytes:
    return encode_point(multiply(scalar, G))


def ecdh(scalar: int, peer: bytes) -> bytes:
    """The shared secret with the public key `peer`: the X coordinate, 32 bytes."""
    return multiply(scalar, decode_point(peer))[0].to_bytes(32, "big")


# ── HKDF-SHA-256 (RFC 5869) ──
def hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes((counter,)), hashlib.sha256).digest()
        out, counter = out + block, counter + 1
    return out[:length]


# ── AES-256 (FIPS 197), the block encryption only: GCM needs no decryption ──
def _sbox() -> bytes:
    box, p, q = [0] * 256, 1, 1
    while True:
        p = (p ^ (p << 1) ^ (0x1B if p & 0x80 else 0)) & 0xFF      # p * 3 in GF(2^8)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09                                              # q / 3
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        box[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    box[0] = 0x63
    return bytes(box)


_SBOX = _sbox()
_X2 = bytes(((b << 1) ^ (0x1B if b & 0x80 else 0)) & 0xFF for b in range(256))


def _expand(key: bytes) -> list:
    if len(key) != 32:
        raise ValueError("AES-256 takes a 32-byte key")
    words, rcon = [list(key[i:i + 4]) for i in range(0, 32, 4)], 1
    for i in range(8, 60):
        t = list(words[i - 1])
        if i % 8 == 0:
            t = [_SBOX[t[1]] ^ rcon, _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
            rcon = _X2[rcon]
        elif i % 8 == 4:
            t = [_SBOX[b] for b in t]
        words.append([a ^ b for a, b in zip(words[i - 8], t)])
    return [bytes(sum(words[r * 4:r * 4 + 4], [])) for r in range(15)]


def _encrypt_block(round_keys: list, block: bytes) -> bytes:
    s = [a ^ b for a, b in zip(block, round_keys[0])]
    for rnd in range(1, 15):
        s = [_SBOX[b] for b in s]
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]         # ShiftRows, column-major state
        if rnd < 14:
            mixed = []
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c:c + 4]
                t = a0 ^ a1 ^ a2 ^ a3
                mixed += [a0 ^ t ^ _X2[a0 ^ a1], a1 ^ t ^ _X2[a1 ^ a2], a2 ^ t ^ _X2[a2 ^ a3], a3 ^ t ^ _X2[a3 ^ a0]]
            s = mixed
        s = [a ^ b for a, b in zip(s, round_keys[rnd])]
    return bytes(s)


# ── GCM (NIST SP 800-38D), 96-bit IV, 128-bit tag ──
_R = 0xE1 << 120


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(127, -1, -1):
        if (x >> i) & 1:
            z ^= y
        y = (y >> 1) ^ _R if y & 1 else y >> 1
    return z


def _ghash(h: int, aad: bytes, data: bytes) -> int:
    y = 0
    for chunk in (aad, data):
        for i in range(0, len(chunk), 16):
            y = _gf_mul(y ^ int.from_bytes(chunk[i:i + 16].ljust(16, b"\x00"), "big"), h)
    return _gf_mul(y ^ ((len(aad) * 8) << 64 | (len(data) * 8)), h)


def _ctr(round_keys: list, iv: bytes, data: bytes) -> bytes:
    out = bytearray()
    for n, i in enumerate(range(0, len(data), 16), 2):
        stream = _encrypt_block(round_keys, iv + n.to_bytes(4, "big"))
        out += bytes(a ^ b for a, b in zip(data[i:i + 16], stream))
    return bytes(out)


def _tag(round_keys: list, iv: bytes, aad: bytes, ciphertext: bytes) -> bytes:
    h = int.from_bytes(_encrypt_block(round_keys, b"\x00" * 16), "big")
    s = _ghash(h, aad, ciphertext).to_bytes(16, "big")
    return bytes(a ^ b for a, b in zip(s, _encrypt_block(round_keys, iv + b"\x00\x00\x00\x01")))


def gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """The ciphertext with its 16-byte tag after it."""
    if len(iv) != 12:
        raise ValueError("this GCM takes a 12-byte IV")
    round_keys = _expand(key)
    ciphertext = _ctr(round_keys, iv, plaintext)
    return ciphertext + _tag(round_keys, iv, aad, ciphertext)


def gcm_decrypt(key: bytes, iv: bytes, sealed: bytes, aad: bytes) -> bytes:
    """The plaintext of `sealed` (ciphertext then tag). Raises ValueError when the tag does not match: nothing
    is decrypted before it is checked."""
    if len(iv) != 12 or len(sealed) < 16:
        raise ValueError("not a 12-byte IV and a tagged ciphertext")
    round_keys = _expand(key)
    ciphertext, tag = sealed[:-16], sealed[-16:]
    if not hmac.compare_digest(tag, _tag(round_keys, iv, aad, ciphertext)):
        raise ValueError("the tag does not match")
    return _ctr(round_keys, iv, ciphertext)
