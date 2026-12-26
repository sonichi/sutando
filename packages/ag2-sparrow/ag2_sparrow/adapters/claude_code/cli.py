#!/usr/bin/env python3
"""`ag2-sparrow-claude-local`: host a local Claude Code session, in a tmux pane, as an AG2 Space agent.

One console script per adapter, as the Hatch adapter has, since the adapter-boundary rule forbids a
shared dispatcher that imports adapters; install, verify and uninstall are `connect_common`'s,
parametrised by this adapter's Shape. `install` records the paths, mints the session id, persists the
bridge's claude-local HITL store root and the canonical work root in a 0600 config, writes the unit
or the plist, has the manager start it, and confirms a fresh holder of the root. With no explicit root,
the root is the agent's own, `<agents dir>/<segment of its id>`, and install wires the agent's bridge to
it: a unit of its own, or a declaration a host supervisor runs (`_dirs.bridge_host`). `connect --base --agent --code`
checks the machine, redeems AG2 Space's one-time code for the agent's relay credential, has the credential
owner write it to the agent's seat beside its root, then runs install with that seat. `run` is the managed
launcher (`run --launchd` is launchd's entry shim); `hold` is the pane's own command; `inbox` is the
Mod's lifecycle CLI; `attach` opens the pane; `stop --confirm` is the local confirmation of a stall
card. The relay token stays in Sparrow's env file, the Claude login in its config dir. Stdlib only.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from ... import _dirs, connect_bridge as cb, connect_common as cm, task_io
from ...connect_bridge import (DECLARATION, EXTERNAL, SEAT_ENV_KEEP, STATUS_MAX_AGE_S, UNIT, bridge_env,  # noqa: F401
                               bridge_home, bridge_mode, bridge_state, install_identity, kept_token, launch_env,
                               seat_child_env, seat_env, seat_file, served_elsewhere, statuses, url_vault_key,
                               vault_key, worker_name)
from ...connect_common import EXIT_CHILD_HELD, EXIT_HELD, EXIT_UNUSABLE, Shape, _v  # noqa: F401
from ...mcp_stdio import mcp_proxy_command
from ... import claude_local_accepter as accepter, claude_local_card as card, claude_local_records as records
from . import account as accounts, detector, hmac_policy, hold, inbox, launcher, trust
from .shape import AUTOARM_VAR, BRIDGE, HITL_ROOT_NAME, LOCAL, PLUGIN, SESSION_NAME, resolve_plugin_dir  # noqa: F401

SHAPE, COMMAND, MIN_CLI = LOCAL.name, LOCAL.command, LOCAL.min_version
MARKER, PLIST_MARKER, SERVICE_NAME, AGENT_LABEL = LOCAL.marker, LOCAL.plist_marker, LOCAL.service_name, LOCAL.agent_label
ENV_KEEP = LOCAL.env_keep
SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SETUP_VENDOR = "claude"     # the served setup list this adapter follows: acp.claude


def config_path(shape: Shape = LOCAL) -> Path:
    return cm.config_path(shape)


def config_dir(shape: Shape = LOCAL) -> Path:
    """The job's own dir: its config, and the launcher's socket, locks and progress alarm beside it."""
    return config_path(shape).parent


def service_path(shape: Shape = LOCAL) -> Path:
    return cm.service_path(shape)


def plist_path(shape: Shape = LOCAL) -> Path:
    return cm.plist_path(shape)


def supervisor_path(shape: Shape = LOCAL) -> Path:
    return cm.supervisor_path(shape)


def parse_version(text: str) -> "tuple[int, int, int] | None":
    return cm.parse_version(text, LOCAL.version_anchor)


def cli_version(claude: str, run=subprocess.run) -> "tuple[int, int, int] | None":
    return cm.cli_version(claude, LOCAL.version_anchor, run)


def version_problem(claude: str, run=subprocess.run) -> str:
    return cm.version_problem(claude, LOCAL, run)


def render_config(values: dict) -> str:
    return cm.render_config(LOCAL, values)


def read_config(path: Path) -> dict:
    return cm.read_config(path)


def load_config(shape: Shape = LOCAL) -> "tuple[dict, str]":
    cfg, problem = cm.load_config(shape)
    if not problem and not SESSION_ID_RE.match(cfg.get("SESSION_ID", "")):
        return {}, f"{config_path(shape)} carries a malformed SESSION_ID; run {cm.job_command(shape, 'install')}"
    return cfg, problem


def hitl_store_root() -> Path:
    """The bridge's claude-local store root, beside its default store under its state dir."""
    return card.store_root(_dirs.state_dir())


key_problem = hmac_policy.key_problem


def mint_session_id() -> str:
    return str(uuid.uuid4())


def resume_session_arg(args) -> str:
    """--resume-session as recorded: the id lower-cased, '' when not given."""
    return (getattr(args, "resume_session", None) or "").strip().lower()


def resume_problem(claude_config_dir: str, session_id: str, kept: str = "") -> str:
    """'' when `session_id` is an existing conversation the session can resume, else why not: a
    well-formed id, its transcript in the config dir's projects tree, and no other process holding it
    open (`kept`, the job's own recorded id, is the connector's session and is stopped by install)."""
    if not SESSION_ID_RE.match(session_id):
        return f"--resume-session {session_id!r} is not a Claude Code session id (a lower-case UUID)"
    home = hold.claude_home(claude_config_dir)
    if not hold.transcript_exists(claude_config_dir, session_id):
        return (f"no conversation {session_id} under {os.path.join(home, 'projects')} (no {session_id}.jsonl in any "
                "project folder); pass the --claude-config-dir that conversation was made in")
    pid = None if session_id == kept else hold.live_session_pid(claude_config_dir, session_id)
    if pid:
        return (f"conversation {session_id} is open in a running Claude Code process (pid {pid}); exit it first, "
                "so the two never write the same transcript")
    return ""


def kept_session_id(local: Shape) -> str:
    """The session id the job's current config records, '' when there is none to read."""
    try:
        return cm.read_config(config_path(local)).get("SESSION_ID", "") if config_path(local).is_file() else ""
    except (OSError, ValueError):
        return ""


# ── the agent and its bridge: connect_bridge's, as one owner ─────────────────

def bridge_fix(cfg: dict, bridge: Shape = BRIDGE) -> str:
    return cb.bridge_fix(cfg, COMMAND, bridge)


def bridge_problem(cfg: dict, now=None, bridge: Shape = BRIDGE) -> str:
    return cb.bridge_problem(cfg, COMMAND, bridge, now)


def wire_bridge(cfg: dict, bridge: Shape = BRIDGE) -> str:
    return cb.wire_bridge(cfg, COMMAND, bridge)


def unwire_bridge(cfg: dict, bridge: Shape = BRIDGE) -> str:
    return cb.unwire_bridge(cfg, COMMAND, bridge)


