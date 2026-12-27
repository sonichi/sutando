"""The supervised-session lifecycle every `ag2-sparrow-<shape>-local` command shares, as one owner.

The service manager (systemd --user, launchd) is the only supervisor; the work-root flock is occupancy
and the holder record attribution, never readiness. `install` is a quiescent replacement under one
per-job operation lock: stop the job and prove it absent, prove the old root free, write the config
and the unit (tmp + replace), register and start, then require the root held by a fresh holder of this
shape; anything less is one line and the files as written, so an identical install is the retry.
`uninstall` stops, proves absent, proves the root free, removes the unit, reloads, and the config last.
An unknown probe authorises nothing. The launcher holds the lock for its own life only, spawns the
session as its direct child against `tasks` under the held root inode, signals only that child while
it is unreaped, and leaves the rest of the process tree to the manager (systemd's control group,
launchd's process group): nothing a descendant does can hold the root. An agent installed on its own
root is a job of its own (`Shape.agent`, its key); an earlier release's single job keeps its fixed name.

Package level, parametrised by a Shape the adapter passes in: this module names no adapter and imports
none, so each adapter owns its console script and the boundary rule holds. Stdlib only.
"""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import getpass
import hashlib
import http.client
import json
import os
import platform
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import _dirs, diagnostics, gateway_credential_sources as _sources, gateway_instance, service_manager as _sm
from . import agent_identity
from . import setup_fetch, task_io
from .bounded_file_read import read_regular
from .task_io import LockRefused, acquire_lock, install_id, lock_held, lock_holder, lock_path, release_lock  # noqa: F401

EXIT_HELD = 75          # another session holds this work root: a supervisor must not relaunch over it
EXIT_RETRY = 76         # an operation held the agent lock past admission: the manager restarts later
# Asks one launcher run to end for good (exit EXIT_HELD, which neither manager restarts). Ignored by default,
# so a run that has not installed its handler yet is not killed (and restarted): the request is repeated.
RETIRE_SIGNAL = signal.SIGURG
EXIT_UNUSABLE = 2
EXIT_CHILD_HELD = 1     # a child's own 75 is reported as this, so 75 means only "another holder"
TERM_GRACE_S = 15.0
RUN_TIMEOUT_S = 30
CONFIRM_TIMEOUT_S = 30.0
STOP_SETTLE_MARGIN_S = 5.0  # past the job's own ExitTimeOut before a booted-out job still loaded is unconfirmed
OP_WAIT_S = 30.0
ACQUIRE_RETRY_S = 1.0
REAP_BOUND_S = 10.0
POLL_S = 0.2
STOP_TIMEOUT_S = 30     # the manager's own SIGTERM-to-SIGKILL bound: past the launcher's grace + reap bound
THROTTLE_S = 30         # launchd's respawn delay: behind a normal SIGTERM shutdown of the old session

# A hand launcher (debug-run) publishes its holder record under this label: the managed launcher is the
# shape's own name, and install confirms only that one, never a hand holder that won the root first.
DEBUG_SUFFIX = ".debug"
# Set by the unit and the plist in the launcher's environment; `run` refuses without it, so a hand
# start never takes the root inside the manager's teardown window. A guard, not a security boundary.
MANAGED_VAR = "AG2_SPARROW_MANAGED"
# The agent key of the job whose unit sets it, so `run` reads that agent's config; unset: the single-agent job.
AGENT_VAR = "AG2_SPARROW_AGENT"
AGENTS_DIR = "agents"   # under the config dir: one dir per agent key, holding each adapter's config
AGENT_KEY_MAX = 64      # a root segment's own bound: every agent's key is its readable root segment
AGENT_KEY_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,%d}" % (AGENT_KEY_MAX - 1))
AGENT_ID_RE = re.compile(r"@[^\s:]+:\S+")

RUN_DIR = "run"         # short per-job dirs for files with a path limit (a tmux socket), by a key's digest
LOCKS_DIR = "locks"     # per-job operation locks: never removed, unlike the dirs uninstall cleans up

ROOT_VAR = "AG2_SPARROW_ROOT"   # the root a job's own unit serves: binds recovery to that job alone


@dataclass(frozen=True)
class Shape:
    """One adapter's names: `name` (file names, the launchd label, the holder record's adapter), `command`
    (the console script the manager runs with `run`), the unit `description`, the pinned `cli`'s name,
    `min_version`, the `version_anchor` regex a line must match to carry the version, the `version_note`
    for the refusal line, the config vocabulary and what `uninstall` reports as kept."""
    name: str
    command: str
    description: str
    cli: str
    min_version: tuple
    version_anchor: str
    version_note: str
    required_keys: tuple
    config_keys: tuple
    env_keep: tuple
    kept: str
    # Teardown: KillMode, the outer stop bound, the run argv, launchd's keep-alive on a clean exit
    # (None: always), and the installer's manager-command bound, which outlasts that stop.
    kill_mode: str = "control-group"
    stop_timeout_s: int = STOP_TIMEOUT_S
    run_args: tuple = ("run",)
    keep_alive_on_success: "bool | None" = None
    manager_timeout_s: int = RUN_TIMEOUT_S
    service_args: tuple = ("run",)      # systemd's ExecStart arguments
    # (root, holder record) -> the launcher pid whose run spawned that holder outside its own process
    # tree (a tmux pane), proven from the shape's records; None when it cannot be proven.
    holder_launcher: object = None
    run_files: tuple = ()   # the files a job leaves in its config dir besides its config and operation lock
    hand_verb: str = "debug-run"    # the verb that looks at a job's session by hand
    writer: str = ""        # the install that writes the unit, when it is not `command`'s own
    agent: str = ""         # the agent key of a per-agent job; '' is the single-agent job of earlier installs

    @property
    def job(self) -> str:
        """The job's own name: `name`, plus `.<agent key>` for a per-agent job."""
        return f"{self.name}.{self.agent}" if self.agent else self.name

    @property
    def marker(self) -> str:
        return f"# Written by {self.writer or self.command} install; re-run install to update it."

    @property
    def plist_marker(self) -> str:
        return f"<!-- Written by {self.writer or self.command} install; re-run install to update it. -->"

    @property
    def service_name(self) -> str:
        return f"ag2-sparrow-{self.job}.service"

    @property
    def agent_label(self) -> str:
        return f"ai.ag2.sparrow.{self.job}"


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def config_root() -> Path:
    return _home() / ".config" / "ag2-sparrow"


def config_dir(shape: Shape) -> Path:
    """Where the job's config, operation lock and run files live: the agent's own dir for a per-agent job."""
    return config_root() / AGENTS_DIR / shape.agent if shape.agent else config_root()


def run_dir(config_dir) -> Path:
    """Where a job keeps a file whose path has a limit: its config dir, or for an agent's own job (whose key
    may be 64 characters) a short dir named by the key's digest."""
    d = Path(config_dir)
    if d.parent.name != AGENTS_DIR:
        return d
    return d.parent.parent / RUN_DIR / hashlib.sha256(d.name.encode("utf-8")).hexdigest()[:16]


def remove_if_only(path, accept, whose: str = "this job's") -> str:
    """Remove the dir `path` only when `accept(entry)` holds for every entry in it: 'removed: …', '' when there
    is none, else the line saying what kept it. Nothing is removed while one entry is not ours."""
    path = Path(path)
    try:
        entries = sorted(os.scandir(path), key=lambda e: e.name)
    except FileNotFoundError:
        return ""
    except OSError as e:
        return f"kept: {path} ({e.strerror or e})"
    foreign = [e.name for e in entries if not accept(e)]
    if foreign:
        return f"kept: {path}, which holds {', '.join(foreign[:5])}, not {whose}"
    try:
        for e in entries:
            shutil.rmtree(e.path) if e.is_dir(follow_symlinks=False) else os.unlink(e.path)
        os.rmdir(path)
    except OSError as e:
        return f"kept: {path} ({e.strerror or e})"
    return f"removed: {path}"


def remove_empty_parent(path) -> None:
    """The dir holding `path`, once it is empty (the last agent's dir gone); a dir with anything in it stays."""
    with contextlib.suppress(OSError):
        os.rmdir(Path(path).parent)


def remove_config_dir(shape: Shape) -> str:
    """After an agent's own job is uninstalled: its config dir, once it holds only this job's run files, then
    the agents dir once it is empty. The operation lock is elsewhere (oplock_path) and is never removed."""
    owned = set(shape.run_files)
    line = remove_if_only(config_dir(shape), lambda e: e.name in owned and e.is_file(follow_symlinks=False))
    if line.startswith("removed: "):
        remove_empty_parent(config_dir(shape))
    return line


def config_path(shape: Shape) -> Path:
    return config_dir(shape) / f"{shape.name}.conf"


def oplock_path(shape: Shape) -> Path:
    """The per-job operation mutex: a stable file no cleanup ever removes (an agent's own job's sits in the
    locks dir, never in its config dir), so every operation on a job locks the same inode."""
    if shape.agent:
        return config_root() / LOCKS_DIR / f"{shape.job}.oplock"
    return config_root() / f"{shape.name}.oplock"


def service_path(shape: Shape) -> Path:
    return _home() / ".config" / "systemd" / "user" / shape.service_name


def plist_path(shape: Shape) -> Path:
    return _home() / "Library" / "LaunchAgents" / f"{shape.agent_label}.plist"


def log_path(shape: Shape) -> Path:
    return _home() / "Library" / "Logs" / "ag2-sparrow" / f"{shape.job}.log"


def is_macos() -> bool:
    return platform.system() == "Darwin"


def supervisor_path(shape: Shape) -> Path:
    return plist_path(shape) if is_macos() else service_path(shape)


def supervisor_marker(shape: Shape) -> str:
    return shape.plist_marker if is_macos() else shape.marker


def job_name(shape: Shape) -> str:
    return shape.agent_label if is_macos() else shape.service_name


# ── one job per agent ────────────────────────────────────────────────────────

def agent_key(agent_id: str) -> str:
    """The agent's job key: its root segment, one per agent (as its root is), readable whenever the id is
    plain. A valid launchd label part, systemd unit name part and path segment."""
    segment = agent_identity.root_segment(agent_id)
    if AGENT_KEY_RE.fullmatch(segment):
        return segment
    # Unreached while root_segment keeps its bound; its digest form ends in 12 hex, so this one never collides.
    digest = hashlib.sha256(agent_id.strip().encode("utf-8")).hexdigest()[:10]
    return f"{segment[:AGENT_KEY_MAX - 12].rstrip('._-') or 'agent'}__{digest}"


def for_key(shape: Shape, key: str) -> Shape:
    return dataclasses.replace(shape, agent=key)


def bridge_shape(local: Shape) -> Shape:
    """The agent's gateway bridge, when `local`'s install runs it: the console script with no arguments."""
    return Shape(name=f"{local.name}-bridge", command="ag2-sparrow", writer=local.command,
                 description=f"the gateway bridge of the {local.name} agent", cli="ag2-sparrow",
                 min_version=(0, 0, 0), version_anchor="", version_note="", required_keys=(), config_keys=(),
                 env_keep=(), kept="", run_args=(), service_args=(), agent=local.agent)


def unit_environ(text: str) -> dict:
    """The variables a unit or plist runs with, as render_supervisor wrote them."""
    if text.startswith("<?xml"):
        try:
            env = plistlib.loads(text.encode("utf-8")).get("EnvironmentVariables")
        except Exception:  # noqa: BLE001 - an unparsable plist names no agent
            return {}
        return env if isinstance(env, dict) else {}
    return {m.group(1): re.sub(r"\\(.)", r"\1", m.group(2)).replace("%%", "%")
            for m in re.finditer(r'^Environment="([A-Z_][A-Z0-9_]*)=(.*)"$', text, re.M)}


def recovered_config(shape: Shape) -> dict:
    """For a job whose config is gone or unreadable, what its own marked bridge unit, or the declaration beside the
    root its own unit records, says (its root, agent and state dir), only when that agent is the one the root's
    path names (agent_identity.owns_segment, the bridge runtime's own rule); {} otherwise."""
    bound = unit_root(shape)
    bridge = bridge_shape(shape)
    text, problem = owned_text(supervisor_path(bridge), supervisor_marker(bridge), "supervisor file")
    env = unit_environ(text) if text and not problem else {}
    tasks = env.get("AGENT_CONNECT_TASK_DIR", "")
    if not tasks or not os.path.isabs(tasks):
        return _declared_config(shape, bound)[0] if bound else {}
    root, agent = os.path.dirname(tasks), env.get("AGENT_MXID", "")
    if (bound and os.path.realpath(bound) != os.path.realpath(root)) or _identity_problem(root, agent):
        return {}
    return {"ROOT": root, "AGENT_ID": agent, "BRIDGE": "unit", "TOKEN_ENV_FILE": env.get("AG2_DEVICE_ENV", ""),
            "TOKEN_VAULT_KEY": "", "BRIDGE_STATE_DIR": env.get("AGENT_CONNECT_STATE_DIR", "")}


def unit_root(shape: Shape) -> str:
    """The root the job's own marked unit records (ROOT_VAR); '' for none, as in a unit an earlier release wrote."""
    text, problem = owned_text(supervisor_path(shape), supervisor_marker(shape), "supervisor file")
    root = unit_environ(text).get(ROOT_VAR, "") if text and not problem else ""
    return root if os.path.isabs(root) else ""


DECLARATION = "worker.json"     # a host supervisor's bridge declaration, in the dir beside an agent's root


def _identity_problem(root: str, agent: str) -> str:
    """'' when `root` is directly under the agents dir and `agent` is exactly the agent its segment names."""
    name = os.path.basename(os.path.normpath(root))
    if os.path.realpath(os.path.dirname(os.path.normpath(root))) != os.path.realpath(_dirs.agents_dir()):
        return f"its root {root} is not directly under the agents dir"
    if not agent_identity.owns_segment(agent, name):
        return f"it names {agent or 'no agent'}, not the agent the root {name} belongs to"
    return ""


def _declared_config(shape: Shape, root: str) -> "tuple[dict, str]":
    """(the declaration beside `root`, as recovered_config returns it, '') when this install wrote it for exactly
    that root's agent; ({}, '') when there is none; ({}, why) when one is there that cannot be proven this job's
    (why names no path: the declaration's path stays with the credential owner's calls)."""
    got, why = _sources.declared_bridge(Path(root + ".bridge") / DECLARATION, written_by=f"{shape.command} install")
    if why:
        return {}, "cannot be used: it is unreadable, or not this install's"
    if not got:
        return {}, ""
    tasks = got.get("tasks_dir", "")
    problem = ("it serves another root" if not tasks or os.path.realpath(tasks) !=
               os.path.realpath(os.path.join(root, "tasks")) else _identity_problem(root, got.get("agent_id", "")))
    if problem or not got.get("host"):
        return {}, f"is not proven this job's ({problem or 'no host'})"
    return {"ROOT": root, "AGENT_ID": got["agent_id"], "BRIDGE": got["host"], "TOKEN_ENV_FILE": "",
            "TOKEN_VAULT_KEY": "", "BRIDGE_STATE_DIR": got["state_dir"]}, ""


def declaration_problem(shape: Shape) -> str:
    """'' unless a bridge declaration this job may own is there and cannot be proven its own or read: beside the
    root its unit records, beside an agent's own root, or (a fixed job whose unit predates the root record) any
    this adapter wrote that no agent's own job here holds. The line names each, with its manual path."""
    roots = [unit_root(shape)] if unit_root(shape) else []
    if shape.agent:
        roots.append(str(Path(_dirs.agents_dir()) / shape.agent))
    elif not roots:
        agents = Path(_dirs.agents_dir())
        with contextlib.suppress(OSError):
            for name in sorted(os.listdir(agents))[:256]:
                keyed = for_key(shape, name[:-len(".bridge")])
                if name.endswith(".bridge") and not (os.path.lexists(config_path(keyed)) or
                                                     os.path.lexists(supervisor_path(keyed))):
                    roots.append(str(agents / keyed.agent))
    found = []
    bridge = bridge_shape(shape)
    text, _problem = owned_text(supervisor_path(bridge), supervisor_marker(bridge), "supervisor file")
    if text and unit_environ(text).get("AGENT_CONNECT_TASK_DIR") and not recovered_config(shape):
        found.append(f"the bridge unit {supervisor_path(bridge)} is not proven this job's (its agent and root do not "
                     f"match); stop and remove it by hand ({stop_command(bridge)}; rm {shlex.quote(str(supervisor_path(bridge)))})")
    for root in dict.fromkeys(roots):
        got, why = _declared_config(shape, root)
        why = why or ("is not bound to this job's unit" if got and not unit_root(shape) else "")
        if why:
            found.append(f"the bridge declaration at {Path(root + '.bridge') / DECLARATION} {why}; remove it by hand "
                         f"(rm {shlex.quote(root + '.bridge')}/{DECLARATION})")
    if not found:
        return ""
    return "; ".join(found) + "; nothing was changed: remove one only once nothing serves its agent"


def _recorded(shape: Shape, key: str) -> str:
    """`key` as the job's config records it; for a config that is gone or unreadable, as its bridge unit does."""
    try:
        return read_config(config_path(shape)).get(key, "")
    except (OSError, ValueError):
        return recovered_config(shape).get(key, "")


def recorded_agent(shape: Shape) -> str:
    return _recorded(shape, "AGENT_ID")


def job_for(shape: Shape, agent_id: str) -> Shape:
    """The job serving `agent_id`: an earlier install's single-agent job while its config names this agent
    (it keeps its job, and is verified and removed as it is), else the agent's own."""
    single = for_key(shape, "")
    return single if recorded_agent(single) == agent_id else for_key(shape, agent_key(agent_id))


