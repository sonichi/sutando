#!/usr/bin/env python3
"""`ag2-sparrow-codex-local`: host the Codex connector on this machine as an AG2 Space agent.

One console script per adapter, as `ag2-sparrow-claude-local` and `ag2-sparrow-hatch`; the lifecycle
is `ag2_sparrow.connect_common`'s, as one owner: `install` records the work root and the Codex settings
in a 0600 marked config and writes the marked unit (a systemd user unit on Linux, a launchd agent on
macOS) as a quiescent replacement, then requires the managed launcher to hold the root. `run` is what
the manager runs and nothing else (`--launchd` is the shared entry shim): it checks the Codex CLI
version, then the shared holder sequence takes the work root's lock for the launcher's life, starts
the connector as its direct child on its own `codex app-server` (stdio) from the exact executable the
check passed, with `--held`, attaches it as the consumer whose liveness fences the root, and reaps it
on SIGTERM; a root another session holds is exit 75, which the manager does not relaunch over.
`verify` checks each part; `uninstall` removes only what install wrote. With `--token-env-file` and no
`--work`, the root is the agent's own and install also wires its bridge (connect_bridge's, as claude-local's).
`connect --base --agent --code` checks the machine, redeems AG2 Space's one-time code into the agent's seat, then
runs install with that seat; it is off in this release and refuses unless `--experimental-connect` is given. The relay token stays in its env or seat file and the Codex login in
CODEX_HOME: neither is copied. Stdlib only.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from ... import _dirs, connect_bridge as cb, connect_common as cm, live_view, model_settings, signin_watch, task_io
from ...connect_bridge import EXTERNAL, UNIT
from ...connect_common import EXIT_CHILD_HELD, EXIT_HELD, EXIT_UNUSABLE, RUN_TIMEOUT_S, Shape, _v
from ...mcp_stdio import mcp_proxy_command
from . import codex_connector, codex_models

SHAPE = "codex-local"
COMMAND = "ag2-sparrow-codex-local"
MIN_CODEX = (0, 160, 1)
SANDBOXES = ("read-only", "workspace-write")
ENV_KEEP = ("PATH", "HOME", "USER")
REQUIRED_KEYS = ("CODEX", "INBOX_DIR", "RESULTS_DIR")
CONFIG_KEYS = ("CODEX", "INBOX_DIR", "RESULTS_DIR", "CODEX_HOME", "SANDBOX", "ALLOW_NON_OWNER", "MODEL",
               "RESUME_THREAD", "ALLOW_COLLABORATOR", "MCP_PROXY_COMMAND") + cb.CONFIG_KEYS
THREAD_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
LOCAL = Shape(name=SHAPE, command=COMMAND, description="the Codex connector as an s.space agent",
              cli="Codex CLI", min_version=MIN_CODEX, version_anchor=r"^codex",
              version_note="the app-server stdio shape was measured there", required_keys=REQUIRED_KEYS,
              config_keys=CONFIG_KEYS, env_keep=ENV_KEEP,
              kept="the Codex login (CODEX_HOME) and the work root with state/thread, the shared thread's id",
              run_args=("run", "--launchd"), keep_alive_on_success=False)
BRIDGE = cb.bridge_shape(LOCAL)      # the agent's own gateway bridge, when install runs it
SETUP_VENDOR = "codex"      # the served setup list this adapter follows: acp.codex
MARKER, PLIST_MARKER, SERVICE_NAME, AGENT_LABEL = LOCAL.marker, LOCAL.plist_marker, LOCAL.service_name, LOCAL.agent_label
WORK_DIRS = ("tasks", "results", "state", os.path.join("state", "threads"))
LABELS = ("launcher", "connector")     # the holder and its consumer, in verify's and install's words


def config_path(shape: Shape = LOCAL) -> Path:
    return cm.config_path(shape)


def version_problem(codex: str, run=subprocess.run) -> str:
    return cm.version_problem(codex, LOCAL, run)


def load_config(shape: Shape = LOCAL) -> "tuple[dict, str]":
    return cm.load_config(shape)


def child_env(cfg: dict, environ=None) -> dict:
    """What the connector and its app-server see: the allowlist, the configured codex first on PATH,
    the package root for `-m`, and CODEX_HOME when one was recorded; nothing else."""
    env = cm.child_env_from(ENV_KEEP, environ)
    rest = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    env["PATH"] = os.pathsep.join([os.path.dirname(cfg["CODEX"])] + rest)
    # The connector runs from the same package as this launcher, wherever Python found it.
    env["PYTHONPATH"] = str(Path(codex_connector.__file__).resolve().parents[3])
    if cfg.get("CODEX_HOME"):
        env["CODEX_HOME"] = cfg["CODEX_HOME"]
    return env


def connector_argv(cfg: dict, root: str, root_fd: int) -> list:
    """The connector under this launcher's lock (--held, --root-fd: the held inode it fchdirs into, so a
    renamed or replaced pathname never reaches it), its app-server from the exact executable the version
    check passed (--codex, never a PATH lookup): never --once, --idle-exit, --push, --thread-id,
    --ephemeral, --developer-instructions, nor the stub or proxy server, none of which belong under a
    manager."""
    argv = [sys.executable, "-m", codex_connector.__name__, "--work", root, "--held", "--root-fd", str(root_fd),
            "--codex", cfg["CODEX"], "--server", "stdio",
            *(["--agent-id", cfg["AGENT_ID"]] if cfg.get("AGENT_ID") else []),
            "--sandbox", cfg.get("SANDBOX") or "read-only", "--media-root", str(cb.bridge_state(cfg) / "remote-media")]
    if cfg.get("ALLOW_NON_OWNER") == "0":
        argv.append("--no-allow-non-owner")
    if cfg.get("ALLOW_COLLABORATOR") == "0":
        argv.append("--no-allow-collaborator")
    if cfg.get("MODEL"):
        argv += ["--model", cfg["MODEL"]]
    if cfg.get("RESUME_THREAD"):
        argv += ["--resume-thread", cfg["RESUME_THREAD"]]
    # The AG2 Space tools as the agent itself: only with both its own token file and the desktop's proxy.
    if cfg.get("MCP_PROXY_COMMAND") and cfg.get("TOKEN_ENV_FILE"):
        argv += ["--token-env-file", cfg["TOKEN_ENV_FILE"], "--mcp-proxy-command", cfg["MCP_PROXY_COMMAND"]]
    # The room tools' per-turn grant lasts as long as the turn may (codex_connector: turn timeout + grace).
    return argv + cb.turn_timeout_argv(cfg)


def resume_thread_problem(thread: str, codex_home: str) -> str:
    """'' when `thread` names a Codex conversation saved under the agent's CODEX_HOME (its sessions/
    rollouts, where the host puts the owner's conversation it continues), else why not."""
    if not THREAD_ID_RE.fullmatch(thread or ""):
        return f"--resume-thread {thread!r} is not a Codex conversation id"
    home = Path(codex_home or os.path.join(os.path.expanduser("~"), ".codex"))
    if not any((home / "sessions").glob(f"**/rollout-*-{thread}.jsonl")):
        return f"no Codex conversation {thread} under {home / 'sessions'}: put it there before install"
    return ""


