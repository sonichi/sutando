#!/usr/bin/env python3
"""Shared authority for whether Claude quota telemetry is usable.

Several readers interpret the same workspace state -- the credential proxy's
`state/quota-state.json` -- so the policy lives here and each reader calls it:
the quota tools (`skills/quota-tracker`, `skills/proactive-loop`), health-check,
the dashboard, and the delivery gate (`src/delivery/pane_gate.py`).

The record is the provider's own statement, refreshed by real traffic, but it
only speaks for a seat whose requests go THROUGH the proxy: a fresh `allowed`
written by some other process says nothing about an unrouted seat. So the one
decision is routed AND fresh AND accepted, never any of those alone.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from workspace_default import status_read_path

PROXY_PORT = 7846
PROXY_SCHEME = "http"
PROXY_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def points_at_credential_proxy(base_url: "str | None") -> bool:
    """Return whether *base_url* targets this host's credential proxy."""
    if not base_url:
        return False
    try:
        parsed = urlparse(base_url if "//" in base_url else "//" + base_url)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        return False
    scheme = (parsed.scheme or PROXY_SCHEME).lower()
    return (
        scheme == PROXY_SCHEME
        and host in PROXY_HOSTS
        and port == PROXY_PORT
    )


STATUSLINE_SOURCE = "statusline"


_CURRENT = object()


def core_on_api_key() -> bool:
    """Whether the core's config dir runs on an API key: no 5-hour or 7-day window speaks for it."""
    try:
        from claude_account import core_uses_api_key
        return core_uses_api_key()
    except Exception:  # noqa: BLE001 -- unreadable settings: the sign-in decides, as before
        return False


def core_current_account(workspace: Any = None) -> Optional[str]:
    """The digest of the account the core runs on (core_limit_hold.account_in_use, from `workspace`),
    else the one its config dir is signed in to now; None on an API key. Digests only."""
    if core_on_api_key():
        return None
    if workspace is not None:
        try:
            from core_limit_hold import account_in_use
            launched = account_in_use(Path(workspace))
        except Exception:  # noqa: BLE001 -- unread is unknown, and then the folder decides
            launched = None
        if launched:  # its launch account, until it restarts or moves in place
            return launched
    from claude_account import core_account
    return core_account()


def from_statusline(record: Any, account: Any = _CURRENT, workspace: Any = None) -> bool:
    """Whether the record was written by Claude Code's own status line (src/quota_record.py) for
    the account the core runs on (`account`; default: `core_current_account(workspace)`).
    Only then does it speak for the core whatever the seat's routing; otherwise it is advisory."""
    if not isinstance(record, dict) or record.get("source") != STATUSLINE_SOURCE:
        return False
    if account is _CURRENT:
        account = core_current_account(workspace)
    return isinstance(account, str) and bool(account) and record.get("account") == account


def trusted_record(record: Any, account: Any = _CURRENT, workspace: Any = None) -> Optional[dict]:
    """The record a decision may use: a proxy record as before; a status line record only
    when it is the core's current login's (`from_statusline`); else None. None for the core on an API key."""
    if not isinstance(record, dict) or (account is _CURRENT and core_on_api_key()):
        return None
    if record.get("source") == STATUSLINE_SOURCE and not from_statusline(record, account, workspace):
        return None
    return record


def window_lags(record: Any) -> dict:
    """{"7d": seconds} for each window read earlier than the record's `last_checked`, from `checked_at`.
    A window it does not name, or names with no earlier readable time, was read at `last_checked`."""
    held = record.get("checked_at") if isinstance(record, dict) else None
    last = _parse_when(record.get("last_checked")) if isinstance(held, dict) else None
    read = {w: _parse_when(at) for w, at in held.items()} if last is not None else {}
    return {w: last - at for w, at in read.items() if at is not None and at < last}


def lag_s(record: Any) -> float:
    """How much older than `last_checked` the record's oldest window is: a decision needs every window."""
    return max(window_lags(record).values(), default=0.0)