def resolve_root(args) -> "tuple[dict, str]":
    """({root, mode, agent_id, token_file}, '') or ({}, why). An explicit root (--work, --inbox, or a
    configured task dir) is served by a bridge someone else runs; else the root is the agent's own
    under the agents dir, and this install wires its bridge."""
    host_env = str(_dirs.device_env_path())
    if args.work or args.inbox or _dirs.task_dir_configured():
        if args.token_env_file:
            return {}, "--token-env-file is for the bridge this install runs; with an explicit root your bridge has its own"
        root, problem = cm.canonical_root(args.work, args.inbox or _dirs.task_dir())
        # Under a host supervisor the host's token and binding are the host's own agent, not this root's.
        token = "" if _dirs.bridge_host() else host_env
        agent_id = install_identity(token, bool(token))
        return {"root": root, "mode": EXTERNAL, "agent_id": agent_id, "token_file": ""}, problem
    mode = _dirs.bridge_host() or UNIT
    token_file = str(Path(args.token_env_file).expanduser().resolve()) if args.token_env_file else \
        (host_env if mode == UNIT else "")
    agent_id = install_identity(token_file, token_file == host_env) or \
        ((getattr(args, "agent", None) or "") if mode != UNIT and not token_file else "")
    if not agent_id:
        where = f"in {token_file} or the environment" if token_file else "in the environment"
        return {}, (f"the agent id is unknown, so its root cannot be named: bind the agent first, or set AGENT_MXID "
                    f"{where}, or pass --work <dir>")
    root, problem = cb.agent_root(agent_id)
    if not problem and mode == UNIT and not os.path.isfile(token_file):
        problem = (f"{token_file} is missing: put the agent's REMOTE_TASK_TOKEN there (mode 600), or pass "
                   "--token-env-file")
    if not problem and mode != UNIT and token_file:
        problem = cb.supervised_seat_problem(token_file, root, agent_id, mode, COMMAND)
        problem = problem and f"{problem}; without it the bridge takes the token from the vault"
    return {"root": root, "mode": mode, "agent_id": agent_id, "token_file": token_file}, problem


# ── commands ─────────────────────────────────────────────────────────────────

def resolve_tmux(args, shape: Shape = LOCAL) -> "tuple[str, str]":
    """The tmux install records and connect checks before the code is spent: --tmux, else the one the
    job's config records, else the shared lookup (launcher.resolve_tmux)."""
    try:
        recorded = cm.read_config(config_path(shape)).get("TMUX", "") if config_path(shape).is_file() else ""
    except (OSError, ValueError):
        recorded = ""
    return launcher.resolve_tmux(getattr(args, "tmux", None) or "", recorded)


# What a repair `install <selector>` takes from the job's recorded config: (key, option, value).
RECORDED = (("CLAUDE", "claude", str), ("PLUGIN_DIR", "plugin_dir", lambda v: v if v and resolve_plugin_dir(v) == (Path(v), False) else ""),
            ("CLAUDE_CONFIG_DIR", "claude_config_dir", str),
            ("HMAC_KEY_FILE", "hmac_key_file", str), ("PERMISSION_MODE", "permission_mode", str), ("TMUX", "tmux", str),
            ("HMAC_STRICT", "no_hmac_strict", lambda v: v == hmac_policy.OPT_OUT),
            (inbox.ALLOW_NON_OWNER, "non_owner", lambda v: "0" if v == "0" else ""),
            (inbox.ALLOW_COLLABORATOR, "collaborator", lambda v: "0" if v == "0" else ""),
            ("MCP_PROXY_COMMAND", "mcp_proxy_command", str),
            ("ROOM_TOOLS_PREVIEW", "room_tools_preview", lambda v: v == "1"))


# Install and connect ran, but a kept session id stayed instead of --resume-session's.
EXIT_RESUME_NOT_APPLIED = 79
_UNAPPLIED: list = []      # (requested id, kept id, stop command), reset per top-level command


def resume_outcome(rc: int) -> int:
    """`rc`, or EXIT_RESUME_NOT_APPLIED once everything else succeeded: decided only after the agent
    lock is released, so the job and its bridge stay as installed."""
    if rc != 0 or not _UNAPPLIED:
        return rc
    resume, kept, stop_cmd = _UNAPPLIED[-1]
    print(f"error: --resume-session {resume} was not applied: the old session is not proven gone, so the agent runs "
          f"under its kept session id {kept} (installed and running); stop the job ({stop_cmd}), then install "
          "again", file=sys.stderr)
    return EXIT_RESUME_NOT_APPLIED


PREVIEW_NOTE = ("NOTE mcp: room tools preview. It is on only while nobody but you is served "
                "(--no-allow-collaborator and --no-allow-non-owner): only your own tasks run in the agent's session. "
                "Install again without --room-tools-preview to turn it off.")


OWNER_ALONE_NOTE = ("NOTE mcp: the room tools preview needs an install that serves nobody but the owner: both "
                    "--no-allow-collaborator and --no-allow-non-owner. This one serves others, so the session gets "
                    "no AG2 Space tools; a conversation that had them stays the owner's alone, and while a session "
                    "started with them still runs, nobody but the owner is answered: stop the job first.")


def owner_only_sessions(cfg: dict) -> list:
    """The conversations that once had the room tools (OWNER_ONLY_SESSIONS): each holds their results, so a
    session on one is the owner's alone for good, whatever the preview says now."""
    return [s for s in (cfg.get("OWNER_ONLY_SESSIONS") or "").split() if SESSION_ID_RE.match(s)]


def room_tools_session(old: dict, values: dict, session_id: str, kept: str, resume: str, live_server, stop_cmd: str,
                       mint=None) -> dict:
    """`_room_tools_session`'s answer plus OWNER_ONLY_SESSIONS: a conversation that is, or stops being, the
    tools' one is remembered there and beside its transcript (hold.keep_owner_only, which outlives an uninstall),
    so resuming it later never makes it the session collaborators share."""
    got = _room_tools_session(old, values, session_id, kept, resume, live_server, stop_cmd, mint)
    home = values.get("CLAUDE_CONFIG_DIR") or ""
    was, history, durable = old.get("ROOM_TOOLS_SESSION") or "", owner_only_sessions(old), hold.owner_only_kept(home)
    if got["ROOM_TOOLS_SESSION"] and not hold.keep_owner_only(home, got["ROOM_TOOLS_SESSION"]):
        # Recorded before the conversation can hold a tool's result, or it never gets the tools.
        print("NOTE mcp: the conversation started for the AG2 Space tools could not be recorded as the owner's "
              f"alone under {hold.claude_home(home)}: it runs without the tools")
        got = dict(got, ROOM_TOOLS_SESSION="")
    if was and was != got["ROOM_TOOLS_SESSION"] and was not in history:
        history.append(was)
    now = got.get("SESSION_ID", session_id)
    if durable is None and resume and now == resume and now not in history:
        # The record cannot be read, so this conversation cannot be shown never to have had the tools.
        history.append(now)
    history += sorted(i for i in durable or () if SESSION_ID_RE.match(i) and i not in history)
    for one in history:
        hold.keep_owner_only(home, one)
    if now in history and now != got["ROOM_TOOLS_SESSION"]:
        print(f"NOTE mcp: the conversation {now} once had the AG2 Space tools, or cannot be shown not to have: it "
              "stays the owner's alone (nobody else is answered while a session on it runs), and it runs without "
              "the tools")
    return dict(got, OWNER_ONLY_SESSIONS=" ".join(history))


