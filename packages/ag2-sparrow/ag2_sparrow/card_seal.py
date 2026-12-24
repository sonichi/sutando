"""A card field's value sealed for this agent alone (owner 11-28, option B): what is typed into a card's box (a
sign-in code) travels and rests in the room only as ciphertext that the holder of the card's private key opens.

The card's `input.seal` carries `{"alg": ALG, "key": <P-256 public key, SEC1 uncompressed, base64url>}`. The
client makes a key pair for the one click, does ECDH with the card's key, derives an AES-256-GCM key with
HKDF-SHA-256 (salt: its public key then the card's, both raw; info: INFO) and seals the value with
`binding(card_id, action)` as the additional data. It sends `s1.<its public key>.<iv>.<ciphertext+tag>`, each
unpadded base64url (as ag2-space/cinny-webclient#5161's sealField.ts). The shared vector is
tests/fixtures/seal-vector-v1.json.

The private key is one file, 0600, made exclusively beside the sign-in it belongs to, and gone after one
`open_value` (whatever it gave), past TTL_S, and with the sign-in's folder. It is never logged. A value
that is not sealed, or does not open, gives None: the caller never sees plaintext that came unsealed.
`cryptography` is imported only here, and only when a key is made or used. An interpreter that lacks it
(the desktop engine's own Python, which runs a self-run core's card scripts) takes the copy the desktop app
ships beside that Python, `engine/runtime/sparrow-crypto`, built for it (`_bundled_crypto`).
"""
from __future__ import annotations

import base64
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

ALG = "p256-hkdf-aesgcm-v1"
INFO = b"space.ag2.card.seal.v1"
PREFIX = "s1"
TTL_S = 600.0       # the sign-in's own wait (account.LOGIN_WAIT_S): a key never outlives it
KEY_RE = re.compile(r"B[A-Za-z0-9_-]{86}")     # 65 bytes, leading 0x04: an uncompressed point
VALUE_RE = re.compile(r"s1\.(B[A-Za-z0-9_-]{86})\.([A-Za-z0-9_-]{16})\.([A-Za-z0-9_-]{22,})")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def binding(card_id: str, action: str) -> bytes:
    """The additional data a sealed value is bound to: the card it was typed into and the action tapped."""
    return ("%s\n%s" % (card_id, action)).encode("utf-8")


# The desktop app's `cryptography` for its engine's Python, beside it in engine/runtime (fetch-python-deps.sh);
# a self-run core runs its card scripts with that Python, which has none installed.
BUNDLED_CRYPTO = "sparrow-crypto"


def _bundled_crypto_dirs() -> list:
    """Where the desktop app's `cryptography` may be for this interpreter: beside the runtime it was
    installed from (`sys.base_prefix` is `<runtime>/python`, for a venv made from it too). Never beside a
    venv's own folder, which whoever made the venv can write."""
    if not sys.base_prefix:
        return []
    return [os.path.join(os.path.dirname(os.path.realpath(sys.base_prefix)), BUNDLED_CRYPTO)]