def login_problem(cfg: dict, run_=subprocess.run) -> str:
    """'' when `codex login status` exits 0 under the configured CODEX_HOME, else why not."""
    try:
        r = run_([cfg["CODEX"], "login", "status"], capture_output=True, text=True, timeout=RUN_TIMEOUT_S,
                 env=child_env(cfg))
    except (OSError, subprocess.SubprocessError) as e:
        return f"codex login status did not run ({type(e).__name__})"
    if r.returncode != 0:
        return f"not logged in under CODEX_HOME={cfg.get('CODEX_HOME') or '(default)'}; run codex login there"
    return ""


def holder_words(root: str, _rec=None) -> str:
    """Who holds the root, as verify and install both say it: the launcher and, once attached, its connector."""
    return cm.holder_words(root, LABELS)


def occupancy_line(root: str, local: Shape = LOCAL) -> str:
    """The shared tri-state beside the manager's state, in this shape's nouns."""
    return cm.occupancy_line(local, root, LABELS)


# ── commands ─────────────────────────────────────────────────────────────────

def resolve_root(args) -> "tuple[dict, str]":
    """({root, mode, agent_id, token_file}, '') or ({}, why). --work is a root a bridge you run feeds;
    --token-env-file alone names the agent whose own root this install serves and whose bridge it wires."""
    if args.work:
        if args.token_env_file:
            return {}, "--token-env-file is for the bridge this install runs; with --work your bridge has its own"
        root, problem = cm.canonical_root(args.work, "")
        return {"root": root, "mode": EXTERNAL, "agent_id": "", "token_file": ""}, problem
    if not args.token_env_file:
        return {}, ("pass --work <dir> (a root your bridge feeds) or --token-env-file <the agent's .env> (the agent's "
                    "own root, whose bridge install runs)")
    mode = _dirs.bridge_host() or UNIT
    token_file = str(Path(args.token_env_file).expanduser().resolve())
    if not os.path.isfile(token_file):
        return {}, f"{token_file} is missing: put the agent's REMOTE_TASK_TOKEN there (mode 600)"
    agent_id = cb.install_identity(token_file, False)
    if not agent_id:
        return {}, f"the agent id is unknown: set AGENT_MXID in {token_file}, or pass --work <dir>"
    _seat, problem = cb.seat_env(token_file, agent_id)
    root, problem = ("", problem) if problem else cb.agent_root(agent_id)
    if not problem and mode != UNIT:
        problem = cb.supervised_seat_problem(token_file, root, agent_id, mode, COMMAND)
    return {"root": root, "mode": mode, "agent_id": agent_id, "token_file": token_file}, problem