def _room_tools_session(old: dict, values: dict, session_id: str, kept: str, resume: str, live_server, stop_cmd: str,
                        mint=None) -> dict:
    """Which conversation may carry the AG2 Space tools: only one started for them, with no earlier turn of any
    sender in it. {SESSION_ID?, ROOM_TOOLS_SESSION, EARLIER_SESSION_ID}: an install that turns the tools on
    starts a new conversation (the earlier one stays on disk, named by EARLIER_SESSION_ID, and is never given
    the tools); while the old session is not proven gone, or when the owner names a conversation to resume,
    the tools stay off and the command says so. Turning the preview off goes back to the earlier conversation."""
    earlier = old.get("EARLIER_SESSION_ID") or ""
    # A preview the owner turns on (--room-tools-preview): the proxy command alone, which the desktop app
    # records at every install and update, changes nothing.
    was = old.get("ROOM_TOOLS_SESSION") or ""
    asked = values.get("ROOM_TOOLS_PREVIEW") == "1" and values.get("MCP_PROXY_COMMAND") and values.get("TOKEN_ENV_FILE")
    if asked and not hold.owner_alone(values):
        print(OWNER_ALONE_NOTE)
    if not (asked and hold.owner_alone(values)):
        if not (kept and kept == was):
            return {"ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": earlier}
        # The preview is turned off while the tools' conversation is the session: it must never become the
        # one collaborators share, so the session leaves it, once its process is proven gone.
        if live_server():
            print(f"NOTE mcp: the room tools preview is off, and the session that had the tools ({kept}) is not "
                  f"proven gone: it stays the owner's alone, without the tools; stop the job ({stop_cmd}), then "
                  "install again to leave it")
            return {"ROOM_TOOLS_SESSION": was, "EARLIER_SESSION_ID": earlier}
        if earlier:
            print(f"the room tools preview is off: back to the earlier conversation ({earlier}), without the tools")
            return {"SESSION_ID": earlier, "ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": ""}
        fresh = (mint or mint_session_id)()
        print("the room tools preview is off: a new conversation, without the tools (there was none before the "
              f"preview); the one that had them ({kept}) is kept")
        return {"SESSION_ID": fresh, "ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": ""}
    if kept and kept == (old.get("ROOM_TOOLS_SESSION") or ""):
        return {"ROOM_TOOLS_SESSION": kept, "EARLIER_SESSION_ID": earlier}
    print(PREVIEW_NOTE)
    if not kept:        # a conversation minted by this install: nobody has spoken in it
        return {"ROOM_TOOLS_SESSION": session_id, "EARLIER_SESSION_ID": earlier}
    if resume and kept == resume:
        print(f"NOTE mcp: the AG2 Space tools are not given to a conversation that already has history ({resume}); "
              "it runs without them")
        return {"ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": earlier}
    if live_server():
        print(f"NOTE mcp: the AG2 Space tools start with a new conversation, and the old session ({kept}) is not "
              f"proven gone: it runs on without them; stop the job ({stop_cmd}), then install again")
        return {"ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": earlier}
    fresh = (mint or mint_session_id)()
    print(f"starting a new conversation for the AG2 Space tools; the earlier one ({kept}) is kept, without them")
    return {"SESSION_ID": fresh, "ROOM_TOOLS_SESSION": fresh, "EARLIER_SESSION_ID": kept}


def install(args) -> int:
    _UNAPPLIED.clear()
    return resume_outcome(_install(args))


def _install(args) -> int:
    cm.take_over(args)
    if getattr(args, "token_stdin", False):
        return cb.install_token_stdin(args, LOCAL, lambda: connect_preflight(args, login=False), _install, COMMAND,
                                      work=None, inbox=None, bridge_state_dir=None)
    problem = cb.recorded_install_args(args, LOCAL, RECORDED)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    proxy, problem = mcp_proxy_command(getattr(args, "mcp_proxy_command", None))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    claude = shutil.which(args.claude) or args.claude
    problem = version_problem(claude)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    plugin = plugin_dir(args)
    if not (plugin / ".claude-plugin" / "plugin.json").is_file():
        print(f"error: {plugin} is not a Claude Code plugin (no .claude-plugin/plugin.json)", file=sys.stderr)
        return EXIT_UNUSABLE
    key_file, strict, problem, note = hmac_settings(args)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    if note:
        print(f"warning: {note}; it is read per task, so a key written there later is honoured without a reinstall")
    where, problem = resolve_root(args)
    if not problem:
        problem = cb.agent_arg_problem(getattr(args, "agent", None), where["agent_id"])
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    root, mode, agent_id = where["root"], where["mode"], where["agent_id"]
    local, problem = cm.agent_job(LOCAL, agent_id) if mode != EXTERNAL else (LOCAL, "")
    problem = problem or cm.install_selector_problem(local, getattr(args, "key", None), getattr(args, "single", False))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    bridge = cb.bridge_shape(local)
    tmux, problem = resolve_tmux(args, local)
    problem = problem or launcher.socket_problem(config_dir(local))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    if args.bridge_state_dir and mode != EXTERNAL:
        print("error: --bridge-state-dir is for a bridge you run (an explicit root); this install's bridge keeps its "
              f"state beside the root, {bridge_home(root) / 'state'}", file=sys.stderr)
        return EXIT_UNUSABLE
    inbox_dir = Path(os.path.normpath(os.path.expanduser(args.inbox or _dirs.task_dir()))) \
        if mode == EXTERNAL and not args.work else Path(root) / "tasks"
    segment = Path(root).name
    # The one record of the bridge's state dir: verify's bridge row reads its status there, and the
    # card store the bridge projects from sits beside it; wire_bridge gives the bridge exactly this dir.
    state = Path(args.bridge_state_dir).expanduser().resolve() if args.bridge_state_dir else \
        _dirs.state_dir() if mode == EXTERNAL else bridge_home(root) / "state"
    values = {"CLAUDE": os.path.abspath(claude), "PLUGIN_DIR": str(plugin), "INBOX_DIR": str(inbox_dir),
              "RESULTS_DIR": str(Path(root) / "results"),
              "CLAUDE_CONFIG_DIR": str(Path(args.claude_config_dir).expanduser().resolve()) if args.claude_config_dir else "",
              "HMAC_KEY_FILE": key_file, "HMAC_STRICT": "1" if strict else hmac_policy.OPT_OUT if args.no_hmac_strict else "",
              "PERMISSION_MODE": args.permission_mode, "SESSION_ID": "", "HITL_STORE": str(card.store_root(state)),
              inbox.ALLOW_NON_OWNER: "0" if args.non_owner == "0" else "1",
              inbox.ALLOW_COLLABORATOR: "0" if args.collaborator == "0" else "1", "AGENT_ID": agent_id, "BRIDGE": mode,
              "TOKEN_ENV_FILE": where["token_file"],
              "TOKEN_VAULT_KEY": vault_key(segment) if mode not in (UNIT, EXTERNAL) and not where["token_file"] else "",
              "BRIDGE_STATE_DIR": str(state), "TMUX": tmux, "MCP_PROXY_COMMAND": proxy,
              "ROOM_TOOLS_PREVIEW": "1" if getattr(args, "room_tools_preview", False) else "",
              "ROOM_TOOLS_SESSION": "", "EARLIER_SESSION_ID": "", "OWNER_ONLY_SESSIONS": ""}
    if proxy and not where["token_file"]:
        print("NOTE mcp: --mcp-proxy-command acts as the agent through its own token file; this install has none "
              "(--token-env-file), so the session gets no AG2 Space tools")
    resume = resume_session_arg(args)
    problem = resume_problem(values["CLAUDE_CONFIG_DIR"], resume, kept_session_id(local)) if resume else ""
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE

    def live_server() -> "int | None":
        """The recorded tmux server's pid while it is not proven gone, else None."""
        gen = records.load_supervisor(root).get("generation")
        return gen["server_pid"] if gen and task_io.verify_lineage(gen["server_pid"], gen["server_start"]) is not False \
            else None

    def revise(old: dict, values: dict) -> dict:
        """The session id: kept from the old config; minted when there is none; rotated by
        --new-session, or replaced by --resume-session's, only once the old generation is proven gone
        (the job stopped, the root free and the recorded server dead), else kept, and the command says so."""
        kept = (old or {}).get("SESSION_ID") or ""
        if kept and not SESSION_ID_RE.match(kept):
            print(f"the recorded session id {kept!r} is malformed (the launcher refuses it): minting a new one")
            kept = ""
        if kept and (args.new_session or resume) and kept != resume:
            server = live_server()
            if server:
                print(f"kept the session id {kept}: the old session (tmux server pid {server}) is not proven gone")
                if resume:
                    _UNAPPLIED.append((resume, kept, cm.stop_command(local)))
            else:
                kept = ""
                if not resume:
                    print("rotating the session id: the old generation is proven gone")
        if not kept and resume:
            kept = resume
            print(f"resuming the existing conversation {resume}")
        session_id = kept or mint_session_id()
        revised = dict(values, SESSION_ID=session_id)
        # Merged once: the tools' own conversation, when one is started, replaces the session id above.
        revised.update(room_tools_session(old or {}, values, session_id, kept, resume, live_server,
                                          cm.stop_command(local)))
        return revised

    def installed() -> int:
        rc = cm.install(local, values, root, root_id=getattr(args, "root_identity", None), revise=revise,
                        precheck=lambda r: inbox.root_problem(r) or records.agent_problem(r, agent_id),
                        holder=holder_words)
        if rc != 0 or mode == EXTERNAL:
            return rc
        problem = cb.wire_bridge_bound(dict(values, ROOT=root), COMMAND, bridge, local,
                                       getattr(args, "root_identity", None))
        if problem:
            print(f"error: the session is installed but its bridge is not: {problem}; run "
                  f"{cm.job_command(local, 'install')} again",
                  file=sys.stderr)
            return EXIT_UNUSABLE
        return 0
    return cb.under_agent_lock(root, installed, local if mode != EXTERNAL else None, agent_id, cm.fence_name(local, agent_id),
                               orphan=lambda: cb.orphan_bridge(dict(values, ROOT=root), COMMAND, bridge, local))