def _agent_target(shape: Shape, agent_id: str) -> "tuple[Shape | None, str]":
    """(the job --agent names, '') or (None, 'ambiguous' | 'other'), with no message (job_selector asks it)."""
    job = job_for(shape, agent_id)
    single, own = for_key(shape, ""), for_key(shape, agent_key(agent_id))
    if job == single and (os.path.lexists(config_path(own)) or os.path.lexists(supervisor_path(own))):
        return None, "ambiguous"
    other = recorded_agent(job)
    return (None, "other") if other and other != agent_id else (job, "")


def agent_job(shape: Shape, agent_id: str) -> "tuple[Shape | None, str]":
    """job_for, refused when that job's config records another agent, or when --agent would name two jobs:
    never act on a job that is not its own."""
    job, why = _agent_target(shape, agent_id)
    single, own = for_key(shape, ""), for_key(shape, agent_key(agent_id))
    if why == "ambiguous":
        return None, (f"two jobs serve {agent_id}: {job_name(single)} (select it with {job_selector(single)}) and "
                      f"its own {job_name(own)} (select it with {job_selector(own)}); pass one of those, or uninstall one")
    if why == "other":
        other = recorded_agent(job_for(shape, agent_id))
        return None, (f"{config_path(job_for(shape, agent_id))} records {other}, not {agent_id}: the job "
                      f"{job_name(job_for(shape, agent_id))} is not this agent's; nothing was done")
    return job, ""


def key_problem(job: Shape) -> str:
    """'' unless a per-agent job's config records an agent whose key is not the job's own."""
    agent = recorded_agent(job) if job.agent else ""
    if agent and agent_key(agent) != job.agent:
        return (f"{config_path(job)} records {agent}, whose job is not {job_name(job)}; nothing was done: fix or "
                "remove that config by hand")
    return ""


def installed_jobs(shape: Shape) -> list:
    """Every job of this adapter on this host, the single-agent one first: its config or its unit is there."""
    single, agents = for_key(shape, ""), config_root() / AGENTS_DIR
    head, tail = supervisor_path(for_key(shape, "*")).name.split("*")
    keys = set()
    with contextlib.suppress(OSError):
        keys.update(k for k in sorted(os.listdir(agents))[:256] if os.path.lexists(agents / k / f"{shape.name}.conf"))
    with contextlib.suppress(OSError):
        keys.update(n[len(head):-len(tail)] for n in sorted(os.listdir(supervisor_path(single).parent))[:1024]
                    if n.startswith(head) and n.endswith(tail) and len(n) > len(head) + len(tail))
    jobs = [single] if os.path.lexists(config_path(single)) or os.path.lexists(supervisor_path(single)) else []
    return jobs + [for_key(shape, k) for k in sorted(keys) if AGENT_KEY_RE.fullmatch(k)]


def recorded_root(shape: Shape) -> str:
    return _recorded(shape, "ROOT")


def _pick(shape: Shape, agent: str = "", work: str = "", single: bool = False, key: str = "") -> "Shape | None":
    """The job one selector names in the current install state, or None when it names none or several."""
    if agent:
        return _agent_target(shape, agent)[0] if AGENT_ID_RE.fullmatch(agent) else None
    if single:
        return for_key(shape, "")
    if key:
        job = for_key(shape, key) if AGENT_KEY_RE.fullmatch(key) else None
        return job if job is not None and not key_problem(job) else None
    if work:
        root = str(Path(work).expanduser().resolve())
        found = [j for j in installed_jobs(shape) if recorded_root(j) == root]
        return found[0] if len(found) == 1 and not key_problem(found[0]) else None
    return None


def job_selector(shape: Shape, no_path: bool = False) -> str:
    """The one selector that names exactly this job now: --agent when it selects only this job, else --key for an
    agent's own job, --work <root> (never with `no_path`) or --single for the fixed job; '' when none does."""
    base, agent = for_key(shape, ""), recorded_agent(shape)
    candidates = [("agent", agent)] if agent else []
    if shape.agent:
        candidates.append(("key", shape.agent))
    else:
        root = recorded_root(shape) if not no_path else ""
        candidates += ([("work", root)] if root else []) + [("single", True)]
    for flag, value in candidates:
        if _pick(base, **{flag: value}) == shape:
            return f"--{flag}" + ("" if value is True else f" {shlex.quote(value)}")
    return ""


def job_command(shape: Shape, verb: str, no_path: bool = False) -> str:
    """`<command> <verb>` with the selector that names this job (none when no selector does); `no_path` for a
    line shown outside this host (a card), which never carries a path."""
    selector = job_selector(shape, no_path)
    return f"{shape.command} {verb}" + (f" {selector}" if selector else "")


def install_selector_problem(job: Shape, key: str = "", single: bool = False) -> str:
    """'' unless install's --key or --single names another job than the one its token and root make it: a
    printed repair command never installs over a different job."""
    if key and key != job.agent:
        return (f"--key {key} names {job_name(for_key(job, key))}, but this install's token and root make it "
                f"{job_name(job)}; pass that job's own token env file (--token-env-file); nothing was changed")
    if single and job.agent:
        return (f"--single names the fixed job, but this install's token and root make it {job_name(job)}; "
                "nothing was changed")
    return ""


def uninstall_command(shape: Shape) -> str:
    return job_command(shape, "uninstall")


def config_problem(shape: Shape, problem: str) -> str:
    """verify's config row: for a job left without its config, also the uninstall that removes it, or the
    manual path for a declaration no job here is proven to own."""
    if not problem or os.path.lexists(config_path(shape)):
        return problem
    recovered = recovered_config(shape)
    residue = "" if recovered else declaration_problem(shape)
    if residue:
        return f"{problem}; {residue}"
    if recovered or os.path.lexists(supervisor_path(shape)):
        return f"{problem}; or remove this job: {uninstall_command(shape)}"
    return problem


def job_label(shape: Shape) -> str:
    return f"{recorded_agent(shape) or 'no agent recorded'} ({job_name(shape)}; {job_selector(shape) or 'no selector'})"


def select_job(shape: Shape, agent_id: str = "", work: str = "", single: bool = False,
               key: str = "") -> "tuple[Shape | None, str]":
    """(the job a command acts on, ''): --agent's, the job whose work root is --work, the single job (--single),
    else the only one installed (with none, the single job, which says it is not installed); several and no
    selector is (None, the refusal naming each with its selector)."""
    agent_id, key = (agent_id or "").strip(), (key or "").strip()
    if sum(map(bool, (agent_id, work, single, key))) > 1:
        return None, "--agent, --key, --work and --single each select a job: pass one"
    if key:
        job = _pick(shape, key=key)
        if job is None:
            job = for_key(shape, key) if AGENT_KEY_RE.fullmatch(key) else None
            return None, key_problem(job) if job is not None else f"--key {key} is not an agent key"
        return job, ""
    if agent_id:
        if not AGENT_ID_RE.fullmatch(agent_id):
            return None, f"--agent {agent_id} is not a Matrix ID (@name:server)"
        return agent_job(shape, agent_id)
    if single:
        return for_key(shape, ""), ""
    jobs = installed_jobs(shape)
    if work:
        root = str(Path(work).expanduser().resolve())
        found = [j for j in jobs if recorded_root(j) == root]
        if len(found) == 1:
            return (None, key_problem(found[0])) if key_problem(found[0]) else (found[0], "")
        return None, (f"no job installed with {shape.command} records the work root {root}" if not found else
                      f"several jobs record the work root {root}: " + ", ".join(job_label(j) for j in found))
    if len(jobs) <= 1:
        job = (jobs or [for_key(shape, "")])[0]
        return (None, key_problem(job)) if key_problem(job) else (job, "")
    return None, (f"{len(jobs)} jobs are installed with {shape.command}: "
                  + ", ".join(job_label(j) for j in jobs) + "; pass the selector of the one you mean")


def job_options(p):
    """--agent, --work and --single on a verb that acts on one installed job; needed only when several are."""
    p.add_argument("--agent", help="the agent's Matrix ID (@name:server): that agent's job")
    p.add_argument("--work", help="the job whose recorded work root is this directory (an explicit-root install)")
    p.add_argument("--single", action="store_true", help="the adapter's single fixed job, even with no readable config")
    p.add_argument("--key", help="an agent's own job by its key (what list shows for one with no readable agent)")
    return p


def job_from_env(shape: Shape, environ=None) -> "tuple[Shape | None, str]":
    """The job `run` serves: the one whose unit set AGENT_VAR, else the single-agent job."""
    key = (os.environ if environ is None else environ).get(AGENT_VAR, "")
    if key and not AGENT_KEY_RE.fullmatch(key):
        return None, f"{AGENT_VAR}={key!r} is not an agent key; reinstall that agent's job (list shows each job)"
    job = for_key(shape, key)
    return (None, key_problem(job)) if key_problem(job) else (job, "")


def list_jobs(shape: Shape) -> int:
    """`list`: each installed agent, its job, the manager's word for it and its work root."""
    jobs = installed_jobs(shape)
    if not jobs:
        print(f"no agent is installed with {shape.command}")
    for job in jobs:
        cfg, problem = owned_config(job)
        print(f"{recorded_agent(job) or '-'}  {job_name(job)}  {manager_detail(job)}  "
              f"{(cfg or {}).get('ROOT') or problem or 'no config'}  ({job_selector(job)})")
    return 0


# ── the version pin ──────────────────────────────────────────────────────────

