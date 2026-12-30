"""The managed launcher of the tmux-hosted session: `run`.

The session is one immutable generation {server pid+start, session id, session created, pane id,
pane pid, start command, nonce, title token} recorded at creation; names alone are never trusted.
Every start classifies the recorded generation: adopt when the pane's claude verifies by pid and
start and the plugin witness carries the configured session id; create only over a free root with
no verified orphan, a clear pane-key guard and a dead or absent recorded generation; unknown is the
live waiter (the 90 s deadline and the card id persist in the supervisor record across restarts);
only foreign terminal contention and a root whose layout it may never serve are the logical 75.
The stop path is `/exit` through the in-command fence, a bounded grace, `kill-session` through the
same fence, then the server's own exit. Stdlib.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from ... import (claude_model_switch, connect_bridge as cb, connect_common as cm, signin_watch, stop_report, task_io,
                 tmux_pane_keys, tmux_probe)
from ...file_lock import locked_file
from ... import claude_local_accepter as accepter, claude_local_card as card, claude_local_records as records
from . import account_remote, detector, hmac_policy, hold, inbox, quota_card, session_stop, trust
from .shape import (AUTOARM_VAR, HITL_ID_PREFIX, LAUNCHER_LOCK, LOCAL, MIN_TMUX, SESSION_NAME, SOCKET_NAME,
                    SOCKET_PATH_MAX, SUPERVISOR_LOCK)

EXIT_RETRY = 74            # retryable: the manager simply starts the launcher again
TICK_S = 2.0
PROBE_TIMEOUT_S = 10
UNKNOWN_WAIT_S = 90.0      # three throttles
CLAUDE_GRACE_S = 30.0
TYPED_S = 10.0   # how long Claude Code may take to draw what was typed
ENDING_S = 3.0
TAKE_BACK_S = 5.0   # how long a typed line of ours is tried to be taken out again
MAY_STAND = "; %s may still stand in its input box"
STOPPED, UNCLEAN = "stopped", "stopped, ended without a clean exit"
SERVER_EXIT_S = 20.0
CONSUMER_WAIT_S = 30.0
INNER_STOP_S = 150.0
TITLE_CHANGED = "title changed"
MODEL_ACCEPT_S = 20.0
SIGNIN_CHECK_S = 5.0       # how often the sign-in file's stat is looked at
ACCOUNT_SWITCH_CHECK_S = 15.0   # how often a switch to a saved account is checked for a watcher a restart ended
# The names that may be typed, Claude Code's two texts and its input-box check are the core's
# (src/claude_model_switch.py, bundled verbatim): one source for the skill and for this adapter.
MODEL_RE, MODEL_SET, MODEL_CONFIRM = claude_model_switch.MODEL_RE, claude_model_switch.MODEL_SET, claude_model_switch.MODEL_CONFIRM
composer_text, accepted_count = claude_model_switch.composer_text, claude_model_switch.accepted_count
composer_boxed, composer_typed = claude_model_switch.composer_boxed, claude_model_switch.composer_typed
MODEL_RECORD = hold.MODEL_RECORD
switched_model = hold.switched_model
wanted_model = hold.wanted_model
MODEL_BOX_WAIT_S = 8.0     # a session that is starting shows its input box within this
MODEL_PENDING = ("saved: the session cannot take /model right now (%s); it starts on %s the next time it starts")
FIELD_SEP = "|:ag2:|"
START_COMMAND_RE = re.compile(r'^"?ag2-sparrow-claude-local hold --generation=[0-9a-f]{32} --"?$')
TMUX_VERSION_RE = re.compile(r"(\d+)\.(\d+)")


def socket_path(config_dir) -> Path:
    """The job's tmux socket: in its config dir, or for an agent's own job in its short run dir."""
    return cm.run_dir(config_dir) / SOCKET_NAME


def run_dir_problem(config_dir) -> str:
    """'' once an agent's own run dir exists as this user's own 0700 dir (a single job's socket stays in its
    config dir, as before), else why not."""
    path = cm.run_dir(config_dir)
    if path == Path(config_dir):
        return ""
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(path)
    except OSError as e:
        return "the socket dir %s cannot be made (%s)" % (path, e.strerror or e)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        return "the socket dir %s is not this user's own 0700 dir; remove it by hand" % path
    return ""


def remove_run_dir(config_dir) -> str:
    """After uninstall: an agent's own run dir, once it holds only its socket and that socket's pane-keys guard
    with nothing but its mutex (a pending send or an uncertain fence keeps it)."""
    path = cm.run_dir(config_dir)
    if path == Path(config_dir):
        return ""
    guard = SOCKET_NAME + ".pane-keys-lock"

    def ours(e) -> bool:
        if e.name == SOCKET_NAME:
            return not e.is_dir(follow_symlinks=False)
        if e.name == guard:
            return e.is_symlink() and os.path.realpath(os.path.dirname(os.readlink(e.path)) or path) == \
                os.path.realpath(path)
        if e.name.startswith(guard + ".") and e.is_dir(follow_symlinks=False):
            return sorted(os.listdir(e.path)) in ([], ["mutex"])
        return False
    line = cm.remove_if_only(path, ours)
    if line.startswith("removed: "):
        cm.remove_empty_parent(path)
    return line


def socket_problem(config_dir) -> str:
    path = str(socket_path(config_dir))
    if len(path.encode("utf-8")) > SOCKET_PATH_MAX:
        return "the tmux socket path %s is %d bytes, over the %d the platform allows; use a shorter config dir" % (
            path, len(path.encode("utf-8")), SOCKET_PATH_MAX)
    return ""


# The desktop app's bundled engine, then the usual package-manager dirs: a manager's PATH has neither.
APP_TMUX_DIR = ("Library", "Application Support", "space.ag2.app", "engine", "bin")
TMUX_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def tmux_candidates(recorded: str = "", environ=None) -> list:
    """The absolute tmux executables there are, in lookup order: the recorded one, PATH's, the desktop
    app's bundled engine/bin, then TMUX_DIRS. A link is kept as named, so an upgrade behind it still holds."""
    env = os.environ if environ is None else environ
    on_path = shutil.which("tmux", path=env.get("PATH", ""))
    home = env.get("HOME") or os.path.expanduser("~")
    out, app = [], os.path.join(home, *APP_TMUX_DIR, "tmux")
    for cand in (recorded, on_path, app, *(os.path.join(d, "tmux") for d in TMUX_DIRS)):
        if cand and os.path.isabs(cand) and _executable(cand) and cand not in out:
            out.append(cand)
    return out


