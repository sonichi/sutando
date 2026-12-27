#!/usr/bin/env python3
"""Per-account `claude setup-token` tokens for the Claude core, used by the credential proxy.

A browser sign-in stops at a hard time limit ("Login reached its time limit"); a setup token does
not. Each token belongs to one Claude account: the Keychain item `CLAUDE_CODE_OAUTH_TOKEN_<key>`
(account `sutando`), where `<key>` is the account key the account switch uses
(src/claude_account.account_digest). For the account the core's folder is on, the credential proxy
injects that account's token when one exists, else that account's sign-in, as before.

The core itself never holds a token. Each launch on the core's own folder, routed through the local
proxy, once a token is enrolled, is issued a random client secret (CLIENT_PREFIX + 64 hex) as
CLAUDE_CODE_OAUTH_TOKEN. The proxy substitutes a token only for a secret listed in the owner-only
registry `<workspace>/state/claude-setup-token/clients`, one line per session: a relaunch replaces
that session's secret. It reaches the session through a one-time 0600 file the pane reads and
deletes, never an argv.
The non-secret index `<workspace>/state/claude-setup-tokens.json` names the accounts with a token.

  claude_setup_token.py client --config-dir DIR --session S   issue S a secret; print its file
  claude_setup_token.py enroll [--config-dir DIR] store a token for DIR's account (Keychain prompt)
  claude_setup_token.py remove [--config-dir DIR] delete DIR's account's token
  claude_setup_token.py status [--config-dir DIR] whether DIR's account has a token
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Mapping, MutableMapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_account  # noqa: E402
import vault_intercept  # noqa: E402

CLIENT_PREFIX = "sutando-client-"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
SERVICE_PREFIX = "CLAUDE_CODE_OAUTH_TOKEN_"
INDEX_NAME = "claude-setup-tokens.json"
CLIENT_DIR = "claude-setup-token"
REGISTRY = "clients"
LOCK = "clients.lock"
REGISTRY_KEEP = 32
LAUNCH_FILE_MAX_AGE_S = 3600
_KEY = re.compile(r"[0-9a-f]{16}")
_SECRET = re.compile(re.escape(CLIENT_PREFIX) + r"[0-9a-f]{64}")
_SESSION = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_GENERATION = re.compile(r"[0-9a-f]{16}")
_LOCAL_PROXY = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\]):7846/?$")


def is_local_proxy(url: Optional[str]) -> bool:
    """The base URL is the local credential proxy, the only route that substitutes a setup token."""
    return bool(_LOCAL_PROXY.match(url or ""))


def service_for(key: Optional[str]) -> Optional[str]:
    """The Keychain service of an account's token; None for anything that is not an account key."""
    return f"{SERVICE_PREFIX}{key}" if key and _KEY.fullmatch(key) else None


def has_token(key: Optional[str], exists: Callable[[str], bool] = vault_intercept.vault_key_exists) -> bool:
    """The account has a token in the Keychain; its value is not read."""
    service = service_for(key)
    return bool(service) and exists(service)