def observed_at(record: dict) -> Optional[float]:
    """When every window of the record had been read (epoch), None without a readable `last_checked`."""
    checked = _parse_when(record.get("last_checked"))
    return None if checked is None else checked - lag_s(record)


def reading_age_s(record: Any, file_age_s: float, now: float) -> float:
    """The record's age for a staleness limit: that of its oldest reading or of its file, whichever is
    more. A write moves only the file's time, so a file just written says nothing of the reading in it."""
    seen = observed_at(record) if isinstance(record, dict) else None
    return file_age_s if seen is None else max(now - seen, file_age_s)


def _rejected_since_observed(record: dict) -> bool:
    """A 429 at or after the record's own observation: only a later observation clears it."""
    checked = observed_at(record)
    ledger = record.get("recent_rejections")
    for rej in ledger if isinstance(ledger, list) else []:
        if isinstance(rej, dict) and rej.get("status") == 429:
            at = _parse_when(rej.get("ts"))
            if checked is None or at is None or at >= checked:
                return True
    return False


def quota_windows(headers: dict) -> dict:
    """Every window the proxy reported, keyed by window, as (utilization or None,
    that window's own status or None). A window is named by its `-utilization`
    header OR its `-status` header: a rejected status can arrive with no
    utilization, and a scan keyed on utilization alone would never see it.
    The headline `-status` is not a window."""
    out = {}
    prefix = "anthropic-ratelimit-unified-"
    names = []
    for k in headers:
        if not k.startswith(prefix):
            continue
        rest = k[len(prefix):]
        for suffix in ("-utilization", "-status"):
            if rest.endswith(suffix):
                w = rest[:-len(suffix)]
                if w and w not in names:
                    names.append(w)
    for w in names:
        v = headers.get(f"{prefix}{w}-utilization")
        try:
            u = float(v)
        except (TypeError, ValueError):
            u = None
        st = headers.get(f"{prefix}{w}-status")
        out[w] = (u, str(st) if st is not None else None)
    return out


def limit_windows(headers: dict) -> dict:
    """`quota_windows` minus `overage`: overage is purchase eligibility, not a
    limit. The live record carries it rejected while the account is fully allowed."""
    return {w: v for w, v in quota_windows(headers).items() if w != "overage"}


OVERAGE_STATUS = "anthropic-ratelimit-unified-overage-status"
OVERAGE_OK = ("allowed", "allowed_warning")


def account_label(digest: Any) -> Optional[str]:
    """The `acct_` label of an account digest, as the proxy stamps a reading's account; else None."""
    from claude_signin_rules import account_label as label
    return label(digest)


_LABEL = re.compile(r"^acct_[0-9a-f]{6}$")
UNNAMED = "unnamed"


def account_tag(record: Any, key: Any = None) -> Optional[str]:
    """The opaque `acct_` label of a record's account (`key` is its `accounts` key), else None."""
    own = record.get("account") if isinstance(record, dict) else None
    return next((t for t in (account_label(key), own if isinstance(own, str) and _LABEL.fullmatch(own) else None,
                             account_label(own)) if t), None)


def account_display(record: Any, key: Any = None) -> str:
    """How a record's account reads to a person: its stored identity label beside the `acct_`
    label. `unnamed` for a record with no identity; `key` is its `accounts` key when it has one."""
    from claude_account import stored_identity
    named = stored_identity(record)
    tag = account_tag(record, key)
    name = named["label"] if named else UNNAMED
    return f"{name} ({tag})" if tag else name


def account_rows(payload: Any, current: Any = None) -> list:
    """Every account the record holds, the top-level one first, as (display, entry, is current).
    Current is the row of the `current` login's digest only; a former login's row is never it."""
    if not isinstance(payload, dict):
        return []
    top = payload.get("account")
    held = payload.get("accounts") if isinstance(payload.get("accounts"), dict) else {}
    mine = (current, account_label(current)) if isinstance(current, str) and current else ()
    rows = [(account_display(payload, top if top in held else None), payload, top in mine)] if top or not held else []
    rows += [(account_display(entry, key), entry, key in mine)
             for key, entry in sorted(held.items()) if key != top and isinstance(entry, dict)]
    return rows


