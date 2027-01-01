"""A claude-local agent's own runtime profile (`runtime_profile.v1`): its model, plan and signed-in account,
for the heartbeat of the gateway bridge that serves it.

The Sutando core's start script injects its own reader (src/runtime_profile.py); a plain `ag2-sparrow`
bridge has none, so a claude-local agent's profile card read "Not reported" for all of it. The bridge owns
this reader, as it owns the claude-local card store, so it lives beside the bridge and names no adapter
module. `Reader` finds the claude-local job whose ROOT is the one this bridge serves (its task dir is
`<ROOT>/tasks`) and builds the block from what that job's session runs with:

    input                                          what it gives
    <job config dir>/claude-local.conf             ROOT, SESSION_ID, CLAUDE_CONFIG_DIR (none: the CLI's default)
    <claude home>/projects/*/<SESSION_ID>.jsonl    the model of the session's last reply (a full id)
    <ROOT>/state/model-switch.json                 the owner's last pick (the session's --model)
    <claude home>/settings.json                    the model a session in that dir starts on
    <CLAUDE_CONFIG_DIR or ~>/.claude.json          `oauthAccount`: plan name, account label, email, org

`.claude.json` and `settings.json` are each parsed whole as JSON, and `.claude.json` may hold an API key
beside the account. Only these fields are kept: `oauthAccount`'s accountUuid, organizationUuid and
emailAddress (for the digest), planDisplayName, organizationType and organizationName, and settings'
`model`. Which of them a profile may show is decided by claude_signin_rules (synced verbatim from
src/claude_signin_rules.py, the core's own). No credentials file or Keychain item is opened. The
transcript is read only for the `model` and `timestamp` of its assistant entries. Unknown is null, never guessed: a model nothing names sends no block
at all (the schema requires one), a plan with no name is null, and `identity` is left out when neither
email nor organisation is known. `switch_options` and `workers` are [] (the model card is the agent's
switch). Usage (`quota_status.v1`) is not here: its sources (the credential proxy's response headers, or
a status line hook writing a quota record) do not run for a claude-local session.

A session whose requests go through the credential proxy (ANTHROPIC_BASE_URL set for it) runs on the account the
proxy is signed in to, not the one in its own `.claude.json`: its block carries the model alone (`plan` null, no
`identity`), and `.claude.json` is not read, since a plan or email shown there could name an account the session
does not use. Whether it does is read only from where the variable is set, never its value: the bridge's own
environment, the job's unit (its `env_keep` carries the variable into the session), and `env` in the session's
settings.json. A unit that is there but cannot be read (broken, empty, over UNIT_MAX, a binary plist) may be setting
it, so it counts as the proxy; only a unit that does not exist counts as no proxy. A launchd unit is read as a plist
whatever its first line, a systemd unit as a unit file.

A session on an API key is the same: ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN set in those places, or an
`apiKeyHelper` in its settings.json, means the key's account, not the subscription in `.claude.json`, pays for it,
so the block carries the model alone. Only whether each is set is looked at, never a key.
"""
from __future__ import annotations

import json
import plistlib
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from . import claude_signin_rules as rules
from . import connect_common as cm
from .claude_model_switch import MODEL_RE

VERSION = 1
CAPABILITY = "runtime_profile.v1"
MAX_BYTES = 8192
CONF = "claude-local.conf"                 # the job config's name (the claude-local Shape's)
MODEL_RECORD = ("state", "model-switch.json")
PROXY_VAR = "ANTHROPIC_BASE_URL"            # set: the credential proxy, not the session's own login, picks the account
# Any of these set means the session's own login in `.claude.json` is not the account it runs on.
ACCOUNT_VARS = (PROXY_VAR, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
KEY_HELPER = "apiKeyHelper"                 # in settings.json: a command that hands Claude Code an API key
UNIT_MAX = 64 * 1024
TRANSCRIPT_TAIL = 512 * 1024               # the bytes of the transcript's end read for its last reply
CONFIGS_MAX = 256
RESCAN_S = 60.0                            # no job found: looked for again no sooner than this

_FAMILIES = ("opus", "sonnet", "haiku", "fable")
_CLAUDE_ID = re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+(?:-\d+)*)$")
_SEEN_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$")
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*(\[[A-Za-z0-9._-]+\])?$")
_TAG = re.compile(r"\[[^\]]*\]$")
_ACCOUNT = re.compile(r"^acct_[A-Za-z0-9_-]{1,48}$")