# What a repair `install <selector>` takes from the job's recorded config: (key, option, value).
RECORDED = (("CODEX", "codex", str), ("CODEX_HOME", "codex_home", str), ("SANDBOX", "sandbox", str),
            ("ALLOW_NON_OWNER", "non_owner", lambda v: "0" if v == "0" else ""), ("MODEL", "model", str),
            ("RESUME_THREAD", "resume_thread", str),
            ("ALLOW_COLLABORATOR", "collaborator", lambda v: "0" if v == "0" else ""),
            ("MCP_PROXY_COMMAND", "mcp_proxy_command", str))


def kept_collaborator(collaborator):
    """install's revise: an explicit --[no-]allow-collaborator wins; else the recorded opt-out is kept, so a
    repair, the desktop's move or a reinstall with the agent's own token never turns collaborators back on."""
    def revise(old: dict, values: dict) -> dict:
        if collaborator in ("0", "1"):
            return dict(values, ALLOW_COLLABORATOR=collaborator)
        return dict(values, ALLOW_COLLABORATOR="0" if (old or {}).get("ALLOW_COLLABORATOR") == "0" else "1")
    return revise


def install(args) -> int:
    cm.take_over(args)
    if getattr(args, "token_stdin", False):
        return cb.install_token_stdin(args, LOCAL, lambda: connect_preflight(args, login=False), install, COMMAND,
                                      work=None)
    problem = cb.recorded_install_args(args, LOCAL, RECORDED)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    proxy, problem = mcp_proxy_command(getattr(args, "mcp_proxy_command", None))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    codex = shutil.which(args.codex) or args.codex
    problem = version_problem(codex)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    where, problem = resolve_root(args)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    root, mode = where["root"], where["mode"]
    problem = cb.agent_arg_problem(getattr(args, "agent", None), where["agent_id"])
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    local, problem = cm.agent_job(LOCAL, where["agent_id"]) if mode != EXTERNAL else (LOCAL, "")
    problem = problem or cm.install_selector_problem(local, getattr(args, "key", None), getattr(args, "single", False))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    bridge = cb.bridge_shape(local)
    codex_home = str(Path(args.codex_home).expanduser().resolve()) if args.codex_home else ""
    resume = getattr(args, "resume_thread", None) or ""
    problem = resume_thread_problem(resume, codex_home) if resume else ""
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    values = {"CODEX": os.path.abspath(codex), "INBOX_DIR": str(Path(root) / "tasks"),
              "RESULTS_DIR": str(Path(root) / "results"),
              "CODEX_HOME": str(Path(args.codex_home).expanduser().resolve()) if args.codex_home else "",
              "SANDBOX": args.sandbox, "ALLOW_NON_OWNER": "0" if args.non_owner == "0" else "1",
              "MODEL": args.model or "", "RESUME_THREAD": resume, "MCP_PROXY_COMMAND": proxy,
              "ALLOW_COLLABORATOR": "0" if getattr(args, "collaborator", None) == "0" else "1",
              "AGENT_ID": where["agent_id"], "BRIDGE": mode if mode != EXTERNAL else "",
              "TOKEN_ENV_FILE": where["token_file"], "TOKEN_VAULT_KEY": "",
              "BRIDGE_STATE_DIR": str(cb.bridge_home(root) / "state") if mode != EXTERNAL else ""}
    if proxy and not where["token_file"]:
        print("NOTE mcp: --mcp-proxy-command acts as the agent through its own token file; with --work there is "
              "none, so turns get no AG2 Space tools")
    if proxy and (values["ALLOW_COLLABORATOR"] != "0" or values["ALLOW_NON_OWNER"] != "0"):
        print("NOTE mcp: turns get no AG2 Space tools while anyone but the owner is served; they need both "
              "--no-allow-collaborator and --no-allow-non-owner, and an owner-only conversation (--resume-thread)")
    if args.sandbox == "workspace-write":
        print("NOTE sandbox: workspace-write lets an owner turn write under the work root; a turn retried after "
              "the app-server dies can repeat side effects the first attempt already made")
    def installed() -> int:
        rc = cm.install(local, values, root, root_id=getattr(args, "root_identity", None), holder=holder_words,
                        revise=kept_collaborator(getattr(args, "collaborator", None)))
        if rc != 0 or mode == EXTERNAL:
            return rc
        problem = cb.wire_bridge_bound(dict(values, ROOT=root), COMMAND, bridge, local,
                                       getattr(args, "root_identity", None))
        if problem:
            print(f"error: the connector is installed but its bridge is not: {problem}; run "
                  f"{cb.rerun_install(local, where['token_file'], cb.session_flags(args))}", file=sys.stderr)
            return EXIT_UNUSABLE
        return 0
    return cb.under_agent_lock(root, installed, local if mode != EXTERNAL else None, where["agent_id"],
                               cm.fence_name(local, where["agent_id"]),
                               orphan=lambda: cb.orphan_bridge(dict(values, ROOT=root), COMMAND, bridge, local))