def record_for_account(payload: Any, digest: Any, workspace: Any = None) -> Optional[dict]:
    """The proxy record when it may drive a decision for the core signed in as `digest`: labeled
    with that account. With the account unknown, only an unlabeled record, as before labels existed.
    None while the core runs on an API key."""
    if not isinstance(payload, dict) or core_on_api_key():
        return None
    if payload.get("source") == STATUSLINE_SOURCE:  # bound to the core's login by its own rule
        return trusted_record(payload, workspace=workspace)
    label = account_label(digest)
    return payload if payload.get("account") == label or (label is None and not payload.get("account")) else None


def record_rejections(payload: Any) -> list:
    """The ledger rejections sent with the record's own account; unlabeled matches only unlabeled.
    The proxy's `boundRejections` implements the same rule."""
    def acct(x: Any) -> Optional[str]:
        value = x.get("account")
        return value if isinstance(value, str) and value else None
    payload = payload if isinstance(payload, dict) else {}
    ledger = payload.get("recent_rejections")
    if payload.get("source") == STATUSLINE_SOURCE:  # a status line entry holds one account's ledger
        return [r for r in ledger if isinstance(r, dict)] if isinstance(ledger, list) else []
    own = acct(payload)
    return [r for r in ledger if isinstance(r, dict) and acct(r) == own] if isinstance(ledger, list) else []


def classify_limit_state(record: Any) -> str:
    """`allowed`, `overage` or `rejected` for a quota-state record. `overage`: a
    limit is rejected but extra usage is allowed and no 429 has landed since the
    headers were written. The proxy's `limitState` implements the same rule;
    tests/fixtures/quota-limit-state.parity.json pins both."""
    payload = record if isinstance(record, dict) else {}
    headers = payload.get("headers")
    headers = headers if isinstance(headers, dict) else {}
    limited = headers.get("anthropic-ratelimit-unified-status") == "rejected" or any(
        st == "rejected" for _u, st in limit_windows(headers).values())
    if not limited:
        return "allowed"
    if headers.get(OVERAGE_STATUS) not in OVERAGE_OK:
        return "rejected"
    checked = _parse_when(payload.get("last_checked"))
    for rej in record_rejections(payload):
        if rej.get("status") != 429:
            continue
        at = _parse_when(rej.get("ts"))
        # An unordered 429 (either stamp unreadable) is not known to be older.
        if checked is None or at is None or at >= checked:
            return "rejected"
    return "overage"


def resolve_available(status: str, proxy_available: Any, headers: Optional[dict] = None,
                      limit_state: Optional[str] = None) -> bool:
    """Resolve the proxy's persisted availability signal without coercion.

    `headers`, when given, gates on EVERY reported window, not just the
    headline: the proxy's `available` flag only reflects the overall/5h
    windows, so a per-model or weekly window (e.g. `7d_oi`) can be rejected
    while the headline and `available` both still read allowed.
    `limit_state` "overage" (from `classify_limit_state`) is available: the
    provider is serving on extra usage.
    """
    if limit_state == "overage":
        return True
    if status == "rejected":
        return False
    if headers and any(st == "rejected" for _u, st in limit_windows(headers).values()):
        return False
    if isinstance(proxy_available, bool):
        return proxy_available
    return status == "allowed"


def availability_decision(
    quota: Any,
    *,
    base_url: "str | None",
    stale: bool,
    account: Any = _CURRENT,
) -> dict[str, Any]:
    """Return the one authoritative routed/fresh/accepted quota decision. `account` is the core's
    account a status line record must be (default: its config dir's)."""
    payload = quota if isinstance(quota, dict) else {}
    statusline = payload.get("source") == STATUSLINE_SOURCE
    verified = statusline and from_statusline(payload, account)
    headers = payload.get("headers")
    headers = headers if isinstance(headers, dict) else {}
    status = headers.get("anthropic-ratelimit-unified-status", "unknown")
    # A status line record speaks for its own login only, whatever the proxy URL says.
    routed = verified if statusline else points_at_credential_proxy(base_url)
    limit_state = classify_limit_state(payload)
    accepted = resolve_available(str(status), payload.get("available"), headers, limit_state)
    if verified and _rejected_since_observed(payload):
        accepted = False
    available = accepted and routed and not stale
    return {
        "available": available,
        "routed": routed,
        "status": status,
        "limit_state": limit_state,
        "unavailable_reason": (
            None if available
            else "not-routed" if not routed
            else "stale" if stale
            else "rejected"
        ),
    }