def parse_version(text: str, anchor: str) -> "tuple[int, int, int] | None":
    """The X.Y.Z on the line matching `anchor`, so an update notice is never read as the version."""
    for line in (text or "").splitlines():
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", line) if re.search(anchor, line) else None
        if m:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def cli_version(exe: str, anchor: str, run=subprocess.run) -> "tuple[int, int, int] | None":
    """The installed CLI's version, or None when it cannot be read (no answer, or a failing --version)."""
    try:
        r = run([exe, "--version"], capture_output=True, text=True, timeout=RUN_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version((r.stdout or "") + (r.stderr or ""), anchor) if r.returncode == 0 else None


def version_problem(exe: str, shape: Shape, run=subprocess.run) -> str:
    """One line when the CLI is missing or older than the pin, else ''."""
    found = cli_version(exe, shape.version_anchor, run)
    if found is None:
        return f"{exe} --version did not answer; install the {shape.cli} ({_v(shape.min_version)} or newer)"
    if found < shape.min_version:
        return (f"{exe.rsplit('/', 1)[-1]} {_v(found)} is older than the {_v(shape.min_version)} this adapter "
                f"needs ({shape.version_note}); upgrade the {shape.cli}")
    return ""


def _v(t) -> str:
    return ".".join(map(str, t))


# ── the config: written by install, read by run, verify and uninstall ────────

def render_config(shape: Shape, values: dict) -> str:
    """The shape's keys plus ROOT, the canonical work root persisted once at install."""
    rows = "".join(f"{k}={shlex.quote(str(values.get(k, '')))}\n" for k in shape.config_keys + ("ROOT",))
    return f"{shape.marker}\n{rows}"


def read_config(path: Path) -> dict:
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            cfg[k] = "".join(shlex.split(v)) if v else ""
    return cfg


def read_config_lenient(path: Path) -> dict:
    """read_config line by line, a line that does not parse skipped; {} when the file cannot be read."""
    cfg = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in lines:
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            with contextlib.suppress(ValueError):
                cfg[k] = "".join(shlex.split(v)) if v else ""
    return cfg


def load_config(shape: Shape) -> "tuple[dict, str]":
    """(config, '') or ({}, why): a missing, dangling, directory, unreadable, unparsable or key-less
    config is one line, never a traceback. The one loader every command reads through."""
    return load_config_at(shape, config_path(shape))


def load_config_at(shape: Shape, path: Path) -> "tuple[dict, str]":
    """load_config for the config at `path`: what a pane's verb reads when its config dir is not the CLI's."""
    if path.is_symlink() and not path.exists():
        return {}, f"{path} is a dangling symlink; remove it by hand (rm {shlex.quote(str(path))}), then run {job_command(shape, 'install')}"
    try:
        cfg = read_config(path)
    except IsADirectoryError:
        return {}, f"{path} is a directory, not a config; remove it yourself"
    except OSError as e:
        return {}, f"{path} unreadable ({e.strerror or e}); run {job_command(shape, 'install')}"
    except ValueError as e:
        return {}, f"{path} is not parsable ({e}); run {job_command(shape, 'install')}"
    missing = [k for k in shape.required_keys + ("ROOT",) if not cfg.get(k)]
    if missing:
        return {}, f"{path} lacks {', '.join(missing)}; run {job_command(shape, 'install')}"
    if not os.path.isabs(cfg["ROOT"]):
        return {}, f"{path} names a relative ROOT {cfg['ROOT']!r}; run {job_command(shape, 'install')}"
    return cfg, ""


def work_root(cfg: dict) -> str:
    """The canonical root install persisted; never re-derived from the inbox path."""
    return cfg["ROOT"]


def canonical_root(work: str, inbox: str) -> "tuple[str, str]":
    """(root, '') from --work, else from the inbox whose LEXICAL basename must be `tasks`: its lexical
    parent, canonicalized once here and persisted, is what the session locks; a `tasks` that is itself
    a symlink is refused; a root with a newline in it is refused before anything is written; else ('', why)."""
    if work:
        root = str(Path(work).expanduser().resolve())
        return _root_checked(root)
    path = Path(os.path.normpath(os.path.expanduser(inbox)))
    if path.name != "tasks":
        return "", f"the inbox must be <work>/tasks, not {path}; pass --work <dir>"
    if path.is_symlink():
        return "", f"{path} is a symlink; tasks must be a real directory under the work root (point --work at it)"
    return _root_checked(str(path.parent.resolve()))


def _root_checked(root: str) -> "tuple[str, str]":
    # The config, unit and plist are line-oriented: a newline in the root cannot be stored or run.
    if "\n" in root or "\r" in root:
        return "", f"the work root {root!r} contains a line break; use a directory whose path has none"
    return root, tasks_link_problem(root)


def tasks_link_problem(root: str) -> str:
    """'' unless `tasks` under the root is a symlink: the session would list the link's target while
    the lock sits on this root, two locks for one inbox."""
    tasks = os.path.join(root, "tasks")
    return f"{tasks} is a symlink; tasks must be a real directory under the work root" if os.path.islink(tasks) else ""


def _write(path: Path, text: str, mode: int) -> None:
    """tmp + os.replace, so a reader never sees a torn file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def marked(text: str, marker: str) -> bool:
    return marker in text.splitlines()[:2]


def file_text(path: Path, what: str) -> "tuple[str | None, str]":
    """(text, '') for a regular file, (None, '') when nothing is there, (None, why) for anything else."""
    if path.is_dir():
        return None, f"{path} is a directory, not a {what}; remove it yourself"
    if path.is_symlink() and not path.exists():
        return None, f"{path} is a dangling symlink; remove it by hand (rm {shlex.quote(str(path))})"
    try:
        return path.read_text(encoding="utf-8", errors="replace"), ""
    except FileNotFoundError:
        return None, ""
    except OSError as e:
        return None, f"{path} unreadable ({e.strerror or e})"


def supervisor_text(path: Path) -> "tuple[str | None, str]":
    return file_text(path, "supervisor file")


def owned_config(shape: Shape) -> "tuple[dict | None, str]":
    """(config, '') for a fully parsable marked config with a trustworthy ROOT, (None, '') for none, else
    (None, why): a malformed owned config stops install and uninstall before any mutation."""
    conf = config_path(shape)
    text, problem = owned_text(conf, shape.marker, "config")
    if problem:
        return None, problem
    if text is None:
        return None, ""
    cfg, problem = load_config(shape)
    if problem:
        return None, f"{problem.split('; run ')[0]}; fix or remove it by hand (rm {shlex.quote(str(conf))}), then run " \
                     f"{job_command(shape, 'install')}"
    return cfg, ""


def owned_text(path: Path, marker: str, what: str) -> "tuple[str | None, str]":
    """(text, '') for a marked file or nothing, else (None, why): ownership refusals are final and name
    what to remove by hand."""
    text, problem = file_text(path, what)
    if problem:
        return None, problem
    if text is not None and not marked(text, marker):
        return None, f"{path} was not written by install; remove it by hand (rm {shlex.quote(str(path))}) if it is yours to remove"
    return text, ""


def child_env_from(env_keep: tuple, environ=None) -> dict:
    """The allowlisted part of the environment: nothing else reaches a child."""
    base = os.environ if environ is None else environ
    return {k: base[k] for k in env_keep if base.get(k)}


# ── the unit ─────────────────────────────────────────────────────────────────

def console_script(shape: Shape) -> str:
    """This package's console script, beside the running Python first, else on PATH, else ''."""
    for d in (sysconfig.get_path("scripts"), os.path.dirname(sys.executable)):
        p = os.path.join(d, shape.command) if d else ""
        if p and os.access(p, os.X_OK):
            return os.path.abspath(p)
    return shutil.which(shape.command) or ""


def _unit_env(key: str, value: str) -> str:
    """One quoted Environment= line; systemd expands % specifiers and backslash escapes inside quotes."""
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'Environment="{key}={value}"\n'


def job_env(shape: Shape, env=None) -> dict:
    """The job's own variables: `env`, plus the agent key a per-agent job's `run` reads its config by
    (not a unit another install writes, such as the agent's bridge, whose command reads no config)."""
    return dict(env or {}, **({AGENT_VAR: shape.agent} if shape.agent and not shape.writer else {}))


def render_service(shape: Shape, exec_start: str, env=None) -> str:
    """KillMode=control-group tears the whole cgroup down on stop; KillMode=process signals only the
    launcher and leaves a tmux-hosted session for the launcher's own stop path (then SIGKILL at
    TimeoutStopSec). `env` adds the job's own variables, one quoted line each."""
    args = "".join(f" {a}" for a in shape.service_args)
    extra = "".join(_unit_env(k, v) for k, v in sorted(job_env(shape, env).items()))
    return (f"{shape.marker}\n[Unit]\nDescription=ag2-sparrow {shape.name} ({shape.description})\n"
            "# A session that dies 5 times in 5 minutes (e.g. a bad login) is left failed.\n"
            "StartLimitIntervalSec=300\nStartLimitBurst=5\n\n"
            f"[Service]\nExecStart={exec_start}{args}\nEnvironment={MANAGED_VAR}=1\n{extra}Restart=always\nRestartSec=10\n"
            f"KillMode={shape.kill_mode}\nTimeoutStopSec={shape.stop_timeout_s}\n"
            f"# {EXIT_HELD}: another session already serves this work root; do not relaunch over it.\n"
            f"RestartPreventExitStatus={EXIT_HELD}\n\n[Install]\nWantedBy=default.target\n")


def render_plist(shape: Shape, exec_start: str, path_env: str, log: str, env=None) -> str:
    """AbandonProcessGroup=false: when the launcher dies launchd SIGTERMs the rest of its process group
    once (never SIGKILL), then respawns after ThrottleInterval; ExitTimeOut bounds a bootout."""
    keep_alive = True if shape.keep_alive_on_success is None else {"SuccessfulExit": shape.keep_alive_on_success}
    body = {"Label": shape.agent_label, "ProgramArguments": [exec_start, *shape.run_args], "RunAtLoad": True,
            "KeepAlive": keep_alive, "ThrottleInterval": THROTTLE_S, "AbandonProcessGroup": False,
            "ExitTimeOut": shape.stop_timeout_s,
            "EnvironmentVariables": dict(job_env(shape, env), PATH=path_env, **{MANAGED_VAR: "1"}),
            "StandardOutPath": log, "StandardErrorPath": log}
    text = plistlib.dumps(body, sort_keys=True).decode("utf-8")
    head, rest = text.split("\n", 1)
    return f"{head}\n{shape.plist_marker}\n{rest}"


def render_supervisor(shape: Shape, env=None, root: str = "") -> "tuple[str, str]":
    """(text, '') or ('', why) when this package's console script cannot be found. `root`, a job's own work root,
    is recorded in its unit (ROOT_VAR): what binds that job's recovery to its root."""
    env = dict(env or {}, **({ROOT_VAR: root} if root else {}))
    exec_start = console_script(shape)
    if not exec_start:
        return "", (f"{shape.command} was not found beside {sys.executable} or on PATH; reinstall ag2-sparrow for "
                    "this Python, then run install again")
    if is_macos():
        return render_plist(shape, exec_start, os.environ.get("PATH", "/usr/bin:/bin"), str(log_path(shape)), env), ""
    return render_service(shape, exec_start, env), ""


# ── the manager: explicit outputs only ───────────────────────────────────────

def _ok(r) -> bool:
    return r is not None and r.returncode == 0


def _why(r) -> str:
    if r is None:
        return "could not run"
    lines = (r.stderr or r.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {r.returncode}"


def _word(r) -> str:
    return (r.stdout or "").strip().split("\n")[0] if r is not None else ""


def _launchd_target() -> str:
    return f"gui/{os.getuid()}"


def unit_state(shape: Shape) -> dict:
    """{load, active, enabled} from one `systemctl show --value` (its own words only); every field
    'unknown' when it cannot be read."""
    r = _sm._systemctl(("--user", "show", "-p", "LoadState,ActiveState,UnitFileState", "--value"),
                       unit=shape.service_name)
    words = (r.stdout or "").split("\n") if r is not None and r.returncode == 0 else []
    words = [w.strip() for w in words] + ["", "", ""]
    load, active, enabled = words[0], words[1], words[2]
    return {"load": load if load in ("loaded", "not-found", "masked", "bad-setting", "error") else "unknown",
            "active": "active" if active in ("active", "activating", "reloading", "deactivating") else
                      "inactive" if active in ("inactive", "failed") else "unknown",
            "enabled": "enabled" if enabled in ("enabled", "enabled-runtime", "static", "linked", "indirect") else
                       "disabled" if enabled in ("disabled", "not-found", "") and load != "unknown" else "unknown"}


def unit_active(shape: Shape) -> str:
    """active | registered | absent | unknown: a loaded or enabled unit counts as registered."""
    st = unit_state(shape)
    if "unknown" in st.values():
        return "unknown"
    if st["active"] == "active":
        return "active"
    return "absent" if st["load"] == "not-found" and st["enabled"] == "disabled" else "registered"


def unit_load_state(shape: Shape) -> str:
    return unit_state(shape)["load"]


def launchd_service(shape: Shape) -> str:
    """The single service target `gui/<uid>/<label>`: what `bootout` and `print` take."""
    return f"{_launchd_target()}/{shape.agent_label}"


def agent_loaded(shape: Shape, timeout: float = RUN_TIMEOUT_S) -> str:
    """active | absent | unknown, from `launchctl print`'s exit and its documented not-found error only;
    a registered launchd job is a running one (KeepAlive)."""
    r = _sm._run(["launchctl", "print", launchd_service(shape)], timeout)
    if r is None:
        return "unknown"
    if r.returncode == 0:
        return "active"
    return "absent" if "could not find service" in ((r.stderr or "") + (r.stdout or "")).lower() else "unknown"


def manager_state(shape: Shape) -> str:
    """active | registered | absent | unknown, probed from the manager, never from the files."""
    return agent_loaded(shape) if is_macos() else unit_active(shape)


def manager_detail(shape: Shape) -> str:
    """The manager's own words for the job's life, beside the lock in `verify`: systemd's
    `ActiveState/SubState` (`active/running`, `activating/auto-restart`); launchd's `pid = N` and
    `state = …` lines from `launchctl print`; 'absent' or 'unknown' from the same probes."""
    if is_macos():
        r = _sm._run(["launchctl", "print", launchd_service(shape)])
        if r is None:
            return "unknown"
        if r.returncode != 0:
            return "absent" if "could not find service" in ((r.stderr or "") + (r.stdout or "")).lower() else "unknown"
        found = dict(re.findall(r"^\s*(pid|state) = (\S+)", r.stdout or "", re.M))
        words = [f"{k} {found[k]}" for k in ("pid", "state") if k in found]
        return ", ".join(words) if words else "loaded"
    r = _sm._systemctl(("--user", "show", "-p", "ActiveState,SubState", "--value"), unit=shape.service_name)
    if r is None or r.returncode != 0:
        return "unknown"
    active, sub = ((r.stdout or "").split("\n") + ["", ""])[:2]
    if not active.strip():
        return "unknown"
    return "absent" if unit_active(shape) == "absent" else f"{active.strip()}/{sub.strip() or '-'}"


def stop_command(shape: Shape) -> str:
    """What stops the job by hand, verbatim for a refusal."""
    if is_macos():
        return f"launchctl bootout {launchd_service(shape)}"
    return f"systemctl --user stop {shape.service_name}"


def _now_us() -> int:
    return int(time.monotonic() * 1_000_000)


def start_supervisor(shape: Shape, restart: bool = True, seen: "dict | None" = None) -> str:
    """Register and start the unit on disk: '' when the manager accepted, else why not. Never readiness.
    restart=False only starts it if inactive (systemd `start`; launchd's bootstrap of a loaded job is a no-op).
    `seen` gets what the call itself did: 'by_call' (launchd: its bootstrap loaded the job; systemd: the
    start verb succeeded) and the monotonic clocks around that verb ('t0'/'t1', µs)."""
    path = supervisor_path(shape)
    seen = {} if seen is None else seen
    if is_macos():
        log_path(shape).parent.mkdir(parents=True, exist_ok=True)
        seen.update(t0=_now_us())
        r = _sm._run(["launchctl", "bootstrap", _launchd_target(), str(path)], shape.manager_timeout_s)
        seen.update(by_call=_ok(r), t1=_now_us())
        return "" if _ok(r) or (not restart and agent_loaded(shape) == "active") else \
            f"launchctl bootstrap failed ({_why(r)})"
    if not _sm.systemd_user_available():
        return "systemctl --user is not available here"
    unit, bound = shape.service_name, shape.manager_timeout_s
    for verb, run in (("daemon-reload", lambda: _sm._systemctl(("--user", "daemon-reload"), timeout=bound)),
                      (f"enable {unit}", lambda: _sm._systemctl(("--user", "enable"), unit=unit, timeout=bound)),
                      (f"restart {unit}", lambda: _sm._systemctl(("--user", "restart"), unit=unit, timeout=bound))
                      if restart else
                      (f"start {unit}", lambda: _sm._systemctl(("--user", "start"), unit=unit, timeout=bound))):
        last = verb.startswith(("restart", "start"))
        if last:
            seen.update(t0=_now_us())
        r = run()
        if last:
            seen.update(by_call=_ok(r), t1=_now_us())
        if not _ok(r):
            return f"systemctl --user {verb} failed ({_why(r)})"
    return ""


_settle_clock, _settle_sleep = time.monotonic, time.sleep


def stop_supervisor(shape: Shape) -> str:
    """Stop the job through the manager (launchd: a bounded `bootout` on the service target, then a
    bounded wait for it to leave; systemd: stop + disable) and require its own word for it: '' once
    launchd reports it absent or systemd reports it inactive and disabled, else why not."""
    if is_macos():
        # `bootout --wait` is refused as a target by older launchctl (macOS 15), so wait by probing.
        r = _sm._run(["launchctl", "bootout", launchd_service(shape)], shape.manager_timeout_s)
        if r is None:
            return f"the stop command for {job_name(shape)} could not run"
        # launchd gives the job ExitTimeOut to leave; each probe gets only what remains of that window.
        wait = shape.stop_timeout_s + STOP_SETTLE_MARGIN_S
        deadline, state = _settle_clock() + wait, "unknown"
        while (left := deadline - _settle_clock()) > 0:
            state = agent_loaded(shape, min(left, RUN_TIMEOUT_S))
            if state == "absent":
                return ""
            _settle_sleep(max(0.0, min(POLL_S, deadline - _settle_clock())))
        return (f"{job_name(shape)} is still loaded {wait:g} s after the stop (bootout: {_why(r)})" if state == "active"
                else f"{job_name(shape)}'s state {wait:g} s after the stop is unknown (bootout: {_why(r)})")
    r = _sm._systemctl(("--user", "stop"), unit=shape.service_name, timeout=shape.manager_timeout_s)
    if r is None:
        return f"the stop command for {job_name(shape)} could not run"
    _sm._systemctl(("--user", "disable"), unit=shape.service_name)
    st = unit_state(shape)
    if st["active"] == "inactive" and st["enabled"] == "disabled":
        return ""
    if "unknown" in (st["active"], st["enabled"]):
        return f"{job_name(shape)}'s state after the stop is unknown ({_why(r)})"
    return f"{job_name(shape)} is still {st['active']} and {st['enabled']} after the stop ({_why(r)})"


def linger(shape: Shape) -> None:
    if is_macos():
        print(f"loaded: {shape.agent_label} (it stops at logout and starts again at your next login)")
        return
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    r = _sm._run(["loginctl", "--no-ask-password", "enable-linger", user]) if user else None
    print(f"linger: enabled for {user}, so the session runs while you are logged out" if _ok(r) else
          f"NOTE: loginctl enable-linger {user or '$USER'} failed ({_why(r)}); the session stops at logout until "
          "an administrator runs it")


# ── the operation lock and the holder ────────────────────────────────────────

class Busy(Exception):
    pass


class operation_lock:
    """One cheap per-job mutex across install, uninstall and debug-run's check-then-acquire: a flock on a
    stable file (oplock_path), waited for briefly, then Busy with one line. `release()` is idempotent."""

    def __init__(self, shape: Shape):
        self.shape, self.fd = shape, -1

    def __enter__(self):
        path = oplock_path(self.shape)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
        deadline = time.monotonic() + OP_WAIT_S
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.release()
                    raise Busy(f"another {self.shape.command} operation is in progress (lock {path}); wait for it, "
                               "then try again")
                time.sleep(0.1)

    def release(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __exit__(self, *exc):
        self.release()
        return False


# Longer than all the looks an install takes for its session (START_SEEN_S, CONFIRM_TIMEOUT_S, AGENT_LOCK_WAIT_S twice,
# LATE_S), so that a queued operation waits them out; only a process that is slow to end can take it longer.
FENCE_WAIT_S = 90.0
_FENCES: dict = {}


def fence_name(shape: Shape, agent_id: str = "") -> str:
    """The agent an operation on `shape` acts for, as both adapters name it: its key, from the agent id, the
    job's own key or the agent its config or units record; a job that records none is fenced as itself."""
    if shape.agent:
        return shape.agent
    agent = agent_id or recorded_agent(shape)
    return agent_key(agent) if agent else f"job.{shape.job}"


class agent_fence:
    """The per-agent fence every install, connect and uninstall holds for its whole operation, through the
    deferred work settle runs (await_started), on either adapter. Unlike the agent lock, no launcher takes it,
    so an operation can hold it while its own launcher is admitted; nested takes in one thread share it."""

    def __init__(self, name: str):
        self.path, self.entered = config_root() / LOCKS_DIR / f"agent.{name}.fence", False

    def __enter__(self):
        key = (threading.get_ident(), str(self.path))
        if key in _FENCES:
            _FENCES[key][1] += 1
            self.entered = True
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
        deadline = time.monotonic() + FENCE_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise Busy(f"another operation on this agent is in progress (fence {self.path}); wait for it, "
                               "then try again")
                time.sleep(0.1)
        _FENCES[key] = [fd, 1]
        self.entered = True
        return self

    def __exit__(self, *exc):
        if self.entered:
            self.entered = False
            key = (threading.get_ident(), str(self.path))
            _FENCES[key][1] -= 1
            if _FENCES[key][1] == 0:
                os.close(_FENCES.pop(key)[0])
        return False


def holder_line(root: str) -> str:
    """held by launcher pid N | held by an unrecorded holder | free | unknown (why). The flock is held
    by a launcher for its own life only, so a held lock names a live launcher or a holder between its
    flock and its record; a dead pid in the record under a held lock is the latter, never a child."""
    state = lock_held(root)
    if state == "free":
        return "free"
    if state == "unknown":
        return f"unknown (the lock of {root} could not be probed)"
    rec = lock_holder(root)
    return f"held by launcher pid {rec['pid']}" if rec.get("live") else "held by an unrecorded holder"


def holder_words(root: str, labels: tuple, _rec=None) -> str:
    """Who holds the root in the shape's nouns, `labels` = (holder, consumer): the holder and, once
    attached, its live consumer, as verify and install's closing line both say it."""
    holder, consumer_noun = labels
    rec, consumer = task_io.lock_holder(root), task_io.holder_consumer(root)
    return f"{holder} pid {rec.get('owner_pid')}" + (f", its {consumer_noun} pid {consumer['pid']}"
                                                     if consumer and consumer.get("live") else f", no live {consumer_noun} attached")


def occupancy_line(shape: Shape, root: str, labels=None) -> str:
    """The lock beside the manager's state: a free lock under a live or respawning job is 'restarting
    (manager …, lock free)', never 'free'; held is 'held by launcher pid N (manager …)'; absent and free
    is 'free (no job)'; a stopped or unprobeable job with a free lock says so as 'free (manager …)'.
    With `labels` (holder, consumer) the shared tri-state is read first: held names the holder and,
    once attached, the consumer whose liveness fences the root; unobserved never reads free."""
    if labels is not None:
        occ, manager = task_io.occupancy(root), manager_detail(shape)
        if occ == "held":
            return f"held by {holder_words(root, labels)} (manager {manager})"
        if occ == "unobserved":
            return f"unobserved (the root's holder or consumer cannot be verified; manager {manager})"
    lock, manager = holder_line(root), manager_detail(shape)
    if lock != "free":
        return f"{lock} (manager {manager})"
    if manager == "absent":
        return "free (no job)"
    if manager == "unknown" or manager.split("/")[0] in ("inactive", "failed"):
        return f"free (manager {manager})"
    return f"restarting (manager {manager}, lock free)"


def recovery_lines(shape: Shape, root: str) -> list:
    rec, lock = lock_holder(root), lock_path(root)
    who = (f"kill {rec['pid']} (the launcher pid in the lock record)" if rec.get("live") else
           f"no live launcher is recorded; find the holder with: lsof {shlex.quote(lock or '<lock file>')}")
    return [f"Manual recovery: 1. stop the job by hand: {stop_command(shape)}",
            f"2. stop what holds the work root {root}: {who}",
            f"3. re-run {uninstall_command(shape)}"]


def _refuse(line: str, more=()) -> int:
    print(f"error: {line}", file=sys.stderr)
    for extra in more:
        print(f"  {extra}", file=sys.stderr)
    return 1


def _await_free(root: str) -> str:
    """'' once the root's flock is free within the bound; else who still holds it (unknown refuses)."""
    deadline = time.monotonic() + CONFIRM_TIMEOUT_S
    while True:
        state = lock_held(root)
        if state == "free":
            return ""
        if state == "unknown" or time.monotonic() >= deadline:
            return f"{root} is {holder_line(root)}"
        time.sleep(POLL_S)


def _fresh_holder(shape: Shape, root: str, before: dict, wait_s: "float | None" = None) -> "dict | None":
    """The record once the root is held by a live launcher of this shape from this very install, other
    than `before`'s (pid and start), within the bound. The flock is occupancy, the record attribution:
    never the session's readiness."""
    deadline = time.monotonic() + (CONFIRM_TIMEOUT_S if wait_s is None else wait_s)
    mine = install_id()
    while True:
        rec = lock_holder(root) if lock_held(root) == "held" else {}
        if rec.get("live") and rec.get("adapter") == shape.name and rec.get("install_id") == mine \
                and (rec["pid"], rec["start"]) != (before.get("pid"), before.get("start")):
            return rec
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_S)


# ── install ──────────────────────────────────────────────────────────────────

# ── the per-agent operation lock ─────────────────────────────────────────────

AGENT_LOCK_WAIT_S = 10.0
LAUNCH_WAIT_S = 30.0
_AGENT_HELD: dict = {}


def agent_lock_path(root) -> Path:
    """The one lock every actor on an agent's root takes: <root's parent>/.locks/<root's name>.op, so for
    an agent's own root <agents dir>/.locks/<agent segment>.op. It is outside the root and derived from the
    root's path alone, so every process names the same file and renaming or replacing the root cannot
    escape it."""
    parent, name = os.path.split(os.path.normpath(os.fspath(root)))
    return Path(parent) / ".locks" / f"{name}.op"


def _open_agent_lock(path: Path) -> int:
    """The lock file's fd; OSError when its directory is not this user's own 0700 directory (a link,
    another owner, group or world access) or the file cannot be opened."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path.parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise OSError(errno.EPERM, f"{path.parent} is not a directory only this user can use")
    return os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)


def _holder_path(path: Path) -> Path:
    return path.with_suffix(".holder")


def _say_holder(path: Path, role: str) -> None:
    """Record, while holding the lock at `path`, who holds it: pid, start time and role."""
    _write(_holder_path(path), json.dumps({"pid": os.getpid(), "start": task_io.start_time(os.getpid()),
                                           "role": role}), 0o600)


def _unsay_holder(path: Path) -> None:
    holder = _holder_path(path)
    try:
        if json.loads(holder.read_text(encoding="utf-8")).get("pid") == os.getpid():
            holder.unlink()
    except (OSError, ValueError):
        pass


def lock_holder_role(root) -> "dict":
    """Who holds `root`'s agent lock, as its holder recorded it, only while that process lives with the
    start time it recorded; {} when that cannot be shown."""
    try:
        rec = json.loads(_holder_path(agent_lock_path(root)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if task_io.verify_lineage(rec.get("pid"), rec.get("start")) is True else {}


class agent_lock:
    """The per-agent operation lock: an exclusive flock on agent_lock_path(root), taken by connect,
    install, uninstall and bridge wiring (a launcher passes launch_admission). Nested takes in one thread
    share it; it is waited for up to `wait_s` (AGENT_LOCK_WAIT_S), then Busy; the kernel drops it when
    the process dies, so no stale lock outlives its holder. `release()` is idempotent."""

    def __init__(self, root, wait_s: "float | None" = None):
        self.path, self.wait_s, self.entered = agent_lock_path(root), wait_s, False

    def _key(self):
        return threading.get_ident(), str(self.path)

    def __enter__(self):
        key = self._key()
        held = _AGENT_HELD.get(key)
        if held is not None:
            held[1] += 1
            self.entered = True
            return self
        try:
            fd = _open_agent_lock(self.path)
        except OSError as e:
            raise Busy(f"the agent lock {self.path} cannot be used ({e.strerror or e}); nothing was done")
        deadline = time.monotonic() + (AGENT_LOCK_WAIT_S if self.wait_s is None else self.wait_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise Busy(f"another operation on this agent is in progress (lock {self.path}); wait for it, "
                               "then try again")
                time.sleep(0.1)
        try:
            _say_holder(self.path, "operation")
        except OSError as e:
            _unsay_holder(self.path)
            os.close(fd)
            raise Busy(f"the agent lock {self.path} was taken but its holder could not be recorded "
                       f"({e.strerror or e}); it was released and nothing was done")
        _AGENT_HELD[key] = [fd, 1]
        self.entered = True
        return self

    def release(self) -> None:
        if not self.entered:
            return
        self.entered = False
        held = _AGENT_HELD[self._key()]
        held[1] -= 1
        if held[1] == 0:
            del _AGENT_HELD[self._key()]
            _unsay_holder(self.path)
            os.close(held[0])

    def __exit__(self, *exc):
        self.release()
        return False


def _lock_busy(path) -> bool:
    """Whether some process holds the flock on `path` now; a lock file not there is not held."""
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def agent_lock_busy(root) -> str:
    """`root`'s agent lock when another process holds it now, else '' (nothing is created)."""
    path = agent_lock_path(root)
    return str(path) if _lock_busy(path) else ""


def agent_operation_in_progress() -> str:
    """The agent lock under the agents dir some operation holds now, else ''. Uninstall asks it when no
    config names a root: an operation that later writes a config does so under the operation lock it holds."""
    for path in sorted((Path(_dirs.agents_dir()) / ".locks").glob("*.op")):
        if _lock_busy(path):
            return str(path)
    return ""


def manager_pid(shape: Shape) -> "int | None":
    """The pid the manager runs the job as: systemd's MainPID, launchd's pid (the --launchd shim)."""
    if is_macos():
        r = _sm._run(["launchctl", "print", launchd_service(shape)])
        m = re.search(r"^\s*pid = (\d+)", (r.stdout or "") if _ok(r) else "", re.M)
        return int(m.group(1)) if m else None
    r = _sm._systemctl(("--user", "show", "-p", "MainPID", "--value"), unit=shape.service_name)
    value = (r.stdout or "").strip() if _ok(r) else ""
    return int(value) if value.isdigit() and value != "0" else None


def job_identity(shape: Shape) -> "dict | None":
    """The manager's word for the job's current run, None when it cannot be read: 'pid' (None: no process)
    and that pid's 'start' time; systemd adds its 'invocation' (InvocationID) and 'since' (the main
    process's ExecMainStartTimestampMonotonic, µs). A reused pid never matches a recorded run."""
    if is_macos():
        r = _sm._run(["launchctl", "print", launchd_service(shape)])
        if r is None:
            return None
        if r.returncode != 0:
            gone = "could not find service" in ((r.stderr or "") + (r.stdout or "")).lower()
            return {"pid": None, "start": None, "invocation": "", "since": None, "restarts": False} if gone else None
        m = re.search(r"^\s*pid = (\d+)", r.stdout or "", re.M)
        pid, invocation, since = (int(m.group(1)) if m else None), "", None
        code = re.search(r"^\s*last exit code = (\d+)\s*$", r.stdout or "", re.M)
        killed = re.search(r"^\s*last terminating signal = ", r.stdout or "", re.M)
        keep = shape.keep_alive_on_success
        success = None if not (code or killed) else bool(code) and code.group(1) == "0"
        restarts = None if success is None else True if keep is None else success == keep
    else:
        r = _sm._systemctl(("--user", "show", "-p", "InvocationID,MainPID,ExecMainStartTimestampMonotonic,"
                                                    "ExecMainCode,ExecMainStatus"), unit=shape.service_name)
        if not _ok(r):
            return None
        words = dict(ln.strip().split("=", 1) for ln in (r.stdout or "").splitlines() if "=" in ln)
        main, mono = words.get("MainPID", ""), words.get("ExecMainStartTimestampMonotonic", "")
        if not main.isdigit():
            return None
        pid, invocation = int(main) or None, words.get("InvocationID", "")
        since = int(mono) if mono.isdigit() and mono != "0" else None
        how, status = words.get("ExecMainCode", ""), words.get("ExecMainStatus", "")
        # ExecMainCode 1 is an exit (status: its code), 2/3 a signal; Restart=always but for EXIT_HELD.
        restarts = None if how not in ("1", "2", "3") else not (how == "1" and status == str(EXIT_HELD))
    start = task_io.start_time(pid) if pid else None
    if pid and start is None:
        return None
    return {"pid": pid, "start": start, "invocation": invocation, "since": since, "restarts": restarts}


_GONE, _OTHER = "has exited", "now names another process"


def _signal_exact(pid: int, start: str, sig) -> str:
    """Signal `pid` only while it is the process that started at `start`: '' once sent, else why not.
    Where pidfds exist the check and the signal name one process, so a reused pid is never signalled."""
    fd = None
    try:
        if hasattr(os, "pidfd_open"):
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                return _GONE
            except OSError:
                fd = None
        seen = task_io.start_time(pid)
        if seen is None:
            return _GONE
        if seen != start:
            return _OTHER
        if fd is not None:
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)
        return ""
    except ProcessLookupError:
        return _GONE
    except OSError as e:
        return f"could not be signalled ({e.strerror or e})"
    finally:
        if fd is not None:
            os.close(fd)


def _runs(pid: int, start: str) -> bool:
    """Whether that very process still runs (an exited one awaiting its reaper does not)."""
    try:
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(int(pid))], capture_output=True, text=True,
                           env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"}, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    state = r.stdout.strip()
    if not state or state.startswith("Z"):
        return False
    return task_io.verify_lineage(pid, start) is not False