def connect_preflight(args, login: bool = True) -> str:
    """'' when this host can run the agent, checked before the single-use code is spent (`login`: and the
    codex login is in place); else why not."""
    problem = cb.host_problem(COMMAND)
    if problem:
        return problem
    codex = os.path.abspath(shutil.which(args.codex) or args.codex)
    login_cfg = {"CODEX": codex, "CODEX_HOME": str(Path(args.codex_home).expanduser().resolve()) if args.codex_home else ""}
    resume = getattr(args, "resume_thread", None)
    return (version_problem(codex) or (resume_thread_problem(resume, login_cfg["CODEX_HOME"]) if resume else "")
            or (login_problem(login_cfg) if login else ""))


CONNECT_OFF = "Codex connect is not enabled in this release; use install --work / verify"


def connect(args) -> int:
    """Preflight, redeem the code into the agent's seat beside its root (connect_bridge's), then install
    exactly as `install` does with the seat's .env as the token env file. Off unless --experimental-connect:
    refused before anything is read, redeemed or written."""
    if not args.experimental_connect:
        print(f"error: {CONNECT_OFF}", file=sys.stderr)
        return EXIT_UNUSABLE
    if not args.base:
        args.parser.error("the following arguments are required: --base")
    if args.device:
        args.agent, problem = cb.device_agent(LOCAL, args.agent)
        if problem:
            print(f"error: {problem}; no approval was started", file=sys.stderr)
            return EXIT_UNUSABLE
    return cb.fenced(args.agent, lambda: _connect(args))


def _connect(args) -> int:
    seat, problem = cb.redeem_into_seat(args.base, args.code, args.trust_relay_host, lambda: connect_preflight(args),
                                         LOCAL, args.agent, device=args.device)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    session = {k: v for k, v in vars(args).items() if k not in ("code", "trust_relay_host", "base", "device")}

    def installed() -> int:
        print(cm.served_setup_line(SETUP_VENDOR))
        return install(argparse.Namespace(**session, work=None, token_env_file=seat["seat_env"],
                                          root_identity=seat["root_id"]))
    return cb.finish_connect(seat, installed, COMMAND, cb.session_flags(args))