# ---- where the job's session keeps things ---------------------------------------------------

def claude_home(cfg: dict) -> Path:
    """CLAUDE_CONFIG_DIR as the session runs it: the recorded one, else the CLI's default (~/.claude)."""
    return Path(cfg.get("CLAUDE_CONFIG_DIR") or Path(os.path.expanduser("~")) / ".claude")


def claude_json(cfg: dict) -> Path:
    """The CLI's global config: `.claude.json` in CLAUDE_CONFIG_DIR, or in HOME when that is unset."""
    return Path(cfg.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~")) / ".claude.json"


def _serves(cfg: dict, tasks: str) -> bool:
    root = cfg.get("ROOT", "")
    return bool(root) and os.path.isabs(root) and os.path.realpath(os.path.join(root, "tasks")) == tasks


def find_config(task_dir) -> "tuple[Path | None, dict | None]":
    """(path, config) of the claude-local job whose ROOT's tasks/ is `task_dir`, else (None, None): the
    agent's own job (keyed by its root's name), then the single-agent job, then any agent's (a --work root)."""
    tasks = os.path.realpath(str(task_dir))
    base = cm.config_root()
    agents = base / cm.AGENTS_DIR
    paths = [agents / os.path.basename(os.path.dirname(tasks)) / CONF, base / CONF]
    try:
        paths += [agents / name / CONF for name in sorted(os.listdir(agents))[:CONFIGS_MAX]]
    except OSError:
        pass
    for path in dict.fromkeys(paths):
        cfg = cm.read_config_lenient(path)
        if _serves(cfg, tasks):
            return path, cfg
    return None, None


# ---- the model --------------------------------------------------------------------------------

def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mtime(path) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def transcript(cfg: dict) -> Optional[Path]:
    """The session's transcript under any project folder of its Claude home, else None."""
    sid = cfg.get("SESSION_ID", "")
    if not re.fullmatch(r"[0-9a-f-]{36}", sid):
        return None
    base = claude_home(cfg) / "projects"
    try:
        folders = sorted(os.listdir(base))
    except OSError:
        return None
    return next((p for p in (base / d / f"{sid}.jsonl" for d in folders) if p.is_file()), None)


def _stamp(value: Any) -> Optional[float]:
    """An entry's ISO `timestamp` ("2026-12-21T15:41:54.123Z") as epoch seconds, else None."""
    try:
        return datetime.fromisoformat(re.sub(r"Z$", "+00:00", value)).timestamp() if isinstance(value, str) else None
    except ValueError:
        return None


def last_reply(path: Optional[Path]) -> "tuple[Optional[str], Optional[float]]":
    """(the model of the last assistant entry in the transcript's tail, that entry's own time), else (None, None).
    The time is None when the entry carries no readable `timestamp`."""
    if path is None:
        return None, None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - TRANSCRIPT_TAIL))
            lines = f.read().splitlines()
    except OSError:
        return None, None
    for line in reversed(lines):
        if b'"assistant"' not in line or b'"model"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) and entry.get("type") == "assistant" else None
        model = msg.get("model") if isinstance(msg, dict) else None
        if isinstance(model, str) and len(model) <= 64 and _SEEN_ID.fullmatch(model):
            return model, _stamp(entry.get("timestamp"))
    return None, None


def reply_model(path: Optional[Path]) -> Optional[str]:
    """The model of the last assistant entry in the transcript's tail, else None."""
    return last_reply(path)[0]


def picked_model(cfg: dict) -> "tuple[str, float, bool]":
    """(the model the session was last told to run, when that was written, whether it is the owner's switch):
    the pick in the root's switch record (its --model), else its Claude home's settings; ('', 0.0, False) when
    neither names one."""
    for path, switched in ((Path(cfg.get("ROOT") or ".").joinpath(*MODEL_RECORD), True),
                           (claude_home(cfg) / "settings.json", False)):
        data = _json(path)
        model = str(data.get("model") or "") if isinstance(data, dict) else ""
        if model and MODEL_RE.match(model):
            return model, _mtime(path), switched
    return "", 0.0, False


def family(model: Any) -> Optional[str]:
    text = _TAG.sub("", str(model or "")).lower()
    if text in _FAMILIES:
        return text
    hit = _CLAUDE_ID.fullmatch(text)
    return hit.group(1) if hit else None