def _await_exit(pid: int, start: str, bound: float) -> bool:
    deadline = time.monotonic() + bound
    while _runs(pid, start):
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_S)
    return True


def _parent_pid(pid) -> "int | None":
    try:
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(int(pid))], capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def launch_admission(root, state: "dict | None" = None, wait_s: "float | None" = None) -> "tuple[int | None, str]":
    """(fd, '') once a launcher holds the agent lock: it waits (polling, never blocking) up to `wait_s`
    (LAUNCH_WAIT_S) for an operation holding it to end, then keeps the fd until it holds the root
    (end_admission). An operation that starts the job releases the lock before it waits for the
    launcher, so the launcher acts only after that operation is over. A stop recorded in `state` ends
    the wait at once. Else (None, why)."""
    path = agent_lock_path(root)
    wait = LAUNCH_WAIT_S if wait_s is None else wait_s
    deadline = time.monotonic() + wait
    while True:
        if state is not None and state.get("sig") is not None:
            return None, "stopped while waiting for the agent lock"
        try:
            fd = _open_agent_lock(path)
        except OSError as e:
            return None, f"the agent lock {path} cannot be used ({e.strerror or e})"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
        else:
            try:
                _say_holder(path, "launcher")
            except OSError as e:
                _unsay_holder(path)
                os.close(fd)
                return None, (f"the agent lock {path} was taken but its holder could not be recorded "
                              f"({e.strerror or e}); it was released and the launcher does not act on the root")
            return fd, ""
        if time.monotonic() >= deadline:
            return None, (f"an operation on this agent held {path} for longer than {wait:.0f} s; the launcher does "
                          "not act on the root, and the manager starts it again")
        time.sleep(0.1)


def end_admission(fd: "int | None", root=None) -> None:
    """Drop the agent lock admission kept, once the launcher holds the root (or gave up)."""
    if fd is not None:
        if root is not None:
            _unsay_holder(agent_lock_path(root))
        os.close(fd)


def agent_lock_held(root) -> bool:
    """Whether this thread holds the agent lock for `root` (an outer operation settles its start)."""
    return (threading.get_ident(), str(agent_lock_path(root))) in _AGENT_HELD


def install(shape: Shape, values: dict, root: str, revise=None, precheck=None, holder=None, root_id=None) -> int:
    """`revise(old_config, values) -> values` runs once the job is stopped and the root proven free,
    so a value that may only change over a quiescent root (a session id) is decided there.
    `precheck(root) -> problem` is the launcher's own refusal of the root, asked before anything moves.
    `holder(root, record)` names who holds the root in the closing line, in the shape's own words.
    `root_id`, connect's identity of the root it wrote the seat for, makes it connect's install
    (_connect_install_locked), which never stops, disables or restarts a job. A job it starts is settled
    (await_started) once the agent lock is released, by this call or by the operation holding it."""
    try:
        with agent_lock(root), operation_lock(shape):
            try:
                if root_id is not None:
                    rc = _connect_install_locked(shape, values, root, revise, precheck, holder, root_id)
                else:
                    rc = _install_locked(shape, values, root, revise, precheck, holder)
            except BaseException:
                abort_pending(root)
                raise
    except Busy as e:
        return _refuse(str(e))
    return settle(root, rc)


def launcher_log(shape: Shape) -> str:
    """Where the launcher's own lines go: the plist's log file, or the unit's journal."""
    return str(log_path(shape)) if is_macos() else f"journalctl --user -u {shape.service_name}"


CONNECT_HOLDER = "connect"


def under_root(shape: Shape, root: str, act, precheck=None) -> "tuple[object, str]":
    """(act(owner), '') run while this process holds `root`'s lock as `owner`, taken only while no job of
    `shape` runs and the root is free, so nothing is ever stopped for it; act binds itself to owner's root
    (root_is_held). A running or unreadable job, a held root, a `precheck()` refusal or a root another
    process takes first is (None, why), and act never runs."""
    try:
        with operation_lock(shape):
            problem = active_job_problem(shape) or _free_root_problem(root) or (precheck() if precheck else "")
            if problem:
                return None, problem
            Path(root).mkdir(parents=True, exist_ok=True)
            try:
                owner = acquire_lock(root, CONNECT_HOLDER)
            except LockRefused as e:
                return None, f"{root} was taken by another process first ({e.line})"
            try:
                return act(owner), ""
            finally:
                release_lock(owner)
    except Busy as e:
        return None, str(e)


def active_job_problem(shape: Shape, verb: str = "connect") -> str:
    """'' unless `shape`'s job runs or its state cannot be read: `verb` (connect, or install --token-stdin)
    writes a seat only for a stopped agent, so a credential rotation is stop, then `verb`."""
    state = manager_state(shape)
    if state == "unknown":
        return (f"{job_name(shape)}'s state cannot be read; {verb} writes the seat only while it is stopped: "
                f"stop it ({stop_command(shape)}), then {verb} again")
    if state != "active":
        return ""
    served = (owned_config(shape)[0] or {}).get("ROOT") or "an unrecorded root"
    return f"{job_name(shape)} is running for {served}; stop it first ({stop_command(shape)}), then {verb} again"


def _free_root_problem(root: str) -> str:
    state = lock_held(root)
    return "" if state == "free" else f"{root} is {holder_line(root)}; stop what holds it, then connect again"


def stop_started(shape: Shape, root: str) -> str:
    """'' once the job this connect's install started is stopped (_undo_start's rule: under the agent lock,
    only the run its own start began, while its unit holds the bytes install published); anything else is
    left, with the command that stops it."""
    pending = pending_start(shape)
    if pending is not None:
        _PENDING[threading.get_ident()].remove(pending)
        line = _undo_start(pending)
        return "" if STOPPED in line else line
    started = _STARTED.get(shape.job)
    if started is None:
        return (f"no job started by this connect was recorded, so {job_name(shape)} was left as it is: stop it by "
                f"hand ({stop_command(shape)})")
    line = _undo_start(started)
    if STOPPED not in line:
        return line
    _STARTED.pop(shape.job, None)
    return ""


