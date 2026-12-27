#!/usr/bin/env python3
"""A Codex core's OpenAI API keys: added from the owner's phone through the same sealed card box as a Claude
core's Anthropic keys (claude_api_keys.py, whose box, index and Keychain code this uses as kind KIND), kept in
this computer's Keychain, and put in use by Codex's own `codex login --with-api-key`.

Each key is a generic-password item, service SERVICE, account its id (16 hex of a salted hash of the key);
`<workspace>/state/codex-api-keys.json` (0600) keeps per id only its last four characters and the owner's
optional name. "Use" reads the key from the Keychain into this process and hands it to `codex login
--with-api-key` on stdin, under the core's CODEX_HOME, so the only file that ever holds it is Codex's own
`auth.json` there. A running Codex reads its login at start, so the account card's switch path restarts the
core afterwards, as for any Codex account. The key is never on an argv, in a log, an output or a card.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
sys.path[:0] = [p for p in (str(_REPO / "src"), str(_HERE)) if p not in sys.path]

import claude_api_keys as api_keys  # noqa: E402
import claude_signins as signins  # noqa: E402

SERVICE = "Sutando saved OpenAI API key"
INDEX = ("state", "codex-api-keys.json")
KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,300}")
# The box's whole value: the key, then optionally a space and a name for it (as claude_api_keys.VALUE_WORDS).
VALUE_WORDS = r"sk-[A-Za-z0-9_-]{20,300}(?: +[A-Za-z0-9][A-Za-z0-9 ._'-]{0,31})?"
LOGIN_TIMEOUT_S = 60
# What `codex login` must not inherit: each would name another key or home than the one handed over.
INHERITED = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME")

BAD = ("That isn't an OpenAI API key (it starts with sk-, and an Anthropic key is not one), so I saved nothing. "
       "Tap Add API key… to try again.")
UNSEALED = ("That key didn't come encrypted for this box, so I dropped it unread and saved nothing. It may have "
            "travelled unencrypted: delete it in the OpenAI dashboard and make a new one, then tap Add API key… again.")
UNKNOWN_USE = ("I can't read the core's Codex sign-in file, so I can't tell whether that key is in use. I kept it.")
RESTARTS = "The core restarts to use it, once this turn has finished."


def parse(value: str) -> Optional[tuple]:
    """(key, name) of the box's opened value; None for anything else, an Anthropic key included."""
    got = api_keys.parse(value, VALUE_WORDS, KEY_RE)
    return None if got is None or got[0].startswith("sk-ant-") else got


KIND = api_keys.Kind(service=SERVICE, index=INDEX, salt=b"sutando-openai-api-key|", parse=parse, bad=BAD,
                     unsealed=UNSEALED, unknown_use=UNKNOWN_USE)


def key_id(key: str) -> str:
    return api_keys.key_id(key, KIND)


def key_in(auth_text: Optional[str]) -> str:
    """The id of the API key a Codex `auth.json` text holds, "" when it holds none (a ChatGPT sign-in)."""
    try:
        auth = json.loads(auth_text or "")
    except ValueError:
        return ""
    key = auth.get("OPENAI_API_KEY") if isinstance(auth, dict) else None
    return key_id(key) if isinstance(key, str) and KEY_RE.fullmatch(key) else ""


def active(home: Optional[Path]) -> Optional[str]:
    """The id of the API key `<home>/auth.json` holds ("" none or no file); None when that can't be read."""
    if home is None:
        return None
    try:
        text = (Path(home) / "auth.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return key_in(text) if isinstance(data, dict) else None


def saved(ws: Path, in_use: str = "") -> list:
    return api_keys.saved(ws, in_use, KIND)


def entry(ws: Path, kid: str) -> Optional[dict]:
    return api_keys.entry(ws, kid, KIND)


def forget(ws: Path, home: Optional[Path], kid: str) -> tuple:
    """(ok, words): the saved key removed, never the one the core's `auth.json` holds, nor when that is unknown."""
    return api_keys.forget(ws, None, kid, KIND, now_on=lambda: active(home))


def login(home: Path, kid: str, *, run=subprocess.run) -> None:
    """Codex's own API-key login into `home` with saved key `kid`, read back from `home`'s auth.json.
    Refused (its words a reason, never the key) when it did not take; the caller restores `auth.json`."""
    import codex_account
    try:
        key = signins._read(SERVICE, kid)
    except signins.KeychainError as e:
        raise api_keys.Refused(f"this Mac's Keychain didn't give its key ({e})") from None
    if not key or not KEY_RE.fullmatch(key):
        raise api_keys.Refused("its key is no longer in this Mac's Keychain")
    path = codex_account.launch_path()
    codex = shutil.which("codex", path=path)
    if not codex:
        raise api_keys.Refused("Codex isn't installed where the core finds it")
    env = {k: v for k, v in os.environ.items() if k not in INHERITED}
    env.update(CODEX_HOME=str(home), PATH=path)
    try:
        r = run([codex, "login", "--with-api-key"], input=key + "\n", capture_output=True, text=True,
                timeout=LOGIN_TIMEOUT_S, env=env, cwd=str(home))
    except (OSError, subprocess.SubprocessError) as e:
        raise api_keys.Refused(f"Codex's login could not run ({type(e).__name__})") from None
    if r.returncode != 0:
        raise api_keys.Refused(f"Codex's login refused it (exit {r.returncode})")
    if active(home) != kid:
        raise api_keys.Refused("Codex didn't keep the key in its sign-in file, where I can check it")