def named(model: Optional[str]) -> Optional[dict]:
    """The model block for a full Claude id ("Claude Opus 5.5") or a bare family alias ("Claude Opus"); a
    context tag stays on the id. None for "default" or anything else."""
    raw = (model or "").strip()
    tag = _TAG.search(raw)
    bare = _TAG.sub("", raw)
    hit = _CLAUDE_ID.fullmatch(bare)
    if hit:
        version = [p for p in hit.group(2).split("-") if len(p) < 8]  # a dated snapshot's date is no version
        if not version:
            return None
        display = f"Claude {hit.group(1).capitalize()} {'.'.join(version)}"
    elif bare.lower() in _FAMILIES:
        display = f"Claude {bare.lower().capitalize()}"
    else:
        return None
    mid = bare + (tag.group(0) if tag else "")
    if len(mid) > 64 or not _MODEL_ID.fullmatch(mid):
        return None
    return {"id": mid, "display_name": display, "runtime": "claude"}


def session_model(cfg: dict) -> Optional[dict]:
    """The model the session runs: its last reply's, unless a nameable switch was written after that reply (the
    reply entry's own timestamp; the transcript's mtime only when the entry has none, since later user or tool
    entries move the mtime without a reply). settings.json only names the model a session starts on: it never
    outranks a reply, since an unrelated edit moves its mtime.
    A later full id wins outright; a later bare alias ("sonnet") wins only for another family, and one of
    the reply's family keeps the reply's version. A same-family pick lends its context tag. Else the pick."""
    path = transcript(cfg)
    seen, replied_at = last_reply(path)
    pick, picked_at, switched = picked_model(cfg)
    explicit = bool(_CLAUDE_ID.fullmatch(_TAG.sub("", pick)))
    newer = seen and switched and named(pick) and picked_at > (_mtime(path) if replied_at is None else replied_at)
    if newer and (explicit or family(pick) != family(seen)):
        return named(pick)
    if seen:
        tag = _TAG.search(pick) if pick and family(pick) == family(seen) else None
        return named(seen + tag.group(0)) if tag else named(seen)
    return named(pick)


# ---- the account ------------------------------------------------------------------------------

def oauth_account(cfg: dict) -> Optional[dict]:
    """The `oauthAccount` object of the CLI's `.claude.json` (no token is in it), else None."""
    data = _json(claude_json(cfg))
    acct = data.get("oauthAccount") if isinstance(data, dict) else None
    return acct if isinstance(acct, dict) else None


def account_label(acct: Optional[dict]) -> Optional[str]:
    """The opaque `acct_` label of a sign-in, else None."""
    return rules.account_label(rules.account_digest(acct))


def plan(acct: Optional[dict]) -> Optional[dict]:
    """{"account", "name"} of the sign-in's plan; a Team or Enterprise seat is named by its org type."""
    return rules.plan(rules.plan_name(acct), rules.account_digest(acct))


def identity(acct: Optional[dict]) -> Optional[dict]:
    """The sign-in's email and organisation, each dropped on its own when unusable; None when neither is left."""
    return rules.signed_in(acct)


# ---- the credential proxy ---------------------------------------------------------------------

def job_unit(config: Path) -> Path:
    """The launchd plist or systemd unit of the claude-local job whose config is `config` (an agent's own job
    under `agents/<key>/`, else the single-agent job)."""
    key = config.parent.name if config.parent.parent.name == cm.AGENTS_DIR else ""
    shape = cm.Shape(name=Path(CONF).stem, command="", description="", cli="", min_version=(), version_anchor="",
                     version_note="", required_keys=(), config_keys=(), env_keep=(), kept="", agent=key)
    return cm.supervisor_path(shape)


def unit_proxied(unit: Path) -> bool:
    """Whether `unit` may run its job with one of ACCOUNT_VARS set (not empty). False only when the unit does not
    exist or plainly sets none; a unit that is there but cannot be read (unreadable, broken, empty, longer than
    UNIT_MAX, a binary plist) answers True, since it may set one. A `.plist` is parsed as a plist whatever its first
    line, anything else as a systemd unit. Only that answer leaves here: the unit's other variables, and the values,
    are never returned."""
    try:
        with open(unit, "rb") as f:
            data = f.read(UNIT_MAX + 1)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if len(data) > UNIT_MAX or data.startswith(b"bplist"):
        return True
    try:
        text = data.decode("utf-8")
        if unit.suffix == ".plist":
            plist = plistlib.loads(data, fmt=plistlib.FMT_XML)
            env = plist.get("EnvironmentVariables", {}) if isinstance(plist, dict) else None
            if not isinstance(env, dict):
                return True
        else:
            env = cm.unit_environ(text)
    except Exception:  # noqa: BLE001 -- a unit that cannot be read may be setting it
        return True
    return any(env.get(name) for name in ACCOUNT_VARS)