def _load_crypto() -> tuple:
    """Every import a seal and an open make: one probe, so nothing passes it that sealing then lacks."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return (InvalidTag, hashes, serialization, ec, AESGCM, HKDF)


def _under(module, folder: str) -> bool:
    path = getattr(module, "__file__", None) or ""
    return bool(path) and os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def _bundled_crypto(load=None, dirs=None) -> None:
    """Make `cryptography` importable: as installed, else from the desktop app's folder beside this
    interpreter. The folder is put last on the path, so it never shadows an installed copy, and taken off
    again, with every module it loaded, when it does not load here (another Python's build, or a broken
    copy: any error, not only ImportError). Raises ImportError when there is none, so a caller refuses."""
    load = _load_crypto if load is None else load
    try:
        load()
        return
    except Exception as missing:  # noqa: BLE001 - a broken install is no install: refuse, never crash
        error = missing
    for d in _bundled_crypto_dirs() if dirs is None else dirs:
        if not os.path.isdir(os.path.join(d, "cryptography")) or d in sys.path:
            continue
        before = set(sys.modules)
        sys.path.append(d)
        try:
            load()
            return
        except Exception as e:  # noqa: BLE001 - as above
            error = e
            sys.path.remove(d)
            for name in set(sys.modules) - before:
                if name == "cryptography" or name.startswith("cryptography.") or _under(sys.modules[name], d):
                    del sys.modules[name]
    if isinstance(error, ImportError):
        raise error
    raise ImportError("cryptography cannot be loaded here (%s)" % type(error).__name__) from error


def _ec():
    _bundled_crypto()
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec


def _raw(public) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _aead(shared: bytes, sender: bytes, agent: bytes):
    _bundled_crypto()
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=sender + agent, info=INFO).derive(shared))


def _private(scalar: bytes):
    ec = _ec()
    return ec.derive_private_key(int.from_bytes(scalar, "big"), ec.SECP256R1())


def new_key(path, scalar: Optional[bytes] = None) -> dict:
    """Make the key pair of one sign-in: its private half written to `path` (0600, created exclusively),
    the card's `seal` returned. Raises OSError when the file cannot be made, ImportError without
    `cryptography`."""
    ec = _ec()
    key = _private(scalar) if scalar is not None else ec.generate_private_key(ec.SECP256R1())
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_numbers().private_value.to_bytes(32, "big"))
    return {"alg": ALG, "key": b64url(_raw(key.public_key()))}


def seal(card_key: str, value: str, bound: bytes, scalar: Optional[bytes] = None, iv: Optional[bytes] = None) -> str:
    """`value` sealed for the card whose public key is `card_key`, as a client does (tests, the vector)."""
    ec = _ec()
    agent = unb64url(card_key)
    mine = _private(scalar) if scalar is not None else ec.generate_private_key(ec.SECP256R1())
    sender = _raw(mine.public_key())
    shared = mine.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), agent))
    iv = os.urandom(12) if iv is None else iv
    locked = _aead(shared, sender, agent).encrypt(iv, value.encode("utf-8"), bound)
    return ".".join((PREFIX, b64url(sender), b64url(iv), b64url(locked)))


def forget(path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _destroy(path) -> None:
    """Remove a claimed key; where it cannot be removed, its bytes are overwritten so it opens nothing."""
    try:
        os.unlink(str(path))
    except OSError:
        try:
            with open(str(path), "r+b") as f:
                f.write(b"\0" * 32)
                f.truncate(0)
        except OSError:
            pass


def sealed(value) -> bool:
    """Whether `value` has the shape of a sealed value (`s1.<key>.<iv>.<ciphertext+tag>`). The shape only: it
    says nothing of whether any key opens it. For a gate that must not hold plaintext."""
    return isinstance(value, str) and bool(VALUE_RE.fullmatch(value))


def open_value(path, value, bound: bytes, now: Optional[float] = None) -> Optional[str]:
    """The value sealed for the key at `path` and bound to `bound`; None for anything else (not sealed, another
    key or binding, tampered, the key past TTL_S or gone).

    The key opens at most one value: it is claimed by an atomic rename before it is read, so of two callers
    only one gets it, and it is gone from `path` whatever happens next (a claim that cannot then be deleted
    is overwritten, and is no longer where any caller looks)."""
    p = Path(path)
    claimed = p.with_name("%s.taken-%d-%s" % (p.name, os.getpid(), os.urandom(6).hex()))
    try:
        os.rename(str(p), str(claimed))
    except OSError:
        return None
    try:
        fresh = (time.time() if now is None else now) - claimed.stat().st_mtime <= TTL_S
        scalar = claimed.read_bytes()
    except OSError:
        return None
    finally:
        _destroy(claimed)
    found = VALUE_RE.fullmatch(value) if isinstance(value, str) else None
    if not fresh or len(scalar) != 32 or not found:
        return None
    try:
        ec = _ec()
        from cryptography.exceptions import InvalidTag
    except ImportError:
        return None
    try:
        key = _private(scalar)
        agent = _raw(key.public_key())
        sender = unb64url(found.group(1))
        shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender))
        plain = _aead(shared, sender, agent).decrypt(unb64url(found.group(2)), unb64url(found.group(3)), bound)
        return plain.decode("utf-8")
    except (ValueError, InvalidTag, UnicodeDecodeError):
        return None
