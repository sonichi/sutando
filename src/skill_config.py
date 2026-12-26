"""A skill's config value, read CLI > env > the host's `.env` > the skill's manifest `config` block
(skills/MANIFEST.md). The `.env` counts as env: launchers and hooks do not source it themselves.

Dependency-light, so a caller can ask whether an optional feature is on before importing any of
its code. The caller names the manifest; this module names no skill. `enabled()` never raises:
anything it cannot read is off.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping, Optional

TRUE = ("1", "true", "yes", "on")


def manifest_config(manifest: Path) -> dict:
    """The manifest's `config` block, or {} when it cannot be read."""
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cfg = data.get("config") if isinstance(data, dict) else None
    return cfg if isinstance(cfg, dict) else {}


# Malformed .env value (key reads as unset): a raw control char other than tab, bad UTF-8, an
# unclosed quote, or a tab inside the parsed value (tab only surrounds a value or a ` #`).
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_WS = " \t"


def dotenv_entry(key: str, repo_root: Optional[Path] = None) -> "tuple[str, bool]":
    """(value, valid) for `key` in the host's `.env`: the last non-empty value, or ("", False) when
    any line for the key is malformed (see the policy above). Lines split only at `\\n` (a
    trailing `\\r` ends a CRLF line), so no other separator can cut a value. Never raises."""
    try:
        from sutando_config import resolve_dotenv
        raw = resolve_dotenv(repo_root).read_bytes()
    except Exception:  # noqa: BLE001 - an unreadable .env is an absent one
        return "", True
    found = ""
    for bline in raw.split(b"\n"):
        if bline.endswith(b"\r"):
            bline = bline[:-1]
        line = bline.decode("utf-8", "surrogateescape").lstrip(_WS)
        if line.startswith("export "):
            line = line[7:].lstrip(_WS)
        name, sep, val = line.partition("=")
        if not sep or name.strip(_WS) != key:
            continue
        value = _dotenv_scalar(val)
        if value is None:
            return "", False
        found = value or found
    return found, True


def dotenv_value(key: str, repo_root: Optional[Path] = None) -> str:
    """The last non-empty `KEY=value` line of the host's `.env`, or "" when absent or malformed."""
    value, valid = dotenv_entry(key, repo_root)
    return value if valid else ""


def _dotenv_scalar(val: str) -> "Optional[str]":
    """One .env value, or None when malformed: a quoted value ends at its closing quote (a # inside
    stays), else a ` #` starts a comment."""
    if _CONTROL.search(val) or any("\udc80" <= c <= "\udcff" for c in val):
        return None
    val = val.strip(_WS)
    if val[:1] in ("\"", "'"):
        end = val.find(val[0], 1)
        if end == -1:
            return None
        value = val[1:end].strip(_WS)
    else:
        value = re.split(r"(?:^|[ \t])#", val, maxsplit=1)[0].strip(_WS)
    return None if "\t" in value else value


def config_value(key: str, manifest: Optional[Path] = None, cli=None,
                 environ: Optional[Mapping[str, str]] = None, manifest_cfg: Optional[Mapping] = None,
                 repo_root: Optional[Path] = None) -> str:
    """CLI > env > host .env (of `repo_root`, else this checkout) > manifest config; empty counts as unset."""
    if cli is not None and str(cli).strip():
        return str(cli).strip()
    env = os.environ if environ is None else environ
    if str(env.get(key) or "").strip():
        return str(env[key]).strip()
    if environ is None and (host := dotenv_value(key, repo_root)):
        return host
    cfg = (manifest_config(manifest) if manifest is not None else {}) if manifest_cfg is None else manifest_cfg
    return str(cfg.get(key) or "").strip()


def enabled(key: str, manifest: Path, environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the key reads as true; any fault reads as off."""
    try:
        return config_value(key, manifest, environ=environ).lower() in TRUE
    except Exception:  # noqa: BLE001 - an unreadable switch is an off switch
        return False


def defer_to_dotenv(records: bytes, repo_root: Optional[Path] = None) -> bytes:
    """NUL-framed `KEY=default` records, each key the host `.env` sets reduced to a bare `KEY`.

    A launcher exports a `KEY=default` record's default when the env lacks the key, and exports
    nothing for a bare `KEY` (it still forwards a value the env already has). The `.env` value is
    never returned: an exported value would sit at env rank, and copying it would let a manifest
    (third-party input) choose host data to put in the environment. Readers already take that
    key from the `.env` (`config_value`). A malformed `.env` line counts as unset."""
    out = []
    for rec in records.split(b"\0"):
        key, sep, _default = rec.partition(b"=")
        if not sep:
            continue
        deferred = dotenv_value(key.decode("utf-8", "surrogateescape"), repo_root)
        out.append((key if deferred else rec) + b"\0")
    return b"".join(out)


if __name__ == "__main__":  # `dotenv KEY [REPO]` / `value KEY MANIFEST [REPO]` / `dotenv-defer [REPO]`
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if len(sys.argv) >= 2 and sys.argv[1] == "dotenv-defer":
        sys.stdout.buffer.write(defer_to_dotenv(
            sys.stdin.buffer.read(), Path(sys.argv[2]) if len(sys.argv) > 2 else None))
    elif len(sys.argv) >= 3 and sys.argv[1] == "dotenv":
        sys.stdout.write(dotenv_value(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None))
    elif len(sys.argv) >= 4 and sys.argv[1] == "value":
        sys.stdout.write(config_value(sys.argv[2], Path(sys.argv[3]),
                                      repo_root=Path(sys.argv[4]) if len(sys.argv) > 4 else None))