def strip_client_secret(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """`env` without an inherited client secret, so no relaunch, probe or file write carries it."""
    if (env.get(TOKEN_ENV) or "").startswith(CLIENT_PREFIX):
        del env[TOKEN_ENV]
    return env


def _workspace(workspace: Optional[Path]) -> Path:
    from workspace_default import resolve_workspace
    return workspace or resolve_workspace()


def index_path(workspace: Optional[Path] = None) -> Path:
    from workspace_default import status_path
    return status_path(INDEX_NAME, _workspace(workspace))


def client_dir(workspace: Optional[Path] = None) -> Path:
    from workspace_default import status_path
    return status_path(CLIENT_DIR, _workspace(workspace))


def read_index(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if _KEY.fullmatch(k)} if isinstance(data, dict) else {}


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_index(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(path, json.dumps(data, indent=2, sort_keys=True))


def registry_entries(dir_: Path) -> list:
    """[(session, secret, generation)] in issue order; malformed lines are dropped."""
    try:
        lines = (dir_ / REGISTRY).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = [ln.split() for ln in lines]
    return [(r[0], r[1], r[2]) for r in rows if len(r) == 3 and _SESSION.fullmatch(r[0])
            and _SECRET.fullmatch(r[1]) and _GENERATION.fullmatch(r[2])]


def record_name(session: str, generation: str) -> str:
    """The process record one launch publishes; named by generation, so a late older launch never replaces it."""
    return f"pid-{session}.{generation}"


def read_registry(dir_: Path) -> list:
    """[(session, secret)] in issue order."""
    return [(s, v) for s, v, _ in registry_entries(dir_)]


def issue_client(dir_: Path, session: str, now: Callable = time.time) -> Path:
    """A fresh secret for `session`, replacing that session's previous one in the registry (so a relaunch
    retires the old secret; other sessions keep theirs), put in a one-time launch file the pane reads and
    deletes. The newest REGISTRY_KEEP sessions are kept; stale launch files are swept."""
    if not _SESSION.fullmatch(session or ""):
        raise ValueError("a session name is required")
    dir_.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dir_, 0o700)
    secret = CLIENT_PREFIX + secrets.token_hex(32)
    # Binds this launch's registry line to its pid record, so a record of an earlier launch never matches.
    generation = secrets.token_hex(8)
    # One writer at a time: concurrent launches must not drop each other's registry line.
    fd = os.open(dir_ / LOCK, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        kept = ([e for e in registry_entries(dir_) if e[0] != session] + [(session, secret, generation)])[-REGISTRY_KEEP:]
        _write_private(dir_ / REGISTRY, "".join(f"{s} {v} {g}\n" for s, v, g in kept))
        # Each launch publishes its own `pid-<session>.<generation>`; records of no current line are swept.
        current = {record_name(s, g) for s, _, g in kept}
        for old in dir_.glob("pid-*"):
            if old.name not in current:
                with contextlib.suppress(OSError):
                    old.unlink()
    finally:
        os.close(fd)
    for old in dir_.glob("launch-*"):
        with contextlib.suppress(OSError):
            if now() - old.stat().st_mtime > LAUNCH_FILE_MAX_AGE_S:
                old.unlink()
    launch = dir_ / f"launch-{secrets.token_hex(8)}"
    _write_private(launch, f"{secret} {generation}\n")
    return launch


def _same_dir(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and bool(b) and os.path.realpath(a) == os.path.realpath(b)


def route_allows_setup_token(env: Mapping[str, str], direct: Optional[bool], before_routing: bool) -> bool:
    """The one route rule preflight and launcher share: never when sessions go direct; a set base URL
    must be the local proxy; an unset one passes only `before_routing` (startup sets it later)."""
    if direct is True:
        return False
    base = env.get("ANTHROPIC_BASE_URL") or ""
    return is_local_proxy(base) if base else before_routing


def eligible(config_dir: Optional[str], env: Mapping[str, str], index: dict,
             core_dir: Optional[str], platform: Optional[str] = None) -> bool:
    """A launch on the core's own folder, routed through the local proxy, once any account has a token.
    Never a worker on its own folder, another route, or an install with nothing enrolled."""
    if (platform or sys.platform) != "darwin" or not index:
        return False
    if not route_allows_setup_token(env, None, before_routing=False):
        return False
    return _same_dir(config_dir, core_dir)


def _account(config_dir: Optional[str]) -> tuple:
    acct = claude_account.oauth_account(config_dir)
    ident = claude_account.account_identity(acct) or {}
    return claude_account.account_digest(acct), ident.get("label", "")


def enroll(config_dir: str, index: Path, run: Callable = subprocess.run,
           exists: Callable[[str], bool] = vault_intercept.vault_key_exists, now: Callable = time.time) -> int:
    key, label = _account(config_dir)
    if not key:
        print("Sign in to the account once (claude auth login), then run this again.", file=sys.stderr)
        return 1
    service = service_for(key)
    print(f"Paste the setup token for {label or 'this account'} at the prompt (it is not shown).")
    # `-w` last: security prompts on the terminal, so the token is on no argv and in no file. No
    # vault_intercept.writer_lock here: held while a person pastes, it would block every other writer.
    run(["security", "add-generic-password", "-U", "-a", "sutando", "-s", service, "-w"])
    if not exists(service):
        print("No token was stored.", file=sys.stderr)
        return 1
    data = read_index(index)
    first = not data
    data[key] = {"label": label, "enrolled_at": int(now())}
    write_index(index, data)
    print(f"Stored. {label or 'This account'} now runs on its setup token."
          + (" Restart the core once so it starts on it." if first else ""))
    return 0


def remove(config_dir: str, index: Path, delete: Callable = vault_intercept.delete_unlisted_item) -> int:
    key, label = _account(config_dir)
    service = service_for(key)
    if service:
        try:
            delete(service)
        except vault_intercept.StateUnknown:
            print("Not removed for certain: the Keychain gave no answer. The entry stays; run this again.", file=sys.stderr)
            return 1
        except RuntimeError as e:
            why = {vault_intercept.VaultBusy: "another secret is being saved",
                   vault_intercept.LockUnavailable: "the vault's lock file could not be opened"}
            print("Not removed: " + why.get(type(e), "the Keychain still holds the token")
                  + ". The entry stays; run this again.", file=sys.stderr)
            return 1
    data = read_index(index)
    data.pop(key or "", None)
    write_index(index, data)
    print(f"Removed. {label or 'This account'} uses its sign-in again"
          + ("; restart the core to stop issuing setup-token clients." if not data else "."))
    return 0


def main(argv) -> int:
    p = argparse.ArgumentParser(prog="claude_setup_token.py")
    p.add_argument("verb", choices=("client", "enroll", "remove", "status"))
    p.add_argument("--config-dir", default=None)
    p.add_argument("--session", default="")
    a = p.parse_args(argv)
    core_dir = claude_account.core_config_dir()
    config_dir = a.config_dir or core_dir
    index = index_path()
    if a.verb == "client":
        if a.session and eligible(config_dir, os.environ, read_index(index), core_dir):
            print(issue_client(client_dir(), a.session))
        return 0
    if a.verb == "enroll":
        return enroll(config_dir, index)
    if a.verb == "remove":
        return remove(config_dir, index)
    key, label = _account(config_dir)
    print(f"{label or 'This account'}: " + ("runs on its setup token" if has_token(key) else "no setup token"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