def hmac_settings(args) -> "tuple[str, bool, str, str]":
    """(key file, strict, the refusal, a warning) from the hmac options, as install records them and connect
    checks them before anything is spent or stopped."""
    key_file = str(Path(args.hmac_key_file).expanduser().resolve()) if args.hmac_key_file else ""
    strict = args.hmac_strict or bool(key_file and not args.no_hmac_strict)
    problem = key_problem(key_file) if strict else ""
    # A key not there yet is recorded, not refused: strictness is decided per task from the file as it is then.
    if problem and not (key_file and hmac_policy.key_absent(key_file)):
        why = "--hmac-strict" if args.hmac_strict else "strict mode, the default with --hmac-key-file (--no-hmac-strict opts out),"
        return key_file, strict, f"{why} needs a usable key: {problem}", ""
    return key_file, strict, "", problem


def plugin_dir(args) -> Path:
    """--plugin-dir when given, else the ag2space-inbox plugin this package ships."""
    return Path(args.plugin_dir).expanduser().resolve() if args.plugin_dir else PLUGIN


def connect_preflight(args, login: bool = True) -> str:
    """'' when this host can run the agent, checked before the single-use code is spent (`login`: and the
    claude login is in place); else why not."""
    problem = cb.host_problem(COMMAND)
    if problem:
        return problem
    claude = shutil.which(args.claude) or args.claude
    plugin = plugin_dir(args)
    if not (plugin / ".claude-plugin" / "plugin.json").is_file():
        return f"{plugin} is not a Claude Code plugin (no .claude-plugin/plugin.json)"
    config_dir_ = str(Path(args.claude_config_dir).expanduser().resolve()) if args.claude_config_dir else ""
    login_cfg = {"CLAUDE": os.path.abspath(claude), "CLAUDE_CONFIG_DIR": config_dir_}
    local = cm.agent_job(LOCAL, args.agent)[0] or LOCAL     # redeem_into_seat checked the id and the job
    resume = resume_session_arg(args)
    return (version_problem(claude) or resolve_tmux(args, local)[1] or launcher.socket_problem(config_dir(local))
            or (auth_problem(login_cfg) if login else "") or hmac_settings(args)[2]
            or (resume_problem(config_dir_, resume, kept_session_id(local)) if resume else ""))


def connect(args) -> int:
    """Preflight, redeem the code into the agent's seat beside its root (connect_bridge's), then install
    exactly as `install` does with the seat's .env as the token env file, all inside the agent's fence."""
    _UNAPPLIED.clear()
    if getattr(args, "device", False):
        args.agent, problem = cb.device_agent(LOCAL, args.agent)
        if problem:
            print(f"error: {problem}; no approval was started", file=sys.stderr)
            return EXIT_UNUSABLE
    return resume_outcome(cb.fenced(args.agent, lambda: _connect(args)))


def _connect(args) -> int:
    seat, problem = cb.redeem_into_seat(args.base, args.code, args.trust_relay_host, lambda: connect_preflight(args),
                                         LOCAL, args.agent, device=getattr(args, "device", False))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    session = {k: v for k, v in vars(args).items() if k not in ("code", "trust_relay_host", "device")}

    def installed() -> int:
        print(cm.served_setup_line(SETUP_VENDOR))
        return _install(argparse.Namespace(**session, work=None, inbox=None, token_env_file=seat["seat_env"],
                                          bridge_state_dir=None, root_identity=seat["root_id"]))
    return cb.finish_connect(seat, installed, COMMAND, cb.session_flags(args))


def child_env(cfg: dict, environ=None) -> dict:
    """What `claude auth status` runs under: the allowlist plus the login's config dir."""
    env = cm.child_env_from(ENV_KEEP, environ)
    if cfg.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = cfg["CLAUDE_CONFIG_DIR"]
    return env


def run(args, popen=subprocess.Popen) -> int:
    """What the manager runs, and only it: refused without the marker the unit sets; `--launchd` is
    the entry shim that runs the launcher as a child and maps its outcome."""
    local, why = cm.job_from_env(LOCAL)
    problem = why or cm.managed_problem(LOCAL)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    if args.launchd:
        return launcher.run_launchd(cm.run_child_argv(local, __name__), popen)
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    problem = version_problem(cfg["CLAUDE"])
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    return launcher.Launcher(cfg, config_dir(local)).serve()