def run(args, popen=subprocess.Popen) -> int:
    """What the manager runs, and only it: refused without the marker the unit sets; `--launchd` is the
    shared entry shim that runs the launcher as a child and maps its outcome (logical 75 to exit 0, so
    launchd stops instead of relaunching over the holder). `debug-run` is the hand start: its
    check-then-acquire runs under the shape's operation lock (install and uninstall take the same one)
    and its holder record carries the debug label, which install never accepts as its launcher."""
    local, why = selected(args) if args.debug else cm.job_from_env(LOCAL)
    problem = why or ("" if args.debug else cm.managed_problem(LOCAL))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    if getattr(args, "launchd", False):
        return cm.run_launchd(cm.run_child_argv(local, __name__), popen)
    op = cm.operation_lock(local) if args.debug else None
    if op is not None:
        try:
            op.__enter__()
        except cm.Busy as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_UNUSABLE
    try:
        return _checked(popen, op, local)
    finally:
        if op is not None:
            op.release()


def _checked(popen, op, local: Shape = LOCAL) -> int:
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    problem = version_problem(cfg["CODEX"])
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    state = cm.stop_state()
    before = cm.stop_handlers(state)
    try:
        return cm.retired(state, _held(cfg, cm.work_root(cfg), popen, state,
                                       cm.debug_adapter(LOCAL) if op is not None else "", op.release if op is not None else None))
    finally:
        cm.restore_handlers(state, before)


def _held(cfg: dict, root: str, popen, state: dict, adapter: str = "", acquired=None) -> int:
    """connect_common's holder sequence with this shape's steps: the connector's dirs under the held
    inode, the connector spawned under the allowlist with the held root's descriptor, its own 75
    reported as 1."""
    def prepare(owner, root):
        task_io.make_dirs(owner, WORK_DIRS)
        return (task_io.root_path(owner, root), owner.root_fd), ""

    def spawn(ctx):
        held_root, root_fd = ctx
        return popen(connector_argv(cfg, held_root, root_fd), env=child_env(cfg), cwd=held_root,
                     stdin=subprocess.DEVNULL, pass_fds=(root_fd,))
    return cm.hold_and_supervise(LOCAL, root, state, prepare, spawn, lambda child: _supervise(child, state),
                                 cm.kill_and_reap, "run", "connector", adapter=adapter, acquired=acquired)


def _supervise(child, state: dict) -> int:
    """The shared wait; the connector's own 75 is reported as 1, so 75 means only another holder of the root."""
    rc = cm.supervise_child(child, state, "run", "connector")
    if rc == EXIT_HELD and state["sig"] is None:
        print(f"run: the connector exited {EXIT_HELD}; reported as {EXIT_CHILD_HELD}", file=sys.stderr)
        return EXIT_CHILD_HELD
    return rc


def selected(args) -> "tuple[Shape | None, str]":
    """The job --agent, --work or --single names, else the only one installed."""
    return cm.select_job(LOCAL, getattr(args, "agent", None), getattr(args, "work", None), getattr(args, "single", False),
                         getattr(args, "key", None))


def view(args) -> int:
    """Follow the agent's live view until interrupted. Reads one file under its work root; types nothing."""
    local, problem = selected(args)
    if not problem:
        cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    try:
        live_view.follow(live_view.path_of(cm.work_root(cfg)))
    except KeyboardInterrupt:
        pass
    return 0


def verify(args) -> int:
    local, problem = selected(args)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    bridge = cb.bridge_shape(local)
    results: list = []
    cfg, problem = load_config(local)
    cm.check(results, not problem, "config", cm.config_problem(local, problem) or str(config_path(local)))
    if problem:
        return 1
    problem = version_problem(cfg["CODEX"])
    cm.check(results, not problem, "codex", problem or f"{cfg['CODEX']} {_v(cm.cli_version(cfg['CODEX'], LOCAL.version_anchor))}")
    if not problem:
        problem = login_problem(cfg)
        cm.check(results, not problem, "login", problem or "codex login status: logged in")
    for key in ("INBOX_DIR", "RESULTS_DIR"):
        cm.check(results, Path(cfg[key]).is_dir(), key.lower().replace("_dir", ""), cfg[key])
    print(f"INFO sandbox: {cfg.get('SANDBOX') or 'read-only'} for owner turns; non-owner turns are always read-only")
    print(f"INFO non-owner: {'refused unless attested collaborator (--no-allow-non-owner)' if cfg.get('ALLOW_NON_OWNER') == '0' else 'served read-only, ephemeral, in an empty temp dir (the default; --no-allow-non-owner opts out)'}")
    print("INFO collaborators: " + ("each on its own ephemeral read-only thread, as a guest "
                                    "(--no-allow-collaborator)" if cfg.get("ALLOW_COLLABORATOR") == "0" else
                                    "on the agent's one shared thread (the default; --no-allow-collaborator opts out)"))
    if cb.bridge_mode(cfg) != EXTERNAL:
        print(f"INFO agent: {cfg.get('AGENT_ID')}")
        problem = cb.bridge_problem(cfg, COMMAND, bridge)
        root = cm.work_root(cfg)
        cm.check(results, not problem, "bridge", problem or f"a connected bridge feeds {root}/tasks and {root}/results")
        relay = lambda results_: cb.relay_rows(results_, cfg, COMMAND, bridge)  # noqa: E731
    else:
        relay = lambda results_: cm.relay_check(results_, _dirs.device_env_path())  # noqa: E731
    cm.verify_tail(local, cfg, results, occupancy=lambda root: occupancy_line(root, local), relay=relay)
    return 0 if all(results) else 1


