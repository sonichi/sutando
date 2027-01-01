#!/usr/bin/env python3
"""pr-watch: event-driven GitHub PR watching through `gh webhook forward`.

Subcommands:
  add --repo O/R [--author LOGIN ...] [--me LOGIN ...] [--reviewed]
                                                         watch a repo (merges into an existing entry)
  remove --repo O/R                                      stop watching a repo
  list                                                   print the watch config
  status                                                 runner, forwarders and recorded hook ids
  install-mod --mods-dir DIR                             write the Claude Code mod into DIR/pr-watch
  cleanup [--force]                                      delete the hook ids this skill recorded
  config get [KEY] | config set KEY VALUE                read or set a setting (the config.json layer)
  track --pr O/R#N [--author A] [--state S] [--head SHA8] [--verdict V] [--event TEXT] [--link URL]
        [--about TEXT] [--ask TEXT | --ask-clear]        record a PR's outcome; publish the tracker page
  tracker-kind --kind html-ID --room ROOM                record the page a session publish wrote to
  run                                                    the forwarder supervisor the mod spawns

`run` prints `PR_WATCH_PROMPT_TEMPLATE <json>` on start and on SIGHUP, one `PR_EVENT ...` line per
relevant event (upserting that PR's row in tracker.json), and `PR_WATCH_NOTE ...` lines for problems
the session should see. With PR_WATCH_ROUTE_CMD set, an event that command hands off is noted
instead of printed as a `PR_EVENT`. `track` prints `PR_WATCH_PUBLISH ...` when the session must publish the page
itself (PR_WATCH_TRACKER_PUBLISH=session, or the CLI publish failed). State lives in
<workspace>/state/pr-watch/, never in the mod folder. Settings: manifest.json `config`, read as
CLI > env > manifest > config.json. Standard library only, plus `gh` with cli/gh-webhook.
"""
from __future__ import annotations

import argparse
import datetime
import errno
import html
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

try:
    import fcntl
except ModuleNotFoundError:  # Windows
    fcntl = None
    import msvcrt

SKILL_DIR = Path(__file__).resolve().parents[1]  # lint-workspace-resolution: allow-repo-root
REPO_ROOT = SKILL_DIR.parents[1]
MOD_SRC = SKILL_DIR / "mod"
MOD_NAME = "pr-watch"


def _is_state_copy(here: Path) -> bool:
    return here.name == MOD_NAME and here.parent.name == "state"


# install-mod copies the manifest beside the runner copy, which runs without a checkout around it.
MANIFEST = (Path(__file__).resolve().parent / "manifest.json" if _is_state_copy(Path(__file__).resolve().parent)
            else SKILL_DIR / "manifest.json")
SETTINGS = ("PR_WATCH_PROMPT", "PR_WATCH_TRACKER_ROOM", "PR_WATCH_TRACKER_TITLE", "PR_WATCH_COMMONS_SCRIPT",
            "PR_WATCH_TRACKER_PUBLISH", "PR_WATCH_ROUTE_CMD")
TEMPLATE_MARK = "PR_WATCH_PROMPT_TEMPLATE "
NOTE_MARK = "PR_WATCH_NOTE "
PUBLISH_MARK = "PR_WATCH_PUBLISH "
PUBLISH_MODES = ("cli", "session")
COMMONS_TIMEOUT_S = 60
TRACK_STATES = ("open", "merged", "closed")
TRACK_VERDICTS = ("approved", "changes_requested", "commented", "none")
PAGE_KIND_RE = re.compile(r"^html-[A-Za-z0-9_.-]+$")
ABOUT_MAX = 300
ABOUT_SHOWN = 90
ASK_MAX = 600

EVENTS = "pull_request,pull_request_review"
PR_ACTIONS = ("opened", "synchronize", "reopened", "ready_for_review", "closed")
REVIEWED_ACTIONS = ("synchronize", "closed", "reopened", "ready_for_review")
REVIEWED_TTL_S = 600
REVIEWED_TIMEOUT_S = 10
FORWARDER_HOOK_NAME = "cli"
FORWARDER_URL_MARK = "webhook-forwarder.github.com"
HOOK_EXISTS = "Hook already exists"
RECORD_WINDOW_S = 30
RESTART_DELAY_S = 15
CONFLICT_DELAY_S = 300
LOCK_WAIT_S = 20
RUNNER_GH_TIMEOUT_S = 10
SHUTDOWN_CLEANUP_S = 10
TERMINATE_WAIT_S = 2
ROUTE_TIMEOUT_S = 30
ROUTE_DEDUPE_S = 60
HANDED_RE = re.compile(r"^handed (\S{1,80})$")
MAX_TAIL = 16 * 1024 * 1024
# Generated per install, or by Claude Code when it loads the mod.
SKIP_IN_MOD = ("node_modules", "tsconfig.json", ".claude-plugin/types", "hooks/paths.ts")

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")

TRACK_HINT = (
    " Then record the outcome: the pr-watch skill's `pr_watch.py track --pr <repo>#<n>` with --state, "
    "--head, --verdict and --event; when the owner must decide, add --ask with the question, your "
    "recommendation and the options (--ask-clear once settled). If it prints `PR_WATCH_PUBLISH "
    "room=<room> kind=<kind> path=<file> title=<title>`, publish that file's whole content to that "
    "room with your room tools: "
    "`room.commons.pages.replace` with mode `whole` on that kind, or, when kind=new or that page is gone, "
    "`room.commons.pages.create` with kind html, that title and the file as body. Then run "
    "`pr_watch.py tracker-kind --kind <the page's html-... kind> --room <room>` so later publishes reuse it."
)


# ---- state paths ---------------------------------------------------------------------------

def resolve_state_dir(explicit: Optional[str] = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    here = Path(__file__).resolve().parent
    # The copy install-mod places in the state dir runs without a checkout around it.
    if _is_state_copy(here):
        return here
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from workspace_default import resolve_workspace
    ws = resolve_workspace()
    return Path(ws) / "state" / MOD_NAME


class State:
    def __init__(self, root: Path):
        self.root = root
        self.config = root / "config.json"
        self.hooks = root / "hooks.json"
        self.forwarders = root / "forwarders.json"
        self.runner_pid = root / "run.pid"
        self.lock = root / "run.lock"
        self.logs = root / "logs"
        self.tracker = root / "tracker.json"
        self.tracker_lock = root / "tracker.lock"
        self.tracker_html = root / "tracker.html"
        self.backoff = root / "backoff.json"

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(exist_ok=True)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise SystemExit(f"pr-watch: cannot read {path}: {exc}")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# src/file_lock.py's lock, repeated because the state copy of this file runs without a checkout.
def lock_file(fh, blocking: bool = True) -> None:
    """Take the exclusive lock on `fh`; a busy non-blocking one raises BlockingIOError."""
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    while True:
        os.lseek(fh.fileno(), 1 << 20, os.SEEK_SET)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as e:
            if e.errno != errno.EACCES:
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "lock held") from e
            time.sleep(0.05)