def auth_problem(cfg: dict, run_=subprocess.run) -> str:
    """'' when `claude auth status` says the config dir's login is in place, else why not."""
    try:
        r = run_([cfg["CLAUDE"], "auth", "status"], capture_output=True, text=True, timeout=cm.RUN_TIMEOUT_S,
                 env=child_env(cfg))
    except (OSError, subprocess.SubprocessError) as e:
        return f"claude auth status did not run ({type(e).__name__})"
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or re.search(r'"?loggedIn"?\s*:\s*false', out):
        return (f"not logged in under CLAUDE_CONFIG_DIR={cfg.get('CLAUDE_CONFIG_DIR') or '(default)'}; run "
                f"claude login there (on macOS the login lives in the Keychain under USER)")
    return ""


LABELS = ("hold", "claude")     # the holder and its consumer, in verify's and install's words


def holder_words(root: str, _rec=None) -> str:
    """Who holds the root, as verify and install both say it: hold and, once attached, its claude."""
    return cm.holder_words(root, LABELS)


def occupancy_line(root: str, local: Shape = LOCAL) -> str:
    """The shared tri-state beside the manager's state, in this shape's nouns."""
    return cm.occupancy_line(local, root, LABELS)


def trust_line(cfg: dict, root: str) -> str:
    """Whether the CLI's own folder trust for the inbox is recorded, read as the CLI reads it."""
    inbox_dir = os.path.join(root, "tasks")
    try:
        if trust.trusted(trust.config_file(cfg.get("CLAUDE_CONFIG_DIR", "")), trust.project_key(inbox_dir)):
            return f"{inbox_dir} recorded"
    except (OSError, ValueError) as e:
        return f"{inbox_dir} unreadable ({e})"
    return f"{inbox_dir} not recorded (the launcher records it before it creates the session)"


def pane_dialog(rec: dict, local: Shape = LOCAL) -> "str | None":
    """The startup dialog the recorded session's pane shows now, from a capture; None when there is none
    or no pane answers."""
    gen = rec.get("generation")
    if not gen:
        return None
    tmux, problem = launcher.configured_tmux(load_config(local)[0], job=local)
    if problem:
        return None
    tm = launcher.Tmux(launcher.socket_path(config_dir(local)), tmux)
    return trust.dialog(tm.capture(gen["pane_id"])) if tm.has_session() is True else None


def projection_lines(cfg: dict, local: Shape = LOCAL) -> list:
    """Pending projection cases: a claude-local card nobody has projected yet, with why."""
    out = []
    store_root = Path(cfg.get("HITL_STORE") or "")
    if not store_root.is_dir():
        return out
    store, mgr = card.manager(store_root)
    for req in card.pending(store):
        if mgr.needs_projection(req.id):
            why = "no primary gateway" if not (store_root.parent.parent / "owner-routing.json").exists() \
                else "gateway predates claude-local"
            out.append(f"INFO pending projection: {req.id} ({why}); on this machine: "
                       f"{cm.job_command(local, 'stop --confirm')}")
    return out


def selected(args) -> "Shape | None":
    """The job --agent names, else the only one installed; None (said) when several are and none is named."""
    local, problem = cm.select_job(LOCAL, getattr(args, "agent", None), getattr(args, "work", None),
                                   getattr(args, "single", False), getattr(args, "key", None))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
    return local


def verify(args) -> int:
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    bridge = cb.bridge_shape(local)
    results: list = []
    cfg, problem = load_config(local)
    cm.check(results, not problem, "config", cm.config_problem(local, problem) or str(config_path(local)))
    if problem:
        return 1
    problem = version_problem(cfg["CLAUDE"])
    cm.check(results, not problem, "claude", problem or f"{cfg['CLAUDE']} {_v(cli_version(cfg['CLAUDE']))}")
    if not problem:
        problem = auth_problem(cfg)
        cm.check(results, not problem, "login", problem or "claude auth status: logged in")
    tmux, problem = launcher.configured_tmux(cfg, job=local)
    found, problem = (None, problem) if problem else launcher.tmux_check(tmux)
    cm.check(results, not problem, "tmux", problem or "tmux %s at %s" % (".".join(map(str, found or ())), tmux))
    problem = launcher.socket_problem(config_dir(local))
    sock = launcher.socket_path(config_dir(local))
    cm.check(results, not problem, "socket", problem or f"{sock} ({len(str(sock).encode())} bytes)")
    plugin, fell_back = resolve_plugin_dir(cfg["PLUGIN_DIR"])
    cm.check(results, (plugin / ".claude-plugin" / "plugin.json").is_file(), "plugin",
             f"recorded plugin dir {cfg['PLUGIN_DIR']} missing; using the shipped plugin {plugin} (re-run "
             f"{cm.job_command(local, 'install')} to record it)" if fell_back else str(plugin))
    for key in ("INBOX_DIR", "RESULTS_DIR"):
        cm.check(results, Path(cfg[key]).is_dir(), key.lower().replace("_dir", ""), cfg[key])
    key, mode = cfg.get("HMAC_KEY_FILE"), hmac_policy.mode(cfg)
    problem = key_problem(key) if mode != hmac_policy.OFF else ""
    cm.check(results, not problem, "hmac key",
             (f"strict mode: {problem}" if mode == hmac_policy.STRICT else problem) if problem
             else key or "none (every task reads unsigned)")
    print("INFO hmac mode: " + hmac_policy.describe(cfg))
    if hmac_policy.legacy_opt_out(cfg):
        print("WARN hmac mode: legacy opt-out (HMAC_STRICT recorded empty by an older install --no-hmac-strict): not "
              "strict; unsigned and unverifiable envelopes are submitted. Reinstall without --no-hmac-strict for strict")
    print("INFO non-owner tasks: " + ("refused (--no-allow-non-owner)" if cfg.get(inbox.ALLOW_NON_OWNER) == "0"
                                      else "answered on an isolated read-only `claude -p` turn, never this session "
                                           "(the default; --no-allow-non-owner opts out)"))
    print("INFO collaborator tasks: " + ("refused (--no-allow-collaborator)" if cfg.get(inbox.ALLOW_COLLABORATOR) == "0"
                                         else "submitted into this session with the non-owner note (the default; "
                                              "--no-allow-collaborator opts out)"))
    root = cm.work_root(cfg)
    if cfg.get("BRIDGE_STATE_DIR"):
        want = card.store_root(bridge_state(cfg))
        cm.check(results, cfg.get("HITL_STORE") == str(want), "hitl store",
                 cfg.get("HITL_STORE") or "none" if cfg.get("HITL_STORE") != str(want)
                 else f"{cfg['HITL_STORE']} (the bridge's, beside its default store under {bridge_state(cfg)})")
    else:
        # The store names the bridge's state dir itself here, so no row can check it against anything else.
        print(f"INFO hitl store: {cfg.get('HITL_STORE')} (a config from before BRIDGE_STATE_DIR: the bridge's state dir "
              f"is read as its parent; run {cm.job_command(local, 'install')} to record it)")
    print(f"INFO agent: {cfg.get('AGENT_ID') or 'not recorded (an explicit root with no known agent id)'}")
    problem = bridge_problem(cfg, bridge=bridge)
    cm.check(results, not problem, "bridge", problem or f"a connected bridge feeds {root}/tasks and {root}/results")

    cm.verify_tail(local, cfg, results, occupancy=lambda root_: occupancy_line(root_, local),
                   relay=lambda results_: cb.relay_rows(results_, cfg, COMMAND, bridge))
    print(f"INFO session id: {cfg['SESSION_ID']}")
    print(f"INFO folder trust: {trust_line(cfg, root)}")
    alarm = records.read_progress_alarm(config_dir(local))
    if alarm:
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(alarm["since"])) if isinstance(
            alarm.get("since"), (int, float)) else "an unknown time"
        cm.check(results, False, "progress", "progress record unwritable since %s (%s); intake stays closed until a "
                 "durable write" % (since, alarm.get("error") or "unknown"))
    try:
        plugin = records.load_plugin(root)
        stuck = detector.stuck_answers(dict(plugin, stuck=inbox.unresolved_stuck(root, plugin.get("stuck"))))
    except records.RecordError:
        stuck = {}
    if stuck:
        cm.check(results, False, "unanswered", "tasks without an answer, retried with backoff: " + ", ".join(
            "%s since %s (%s)" % (t, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v["since"])), v.get("detail") or "")
            for t, v in sorted(stuck.items())))
    rec = records.load_supervisor(root)
    waiting = pane_dialog(rec, local)
    if waiting:
        cm.check(results, False, "session", f"the pane waits at Claude Code's {waiting} dialog, so no task is "
                 f"answered; run {cm.job_command(local, 'attach')} and answer it")
    if rec.get("stall"):
        print(f"INFO {'needs attention' if rec['stall'].get('reason', '').startswith('abnormal') else 'suspected hang'}: "
              f"{rec['stall'].get('reason')} (card {(rec.get('hitl') or {}).get('id') or 'not raised'})")
    if rec.get("title_changed"):
        seen = rec["title_changed"]
        print(f"INFO {launcher.TITLE_CHANGED}: the pane title is {seen.get('seen')!r}, not the recorded token; every "
              f"fenced stop is withheld until the session is recreated")
    if rec.get("fence_uncertain"):
        print(f"INFO the pane-key guard on {sock} is uncertain: creation is fenced until recovered")
    for line in projection_lines(cfg, local):
        print(line)
    print(f"INFO attach: {cm.job_command(local, 'attach')}")
    return 0 if all(results) else 1