def uninstall(args) -> int:
    local, problem = selected(args)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    bridge = cb.bridge_shape(local)
    return cm.uninstall(local, before_free=lambda cfg: cb.unwire_bridge(cfg, COMMAND, bridge), token_file=cb.kept_token)


def list_cmd(_args) -> int:
    return cm.list_jobs(LOCAL)


def model(args) -> int:
    """The app's settings page: the agent's model, and the owner's pick (`--set`), in the state the
    model card keeps, among the models Codex last listed; every next turn runs on the pick (model_settings)."""
    local, problem = selected(args)
    cfg, problem = (None, problem) if problem else load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    # The connector's own Codex home (child_env), never one from the app's environment.
    home = signin_watch.codex_home({"CODEX_HOME": cfg.get("CODEX_HOME"), "HOME": os.environ.get("HOME")})
    identity = signin_watch.codex_identity(home)
    account = signin_watch.fingerprint(identity[:2]) if identity else None
    return model_settings.command(Path(cm.work_root(cfg)) / "state", args.set,
                                  trusted=lambda state: codex_models.read_for(state, account),
                                  in_force=codex_models.in_force)


def session_options(p) -> None:
    """The connector's options, shared by install and connect."""
    p.add_argument("--codex", default="codex", help="the codex executable (default: codex on PATH)")
    p.add_argument("--codex-home", help="CODEX_HOME holding the login the connector uses (default: the CLI's own)")
    p.add_argument("--sandbox", choices=SANDBOXES, default="read-only",
                   help="the owner threads' sandbox (default read-only; non-owner turns are always read-only)")
    no = p.add_mutually_exclusive_group()
    no.add_argument("--allow-non-owner", dest="non_owner", action="store_const", const="1",
                    help="serve non-owner senders without collaborator access too, on an ephemeral read-only thread "
                         "(the default; kept so older install lines still work)")
    no.add_argument("--no-allow-non-owner", dest="non_owner", action="store_const", const="0",
                    help="refuse those senders with a plain line instead")
    co = p.add_mutually_exclusive_group()
    co.add_argument("--allow-collaborator", dest="collaborator", action="store_const", const="1",
                    help="serve attested collaborators on the agent's one shared thread, with the owner's history "
                         "(the default; turns a recorded --no-allow-collaborator back on)")
    co.add_argument("--no-allow-collaborator", dest="collaborator", action="store_const", const="0",
                    help="serve attested collaborators as guests instead: each turn on its own ephemeral read-only "
                         "thread with integrations off, never the shared one; a repair or reinstall keeps it")
    p.add_argument("--model", help="the model for every turn (default: the connector's)")
    # Codex names its rollouts in lowercase: the id is matched and resumed as such.
    p.add_argument("--resume-thread", metavar="UUID", type=str.lower,
                   help="continue this Codex conversation (saved under --codex-home's sessions/) in the owner's "
                        "DM only, as `codex resume <id>` does, on an owner-only thread; it never becomes the "
                        "shared thread that collaborators and other rooms use")
    p.add_argument("--mcp-proxy-command", help="the stdio ag2-mcp-proxy command line ('<node> <the desktop app's "
                   "engine/ag2-mcp-proxy.mjs>'), each path quoted when it has a space: the owner-only thread of the "
                   "owner's DM gets the AG2 Space tools as this agent, only with both --no-allow-collaborator and "
                   "--no-allow-non-owner (needs --token-env-file; default: none)")