def unlock_file(fh) -> None:
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_UN)
        return
    os.lseek(fh.fileno(), 1 << 20, os.SEEK_SET)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def update_tracker(st: State, change: Callable[[dict], None]) -> dict:
    """Read tracker.json, apply `change`, write it back, all under one lock; returns the new data.

    The runner and `track` both write it, from different processes."""
    st.root.mkdir(parents=True, exist_ok=True)
    with open(st.tracker_lock, "a") as fh:
        lock_file(fh)
        try:
            data = read_json(st.tracker, {})
            if not isinstance(data, dict):
                raise SystemExit(f"pr-watch: {st.tracker} is not a JSON object")
            change(data)
            write_json(st.tracker, data)
            return data
        finally:
            unlock_file(fh)


# ---- config ----------------------------------------------------------------------------------

def load_config(st: State) -> dict:
    cfg = read_json(st.config, {})
    if not isinstance(cfg, dict):
        raise SystemExit(f"pr-watch: {st.config} is not a JSON object")
    cfg.setdefault("watches", [])
    return cfg


# ---- settings --------------------------------------------------------------------------------

def manifest_config() -> dict:
    try:
        cfg = json.loads(MANIFEST.read_text()).get("config") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def setting_source(name: str, cli: Optional[str] = None, st: Optional[State] = None) -> Tuple[str, str]:
    """(value, layer) for a setting, most specific first: CLI > env > manifest > config.json.

    An empty value at any layer counts as unset, so the manifest's empty default falls through."""
    if name not in SETTINGS:
        raise SystemExit(f"pr-watch: unknown setting {name!r}; one of {', '.join(SETTINGS)}")
    if cli:
        return cli, "cli"
    if os.environ.get(name):
        return os.environ[name], "env"
    declared = manifest_config().get(name)
    if isinstance(declared, str) and declared:
        return declared, "manifest"
    if st is not None:
        stored = (read_json(st.config, {}).get("settings") or {}).get(name)
        if isinstance(stored, str) and stored:
            return stored, "config.json"
    return "", "unset"


def setting(name: str, cli: Optional[str] = None, st: Optional[State] = None) -> str:
    return setting_source(name, cli, st)[0]


def prompt_template(st: State) -> str:
    """The event prompt the mod fills `{event}` into; `{track}` is the tracker hint, when a room is set."""
    t = setting("PR_WATCH_PROMPT", st=st)
    return t.replace("{track}", TRACK_HINT if setting("PR_WATCH_TRACKER_ROOM", st=st) else "")


def repo_root(st: State) -> Path:
    """The checkout install-mod ran from; the state copy of this file has none of its own."""
    try:
        return Path((st.root / "repo_root").read_text(encoding="utf-8").strip())
    except OSError:
        return REPO_ROOT


def commons_script(st: State, cli: Optional[str] = None) -> Path:
    p = Path(setting("PR_WATCH_COMMONS_SCRIPT", cli, st)).expanduser()
    return p if p.is_absolute() else repo_root(st) / p


def cmd_config(st: State, action: str, key: Optional[str], value: Optional[str]) -> int:
    if action == "get":
        if key:
            print(setting(key, st=st))
            return 0
        print(json.dumps({k: dict(zip(("value", "from"), setting_source(k, st=st))) for k in SETTINGS}, indent=2))
        return 0
    if not key or value is None:
        raise SystemExit("pr-watch: config set KEY VALUE")
    setting_source(key)
    if key == "PR_WATCH_TRACKER_PUBLISH" and value and value not in PUBLISH_MODES:
        raise SystemExit(f"pr-watch: {key} must be one of {', '.join(PUBLISH_MODES)}, got {value!r}")
    st.ensure()
    cfg = load_config(st)
    settings = cfg.setdefault("settings", {})
    if value:
        settings[key] = value
    else:
        settings.pop(key, None)
    write_json(st.config, cfg)
    notify_runner(st)
    now, layer = setting_source(key, st=st)
    if layer in ("env", "manifest") and now != value:
        print(f"pr-watch: {key} saved, but the {layer} value still wins over config.json")
    else:
        print(f"{key} = {json.dumps(value)}")
    return 0


def _logins(values: Iterable[str]) -> List[str]:
    out: List[str] = []
    for v in values:
        if v != "*" and not LOGIN_RE.match(v):
            raise SystemExit(f"pr-watch: not a GitHub login: {v!r}")
        if v.lower() not in [o.lower() for o in out]:
            out.append(v)
    return out


def config_add(cfg: dict, repo: str, authors: List[str], me: List[str], reviewed: bool = False) -> dict:
    if not REPO_RE.match(repo):
        raise SystemExit(f"pr-watch: --repo must be OWNER/REPO, got {repo!r}")
    if not authors and not me and not reviewed:
        raise SystemExit("pr-watch: give at least one --author or --me")
    w = next((x for x in cfg["watches"] if x["repo"].lower() == repo.lower()), None)
    merged = {"repo": w["repo"] if w else repo,
              "authors": _logins(list((w or {}).get("authors", [])) + authors),
              "me": _logins(list((w or {}).get("me", [])) + me)}
    if reviewed or (w or {}).get("reviewed"):
        if not _mine(merged["me"]):
            raise SystemExit("pr-watch: --reviewed needs a --me login (not *)")
        merged["reviewed"] = True
    if w is None:
        cfg["watches"].append(merged)
    else:
        w.clear()
        w.update(merged)
    return merged


def config_remove(cfg: dict, repo: str) -> bool:
    before = len(cfg["watches"])
    cfg["watches"] = [w for w in cfg["watches"] if w["repo"].lower() != repo.lower()]
    return len(cfg["watches"]) != before


# ---- event filter ----------------------------------------------------------------------------

def _has(logins: Iterable[str], login: str) -> bool:
    low = login.lower()
    return any(x == "*" or x.lower() == low for x in logins)


def _mine(logins: Iterable[str]) -> List[str]:
    return [m for m in logins if m != "*"]


def _safe(value) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-\[\]/#]", "?", str(value))[:80]


# (repo, PR number, the watch's `me` logins) -> whether one of them reviewed it; None when unknown.
ReviewedFn = Callable[[str, int, List[str]], Optional[bool]]


