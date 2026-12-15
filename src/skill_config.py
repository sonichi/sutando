"""A skill's config value, read CLI > env > the host's `.env` > the host's workspace
`hosts/<host>/skill-config.json` > the skill's manifest `config` block (skills/MANIFEST.md).
The `.env` counts as env: launchers and hooks do not source it themselves.

Dependency-light, so a caller can ask whether an optional feature is on before importing any of
its code. The caller names the manifest; this module names no skill. `enabled()` never raises:
anything it cannot read is off.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Mapping, Optional

TRUE = ("1", "true", "yes", "on")
HOST_CONFIG_FILE = "skill-config.json"
# Manifest field naming config keys that grant authority: env and the host's own .env only, never the
# workspace-synced host file. A malformed field refuses the host file for the whole skill.
LOCAL_ONLY_FIELD = "local_only_config"
_warned_bad_host_config: set = set()
_warned_local_only: set = set()


def manifest_config(manifest: Path) -> dict:
    """The manifest's `config` block, or {} when it cannot be read."""
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cfg = data.get("config") if isinstance(data, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def manifest_skill_name(manifest: Path) -> str:
    """The manifest's `name`, else its directory's name: the key a host config file uses."""
    try:
        name = json.loads(Path(manifest).read_text(encoding="utf-8")).get("name")
    except (OSError, ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and name.strip() else Path(manifest).resolve().parent.name


def local_only_keys(manifest: Path) -> Optional[frozenset]:
    """The manifest's `local_only_config` keys; None (every key local-only) when unreadable or malformed."""
    try:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get(LOCAL_ONLY_FIELD, []) if isinstance(data, dict) else None
    if not isinstance(raw, list) or not all(isinstance(k, str) for k in raw):
        return None
    return frozenset(raw)


def host_overrides(manifest: Path, declared: Optional[Mapping] = None, skill: Optional[str] = None,
                   workspace: Optional[Path] = None, host: Optional[str] = None) -> dict:
    """The host file's non-empty values for keys `manifest` declares, minus its local-only keys."""
    declared = manifest_config(manifest) if declared is None else declared
    if not declared:
        return {}
    local_only = local_only_keys(manifest)
    values = host_skill_config(skill or manifest_skill_name(manifest), workspace, host)
    out = {}
    for k, v in values.items():
        if k not in declared or not v.strip():
            continue
        if local_only is None or k in local_only:
            if (str(manifest), k) not in _warned_local_only:
                _warned_local_only.add((str(manifest), k))
                print(f"skill_config: ignoring {k} from {HOST_CONFIG_FILE}: it is local-only "
                      "(set it in the environment or the host .env)", file=sys.stderr)
            continue
        out[k] = v.strip()
    return out


def host_config_path(workspace: Optional[Path] = None, host: Optional[str] = None) -> Optional[Path]:
    """`<workspace>/hosts/<host>/skill-config.json`, or None when either cannot be resolved."""
    try:
        if workspace is None:
            from workspace_default import resolve_workspace
            workspace = resolve_workspace(migrate=False)
        # The host label can shell out (scutil); skip it when no host has the file.
        if not host and not any(Path(workspace).glob(f"hosts/*/{HOST_CONFIG_FILE}")):
            return None
        if not host:
            from util_paths import host_label
            host = host_label()
    except Exception:  # noqa: BLE001 - no workspace or host means no host file
        return None
    return Path(workspace) / "hosts" / host / HOST_CONFIG_FILE


def host_skill_config(skill: str, workspace: Optional[Path] = None, host: Optional[str] = None) -> dict:
    """This host's `{"KEY": "value"}` for `skill` from its skill-config.json, or {} (never raises)."""
    path = host_config_path(workspace, host)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {}
    except ValueError as err:
        if str(path) not in _warned_bad_host_config:
            _warned_bad_host_config.add(str(path))
            print(f"skill_config: ignoring {path}: invalid JSON ({err})", file=sys.stderr)
        return {}
    entry = data.get(skill) if isinstance(data, dict) else None
    return {k: v for k, v in entry.items() if isinstance(v, str)} if isinstance(entry, dict) else {}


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
                 environ: Optional[Mapping[str, str]] = None, manifest_cfg: Optional[Mapping] = None,
                 repo_root: Optional[Path] = None, skill: Optional[str] = None,
                 workspace: Optional[Path] = None, host: Optional[str] = None) -> str:
    """CLI > env > host .env (of `repo_root`, else this checkout) > host skill-config.json > manifest
    config; empty counts as unset. The host file only overrides a key `manifest` declares and does not
    list in `local_only_config`; without a manifest path it is not consulted."""
    if cli is not None and str(cli).strip():
        return str(cli).strip()
    env = os.environ if environ is None else environ
    if str(env.get(key) or "").strip():
        return str(env[key]).strip()
    # An injected environ keeps the lookup pure (manifest only) unless the caller names a workspace too.
    real = environ is None or environ is os.environ
    return _below_env(key, manifest, manifest_cfg, repo_root, skill, workspace, host,
                      dotenv=real, host_file=real or workspace is not None)[0]


def host_default(key: str, manifest: Optional[Path] = None, manifest_cfg: Optional[Mapping] = None,
                 repo_root: Optional[Path] = None, skill: Optional[str] = None) -> str:
    """The tiers below env: host .env > host skill-config.json > manifest config; for a reader that
    keeps its own CLI and env handling (e.g. set-ness rather than emptiness)."""
    return host_default_source(key, manifest, manifest_cfg, repo_root, skill)[0]


def host_default_source(key: str, manifest: Optional[Path] = None, manifest_cfg: Optional[Mapping] = None,
                        repo_root: Optional[Path] = None, skill: Optional[str] = None) -> "tuple[str, str]":
    """`host_default` and the tier it came from: ".env", "skill-config.json", "manifest", or "unset"."""
    return _below_env(key, manifest, manifest_cfg, repo_root, skill, None, None, dotenv=True, host_file=True)


def _below_env(key, manifest, manifest_cfg, repo_root, skill, workspace, host,
               dotenv: bool, host_file: bool) -> "tuple[str, str]":
    if dotenv and (val := dotenv_value(key, repo_root)):
        return val, ".env"
    cfg = (manifest_config(manifest) if manifest is not None else {}) if manifest_cfg is None else manifest_cfg
    if host_file and key in cfg and manifest is not None:
        if (val := host_overrides(manifest, cfg, skill, workspace, host).get(key)):
            return val, HOST_CONFIG_FILE
    val = str(cfg.get(key) or "").strip()
    return (val, "manifest") if val else ("", "unset")


def enabled(key: str, manifest: Path, environ: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the key reads as true; any fault reads as off."""
    try:
        return config_value(key, manifest, environ=environ).lower() in TRUE
    except Exception:  # noqa: BLE001 - an unreadable switch is an off switch
        return False


if __name__ == "__main__":  # `dotenv KEY [REPO]` / `value|default KEY MANIFEST [REPO]`: shell lookups
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if len(sys.argv) >= 3 and sys.argv[1] == "dotenv":
        sys.stdout.write(dotenv_value(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None))
    elif len(sys.argv) >= 3 and sys.argv[1] == "defaults":  # `defaults MANIFEST [REPO]`: JSON, every declared key
        manifest_path = Path(sys.argv[2])
        root = Path(sys.argv[3]) if len(sys.argv) > 3 else None
        sys.stdout.write(json.dumps({k: host_default(k, manifest_path, repo_root=root)
                                     for k in manifest_config(manifest_path)}))
    elif len(sys.argv) >= 4 and sys.argv[1] in ("value", "default"):
        lookup = config_value if sys.argv[1] == "value" else host_default
        sys.stdout.write(lookup(sys.argv[2], Path(sys.argv[3]),
                                repo_root=Path(sys.argv[4]) if len(sys.argv) > 4 else None))
