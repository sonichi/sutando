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


def dotenv_value(key: str, repo_root: Optional[Path] = None) -> str:
    """The last non-empty `KEY=value` line of the host's `.env`, or "" (never raises)."""
    try:
        from sutando_config import resolve_dotenv
        lines = resolve_dotenv(repo_root).read_text(encoding="utf-8").splitlines()
    except Exception:  # noqa: BLE001 - an unreadable .env is an absent one
        return ""
    found = ""
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, sep, val = line.partition("=")
        if not sep or name.strip() != key:
            continue
        found = _dotenv_scalar(val) or found
    return found


def _dotenv_scalar(val: str) -> str:
    """One .env value: a quoted value ends at its closing quote (a # inside stays), else a ` #` starts a comment."""
    val = val.strip()
    if val[:1] in ("\"", "'"):
        end = val.find(val[0], 1)
        if end != -1:
            return val[1:end].strip()
    return re.split(r"(?:^|\s)#", val, maxsplit=1)[0].strip()


def config_value(key: str, manifest: Optional[Path] = None, cli=None,
                 environ: Optional[Mapping[str, str]] = None, manifest_cfg: Optional[Mapping] = None) -> str:
    """CLI > env > host .env > manifest config; an empty value counts as unset."""
    if cli is not None and str(cli).strip():
        return str(cli).strip()
    env = os.environ if environ is None else environ
    if str(env.get(key) or "").strip():
        return str(env[key]).strip()
    if environ is None and (host := dotenv_value(key)):
        return host
    cfg = (manifest_config(manifest) if manifest is not None else {}) if manifest_cfg is None else manifest_cfg
    return str(cfg.get(key) or "").strip()


def declaring_manifest(key: str, roots=None) -> Optional[Path]:
    """The manifest under the skill roots (`skill_roots.skill_roots`, in their order) whose `config` block
    declares `key`, for a core reader that names no skill; None when none does."""
    import skill_roots
    for _, manifest in skill_roots._manifests(skill_roots.skill_roots() if roots is None else roots):
        if key in manifest_config(manifest):
            return manifest
    return None


def enabled(key: str, manifest: Path, environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the key reads as true; any fault reads as off."""
    try:
        return config_value(key, manifest, environ=environ).lower() in TRUE
    except Exception:  # noqa: BLE001 - an unreadable switch is an off switch
        return False


if __name__ == "__main__":  # `skill_config.py dotenv KEY [REPO]`: the shell launchers' lookup
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "dotenv":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        sys.stdout.write(dotenv_value(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None))