def classify(payload: dict, watches: List[dict], reviewed: Optional[ReviewedFn] = None) -> Optional[str]:
    """One `PR_EVENT ...` line for a payload a watch asks for, else None."""
    repo = (payload.get("repository") or {}).get("full_name") or ""
    watch = next((w for w in watches if w["repo"].lower() == repo.lower()), None)
    pr = payload.get("pull_request")
    if watch is None or not isinstance(pr, dict):
        return None
    action = payload.get("action") or ""
    number = pr.get("number") or payload.get("number")
    author = (pr.get("user") or {}).get("login") or ""
    head = ((pr.get("head") or {}).get("sha") or "")[:8]
    where = f"{_safe(repo)}#{_safe(number)}"
    me = _mine(watch.get("me", []))
    review = payload.get("review")
    if isinstance(review, dict):
        by = (review.get("user") or {}).get("login") or ""
        if action == "dismissed":
            if not by or not _has(me, by):
                return None
            return (f"PR_EVENT {where} review_dismissed reviewer={_safe(by)} "
                    f"author={_safe(author)} head={_safe(head)}")
        # An owner's own review echoing back: observe() still marks the PR reviewed.
        if action != "submitted" or not _has(watch.get("authors", []), author) or _has(me, by):
            return None
        state = (review.get("state") or "").lower()
        commit = (review.get("commit_id") or "")[:8]
        return (f"PR_EVENT {where} review_submitted by={_safe(by)} state={_safe(state)} "
                f"author={_safe(author)} head={_safe(commit or head)}")
    if action == "review_requested":
        reviewer = (payload.get("requested_reviewer") or {}).get("login") or ""
        if not reviewer or not _has(me, reviewer):
            return None
        return (f"PR_EVENT {where} review_requested reviewer={_safe(reviewer)} "
                f"author={_safe(author)} head={_safe(head)}")
    if action not in PR_ACTIONS:
        return None
    base = (f"PR_EVENT {where} {action} author={_safe(author)} head={_safe(head)} "
            f"merged={'true' if pr.get('merged') else 'false'}")
    # The author rule wins without a lookup, so a PR matching both yields one line.
    if _has(watch.get("authors", []), author):
        return base + " reason=author"
    if not watch.get("reviewed") or action not in REVIEWED_ACTIONS or not me:
        return None
    try:
        seen = reviewed(repo, int(number), me) if reviewed else None
    except (TypeError, ValueError):
        seen = None
    if seen is False:
        return None
    return base + " reason=reviewed" + ("" if seen else " reviewed=unknown")


def payload_row(payload: dict) -> Optional[Tuple[str, dict]]:
    """(row key, the fields a webhook payload knows) for tracker.json; never verdict or event."""
    repo = (payload.get("repository") or {}).get("full_name") or ""
    pr = payload.get("pull_request")
    if not REPO_RE.match(repo) or not isinstance(pr, dict):
        return None
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    fields: dict = {"repo": repo, "number": number}
    state = "merged" if pr.get("merged") else pr.get("state")
    if state in TRACK_STATES:
        fields["state"] = state
    head = (pr.get("head") or {}).get("sha")
    if isinstance(head, str) and re.match(r"^[0-9a-f]{8,}$", head):
        # The PR's current head; `head` stays the one `track` recorded as reviewed.
        fields["pr_head"] = head[:8]
    author = (pr.get("user") or {}).get("login")
    if isinstance(author, str) and LOGIN_RE.match(author):
        fields["author"] = author
    link = pr.get("html_url")
    fields["link"] = link if _is_http(link) else f"https://github.com/{repo}/pull/{number}"
    title = pr.get("title")
    if isinstance(title, str) and title.strip():
        fields["title"] = " ".join(title.split())[:ABOUT_MAX]
    return f"{repo}#{number}", fields


def settle(row: dict) -> None:
    """A merged or closed PR asks nothing of the owner any more."""
    if row.get("state") in ("merged", "closed"):
        row.pop("ask", None)


def upsert_from_payload(st: State, payload: dict) -> bool:
    """Bring the PR's row up to date from the payload, keeping what the agent recorded."""
    found = payload_row(payload)
    if found is None:
        return False
    key, fields = found

    def change(data: dict) -> None:
        rows = data.setdefault("rows", {})
        row = rows.get(key) or {}
        row.update(fields)
        settle(row)
        row["updated_at"] = _now()
        rows[key] = row

    update_tracker(st, change)
    return True


def split_json_stream(buffer: str) -> Tuple[List[dict], str]:
    """Complete JSON objects at the front of `buffer`, and the unparsed tail."""
    dec = json.JSONDecoder()
    out: List[dict] = []
    i, n = 0, len(buffer)
    while True:
        while i < n and buffer[i] != "{":
            i += 1
        if i >= n:
            return out, ""
        try:
            obj, end = dec.raw_decode(buffer, i)
        except ValueError:
            # Unparsable with a later top-level object behind it: malformed, skip it.
            # Otherwise it was cut mid-write and waits for the rest, up to MAX_TAIL.
            nxt = buffer.find("\n{", i + 1)
            if nxt != -1:
                i = nxt + 1
                continue
            tail = buffer[i:]
            return out, tail if len(tail) <= MAX_TAIL else ""
        if isinstance(obj, dict):
            out.append(obj)
        i = end


# ---- GitHub hooks ----------------------------------------------------------------------------

