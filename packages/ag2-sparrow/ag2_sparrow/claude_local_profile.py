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

Only the non-secret identity fields of `oauthAccount` are read (accountUuid, organizationUuid and
emailAddress for the digest, as src/claude_account.py does; planDisplayName, organizationType,
organizationName); no token, key or credential file is opened. The transcript is read only for the
`model` of its assistant entries. Unknown is null, never guessed: a model nothing names sends no block
at all (the schema requires one), a plan with no name is null, and `identity` is left out when neither
email nor organisation is known. `switch_options` and `workers` are [] (the model card is the agent's
switch). Usage (`quota_status.v1`) is not here: its sources (the credential proxy's response headers, or
a status line hook writing a quota record) do not run for a claude-local session.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from . import connect_common as cm
from .claude_model_switch import MODEL_RE

VERSION = 1
CAPABILITY = "runtime_profile.v1"
MAX_BYTES = 8192
CONF = "claude-local.conf"                 # the job config's name (the claude-local Shape's)
MODEL_RECORD = ("state", "model-switch.json")
TRANSCRIPT_TAIL = 512 * 1024               # the bytes of the transcript's end read for its last reply
CONFIGS_MAX = 256
RESCAN_S = 60.0                            # no job found: looked for again no sooner than this

_FAMILIES = ("opus", "sonnet", "haiku", "fable")
_CLAUDE_ID = re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+(?:-\d+)*)$")
_SEEN_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$")
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*(\[[A-Za-z0-9._-]+\])?$")
_TAG = re.compile(r"\[[^\]]*\]$")
_ACCOUNT = re.compile(r"^acct_[A-Za-z0-9_-]{1,48}$")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")
_PLAN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9+]*(?: [A-Za-z0-9+]+){0,3}$")
_ID_RUN = re.compile(r"[0-9A-Fa-f]{8,}|\d{5,}")
_UNPRINTABLE = re.compile(r"[\x00-\x20\x7f]+")
_ORG_PLANS = {"claude_team": "Team", "claude_enterprise": "Enterprise"}
IDENTITY_TEXT_MAX = 120                    # src/claude_account.IDENTITY_TEXT_MAX
EMAIL_MAX, ORGANIZATION_MAX = 254, 120     # src/runtime_profile's caps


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


def picked_model(cfg: dict) -> "tuple[str, float]":
    """(the model the session was last told to run, when that was written): the owner's pick in the root's
    switch record (its --model), else its Claude home's settings; ('', 0.0) when neither names one."""
    for path, key in ((Path(cfg.get("ROOT") or ".").joinpath(*MODEL_RECORD), "model"),
                      (claude_home(cfg) / "settings.json", "model")):
        data = _json(path)
        model = str(data.get(key) or "") if isinstance(data, dict) else ""
        if model and MODEL_RE.match(model):
            return model, _mtime(path)
    return "", 0.0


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
    """The model the session runs: its last reply's, unless a nameable pick was written after that reply (the
    reply entry's own timestamp; the transcript's mtime only when the entry has none, since later user or tool
    entries move the mtime without a reply).
    A later full id wins outright; a later bare alias ("sonnet") wins only for another family, and one of
    the reply's family keeps the reply's version. A same-family pick lends its context tag. Else the pick."""
    path = transcript(cfg)
    seen, replied_at = last_reply(path)
    pick, picked_at = picked_model(cfg)
    explicit = bool(_CLAUDE_ID.fullmatch(_TAG.sub("", pick)))
    newer = seen and pick and named(pick) and picked_at > (_mtime(path) if replied_at is None else replied_at)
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
    """The opaque `acct_` label of a sign-in (src/claude_account.account_digest's first 6 hex), else None."""
    if not isinstance(acct, dict):
        return None
    ident = [str(acct.get(k) or "") for k in ("accountUuid", "organizationUuid", "emailAddress")]
    if not any(ident):
        return None
    return "acct_" + hashlib.sha256("\0".join(ident).encode("utf-8")).hexdigest()[:6]


def plan(acct: Optional[dict]) -> Optional[dict]:
    """{"account", "name"} of the sign-in's plan; a Team or Enterprise seat is named by its org type. None
    when no plan name fits a few plain words (src/runtime_profile.derive's rule)."""
    if not isinstance(acct, dict):
        return None
    name = acct.get("planDisplayName") or _ORG_PLANS.get(acct.get("organizationType"))
    if not (isinstance(name, str) and len(name) <= 32 and _PLAN_NAME.fullmatch(name) and not _ID_RUN.search(name)):
        return None
    label = account_label(acct)
    return {"account": label, "name": name} if label else {"name": name}


def _text(value: Any) -> str:
    """src/claude_account._identity_text: one line, control characters and spaces collapsed, capped."""
    if not isinstance(value, str):
        return ""
    return _UNPRINTABLE.sub(" ", value).strip(" ")[:IDENTITY_TEXT_MAX].strip(" ")


def identity(acct: Optional[dict]) -> Optional[dict]:
    """The sign-in's email and organisation, each dropped on its own when unusable (any character that
    is not printable, as src/runtime_profile.identity checks); None when neither is left."""
    if account_label(acct) is None:
        return None
    email, org = _text(acct.get("emailAddress")), _text(acct.get("organizationName"))
    out = {}
    if len(email) <= EMAIL_MAX and email.isprintable() and _EMAIL.fullmatch(email):
        out["email"] = email
    if 1 <= len(org) <= ORGANIZATION_MAX and org == org.strip() and org.isprintable():
        out["organization"] = org
    return out or None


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


def build(cfg: dict, now: Optional[float] = None) -> Optional[dict]:
    """The block for the job `cfg`, or None when its model is unknown."""
    model = session_model(cfg)
    if model is None:
        return None
    acct = oauth_account(cfg)
    block = {"v": VERSION, "reported_at": int(time.time() if now is None else now), "model": model,
             "switch_options": [], "plan": plan(acct), "workers": []}
    who = identity(acct)
    if who:
        block["identity"] = who
    return block if valid(block) and len(json.dumps(block)) <= MAX_BYTES else None


def read(cfg: dict, now: Optional[float] = None) -> Optional[dict]:
    """`build` for a heartbeat: a valid block, else None. Never raises."""
    try:
        return build(cfg, now)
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
            return read(cfg) if cfg else None
        except Exception:  # noqa: BLE001 -- the profile is advisory; the beat goes out without it
            return None