def stop_stray(cfg: dict, local: Shape = LOCAL) -> str:
    """uninstall, after the manager stop: a session the dead launcher left is stopped through the
    same fenced path (/exit, bounded, kill-session, the server's exit); '' or why not."""
    rec = records.load_supervisor(cm.work_root(cfg))
    if not rec.get("generation"):
        return ""
    lc = launcher.Launcher(cfg, config_dir(local))
    if lc.tm.has_session() is not True:
        return ""
    outcome = lc.stop_session(rec, "uninstall")
    return "" if outcome in (launcher.STOPPED, launcher.UNCLEAN) else f"the session could not be stopped ({outcome})"


def _stop_and_unregister(cfg: dict, local: Shape = LOCAL) -> str:
    problem = stop_stray(cfg, local) or unwire_bridge(cfg, cb.bridge_shape(local))
    if not problem and cfg.get("HITL_STORE"):
        card.unregister_install(cfg["HITL_STORE"], card.opaque_install(task_io.install_id(), cm.work_root(cfg)))
    return problem


def uninstall(args) -> int:
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    return cm.uninstall(local, before_free=lambda cfg: _stop_and_unregister(cfg, local), token_file=kept_token,
                        cleanup=lambda: [launcher.remove_run_dir(config_dir(local))])


def list_cmd(_args) -> int:
    return cm.list_jobs(LOCAL)