def gate_windows_allowed(quota: Any) -> bool:
    """The DELIVERY GATE's stricter reading, on top of `availability_decision`:
    the headline and every window `quota_windows` reports must be exactly
    `allowed`. `resolve_available` already refuses a rejected window; this also
    refuses `allowed_warning`, and a record with no headline at all is silence,
    and silence holds."""
    payload = quota if isinstance(quota, dict) else {}
    headers = payload.get("headers")
    headers = headers if isinstance(headers, dict) else {}
    headline = headers.get("anthropic-ratelimit-unified-status")
    if headline != "allowed":
        return False
    return all(st in (None, "allowed") for _u, st in limit_windows(headers).values())


# ---- the record on disk ---------------------------------------------------

#: A limit can begin at any moment, so only a RECENT observation vouches for now.
#: Health-check's six-hour horizon asks "is the proxy wired"; this asks "is it lifted".
FRESH_SEC = 10 * 60


@dataclass(frozen=True)
class QuotaRecord:
    payload: dict
    age_s: Optional[float]    # of its oldest window; None: no usable timestamp on the record
    lag_s: float = 0.0        # how much of `age_s` is that window being older than the record

    def fresh(self, fresh_sec: float = FRESH_SEC) -> bool:
        return self.age_s is not None and 0 <= self.age_s <= fresh_sec


def parse_when(value) -> Optional[float]:
    """An ISO-8601 timestamp (the proxy writes `...Z`) as epoch seconds, else None."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                dt = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


_parse_when = parse_when  # the name the authority's own callers used


def read_quota_record(workspace, now: Optional[float] = None) -> Optional[QuotaRecord]:
    """The record at `<workspace>/state/quota-state.json`, or None when absent or
    unreadable. Never raises: every caller is on a path that must fail closed."""
    path = status_read_path("quota-state.json", Path(workspace))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    when = _parse_when(data.get("last_checked"))
    if when is None:
        try:
            when = path.stat().st_mtime
        except OSError:
            when = None
    at = time.time() if now is None else now
    lag = lag_s(data)
    return QuotaRecord(data, None if when is None else at - when + lag, lag)


# ---- the running seat's routing -------------------------------------------

@dataclass(frozen=True)
class SeatEnv:
    """What the running seat carries. `observed` False means its environment could
    not be read: unknown, never a bypass. `base_url` and `config_dir` are the
    process's ANTHROPIC_BASE_URL and CLAUDE_CONFIG_DIR; `model` is its `--model`,
    else its ANTHROPIC_MODEL, the CLI's own order (None when absent)."""
    observed: bool
    base_url: Optional[str]
    config_dir: Optional[str] = None
    model: Optional[str] = None


def _run_tmux(socket_path: str, *args: str, tmux_bin: str = "tmux"):
    try:
        return subprocess.run([tmux_bin, "-S", socket_path, *args],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None


def _run_ps(pid: str):
    return subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True, timeout=15)


_ENV_PAIR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _env_pairs(argv: str) -> dict:
    """The environment `ps eww` appends to the argv, space-separated and unquoted.
    A token that is not `KEY=` continues the previous value: the desktop default
    config dir is `.../Library/Application Support/...`, cut at the space otherwise."""
    env: dict = {}
    key = None
    for tok in argv.split(" "):
        if _ENV_PAIR.match(tok):
            key, _, val = tok.partition("=")
            env[key] = val
        elif key is not None and tok:
            env[key] += " " + tok
    return env