def agent_option(p):
    return cm.job_options(p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog=COMMAND, description="The Codex connector on this machine as an s.space "
                                 "agent (Codex CLI %s+)." % _v(MIN_CODEX))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="record the settings, write the unit, have the manager start the connector "
                       "(a reinstall stops the old one first)")
    cm.replace_option(p)
    p.add_argument("--work", help="an explicit work root, fed by a bridge you run: Sparrow's tasks/ and results/ must "
                   "be <work>/tasks and <work>/results")
    tok = p.add_mutually_exclusive_group()
    tok.add_argument("--token-env-file", help="instead of --work: the agent's 0600 env file (a seat .env, or one with "
                     "REMOTE_TASK_TOKEN and AGENT_MXID); the root is the agent's own and install runs its bridge")
    tok.add_argument("--token-stdin", action="store_true", help="instead of --work, with --agent: read the agent's "
                     "relay token (<relay_url>|<secret>, or its REMOTE_TASK_TOKEN= line) from stdin, asked for without "
                     "echo on a terminal, and write it to the agent's seat (mode 600) as connect does; the agent's "
                     "job must be stopped")
    p.add_argument("--agent", help="the agent's Matrix ID, checked against the one the token env file names")
    p.add_argument("--key", help="the agent key of the job this install must be (checked, never chosen by it)")
    p.add_argument("--single", action="store_true", help="checked: this install must be the fixed job")
    session_options(p)
    p.set_defaults(func=install, parser=p)
    c = sub.add_parser("connect", help="experimental, off in this release: refused unless enabled")
    c.add_argument("--experimental-connect", action="store_true", default=False, help=argparse.SUPPRESS)
    c.add_argument("--base", help="the s.space backend URL the code was issued by")
    how = c.add_mutually_exclusive_group()
    how.add_argument("--code", help="the one-time code from s.space (starts with acp.): - reads it from stdin; "
                     "omitted, connect asks for it. A code given here is kept by ps and shell history")
    how.add_argument("--device", action="store_true", help="no code: print an approval link, and once the owner "
                     "approves it in a browser write the agent's new token straight to its seat (the old one stops "
                     "working); --agent defaults to the one agent installed here")
    c.add_argument("--agent", help="required: the Matrix ID (@name:server) of the agent the code was made for, as "
                   "the app's connect command names it; without it connect refuses and the code is not used")
    c.add_argument("--trust-relay-host", help="accept a relay URL on this host although it is not --base's host "
                   "or under it (only when s.space told you to)")
    session_options(c)
    c.set_defaults(func=connect, parser=c)
    run_help = (f"what the manager runs: the launcher of the connector on its own app-server; refused unless "
                f"{cm.MANAGED_VAR}=1 is in the environment, as the unit sets it (a guard against an accidental hand "
                "start, not a security boundary)")
    r = sub.add_parser("run", help=run_help, description=run_help)
    r.add_argument("--launchd", action="store_true", help="launchd's entry shim: runs the launcher as a child and "
                   "maps logical 75 to exit 0, everything else (and a signal death) to non-zero")
    r.set_defaults(func=run, debug=False)
    d = sub.add_parser("debug-run", help="the same launcher by hand, for a look at the connector (stop the job first: "
                       "a held root is refused with 75; its holder is never taken for the managed one)")
    agent_option(d)
    d.set_defaults(func=run, debug=True, launchd=False)
    agent_option(sub.add_parser("verify", help="check every part")).set_defaults(func=verify)
    agent_option(sub.add_parser("view", help="follow what the agent is doing, read-only: Codex runs as a background "
                                "app-server with no terminal of its own, so this prints each turn's words, commands "
                                "and file changes as the connector sees them. Ends with Ctrl-C")).set_defaults(func=view)
    agent_option(sub.add_parser("uninstall", help="stop the job, then remove what install wrote (config last)")
                 ).set_defaults(func=uninstall)
    sub.add_parser("list", help="each job installed here: its agent, the manager's state, its work root and the "
                   "selector that names it").set_defaults(func=list_cmd)
    m = agent_option(sub.add_parser("model", help="print the agent's model as JSON (current, available, pending), "
                                                  "or pick the one every next turn runs on (--set)"))
    m.add_argument("--set", metavar="ID", help="a model id Codex lists")
    m.set_defaults(func=model)
    args = ap.parse_args(argv)
    args.argv = list(sys.argv[1:] if argv is None else argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