def attach(args) -> int:
    """tmux attach on the job's socket: the same session, under the same lock; /exit ends it and
    the launcher starts the next one by id. With --view the client is read-only: tmux itself takes
    no key from it but detach, so a window that only shows the session cannot type into it."""
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    tmux, problem = launcher.configured_tmux(cfg, job=local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    sock = str(launcher.socket_path(config_dir(local)))
    view = ["-f", "read-only,ignore-size"] if getattr(args, "view", False) else []
    os.execv(tmux, [tmux, "-u", "-S", sock, "attach"] + view + ["-t", "=%s" % SESSION_NAME])


# What the app's settings page offers: the aliases Claude Code's /model takes (claude_model_switch.MODEL_RE).
MODELS = (("default", "Default"), ("opus", "Opus"), ("sonnet", "Sonnet"), ("haiku", "Haiku"), ("fable", "Fable"))


def model(args) -> int:
    """Print the agent's model, or switch the running session's with Claude Code's own /model."""
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    if not args.model:
        # `current` is the model Claude Code last said it switched to (none: the CLI's own default); every
        # turn runs in the one session, whoever sends it, and a restart keeps it (hold.claude_argv).
        now = launcher.switched_model(cm.work_root(cfg)) or None
        # `pending` is a pick kept for the session's next start: it could not be typed when it was made.
        print(json.dumps({"model": now, "current": now, "available": [{"id": m, "name": n} for m, n in MODELS],
                          "pending": launcher.wanted_model(cm.work_root(cfg)) or None}))
        return 0
    lc = launcher.Launcher(cfg, config_dir(local))
    switched, line = lc.switch_model(records.load_supervisor(cm.work_root(cfg)), args.model, confirm=args.confirm,
                                     pend=True)
    pending = not switched and launcher.wanted_model(cm.work_root(cfg)) == args.model
    print(json.dumps({"switched": switched, "model": args.model, "detail": line,
                      **({"pending": args.model} if pending else {})}))
    return 0 if switched or pending else 1


ROUTE_NOTE = ("from here I cannot tell whether this agent's session goes through the credential proxy; if it does, "
              "the proxy's sign-in decides its account and this one changes nothing. Ask the agent which account it is "
              "on to check")
NOT_AT_A_TERMINAL = ("a sign-in is started only at a terminal: in the app, open Settings, this agent's Connections "
                     "card, Switch account (the code goes into the app's own box, never into a chat). Nothing was done")


def account_env(cfg: dict, local) -> dict:
    """What `claude auth` runs under for this agent: the allowlist of this command's own environment
    and the agent's config dir. Run by the agent, that is its session's environment, proxy address
    included. Run at a terminal it is the person's, which says nothing of the session's: the session's
    environment is not read from outside it."""
    return child_env(cfg)


def other_agents_dirs(local, strict: bool = False) -> list:
    """The Claude config dirs of every other installed job, for the "is this dir this agent's alone" check.
    `strict`: a config root that cannot be listed, or a job's config that cannot be read or parsed, raises,
    instead of reading as no other agent (or one with no config dir)."""
    mine, found = config_path(local), []
    try:
        paths = _strict_confs(cm.config_root()) if strict else sorted(cm.config_root().rglob("*.conf"))
    except OSError:
        if strict:
            raise
        return found
    for path in paths:
        if path != mine:
            read = cm.read_config if strict else cm.read_config_lenient
            found.append(read(path).get("CLAUDE_CONFIG_DIR") or "")
    return [d for d in found if d]


def _strict_confs(root: Path) -> list:
    """Every `*.conf` under `root` (what `rglob` finds, symlinked dirs not descended), raising on anything
    that cannot be looked at: `rglob`, `lexists` and `os.walk` each turn some errors into "nothing there",
    which would read as fewer agents. Only a root that is not there (FileNotFoundError) is no agent."""
    try:
        os.lstat(root)
    except FileNotFoundError:
        return []
    found = []

    def walk(folder):
        with os.scandir(folder) as entries:         # a folder that cannot be listed, or read on, raises
            for entry in entries:
                if entry.name.endswith(".conf"):
                    found.append(Path(entry.path))
                if entry.is_dir(follow_symlinks=False):     # raises where it cannot tell, never guesses
                    walk(entry.path)
    walk(root)
    return sorted(found)


def sign_in_refused() -> str:
    """'' when this run may start or finish a sign-in, else why not: only with a terminal on its input.
    That is a person at a terminal, or the app's settings, which run the command under one. An agent's
    own shell has none, so no message in a room, whoever sent it, can have the agent sign in or hand a
    sign-in link or code through a chat."""
    return "" if sys.stdin.isatty() else NOT_AT_A_TERMINAL


def typed_code() -> str:
    """The code the sign-in page showed, typed at the terminal without being echoed (so it is in no
    scrollback or recording); from a stream that is not a terminal it is read as a line."""
    return getpass.getpass("") if sys.stdin.isatty() else sys.stdin.readline()


START_SAY = ("Open this link and sign in, then enter the code the page shows where you started this (the link "
             "works for 10 minutes, the code once): %s")


def account(args) -> int:
    """Print the Anthropic account of the agent's Claude config dir, or sign it in again in the browser
    of this computer. A new sign-in applies when the session next starts."""
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    env, changed = account_env(cfg, local), ""
    # At a terminal a missing proxy address is not an answer: the session may still have one.
    unknown_route = sys.stdin.isatty() and not env.get(accounts.PROXY_VAR)
    waiting = config_dir(local) / "account-sign-in"
    if args.cancel:
        print(json.dumps({"changed": "", "cancelled": accounts.cancel(waiting)}))
        return 0
    if args.start or args.switch or args.code:
        refused = sign_in_refused()
        if refused:
            print(json.dumps({"changed": "", "detail": refused, **accounts.status(cfg, env)}))
            return 1
    others = other_agents_dirs(local) if args.start or args.switch else ()
    if args.start:
        try:
            link = accounts.start(cfg, env, waiting, console=args.console, others=others)
        except accounts.Refused as e:
            print(json.dumps({"changed": "", "detail": str(e), **accounts.status(cfg, env)}))
            return 1
        print(json.dumps({"changed": "", "link": link, "say": START_SAY % link}))
        return 0
    if args.switch or args.code:
        try:
            ok, detail = (accounts.give_code(waiting, typed_code()) if args.code else
                          accounts.sign_in(cfg, env, console=args.console, others=others, state_dir=waiting))
        except accounts.Refused as e:
            ok, detail = False, str(e)
        if not ok:
            print(json.dumps({"changed": "", "detail": detail, **accounts.status(cfg, env)}))
            return 1
        changed = "account"
    state = accounts.status(cfg, env)
    out = {"changed": changed, **state, "say": accounts.words(state)}
    if unknown_route:
        out.update(proxy=None, **({"note": ROUTE_NOTE} if changed else {}))
    if changed:
        out["restart"] = "the running session keeps the sign-in it started with; the new one applies when it next starts"
    print(json.dumps(out))
    return 0


def stop(args) -> int:
    """The local confirmation of an open stall card, through the one accepter; the launcher applies it."""
    if not args.confirm:
        print("error: stop takes --confirm: it accepts the open stall card's Stop; without a card, attach and "
              "type /exit", file=sys.stderr)
        return EXIT_UNUSABLE
    local = selected(args)
    if local is None:
        return EXIT_UNUSABLE
    cfg, problem = load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_UNUSABLE
    outcome = accepter.local_stop(bridge_state(cfg), card.opaque_install(task_io.install_id(), cm.work_root(cfg)))
    print(outcome)
    if outcome.startswith("applied"):
        print("recorded STOPPING; the supervisor stops the session and resumes it by id")
        return 0
    return 1


def hold_cmd(args) -> int:
    return hold.main(args)


def session_options(p) -> None:
    """The session's options, shared by install and connect."""
    p.add_argument("--plugin-dir", help="an ag2space-inbox plugin directory to use instead of the one this package "
                   "ships")
    p.add_argument("--claude-config-dir", help="CLAUDE_CONFIG_DIR holding the login the session uses (default: "
                   "the CLI's own)")
    p.add_argument("--hmac-key-file", help="the task-envelope key Sutando stamps with (AG2_HMAC_KEY_FILE)")
    hm = p.add_mutually_exclusive_group()
    hm.add_argument("--hmac-strict", action="store_true", help="submit verified envelopes only (the default with "
                    "--hmac-key-file)")
    hm.add_argument("--no-hmac-strict", action="store_true", help="with --hmac-key-file, also submit unsigned and "
                    "unverifiable envelopes")
    no = p.add_mutually_exclusive_group()
    no.add_argument("--allow-non-owner", dest="non_owner", action="store_const", const="1", help="answer senders "
                    "without collaborator access (guests, plain team, and any collaborator claim the broker did not "
                    "attest) on an isolated read-only turn, never this session: a fresh `claude -p` on the agent's "
                    "login with the three read tools in an empty directory, no connector, MCP server, plugin, hook or "
                    "history, never saved (the default; kept so older install lines still work). An attested "
                    "collaborator is not covered by it: see --no-allow-collaborator")
    no.add_argument("--no-allow-non-owner", dest="non_owner", action="store_const", const="0", help="refuse those "
                    "senders with the owner-only line instead of answering them on the isolated turn")
    co = p.add_mutually_exclusive_group()
    co.add_argument("--allow-collaborator", dest="collaborator", action="store_const", const="1", help="submit attested collaborators' (Team) tasks "
                    "into this session with the non-owner note (the default; kept so older install lines still work). "
                    "The session holds the owner's history, tools and credentials with permission prompts off; the "
                    "note and the gateway's delivery guard are the bounds")
    co.add_argument("--no-allow-collaborator", dest="collaborator", action="store_const", const="0", help="refuse attested collaborators' tasks with "
                    "the owner-only line instead of submitting them")
    p.add_argument("--permission-mode", default="bypassPermissions",
                   help="the session's --permission-mode; bypassPermissions (default) suits an unattended "
                        "session, a narrower mode makes a prompting tool stall the queue")
    ses = p.add_mutually_exclusive_group()
    ses.add_argument("--new-session", action="store_true", help="rotate the session id, only once the old session "
                     "is proven gone (quiescent); else the old id is kept and said so")
    ses.add_argument("--resume-session", metavar="UUID", help="host this existing Claude Code conversation (its "
                     "transcript must be under the config dir's projects/, and no other process may have it open) "
                     "instead of a new one; replaces a kept id only once the old session is proven gone")
    p.add_argument("--mcp-proxy-command", help="the stdio ag2-mcp-proxy command line ('<node> <the desktop app's "
                   "engine/ag2-mcp-proxy.mjs>'), each path quoted when it has a space: recorded only. The session gets "
                   "the AG2 Space tools as this agent, for the owner's turns alone, only with --room-tools-preview, "
                   "both --no-allow-collaborator and --no-allow-non-owner, and the agent's own token file "
                   "(default: none, no AG2 Space tools)")
    p.add_argument("--room-tools-preview", action="store_true",
                   help="preview, off by default: with --mcp-proxy-command and both --no-allow-collaborator and "
                        "--no-allow-non-owner, start a new conversation that has the AG2 Space tools and takes only "
                        "the owner's tasks (the earlier conversation is kept, without the tools)")
    p.add_argument("--claude", default="claude", help="the claude executable (default: claude on PATH)")
    p.add_argument("--tmux", help="the tmux executable, 3.2 or newer, recorded for every later command (default: the "
                   "recorded one, else PATH, the desktop app's engine/bin, %s)" % ", ".join(launcher.TMUX_DIRS))


def agent_option(p):
    return cm.job_options(p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog=COMMAND, description="A Claude Code session in a tmux pane on this machine as "
                                 "an s.space agent (Mods API, CLI %s+)." % _v(MIN_CLI))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="record the paths, mint the session id, write the unit, have the manager "
                       "start the session (a reinstall stops the old one first)")
    cm.replace_option(p)
    p.add_argument("--work", help="an explicit work root, served by a bridge you run (default: the agent's own "
                   "root, <agents dir>/<agent id>, whose bridge install wires)")
    p.add_argument("--inbox", help="an explicit work root by its <work>/tasks, as your bridge's task dir; the "
                   "result dir is <work>/results")
    tok = p.add_mutually_exclusive_group()
    tok.add_argument("--token-env-file", help="the agent's 0600 env file with REMOTE_TASK_TOKEN (and AGENT_MXID) for "
                     "the bridge install runs (default: Sparrow's device env)")
    tok.add_argument("--token-stdin", action="store_true", help="with --agent: read the agent's relay token "
                     "(<relay_url>|<secret>, or its REMOTE_TASK_TOKEN= line) from stdin, asked for without echo on "
                     "a terminal, and write it to the agent's seat (mode 600) as connect does; the agent's job must "
                     "be stopped")
    p.add_argument("--bridge-state-dir", help="with an explicit root: the AGENT_CONNECT_STATE_DIR of the bridge you "
                   "run, where verify reads its status and the card store sits (default: Sparrow's state dir)")
    p.add_argument("--agent", help="the agent's Matrix ID, checked against the one the token env file names")
    p.add_argument("--key", help="the agent key of the job this install must be (checked, never chosen by it)")
    p.add_argument("--single", action="store_true", help="checked: this install must be the fixed job")
    session_options(p)
    p.set_defaults(func=install, parser=p)
    c = sub.add_parser("connect", help="check this machine, redeem the one-time code from s.space for the agent's "
                       "relay credential, write it to the agent's seat (mode 600), then install as install does")
    c.add_argument("--base", required=True, help="the s.space backend URL the code was issued by")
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
    run_help = (f"what the manager runs: the launcher of one tmux-hosted session; refused unless {cm.MANAGED_VAR}=1 "
                "is in the environment, as the unit sets it (a guard against an accidental hand start, not a "
                "security boundary; use attach to look at the session)")
    r = sub.add_parser("run", help=run_help, description=run_help)
    r.add_argument("--launchd", action="store_true", help="launchd's entry shim: runs the launcher as a child and "
                   "maps logical 75 to exit 0, everything else (and a signal death) to non-zero")
    r.set_defaults(func=run)
    h = sub.add_parser("hold", help="the pane's own command (started by the launcher, never by hand): takes the "
                       "root, publishes, gates and attaches the claude child")
    h.add_argument("--generation", required=True, help="the 32-hex generation nonce")
    h.add_argument("rest", nargs=argparse.REMAINDER)
    h.set_defaults(func=hold_cmd)
    attach_help = ("tmux attach on the adapter's own socket. Limits: it is the same session under the same lock, so "
                   "what you type is the session's (a /exit ends it and the launcher resumes it by id); /clear and "
                   "an in-pane /resume are not supported (the Mod stops intake on a session-id change: use "
                   "/compact or install --new-session); detach with the tmux prefix + d, never kill the server")
    at = agent_option(sub.add_parser("attach", help=attach_help, description=attach_help))
    at.add_argument("--view", action="store_true", help="look without typing: a read-only tmux client, which takes "
                    "no key but detach. Limit: while it is the only client the pane still takes its size")
    at.set_defaults(func=attach)
    s = agent_option(sub.add_parser("stop", help="confirm the open stall card's Stop on this machine (requires --confirm)"))
    s.add_argument("--confirm", action="store_true")
    s.set_defaults(func=stop)
    agent_option(sub.add_parser("verify", help="check every part")).set_defaults(func=verify)
    m = agent_option(sub.add_parser("model", help="print the agent's model, or switch the running session's without "
                                                   "a restart (Claude Code's own /model, typed for you)"))
    m.add_argument("model", nargs="?", help="default, opus, sonnet, haiku, fable or a claude-* id; omit to print")
    m.add_argument("--confirm", action="store_true", help="answer Claude Code's confirm dialog (a switch inside a "
                                                           "running conversation)")
    m.set_defaults(func=model)
    a = agent_option(sub.add_parser("account", help="print the Anthropic account of the agent's Claude config dir, or "
                                    "sign it in again; a new sign-in applies when the session next starts"))
    a.add_argument("--switch", action="store_true", help="sign in again: Claude Code's sign-in page opens in the browser "
                   "of this computer, and the command waits until it is finished there. Refused for an agent behind "
                   "the credential proxy, whose own sign-in decides the account")
    a.add_argument("--start", action="store_true", help="sign in again from anywhere, step 1: print the link of the "
                   "sign-in page and leave the sign-in waiting 10 minutes for its code. A sign-in (--start, --code, "
                   "--switch) runs only with a terminal on its input: by hand, or from the app's settings")
    a.add_argument("--code", action="store_true", help="step 2: read the code the sign-in page showed from standard "
                   "input (never an argument) and finish the waiting sign-in")
    a.add_argument("--cancel", action="store_true", help="end a waiting sign-in")
    a.add_argument("--console", action="store_true", help="with --switch or --start: sign in with an Anthropic Console "
                   "account in place of a Claude subscription")
    a.set_defaults(func=account)
    agent_option(sub.add_parser("uninstall", help="stop the job and the session, then remove what install wrote "
                                "(config last)")).set_defaults(func=uninstall)
    sub.add_parser("list", help="each job installed here: its agent, the manager's state, its work root and the "
                   "selector that names it").set_defaults(func=list_cmd)
    inbox.add_parser(sub)
    args = ap.parse_args(argv)
    args.argv = list(sys.argv[1:] if argv is None else argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