def gh(args: List[str], check: bool = False, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh"] + args, capture_output=True, text=True, check=check, timeout=timeout)


class ReviewedLookup:
    """Whether a `me` login reviewed a PR: one reviews API call per (repo, PR), cached.

    A yes is kept for the runner's lifetime; a no is re-asked after `ttl` seconds."""

    def __init__(self, ttl: float = REVIEWED_TTL_S, timeout: float = REVIEWED_TIMEOUT_S,
                 clock: Callable[[], float] = time.monotonic, run=None):
        self.ttl, self.timeout, self.clock = ttl, timeout, clock
        self.run = run
        self.cache: Dict[Tuple[str, int, FrozenSet[str]], Tuple[bool, float]] = {}
        self.lock = threading.Lock()

    @staticmethod
    def _key(repo: str, number: int, me: Iterable[str]) -> Tuple[str, int, FrozenSet[str]]:
        return repo.lower(), int(number), frozenset(m.lower() for m in me)

    def __call__(self, repo: str, number: int, me: List[str]) -> Optional[bool]:
        key = self._key(repo, number, me)
        now = self.clock()
        with self.lock:
            hit = self.cache.get(key)
        if hit and (hit[0] or now - hit[1] < self.ttl):
            return hit[0]
        found = self.fetch(repo, number, me)
        if found is not None:
            with self.lock:
                self.cache[key] = (found, now)
        return found

    def fetch(self, repo: str, number: int, me: List[str]) -> Optional[bool]:
        try:
            r = (self.run or gh)(["api", f"repos/{repo}/pulls/{number}/reviews", "--paginate",
                    "--jq", ".[].user.login"], timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0:
            return None
        return any(_has(me, login) for login in r.stdout.split())

    def observe(self, payload: dict, watches: List[dict]) -> None:
        """A review submitted by a `me` login marks its PR reviewed without asking GitHub."""
        review = payload.get("review")
        pr = payload.get("pull_request")
        repo = (payload.get("repository") or {}).get("full_name") or ""
        if payload.get("action") != "submitted" or not isinstance(review, dict) or not isinstance(pr, dict):
            return
        by = (review.get("user") or {}).get("login") or ""
        for w in watches:
            me = _mine(w.get("me", []))
            if w["repo"].lower() == repo.lower() and me and _has(me, by):
                try:
                    key = self._key(repo, pr.get("number"), me)
                except (TypeError, ValueError):
                    return
                with self.lock:
                    self.cache[key] = (True, self.clock())


def forwarder_hook_ids(repo: str, run=None) -> Optional[List[int]]:
    """Ids of the repo's gh-webhook forwarder hooks, or None when they cannot be listed."""
    jq = (f'.[] | select(.name == "{FORWARDER_HOOK_NAME}" and '
          f'((.config.url // "") | contains("{FORWARDER_URL_MARK}"))) | .id')
    r = (run or gh)(["api", f"repos/{repo}/hooks", "--paginate", "--jq", jq])
    if r.returncode != 0:
        return None
    try:
        return sorted(int(x) for x in r.stdout.split())
    except ValueError:
        return None


def delete_hook(repo: str, hook_id: int, run=None) -> bool:
    r = (run or gh)(["api", "-X", "DELETE", f"repos/{repo}/hooks/{hook_id}"])
    return r.returncode == 0 or "HTTP 404" in (r.stderr or "")


_hooks_lock = threading.Lock()


def record_hooks(st: State, repo: str, ids: Iterable[int]) -> None:
    with _hooks_lock:
        data = read_json(st.hooks, {})
        have = set(data.get(repo, []))
        data[repo] = sorted(have | set(ids))
        write_json(st.hooks, data)


def drop_recorded(st: State, repo: Optional[str] = None, run=None) -> Dict[str, List[int]]:
    """Delete exactly the hook ids this skill recorded; keep the ones a delete failed on."""
    with _hooks_lock:
        data = read_json(st.hooks, {})
        left: Dict[str, List[int]] = {}
        for r, ids in data.items():
            if repo is not None and r != repo:
                left[r] = ids
                continue
            kept = [i for i in ids if not delete_hook(r, i, run=run)]
            if kept:
                left[r] = kept
        write_json(st.hooks, left)
        return left


# ---- processes -------------------------------------------------------------------------------

def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def pid_command(pid: int) -> str:
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip()


def is_forwarder(pid: int) -> bool:
    cmd = pid_command(pid)
    return "webhook" in cmd and "forward" in cmd


def runner_pid(st: State) -> Optional[int]:
    try:
        pid = int(st.runner_pid.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) and "pr_watch.py" in pid_command(pid) else None


def kill_stale_forwarders(st: State) -> None:
    # A runner killed outright leaves its gh children re-parented and still forwarding.
    for repo, pid in read_json(st.forwarders, {}).items():
        if isinstance(pid, int) and pid_alive(pid) and is_forwarder(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    write_json(st.forwarders, {})


def gh_webhook_installed() -> bool:
    if shutil.which("gh") is None:
        return False
    r = gh(["extension", "list"])
    return r.returncode == 0 and "gh-webhook" in r.stdout


# ---- runner ----------------------------------------------------------------------------------

class Runner:
    def __init__(self, st: State):
        self.st = st
        self.stop = threading.Event()
        self.out_lock = threading.Lock()
        self.threads: Dict[str, Tuple[threading.Thread, threading.Event]] = {}
        self.procs: Dict[str, subprocess.Popen] = {}
        self.procs_lock = threading.Lock()
        self.api_procs = set()
        self.process_groups = set()
        self.background = set()
        self.thread_lock = threading.Lock()
        self.reviewed = ReviewedLookup(run=self._gh)
        self.wake_cond = threading.Condition()
        self.wake_gen = 0
        self.backoff_lock = threading.Lock()
        self.route_lock = threading.Lock()
        self.routed: Dict[str, Tuple[float, bool]] = {}

    def _start_thread(self, target, *args) -> Optional[threading.Thread]:
        with self.procs_lock, self.thread_lock:
            if self.stop.is_set():
                return None
            self.background = {t for t in self.background if t.is_alive()}
            thread = threading.Thread(target=target, args=args, daemon=True)
            self.background.add(thread)
            thread.start()
            return thread

    def _spawn(self, args: List[str], *, repo=None, cleanup=False):
        with self.procs_lock:
            if self.stop.is_set() and not cleanup:
                return None
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, bufsize=1, start_new_session=True)
            self.process_groups.add(proc)
            if repo is None:
                self.api_procs.add(proc)
            else:
                self.procs[repo] = proc
            return proc

    def _signal(self, proc, sig, *, grouped=None) -> None:
        owned_group = proc in self.process_groups if grouped is None else grouped
        try:
            if owned_group:
                os.killpg(proc.pid, sig)
            elif proc.poll() is None:
                proc.send_signal(sig)
        except ProcessLookupError:
            pass

    def _terminate(self, procs) -> None:
        with self.procs_lock:
            groups = self.process_groups.intersection(procs)
            for proc in procs:
                self._signal(proc, signal.SIGTERM, grouped=proc in groups)
            deadline = time.monotonic() + TERMINATE_WAIT_S
            for proc in procs:
                try:
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
                if proc in groups:
                    self._retire_group_locked(proc)
                elif proc.poll() is None:
                    proc.kill()
                proc.wait()

    def _retire_group_locked(self, proc) -> None:
        if proc in self.process_groups:
            self._signal(proc, signal.SIGKILL, grouped=True)
            proc.wait()
            self.process_groups.discard(proc)

    def _gh(self, args: List[str], check=False, timeout=None, *, cleanup=False):
        return self._run(["gh"] + args, args, check=check, timeout=timeout, cleanup=cleanup)

    def _run(self, argv: List[str], args: List[str], check=False, timeout=None, *, cleanup=False):
        proc = self._spawn(argv, cleanup=cleanup)
        if proc is None:
            return subprocess.CompletedProcess(args, 130, "", "pr-watch stopped")
        try:
            try:
                out, err = proc.communicate(timeout=RUNNER_GH_TIMEOUT_S if timeout is None else timeout)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                self._terminate([proc])
                out, err = proc.communicate()
                rc = 124
            result = subprocess.CompletedProcess(args, rc, out, err)
            if check and rc:
                raise subprocess.CalledProcessError(rc, args, out, err)
            return result
        finally:
            with self.procs_lock:
                self._retire_group_locked(proc)
                self.api_procs.discard(proc)

    def emit(self, line: str) -> None:
        with self.out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def note(self, text: str) -> None:
        self.emit(NOTE_MARK + text.replace("\n", " "))

    def emit_template(self) -> None:
        self.emit(TEMPLATE_MARK + json.dumps(prompt_template(self.st)))

    def _save_forwarders(self) -> None:
        with self.procs_lock:
            write_json(self.st.forwarders, {r: p.pid for r, p in self.procs.items() if p.poll() is None})

    def watches(self) -> List[dict]:
        return load_config(self.st)["watches"]

    def wake(self) -> None:
        """Cut every backed-off loop's wait short, so a reload retries at once."""
        with self.wake_cond:
            self.wake_gen += 1
            self.wake_cond.notify_all()

    def pause(self, delay: float, gone: threading.Event, seen: int) -> bool:
        """Wait `delay`, or until stopped, the repo is dropped or a wake after `seen`; True to end the loop."""
        with self.wake_cond:
            self.wake_cond.wait_for(
                lambda: self.stop.is_set() or gone.is_set() or self.wake_gen != seen, timeout=delay)
        return self.stop.is_set() or gone.is_set()

    def set_backoff(self, repo: str, reason: Optional[str], delay: float = 0) -> None:
        with self.backoff_lock:
            data = read_json(self.st.backoff, {})
            if reason is None:
                data.pop(repo, None)
            else:
                data[repo] = {"reason": reason, "retry_at": time.time() + delay}
            write_json(self.st.backoff, data)

    def back_off(self, repo: str, reason: str, note: str) -> int:
        self.note(note)
        self.set_backoff(repo, reason, CONFLICT_DELAY_S)
        return CONFLICT_DELAY_S

    def sync(self) -> None:
        wanted = {w["repo"] for w in self.watches()}
        for repo in list(self.threads):
            if repo not in wanted:
                self.threads[repo][1].set()
                with self.procs_lock:
                    p = self.procs.get(repo)
                if p and p.poll() is None:
                    p.terminate()
                del self.threads[repo]
        for repo in sorted(wanted - set(self.threads)):
            ev = threading.Event()
            t = self._start_thread(self.loop, repo, ev)
            if t is not None:
                self.threads[repo] = (t, ev)

    def loop(self, repo: str, gone: threading.Event) -> None:
        while not self.stop.is_set() and not gone.is_set():
            seen = self.wake_gen
            delay = self.forward_once(repo)
            if self.pause(delay, gone, seen):
                break
        self.set_backoff(repo, None)
        drop_recorded(self.st, repo, run=self._gh)

    def forward_once(self, repo: str) -> int:
        drop_recorded(self.st, repo, run=self._gh)
        before = forwarder_hook_ids(repo, run=self._gh)
        if self.stop.is_set():
            return 0
        if before is None:
            return self.back_off(repo, "cannot list hooks (need admin on the repo)",
                                 f"{repo}: cannot list hooks (need admin on the repo); retrying")
        if before:
            return self.back_off(repo, f"foreign forwarder hook {before[0]}",
                                 f"{repo}: another webhook forwarder already holds this repo "
                                 f"(hook {before[0]}); GitHub allows one, retrying later")
        self.set_backoff(repo, None)
        err_path = self.st.logs / (repo.replace("/", "_") + ".err")
        proc = self._spawn(["gh", "webhook", "forward", f"--repo={repo}", f"--events={EVENTS}"], repo=repo)
        if proc is None:
            return 0
        self._save_forwarders()
        conflict = threading.Event()
        helpers = [self._start_thread(self._stderr, proc, err_path, conflict),
                   self._start_thread(self._record, repo, before, proc)]
        buf = ""
        assert proc.stdout is not None
        for chunk in iter(proc.stdout.readline, ""):
            objs, buf = split_json_stream(buf + chunk)
            for payload in objs:
                watches = self.watches()
                self.reviewed.observe(payload, watches)
                line = classify(payload, watches, self.reviewed)
                if line:
                    self.track_row(payload)
                    self.deliver(line, payload)
        proc.wait()
        with self.procs_lock:
            self._retire_group_locked(proc)
        for helper in helpers:
            if helper is not None:
                helper.join()
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        with self.procs_lock:
            if self.procs.get(repo) is proc:
                self.procs.pop(repo)
        self._save_forwarders()
        drop_recorded(self.st, repo, run=self._gh)
        if conflict.is_set():
            return self.back_off(repo, f"GitHub refused a second forwarder ({HOOK_EXISTS})",
                                 f"{repo}: GitHub refused a second forwarder ({HOOK_EXISTS}); retrying later")
        return RESTART_DELAY_S

    def deliver(self, line: str, payload: dict) -> None:
        """Print the event for this session, unless the route command hands it to someone else."""
        handed = self.route(line, payload)
        if handed is None:
            self.emit(line)
        elif handed:
            self.note(f"handed to {_safe(handed)}: {line}")

    def route(self, line: str, payload: dict) -> Optional[str]:
        """The recipient PR_WATCH_ROUTE_CMD handed `line` to, "" for a repeat already handed, None for local.

        Fails open: no command, a failure, a timeout or any other answer keeps the event here."""
        cmd = setting("PR_WATCH_ROUTE_CMD", st=self.st)
        if not cmd:
            return None
        now = time.monotonic()
        with self.route_lock:
            self.routed = {k: v for k, v in self.routed.items() if now - v[0] < ROUTE_DEDUPE_S}
            if line in self.routed:
                return "" if self.routed[line][1] else None
        try:
            argv = shlex.split(cmd)
        except ValueError as exc:
            self.note(f"PR_WATCH_ROUTE_CMD is not a command line ({exc}); kept the event here")
            return None
        pr = payload.get("pull_request") or {}
        repo = (payload.get("repository") or {}).get("full_name") or ""
        watch = next((w for w in self.watches() if w["repo"].lower() == repo.lower()), {})
        args = ["--event", line, "--repo", repo, "--number", str(pr.get("number") or ""),
                "--head", str((pr.get("head") or {}).get("sha") or ""),
                "--authors", ",".join(watch.get("authors", [])),
                "--cache-dir", str(self.st.root / "route")]
        try:
            r = self._run(argv + args, argv + args, timeout=ROUTE_TIMEOUT_S)
        except OSError as exc:
            self.note(f"route command did not start ({str(exc)[:200]}); kept the event here")
            return None
        lines = (r.stdout or "").strip().splitlines()
        m = HANDED_RE.match(lines[-1].strip()) if lines and r.returncode == 0 else None
        if r.returncode != 0:
            why = "timed out" if r.returncode == 124 else f"exited {r.returncode}"
            self.note(f"route command {why}; kept the event here")
        with self.route_lock:
            self.routed[line] = (now, m is not None)
        return m.group(1) if m else None

    def track_row(self, payload: dict) -> None:
        try:
            upsert_from_payload(self.st, payload)
        except (OSError, SystemExit) as exc:
            self.note(f"tracker row not updated: {str(exc)[:200]}")

    def _stderr(self, proc: subprocess.Popen, path: Path, conflict: threading.Event) -> None:
        assert proc.stderr is not None
        with open(path, "a") as fh:
            for line in proc.stderr:
                fh.write(line)
                fh.flush()
                if HOOK_EXISTS in line:
                    conflict.set()

    def _record(self, repo: str, before: List[int], proc: subprocess.Popen) -> None:
        deadline = time.time() + RECORD_WINDOW_S
        while time.time() < deadline and proc.poll() is None and not self.stop.is_set():
            if self.stop.wait(2) or proc.poll() is not None:
                return
            now = forwarder_hook_ids(repo, run=self._gh)
            new = [i for i in (now or []) if i not in before]
            if new:
                record_hooks(self.st, repo, new)
                return

    def shutdown(self) -> None:
        with self.procs_lock:
            self.stop.set()
            procs = set(self.procs.values()) | self.api_procs | self.process_groups
        self.wake()
        self._terminate(procs)
        with self.thread_lock:
            threads = list(self.background)
        for thread in threads:
            thread.join()
        deadline = time.monotonic() + SHUTDOWN_CLEANUP_S

        def cleanup_gh(args, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return subprocess.CompletedProcess(args, 124, "", "pr-watch cleanup deadline reached")
            return self._gh(args, timeout=remaining, cleanup=True, **kwargs)

        drop_recorded(self.st, run=cleanup_gh)
        write_json(self.st.forwarders, {})
        write_json(self.st.backoff, {})


def cmd_run(st: State) -> int:
    if not hasattr(signal, "SIGHUP"):
        print("PR_WATCH_NOTE pr-watch does not run on Windows yet: its runner is steered by signals and `ps`", flush=True)
        return 3
    st.ensure()
    if not gh_webhook_installed():
        print("PR_WATCH_NOTE gh or its cli/gh-webhook extension is missing; ask the owner before "
              "running `gh extension install cli/gh-webhook`", flush=True)
        return 3
    lock_fh = open(st.lock, "w")
    deadline = time.time() + LOCK_WAIT_S
    while True:
        try:
            lock_file(lock_fh, blocking=False)
            break
        except BlockingIOError:
            if time.time() > deadline:
                print("PR_WATCH_NOTE another pr-watch runner is active; this one exits", flush=True)
                lock_fh.close()
                return 4
            time.sleep(1)
    st.runner_pid.write_text(f"{os.getpid()}\n")
    kill_stale_forwarders(st)
    drop_recorded(st)
    runner = Runner(st)
    signal.signal(signal.SIGTERM, lambda *_: runner.stop.set())
    signal.signal(signal.SIGINT, lambda *_: runner.stop.set())
    reload = threading.Event()
    signal.signal(signal.SIGHUP, lambda *_: reload.set())
    try:
        runner.emit_template()
        runner.sync()
        while not runner.stop.wait(1):
            if reload.is_set():
                reload.clear()
                runner.emit_template()
                runner.sync()
                runner.wake()
    finally:
        runner.shutdown()
        try:
            st.runner_pid.unlink()
        except OSError:
            pass
        lock_fh.close()
    return 0


# ---- tracker ---------------------------------------------------------------------------------

PR_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)$")
COLUMNS = ("PR", "About", "Author", "State", "Head reviewed", "Verdict", "Last event", "Updated")

TRACKER_CSS = """
:root { --bg: #ffffff; --fg: #1f2328; --muted: #59636e; --line: #d1d9e0; --head: #f6f8fa;
  --link: #0969da; --open: #1a7f37; --merged: #8250df; --closed: #cf222e; --ask: #9a6700; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0d1117; --fg: #e6edf3; --muted: #9198a1; --line: #3d444d; --head: #151b23;
    --link: #4493f8; --open: #3fb950; --merged: #ab7df8; --closed: #f85149; --ask: #d29922; }
}
* { box-sizing: border-box; }
body { margin: 0; padding: 16px; background: var(--bg); color: var(--fg);
  font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
h1 { font-size: 20px; margin: 0 0 4px; }
.note { color: var(--muted); font-size: 12px; margin: 0 0 12px; }
.wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
table { border-collapse: collapse; width: 100%; min-width: 640px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { background: var(--head); font-weight: 600; white-space: nowrap; }
th button { all: unset; cursor: pointer; } th button:focus-visible { outline: 2px solid var(--link); }
th[aria-sort="ascending"] button::after { content: " \\25B2"; font-size: 10px; }
th[aria-sort="descending"] button::after { content: " \\25BC"; font-size: 10px; }
a { color: var(--link); text-decoration: none; }
code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; }
.s-open { color: var(--open); } .s-merged { color: var(--merged); } .s-closed { color: var(--closed); }
.empty { color: var(--muted); }
.needs { margin: 0 0 16px; padding: 10px 12px; border: 1px solid var(--ask); border-radius: 6px; }
.needs h2 { font-size: 15px; margin: 0 0 6px; color: var(--ask); }
.needs ul { margin: 0; padding-left: 18px; } .needs li { margin: 6px 0; }
.ask { white-space: pre-wrap; margin: 2px 0 0; }
tr.asks td:first-child { box-shadow: inset 3px 0 0 var(--ask); }
.stale { color: var(--closed); font-size: 11px; white-space: nowrap; }
.badge { color: var(--ask); font-size: 11px; font-weight: 600; margin-left: 6px; white-space: nowrap; }
"""

# Click a column header to sort by it; a second click reverses. Values sort as text (ISO times included).
TRACKER_JS = """
document.querySelectorAll('th button').forEach((b, i) => b.addEventListener('click', () => {
  const th = b.parentElement, body = document.querySelector('tbody');
  const dir = th.getAttribute('aria-sort') === 'ascending' ? -1 : 1;
  document.querySelectorAll('th').forEach(h => h.removeAttribute('aria-sort'));
  th.setAttribute('aria-sort', dir === 1 ? 'ascending' : 'descending');
  const rows = [...body.rows].filter(r => r.cells.length > 1);
  rows.sort((x, y) => dir * x.cells[i].textContent.trim().localeCompare(
    y.cells[i].textContent.trim(), undefined, {numeric: true}));
  rows.forEach(r => body.appendChild(r));
}));
"""


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _is_http(url) -> bool:
    try:
        return isinstance(url, str) and urlparse(url).scheme in ("http", "https") and bool(urlparse(url).netloc)
    except ValueError:
        return False


def _link(url, label: str) -> str:
    """An anchor for an http(s) url; anything else is the escaped label alone."""
    ok = _is_http(url)
    return f'<a href="{_esc(url)}" rel="noopener noreferrer">{_esc(label)}</a>' if ok else _esc(label)


def tracker_order(rows: Iterable[dict]) -> List[dict]:
    """Open PRs first, then most recently updated first."""
    by_time = sorted(rows, key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return sorted(by_time, key=lambda r: r.get("state") != "open")


def _about(r: dict) -> str:
    """What the PR is about: the agent's --about, else the PR title the runner saw."""
    for k in ("about", "title"):
        v = r.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _about_cell(r: dict) -> str:
    full = _about(r)
    shown = full if len(full) <= ABOUT_SHOWN else full[:ABOUT_SHOWN - 1].rstrip() + "\u2026"
    return f'<span title="{_esc(full)}">{_esc(shown)}</span>' if full else ""


def _needs_panel(rows: List[dict]) -> str:
    asking = [r for r in rows if isinstance(r.get("ask"), str) and r["ask"].strip()]
    if not asking:
        return ""
    items = []
    for r in asking:
        label = f"{r.get('repo', '')}#{r.get('number', '')}"
        about = _about(r)
        items.append(f"<li>{_link(r.get('link'), label)}" + (f" &middot; {_esc(about)}" if about else "")
                     + f"<p class=\"ask\">{_esc(r['ask'])}</p></li>")
    return (f'<section class="needs" aria-label="Needs you"><h2>Needs you ({len(asking)})</h2>\n<ul>\n'
            + "\n".join(items) + "\n</ul></section>\n")


def _head_cell(r: dict) -> str:
    """The head the verdict was given at, and the PR's current head when a later push moved it."""
    reviewed, current = r.get("head"), r.get("pr_head")
    cell = f"<code>{_esc(reviewed)}</code>" if reviewed else ""
    if current and current != reviewed:
        cell += f' <span class="stale">{"now" if reviewed else "not reviewed:"} <code>{_esc(current)}</code></span>'
    return cell


def render_tracker(rows: Iterable[dict], title: str, now: str) -> str:
    """A self-contained HTML page of the tracked PRs; every value is escaped."""
    body = []
    ordered = tracker_order(rows)
    for r in ordered:
        label = f"{r.get('repo', '')}#{r.get('number', '')}"
        state = str(r.get("state") or "")
        cls = f' class="s-{state}"' if state in TRACK_STATES else ""
        asks = isinstance(r.get("ask"), str) and bool(r["ask"].strip())
        pr_cell = _link(r.get("link"), label) + ('<span class="badge">needs you</span>' if asks else "")
        cells = [pr_cell, _about_cell(r), _esc(r.get("author")), f"<span{cls}>{_esc(state)}</span>",
                 _head_cell(r), _esc(r.get("verdict")), _esc(r.get("event")),
                 _esc(r.get("updated_at"))]
        body.append(("<tr class=\"asks\">" if asks else "<tr>") + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    if not body:
        body.append(f'<tr><td class="empty" colspan="{len(COLUMNS)}">No pull requests tracked yet.</td></tr>')
    head = "".join(f"<th><button type=\"button\">{_esc(c)}</button></th>" for c in COLUMNS)
    return ("<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<meta name=\"color-scheme\" content=\"light dark\">\n"
            f"<title>{_esc(title)}</title>\n<style>{TRACKER_CSS}</style>\n</head>\n<body>\n"
            f"<h1>{_esc(title)}</h1>\n"
            f"<p class=\"note\">Generated by pr-watch; edits here are overwritten. Updated {_esc(now)}.</p>\n"
            + _needs_panel(ordered) +
            f"<div class=\"wrap\"><table>\n<thead><tr>{head}</tr></thead>\n<tbody>\n"
            + "\n".join(body) + f"\n</tbody>\n</table></div>\n<script>{TRACKER_JS}</script>\n</body>\n</html>\n")


class PublishError(Exception):
    pass


def _verb(args: List[str]) -> str:
    return next((a for a in args if a in ("pages", "page-add", "read", "replace")), "room_commons")


def run_commons(script: Path, args: List[str]) -> str:
    try:
        r = subprocess.run([sys.executable, str(script)] + args, capture_output=True, text=True,
                           timeout=COMMONS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise PublishError(f"{_verb(args)} timed out after {COMMONS_TIMEOUT_S}s")
    except OSError as exc:
        raise PublishError(f"{_verb(args)}: {exc}")
    if r.returncode != 0:
        why = (r.stderr or r.stdout or "").strip().splitlines()
        raise PublishError(f"{_verb(args)} exited {r.returncode}: {why[-1] if why else 'no output'}")
    return r.stdout


def _commons_json(script: Path, args: List[str]):
    out = run_commons(script, args)
    try:
        return json.loads(out)
    except ValueError:
        raise PublishError(f"{_verb(args)} printed no JSON")


def recorded_kind(data: dict, room: str) -> Optional[str]:
    kind = data.get("page_kind") if data.get("page_room") == room else None
    return kind if isinstance(kind, str) and PAGE_KIND_RE.match(kind) else None


def hand_back(st: State, page: str, data: dict, room: str, title: str) -> str:
    """Write the page for the session to publish with its own room tools; the line that asks it to."""
    write_text_atomic(st.tracker_html, page)
    kind = recorded_kind(data, room) or "new"
    return (f"{PUBLISH_MARK}room={room} kind={kind} path={json.dumps(str(st.tracker_html))} "
            f"title={json.dumps(title)}")


def publish_tracker(st: State, data: dict, room: str, title: str, script: Path, page: str) -> str:
    """Write the whole tracker page into the room, creating it when it is missing."""
    kind = recorded_kind(data, room)
    if kind:
        listed = _commons_json(script, ["--json", "pages", room])
        if not isinstance(listed, list):
            raise PublishError("pages printed no list")
        if kind not in {p.get("kind") for p in listed if isinstance(p, dict)}:
            kind = None
    if not kind:
        made = _commons_json(script, ["--json", "page-add", "--kind", "html", room, title])
        kind = made.get("kind") if isinstance(made, dict) else None
        if not isinstance(kind, str) or not PAGE_KIND_RE.match(kind):
            raise PublishError(f"page-add returned no html page kind: {str(made)[:80]}")
        data["page_kind"], data["page_room"] = kind, room
        update_tracker(st, lambda d: d.update(page_kind=kind, page_room=room))
    got = _commons_json(script, ["--json", "--kind", kind, "read", room])
    current = got.get("text") if isinstance(got, dict) else None
    if not isinstance(current, str):
        raise PublishError("read returned no page text")
    if current != page:
        run_commons(script, ["--kind", kind, "replace", "--", room, current, page])
    return kind


def cmd_track(st: State, args: argparse.Namespace) -> int:
    m = PR_REF_RE.match(args.pr or "")
    if not m:
        raise SystemExit(f"pr-watch: --pr must be OWNER/REPO#N, got {args.pr!r}")
    repo, number = m.group(1), int(m.group(2))
    if args.ask is not None and (not args.ask.strip() or len(args.ask) > ASK_MAX):
        raise SystemExit(f"pr-watch: --ask must be 1 to {ASK_MAX} characters; use --ask-clear to remove one")
    if args.about is not None and len(args.about) > ABOUT_MAX:
        raise SystemExit(f"pr-watch: --about must be at most {ABOUT_MAX} characters")
    if args.author and not LOGIN_RE.match(args.author):
        raise SystemExit(f"pr-watch: not a GitHub login: {args.author!r}")
    mode = publish_mode(st)
    st.ensure()
    key = f"{repo}#{number}"

    def change(data: dict) -> None:
        rows = data.setdefault("rows", {})
        row = rows.get(key) or {"repo": repo, "number": number,
                                "link": f"https://github.com/{repo}/pull/{number}"}
        for field in ("author", "state", "head", "verdict", "event", "link", "about", "ask"):
            value = getattr(args, field)
            if value is not None:
                row[field] = value
        if args.ask_clear:
            row.pop("ask", None)
        settle(row)
        row["updated_at"] = _now()
        rows[key] = row

    data = update_tracker(st, change)
    rows = data["rows"]
    room = setting("PR_WATCH_TRACKER_ROOM", args.room, st)
    if not room:
        print(f"recorded {key}; no tracker room set (PR_WATCH_TRACKER_ROOM), so nothing was published")
        return 0
    title = setting("PR_WATCH_TRACKER_TITLE", args.title, st) or "PR watch"
    page = render_tracker(rows.values(), title, _now())
    if mode == "session":
        print(f"recorded {key}; publish the tracker page with your room tools ({len(rows)} PRs)")
        print(hand_back(st, page, data, room, title))
        return 0
    script = commons_script(st)
    if not script.is_file():
        print(f"{NOTE_MARK}tracker publish skipped: no room-commons script at {script} (PR_WATCH_COMMONS_SCRIPT)")
        print(hand_back(st, page, data, room, title))
        return 0
    try:
        kind = publish_tracker(st, data, room, title, script, page)
    except PublishError as exc:
        print(f"{NOTE_MARK}tracker publish failed: {str(exc)[:200]}; recorded {key}, "
              "publish it with your room tools")
        print(hand_back(st, page, data, room, title))
        return 0
    print(f"recorded {key}; tracker published to {room} --kind {kind} ({len(rows)} PRs)")
    return 0


def publish_mode(st: State) -> str:
    mode = setting("PR_WATCH_TRACKER_PUBLISH", st=st) or "cli"
    if mode not in PUBLISH_MODES:
        raise SystemExit(f"pr-watch: PR_WATCH_TRACKER_PUBLISH must be one of {', '.join(PUBLISH_MODES)}, "
                         f"got {mode!r}")
    return mode


def cmd_tracker_kind(st: State, kind: str, room: str) -> int:
    if not PAGE_KIND_RE.match(kind):
        raise SystemExit(f"pr-watch: --kind must be an html-<id> page kind, got {kind!r}")
    if not room.strip() or any(c.isspace() for c in room):
        raise SystemExit(f"pr-watch: --room must be a room id, got {room!r}")
    update_tracker(st, lambda d: d.update(page_kind=kind, page_room=room))
    print(f"tracker page for {room} is --kind {kind}")
    return 0


# ---- CLI -------------------------------------------------------------------------------------

def notify_runner(st: State) -> None:
    pid = runner_pid(st)
    if pid:
        os.kill(pid, signal.SIGHUP)


def cmd_status(st: State) -> int:
    pid = runner_pid(st)
    print(f"runner: {'pid ' + str(pid) if pid else 'not running'}")
    fwd = read_json(st.forwarders, {})
    backoff = read_json(st.backoff, {}) if pid else {}
    for w in load_config(st)["watches"]:
        p = fwd.get(w["repo"])
        alive = isinstance(p, int) and pid_alive(p) and is_forwarder(p)
        b = backoff.get(w["repo"])
        if alive:
            why = f"pid {p}"
        elif isinstance(b, dict) and isinstance(b.get("retry_at"), (int, float)):
            at = time.strftime("%H:%M", time.localtime(b["retry_at"]))
            why = f"backing off: {b.get('reason')}, retry at {at} (or on the next add, remove or config set)"
        else:
            why = "not running"
        print(f"forwarder {w['repo']}: {why}")
    hooks = read_json(st.hooks, {})
    if not hooks:
        print("recorded hook ids: none")
    for repo, ids in sorted(hooks.items()):
        print(f"recorded hook ids {repo}: {' '.join(str(i) for i in ids)}")
    return 0


def cmd_install_mod(st: State, mods_dir: str) -> int:
    st.ensure()
    dest = Path(mods_dir).expanduser().resolve() / MOD_NAME
    if st.root == dest or dest in st.root.parents:
        raise SystemExit("pr-watch: the state dir must live outside the mod folder")
    for src in MOD_SRC.rglob("*"):
        rel = src.relative_to(MOD_SRC)
        prefixes = {"/".join(rel.parts[:k]) for k in range(1, len(rel.parts) + 1)}
        if not src.is_file() or prefixes & set(SKIP_IN_MOD):
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, out)
    runner = st.root / "pr_watch.py"
    shutil.copyfile(Path(__file__).resolve(), runner)
    shutil.copyfile(MANIFEST, st.root / "manifest.json")
    if not _is_state_copy(Path(__file__).resolve().parent):
        (st.root / "repo_root").write_text(str(REPO_ROOT) + "\n", encoding="utf-8")
    (dest / "hooks").mkdir(parents=True, exist_ok=True)
    (dest / "hooks" / "paths.ts").write_text(
        "// Written by pr_watch.py install-mod; the state dir lives outside this folder.\n"
        f"export const STATE_DIR = {json.dumps(str(st.root))}\n"
        f"export const RUNNER = {json.dumps(str(runner))}\n")
    print(f"mod written to {dest}")
    print(f"runner copied to {runner}")
    return 0


def cmd_cleanup(st: State, force: bool) -> int:
    if runner_pid(st) and not force:
        print("pr-watch: a runner is active and owns these hooks; stop it or pass --force", file=sys.stderr)
        return 1
    left = drop_recorded(st)
    if left:
        print("could not delete: " + json.dumps(left))
        return 1
    print("recorded hook ids deleted")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="pr_watch.py", description=__doc__.split("\n")[0])
    ap.add_argument("--state-dir", help="override <workspace>/state/pr-watch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--repo", required=True)
    a.add_argument("--author", action="append", default=[])
    a.add_argument("--me", action="append", default=[])
    a.add_argument("--reviewed", action="store_true",
                   help="also forward PRs any --me login has reviewed, whoever wrote them")
    r = sub.add_parser("remove")
    r.add_argument("--repo", required=True)
    sub.add_parser("list")
    sub.add_parser("status")
    i = sub.add_parser("install-mod")
    i.add_argument("--mods-dir", required=True)
    c = sub.add_parser("cleanup")
    c.add_argument("--force", action="store_true")
    cf = sub.add_parser("config")
    cf.add_argument("action", choices=("get", "set"))
    cf.add_argument("key", nargs="?", choices=SETTINGS)
    cf.add_argument("value", nargs="?")
    t = sub.add_parser("track")
    t.add_argument("--pr", required=True, help="OWNER/REPO#N")
    t.add_argument("--author")
    t.add_argument("--state", choices=TRACK_STATES)
    t.add_argument("--head", help="the short sha that was reviewed")
    t.add_argument("--verdict", choices=TRACK_VERDICTS)
    t.add_argument("--event", help="what happened, in a few words")
    t.add_argument("--link")
    t.add_argument("--about", help="what the PR is about; overrides the PR title the runner saw")
    asked = t.add_mutually_exclusive_group()
    asked.add_argument("--ask", help=f"what the owner must decide: question, recommendation, options "
                                     f"(at most {ASK_MAX} characters); shown under Needs you")
    asked.add_argument("--ask-clear", action="store_true", help="remove the PR's ask")
    t.add_argument("--room", help="override PR_WATCH_TRACKER_ROOM")
    t.add_argument("--title", help="override PR_WATCH_TRACKER_TITLE")
    tk = sub.add_parser("tracker-kind")
    tk.add_argument("--kind", required=True, help="the html-<id> kind the session published to")
    tk.add_argument("--room", required=True)
    sub.add_parser("run")
    args = ap.parse_args(argv)
    st = State(resolve_state_dir(args.state_dir))

    if args.cmd == "add":
        st.ensure()
        cfg = load_config(st)
        w = config_add(cfg, args.repo, args.author, args.me, args.reviewed)
        write_json(st.config, cfg)
        notify_runner(st)
        print(json.dumps(w))
        return 0
    if args.cmd == "remove":
        cfg = load_config(st)
        if not config_remove(cfg, args.repo):
            print(f"pr-watch: {args.repo} is not watched", file=sys.stderr)
            return 1
        write_json(st.config, cfg)
        notify_runner(st)
        print(f"removed {args.repo}")
        return 0
    if args.cmd == "list":
        print(json.dumps(load_config(st)["watches"], indent=2))
        return 0
    if args.cmd == "status":
        return cmd_status(st)
    if args.cmd == "install-mod":
        return cmd_install_mod(st, args.mods_dir)
    if args.cmd == "cleanup":
        return cmd_cleanup(st, args.force)
    if args.cmd == "config":
        return cmd_config(st, args.action, args.key, args.value)
    if args.cmd == "track":
        return cmd_track(st, args)
    if args.cmd == "tracker-kind":
        return cmd_tracker_kind(st, args.kind, args.room)
    return cmd_run(st)


if __name__ == "__main__":
    sys.exit(main())