def _argv_model(proc: str) -> Optional[str]:
    """The `--model` in a `ps eww` line's argv: it ends at `--` or at the first env pair."""
    toks = proc.split()
    for i, tok in enumerate(toks):
        if tok == "--" or _ENV_PAIR.match(tok):
            return None
        if tok == "--model":
            return toks[i + 1] if i + 1 < len(toks) else None
        if tok.startswith("--model="):
            return tok.split("=", 1)[1]
    return None


def seat_env_base_url(socket_path: Optional[str], session: str,
                      tmux_runner: Optional[Callable] = None,
                      ps_runner: Optional[Callable] = None) -> SeatEnv:
    """ANTHROPIC_BASE_URL as the RUNNING seat carries it, read from its process.

    The pid comes from tmux, never `pgrep -f` (which matches any argv holding the
    string, this probe's own shell included). EVERY pane of the session is
    enumerated, because the runtime keeps sibling windows in one session and
    `list-panes -t` resolves to the current window; the seat is the one process
    whose argv carries `--name <session>`, which is how the launcher starts it.
    Zero or several matches, no readable environment, no such session: unobserved.
    """
    tmux_runner = tmux_runner or _run_tmux
    ps_runner = ps_runner or _run_ps
    if not socket_path:
        return SeatEnv(False, None)
    panes = tmux_runner(socket_path, "list-panes", "-s", "-t", f"={session}", "-F", "#{pane_pid}")
    if panes is None or getattr(panes, "returncode", 1) != 0:
        return SeatEnv(False, None)
    pids = [ln.strip() for ln in (panes.stdout or "").splitlines() if ln.strip().isdigit()]
    if not pids:
        return SeatEnv(False, None)

    def _names_this_session(argv: str) -> bool:
        toks = argv.split()
        for i, t in enumerate(toks):
            if t == "--name" and i + 1 < len(toks) and toks[i + 1] == session:
                return True
            if t == f"--name={session}":
                return True
        return False

    matches = []
    for pid in pids:
        try:
            proc = ps_runner(pid)
        except Exception:  # noqa: BLE001 -- a probe failure is unknown
            return SeatEnv(False, None)
        if proc is None or getattr(proc, "returncode", 1) != 0:
            continue
        out = proc.stdout or ""
        if _names_this_session(out):
            matches.append(out)
    if len(matches) != 1:
        return SeatEnv(False, None)
    env = _env_pairs(matches[0])
    if not env:
        return SeatEnv(False, None)
    base_url, config_dir = env.get("ANTHROPIC_BASE_URL"), env.get("CLAUDE_CONFIG_DIR")
    # A value this parse cannot have read whole is unknown, never a guess: a URL
    # holds no space, and a config dir the seat runs under exists on this host.
    if base_url is not None and base_url.split() != [base_url]:
        return SeatEnv(False, None)
    if config_dir is not None and not Path(config_dir).is_dir():
        return SeatEnv(False, None)
    return SeatEnv(True, base_url, config_dir,
                   _norm_model(_argv_model(matches[0]) or env.get("ANTHROPIC_MODEL")))


# ---- whose model the record speaks for ------------------------------------

_MODEL_TAG = re.compile(r"\[[^\]]*\]$")   # `claude-x[1m]` names the same model as `claude-x`


def _norm_model(value) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    return _MODEL_TAG.sub("", value.strip())


def seat_model(env: SeatEnv, workspace) -> Optional[str]:
    """The model the seat is running: its own --model or ANTHROPIC_MODEL, else its config
    dir's `settings.json` (what a bare `claude` in that seat resolves), else
    `state/model-switch.json`. None when none says."""
    if env.model:
        return env.model
    candidates = []
    if env.config_dir:
        candidates.append(Path(env.config_dir) / "settings.json")
    candidates.append(Path(workspace) / "state" / "model-switch.json")
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        model = _norm_model(data.get("model")) if isinstance(data, dict) else None
        if model:
            return model
    return None


def record_model(quota: Any) -> Optional[str]:
    """The model of the request that last refreshed the record, if it says."""
    payload = quota if isinstance(quota, dict) else {}
    last = payload.get("last_request")
    return _norm_model(last.get("model")) if isinstance(last, dict) else None