def dir_identity(path) -> "tuple | None":
    """(st_dev, st_ino) of the directory `path` names (a link is not followed), else None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None


def held_identity(owner) -> tuple:
    """(st_dev, st_ino) of the root `owner` holds open."""
    return _fdid(owner.root_fd)


def _root_lock(shape: Shape, root: str) -> "tuple[str, str, bool]":
    """('' or why the root may not be taken, the manager state probed, whether it is held by `shape`'s
    own job on it): held by anything else, or unprobeable, refuses."""
    state, manager = lock_held(root), manager_state(shape)
    if state == "unknown" or manager == "unknown":
        return f"{root} is {holder_line(root)} and {job_name(shape)} is {manager}", manager, False
    if state == "held" and manager != "active":
        rec = lock_holder(root)
        who = f"launcher pid {rec['pid']}" if rec.get("live") else "an unrecorded holder; lsof the lock file"
        return (f"{root} is held by a session no job of {job_name(shape)} manages ({who}); stop it, then run "
                "install again"), manager, False
    if state == "held":
        return _managed_here(shape, root), manager, True
    return "", manager, False


def _managed_here(shape: Shape, root: str) -> str:
    """'' only when the active job's recorded root is `root` and the lock's record is live and names
    this shape and install; an unreadable config, another root, a stale record or another holder refuse."""
    cfg, problem = owned_config(shape)
    if problem:
        cfg, problem = _repairable(shape, root, problem)
    managed = (cfg or ({} if problem else recovered_config(shape))).get("ROOT", "")
    rec = lock_holder(root)
    same = rec.get("install_id") == install_id() or _REPLACING.get(threading.get_ident(), False)
    ours = rec.get("live") is True and rec.get("adapter") == shape.name and same
    if problem or managed != root or not ours:
        who = ("a holder with no live record" if rec.get("live") is not True else f"{rec.get('adapter')} pid "
               f"{rec.get('pid')}" + ("" if rec.get("install_id") == install_id() else " of another install"))
        return (f"{root} is held by {who} while {job_name(shape)} is active for "
                f"{managed or 'no recorded work root'}; stop that session, then run install again")
    if rec.get("install_id") != install_id():
        # Taken over only when stopping the job is what frees the root: a holder the manager does not run (a
        # session started by hand, one left by a recovery) would outlive the stop.
        launcher, job, runs = _run_by_job(shape, root, rec)
        if not runs:
            return (f"{root} is held by {rec.get('adapter')} pid {launcher} of another install, which is not the "
                    f"process {job_name(shape)} runs as ({job or 'none'}); nothing was stopped")
    return ""


def _install_locked(shape: Shape, values: dict, root: str, revise=None, precheck=None, holder=None) -> int:
    """A quiescent replacement: both files owned, the same root as before, no orphan on it, the job
    stopped and absent, the root free; only then the files, the start, and the fresh holder."""
    conf, sup, marker = config_path(shape), supervisor_path(shape), supervisor_marker(shape)
    old, problem = owned_config(shape)
    if problem:
        old, problem = _repairable(shape, root, problem)
        if not problem:
            print(f"repairing: {config_path(shape)}, which no longer loads")
    if problem:
        return _refuse(problem)
    old = old or {}
    unit_text, problem = owned_text(sup, marker, "supervisor file")
    if problem:
        return _refuse(problem)
    if old.get("ROOT") and old["ROOT"] != root:
        return _refuse(f"the work root is {old['ROOT']}, not {root}; run {uninstall_command(shape)}, then "
                       f"{job_command(shape, 'install')}")
    problem = precheck(root) if precheck is not None else ""
    if problem:
        return _refuse(f"{problem}; nothing was applied")
    unit, problem = render_supervisor(shape, root=root)
    if problem:
        return _refuse(problem)
    problem, manager, _held = _root_lock(shape, root)
    if problem:
        return _refuse(f"{problem}; nothing was applied")
    before = lock_holder(root)
    mark_mutated()
    if unit_text is not None or manager != "absent":
        problem = stop_supervisor(shape)
        if problem:
            return _refuse(f"{problem}; its stop was asked for and nothing else was applied")
        print(f"stopped: {job_name(shape)}")
    problem = _await_free(root)
    if problem:
        return _refuse(f"{problem} after the stop; {job_name(shape)} was stopped and nothing else was applied")
    if revise is not None:
        values = revise(old, values)
    for key in ("INBOX_DIR", "RESULTS_DIR"):
        Path(values[key]).mkdir(parents=True, exist_ok=True)
    _write(conf, render_config(shape, dict(values, ROOT=root)), 0o600)
    _write(sup, unit, 0o644)
    print(f"{'installed' if not old else 'changed' if old != dict(values, ROOT=root) else 'rewritten'}: {conf}")
    print(f"installed: {sup}")
    problem = _start_pending(shape, root, before, True, unit, None, holder,
                             f"; run {uninstall_command(shape)}, then {job_command(shape, 'install')}")
    if problem:
        return _refuse(f"{problem}; the managed launcher did not acquire {root}; run {uninstall_command(shape)}, "
                       f"then {job_command(shape, 'install')}")
    return 0


def _repairable(shape: Shape, root: str, problem: str) -> "tuple[dict | None, str]":
    """install's own marked config that no longer loads, read line by line, when the root it and the job's unit
    record is `root` (at least one records it): install rewrites it whole. Else (None, `problem`)."""
    text, why = owned_text(config_path(shape), shape.marker, "config")
    if why or text is None:
        return None, problem
    cfg = read_config_lenient(config_path(shape))
    if _recorded_roots(shape, cfg) != {root}:
        return None, problem
    return dict(cfg, ROOT=root), ""


def _recorded_roots(shape: Shape, cfg: dict) -> set:
    """Every root the job records: its config's (read line by line) and its own marked unit's."""
    return {r for r in (cfg.get("ROOT", ""), unit_root(shape)) if r}


def proven_record(shape: Shape, root: str) -> "tuple[dict, str]":
    """(what `shape`'s install recorded, '') only once it is proven this job's on `root`, before any recorded path
    or option is read for use: a marked config whose every recorded root is `root`, or with no config, what
    recovered_config proves. ({}, '') when nothing is recorded; ({}, why) when the record is not proven."""
    conf = config_path(shape)
    if not os.path.lexists(conf):
        cfg = recovered_config(shape)
        return (cfg, "") if not cfg or cfg.get("ROOT") == root else \
            ({}, f"what its bridge records serves {cfg.get('ROOT')}, not {root}")
    text, problem = owned_text(conf, shape.marker, "config")
    if problem or text is None:
        return {}, problem or f"{conf} could not be read"
    cfg = read_config_lenient(conf)
    roots = _recorded_roots(shape, cfg)
    if roots != {root}:
        return {}, (f"{conf} and its unit record the root {', '.join(sorted(roots)) or 'nowhere'}, not {root}; fix or "
                    f"remove it by hand (rm {shlex.quote(str(conf))})")
    return cfg, ""


def _connect_install_locked(shape: Shape, values: dict, root: str, revise, precheck, holder, root_id) -> int:
    """connect's install: it never stops, disables or restarts a job. It refuses, touching nothing, while
    the job runs (one that started after the seat was written already has the new seat), when the root is
    no longer `root_id` or is held, and when its config or unit exists with other bytes than it would write
    (changing a definition is install's, not connect's); it writes only what is absent, starts the job only
    if inactive, and stops only the job it started if that launcher holds another directory."""
    conf, sup, marker = config_path(shape), supervisor_path(shape), supervisor_marker(shape)
    old, problem = owned_config(shape)
    if problem:
        return _refuse(problem)
    old = old or {}
    _text, problem = owned_text(sup, marker, "supervisor file")
    if problem:
        return _refuse(problem)
    if old.get("ROOT") and old["ROOT"] != root:
        return _refuse(f"the work root is {old['ROOT']}, not {root}; run {uninstall_command(shape)}, then "
                       f"{job_command(shape, 'install')}")
    problem = precheck(root) if precheck is not None else ""
    if problem:
        return _refuse(f"{problem}; nothing was applied")
    unit, problem = render_supervisor(shape, root=root)
    if problem:
        return _refuse(problem)
    state = manager_state(shape)
    if state in ("active", "unknown"):
        return _refuse(f"{job_name(shape)} is {'running' if state == 'active' else 'in a state that cannot be read'}"
                       " (it started after the seat was written); connect stops nothing, so a running job keeps "
                       "the seat it has read; nothing was applied")
    if dir_identity(root) != root_id:
        return _refuse(f"{root} is no longer the directory connect wrote the seat for (it was replaced); nothing "
                       "was applied")
    if lock_held(root) != "free":
        return _refuse(f"{root} is {holder_line(root)}; nothing was applied")
    if revise is not None:
        values = revise(old, values)
    files = ((conf, render_config(shape, dict(values, ROOT=root)), 0o600), (sup, unit, 0o644))
    for path, text, _mode in files:
        now, problem = file_text(path, "file")
        if problem or (now is not None and now != text):
            return _refuse(problem or f"{path} differs from what connect would write; connect changes no job's "
                           f"definition: run {job_command(shape, 'install')} to change it; nothing was applied")
    for key in ("INBOX_DIR", "RESULTS_DIR"):
        Path(values[key]).mkdir(parents=True, exist_ok=True)
    mark_mutated()
    for path, text, mode in files:
        problem = _publish_noclobber(path, text, mode)
        if problem:
            return _refuse(f"{problem}; connect changes no job's definition: run {job_command(shape, 'install')} to change "
                           "it; nothing more was applied")
    problem = _start_pending(shape, root, lock_holder(root), False, unit, root_id, holder, "")
    if problem:
        return _refuse(f"{problem}; the managed launcher did not acquire {root}")
    return 0


_PENDING: dict = {}
_MUTATED: dict = {}


_REPLACING: dict = {}


def replace_option(p):
    """--replace-install on an install: for an app that updated and now runs another copy of this package."""
    p.add_argument("--replace-install", action="store_true",
                   help="take this agent's job over from another install of ag2-sparrow on this computer (an "
                        "updated app's new environment): the session that install started is stopped through the "
                        "manager and started again from this one. Without it such a session is refused")
    return p


def take_over(args) -> None:
    """This install invocation's word on --replace-install, read where the root's holder is judged
    (_managed_here): the holder must still be this adapter's live session on the job's own recorded root."""
    _REPLACING[threading.get_ident()] = bool(getattr(args, "replace_install", False))


def begin_operation() -> None:
    """A new install invocation on this thread: no session or bridge of it has been touched yet."""
    _MUTATED[threading.get_ident()] = False


def mark_mutated() -> None:
    """Called just before this invocation first stops, writes or starts a session or bridge: only from here does a
    failure owe the bridge reconciliation (cb.orphan_bridge)."""
    _MUTATED[threading.get_ident()] = True


def mutated() -> bool:
    return _MUTATED.get(threading.get_ident(), False)
START_SEEN_S = 5.0      # a manager may report no main pid just after a start it accepted
LATE_S = 15.0           # one more look for a launcher that nothing stopped: past launchd's 10 s before a restart


def _start_pending(shape: Shape, root: str, before: dict, restart: bool, unit: str, root_id, holder,
                   advice: str) -> str:
    """Start `shape`'s job as the last step of an operation that holds the agent lock: its launcher waits
    in launch_admission until that lock is released, and the start is settled then (await_started), never
    while the lock is held. '' or the manager's refusal."""
    prior = job_identity(shape)
    seen: dict = {}
    problem = start_supervisor(shape, restart=restart, seen=seen)
    if not problem:
        ident, why = _own_run(shape, prior, seen)
        _PENDING.setdefault(threading.get_ident(), []).append(
            {"shape": shape, "root": root, "before": before, "unit": unit.encode("utf-8"), "root_id": root_id,
             "holder": holder, "advice": advice, "undo": [], "ident": ident, "owned": ident is not None,
             "why": why})
    return problem


def _own_run(shape: Shape, prior: "dict | None", seen: dict) -> "tuple[dict | None, str]":
    """(the run, '') only when it provably began inside this operation's own start call: launchd's
    bootstrap loaded the job (it refuses a loaded one), and the run is the first pid it shows; systemd's
    run is a new invocation whose main process started between the call's two clocks. The pid is polled
    for (a manager may show none at first); anything ambiguous is (None, why), never ours."""
    if not seen.get("by_call"):
        return None, "was already running when this operation asked for it"
    deadline = time.monotonic() + START_SEEN_S
    while True:
        now = job_identity(shape)
        if now is not None and now["pid"] is not None:
            break
        if time.monotonic() >= deadline:
            return None, f"showed no process within {START_SEEN_S:.0f} s of this operation's start"
        time.sleep(POLL_S)
    if is_macos():
        return now, ""
    fresh = now["invocation"] and now["invocation"] != (prior or {}).get("invocation")
    if fresh and now["since"] is not None and seen["t0"] <= now["since"] <= seen["t1"]:
        return now, ""
    if not fresh or (now["since"] is not None and now["since"] < seen["t0"]):
        return None, "was already running when this operation asked for it"
    return None, f"runs an invocation (pid {now['pid']}) that did not begin inside this operation's start"


def abort_pending(root) -> None:
    """On an exception, while still holding `root`'s agent lock: undo every start this thread left pending
    for it (_undo_start's rule), so none outlives the operation unsettled."""
    mine = _PENDING.get(threading.get_ident(), [])
    for p in [p for p in mine if p["root"] == root]:
        mine.remove(p)
        print(f"error: the operation failed after it started {job_name(p['shape'])}; {_undo_start(p)}", file=sys.stderr)


def pending_start(shape: Shape) -> "dict | None":
    """The start this thread's operation made for `shape` and has not settled yet."""
    return next((p for p in _PENDING.get(threading.get_ident(), []) if p["shape"].job == shape.job), None)


def settle(root, rc: int) -> int:
    """`rc`, then, once this thread no longer holds `root`'s agent lock, every start it left pending
    settled (await_started); while an outer operation still holds the lock it settles them instead."""
    if agent_lock_held(root):
        return rc
    settled = await_started()
    return rc or settled


def await_started() -> int:
    """0 once every pending start has a fresh launcher of its own on its root and what waited on it ran, else
    1 (EXIT_UNUSABLE when only what waited failed: _then). The wait runs
    without the agent lock; a failure is decided and undone only under it (so no launcher can be between
    admission and the root), after one more look when nothing stopped the launcher (_undo_unless_it_comes); when
    the lock stays busy nothing is stopped and what is left is reported."""
    failed = 0
    for p in _PENDING.pop(threading.get_ident(), []):
        shape, root = p["shape"], p["root"]
        rec = _fresh_holder(shape, root, p["before"])
        why = _holder_problem(shape, root, rec, p)
        undone = ""
        if why:
            rec, why, undone = _undo_unless_it_comes(p, why)
        if why:
            failed = 1
            print(f"error: {why}{p['advice']}; {undone}", file=sys.stderr)
            continue
        failed = max(failed, _then(shape, root, p.get("then", ())))
        _STARTED[shape.job] = dict(p, undo=[], then=[], failed=[])
        linger(shape)
        holder = p["holder"]
        print(f"the managed launcher acquired the expected root: {root} "
              f"({holder(root, rec) if holder is not None else 'launcher pid %s' % rec['pid']})")
    return failed


def _undo_unless_it_comes(p: dict, why: str) -> "tuple[dict | None, str, str]":
    """(its holder, '', '') when the launcher came after all, else (None or who holds the root, why, what was undone).
    A launcher waits at the agent lock, so a look under it is the last word only once the run is stopped. When nothing
    was (its manager may start the job again), or the launcher itself has the lock, one more look follows without the
    lock, and only then the withdrawal."""
    shape, root = p["shape"], p["root"]
    rec, stop, last = None, None, False

    def look(wait_s: float) -> "tuple[dict | None, str]":
        found = _fresh_holder(shape, root, p["before"], wait_s=wait_s)
        return found, _holder_problem(shape, root, found, p)
    while True:
        try:
            with agent_lock(root):
                rec, why = look(0)
                if not why:
                    return rec, "", ""
                if stop is None:
                    stop = _stop_own(p)
                line, stopped, ours = stop
                if stopped is not False or last:
                    # A session that never held its root gets no bridge: what waited on it is withdrawn.
                    undone = (_undone(p) if ours else "") + line
                    return rec, why, undone + "".join(f"; {said}" for said in (f() for f in p.get("failed", ())) if said)
        except Busy:
            # Nobody on record: a launcher that has just let the lock go, since it holds the root by now.
            if last or lock_holder_role(root).get("role", "launcher") != "launcher":
                return rec, why, _left_unlocked(p)
        last = True
        rec, why = look(LATE_S)
        if not why:
            return rec, "", ""


def _then(shape: Shape, root: str, steps) -> int:
    """What waited for the session to hold its root (its bridge's start), under the agent lock: 0, or
    EXIT_UNUSABLE said (the session is installed, its bridge is not)."""
    for step in steps:
        try:
            with agent_lock(root):
                problem = step()
        except Busy as e:
            problem = str(e)
        if problem:
            print(f"error: {job_name(shape)} holds {root}, but its bridge is not installed: {problem}; run "
                  f"{job_command(shape, 'install')} again", file=sys.stderr)
            return EXIT_UNUSABLE
    return 0


def _run_by_job(shape: Shape, root: str, rec: dict) -> "tuple[object, object, bool]":
    """(the holder's launcher pid, the pid the manager runs the job as, whether that job is what holds the
    root): the launcher itself, its parent, or the launcher whose run spawned the holder."""
    launcher = rec.get("owner_pid", rec.get("pid"))
    job = manager_pid(shape)
    spawner = _spawning_launcher(shape, root, rec) if job is not None and job not in (launcher, _parent_pid(launcher)) \
        else None
    return launcher, job, job is not None and job in (launcher, _parent_pid(launcher), spawner,
                                                      _parent_pid(spawner) if spawner else None)


def _holder_problem(shape: Shape, root: str, rec, p: dict) -> str:
    if rec is None:
        return (f"the managed launcher did not acquire {root} within {CONFIRM_TIMEOUT_S:.0f} s ({holder_line(root)}); "
                f"its refusal is in {launcher_log(shape)}")
    launcher, job, runs = _run_by_job(shape, root, rec)
    if not runs:
        return (f"the launcher holding {root} (pid {launcher}) is not the process {job_name(shape)} runs as "
                f"({job or 'none'}); it was not started by this operation")
    if p["root_id"] is not None and dir_identity(root) != p["root_id"]:
        return (f"the launcher did not hold {root} as the directory connect wrote the seat for (it was replaced "
                "while the job started)")
    return ""


def _spawning_launcher(shape: Shape, root: str, rec: dict) -> "int | None":
    """The launcher whose run spawned the holder, from the shape's own proof (None without one), polled
    briefly: the launcher records its run just after the holder may already have taken the root."""
    if shape.holder_launcher is None:
        return None
    deadline = time.monotonic() + START_SEEN_S
    while True:
        found = shape.holder_launcher(root, rec)
        if found is not None or time.monotonic() >= deadline:
            return found
        time.sleep(POLL_S)


def _left_unlocked(p: dict) -> str:
    """No cleanup runs without the agent lock: what is left, and the command that stops it."""
    shape, holder = p["shape"], lock_holder_role(p["root"])
    who = f"{holder.get('role', 'an unrecorded holder')} pid {holder.get('pid', '?')}"
    return (f"another operation holds the agent lock ({who}), so nothing was stopped; {job_name(shape)} is left "
            f"as it is (manager {manager_detail(shape)}): stop it by hand if it should not run ({stop_command(shape)})")


def _same_run(now: "dict | None", ident: dict) -> bool:
    return now is not None and all(now[k] == ident[k] for k in ("pid", "start", "invocation"))


def _undone(p: dict) -> str:
    """The undo steps of what the operation did after its start, run: the lines they say."""
    return "".join(f"{line}; " for line in (undo() for undo in p["undo"]) if line)


def _undo_start(p: dict) -> str:
    """_stop_own, and the operation's own undo steps when the job was still its own: the line saying what was done."""
    line, _stopped, ours = _stop_own(p)
    return (_undone(p) if ours else "") + line


def _stop_own(p: dict) -> "tuple[str, bool | None, bool]":
    """Under the agent lock only, while the unit on disk is the one this operation published and the
    manager still runs the run its own start began (re-verified just before the signal): ask exactly that
    run to retire. No step names the job to its manager, so no other start is ever stopped; what such a
    step would remove is left, with the command. (what to say; whether it was stopped, None when its unit is
    another's by now; whether it was still this operation's own run)."""
    shape = p["shape"]
    by_hand = f"stop it by hand ({stop_command(shape)})"
    if not agent_lock_held(p["root"]):
        return (f"this operation does not hold the agent lock, so nothing was stopped; {job_name(shape)} is left as "
                f"it is (manager {manager_detail(shape)}): {by_hand} if it should not run"), False, False
    if not p["owned"]:
        return (f"{job_name(shape)} {p['why']}, so it is not this operation's and was left as it is: "
                f"{by_hand} if it should not run"), False, False
    try:
        unit_now = supervisor_path(shape).read_bytes()
    except OSError:
        unit_now = None
    if unit_now != p["unit"] or not _same_run(job_identity(shape), p["ident"]):
        return (f"{job_name(shape)} is no longer the job this connect started (its unit or launcher changed), so "
                f"it was left as it is: {by_hand}"), None if unit_now != p["unit"] else False, False
    problem = _retire_run(shape, p["ident"])
    if problem:
        return (f"{job_name(shape)} could not be stopped ({problem}): {by_hand}, or remove it with "
                f"{uninstall_command(shape)}"), False, True
    left = f"it stays installed and starts again at your next login: {uninstall_command(shape)} removes it"
    print(f"stopped: {job_name(shape)} (the job this operation started, pid {p['ident']['pid']}); {left}")
    return f"{job_name(shape)}, {STOPPED}; {left}", True, True


STOPPED = "the job this operation started, was stopped"
RETIRE_REPEAT_S = 0.5


def _retire_run(shape: Shape, ident: dict) -> str:
    """'' once the run `ident` names has retired (signalled by pid, its start rechecked) and the manager
    shows no run after it and no restart due; else why not. A run that does not retire within the bound is left."""
    pid, start = ident["pid"], ident["start"]
    why = _signal_exact(pid, start, RETIRE_SIGNAL)
    if why:
        return f"pid {pid} {why}; nothing was signalled"
    deadline = time.monotonic() + shape.stop_timeout_s
    while not _await_exit(pid, start, RETIRE_REPEAT_S):
        if time.monotonic() >= deadline:
            return f"pid {pid} did not retire within {shape.stop_timeout_s} s"
        _signal_exact(pid, start, RETIRE_SIGNAL)
    # Asked once: a launcher has one thread. With more, its manager may still name it while they end.
    after = job_identity(shape)
    if after is None:
        return f"its state after pid {pid} retired cannot be read"
    if after["pid"] is not None:
        return f"pid {pid} retired, but the job runs again as pid {after['pid']}, which this operation did not start"
    if after.get("restarts") is None:
        return f"pid {pid} ended, but how it ended cannot be read, so its manager may start the job again"
    if after["restarts"]:
        return (f"pid {pid} ended with an exit its manager restarts, not as a retirement, so the job starts "
                "again after its restart delay")
    return ""


_STARTED: dict = {}


def _publish_noclobber(path: Path, text: str, mode: int) -> str:
    """`text` at `path` only if nothing is there: a private temp linked into place, which fails rather
    than replace a file; a writer that lost the race accepts identical bytes and refuses others."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        try:
            os.link(tmp, path)
            print(f"installed: {path}")
            return ""
        except FileExistsError:
            now, problem = file_text(path, "file")
            return problem if problem else "" if now == text else f"{path} appeared with other bytes than connect's"
        except OSError as e:
            return f"{path} could not be published ({e.strerror or e})"
    finally:
        os.unlink(tmp)


# ── run and debug-run ────────────────────────────────────────────────────────

def _is_link(name: str, dir_fd: int) -> bool:
    """O_NOFOLLOW on a link reads ELOOP on Linux and ENOTDIR with O_DIRECTORY on macOS: ask lstat instead."""
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def managed_problem(shape: Shape, environ=None) -> str:
    """'' when the manager's marker is in the environment, else the one line `run` refuses with. The
    gate guards against an accidental hand start inside the manager's teardown window; it is not a
    security boundary."""
    base = os.environ if environ is None else environ
    if base.get(MANAGED_VAR) == "1":
        return ""
    by_hand = " or ".join(job_command(j, shape.hand_verb) for j in installed_jobs(shape)) or \
        job_command(shape, shape.hand_verb)
    return (f"{shape.command} run is the manager's entrypoint ({MANAGED_VAR}=1 in the unit's environment); "
            f"by hand, run {by_hand}")


def stop_state() -> dict:
    return {"child": None, "pidfd": None, "sig": None, "installed": None, "retire": False}


def stop_handlers(state: dict) -> dict:
    """SIGTERM and SIGINT as one stop path, installed directly over the inherited dispositions (an
    inherited SIG_IGN is replaced; no SIG_DFL step, so no window with a default action). The handler
    only records the first signal: terminate, kill, wait and release are the main loop's. An inherited
    SIGCHLD=SIG_IGN would let the kernel reap the child before wait() could: reset to SIG_DFL."""
    def on_stop(signum, frame):
        state["sig"] = state["sig"] or signum
        state["retire"] = state.get("retire") or signum == RETIRE_SIGNAL
    before = {sig: signal.signal(sig, on_stop) for sig in (signal.SIGTERM, signal.SIGINT, RETIRE_SIGNAL)}
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        before[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    state["installed"] = True
    return before


def retired(state: dict, rc: int, retry: int = EXIT_RETRY) -> int:
    """A run asked to retire (RETIRE_SIGNAL) that ended without asking to be retried (`retry`, the caller's
    retry code) exits EXIT_HELD, so its manager does not start it again; any other run keeps `rc`."""
    return EXIT_HELD if state.get("retire") and rc != retry else rc


def restore_handlers(state: dict, before: dict) -> None:
    for sig, handler in before.items():
        signal.signal(sig, handler)
    state["installed"] = None


def _signal(child, pidfd, sig) -> None:
    """Only the unreaped direct child: through the pidfd when one is open, else the Popen handle (which
    guards a reaped child itself). Never a bare number, never a group, nothing once wait() returned."""
    if child.returncode is not None:
        return
    if pidfd is None:
        child.send_signal(sig)
        return
    try:
        signal.pidfd_send_signal(pidfd, sig)
    except ProcessLookupError:
        pass


def _run_until_end(child, pidfd, state: dict) -> "int | None":
    """Poll until the child ends; the first recorded stop terminates it, the grace expiring kills it;
    None when the kill is not confirmed within the bound."""
    stop_at = None
    while True:
        if state["sig"] is not None and stop_at is None:
            _signal(child, pidfd, signal.SIGTERM)
            stop_at = time.monotonic() + TERM_GRACE_S
        try:
            return child.wait(timeout=POLL_S)
        except subprocess.TimeoutExpired:
            if stop_at is not None and time.monotonic() > stop_at:
                _signal(child, pidfd, signal.SIGKILL)
                try:
                    return child.wait(timeout=REAP_BOUND_S)
                except subprocess.TimeoutExpired:
                    return None


def debug_adapter(shape: Shape) -> str:
    return shape.name + DEBUG_SUFFIX


def hold_and_supervise(shape: Shape, root: str, state: dict, prepare, spawn, supervise, reap, label: str, noun: str,
                       child_noun: str = "", started=None, adapter: str = "", acquired=None) -> int:
    """The holder's one sequence, in `label`'s words: take the root as `adapter` (the shape's name unless a
    hand launcher says otherwise; another holder is EXIT_HELD, any other refusal EXIT_UNUSABLE), then
    `acquired()` (a hand launcher releases its operation lock there, the check-then-acquire done),
    refuse a `tasks` symlink, `prepare(owner, root) -> (ctx, problem)` (it may raise LockRefused), stop
    before start as 128+signal, read the record, `spawn(ctx) -> child` (OSError is the refusal), attach
    the child as the consumer by its pid and start time, `started(child)` once attached, then
    `supervise(child) -> int`; any failure between spawn and attach is `reap(child)` and "no consumer".
    The lock is released with the holder; a release refused for a live consumer is said in one line.
    Every `task_io` step is looked up at call time."""
    child_noun = child_noun or noun

    def refuse(line: str) -> int:
        print(f"{label}: refusing to start: {line}", file=sys.stderr)
        return EXIT_UNUSABLE
    admitted, problem = launch_admission(root, state)
    if problem:
        if acquired is not None:
            acquired()
        if state.get("sig") is not None:
            print(f"{label}: stopped before the {noun} started", file=sys.stderr)
            return 128 + state["sig"]
        print(f"{label}: refusing to start: {problem}", file=sys.stderr)
        return EXIT_RETRY
    try:
        owner = task_io.acquire_lock(root, adapter or shape.name, retry_s=ACQUIRE_RETRY_S)
    except LockRefused as e:
        end_admission(admitted, root)
        if acquired is not None:
            acquired()
        print(e.line, file=sys.stderr)
        return EXIT_HELD if e.code == 3 else EXIT_UNUSABLE
    end_admission(admitted, root)
    if acquired is not None:
        acquired()
    try:
        if state["sig"] is not None:
            print(f"{label}: stopped before it touched the root", file=sys.stderr)
            return 128 + state["sig"]
        if _is_link("tasks", owner.root_fd):
            return refuse("tasks/ under the held root is a symlink, not a directory")
        try:
            ctx, problem = prepare(owner, root)
        except LockRefused as e:
            print(e.line, file=sys.stderr)
            return EXIT_HELD if e.code == 3 else EXIT_UNUSABLE
        if problem:
            return refuse(problem)
        if state["sig"] is not None:
            print(f"{label}: stopped before the {noun} started", file=sys.stderr)
            return 128 + state["sig"]
        expected = task_io.holder_record_bytes(owner)
        try:
            child = spawn(ctx)
        except OSError as e:
            return refuse(f"the {noun} could not be spawned ({e.strerror or e})")
        try:
            start = task_io.start_time(child.pid)
            if start is None:
                raise LockRefused(2, f"the {child_noun}'s start time is unreadable")
            task_io.attach_consumer(owner, expected, child.pid, start)
            if started is not None:
                started(child)
        except Exception as e:     # holder_lock.LockError arrives as Exception here
            reap(child)
            return refuse(f"no consumer: {e}")
        return supervise(child)
    finally:
        if not task_io.release_lock(owner):
            print(f"{label}: the {noun} may still be alive; the root stays held by it and this flock until exit",
                  file=sys.stderr)


def supervise_child(child, state: dict, label: str, noun: str) -> int:
    """Wait for the direct child; a recorded stop terminates it, bounded, then kills; its exit code."""
    state["child"] = child
    rc = _run_until_end(child, None, state)
    if rc is None:
        print(f"{label}: the {noun} did not die within the bound; the manager's to clean", file=sys.stderr)
        return 128 + state["sig"]
    if state["sig"] is not None:
        return 128 + state["sig"]
    return rc


def kill_and_reap(child) -> None:
    """A child that may never be attached: kill, then reap within the bound."""
    try:
        child.kill()
    except OSError:
        pass
    try:
        child.wait(timeout=REAP_BOUND_S)
    except subprocess.TimeoutExpired:
        pass


# ── the launchd entry shim ───────────────────────────────────────────────────

def launchd_exit(rc: int) -> int:
    """The entry shim's table: logical 75 is terminal (exit 0, launchd stops respawning); every other
    return, and any signal death, is non-zero so launchd respawns after the throttle."""
    if rc == EXIT_HELD:
        return 0
    if rc <= 0:
        return 1
    return rc


def run_launchd(child_argv: list, popen=subprocess.Popen) -> int:
    """`run --launchd`: the launcher as a child, the stop signals forwarded, its outcome mapped."""
    child = popen(child_argv)
    forwarded = []

    def forward(signum, frame):
        if child.poll() is None:
            child.send_signal(signum)
            forwarded.append(signum)
    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT, RETIRE_SIGNAL)}
    try:
        rc = child.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return launchd_exit(rc)


def run_child_argv(shape: Shape, module: str) -> list:
    """The launcher the shim runs: the console script with `run`, else this interpreter on `module`."""
    script = console_script(shape)
    return [script, "run"] if script else [sys.executable, "-c", f"from {module} import main; raise SystemExit(main(['run']))"]


# ── verify and uninstall ─────────────────────────────────────────────────────

def check(results: list, ok: bool, name: str, detail: str) -> None:
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")


def relay_check(results: list, relay: Path) -> None:
    """The token file's mode, never its content."""
    try:
        mode = stat.S_IMODE(relay.stat().st_mode)
        check(results, not mode & 0o077, "relay token", f"{relay} mode {oct(mode)[2:]} (Sparrow's; never copied here)")
    except OSError:
        check(results, False, "relay token", f"{relay} missing: Sparrow has no token to poll with")


def verify_tail(shape: Shape, cfg: dict, results: list, occupancy=None, relay=None) -> None:
    """The rows every shape ends with: its bridge's token rows (`relay(results)`: only the shape knows
    which bridge and token serve its root), the marked unit, the manager's word, and who holds the work
    root (`occupancy(root)`: a shape's own wording of it)."""
    if relay is not None:
        relay(results)
    sup = supervisor_path(shape)
    text, problem = supervisor_text(sup)
    check(results, text is not None and marked(text, supervisor_marker(shape)), "supervisor",
          problem or (f"{sup} missing; run {job_command(shape, 'install')}" if text is None else str(sup)))
    state = manager_state(shape)
    if cfg.get("BRIDGE"):
        check(results, state == "active", "job", f"{job_name(shape)} {state}" if state == "active" else
              f"{job_name(shape)} is {state}, so no session answers the tasks its configured bridge passes on: run "
              f"{job_command(shape, 'install')} again, or {uninstall_command(shape)}")
    else:
        print(f"INFO job: {job_name(shape)} {state}")
    root = work_root(cfg)
    print(f"INFO session: {root} {occupancy(root) if occupancy is not None else occupancy_line(shape, root)}")
    if not is_macos():
        print(f"INFO systemd ordering is asserted from KillMode={shape.kill_mode} and not witnessed")
    elif shape.kill_mode == "control-group":
        print("INFO launchd SIGTERMs the group once after a launcher death and respawns after "
              f"{THROTTLE_S} s; a session that ignores SIGTERM overlaps the new one (bootout, then stop the stray)")
    else:
        print(f"INFO launchd respawns the launcher after {THROTTLE_S} s; the session in its tmux pane is not in "
              "the launcher's process group and survives a launcher death until the next launcher adopts it")


def kept_line(shape: Shape, relay=None) -> str:
    """What uninstall leaves in place, naming the token file only when it exists; `relay` is the one
    the install configured ('' for none), else Sparrow's device env."""
    relay = _dirs.device_env_path() if relay is None else relay
    return f"kept: {relay} (Sparrow's token) and {shape.kept}" if relay and Path(relay).exists() else f"kept: {shape.kept}"


def uninstall(shape: Shape, before_free=None, token_file=None, cleanup=None) -> int:
    """`before_free(config) -> problem` runs after the manager stop and before the root must read free:
    a shape whose session outlives its launcher stops it there. `token_file(config)` names the token
    file the install configured, for the kept line."""
    for _attempt in range(2):
        root = (owned_config(shape)[0] or recovered_config(shape)).get("ROOT", "")
        # With no root recovered, an agent's own job still names its agent's root: its lock is the one to hold.
        held = root or (canonical_root(str(Path(_dirs.agents_dir()) / shape.agent), "")[0] if shape.agent else "")
        try:
            with agent_fence(fence_name(shape)), (agent_lock(held) if held else contextlib.nullcontext()), \
                    operation_lock(shape):
                if (owned_config(shape)[0] or recovered_config(shape)).get("ROOT", "") != root:
                    continue
                busy = "" if held else agent_operation_in_progress()
                if busy:
                    return _refuse(f"no config names the root {job_name(shape)} serves, and an operation on an agent "
                                   f"holds {busy}; nothing was removed; run {uninstall_command(shape)} once it ends")
                return _uninstall_locked(shape, before_free, token_file, cleanup)
        except Busy as e:
            return _refuse(str(e))
    return _refuse(f"{shape.job}'s configured root changed while uninstall waited for its lock; nothing was "
                   f"removed; run {uninstall_command(shape)} again")


def _uninstall_locked(shape: Shape, before_free=None, token_file=None, cleanup=None) -> int:
    """any -> absent, config last: stop through the manager, its explicit absent (systemd: inactive and
    disabled), the lock free, the marked unit removed, systemd reloaded with LoadState=not-found, then the
    config. Any unknown or failure keeps the config, so a rerun still knows the root; every step re-runs."""
    conf, sup, marker = config_path(shape), supervisor_path(shape), supervisor_marker(shape)
    unit, problem = owned_text(sup, marker, "supervisor file")
    if problem:
        return _refuse(problem)
    cfg, problem = owned_config(shape)
    if problem:
        return _refuse(problem)
    # With the config gone, its bridge unit still names the root and the bridge to unwire.
    known = cfg or recovered_config(shape) or None
    residue = "" if known else declaration_problem(shape)
    if residue:
        return _refuse(f"{job_name(shape)}'s config is gone and {residue}")
    root = known["ROOT"] if known else ""
    relay = token_file(known) if token_file is not None and known else None
    manager = manager_state(shape)
    if manager == "unknown":
        return _refuse(f"{job_name(shape)}'s state is unknown; nothing was removed", recovery_lines(shape, root) if root else ())
    if unit is None and cfg is None and manager == "absent":
        print(f"nothing to remove: {shape.job} is not installed")
        print(kept_line(shape, relay))
        return 0
    kept = (f"{sup} and {conf} were" if unit is not None and cfg else f"{conf} was" if cfg else
            f"{sup} was" if unit is not None else "nothing was") + " kept so a rerun knows the work root"
    recovery = recovery_lines(shape, root) if root else ()
    if unit is not None or manager != "absent":
        problem = stop_supervisor(shape)
        if problem:
            return _refuse(f"{problem}; {kept}", recovery)
        print(f"stopped: {job_name(shape)}")
    if root and before_free is not None:
        problem = before_free(known)
        if problem:
            return _refuse(f"{problem}; {kept}", recovery)
    if root:
        problem = _await_free(root)
        if problem:
            return _refuse(f"{problem}; {kept}", recovery)
    if unit is not None:
        sup.unlink()
        print(f"removed: {sup}")
    if not is_macos():
        r = _sm._systemctl(("--user", "daemon-reload"))
        if not _ok(r):
            return _refuse(f"systemctl --user daemon-reload failed ({_why(r)}); {kept}; run {uninstall_command(shape)} "
                           "again", recovery)
        if unit_load_state(shape) != "not-found":
            return _refuse(f"{shape.service_name} is still known to systemd (LoadState {unit_load_state(shape)}); {kept}; "
                           f"run {uninstall_command(shape)} again", recovery)
    if cfg is not None:
        conf.unlink()
        print(f"removed: {conf}")
    for line in ([remove_config_dir(shape)] if shape.agent else []) + list(cleanup() if cleanup is not None else []):
        if line:
            print(line)
    print(kept_line(shape, relay))
    return 0


# ── connect --code: redeem a one-time code for the agent's relay credential ─────

CODE_PREFIX = "acp."        # what AG2 Space issues for an agent run by a local CLI
REDEEM_PATH = "/connect/poll"
REDEEM_TIMEOUT_S = 15
REDEEM_BACKOFF_S = (1, 2, 4, 8, 16)     # one wait per 503 or 202 before the next attempt
RETRY_AFTER_MAX_S = 30
STANDALONE_TIER = "owner"   # no core on the host to cap it (plan 9.2); the key is required
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
GONE = {"agent_revoked": "the agent was removed in s.space; add it again there for a new code"}


def endpoint_problem(url: str, what: str) -> str:
    """'' when `url` is https (plain http only on a loopback host, for tests), else why not."""
    why = _sources.gateway_url_problem(url or "")
    if why:
        return f"{what} {why}"
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" and parts.hostname not in LOOPBACK_HOSTS:
        return f"{what} is not https; only a loopback host may use plain http"
    return ""


def _relay_host_ok(relay_host: str, base_host: str) -> bool:
    """The relay is on the base's own host or under it. A shared parent domain is not enough: without the
    public suffix list, two hosts under one suffix (a.co.uk, b.co.uk) cannot be told apart from one owner's."""
    relay_host, base_host = relay_host.rstrip(".").lower(), base_host.rstrip(".").lower()
    return bool(base_host) and (relay_host == base_host or relay_host.endswith("." + base_host))


def relay_problem(base: str, relay_url: str, trusted_host: str = "") -> str:
    """'' when the relay URL the backend returned may be written: https, and on the base's host (or under it)
    unless the owner named its host with --trust-relay-host; else why not."""
    why = endpoint_problem(relay_url, "the relay URL s.space returned")
    if why:
        return why
    host = (urllib.parse.urlsplit(relay_url).hostname or "").lower()
    base_host = urllib.parse.urlsplit(base).hostname or ""
    if not _relay_host_ok(host, base_host) and host != trusted_host.lower():
        return (f"the relay URL s.space returned is on {host}, not {base_host} or a host under it; if that relay "
                f"is expected, connect again with a new code and --trust-relay-host {host}")
    return ""


def code_problem(base: str, code: str) -> str:
    """'' when `base` is a usable backend URL and `code` an agent code, else why not, without the code."""
    why = endpoint_problem(base, "--base")
    if why:
        return why
    if not (code or "").startswith(CODE_PREFIX) or len(code) <= len(CODE_PREFIX) or any(c.isspace() for c in code):
        return f"the code is not an agent code (it starts with {CODE_PREFIX}); copy it from s.space again"
    return ""


def read_code(arg, stdin=None, prompt=None) -> "tuple[str, str]":
    """(code, '') or ('', why): `--code -` reads one line from stdin, no --code prompts on a terminal, and a
    code on the command line still works with a warning, since ps and shell history keep it."""
    stdin = stdin or sys.stdin
    if arg == "-":
        return stdin.readline(4096).strip(), ""
    if arg is None:
        if not stdin.isatty():
            return "", "no code: pass --code - and pipe the code in, or run connect in a terminal to be asked for it"
        return (prompt or getpass.getpass)("s.space code: ").strip(), ""
    print("warning: a code on the command line is kept by ps and shell history; next time use --code - or the "
          "prompt", file=sys.stderr)
    return arg.strip(), ""


TOKEN_LINE_MAX = 8192
TOKEN_PROMPT = "the agent's relay token (input hidden): "
TOKEN_SHAPE = ("not a relay token: paste the agent's <relay_url>|<secret>, or its REMOTE_TASK_TOKEN= or "
               "AG2_REMOTE_TOKEN= line")


def read_token(stdin=None, prompt=None) -> "tuple[dict | None, str]":
    """({relay_url, bearer}, '') or (None, why, never the value): one line, asked for without echo on a
    terminal, else read from stdin, then parse_token. The value never reaches argv, a log or an exception."""
    stdin = sys.stdin if stdin is None else stdin
    try:    # no stdin at all (None, closed) reads as no token
        line = (prompt or getpass.getpass)(TOKEN_PROMPT) if stdin.isatty() else stdin.readline(TOKEN_LINE_MAX + 1)
    except (AttributeError, EOFError, OSError, ValueError, UnicodeDecodeError):
        line = ""
    if len(line) > TOKEN_LINE_MAX:
        return None, f"the token line is longer than {TOKEN_LINE_MAX} characters; {TOKEN_SHAPE}"
    if not line.strip():
        return None, "no token was given: paste it when asked, or pipe one line into --token-stdin"
    return parse_token(line)


def parse_token(line: str) -> "tuple[dict | None, str]":
    """({relay_url, bearer}, '') from the bare `<relay_url>|<bearer>` token or a REMOTE_TASK_TOKEN= /
    AG2_REMOTE_TOKEN= line (`export ` and quotes allowed); the relay https, the bearer one seat line."""
    text = line.strip()
    raw = text if text.lower().startswith(("http://", "https://")) else _sources.token_file_token(text)
    for value in (text, raw):
        if value:
            diagnostics.register_secret(value)
    url, bearer = _sources.contract.parse_onboarding_token(raw.strip())
    if bearer:
        diagnostics.register_secret(bearer)
    if not url or not bearer or any(c.isspace() or c == "|" or ord(c) < 0x20 or ord(c) == 0x7F for c in bearer):
        return None, TOKEN_SHAPE
    why = endpoint_problem(url, "the token's relay URL")
    if why:
        return None, why
    diagnostics.register_gateway_url(url)
    return {"relay_url": url, "bearer": bearer}, ""


def _post_json(url: str, body: dict, opener) -> "tuple[int, bytes]":
    return _request_json(url, body, opener)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx comes back as its own status: a request carrying a credential never follows one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request_json(url: str, body, opener, bearer: str = "", timeout: float = REDEEM_TIMEOUT_S) -> "tuple[int, bytes]":
    """(status, body) of a POST of `body`, or a GET when it is None, with `bearer` as its Authorization;
    a request with a bearer never follows a redirect (its 3xx is the status returned)."""
    with gateway_instance.gateway_call(url):
        # The edge refuses urllib's default User-Agent (403), bearer or not.
        headers = {"Accept": "application/json", "User-Agent": "sutando-gateway-client/1.0"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode("utf-8"),
                                     method="GET" if body is None else "POST", headers=headers)
        try:
            open_ = opener or (urllib.request.build_opener(_NoRedirect).open if bearer else gateway_instance.urlopen)
            with open_(req, timeout=timeout) as resp:
                try:
                    return resp.status, resp.read(64 * 1024)
                except http.client.IncompleteRead:  # answered, and cut: no answer in it, as for any cut body
                    return resp.status, b""
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(64 * 1024) or b""
            except Exception:  # noqa: BLE001 - an unreadable error body is only an empty one
                return e.code, b""


WHOAMI_PATH = "/v1/whoami"
# A relay's answer is shown only as a plain Matrix ID (the localpart grammar), never as free text.
STRICT_AGENT_ID_RE = re.compile(r"@[a-z0-9._=/+-]+:[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
WHOAMI_TIMEOUT_S = 5


def token_agent_problem(token: dict, agent_id: str, opener=None) -> str:
    """'' when the relay's whoami names exactly `agent_id` for the token's bearer; else why, never the value.
    Fails closed: a mismatch, a rejected token, an answer naming no agent, or no answer at all."""
    try:
        status, raw = _request_json(token["relay_url"].rstrip("/") + WHOAMI_PATH, None, opener,
                                    bearer=token["bearer"], timeout=WHOAMI_TIMEOUT_S)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return (f"the relay could not be reached to check the token ({diagnostics.describe(e)}); check the "
                "connection, then run the command again")
    if 300 <= status < 400:
        return f"the relay redirected (HTTP {status}); not following with a credential"
    if status in (401, 403):
        return (f"the relay rejected the token (HTTP {status}): it is revoked, expired or not this relay's; "
                "copy it from s.space again")
    if status != 200:
        return f"the relay did not confirm the token (HTTP {status}); run the command again later"
    got = _answer(raw).get("agent_mxid")
    got = got.strip() if isinstance(got, str) else ""
    if not AGENT_ID_RE.fullmatch(got):
        return "the relay's answer names no agent for the token; run the command again later"
    if got != agent_id:
        if not STRICT_AGENT_ID_RE.fullmatch(got) or diagnostics.holds_or_is_piece(got):
            return f"the relay named a different agent than {agent_id} for the token: paste {agent_id}'s own token"
        return (f"the token is for {got}, not {agent_id}: paste {agent_id}'s own token, or run the command with "
                f"--agent {got}")
    return ""


def _answer(raw: bytes) -> dict:
    try:
        got = json.loads((raw or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _retry_after(answer: dict, default: float) -> float:
    value = answer.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return default
    return min(max(float(value), 1.0), RETRY_AFTER_MAX_S)


def redeem_code(base: str, code: str, opener=None, sleep=None) -> "tuple[dict | None, str]":
    """({relay_url, bearer, agent_id}, '') or (None, why). The bearer and URL are registered as secrets
    before this returns, so no later line can print them. A 503 or a 202 (still redeeming) is retried on
    REDEEM_BACKOFF_S, a 202's retry_after honoured up to RETRY_AFTER_MAX_S."""
    sleep = sleep or time.sleep
    url = base.rstrip("/") + REDEEM_PATH
    for wait in (*REDEEM_BACKOFF_S, None):
        try:
            status, raw = _post_json(url, {"device_code": code}, opener)
        except (urllib.error.URLError, OSError, ValueError) as e:
            return None, (f"could not reach {base} ({diagnostics.describe(e)}); the code is still valid until it "
                          "expires, try again")
        answer = _answer(raw)
        if status in (202, 503) and wait is not None:
            sleep(_retry_after(answer, wait) if status == 202 else wait)
            continue
        if status == 202:
            return None, "s.space is still redeeming the code; run connect again with the same code in a minute"
        if status == 503:
            return None, "s.space is busy (HTTP 503 on every try); the code is still valid, try again in a minute"
        if status == 404:
            reason = next((answer[k] for k in ("error", "reason", "state") if isinstance(answer.get(k), str)), "")
            return None, GONE.get(reason, "the code was already used or has expired; make a new one in s.space")
        if 300 <= status < 400:
            return None, (f"{base} redirected the request (HTTP {status}), so it is not certain whether the code was "
                          "used; check the address and try the same code again")
        if status != 200:
            return None, f"s.space refused the code (HTTP {status})"
        fields = {k: answer.get(k) for k in ("relay_url", "bearer", "agent_id")}
        for value in (fields["bearer"], fields["relay_url"]):
            if isinstance(value, str) and value:
                diagnostics.register_secret(value)
        if not all(isinstance(v, str) and v.strip() for v in fields.values()):
            return None, "s.space's answer had no relay_url, bearer or agent_id; the code is spent, make a new one"
        diagnostics.register_gateway_url(fields["relay_url"])
        return {k: v.strip() for k, v in fields.items()}, ""
    return None, "unreachable"  # pragma: no cover - the loop always returns


# ── connect --device: the owner approves a new token in a browser; it goes straight to the seat ──

ROTATE_START_PATH = "/connect/rotate-start"
ROTATE_CODE_PREFIX = "rot."
DEVICE_TTL_S, DEVICE_TTL_MAX_S = 900, 3600
DEVICE_INTERVAL_MIN_S, DEVICE_INTERVAL_MAX_S = 3, 60
DEVICE_SLOW_DOWN_S = 5
# An approval that lands just before expiry is still collected for this long after it.
DEVICE_GRACE_S = 60
DEVICE_DENIED = ("access_denied", "denied", "declined", "not_owner")


def _bounded(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return min(high, max(low, int(value)))
    except (TypeError, ValueError):
        return default


def _reason(answer: dict) -> str:
    """The server's refusal word, scrubbed of every registered secret and bounded: it is shown to the owner."""
    word = next((answer[k] for k in ("code", "error", "state") if isinstance(answer.get(k), str)), "")
    return diagnostics.scrub(" ".join(word.split()))[:120]


def device_start(base: str, agent_id: str, opener=None, clock=None) -> "tuple[dict | None, str]":
    """({device_code, verify_url, interval, expires_at}, '') for a new token of `agent_id`, or (None, why).
    The device code is registered as a secret first; the link must be https on `base`'s host (or under it)
    and must not carry the device code, which alone collects the bearer."""
    clock = clock or time.time
    try:
        status, raw = _post_json(base.rstrip("/") + ROTATE_START_PATH, {"agent_id": agent_id}, opener)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"could not reach {base} ({diagnostics.describe(e)}); nothing was changed, try again"
    answer = _answer(raw)
    code = answer.get("device_code")
    if isinstance(code, str) and code:
        diagnostics.register_secret(code)
    if status in (401, 404, 405):
        return None, (f"{base} does not offer a browser-approved token (HTTP {status}); nothing was changed: "
                      "connect with a code from s.space instead (--code)")
    if 300 <= status < 400:
        return None, (f"{base} redirected the request (HTTP {status}), so it is not certain whether an approval was "
                      "started; nothing was changed here: check the address and try again")
    if status != 200:
        reason = _reason(answer)
        return None, f"s.space did not start the approval (HTTP {status}{', ' + reason if reason else ''})"
    url = answer.get("verify_url")
    if not (isinstance(code, str) and code.startswith(ROTATE_CODE_PREFIX) and len(code) > len(ROTATE_CODE_PREFIX)
            and answer.get("intent") == "rotate" and answer.get("agent_id") == agent_id and isinstance(url, str)):
        return None, f"s.space's answer is not a token rotation for {agent_id}; nothing was changed"
    try:
        url = urllib.parse.urljoin(base.rstrip("/") + "/", url)
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        parts, host = None, ""
    if (parts is None or not (parts.scheme == "https" or parts.scheme == "http" and host in LOOPBACK_HOSTS)
            or "@" in parts.netloc or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url)
            or not _relay_host_ok(host, urllib.parse.urlsplit(base).hostname or "") or code in url):
        return None, "the approval link s.space returned is not a safe link on its own host; nothing was changed"
    ttl = _bounded(answer.get("expires_in"), DEVICE_TTL_S, 60, DEVICE_TTL_MAX_S)
    return {"device_code": code, "verify_url": url, "expires_at": clock() + ttl,
            "interval": _bounded(answer.get("interval"), DEVICE_INTERVAL_MIN_S, DEVICE_INTERVAL_MIN_S,
                                 DEVICE_INTERVAL_MAX_S)}, ""


def device_collect(base: str, pending: dict, opener=None, sleep=None, clock=None, deadline=None,
                   classify: bool = False):
    """Poll until the owner approves: ({relay_url, bearer, agent_id}, '') with the bearer and relay URL
    registered as secrets, or (None, why); a why never holds the code. Polling stops at `deadline` (default:
    the link's expiry and its grace). `classify` adds the outcome: ok, declined, gone, refused, expired (the
    server still said pending at the deadline) or transient (it could not be asked at the deadline)."""
    sleep, clock = sleep or time.sleep, clock or time.time
    deadline = pending["expires_at"] + DEVICE_GRACE_S if deadline is None else deadline
    url = base.rstrip("/") + REDEEM_PATH
    interval = wait = pending["interval"]
    until = time.strftime("%H:%M", time.localtime(pending["expires_at"]))

    def done(got, why, outcome):
        return (got, why, outcome) if classify else (got, why)
    while True:
        sleep(wait)
        try:
            status, raw = _post_json(url, {"device_code": pending["device_code"]}, opener)
        except (urllib.error.URLError, OSError, ValueError):
            status, raw = 0, b""
        answer = _answer(raw)
        reason = _reason(answer)
        if reason == "slow_down":
            interval = min(DEVICE_INTERVAL_MAX_S, interval + DEVICE_SLOW_DOWN_S)
        wait = _retry_after(answer, interval) if status in (202, 429) else interval
        if status == 200:
            fields = {k: answer.get(k) for k in ("relay_url", "bearer", "agent_id")}
            for value in (fields["bearer"], fields["relay_url"]):
                if isinstance(value, str) and value:
                    diagnostics.register_secret(value)
            if not all(isinstance(v, str) and v.strip() for v in fields.values()):
                return done(None, "s.space's answer had no relay_url, bearer or agent_id; run connect --device again",
                            "refused")
            diagnostics.register_gateway_url(fields["relay_url"])
            return done({k: v.strip() for k, v in fields.items()}, "", "ok")
        if reason in DEVICE_DENIED:
            return done(None, "the approval was declined in the browser; nothing was written and the old token "
                        "still works", "declined")
        if status in (404, 410):
            return done(None, (f"the approval link expired at {until} or was declined; nothing was written: run "
                               "connect --device again for a new link"), "gone")
        waiting = status == 202 or reason in ("authorization_pending", "slow_down")
        if not waiting and 400 <= status < 500 and status != 429:
            return done(None, f"s.space refused the approval (HTTP {status}{', ' + reason if reason else ''}); "
                        "nothing was written", "refused")
        if clock() > deadline:
            if waiting:
                return done(None, (f"the approval link expired at {until} without an approval; nothing was "
                                   "written: run connect --device again for a new link"), "expired")
            return done(None, f"could not reach {base} ({f'HTTP {status}' if status else 'no answer'})", "transient")


def _say(text: str) -> None:
    """stdout, flushed: a runner reading a pipe must see the link while connect still waits."""
    print(text, flush=True)


# The approval in progress, kept in the seat so a run that stops after the approval can collect it again.
DEVICE_PENDING = ".device-pending"
# Server holds: an approved rotation for this long after approval, a collected one redelivered for this long.
DEVICE_HOLD_S, DEVICE_REDELIVER_S = 900, 300


def pending_resumable(rec: dict, now: float) -> bool:
    """Whether the server still answers this approval: a collected one inside its redelivery window, an
    uncollected one until the approved row's hold after the link's own expiry."""
    if rec.get("collected_at"):
        return now < rec["collected_at"] + DEVICE_REDELIVER_S
    return now < rec["expires_at"] + DEVICE_HOLD_S


def _pending_record(raw: "bytes | None", base: str, agent_id: str) -> "dict | None":
    try:
        rec = json.loads((raw or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("base") != base or rec.get("agent_id") != agent_id:
        return None
    code = rec.get("device_code")
    if not (isinstance(code, str) and code.startswith(ROTATE_CODE_PREFIX) and isinstance(rec.get("verify_url"), str)
            and all(isinstance(rec.get(k), (int, float)) and not isinstance(rec.get(k), bool)
                    for k in ("expires_at", "interval"))):
        return None
    diagnostics.register_secret(code)
    return rec


def _seat_chan_fd(seat, create: bool) -> "tuple[list[int], str]":
    """The seat's directories opened (created 0700 when `create`), else ([], why); no link followed."""
    if create:
        os.makedirs(os.path.dirname(os.fspath(seat)), 0o700, exist_ok=True)
        return _open_seat_dirs(seat), ""
    fds = []
    parent = os.open(os.path.dirname(_seat_dirs(seat)[0]), _DIR_OPEN)
    try:
        for path in _seat_dirs(seat):
            fds.append(os.open(os.path.basename(path), _DIR_OPEN, dir_fd=fds[-1] if fds else parent))
    except OSError:
        for fd in fds:
            os.close(fd)
        raise
    finally:
        os.close(parent)
    return fds, ""


def read_pending(seat, base: str, agent_id: str) -> "tuple[dict | None, bool]":
    """(the approval kept in `seat` for this base and agent, whether a file was there at all)."""
    try:
        fds, _ = _seat_chan_fd(seat, create=False)
    except OSError:
        return None, False
    try:
        with seat_lock(fds[0]):
            raw = _read_at(fds[-1], DEVICE_PENDING)
    except OSError:
        return None, True
    finally:
        for fd in fds:
            os.close(fd)
    return (_pending_record(raw, base, agent_id), raw is not None)


def write_pending(seat, rec: "dict | None") -> str:
    """`rec` as the seat's pending approval (0600, temp + fsync + rename), None removes it; '' or why."""
    try:
        fds, _ = _seat_chan_fd(seat, create=rec is not None)
    except FileNotFoundError:
        return ""
    except OSError as e:
        return f"the seat {seat} could not be opened ({e.strerror or e})"
    try:
        with seat_lock(fds[0]):
            _put_at(fds[-1], DEVICE_PENDING, None if rec is None else json.dumps(rec).encode("utf-8"))
            os.fsync(fds[-1])
        return ""
    except OSError as e:
        return f"the seat {seat} could not be written ({e.strerror or e})"
    finally:
        for fd in fds:
            os.close(fd)


def seat_writable_problem(seat) -> str:
    """'' when the seat's channel dir exists writable or its nearest existing ancestor lets it be made."""
    path = _seat_dirs(seat)[-1]
    while not os.path.lexists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    if not os.path.isdir(path) or os.path.islink(path) or not os.access(path, os.W_OK | os.X_OK):
        return f"{path} is not a directory this user can write, so the agent's seat could not be written"
    for name in (".env", _sources.SEAT_TOKEN_NAME):
        f = os.path.join(_seat_dirs(seat)[-1], name)
        if os.path.lexists(f) and (os.path.islink(f) or not os.path.isfile(f)):
            return f"{f} is not a regular file, so the agent's seat could not be written"
    return ""


# How long a resume past the link's own expiry keeps asking before it reports the server unreachable.
DEVICE_RESUME_TRY_S = 60


def recovery_deadline(rec: dict) -> float:
    """When the server stops answering this approval (pending_resumable's bound)."""
    if rec.get("collected_at"):
        return rec["collected_at"] + DEVICE_REDELIVER_S
    return rec["expires_at"] + DEVICE_HOLD_S


def _minutes_left(deadline: float, now: float) -> str:
    n = max(1, int((deadline - now) // 60))
    return f"{n} minute{'' if n == 1 else 's'}"


def device_connect(base: str, agent_id: str, say=None, opener=None, sleep=None, clock=None,
                   seat=None) -> "tuple[dict | None, str]":
    """device_start, the approval link shown through `say` (stdout, flushed), then device_collect. Only the
    link and one instruction are ever shown; the device code and the bearer stay in this process and, with
    `seat`, in its 0600 pending file, written before the first poll and resumed by a later run while the
    server still answers it. The file is cleared only on a confirmed end (declined, gone, refused, expired
    unapproved) or past its recovery deadline; the caller clears it once the seat is written."""
    say, clock = say or _say, clock or time.time
    rec, found = read_pending(seat, base, agent_id) if seat is not None else (None, False)
    if rec is not None and pending_resumable(rec, clock()):
        pending = {k: rec[k] for k in ("device_code", "verify_url", "expires_at", "interval")}
        if rec.get("collected_at"):
            say(f"collecting the token already approved for {agent_id}")
        else:
            until = time.strftime("%H:%M", time.localtime(rec["expires_at"]))
            say(f"resuming the approval for {agent_id} started earlier (the link works until {until}):\n"
                f"  {rec['verify_url']}\nwaiting for the approval")
        now = clock()
        deadline = (rec["expires_at"] + DEVICE_GRACE_S if not rec.get("collected_at")
                    and now <= rec["expires_at"] + DEVICE_GRACE_S
                    else min(recovery_deadline(rec), now + DEVICE_RESUME_TRY_S))
        got, why, outcome = device_collect(base, pending, opener=opener, sleep=sleep, clock=clock, deadline=deadline,
                                           classify=True)
        if outcome != "gone":
            return _settled(seat, rec, got, why, outcome, clock)
        write_pending(seat, None)
        say("an earlier approval for this agent can no longer be collected; if it was approved, the old token "
            "was retired with it. Starting a new approval")
    elif found:
        write_pending(seat, None)
        say("an earlier approval for this agent can no longer be collected; if it was approved, the old "
            "token was retired with it. Starting a new approval")
    pending, problem = device_start(base, agent_id, opener=opener, clock=clock)
    if problem:
        return None, problem
    rec = dict(pending, base=base, agent_id=agent_id)
    problem = write_pending(seat, rec) if seat is not None else ""
    if problem:
        return None, f"{problem}; no approval link was shown, so the old token still works"
    until = time.strftime("%H:%M", time.localtime(pending["expires_at"]))
    say(f"approve a new token for {agent_id} in your browser (works until {until}):\n"
        f"  {pending['verify_url']}\n"
        "waiting for the approval; the old token stops working once you approve")
    got, why, outcome = device_collect(base, pending, opener=opener, sleep=sleep, clock=clock, classify=True)
    return _settled(seat, rec, got, why, outcome, clock)


def _settled(seat, rec: dict, got, why: str, outcome: str, clock) -> "tuple[dict | None, str]":
    """The pending file after one collection: marked collected, kept on a transient failure inside the
    recovery deadline, else cleared."""
    if seat is None:
        return got, why
    if got is not None:
        write_pending(seat, dict(rec, collected_at=clock()))
        return got, ""
    now = clock()
    if outcome == "transient":
        if now < recovery_deadline(rec):
            return None, (f"{why}; run connect --device again within {_minutes_left(recovery_deadline(rec), now)} "
                          "to collect the approved token (the approval is kept in the agent's seat)")
        write_pending(seat, None)
        return None, (f"{why}, and the window to collect an approved token has closed; if it was approved, the old "
                      "token was retired with it: run connect --device again for a new approval")
    write_pending(seat, None)
    return None, why


def instance_of(env_text: str) -> str:
    """The valid GATEWAY_INSTANCE a seat .env's text holds, else a fresh one."""
    kept = _sources.parse_env_text(env_text).get("GATEWAY_INSTANCE", "")
    return kept if _sources.SEAT_INSTANCE_RE.fullmatch(kept) else _sources.mint_gateway_instance()


def seat_env_path(seat) -> str:
    """The seat's .env, where write_seat puts it."""
    return os.path.join(_sources.seat_channel_dir(seat), ".env")


def root_is_held(owner, root: str) -> bool:
    """Whether the path `root` still names the directory `owner` holds open (a link is not followed)."""
    try:
        here, held = os.lstat(root), os.fstat(owner.root_fd)
    except OSError:
        return False
    return stat.S_ISDIR(here.st_mode) and (here.st_dev, here.st_ino) == (held.st_dev, held.st_ino)


_DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _seat_dirs(seat) -> "list[str]":
    """The seat, its channels dir and its channel dir, outermost first."""
    chan = _sources.seat_channel_dir(seat)
    return [os.fspath(seat), os.path.dirname(chan), chan]


def _open_seat_dirs(seat) -> "list[int]":
    """_seat_dirs opened in turn, each through its parent's fd and made 0700 if missing; no link followed."""
    paths, fds = _seat_dirs(seat), []
    parent = os.open(os.path.dirname(paths[0]), _DIR_OPEN)
    try:
        for path in paths:
            name = os.path.basename(path)
            try:
                os.mkdir(name, 0o700, dir_fd=fds[-1] if fds else parent)
            except FileExistsError:
                pass
            fds.append(os.open(name, _DIR_OPEN, dir_fd=fds[-1] if fds else parent))
    except OSError:
        for fd in fds:
            os.close(fd)
        raise
    finally:
        os.close(parent)
    return fds


def _fdid(fd: int) -> tuple:
    st = os.fstat(fd)
    return st.st_dev, st.st_ino


def _seat_paths_bound(seat, fds) -> bool:
    """Each seat path still names the directory held open at the matching fd."""
    return all(dir_identity(path) == _fdid(fd) for path, fd in zip(_seat_dirs(seat), fds))


def _seat_bound(owner, root: str, seat, fds) -> bool:
    """Each seat path still names the directory held open and, last, `root` still names owner's."""
    return _seat_paths_bound(seat, fds) and root_is_held(owner, root)


SEAT_FILE_MAX = 64 * 1024
SEAT_LOCK = ".seat.lock"
SEAT_WAIT_S = 10.0


def _read_at(dir_fd: int, name: str) -> "bytes | None":
    """`name` in the held directory, None when absent; anything but a regular file of at most
    SEAT_FILE_MAX bytes raises OSError (opened nonblocking, so a FIFO cannot hang the read)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | _FILE_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(errno.EINVAL, f"{name} is not a regular file")
        data = fh.read(SEAT_FILE_MAX + 1)
    if len(data) > SEAT_FILE_MAX:
        raise OSError(errno.EFBIG, f"{name} is larger than {SEAT_FILE_MAX} bytes")
    return data


class seat_lock:
    """An exclusive flock on the lockfile inside the seat directory open at `seat_fd`, waited for up to
    SEAT_WAIT_S; every seat writer holds it, so no two write or roll back one seat at once."""

    def __init__(self, seat_fd: int):
        self.seat_fd, self.fd = seat_fd, -1

    def __enter__(self):
        self.fd = os.open(SEAT_LOCK, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | _FILE_FLAGS, 0o600, dir_fd=self.seat_fd)
        deadline = time.monotonic() + SEAT_WAIT_S
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise OSError(errno.EBUSY, f"another writer has held the seat for {SEAT_WAIT_S:.0f} s")
                time.sleep(0.05)

    def __exit__(self, *exc):
        os.close(self.fd)
        return False


def _put_at(dir_fd: int, name: str, data: "bytes | None") -> None:
    """`data` as `name` in the held directory through a temp and a rename there, 0600; None removes it."""
    if data is None:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        return
    tmp = f".{name}.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        raise


def seat_problem(seat) -> str:
    """'' when the seat can be written now, else why not, changing nothing but the seat's lockfile: the seat
    lock can be taken first, then each existing seat directory opens without following a link and its files
    are regular and within SEAT_FILE_MAX. A seat not there yet is ''."""
    fds = []
    try:
        parent = os.open(os.path.dirname(_seat_dirs(seat)[0]), _DIR_OPEN)
        try:
            fds.append(os.open(os.path.basename(_seat_dirs(seat)[0]), _DIR_OPEN, dir_fd=parent))
        finally:
            os.close(parent)
        with seat_lock(fds[0]):
            for path in _seat_dirs(seat)[1:]:
                try:
                    fds.append(os.open(os.path.basename(path), _DIR_OPEN, dir_fd=fds[-1]))
                except FileNotFoundError:
                    return ""
            for name in (_sources.SEAT_TOKEN_NAME, ".env"):
                _read_at(fds[-1], name)
        return ""
    except FileNotFoundError:
        return ""
    except OSError as e:
        return f"the seat {seat} cannot be written ({e.strerror or e}); the seat is unchanged"
    finally:
        for fd in fds:
            os.close(fd)


def write_seat_held(owner, root: str, seat, redeemed: dict) -> "tuple[str, str]":
    """write_seat bound to the root `owner` holds, all seat I/O through the seat directories held open:
    refused unless the root and the seat paths name them first; if either is replaced by the end of the
    write, the held channel dir gets its previous files back (never the path) and it refuses."""
    try:
        fds = _open_seat_dirs(seat)
    except OSError as e:
        return "", f"the seat {seat} could not be opened ({e.strerror or e}); the seat is unchanged"
    try:
        with seat_lock(fds[0]):
            return _write_seat_locked(owner, root, seat, fds, redeemed)
    except OSError as e:
        return "", f"the seat {seat} could not be written or put back ({e.strerror or e})"
    finally:
        for fd in fds:
            os.close(fd)


def _write_seat_locked(owner, root: str, seat, fds, redeemed: dict) -> "tuple[str, str]":
    """write_seat_held's transaction under the seat lock. The rollback only replaces a file that still
    holds what this write put there, so a newer writer's bytes are never undone."""
    if not _seat_bound(owner, root, seat, fds):
        return "", f"{root} or its seat is no longer what connect holds (it was replaced); the seat is unchanged"
    chan = fds[-1]
    try:
        before = {n: _read_at(chan, n) for n in (_sources.SEAT_TOKEN_NAME, ".env")}
    except OSError as e:
        return "", f"the seat {seat} cannot be read ({e.strerror or e}); the seat is unchanged"
    written, problem = _rendered_seat(seat, redeemed, before[".env"])
    if problem:
        return "", problem
    done = False
    try:
        os.fchmod(chan, 0o700)
        for name, data in written.items():
            _put_at(chan, name, data)
        done = _seat_bound(owner, root, seat, fds)
    except OSError as e:
        problem = f"the seat {seat} could not be written ({e.strerror or e}); its previous files were put back"
    finally:
        if not done:
            for name, data in before.items():
                if _read_at(chan, name) == written[name]:
                    _put_at(chan, name, data)
    if done:
        return seat_env_path(seat), ""
    return "", problem or (f"{root} was replaced while the seat was written; the previous seat files were put "
                           "back in the seat directory connect held, and the seat now at the path was not touched")


def _rendered_seat(seat, redeemed: dict, env_now: "bytes | None") -> "tuple[dict, str]":
    """({name: bytes}, '') of the seat files for `redeemed`, the instance kept from `env_now`, each within
    SEAT_FILE_MAX so the reader takes it back; else ({}, why)."""
    files, problem = _sources.seat_credential_files(
        seat, agent_id=redeemed["agent_id"], tier=STANDALONE_TIER, relay_url=redeemed["relay_url"],
        bearer=redeemed["bearer"], instance=instance_of((env_now or b"").decode("utf-8", "replace")))
    if problem:
        return {}, problem
    out = {name: text.encode("utf-8") for name, text in files.items()}
    big = [name for name, data in out.items() if len(data) > SEAT_FILE_MAX]
    return ({}, f"the seat's {big[0]} would be larger than {SEAT_FILE_MAX} bytes") if big else (out, "")


def served_setup_line(vendor: str) -> str:
    """Which setup this connect follows: the served one when the backend gives one, else the built-in."""
    setup = setup_fetch.fetch_setup(kind="acp", vendor=vendor)
    revision = diagnostics.revision_field((setup or {}).get("revision"))
    return f"setup: served revision {revision}" if revision is not None else "setup: built-in (no served setup)"