def proxied(cfg: dict, in_unit: bool = False) -> bool:
    """Whether the session runs on an account other than its own login: through the credential proxy or on an API
    key. One of ACCOUNT_VARS set in this process, in the job's unit (`in_unit`, from unit_proxied) or in `env` of
    its Claude home's settings.json, or an `apiKeyHelper` there. Only whether each is set is looked at."""
    settings = _json(claude_home(cfg) / "settings.json")
    settings = settings if isinstance(settings, dict) else {}
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    return (in_unit or bool(settings.get(KEY_HELPER))
            or any(os.environ.get(name) or env.get(name) for name in ACCOUNT_VARS))


# ---- the block --------------------------------------------------------------------------------

def valid(block: Any) -> bool:
    """Whether `block` is exactly an agent's own runtime_profile.v1 block (contracts/runtime_profile.v1)."""
    if not isinstance(block, dict) or set(block) - {"identity"} != {"v", "reported_at", "model", "switch_options",
                                                                     "plan", "workers"}:
        return False
    model, p, who = block["model"], block["plan"], block.get("identity")
    model_ok = isinstance(model, dict) and set(model) == {"id", "display_name", "runtime"} \
        and named(model["id"]) == model
    plan_ok = p is None or (isinstance(p, dict) and isinstance(p.get("name"), str) and 1 <= len(p["name"]) <= 64
                            and set(p) <= {"name", "account"}
                            and ("account" not in p or bool(_ACCOUNT.fullmatch(str(p["account"])))))
    who_ok = "identity" not in block or (isinstance(who, dict) and bool(who) and set(who) <= {"email", "organization"}
                                         and all(isinstance(v, str) and v for v in who.values()))
    return (block["v"] == VERSION and type(block["reported_at"]) is int and block["reported_at"] >= 0
            and model_ok and plan_ok and who_ok and block["switch_options"] == [] and block["workers"] == [])


def build(cfg: dict, now: Optional[float] = None, in_unit: bool = False) -> Optional[dict]:
    """The block for the job `cfg`, or None when its model is unknown. Through the credential proxy, the model
    alone: the session's own login is not the account it runs on."""
    model = session_model(cfg)
    if model is None:
        return None
    acct = None if proxied(cfg, in_unit) else oauth_account(cfg)
    block = {"v": VERSION, "reported_at": int(time.time() if now is None else now), "model": model,
             "switch_options": [], "plan": plan(acct), "workers": []}
    who = identity(acct)
    if who:
        block["identity"] = who
    return block if valid(block) and len(json.dumps(block)) <= MAX_BYTES else None


def read(cfg: dict, now: Optional[float] = None, in_unit: bool = False) -> Optional[dict]:
    """`build` for a heartbeat: a valid block, else None. Never raises."""
    try:
        return build(cfg, now, in_unit)
    except Exception:  # noqa: BLE001 -- the profile is advisory; the beat goes out without it
        return None


class Reader:
    """The bridge's reader for the claude-local job serving `task_dir()`: None while no such job is
    installed (any other adapter's bridge), its agent's block otherwise. Never raises."""

    def __init__(self, task_dir: Callable[[], Any], clock: Callable[[], float] = time.time):
        self._task_dir, self._clock = task_dir, clock
        self._path: Optional[str] = None
        self._missed_at: Optional[float] = None

    def config(self) -> Optional[dict]:
        tasks = os.path.realpath(str(self._task_dir()))
        if self._path is not None:
            cfg = cm.read_config_lenient(Path(self._path))
            if _serves(cfg, tasks):
                return cfg
            self._path = None
        now = self._clock()
        if self._missed_at is not None and now - self._missed_at < RESCAN_S:
            return None
        path, cfg = find_config(tasks)
        if cfg is None:
            self._missed_at = now
            return None
        self._missed_at, self._path = None, str(path)
        return cfg

    def __call__(self) -> Optional[dict]:
        try:
            cfg = self.config()
            return read(cfg, in_unit=unit_proxied(job_unit(Path(self._path)))) if cfg and self._path else None
        except Exception:  # noqa: BLE001 -- the profile is advisory; the beat goes out without it
            return None