#: skills/model-switch's bare aliases, mapped to the proxy's full-id prefix.
#: `default` names no family on purpose (fail-closed: unknown, not a guess).
_FAMILY_PREFIX = {"opus": "claude-opus-", "sonnet": "claude-sonnet-",
                   "haiku": "claude-haiku-", "fable": "claude-fable-"}


def _model_family(value: Optional[str]) -> Optional[str]:
    """The model family `value` belongs to (a menu alias or a full proxy id),
    or None when it names no known family (e.g. `default`, or anything else)."""
    if not value:
        return None
    if value in _FAMILY_PREFIX:
        return value
    for family, prefix in _FAMILY_PREFIX.items():
        if value.startswith(prefix):
            return family
    return None


def record_speaks_for_seat(quota: Any, env: SeatEnv, workspace) -> bool:
    """True only when the seat's model and the record's are both known and name
    the same model (see `models_match`). A record refreshed on another model
    may say allowed while THIS seat's model is limited, and the proxy's headers
    carry no per-model window to catch that (measured: status, 5h, 7d,
    overage -- nothing per model), so unknown holds."""
    return models_match(seat_model(env, workspace), record_model(quota))


def models_match(mine: Optional[str], theirs: Optional[str]) -> bool:
    """True when the seat's model `mine` and a proxy-reported model `theirs`
    are both known and name the same model, EXACTLY (after dropping a context
    tag like `[1m]`), or by family when `mine` is a bare alias.

    A menu alias (`opus`, `sonnet[1m]`, ...) and the full id the proxy reports
    (`claude-opus-5-5`, `claude-sonnet-5`, ...) name the same model but are
    never string-equal, so the family match covers that pairing; `default`
    carries no family and so can only match a record from a literal `default`.

    The family match applies only when the SEAT is a bare alias, never between
    two full ids: a seat pinned to `claude-opus-4-1` and a record refreshed on
    `claude-opus-5-5` stays unknown, same as before this match existed, because
    per-model windows may differ within one family and an alias is the only
    name that cannot already identify its own exact pinned version."""
    mine, theirs = _norm_model(mine), _norm_model(theirs)
    if mine is None or theirs is None:
        return False
    if mine == theirs:
        return True
    return mine in _FAMILY_PREFIX and mine == _model_family(theirs)


# ---- refreshing a stale record on purpose ---------------------------------

PROBE_TIMEOUT_S = 60
#: Under state/: the last probe attempt, so every notifier on one host sends one probe per window.
PROBE_MARK = "quota-probe.last"
#: Under logs/: one line per probe decision and one per re-read, the only record that a request was spent.
PROBE_LOG = "quota-probe.log"
#: Under the system temp dir, OUTSIDE any repo: a cwd under a checkout loads that
#: project's CLAUDE.md and hooks (the default workspace is in-repo), measured at 60 s vs 7 s.
PROBE_CWD = "sutando-quota-probe"
#: Hooks off in every settings layer, no tools, no transcript: one request whose only output is the record.
PROBE_FLAGS = ("--settings", '{"disableAllHooks": true}', "--tools", "", "--no-session-persistence")

# The detached child is this watchdog, not the request: it waits at most `timeout`
# seconds, kills what is left, and reaps it, so an unbounded probe cannot linger.
_WATCHDOG = """\
import subprocess, sys
p = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
try:
    p.wait(float(sys.argv[1]))
except subprocess.TimeoutExpired:
    p.kill()
    p.wait()
"""