def tmux_version(tmux: str, run=subprocess.run) -> "tuple[int, int] | None":
    """The version `tmux -V` reports, None when it does not run or reports none; a timeout raises."""
    try:
        r = run([tmux, "-u", "-V"], capture_output=True, text=True, timeout=cm.RUN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    m = TMUX_VERSION_RE.search((r.stdout or "") + (r.stderr or "")) if r.returncode == 0 else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def tmux_check(tmux: str, run=subprocess.run) -> "tuple[tuple[int, int] | None, str]":
    """(version, '') when `tmux` is MIN_TMUX or newer, else (version or None, why): a timeout, no answer
    and too old are each their own line."""
    try:
        found = tmux_version(tmux, run)
    except subprocess.TimeoutExpired:
        return None, "%s -V did not answer within %d s; check that tmux runs, or pass --tmux <path>" % (
            tmux, cm.RUN_TIMEOUT_S)
    if found is None:
        return None, "%s: tmux -V did not answer with a version; install tmux %d.%d or newer" % ((tmux,) + MIN_TMUX)
    if found < MIN_TMUX:
        return found, "tmux %d.%d is older than the %d.%d this adapter needs (new-session -e): %s" % (
            found + MIN_TMUX + (tmux,))
    return found, ""


def tmux_problem(tmux: str, run=subprocess.run) -> str:
    return tmux_check(tmux, run)[1]


def resolve_tmux(explicit: str = "", recorded: str = "", environ=None, run=subprocess.run) -> "tuple[str, str]":
    """(the absolute tmux to record, '') or ('', why): `explicit` (--tmux) alone when given, else the first
    of tmux_candidates that is MIN_TMUX or newer; the first refusal is the one said."""
    if explicit:
        found = os.path.abspath(os.path.expanduser(explicit)) if os.sep in explicit else \
            shutil.which(explicit, path=(os.environ if environ is None else environ).get("PATH", ""))
        if not found or not _executable(found):
            return "", "--tmux %s is not an executable file" % explicit
        candidates = [os.path.abspath(found)]
    else:
        candidates = tmux_candidates(recorded, environ)
    if not candidates:
        where = ", ".join((os.path.join("~", *APP_TMUX_DIR),) + TMUX_DIRS)
        return "", "tmux was not found on PATH or in %s; install tmux %d.%d or newer, or pass --tmux <path>" % (
            (where,) + MIN_TMUX)
    first = ""
    for cand in candidates:
        problem = tmux_problem(cand, run)
        if not problem:
            return cand, ""
        first = first or problem
    return "", first


def job_of(config_dir) -> cm.Shape:
    """The job whose config dir is `config_dir`: an agent's own under the agents dir, else the fixed one."""
    d = Path(config_dir)
    return cm.for_key(LOCAL, d.name) if d.parent.name == cm.AGENTS_DIR else LOCAL


def configured_tmux(cfg: dict, environ=None, job: "cm.Shape | None" = None) -> "tuple[str, str]":
    """(the tmux the config records, '') with no lookup; a config from before TMUX gets the first
    candidate there is (never a bare name), or ('', why) to reinstall `job`."""
    install = cm.job_command(job or LOCAL, "install")
    recorded = cfg.get("TMUX") or ""
    if recorded:
        return (recorded, "") if os.path.isabs(recorded) else ("", "the config records a relative TMUX %r; run %s"
                                                                    % (recorded, install))
    found = tmux_candidates("", environ)
    return (found[0], "") if found else ("", "the config records no TMUX and no tmux was found; run %s" % install)


# Claude Code's usage-limit menu, whole and at the foot of the pane: its question, its option rows in order
# (the first is the wait, one is selected) and its key hint. One line that reads like an option is not it.
_MENU_HEAD = re.compile(r"^\s*What do you want to do\?\s*$")
_MENU_ROW = re.compile(r"^\s*(?P<sel>[\u276f>])?\s*(?P<n>\d+)\.\s+(?P<text>\S.*)$")
_MENU_WAIT = re.compile(r"^(?:stop and )?wait for (?:the |your )?(?:[\w-]+ )?limit to reset\b", re.I)
_MENU_FOOT = re.compile(r"\bEsc to cancel\b", re.I)
LIMIT_MENU_LINES = 12


def limit_menu(pane) -> bool:
    """Whether the pane ends in the usage-limit menu, the dialog no turn gets past."""
    lines = [ln for ln in (pane or "").splitlines() if ln.strip()][-LIMIT_MENU_LINES:]
    if len(lines) < 4 or not _MENU_FOOT.search(lines[-1]):
        return False
    at, rows = len(lines) - 2, []
    while at >= 0:
        row = _MENU_ROW.match(lines[at])
        if not row:
            break
        rows.insert(0, row)
        at -= 1
    if at < 0 or not _MENU_HEAD.match(lines[at]) or len(rows) < 2:
        return False
    return ([int(r.group("n")) for r in rows] == list(range(1, len(rows) + 1))
            and sum(1 for r in rows if r.group("sel")) == 1 and bool(_MENU_WAIT.match(rows[0].group("text"))))


class Tmux:
    """The adapter's own server on its own socket; every probe bounded, every outcome explicit."""

    def __init__(self, sock, tmux, run=subprocess.run):
        self.sock, self.tmux, self._run = str(sock), tmux, run

    def run(self, *args, timeout=PROBE_TIMEOUT_S, env=None):
        try:
            return self._run([self.tmux, "-u", "-S", self.sock, *args], capture_output=True, text=True, timeout=timeout,
                             env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None

    def has_session(self, name=SESSION_NAME):
        return tmux_probe.has_session(self.sock, name, timeout=PROBE_TIMEOUT_S, tmux=self.tmux)

    def pane_fields(self, pane_id) -> "dict | None":
        # A printable separator no locale escapes; the title, the one free-text field, comes last.
        r = self.run("display-message", "-p", "-t", pane_id, FIELD_SEP.join(
            ("#{pane_id}", "#{pane_pid}", "#{session_id}", "#{session_created}", "#{pid}", "#{pane_start_command}",
             "#{pane_title}")))
        if r is None or r.returncode != 0:
            return None
        parts = (r.stdout or "").rstrip("\n").split(FIELD_SEP, 6)
        if len(parts) != 7:
            return None
        try:
            return {"pane_id": parts[0], "pane_pid": int(parts[1]), "session_id": parts[2],
                    "session_created": int(parts[3]), "server_pid": int(parts[4]), "start_command": parts[5],
                    "title": parts[6]}
        except ValueError:
            return None

    def capture(self, pane_id, styled=False) -> "str | None":
        r = self.run("capture-pane", "-p", *(("-e",) if styled else ()), "-t", pane_id, "-S", "-50")
        return r.stdout if r is not None and r.returncode == 0 else None


def server_env(cfg: dict, environ=None) -> dict:
    """What the clean server starts with under env -i: PATH (the console script's dir first), HOME,
    TERM, USER and the allowlist; never the host's SUTANDO_* or any credential."""
    base = os.environ if environ is None else environ
    env = {k: base[k] for k in LOCAL.env_keep if base.get(k)}
    script = cm.console_script(LOCAL)
    env["PATH"] = ":".join([p for p in ([os.path.dirname(script)] if script else []) + (env.get("PATH") or "/usr/bin:/bin").split(":") if p])
    env.setdefault("TERM", "xterm-256color")
    # The server renders the pane in its own locale: without UTF-8, Claude's UI draws as '_'.
    env["LC_CTYPE"] = "en_US.UTF-8"
    return env


def session_env(cfg: dict, config_dir, root) -> dict:
    """The session environment set at creation with -e: what hold and the Mod read."""
    env = {hold.ENV_ROOT: str(root), hold.ENV_CONFIG_DIR: str(config_dir), hold.ENV_SESSION_ID: cfg["SESSION_ID"],
           hold.ENV_HITL_STORE: cfg.get("HITL_STORE", ""), AUTOARM_VAR: "1"}
    for key, var in (("CLAUDE_CONFIG_DIR", "CLAUDE_CONFIG_DIR"), ("HMAC_KEY_FILE", "AG2_HMAC_KEY_FILE")):
        if cfg.get(key):
            env[var] = cfg[key]
    # Only for a plugin older than `inbox envelope`, which read this bit itself: the current Mod asks the verb.
    if hmac_policy.mode(cfg) == hmac_policy.STRICT:
        env["AG2_HMAC_STRICT"] = "1"
    return env


def create_session(tm: Tmux, cfg: dict, config_dir, root, nonce: str, environ=None, run=subprocess.run) -> "tuple[dict | None, str]":
    """new-session under env -i, -f /dev/null, the session environment in one step, the exact pane
    command; then update-environment cleared and the start command read back against the fixed
    alphabet. (generation, '') or (None, why)."""
    command = hold.pane_command(LOCAL.command, nonce)
    argv = ["env", "-i", *["%s=%s" % kv for kv in server_env(cfg, environ).items()], tm.tmux, "-u", "-S", tm.sock,
            "-f", "/dev/null", "new-session", "-d", "-s", SESSION_NAME, "-x", "200", "-y", "50", "-c", str(root)]
    for k, v in session_env(cfg, config_dir, root).items():
        argv += ["-e", "%s=%s" % (k, v)]
    argv += ["--", command]
    try:
        r = run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return None, "tmux new-session did not run (%s)" % e
    if r.returncode != 0:
        return None, "tmux new-session failed: %s" % cm._why(r)
    tm.run("set-option", "-g", "update-environment", "")
    fields = tm.pane_fields("=%s:0.0" % SESSION_NAME)
    if fields is None:
        return None, "the new session's pane could not be read back"
    if not START_COMMAND_RE.match(fields["start_command"]) or nonce not in fields["start_command"]:
        tm.run("kill-session", "-t", "=%s" % SESSION_NAME)
        return None, "the pane's start command is not the fixed command (%r); session refused" % fields["start_command"]
    start = task_io.start_time(fields["server_pid"])
    if not start:
        return None, "the server's start time is unreadable"
    return {"server_pid": fields["server_pid"], "server_start": start, "session_id": fields["session_id"],
            "session_created": fields["session_created"], "pane_id": fields["pane_id"], "pane_pid": fields["pane_pid"],
            "start_command": fields["start_command"], "nonce": nonce}, ""


def await_consumer(tm: Tmux, root, pane_id, wait_s=CONSUMER_WAIT_S, sleep=time.sleep) -> "tuple[dict | None, str | None]":
    """The holder record's live consumer and the pane title hold set, within the bound."""
    deadline = time.monotonic() + wait_s
    while True:
        consumer = task_io.holder_consumer(root)
        if consumer and consumer.get("live") is True:
            fields = tm.pane_fields(pane_id)
            title = fields["title"] if fields else ""
            if hold.TITLE_RE.match(title):
                return {"pid": consumer["pid"], "start": consumer["start"]}, title
        if time.monotonic() >= deadline:
            return None, None
        sleep(0.2)


def tuple_matches(fields: dict, gen: dict) -> bool:
    return all(fields.get(k) == gen.get(k) for k in ("pane_id", "pane_pid", "session_id", "session_created",
                                                       "server_pid", "start_command"))


def classify(tm: Tmux, rec: dict, cfg: dict, root, created=None) -> "tuple[str, str]":
    """adopt | create | unknown | foreign, with the check that decided it. `created` is the nonce of
    the generation this very launcher made: its witness is waived until the Mod writes one."""
    gen, present = rec.get("generation"), tm.has_session()
    occupancy = task_io.occupancy(root)
    if occupancy == "held":
        holder = task_io.lock_holder(root)
        if holder.get("adapter") != LOCAL.name or holder.get("install_id") != task_io.install_id():
            return "foreign", "%s is held by %s (install %s)" % (root, holder.get("adapter") or "an unreadable record",
                                                                  holder.get("install_id") or "?")
    if present is None:
        return "unknown", "tmux did not answer on %s" % tm.sock
    if gen is None:
        if present:
            return "unknown", "a session answers %s that this launcher did not create and record" % tm.sock
        return ("create", "") if occupancy == "free" else ("unknown", "root %s without a recorded generation" % occupancy)
    if not present:
        if occupancy == "free":
            return "create", "the recorded generation is gone"
        return "unknown", "the recorded session is gone but the root reads %s" % occupancy
    fields = tm.pane_fields(gen["pane_id"])
    if fields is None or not tuple_matches(fields, gen):
        return "unknown", "the session answers but the recorded tuple does not match it"
    if task_io.verify_lineage(gen["server_pid"], gen["server_start"]) is not True:
        return "unknown", "the recorded server does not verify by pid and start"
    consumer = task_io.holder_consumer(root)
    if not consumer or consumer.get("live") is not True or (rec.get("consumer") and
                                                           {"pid": consumer["pid"], "start": consumer["start"]} != rec["consumer"]):
        return "unknown", "the pane's claude does not verify by pid and start"
    if rec.get("title_token") and fields["title"] != rec["title_token"]:
        return "unknown", "%s: the pane title %r is not the recorded token; fenced actions are withheld" % (
            TITLE_CHANGED, fields["title"])
    try:
        plugin = records.load_plugin(root)
    except records.RecordError as e:
        return "unknown", "the plugin record is unreadable (%s)" % e
    # The Mod's witness counts only for this generation's consumer; an older one reads absent.
    witness = plugin.get("session_id") if plugin.get("generation") == rec.get("consumer") else None
    if witness != cfg["SESSION_ID"] and not (witness is None and created and gen.get("nonce") == created):
        return "unknown", "plugin witness: session id %s, configured %s" % (witness or "absent", cfg["SESSION_ID"])
    return "adopt", ""


class Launcher:
    def __init__(self, cfg: dict, config_dir, *, log=None, run=subprocess.run, sleep=time.sleep, clock=time.time,
                 environ=None, tmux=None):
        self.cfg, self.config_dir, self.root = cfg, Path(config_dir), cm.work_root(cfg)
        self.log = log or (lambda line: print("claude-local: %s" % line, file=sys.stderr, flush=True))
        self.run, self.sleep, self.clock, self.environ = run, sleep, clock, environ
        self.job = job_of(config_dir)
        found, self.tmux_missing = (tmux, "") if tmux else configured_tmux(cfg, environ, self.job)
        self.tm = Tmux(socket_path(config_dir), tmux=found, run=run)
        self.state = cm.stop_state()
        self.observation: dict = {}
        self.quota_said = ""
        self.stop_report = stop_report.StopReport(cb.bridge_state(cfg), lambda *parts: self.log(" ".join(map(str, parts))),
                                                  now=clock)
        self.created: "str | None" = None
        self.adopted = False
        self.refused = ""
        self.store_root = Path(cfg["HITL_STORE"]) if cfg.get("HITL_STORE") else None
        self.supervisor_lock = self.config_dir / SUPERVISOR_LOCK
        self.opaque = card.opaque_install(task_io.install_id(), self.root)
        # The account the pane's claude started with is recorded (as a fingerprint, with that consumer) in
        # the supervisor record; another one in `.claude.json` restarts the session once its turn ends.
        home = (os.environ if environ is None else environ).get("HOME", "")
        conf = trust.config_file(cfg.get("CLAUDE_CONFIG_DIR", ""), home=home)
        # The desktop's switch may change only the Keychain item, so its marker in the config dir counts too.
        marker_dir = signin_watch.claude_config_dir(cfg.get("CLAUDE_CONFIG_DIR", ""), home)
        self.signin = signin_watch.SigninWatch([conf, os.path.join(marker_dir, signin_watch.MARKER)],
                                               lambda: signin_watch.claude_identity(conf, marker_dir))
        self.signin_next, self.signin_waiting = 0.0, False

    # ── the record, always under the supervisor lock ─────────────────────────

    def _with_record(self, mutate):
        with records.flocked(self.supervisor_lock):
            return self._mutate_held(mutate)

    def _mutate_held(self, mutate):
        """Only with the supervisor lock already held (a second flock in this process would block)."""
        rec = records.load_supervisor(self.root)
        out = mutate(rec)
        if out is not None:
            records.save_supervisor(self.root, out)
        return out if out is not None else rec

    def record(self) -> dict:
        return self._with_record(lambda rec: None)

    def attach_command(self) -> str:
        """What the card shows: the adapter's own command naming this job, never a host path."""
        return cm.job_command(self.job, "attach", no_path=True)

    # ── create / adopt ───────────────────────────────────────────────────────

    def create(self, rec: dict) -> "tuple[bool, str]":
        fence = tmux_pane_keys.fence_status(self.tm.sock)
        if fence != "clear":
            return False, "the pane-key guard on %s is %s; creation is fenced until it is recovered" % (self.tm.sock, fence)
        consumer = task_io.holder_consumer(self.root)
        if consumer and consumer.get("live") is not False:
            return False, "a recorded claude consumer still verifies or is unobserved; no second session"
        gen = rec.get("generation")
        if gen and task_io.verify_lineage(gen["server_pid"], gen["server_start"]) is not False:
            return False, "the recorded server is not proven gone"
        problem = inbox.prepare_root(self.root)     # the format marker first: the record lives in state/
        if problem:
            self.refused = "" if inbox.retryable(problem) else problem
            return False, problem
        agent_id = self.cfg.get("AGENT_ID") or None
        problem = records.agent_problem(self.root, agent_id or "")
        if problem:
            self.refused = problem
            return False, problem
        problem = trust.record(self.cfg.get("CLAUDE_CONFIG_DIR", ""), os.path.join(self.root, "tasks"),
                               home=(os.environ if self.environ is None else self.environ).get("HOME", ""))
        if problem:
            return False, problem
        rec = self.retire_card()
        self.new_quota_incident()
        nonce = os.urandom(16).hex()
        generation, problem = create_session(self.tm, self.cfg, self.config_dir, self.root, nonce, self.environ, self.run)
        if generation is None:
            return False, problem
        self.created, self.adopted = nonce, False
        self._with_record(lambda r: dict(r, generation=generation, consumer=None, title_token=None, title_changed=None,
                                         incident=None, agent_id=r.get("agent_id") or agent_id,
                                         stall=None, deadline=None, effect=None, install_id=self.opaque,
                                         launcher=task_io.process_identity()))
        consumer, title = await_consumer(self.tm, self.root, generation["pane_id"], sleep=self.sleep)
        if consumer is None:
            return False, "no consumer attached within %d s of the session's start" % CONSUMER_WAIT_S
        self._with_record(lambda r: dict(r, consumer=consumer, title_token=title, signin=self.signin_mark(consumer)))
        self.log("created session %s (pane %s, claude pid %d)" % (generation["session_id"], generation["pane_id"], consumer["pid"]))
        return True, ""

    # ── the detector and the card ────────────────────────────────────────────

    def observe(self, rec: dict) -> dict:
        gen = rec.get("generation")
        text = self.tm.capture(gen["pane_id"]) if gen else None
        if text is None:
            return rec
        waiting = trust.dialog(text)
        if waiting != self.observation.get("dialog", None):
            self.log("the session waits at Claude Code's %s dialog; answer it in the pane (%s)" % (waiting, self.attach_command())
                     if waiting else "the session is past its startup dialog")
        try:
            plugin = records.load_plugin(self.root)
        except records.RecordError:
            plugin = records.empty_plugin()     # a torn record still lets the alarm through
        # An entry an earlier session left in the Mod's record is not a turn: it must not read as a stall.
        plugin = dict(plugin, inflight=inbox.live_inflight(self.root, plugin.get("inflight")),
                      stuck=inbox.unresolved_stuck(self.root, plugin.get("stuck")),
                      progress_unwritable=records.read_progress_alarm(self.config_dir))
        session = str((gen or {}).get("nonce") or "")
        # A task's own words on the pane ("... hit its usage limit ...") are not a banner, and no stall.
        self.observation = detector.derive(self.observation, text, plugin, self.clock(),
                                           own=quota_card.own_ui(self.root, text))
        self.quota(text, session)
        self.report_stop(text, session)
        self.account_switches()
        stall = self.observation["stall"]
        if (rec.get("stall") or None) != stall:
            if rec.get("stall"):
                self.log("progress: the stall %s" % ("cleared" if stall is None else "changed"))
            return self.clear_card(stall, plugin.get("session_id"))
        return rec

    def new_quota_incident(self) -> None:
        """A session being created (an account switch restarts it) may be on an account at its limit too."""
        try:
            quota_card.new_session(self.root, self.cfg)
        except Exception as e:  # noqa: BLE001 - advisory
            self.log("quota: new session not recorded (%s: %s)" % (type(e).__name__, str(e)[:120]))

    def quota(self, text: str, session: str = "") -> None:
        """The usage-limit banner or Claude Code's limit menu on the pane: the owner is told, with the account
        card, once per limit and on each of their messages left unanswered (quota_card).
        A notice that cannot be sent never stops the supervisor."""
        try:
            done = quota_card.notice(self.root, self.cfg, detector.abnormal_names(text), text,
                                     lambda *parts: self.log(" ".join(str(p) for p in parts)), now=self.clock,
                                     session=session)
        except Exception as e:  # noqa: BLE001 - advisory
            done = "quota-failed (%s: %s)" % (type(e).__name__, str(e)[:120])
        if done and done != self.quota_said:
            self.log("quota: %s" % done)
        self.quota_said = done or self.quota_said

    def report_stop(self, text: str, session: str) -> None:
        """Why the session cannot answer now, or that it can, for the bridge's heartbeat (stop_report)."""
        if not self.stop_report.due():
            return
        try:
            seen = self.observation
            # Words on an idle pane are session_stop's to weigh; a dialog, a held turn or an unread record is stuck.
            stuck = seen.get("dialog") or seen.get("stall") and (seen.get("task") or not seen.get("abnormal"))
            session_stop.look(self.root, self.stop_report, quota_card.own_ui(self.root, text), self.clock(), session,
                              stuck=bool(stuck))
        except Exception as e:  # noqa: BLE001 - advisory
            self.log("stop not reported (%s: %s)" % (type(e).__name__, str(e)[:120]))

    def account_switches(self) -> None:
        """A switch to a saved account still being watched for whose watcher a restart ended gets a new one
        (account_remote.recover), checked every ACCOUNT_SWITCH_CHECK_S. Never stops the supervisor."""
        now = self.clock()
        if now < getattr(self, "account_switch_next", 0.0):
            return
        self.account_switch_next = now + ACCOUNT_SWITCH_CHECK_S
        try:
            if account_remote.recover(self.root):
                self.log("account switch: its watcher restarted")
        except Exception as e:  # noqa: BLE001 - advisory
            self.log("account switch: not recovered (%s: %s)" % (type(e).__name__, str(e)[:120]))

    def raise_card(self, rec: dict, kind: str, failed_check: str) -> dict:
        """One card per incident; the id lives in the supervisor record so a restart resumes it."""
        if rec.get("hitl") or self.store_root is None:
            return rec
        stall = rec.get("stall") or {"reason": failed_check, "since": self.clock(), "frame_hash": "", "task": None,
                                     "checks": failed_check, "lines": []}
        incident = card.new_id(records.stall_token(stall) or failed_check)[len(HITL_ID_PREFIX):]
        store, mgr = card.manager(self.store_root)
        gen = rec.get("generation")
        tail = (self.tm.capture(gen["pane_id"]) or "").splitlines() if gen else []
        req = card.build(kind, incident=incident, install_id=self.opaque, room="", stall=stall,
                         tail=tail or stall.get("lines") or [], attach_cmd=self.attach_command(), failed_check=failed_check)
        created = mgr.create(req)
        self.log("card %s raised: %s (%s)" % (created.id, kind, failed_check))
        return self._with_record(lambda r: dict(r, stall=stall, incident=incident,
                                                hitl={"id": created.id, "store_root": str(self.store_root)}))

    def clear_card(self, stall, observed=None) -> dict:
        """The new stall evidence, under the accepter's lock order: a still-pending card is cancelled
        and unpointed; one already accepted keeps its recorded phase (progress after it loses)."""
        def mutate(r):
            r = dict(r, stall=stall, observed_session_id=observed)
            pointer = r.get("hitl")
            if pointer and self.store_root is not None:
                req = store.load(pointer["id"])
                if req is None or req.status == "pending":
                    if req is not None:
                        mgr.cancel(req.id)
                    r.update(hitl=None, incident=None)
            return r
        if self.store_root is None:
            return self._with_record(lambda r: dict(r, stall=stall, observed_session_id=observed))
        store, mgr = card.manager(self.store_root)
        with accepter.locks(self.root, self.supervisor_lock, store):
            return self._mutate_held(mutate)

    def retire_card(self) -> dict:
        """Before a new generation: the old one's card never acts on it. A pending card is cancelled;
        an accepted stop records that the session was already gone; a rearm's successor is cancelled."""
        pointer = self.record().get("hitl")
        if not pointer or self.store_root is None:
            return self.record()
        store, mgr = card.manager(self.store_root)
        with accepter.locks(self.root, self.supervisor_lock, store):
            req = store.load(pointer["id"])
            sub = card.local(req) if req is not None else {}
            if req is not None and req.status == "pending":
                mgr.cancel(req.id)
            elif req is not None and req.status == "in_progress" and sub.get("effect_phase") == card.PHASE_STOPPING \
                    and not sub.get("effect_evidence"):
                sub["effect_evidence"] = {"phase": card.PHASE_STOPPING, "hitl_id": req.id, "at": self.clock(),
                                          "outcome": "the session was gone before the stop"}
                req.subject = dict(req.subject, **{card.SUBJECT: sub})
                store.save(req, store.projection(req.id))
                mgr.resolve(req.id)
            elif req is not None and sub.get("effect_phase") == card.PHASE_REARMING and sub.get("saga_key"):
                try:
                    mgr.cancel(card.reconcile_rearm(store, mgr, req, now=self.clock()))
                except ValueError as e:
                    self.log("retiring the old card: %s" % e)
            return self._mutate_held(lambda r: dict(r, hitl=None, incident=None, stall=None, deadline=None))

    # ── effects: what an accepted action does, executed here only ────────────

    def apply_effects(self, rec: dict) -> dict:
        """Execute an accepted action once: the recorded phase is read (and a commit-unknown record
        made durable) under the three locks; the stop runs outside them; its evidence is recorded
        under them again, so a restart never stops twice."""
        pointer = rec.get("hitl")
        if not pointer or self.store_root is None:
            return rec
        store, mgr = card.manager(self.store_root)
        with accepter.locks(self.root, self.supervisor_lock, store):
            req = store.load(pointer["id"])
            if req is None:
                return rec
            if req.status == "in_progress":
                accepter.reconcile_unconfirmed(store, mgr, req)
            sub = card.local(req)
            phase = sub.get("effect_phase")
            if phase == card.PHASE_REARMING and sub.get("saga_key"):
                try:
                    sid = card.reconcile_rearm(store, mgr, req, now=self.clock())
                except ValueError as e:
                    self.log("keep waiting refused: %s" % e)      # fail closed: nothing created, pointer kept
                    return rec
                self.log("keep waiting: successor %s" % sid)
                return self._mutate_held(lambda r: dict(r, hitl={"id": sid, "store_root": str(self.store_root)},
                                                        deadline=self.clock() + UNKNOWN_WAIT_S))
            if req.status != "in_progress" or phase != card.PHASE_STOPPING or sub.get("effect_evidence"):
                return rec
        outcome = self.stop_session(rec, "the owner confirmed the stop")
        evidence = {"phase": card.PHASE_STOPPING, "hitl_id": req.id, "outcome": outcome, "at": self.clock()}
        with accepter.locks(self.root, self.supervisor_lock, store):
            req = store.load(pointer["id"])
            sub = card.local(req)
            sub["effect_evidence"] = evidence
            req.subject = dict(req.subject, **{card.SUBJECT: sub})
            store.save(req, store.projection(req.id))
            mgr.resolve(req.id)
            stopped = outcome in (STOPPED, UNCLEAN)
            return self._mutate_held(lambda r: dict(r, effect=evidence, hitl=None, incident=None, stall=None,
                                                    deadline=None, generation=None if stopped else r.get("generation")))

    # ── the stop path ────────────────────────────────────────────────────────

    def fenced(self, gen: dict, title: str, action: str) -> int:
        pred = tmux_pane_keys.predicate(gen["nonce"], gen["pane_pid"], gen["session_id"], gen["session_created"],
                                        title_token=title or None)
        argv = tmux_pane_keys.fence_argv(self.tm.sock, gen["pane_id"], pred, action, tmux=self.tm.tmux)
        try:
            r = self.run(argv, capture_output=True, text=True, timeout=tmux_pane_keys.TIMEOUT_S + 5)
        except (OSError, subprocess.SubprocessError):
            return tmux_pane_keys.UNCERTAIN
        return r.returncode

    def stop_session(self, rec: dict, why: str) -> str:
        """/exit through the fence, CLAUDE_GRACE_S for the consumer to be gone, kill-session through
        the fence, the server's own exit; every refusal is one line and the session stays. While a person
        types there, or left text unsent, /exit is left out: it would send their draft, and a stop does not wait for them."""
        gen, title = rec.get("generation"), rec.get("title_token") or ""
        if not gen:
            return "nothing to stop"
        started = self.clock()
        self.log("stopping (%s): /exit to pane %s" % (why, gen["pane_id"]))
        # A viewer's scroll can leave the pane in copy mode, where /exit would be swallowed: leave it first.
        pane, rc, typed, went = tmux_pane_keys.tmux_quote(gen["pane_id"]), 0, False, False
        # Into an open dialog the letters would go as keys, and a session still starting has no box yet.
        if self.box_is_empty(gen):
            rc = self.fenced(gen, title, "copy-mode -q -t %s ; send-keys -t %s /exit" % (pane, pane))
            typed = rc not in (tmux_pane_keys.WITHHELD, tmux_pane_keys.BUSY)
            if rc == 0 and self.holds_typed(gen, "/exit"):
                rc = self.fenced(gen, title, "send-keys -t %s Enter" % pane)
                went = rc == 0
        person = rc == tmux_pane_keys.BUSY and tmux_pane_keys.person_typing(
            self.tm.sock, ["--tmux", str(self.tm.tmux), "-t", gen["pane_id"]])
        if person:
            self.log("a person is typing in pane %s, or left text unsent there: ending the session without /exit" % gen["pane_id"])
        elif rc != 0:
            refused = self.unsent(gen, title, rc, "/exit")
            left = self.take_back(gen, title, "/exit") if refused and typed else ""    # the session goes on
            return refused + left if refused else self.stopped(started)
        elif not went:
            self.log("pane %s shows no empty input box, or /exit did not show in it: ending the session without /exit" % gen["pane_id"])
        deadline = time.monotonic() + (CLAUDE_GRACE_S if went else 0)
        ending = False
        while self.tm.has_session() is not False and time.monotonic() < deadline:
            consumer = task_io.holder_consumer(self.root)
            if not ending and not (consumer and consumer.get("live") is not False):
                ending, deadline = True, min(deadline, time.monotonic() + ENDING_S)
            self.sleep(0.5)
        clean = went and self.tm.has_session() is False      # what kill-session ends was still running
        rc = self.fenced(gen, title, "kill-session -t %s" % tmux_pane_keys.tmux_quote(gen["session_id"]))
        if rc != 0:
            return self.unsent(gen, title, rc, "kill-session") or self.stopped(started, clean=clean)
        deadline = time.monotonic() + SERVER_EXIT_S
        while self.tm.has_session() is True and time.monotonic() < deadline:
            self.sleep(0.5)
        if self.tm.has_session() is True:
            return "kill-session sent but the session still answers after %d s" % SERVER_EXIT_S
        return self.stopped(started, clean=clean)

    def box_is_empty(self, gen: dict) -> bool:
        """An empty input box stands in its frame: only there does typed text become a line."""
        styled = self.tm.capture(gen["pane_id"], styled=True)
        return composer_text(styled) == "" and composer_boxed(styled) and composer_typed(styled) == ""

    def take_back(self, gen: dict, title: str, line: str) -> str:
        """Take our own typed `line`, or the beginning of it, out of the input box again: "" once nothing of it
        is seen there, else the words that say it may still stand there. Anybody's further text stays."""
        deadline = time.monotonic() + TAKE_BACK_S
        while True:
            held = composer_text(self.tm.capture(gen["pane_id"], styled=True)) or ""
            if not held or not line.startswith(held):
                return "" if line not in held else MAY_STAND % line
            self.send_keys(gen, title, *["BSpace"] * len(held))
            if time.monotonic() >= deadline or self.tm.has_session() is False:
                return MAY_STAND % line
            self.sleep(0.25)

    def holds_typed(self, gen: dict, line: str) -> bool:
        """The input box shows exactly `line` within TYPED_S. An Enter behind text that the screen
        swallowed would run the grey suggestion Claude Code may show in the empty box."""
        deadline = None
        while True:
            styled = self.tm.capture(gen["pane_id"], styled=True)
            if composer_text(styled) == line and composer_boxed(styled):
                return True
            now = time.monotonic()
            deadline = now + TYPED_S if deadline is None else deadline
            if now >= deadline or self.tm.has_session() is False:
                return False
            self.sleep(0.25)

    def switch_model(self, rec: dict, model: str, confirm=False, wait_s=MODEL_ACCEPT_S,
                     pend=False) -> "tuple[bool, str]":
        """`/model <model>` through the fence, then (switched, one line): switched only when the pane
        shows a NEW "Set model to" line naming this model. A warm session asks first; that dialog is
        answered once with `confirm`, else cancelled. Nothing is sent to a session whose tuple changed,
        nor to one whose input box holds a draft or cannot be read: Enter would send the draft. With `pend`
        (the settings page), a session that is not there or shows no input box (a dialog, the limit menu, a
        start or a stop under way) keeps the pick for its next start instead of refusing it."""
        if not MODEL_RE.match(model or ""):
            return False, "refused: %r is not a model alias or a claude-* id; nothing sent" % model
        # One switch at a time per agent: two would read each other's lines as their own.
        with locked_file(Path(self.root).joinpath(*hold.MODEL_LOCK)):
            return self._switch_model(rec, model, confirm, wait_s, pend)

    def pend_model(self, model: str, why: str, refusal: str) -> "tuple[bool, str]":
        """Keep the pick for the session's next start (hold.settle_wanted); the refusal when it cannot be saved."""
        record = {"model": switched_model(self.root), "wanted": model, "at": self.clock()}
        try:
            hold.write_model_record(self.root, {k: v for k, v in record.items() if v})
        except OSError:
            return False, refusal
        self.log("model: %s kept for the next start (%s)" % (model, why))
        return False, MODEL_PENDING % (why, model)

    def _switch_model(self, rec: dict, model: str, confirm, wait_s, pend=False) -> "tuple[bool, str]":
        gen, title = rec.get("generation"), rec.get("title_token") or ""
        if not gen or self.tm.has_session() is not True:
            refusal = "no running session to switch; nothing sent"
            return self.pend_model(model, "no session is running", refusal) if pend else (False, refusal)
        styled = self.tm.capture(gen["pane_id"], styled=True)
        draft = composer_text(styled)
        deadline = time.monotonic() + (MODEL_BOX_WAIT_S if pend else 0)
        while (draft is None or not composer_boxed(styled)) and time.monotonic() < deadline:
            self.sleep(0.5)
            styled = self.tm.capture(gen["pane_id"], styled=True)
            draft = composer_text(styled)
        # An empty reading counts only inside the box's frame: a bare prompt row may be a cut box.
        if draft is None or not composer_boxed(styled):
            refusal = ("refused: the session does not show its whole input box, so the box cannot be read; "
                       "nothing sent")
            return self.pend_model(model, "it shows no input box", refusal) if pend else (False, refusal)
        # The whole-box reading takes hint wording for a hint; only its styling shows it is one.
        if draft or composer_typed(styled) != "":
            return False, "refused: the session's input box holds unsent text; nothing sent"
        shown = self.tm.capture(gen["pane_id"]) or ""
        before, other, asked = accepted_count(model, shown), shown.count(MODEL_SET), shown.count(MODEL_CONFIRM)
        # The CLI's own settings file, for a [1m] switch answered without a context size (claude_model_switch.settled).
        settings = os.path.join(self.cfg["CLAUDE_CONFIG_DIR"], "settings.json") if self.cfg.get("CLAUDE_CONFIG_DIR") else ""
        base = claude_model_switch.baseline(model, shown, settings)

        def keys(*names):
            pred = tmux_pane_keys.predicate(gen["nonce"], gen["pane_pid"], gen["session_id"], gen["session_created"],
                                            title_token=title or None)
            argv = tmux_pane_keys.fence_keys_argv(self.tm.sock, gen["pane_id"], pred, *names, tmux=self.tm.tmux)
            try:
                return self.run(argv, capture_output=True, text=True, timeout=tmux_pane_keys.TIMEOUT_S + 5).returncode
            except (OSError, subprocess.SubprocessError):
                return tmux_pane_keys.UNCERTAIN

        rc, line = keys("/model", "Space", model), "/model " + model
        if rc == 0 and not self.holds_typed(gen, line):
            return False, ("not switched: /model %s did not show in the session's input box, so Enter was not pressed%s"
                           % (model, self.take_back(gen, title, line)))
        typed = rc not in (tmux_pane_keys.WITHHELD, tmux_pane_keys.BUSY)
        if rc == 0:
            rc = keys("Enter")
        if rc != 0:
            refused = self.unsent(gen, title, rc, "/model")
            left = self.take_back(gen, title, line) if refused and typed else ""
            return False, refused + left if refused else "the session ended before /model; nothing switched"
        answered, deadline, text = False, time.monotonic() + wait_s, shown
        while time.monotonic() < deadline:
            text = self.tm.capture(gen["pane_id"]) or ""
            if accepted_count(model, text) > before or (settings and claude_model_switch.settled(model, text, settings, base)):
                self.log("model: switched to %s" % model)
                # The switch happened whether or not it is recorded. The writer's private temp is named as
                # the start check knows one, so a stop mid-write is swept.
                with contextlib.suppress(OSError, records.RecordError):
                    records.write_durable(Path(self.root).joinpath(*MODEL_RECORD),
                                          json.dumps({"model": model, "at": self.clock()}).encode())
                return True, "switched to %s" % model
            if text.count(MODEL_CONFIRM) > asked and not answered:
                if not confirm:
                    left = "" if keys("Escape") == 0 else " Its question may still be on the session's screen."
                    return False, ("not switched: Claude Code asks to confirm a switch in a running conversation; "
                                   "repeat with --confirm.%s" % left)
                # One attempt only: a second Enter after an uncertain one could act on whatever came next.
                answered, rc = True, keys("Enter")
                if rc != 0:
                    return False, (self.unsent(gen, title, rc, "the confirmation")
                                   or "unconfirmed: the session ended at the confirmation; not known to have switched")
            self.sleep(0.5)
        if text.count(MODEL_SET) > other:
            return False, ("unconfirmed: /model %s was sent but Claude Code reported a different model; "
                           "nothing recorded" % model)
        return False, "unconfirmed: /model %s was sent but Claude Code did not report the switch in %d s" % (model, wait_s)

    # ── the sign-in: an account switched under the running claude ───────────

    def signin_mark(self, consumer) -> "dict | None":
        """What the supervisor record keeps of the sign-in a consumer started on; None when unreadable."""
        now = self.signin.current()
        return {"fp": signin_watch.fingerprint(now), "consumer": consumer} if now is not None else None

    def send_keys(self, gen: dict, title: str, *names) -> int:
        pred = tmux_pane_keys.predicate(gen["nonce"], gen["pane_pid"], gen["session_id"], gen["session_created"],
                                        title_token=title or None)
        argv = tmux_pane_keys.fence_keys_argv(self.tm.sock, gen["pane_id"], pred, *names, tmux=self.tm.tmux)
        try:
            return self.run(argv, capture_output=True, text=True, timeout=tmux_pane_keys.TIMEOUT_S + 5).returncode
        except (OSError, subprocess.SubprocessError):
            return tmux_pane_keys.UNCERTAIN

    def signin_check(self, rec: dict) -> "tuple[bool, dict]":
        """(restarted, record). When `.claude.json` names another account than the one this consumer started
        with, the session is stopped once its turn is over (the usage-limit menu itself, which no turn gets
        past, is dismissed first) and its input box is seen empty, and the next tick starts a new one on the
        new account, which then takes the queued tasks. An unreadable file changes nothing; a consumer this record has no mark for (a new start, a
        launcher from before this) is marked with the account now on disk and not restarted. A card raised for
        the session (a limit menu left up is a stall, and raises one) does not hold the restart back: the new
        session answers what the card asked, and the card is retired with the old one."""
        now = self.clock()
        if not rec.get("generation") or now < self.signin_next:
            return False, rec
        self.signin_next = now + SIGNIN_CHECK_S
        mark = self.signin_mark(rec.get("consumer"))
        if mark is None:
            return False, rec
        kept = rec.get("signin") or {}
        if not kept.get("fp") or kept.get("consumer") != rec.get("consumer"):
            self._with_record(lambda r: dict(r, signin=mark))
            return False, dict(rec, signin=mark)       # this tick's observation (a stall) stays in hand
        if kept["fp"] == mark["fp"]:
            self.signin_waiting = False
            return False, rec
        gen, title = rec["generation"], rec.get("title_token") or ""
        menu = limit_menu(self.tm.capture(gen["pane_id"]))
        if not menu and self.observation.get("task") is not None:
            self.signin_wait("restarting once the current turn ends")
            return False, rec
        if menu:
            self.send_keys(gen, title, "Escape")     # the limit menu holds the input box /exit is typed into
            self.sleep(0.5)
        # /exit and Enter go into the input box: never over text the owner has not sent, nor into a box
        # that cannot be read. Read afresh, after the menu is gone.
        styled = self.tm.capture(gen["pane_id"], styled=True)
        if composer_text(styled) != "" or not composer_boxed(styled) or composer_typed(styled) != "":
            self.signin_wait("restarting once its input box is empty and readable")
            return False, rec
        outcome = self.stop_session(rec, "the account it is signed in with changed")
        if outcome not in (STOPPED, UNCLEAN):
            self.signin_wait("restart not done (%s); trying again" % outcome)    # said once per reason
            return False, rec
        self.signin_waiting = False
        if rec.get("hitl"):
            self.retire_card()
        return True, self._with_record(lambda r: dict(r, generation=None, signin=None, stall=None, deadline=None))

    def signin_wait(self, what: str) -> None:
        """Say once why the restart for a changed account is not done yet."""
        if self.signin_waiting != what:
            self.log("sign-in: the account changed; " + what)
            self.signin_waiting = what

    def stopped(self, started, clean=True) -> str:
        self.log("stopped in %.1f s%s" % (self.clock() - started, "" if clean else ", without a clean exit"))
        return STOPPED if clean else UNCLEAN

    def unsent(self, gen: dict, title: str, rc: int, what: str) -> str:
        """A fenced action that did not report sent: '' when the session is already gone (a /exit
        that worked takes the server with it), else the one-line outcome for its exit code."""
        if rc == tmux_pane_keys.UNCERTAIN:
            self._with_record(lambda r: dict(r, fence_uncertain=True))
        if self.tm.has_session() is False:
            return ""
        if rc == tmux_pane_keys.WITHHELD:
            fields = self.tm.pane_fields(gen["pane_id"])
            if title and fields and tuple_matches(fields, gen) and fields["title"] != title:
                self._with_record(lambda r: dict(r, title_changed={"recorded": title, "seen": fields["title"],
                                                                   "at": self.clock()}))
                return ("%s: the pane title changed from the recorded token (pid, session and nonce still "
                        "match): the pane's claude retitled it; nothing sent" % TITLE_CHANGED)
            return "cancelled: the tuple changed before %s; nothing sent" % what
        if rc == tmux_pane_keys.UNCERTAIN:
            return "uncertain: the %s send is unconfirmed; creation is fenced until the guard is recovered" % what
        if rc == tmux_pane_keys.BUSY:
            return "busy: another pane-key sender holds the guard; %s not sent, retry later" % what
        return "error: the pane-key send of %s exited %d; nothing confirmed sent" % (what, rc)

    # ── the loop ─────────────────────────────────────────────────────────────

    def tick(self, rec: dict) -> "tuple[int | None, dict]":
        verdict, detail = classify(self.tm, rec, self.cfg, self.root, created=self.created)
        if verdict == "foreign":
            self.log("refusing to start: %s" % detail)
            return cm.EXIT_HELD, rec
        if verdict == "create":
            ok, problem = self.create(rec)
            if not ok:
                self.log("cannot create a session: %s" % problem)
                if self.refused:
                    # A layout refusal holds until the owner fixes the root: terminal, so the manager stops.
                    self.log("stopping: the work root needs attention, then run %s again"
                             % cm.job_command(self.job, "install"))
                    return cm.EXIT_HELD, rec
                return EXIT_RETRY, rec
            rec = self._with_record(lambda r: dict(r, deadline=None))
            return None, rec
        if verdict == "unknown":
            self.adopted = False
            now = self.clock()
            if rec.get("deadline") is None:
                rec = self._with_record(lambda r: dict(r, deadline=now + UNKNOWN_WAIT_S))
                self.log("unknown: %s; waiting %d s" % (detail, UNKNOWN_WAIT_S))
            elif now >= rec["deadline"] and not rec.get("hitl"):
                rec = self._with_record(lambda r: dict(r, stall={"reason": "unknown: " + detail, "since": r["deadline"],
                                                                 "frame_hash": "", "task": None, "checks": detail, "lines": []}))
                rec = self.raise_card(rec, card.KIND_UNKNOWN, detail)
            return None, self.apply_effects(rec)
        if not self.adopted:
            self.adopted = True
            rec = self._with_record(lambda r: dict(r, launcher=task_io.process_identity(), deadline=None))
            self.log("supervising session %s (pane %s)" % (rec["generation"]["session_id"], rec["generation"]["pane_id"]))
        rec = self.observe(rec)
        restarted, rec = self.signin_check(rec)
        if restarted:
            self.adopted = False
            return None, rec
        if rec.get("stall") and not rec.get("hitl"):
            rec = self.raise_card(rec, card.KIND_STALL, rec["stall"]["checks"])
        return None, self.apply_effects(rec)

    def serve(self) -> int:
        problem = (socket_problem(self.config_dir) or run_dir_problem(self.config_dir) or self.tmux_missing
                   or tmux_problem(self.tm.tmux, self.run))
        if problem:
            self.log("refusing to start: %s" % problem)
            return cm.EXIT_UNUSABLE
        before = cm.stop_handlers(self.state)    # over the inherited dispositions, before any lock
        try:
            with records.flocked(self.config_dir / LAUNCHER_LOCK, blocking=False):
                return cm.retired(self.state, self._serve(), retry=EXIT_RETRY)
        except BlockingIOError:
            self.log("another launcher of this install is alive; retrying later")
            return EXIT_RETRY
        finally:
            cm.restore_handlers(self.state, before)

    def _serve(self) -> int:
        if self.store_root is not None:
            try:
                card.register_install(self.store_root, self.opaque, self.root, self.supervisor_lock)
            except (OSError, records.RecordError) as e:
                self.log("cannot register with the bridge's card store (%s); retrying later" % e)
                return EXIT_RETRY
        rec = self.apply_effects(self.record())
        while True:
            if self.state["sig"] is not None:
                outcome = self.stop_session(rec, "the manager asked for a stop")
                self.log("stop: %s" % outcome)
                return 0 if outcome in (STOPPED, UNCLEAN, "nothing to stop") else EXIT_RETRY
            rc, rec = self.tick(rec)
            if rc is not None:
                return rc
            self.sleep(TICK_S)
            rec = self.record()


# The launchd entry shim and its exit table are connect_common's, shared with every shape.
launchd_exit, run_launchd = cm.launchd_exit, cm.run_launchd
