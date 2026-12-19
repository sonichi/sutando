#!/usr/bin/env python3
"""Create a worker: an identity, a delivery folder, a tmux session, a watcher.

The design's one positive invariant is that every task worker is associated with
a task delivery mechanism — in Sutando a watcher. A folder with nothing reading
it is a name in a roster, not a worker, so this module either produces all four
parts or none of them.

What it does NOT do: supervise the worker's session. A restart is not a resume,
and deciding what a stopped worker needs is judgement. launchd supervises the
WATCHER; the session is started once, here, and resumed only when asked.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
_REPO = _SCRIPTS.parents[2]
# Sibling skill scripts, then the core's src/ for the delivery-record grammar
# (repo root is parents[3] of skills/<name>/scripts/<file>.py, symlinks resolved).
for _p in (str(_SCRIPTS), str(_REPO / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pool_delivery as pd  # noqa: E402
import pool_remedy_timer as prt  # noqa: E402
import pool_roster as pr  # noqa: E402

import tmux_probe  # noqa: E402

import worker_identity as wi  # noqa: E402


def launch_account(worker_id: str) -> tuple:
    """(digest, folder) of the account a Claude run of this worker launches under: the account its
    Claude folder (its own when it has one, else the core's) is signed in to. An unread account is
    (None, folder). Never raises."""
    try:
        import core_limit_hold
        import worker_claude_folder
        core = core_limit_hold.launch_config_dir()
        own = worker_claude_folder.folder(core, worker_id) if core else None
        folder = str(own) if own is not None and own.is_dir() else core
        return core_limit_hold.account_fingerprint(folder), folder
    except Exception:  # noqa: BLE001 - unread, the seat is never restarted for a new sign-in
        return None, None


def settled_launch(before: tuple, after: tuple) -> tuple:
    """The account to record for a launch: the one read before it, when the read after it agrees;
    else unknown (None), since the CLI may have loaded either."""
    return before if before == after and before[0] else (None, after[1])


def launch_model(workspace, worker_id: str, folder) -> "str | None":
    """The model a Claude run of this worker starts on: the owner's pick for it (passed as --model),
    else its folder's default. None when neither says. Never raises."""
    try:
        import core_limit_hold
        import worker_model
        return worker_model.get(workspace, worker_id) or core_limit_hold.launch_model(Path(workspace), folder)
    except Exception:  # noqa: BLE001 - unrecorded, the worker's profile names no model
        return None


def record_launch_account(workspace, session: str, launch: tuple, run=None, model=None) -> None:
    """Keep, for the seat's limit hold and its profile, the account and model its run (incarnation
    id `run`) was launched under."""
    try:
        import core_limit_hold
        core_limit_hold.record_launch_account(workspace, launch[0], seat=session, config_dir=launch[1], run=run,
                                              model=model)
    except Exception:  # noqa: BLE001 - the launch is done; unrecorded, the seat waits for its reset
        pass


# The Codex worker launcher's exit when another launch holds the session name.
LAUNCH_LOST = 75
# The core's own identity: inherited, these stamp a worker's direct posts as
# "worker-<core id>" while pool delivery stamps the worker's real id.
_CORE_ONLY_ENV = ("SUTANDO_CORE_ID", "SUTANDO_CORE_POOL_SIZE", "SUTANDO_WORKER_SEAT")


def inherited_env(drop=()) -> dict:
    """The spawner's environment minus the core-only identity, for a worker."""
    return {k: v for k, v in os.environ.items()
            if k not in _CORE_ONLY_ENV and k not in drop}


DEFAULT_SOCKET = "/tmp/sutando-tmux.sock"


def attach_argv(socket, session_name) -> list[str]:
    """Attach to exactly this session, never a session sharing its prefix."""
    return ["tmux", "-S", str(socket), "attach-session", "-t", f"={session_name}"]


def attach_command(socket, session_name) -> str:
    """A copyable Bash/Zsh command targeting exactly this worker session."""
    # shlex.quote leaves '=' bare, but Zsh expands a word starting with '='.
    return " ".join(
        "'" + str(arg).replace("'", "'\"'\"'") + "'"
        for arg in attach_argv(socket, session_name)
    )


def default_socket() -> str:
    """Read at CALL time. A module-level default binds at import, so a caller
    that sets the env afterwards would silently target the wrong tmux server."""
    return os.environ.get("SUTANDO_TMUX_SOCKET") or DEFAULT_SOCKET
WATCHER = "src/watch-tasks-stream.sh"
# The worker's own launcher (this skill's, not core's): one argv, one set of
# hooks, for every worker in the pool.
LAUNCHER = "skills/worker-pool/scripts/launch-worker-session.sh"


# Worker mode is a property of an ADAPTER, not of the pool: a runtime is
# listed here once its launcher isolates a worker's session, cwd and state.
WORKER_MODE_RUNTIMES = ("claude", "codex")


class SpawnRefused(Exception):
    """A precondition failed. Nothing was created."""


class SpawnRetained(SpawnRefused):
    """The launcher failed but its session is alive: state is kept, not rolled
    back, and the caller is told what exists so it can be recovered."""

    def __init__(self, msg, *, worker_id, delivery_dir, tmux_session, tmux_socket):
        super().__init__(msg)
        self.worker_id = worker_id
        self.delivery_dir = delivery_dir
        self.tmux_session = tmux_session
        self.tmux_socket = tmux_socket


def _run(argv, **kw):
    return subprocess.run(argv, **{"capture_output": True, "text": True, **kw})


def per_instance_sentinel_supported(repo, runner=_run) -> bool:
    """Does this checkout give each watcher its OWN sentinel?

    On a single-sentinel checkout the Nth watcher erases the (N-1)th stamp, so
    spawning corrupts the core's own liveness signal rather than the worker's.

    Ask the resolver what it RESOLVES, not what it is spelled: run the repo's
    own `util_paths.py watcher-sentinel` under two instance identities and
    require two different paths. A checkout that returns one shared sentinel
    answers the same string twice, however its function is named. Out of
    process, so a `util_paths` already imported from another checkout cannot
    answer for this one. Fail closed: refuse rather than half-create.
    """
    script = Path(repo) / "src" / "util_paths.py"
    if not script.is_file():
        return False
    seen = set()
    # A throwaway directory, not a state tree: the resolver joins onto whatever
    # it is handed, and the answer under test is the NAME, not the location.
    with tempfile.TemporaryDirectory() as scratch:
        for probe in ("sentinel-probe-a", "sentinel-probe-b"):
            env = {**os.environ, "SUTANDO_INSTANCE_ID": probe}
            r = runner([sys.executable, str(script), "watcher-sentinel",
                        scratch], env=env)
            out = (r.stdout or "").strip()
            if r.returncode != 0 or not out:
                return False
            seen.add(out)
    return len(seen) == 2


def session_probe(name: str, socket=None, runner=_run) -> tuple:
    """("exists" | "absent" | "unknown", detail). `=name` is exact: without it
    tmux prefix-matches and a short id resolves to a different worker.

    Absence is the shared probe's POSITIVE message match, never the exit code:
    tmux exits 1 for a refused client too, and reading that as absent is what
    lets a rollback delete a worker that may be running.
    """
    socket = socket or default_socket()
    try:
        # Captured whatever the runner: absence is read from stderr, so a bare runner reads "unknown".
        r = runner(["tmux", "-S", socket, "has-session", "-t", f"={name}"],
                   capture_output=True, text=True)
    except Exception as e:                                   # noqa: BLE001
        return "unknown", f"tmux could not be run: {e}"
    rc = getattr(r, "returncode", None)
    err = getattr(r, "stderr", None) or ""
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    verdict = tmux_probe.classify(rc, err)
    if verdict is True:
        return "exists", ""
    if verdict is False:
        return "absent", err.strip()
    return "unknown", f"tmux exited {rc}: {err.strip() or '(no message)'}"


def session_state(name: str, socket=None, runner=_run) -> str:
    """"exists" | "absent" | "unknown", from `session_probe`."""
    return session_probe(name, socket, runner)[0]


def pane_pid(name: str, socket=None, runner=_run) -> int | None:
    """The pid of the process tmux is running in this session's one pane.

    The launchers exec the CLI entry point: native Claude, or the standard
    Codex npm wrapper whose lifetime follows its native child. Isolated tmux
    fixtures verify both lifecycles; custom wrappers that outlive their child
    are not covered. `None`
    when the session or its pane cannot be read; a caller treats that as
    "no beat this time" rather than failing the whole spawn over it.
    """
    try:
        r = runner(["tmux", "-S", socket or default_socket(), "list-panes",
                    "-t", name, "-F", "#{pane_pid}"])
    except Exception:                                        # noqa: BLE001
        return None
    out = ((getattr(r, "stdout", None) or "").strip().splitlines() or [""])[0]
    return int(out) if out.isdigit() else None


def start_worker_beat(workspace, worker_id: str, watch_pid: int, *,
                      repo=None, popen=subprocess.Popen) -> bool:
    """Fire-and-forget `state/workers/<id>.alive`, watching the CLI entry point pid by
    signal rather than by parentage.

    Why not `--parent-pid`: nothing this module can spawn is born (and STAYS)
    a direct OS child of the tmux pane's process — the pid `popen` returns
    here is a child of THIS process, spawn_worker.py, which exits once the
    caller's CLI invocation is done; the beat writer is then reparented to
    PID 1 within moments. `--watch-pid` doesn't care: it asks about
    `watch_pid` by signal, not about its own ancestry, so that reparenting is
    harmless — proven live in tests/skills/worker-pool/worker-writes-its-beat.test.sh (spawned
    the same detached way, SIGKILL of the watched pid, beat writer exits
    within ~2s; SIGKILL of the beat writer alone leaves the watched pid
    untouched).

    Never raises: a beat that fails to start is a `state: live, beat: absent`
    worker, which the roster's own three-state design already tolerates —
    not a reason to roll back an otherwise-successful spawn.
    """
    script = Path(repo or _REPO) / "skills" / "worker-pool" / "scripts" / "pool_beat.py"
    if not script.is_file():
        return False
    try:
        popen([sys.executable, str(script), "--workspace", str(workspace),
              "--kind", "worker", "--id", worker_id, "--watch-pid", str(watch_pid)],
             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
             start_new_session=True)
    except OSError:
        return False
    return True


def session_exists(name: str, socket=None, runner=_run) -> bool:
    """Kept for callers that only ask the yes/no question; "unknown" is not a
    "no", so it answers True and they refuse rather than proceed."""
    return session_state(name, socket, runner) != "absent"


def core_runtime(repo, runner=_run) -> str:
    """The runtime the core is configured for; fresh workers default to it."""
    r = runner(["bash", str(Path(repo) / "scripts" / "sutando-config.sh"), "core-runtime"])
    return ((r.stdout or "").strip() if r.returncode == 0 else "") or "claude"


def resolve_runtime(repo, runtime=None, runner=_run) -> str:
    """The one runtime decision a dry-run and a real spawn must share — an
    unsupported value refuses here so both paths refuse identically."""
    runtime = runtime or core_runtime(repo, runner)
    if runtime not in WORKER_MODE_RUNTIMES:
        raise SpawnRefused(
            f"runtime {runtime!r} has no worker mode — its launcher would run "
            f"the canonical-core bootstrap; supported: "
            f"{', '.join(WORKER_MODE_RUNTIMES)}")
    return runtime


def inbox_env(workspace, worker_id: str, scripts=None) -> dict:
    """The inbox half of a worker session's env, the one rule its spawn and its remedy share. A worker
    with its own folders (`connections.worker_dirs`) reads a plain inbox of task files and answers in its
    own results; any other reads sentinels from its deliveries folder through the resolver."""
    import connections
    scripts = Path(scripts or _SCRIPTS)
    own = connections.worker_dirs(worker_id, Path(workspace))
    if own:
        # Set empty, not left out: a value inherited from the caller would make the inbox a sentinel one.
        return {"SUTANDO_TASKS_DIR": str(own[0]), "SUTANDO_RESULTS_DIR": str(own[1]),
                "SUTANDO_INBOX_KIND": "", "SUTANDO_INBOX_RESOLVER": "", "SUTANDO_WORKSPACE_DIR": str(workspace)}
    return {"SUTANDO_TASKS_DIR": str(pd.deliveries_dir(workspace, worker_id)),
            # The inbox holds sentinels, not task bodies. The reader is TOLD
            # that here; inferring it from the path is the reader deciding.
            "SUTANDO_INBOX_KIND": "deliveries",
            # The watcher infers the workspace from its inbox; a delivery
            # folder would put state/ and results/ under deliveries/.
            "SUTANDO_WORKSPACE_DIR": str(workspace),
            # Named, not derived: every runtime writes its answers where the
            # bridges drain them, which is the workspace's own results/.
            "SUTANDO_RESULTS_DIR": str(pd.results_dir(workspace)),
            # REQUIRED: the inbox above holds sentinels, so without a resolver
            # the watcher hands over the zero-byte one.
            "SUTANDO_INBOX_RESOLVER": str(scripts / "resolve-inbox-entry")}


def plan(workspace, repo, *, runtime: str = "claude", cwd: str = "",
         socket=None, label: str = "", worker_id=None) -> dict:
    """What a spawn would create. Pure — no side effects, so it is reviewable
    before anything exists and testable without tmux."""
    socket = socket or default_socket()
    worker_id = worker_id or wi.new_worker_id()
    delivery_dir = str(pd.deliveries_dir(workspace, worker_id))
    skipped: list = []
    plugin_dirs = pr.worker_plugin_dirs(workspace, worker_id, skipped=skipped,
                                        warn=lambda m: print(m, file=sys.stderr))
    model = pr.worker_model(workspace, worker_id, warn=lambda m: print(m, file=sys.stderr)) \
        if runtime == "claude" else None
    return {
        # Recorded dirs this start leaves out, so the start's result shows what is missing.
        "plugin_dirs_skipped": skipped,
        "worker_id": worker_id,
        "label": label or worker_id,
        "runtime": runtime,
        "model": model,
        "cwd": str(cwd or repo),
        "delivery_dir": delivery_dir,
        "tmux": {"socket": socket, "session_name": wi.tmux_session_name(worker_id)},
        # Absolute, from `repo`: relative, `cwd` would pick which code runs.
        "launcher_argv": ["bash", str(Path(repo) / LAUNCHER)],
        "env": {"SUTANDO_TMUX_SOCKET": socket,
                "SUTANDO_TMUX_SESSION": wi.tmux_session_name(worker_id),
                "SUTANDO_INSTANCE_ID": worker_id,
                # What say/mention/notify stamp as space.ag2.worker; pool delivery
                # stamps the same bare id, so both paths name one worker.
                "SUTANDO_WORKER_ID": worker_id,
                "SUTANDO_WORKER_RUNTIME": runtime,
                **inbox_env(workspace, worker_id),
                "SUTANDO_CLAUDE_WORKING_DIR": str(cwd or repo),
                "SUTANDO_CODEX_WORKING_DIR": str(cwd or repo),
                # The worker's own gate, named by the skill that owns it: the
                # core's `/startup --worker` runs what it is handed, not a path.
                "SUTANDO_WORKER_BOOTSTRAP": str(_SCRIPTS / "worker_bootstrap.py"),
                # A core exports this; the launcher reads the INHERITED value
                # to decide it was invoked from inside one. A worker is not.
                "SUTANDO_CORE_SESSION": "",
                # The done-flag writer, so a finished delivery can reach
                # `finished` instead of being re-reported on every boot.
                "SUTANDO_POOL_DELIVERY_SCRIPT": str(_SCRIPTS / "pool_delivery.py"),
                # The owner's per-worker plugin opt-in (pool_manage.py plugins), one per line;
                # always set, so a value inherited from the caller never loads into this worker.
                "SUTANDO_WORKER_PLUGIN_DIRS": "\n".join(plugin_dirs),
                # This worker's own --model, so the CLI never falls back to the shared
                # settings.json model, which any session's /model rewrites.
                "SUTANDO_WORKER_MODEL": model or ""},
    }


def ensure_remedy_timer(workspace, repo, *, runner=None,
                        launch_agents=None) -> dict:
    """Make the unattended remedy exist on a host as soon as a worker does.

    Installing it was a hand-run step, so a host that never ran it spawned
    workers nothing would ever resume; the mechanism shipped, the deployment
    did not. Never raises: the worker is already alive by the time this runs,
    and a timer that could not be installed must not make a live worker read
    as a failed spawn.
    """
    if sys.platform != "darwin":
        return {"ensured": False, "why": "launchd is macOS-only"}
    try:
        with prt.timer_lock(launch_agents):
            st = prt.status(workspace, launch_agents=launch_agents, runner=runner)
            if st.get("installed"):
                if (st.get("error") or not st.get("repo") or not st.get("workspace")
                        or not st.get("script")):
                    return {"ensured": False, "conflict": True, "plist": st["plist"],
                            "why": f"refusing to replace unreadable timer: "
                                   f"{st.get('error', 'missing target paths')}"}
                if (Path(st["workspace"]).resolve() != Path(workspace).resolve()
                        or Path(st["repo"]).resolve() != Path(repo).resolve()
                        or Path(st["script"]).resolve() != Path(prt.remedy_script_path()).resolve()):
                    return {"ensured": False, "conflict": True, "plist": st["plist"],
                            "why": f"timer is bound to workspace {st['workspace']} and "
                                   f"repo {st['repo']} via {st['script']}; refusing automatic "
                                   f"rebind to {Path(workspace).resolve()}, "
                                   f"{Path(repo).resolve()} via {prt.remedy_script_path()}"}
            elif st.get("loaded"):
                return {"ensured": False, "conflict": True, "plist": st["plist"],
                        "why": "refusing to replace a loaded timer with no readable plist"}

            legacy = prt.legacy_status(launch_agents=launch_agents, runner=runner)
            if ((legacy.get("loaded") and not legacy.get("installed"))
                    or (legacy.get("installed")
                        and (legacy.get("error") or not legacy.get("workspace")))):
                return {"ensured": False, "conflict": True, "plist": legacy["plist"],
                        "why": "refusing to migrate a legacy timer with no readable target"}
            if (legacy.get("installed") and legacy.get("workspace")
                    and Path(legacy["workspace"]).resolve() == Path(workspace).resolve()
                    and (not legacy.get("repo")
                         or not legacy.get("script")
                         or Path(legacy["repo"]).resolve() != Path(repo).resolve()
                         or Path(legacy["script"]).resolve()
                         != Path(prt.remedy_script_path()).resolve())):
                return {"ensured": False, "conflict": True, "plist": legacy["plist"],
                    "why": f"legacy timer for this workspace is bound to repo "
                               f"{legacy.get('repo')} via {legacy.get('script')}; refusing "
                               f"automatic rebind to {Path(repo).resolve()} via "
                               f"{prt.remedy_script_path()}"}
            if (legacy.get("installed") and legacy.get("workspace")
                    and Path(legacy["workspace"]).resolve() == Path(workspace).resolve()):
                if st.get("installed"):
                    return {"ensured": False, "conflict": True, "plist": legacy["plist"],
                            "why": "both legacy and workspace timers are installed; "
                                   "run an explicit install to retire the legacy job"}
                if legacy.get("loaded"):
                    # pool_remedy can spawn a worker from inside this very job.
                    # An automatic migration would bootout its own parent sweep.
                    return {"ensured": False, "why": "already installed",
                            "plist": legacy["plist"], "label": legacy["label"],
                            "legacy_retained": True}
                return {"ensured": False, "conflict": True, "plist": legacy["plist"],
                        "why": "legacy timer is installed but not loaded; "
                               "run an explicit install to migrate it"}
            want = prt.stop_interrupt_setting()
            if st.get("loaded") and (want is None or st.get("stop_interrupt") == want):
                return {"ensured": False, "why": "already installed",
                        "plist": st["plist"], "label": st["label"]}

            out = prt.install(workspace, repo, launch_agents=launch_agents,
                              runner=runner)
            return {"ensured": True, "plist": out["plist"], "label": out["label"],
                    "interval_s": out["interval_s"], "loaded": out["loaded"],
                    "legacy_migrated": out["legacy_migrated"]}
    except (RuntimeError, OSError, ValueError) as e:
        return {"ensured": False, "why": f"{type(e).__name__}: {e}"}


@contextlib.contextmanager
def launch_lock(workspace, session_name: str, wait: float = 1.0):
    """Hold the launch of one tmux session name, from its probe to its committed run; refuse a
    second launch while one is in progress rather than queue it behind a session it would find.
    A viewer's shared hold (pool_sessions) lasts one read, so it is waited out for `wait` seconds."""
    path = Path(workspace) / "state" / "worker-launch" / f"{session_name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as fh:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SpawnRefused(f"another launch of tmux session {session_name!r} is in progress")
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def spawn(workspace, repo, *, runtime=None, cwd: str = "",
          socket=None, label: str = "", runner=_run,
          require_sentinel: bool = True, resume: str = "",
          existing_worker_id: str = "") -> dict:
    """Create the four parts, in an order where a failure leaves less behind.

    Identity first (a record with no process is inert), then the delivery folder,
    then the runtime session via the core's launcher, which starts the watcher
    from inside the agent exactly as the core does. It is last because it is
    the only part that starts reading.
    """
    socket = socket or default_socket()
    # Rooms are bound to a worker's id and inbox, so re-minting either would
    # leave every binding pointing at nothing. Only the run is new.
    resumed_id = wi.worker_for_session(workspace, resume) if resume else None
    if resume and not resumed_id:
        raise SpawnRefused(
            f"no worker in this workspace has session {resume!r} in its lineage; "
            "refusing rather than resuming a conversation into a stranger's record")
    if resumed_id:
        session = next((row for row in wi.sessions(workspace, resumed_id)
                        if row.get("session_id") == resume), {})
        if not runtime:
            runtime = session.get("runtime")
        if not cwd:
            cwd = (session.get("transcript") or {}).get("cwd", "")
    runtime = resolve_runtime(repo, runtime, runner)
    if runtime == "codex" and resume:
        raise SpawnRefused("Codex cannot resume without a recorded CLI session id")
    if existing_worker_id and runtime != "codex":
        raise SpawnRefused("fresh recovery by worker id is only supported for Codex")
    if existing_worker_id and not wi.worker_dir(workspace, existing_worker_id).is_dir():
        raise SpawnRefused(f"worker {existing_worker_id!r} has no identity record")
    if existing_worker_id:
        row = ((pr.load_roster(workspace) or {}).get("workers") or {}).get(existing_worker_id)
        if not isinstance(row, dict) or row.get("runtime") != "codex":
            raise SpawnRefused(f"worker {existing_worker_id!r} is not a rostered Codex worker")
    if require_sentinel and not per_instance_sentinel_supported(repo, runner):
        raise SpawnRefused(
            "this checkout writes ONE watcher sentinel for every watcher, so a "
            "second watcher would erase the core's stamp — refusing to spawn")

    session_id = resume or (None if runtime == "codex" else str(uuid.uuid4()))

    # Preconditions are answered BEFORE the first durable write: a refusal after
    # minting leaves a worker nothing in the roster knows about.
    worker_id = existing_worker_id or resumed_id or wi.new_worker_id()
    # The ROSTER owns labels (worker_identity records lineage, not naming), so a
    # resume reads the owner's chosen name from there rather than re-deriving it.
    if (resumed_id or existing_worker_id) and not label:
        # load_roster answers None when no roster exists yet; a worker with no
        # roster row simply has no chosen name, which plan() handles.
        label = ((pr.load_roster(workspace) or {}).get("workers", {})
                 .get(worker_id, {}).get("label", "") or "")
    p = plan(workspace, repo, runtime=runtime, cwd=cwd, socket=socket,
             label=label, worker_id=worker_id)
    name = p["tmux"]["session_name"]
    # One launch per session name: a competing spawn must not register a run or write its files.
    with launch_lock(workspace, name):
        state, detail = session_probe(name, socket, runner)
        if state == "exists":
            raise SpawnRefused(f"tmux session {name!r} already exists")
        if state != "absent":
            raise SpawnRefused(f"tmux could not say whether session {name!r} exists "
                               f"({detail}); refusing rather than minting a worker over one")
        run = None
        if existing_worker_id:
            run = wi.start_incarnation(workspace, worker_id, None,
                                       tmux_socket=socket, tmux_session=name,
                                       runtime="codex", cwd=str(cwd or repo))
            rec = {"worker_id": worker_id}
        elif resumed_id:
            run = wi.start_incarnation(workspace, worker_id, session_id, tmux_socket=socket,
                                       tmux_session=name)
            rec = {"worker_id": worker_id}
        else:
            rec = wi.create_worker(workspace, runtime=runtime, cwd=str(cwd or repo),
                                   host=os.uname().nodename, session_id=session_id,
                                   tmux_socket=socket, worker_id=worker_id)
        Path(p["delivery_dir"]).mkdir(parents=True, exist_ok=True)

        # start-cli prefers RESUME, so an INHERITED one would beat the SESSION_ID a
        # fresh spawn sets: drop both, then state the single intent.
        env = inherited_env(drop=("SUTANDO_CLAUDE_RESUME", "SUTANDO_CLAUDE_SESSION_ID"))
        env.update(p["env"])
        # The Codex seat stamps this on its declaration, so a viewer can tell this run's seat from a stale one.
        env["SUTANDO_WORKER_INCARNATION_ID"] = (run or rec).get("incarnation_id") or ""
        if runtime == "claude":
            env.update({"SUTANDO_CLAUDE_RESUME": session_id} if resumed_id
                       else {"SUTANDO_CLAUDE_SESSION_ID": session_id})
        # Read before the CLI starts: one read after it can name a sign-in made while it loaded.
        before = launch_account(rec["worker_id"]) if runtime == "claude" else None
        started_on = launch_model(workspace, rec["worker_id"], before[1]) if before else None
        r = runner(p["launcher_argv"], env=env)
        if r.returncode == LAUNCH_LOST and session_probe(name, socket, runner)[0] == "exists":
            # Another launch holds the session name: this run never started, so it must not stay the open one.
            wi.end_incarnation(workspace, worker_id, (run or rec)["incarnation_id"], "superseded")
            raise SpawnRefused(f"another launch holds tmux session {name!r}; this attempt did not start")
        if r.returncode != 0:
            why = (r.stderr or "").strip()
            # A non-zero launcher may still have started the session (a readiness
            # probe that times out); deleting then would strip a live worker.
            after, detail = session_probe(name, socket, runner)
            if after != "absent":
                if runtime == "claude":
                    record_launch_account(workspace, name, settled_launch(before, launch_account(rec["worker_id"])),
                                          (run or rec).get("incarnation_id"), started_on)
                fate = ("is alive" if after == "exists"
                        else f"could not be checked ({detail})")
                raise SpawnRetained(
                    f"the runtime launcher failed ({why}), and tmux session {name!r} "
                    f"{fate}, so worker {rec['worker_id']} was KEPT with its records "
                    f"and inbox {p['delivery_dir']}. Attach with "
                    f"`{attach_command(socket, name)}` to finish or stop it, then "
                    f"remove the worker if it is not wanted.",
                    worker_id=rec["worker_id"], delivery_dir=str(p["delivery_dir"]),
                    tmux_session=name, tmux_socket=str(socket))
            # No session, so nothing points at what this call minted: roll that back. A resumed
            # or recovered worker predates the call, so only the run we failed to start is ours.
            if run is not None:
                wi.end_incarnation(workspace, worker_id, run["incarnation_id"], "crashed")
            if not resumed_id and not existing_worker_id:
                shutil.rmtree(wi.worker_dir(workspace, rec["worker_id"]), ignore_errors=True)
                shutil.rmtree(p["delivery_dir"], ignore_errors=True)
            raise SpawnRefused(f"the runtime launcher failed: {why}")

        # Only once a session is up, so a failed start leaves the last run's record as it was.
        if runtime == "claude":
            record_launch_account(workspace, name, settled_launch(before, launch_account(rec["worker_id"])),
                                  (run or rec).get("incarnation_id"), started_on)
        # Best-effort: a beat that fails to start is `state: live, beat: absent`,
        # which the roster's own three-state design already tolerates.
        beat_started = False
        watch_pid = pane_pid(name, socket, runner)
        if watch_pid is not None:
            beat_started = start_worker_beat(workspace, rec["worker_id"], watch_pid, repo=repo)

        remedy = ensure_remedy_timer(workspace, repo, runner=runner)
        return {**p, **rec, "runtime_session_id": session_id, "started": True,
                "beat_started": beat_started, "remedy_timer": remedy}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="create a worker")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--repo", default=str(_REPO))
    ap.add_argument("--folder", default="", help="the worker's working directory")
    ap.add_argument("--label", default="")
    ap.add_argument("--runtime", default="",
                    help="default: the core's configured runtime for fresh workers; "
                         "the recorded session's runtime for --resume")
    ap.add_argument("--socket", default="")
    ap.add_argument("--new", action="store_true", help="fresh session (default)")
    ap.add_argument("--resume", default="", metavar="SESSION_ID",
                    help="bring a worker back on a recorded session, keeping its "
                         "id, label and inbox")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        fn = plan if a.dry_run else spawn
        kw = {} if a.dry_run else {"resume": a.resume}
        print(json.dumps(fn(a.workspace, a.repo, runtime=a.runtime or None, cwd=a.folder,
                            socket=a.socket or None, label=a.label, **kw), indent=2))
    except SpawnRefused as e:
        print(f"spawn-worker refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