def _launch_detached(argv, env, timeout, cwd=None):
    """The default probe runner: start the request under a watchdog and return at
    once. The gate holds on this poll; the next poll reads the refreshed record."""
    return subprocess.Popen([sys.executable, "-c", _WATCHDOG, str(timeout), *argv], env=env, cwd=cwd,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def _log_probe(workspace, at: float, once: Optional[str] = None, **fields) -> None:
    """Append one `k=v` line to `<workspace>/logs/quota-probe.log`. With `once`, a
    line already carrying that token for the same seat (in the last 200 lines) is
    not repeated: a held banner is polled every few seconds for as long as it
    lasts. Never raises: the gate is on a fail-closed path and a log that cannot
    be written changes nothing."""
    stamp = datetime.fromtimestamp(at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = stamp + "".join(f" {k}={v}" for k, v in fields.items() if v is not None) + "\n"
    try:
        log = Path(workspace) / "logs" / PROBE_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        if once is not None and log.exists():
            seat_tok = f" seat={fields.get('seat')} "
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            if any(seat_tok in ln + " " and f" {once} " in ln + " " for ln in tail):
                return
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _claim_probe_marker(mark: Path, at: float, fresh_sec: float) -> Optional[float]:
    """Take the marker under the shared file lock: two notifiers that both find it
    stale serialize here, and only the first one out of the lock sends a probe.
    The lock is a sibling file, because locking creates its file and the marker's
    own mtime is the record being judged. None when claimed; on refusal, the
    holder's time, which names the window."""
    from file_lock import locked_file
    with locked_file(mark.with_name(mark.name + ".lock")):
        try:
            held = mark.stat().st_mtime
            if at - held < fresh_sec:
                return held
        except OSError:
            pass
        mark.write_text(str(at), encoding="utf-8")
        os.utime(mark, (at, at))
        return None


def probe_refreshes_record(workspace, base_url: Optional[str], model: Optional[str],
                           now: Optional[float] = None, fresh_sec: float = FRESH_SEC,
                           runner: Optional[Callable] = None, timeout: float = PROBE_TIMEOUT_S,
                           config_dir: Optional[str] = None, seat: Optional[str] = None,
                           why: Optional[str] = None) -> bool:
    """Send one minimal request THROUGH the proxy on the seat's `model` so it
    rewrites the record, and say whether a probe was sent. The verdict is then
    read from the record, never from the probe's outcome: a request the limit
    refuses still refreshes the headers, and that refusal is the answer. The
    request runs with the seat's config dir (its login), from a scratch dir
    outside any repo, with hooks and tools off and no transcript, under a
    watchdog: one request, no side effects in the seat's project. Only toward a proxy address, only for a
    known model (the record could never vouch for an unknown one), at most once
    per `fresh_sec` host-wide, the marker claimed under a lock before the request
    goes out. Every decision past the routing check is logged (`seat`, `why`):
    the request spends quota, so its absence is as reportable as its sending."""
    if not points_at_credential_proxy(base_url):
        return False
    at = time.time() if now is None else now
    if not model:
        _log_probe(workspace, at, seat=seat, sent=0, why="no-seat-model", reason=why)
        return False
    mark = Path(workspace) / "state" / PROBE_MARK
    try:
        held = _claim_probe_marker(mark, at, fresh_sec)
        if held is not None:
            # Once per window: the holder's time is the dedup token.
            _log_probe(workspace, at, once=f"mark={int(held)}", seat=seat, model=model, sent=0,
                       why="marker-fresh", mark=int(held), reason=why)
            return False
    except OSError:
        _log_probe(workspace, at, seat=seat, model=model, sent=0, why="marker-unwritable", reason=why)
        return False
    _log_probe(workspace, at, seat=seat, model=model, sent=1, reason=why)
    run = runner or _launch_detached
    env = dict(os.environ, ANTHROPIC_BASE_URL=str(base_url))
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    cwd = Path(tempfile.gettempdir()) / PROBE_CWD
    try:
        cwd.mkdir(parents=True, exist_ok=True)
        run(["claude", "-p", "ok", "--model", model, *PROBE_FLAGS], env=env, timeout=timeout, cwd=str(cwd))
    except (OSError, subprocess.SubprocessError):
        pass
    return True

def _log_reread(workspace, seat: str, rec: QuotaRecord, env: SeatEnv, fresh_sec: float, at: float) -> None:
    """The record as read AFTER a probe landed: written by whichever poll first
    sees a record newer than the marker (the probe is detached, so the poll that
    sent it reads the old record), once per record stamp."""
    if rec.age_s is None:
        return
    try:
        marked = (Path(workspace) / "state" / PROBE_MARK).stat().st_mtime
    except OSError:
        return
    stamp = int(at - rec.age_s)
    if stamp <= int(marked):
        return
    _log_probe(workspace, at, once=f"stamp={stamp}", seat=seat, reread=_vouch_reason(rec, env, workspace, fresh_sec) or "vouches",
               record=record_model(rec.payload), stamp=stamp,
               windows="allowed" if gate_windows_allowed(rec.payload) else "rejected")


def _vouch_reason(rec: Optional[QuotaRecord], env: SeatEnv, workspace, fresh_sec: float) -> Optional[str]:
    """Why the record cannot vouch for this seat, for the probe log; None when it can."""
    if rec is None:
        return "absent"
    if not rec.fresh(fresh_sec):
        return "stale" if rec.age_s is None else f"stale:{int(rec.age_s)}s"
    if not record_speaks_for_seat(rec.payload, env, workspace):
        return f"other-model:{record_model(rec.payload) or 'unknown'}"
    return None


def provider_allows_now(workspace, socket_path: Optional[str], session: Optional[str],
                        now: Optional[float] = None, fresh_sec: float = FRESH_SEC,
                        tmux_runner: Optional[Callable] = None,
                        ps_runner: Optional[Callable] = None,
                        probe: bool = False, probe_runner: Optional[Callable] = None) -> bool:
    """True only when a FRESH record says accepted on EVERY window AND the named
    seat is routed through the proxy. Absent, stale, rejected anywhere, an
    unreadable record, an unobserved or unrouted seat all answer False: silence
    never overrides a limit banner.

    With `probe`, a record that cannot vouch for a ROUTED seat -- absent, stale, or
    last refreshed on another model -- is refreshed first by one request through the
    proxy on the seat's own model, then read again; the probe's outcome is never the
    verdict."""
    if not session:
        return False
    rec = read_quota_record(workspace, now)
    if rec is None and not probe:
        return False
    # An unobserved seat carries no base URL, so the decision reads it as unrouted.
    env = seat_env_base_url(socket_path, session, tmux_runner, ps_runner)
    # Absent, stale, or refreshed on another model: a record kept fresh by
    # another seat's traffic would otherwise hold this seat forever.
    why = _vouch_reason(rec, env, workspace, fresh_sec)
    if probe and why is not None and points_at_credential_proxy(env.base_url):
        if probe_refreshes_record(workspace, env.base_url, seat_model(env, workspace), now, fresh_sec,
                                  runner=probe_runner, config_dir=env.config_dir, seat=session, why=why):
            rec = read_quota_record(workspace, now)
    if probe and rec is not None and points_at_credential_proxy(env.base_url):
        _log_reread(workspace, session, rec, env, fresh_sec, time.time() if now is None else now)
    if rec is None:
        return False
    decision = availability_decision(rec.payload, base_url=env.base_url,
                                     stale=not rec.fresh(fresh_sec))
    return (bool(decision["available"]) and gate_windows_allowed(rec.payload)
            and record_speaks_for_seat(rec.payload, env, workspace))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="quota_availability")
    ap.add_argument("--workspace", default=None)
    ap.add_argument("--socket", default=None)
    ap.add_argument("--session", default="sutando-core")
    ap.add_argument("--probe", action="store_true", help="refresh a stale record through the proxy first")
    a = ap.parse_args()
    ws = a.workspace
    if ws is None:
        from workspace_default import resolve_workspace
        ws = resolve_workspace()
    rec = read_quota_record(ws)
    env = seat_env_base_url(a.socket, a.session)
    if rec is None:
        print("quota-availability: record absent or unreadable")
        raise SystemExit(2)
    d = availability_decision(rec.payload, base_url=env.base_url, stale=not rec.fresh())
    age = "unknown age" if rec.age_s is None else f"{int(rec.age_s)}s old"
    print(f"quota-availability: status={d['status']} {age} fresh={rec.fresh()} "
          f"seat={'unobserved' if not env.observed else (env.base_url or '<no base url>')} "
          f"routed={d['routed']} -> {'available' if d['available'] else d['unavailable_reason']}")
    raise SystemExit(0 if provider_allows_now(ws, a.socket, a.session, probe=a.probe) else 1)
