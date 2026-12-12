#!/usr/bin/env python3
"""connections — manage the install's gateway connections (src/connections.py).

  list [--json]                rows joined with bridge status and state; no secrets
  add TOKEN [--yes --expected-server NAME] [--added-by owner] [--instance SLUG]
                               TOKEN is 'https://<gateway>|<secret>', or '-' to read it from stdin.
                               Without --yes: print the preview and ask before saving.
  set-primary INSTANCE         move proactive/owner-DM defaults to this connection; refused on a
                               disconnected row (disabled_cannot_be_primary); a running bridge
                               takes the room at its next reconnect ("reconnect it" is printed)
  promote INSTANCE --repo DIR --logs-dir DIR [--park]
                               make this connection primary while the old primary's bridge runs (the
                               legacy one included): start this bridge; the old one keeps answering
                               its own rooms as a secondary (--park: stop it and park its row).
                               Refused by code: disabled_cannot_be_primary, legacy_bridge_not_running,
                               new_primary_not_started, bridge_still_running (rolled back)
  move [INSTANCE] --repo DIR --logs-dir DIR [--dry-run]
                               move a connection (default: the primary or legacy row on a server with a
                               successor) to the successor server with the agent's existing secret: add the
                               successor row, promote it, re-point the agent MCP descriptor and mirror worker
                               room bindings. On a refusal (auth_rejected, agent_mismatch, no_successor,
                               no_token, unverified, successor_exists) it prints the code fallback and exits 1.
                               --dry-run checks the secret and writes nothing
  park INSTANCE                stop a secondary's bridge and park its row ('' = the legacy row);
                               refused on the primary (primary_cannot_park)
  park-legacy                  the cutover: park every connection but the primary (no_primary when none)
  unpark INSTANCE --repo DIR --logs-dir DIR
                               clear a parked row and start its bridge ('' = the legacy row, which its
                               launchers resume)
  legacy-parked                exit 0 when the legacy row is parked, else 1
  remove INSTANCE [--force]    drop the row and its vault key; the primary needs --force
  disconnect INSTANCE          stop that bridge, then keep the row, token and launch record out of
                               the plan until reconnect; refused on the primary, on the legacy
                               row (legacy_row_unmanaged) and while the bridge will not stop
                               (bridge_still_running: nothing changed)
  reconnect INSTANCE --repo DIR --logs-dir DIR   stop and relaunch that one bridge (re-enables it)
  update-token INSTANCE - --repo DIR --logs-dir DIR
                               replace the row's secret with a new code for the same server and
                               agent, re-enable and relaunch. '-' reads the code from stdin, which
                               keeps it out of the process list; a literal code in its place works
                               for scripts. Refused by code: token_source_shadowed (the row's
                               AG2_REMOTE_TOKEN_<INST> is set in the environment: unset it first),
                               token_server_mismatch, token_agent_mismatch, token_unverified (the
                               gateway did not confirm the row's agent), token_rejected,
                               legacy_row_unmanaged, bridge_still_running
  known-servers [--json]       the resolver's DotSpace instances, each with its row if one exists
  launch INSTANCE --repo DIR --logs-dir DIR [--env-only]
                               start one bridge from the launch plan (--env-only: from the
                               AG2_REMOTE_TOKEN_<INST> variable alone, when the record is unreadable)
  stop INSTANCE                stop the process holding that bridge's lease, once; the row is unchanged
                               (the lane keeper starts it again unless a declared bridge serves it)
  start INSTANCE --repo DIR --logs-dir DIR
                               launch unless a bridge already holds the lease; exit 1 naming the
                               reason when it did not start
  import-env                   rows once for REMOTE_TASK_TOKEN and each AG2_REMOTE_TOKEN_<INST>
  launch-plan                  one 'instance<TAB>token_ref<TAB>channel_dir<TAB>primary' line per bridge
  keep-lanes --repo DIR --logs-dir DIR [--max-s N]
                               one pass of the primary gateway wrapper: start each launch-plan lane
                               no bridge holds, backing off a lane that does not start; one line per try.
                               A pass still running after N seconds (default 300) says so and exits 3
  worker-mcp-credential [--worker ID] [--allow-core]
                               one JSON line for a worker seat's MCP proxy: the worker's own identity
                               and vault token; a worker with no serving identity of its own is refused
                               (exit 1, the reason on stderr), or with --allow-core answered acts_as=core
                               with the core's own lane and vault token for the seat's server only when
                               the owner set WORKER_POOL_ACT_AS_CORE=1 in the host's .env and the seat's
                               own descriptor mints at that row's gateway (stdout only)
  worker-mcp-credential-argv --worker ID --repo DIR [--python PY] [--allow-core]
                               the JSON argv a worker seat exports as AG2_MCP_WORKER_CREDENTIAL
  worker-mcp-config --worker ID --repo DIR [--python PY] [--claude-config FILE]
                               write the worker's own 0600 --mcp-config file (an ag2-space HTTP entry
                               whose headers helper mints as the worker's agent; no secret) and print
                               its path; nothing printed, any old file removed, and the reason on
                               stderr when the seat has the desktop proxy, already registers ag2-space,
                               or the worker has no identity of its own (exit 0 either way)
  worker-mcp-headers --worker ID --server NAME --endpoint URL
                               the headers helper: {"Authorization": "Bearer <short-lived token>"}
                               minted as the worker's own agent, only when discovery names URL, the
                               endpoint the session loaded (stdout only; exit 1 refused without URL or
                               on any disagreement, never the core's credential)
  moved-mcp-servers [--mcp-config PATH]
                               one line per Claude Code MCP entry that connects straight to a server
                               that moved, naming the entry, the successor and the remove command
                               (for a PATH not named .claude.json: the file to edit, no command)
                               (nothing when there is none; always exit 0)
  primary                      the primary row's instance ('' = the legacy bridge); exit 2 when none
  enabled                      each row a bridge serves (neither disabled nor parked), one instance per
                               line ('' = the legacy bridge); exit 1 when there is none
  sync-mcp-lanes [--json] [--descriptor PATH]
                               write one MCP proxy lane descriptor (+ 0600 env file) per enabled
                               connection the main descriptor does not serve, and remove stale ones;
                               a successful launch and park/disconnect/remove keep them current.
                               Exit 1 with no readable main descriptor (nothing touched)
  lane-mcp-credential --lane SLUG
                               one JSON line {lane, bearer, relay} for the MCP proxy's '(vault)' lane
                               SLUG, from the vault (stdout only; exit 3 refused, the reason on stderr)
  bridge-pid [INSTANCE]        the pid proven to hold that bridge's lease ('' = the legacy bridge);
                               nothing when none runs; exit 3 when the lease proves neither

Each verb parses, calls one unit and prints; policy lives in the module.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(REPO / "src"))

import connections  # noqa: E402


def _table(rows: list) -> str:
    head = ("INSTANCE", "SERVER", "PRIMARY", "STATE", "VERIFIED", "ADDED_BY", "LAST_OK", "TOKEN_REF")
    body = []
    for r in rows:
        st = r.get("status") or {}
        state = r.get("state", "?") + (f" ({r['reason']})" if r.get("reason") else "")
        body.append((r["instance"] or "(legacy)", r["server"] or "?", "yes" if r["primary"] else "no", state,
                     "yes" if r.get("verified") else "no", r["added_by"], str(st.get("last_ok_ts") or "-"),
                     r["token_ref"]))
    widths = [max(len(str(line[i])) for line in [head, *body]) for i in range(len(head))]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    return "\n".join(fmt.format(*line).rstrip() for line in [head, *body])


def _preview_text(p: dict) -> str:
    identity = p["agent_mxid"] or "(the gateway did not name one agent)"
    auth = {True: "accepted", False: "REJECTED", None: "not checked"}[p["authenticated"]]
    lines = [f"server:    {p['server']}" + ("" if p["verified"] else "  (unverified: from the gateway host)"),
             f"agent:     {identity}", f"gateway:   {p['gateway_url']}", f"token:     {auth}"]
    if p.get("error"):
        lines.append(f"error:     {p['error']}")
    return "\n".join(lines)


def cmd_list(args) -> int:
    rows = [connections.status_for(r, args.workspace) for r in connections.list_connections(args.workspace)]
    print(json.dumps(rows, indent=2, sort_keys=True) if args.json else (_table(rows) if rows else "no connections"))
    if not args.json:
        for level, text in connections.notes(args.workspace):
            print(f"{level}: {text}")
    return 0


def cmd_add(args) -> int:
    token = sys.stdin.read().strip() if args.token == "-" else args.token
    preview = connections.preview_connection(token)
    if args.yes:
        if not args.expected_server:
            print("connections: --yes needs --expected-server <name from the preview>", file=sys.stderr)
            return 2
        expected = args.expected_server
    else:
        print(_preview_text(preview))
        answer = input(f"Save connection to {preview['server']}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("not saved")
            return 1
        expected = preview["server"]
    row, created = connections.add_connection(token, added_by=args.added_by, expected_server=expected,
                                              instance=args.instance, preview=preview, workspace=args.workspace)
    verb = "added" if created else "already present:"
    print(f"{verb} {row['instance']} for {row['server']} (token in vault as {row['token_ref']})"
          + (" — primary" if row["primary"] else ""))
    return 0


def cmd_set_primary(args) -> int:
    row = connections.set_primary(args.instance, workspace=args.workspace)
    hint = "; its running bridge carries the proactive room after you reconnect it" if row.get("relaunch_needed") else ""
    print(f"primary is now {row['instance'] or '(legacy)'} ({row['server']}){hint}")
    return 0


def cmd_promote(args) -> int:
    row = connections.promote(args.instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace,
                              park=args.park)
    if not row["changed"]:
        print(f"{row['instance'] or '(legacy)'} is already primary")
        return 0
    parked = row["previous"]
    tail = "" if parked is None else f"; parked {parked or '(legacy)'}" + (
        f" (stopped pid {row['stopped_pid']})" if row.get("stopped_pid") else "")
    if row.get("kept") is not None:
        tail += f"; {row['kept'] or '(legacy)'} keeps running as a secondary"
    if row.get("legacy_stopped_pid"):
        tail += f"; parked the rowless legacy bridge (stopped pid {row['legacy_stopped_pid']})"
    if row.get("relaunch_needed"):
        tail += "; its bridge runs without the proactive room: restart it"
    print(f"primary is now {row['instance'] or '(legacy)'} ({row['server']}){tail}")
    return 0


def pool_room_bindings(repo: Path, workspace):
    """The worker pool's room bindings when that skill is installed, else None."""
    return connections.room_bindings_from_script(
        Path(repo) / "skills" / "worker-pool" / "scripts" / "pool_roster.py", workspace)


def cmd_move(args) -> int:
    if not args.dry_run and (args.repo is None or args.logs_dir is None):
        print("connections: move needs --repo and --logs-dir (or --dry-run)", file=sys.stderr)
        return 2
    instance = "" if args.instance == connections.LEGACY_PATH_SEGMENT else args.instance
    out = connections.try_reuse_move(instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace,
                                     dry_run=args.dry_run,
                                     room_bindings=pool_room_bindings(args.repo or REPO, args.workspace))
    if not out["ok"]:
        print(f"connections: move refused: {out['reason']}" + (f" ({out['detail']})" if out.get("detail") else ""),
              file=sys.stderr)
        if out.get("added"):
            print(f"next: the {out.get('instance')} row is saved; run move again to finish (it resumes)")
        elif out["reason"] != "successor_exists":
            print(f"next: get a connect code at {out.get('server') or 'the successor server'}'s agent portal, "
                  "then run python3 scripts/connections.py add '<code>'")
        return 1
    rooms = out.get("rooms") or []
    failed = [r for r in rooms if r.get("error")]
    verb = "would move" if out["dry_run"] else "moved"
    print(f"{verb} {out['from'] or '(legacy)'} to {out['instance']} as {out['agent_mxid']}; "
          f"agent MCP: {out['mcp']}; rooms mirrored: {len(rooms) - len(failed)}"
          + (f" ({len(failed)} refused: {', '.join(r['twin'] for r in failed)})" if failed else ""))
    return 0


def cmd_unpark(args) -> int:
    row = connections.unpark(args.instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace)
    launch = row.get("launch")
    if launch is None:
        tail = "its launchers resume it" if not row["instance"] else "not started"
    elif launch.get("ok"):
        tail = f"bridge pid {launch['pid']}"
    else:
        tail = f"start failed: {launch.get('reason') or 'launch_failed'}"
    print(f"unparked {row['instance'] or '(legacy)'} ({tail})")
    return 0 if launch is None or launch.get("ok") else 1


def cmd_park(args) -> int:
    row = connections.park(args.instance, workspace=args.workspace)
    stopped = f" (stopped pid {row['stopped_pid']})" if row.get("stopped_pid") else ""
    print(f"parked {row['instance'] or '(legacy)'}{stopped}")
    return 0


def cmd_park_legacy(args) -> int:
    out = connections.park_legacy(workspace=args.workspace)
    names = ", ".join(i or "(legacy)" for i in out["parked"]) or "nothing"
    print(f"parked {names}; {out['primary'] or '(legacy)'} stays primary")
    return 0


def cmd_legacy_parked(args) -> int:
    return 0 if connections.legacy_parked(args.workspace) else 1


def cmd_remove(args) -> int:
    row = connections.remove_connection(args.instance, force=args.force, workspace=args.workspace)
    print(f"removed {row['instance'] or '(legacy)'} ({row['token_ref']} deleted from the vault)")
    return 0


def cmd_disconnect(args) -> int:
    row = connections.disconnect(args.instance, workspace=args.workspace)
    stopped = f"stopped pid {row['stopped_pid']}; " if row.get("stopped_pid") else ""
    print(f"disconnected {args.instance} ({stopped}token kept in vault as {row['token_ref']}; "
          "reconnect to resume)")
    return 0


def cmd_known_servers(args) -> int:
    servers = connections.known_servers(args.workspace)
    if args.json:
        print(json.dumps(servers, indent=2, sort_keys=True))
        return 0
    head = ("SERVER", "CONNECTED", "INSTANCE", "PRIMARY", "DISABLED")
    body = [(s["server"], "yes" if s["connected"] else "no", s["instance"] or "-",
             "yes" if s["primary"] else "no", "yes" if s["disabled"] else "no") for s in servers]
    widths = [max(len(str(line[i])) for line in [head, *body]) for i in range(len(head))]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    print("\n".join(fmt.format(*line).rstrip() for line in [head, *body]) if servers else "no known servers")
    return 0


def cmd_launch(args) -> int:
    record = connections.launch(args.instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace,
                                env_only=args.env_only)
    print(f"launched {args.instance} (pid {record['pid']})")
    return 0


def cmd_stop(args) -> int:
    pid = connections.stop_bridge(args.instance, workspace=args.workspace)
    print(f"stopped {args.instance or '(legacy)'} (pid {pid})" if pid else f"{args.instance or '(legacy)'} was not running")
    return 0


def cmd_start(args) -> int:
    record = connections.start(args.instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace)
    if not record.get("ok"):
        print(f"connections: {args.instance} did not start: {record.get('reason') or 'launch_failed'}", file=sys.stderr)
        return 1
    print(f"{'already running' if record.get('lease') == 'already_running' else 'started'} {args.instance} (pid {record['pid']})")
    return 0


def cmd_reconnect(args) -> int:
    record = connections.reconnect(args.instance, repo=args.repo, logs_dir=args.logs_dir, workspace=args.workspace)
    stopped = f"stopped pid {record['stopped_pid']}, " if record.get("stopped_pid") else ""
    print(f"reconnected {args.instance} ({stopped}pid {record['pid']})")
    return 0


def cmd_update_token(args) -> int:
    token = sys.stdin.read().strip() if args.token == "-" else args.token
    row = connections.update_token(args.instance, token, repo=args.repo, logs_dir=args.logs_dir,
                                   workspace=args.workspace)
    launched = row.get("launch") or {}
    relaunch = (f"relaunched, pid {launched['pid']}" if launched.get("ok") else
                f"relaunch failed: {launched.get('reason') or 'launch_failed'}")
    print(f"updated token of {args.instance} ({row['server']}; vault key {row['token_ref']} replaced; {relaunch})")
    return 0


def cmd_import_env(args) -> int:
    created = connections.import_from_env(os.environ, workspace=args.workspace)
    for row in created:
        print(f"imported {row['instance'] or '(legacy)'} from {row['token_ref']}")
        if row.get("relaunch_needed"):
            print(f"{row['instance']} is now primary; its running bridge has no proactive room until it restarts")
    for ref in connections.removed_env_refs(args.workspace):
        if os.environ.get(ref, "").strip():
            print(f"{ref}: connection removed earlier; unset the variable")
    if not created:
        print("nothing to import")
    return 0


def cmd_primary(args) -> int:
    """Print the primary row's instance ('' for the legacy bridge); exit 2 when none is primary."""
    inst = connections.primary_instance(args.workspace)
    if inst is None:
        return 2
    print(inst)
    return 0


def cmd_bridge_pid(args) -> int:
    """Print the pid proven to hold the instance's bridge lease; nothing when none runs, exit 3 when
    the lease proves neither (`connections.bridge_pid`). A caller may signal only a printed pid."""
    try:
        pid = connections.bridge_pid(args.instance, args.workspace)
    except connections.BridgeLeaseIndeterminate as e:
        print(f"connections: {e}", file=sys.stderr)
        return 3
    if pid:
        print(pid)
    return 0


def cmd_enabled(args) -> int:
    rows = connections.enabled_rows(args.workspace)
    for r in rows:
        print(r["instance"])
    return 0 if rows else 1


def cmd_worker_mcp_credential(args) -> int:
    """One JSON line telling a worker seat's MCP proxy whose credential to mint with
    (`connections.worker_mcp_credential`): the worker's own, with its secret, or with --allow-core `acts_as: core`, with the core's own only under the owner's word and the seat's descriptor (`connections._act_as_core_credential`). The only
    command here that prints a secret, to stdout alone, for the proxy's memory. Exit 1 refused."""
    worker = args.worker or connections.session_worker()
    try:
        cred = connections.worker_mcp_credential(worker, workspace=args.workspace, server=args.server or None,
                                                 allow_core=args.allow_core)
    except connections.NoWorkerCredential as e:
        print(f"worker-mcp-credential: refused, {e.reason}: {e.detail}", file=sys.stderr)
        return 1
    print(json.dumps(cred, sort_keys=True))
    return 0


def cmd_lane_mcp_credential(args) -> int:
    """One JSON line with a `(vault)` lane's bearer for the MCP proxy (`connections.lane_mcp_credential`),
    to stdout alone; a refusal names its reason, never the secret, on stderr and exits 3."""
    # The proxy logs only the first stderr line, and runs this with no CLAUDE_CONFIG_DIR.
    os.environ.setdefault("SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER", "1")
    try:
        cred = connections.lane_mcp_credential(args.lane, workspace=args.workspace)
    except connections.NoLaneCredential as e:
        print(f"lane-mcp-credential: refused, {e.reason}: {e.detail}", file=sys.stderr)
        return 3
    print(json.dumps(cred, sort_keys=True))
    return 0


def cmd_worker_mcp_credential_argv(args) -> int:
    """The JSON argv a worker seat exports as AG2_MCP_WORKER_CREDENTIAL (no secret, no vault read)."""
    print(json.dumps(connections.mcp_worker_credential_argv(args.worker, args.repo, args.python, args.workspace,
                                                        args.server, allow_core=args.allow_core)))
    return 0


def cmd_worker_mcp_config(args) -> int:
    out = connections.worker_mcp_config(args.worker, args.repo, args.python, args.workspace,
                                        claude_config=args.claude_config)
    if out["path"]:
        print(out["path"])
    else:
        why = connections.WORKER_MCP_CONFIG_REASONS.get(out["reason"], "")
        print(f"worker-mcp-config: none written, {out['reason']}: {why}", file=sys.stderr)
    return 0


def cmd_worker_mcp_headers(args) -> int:
    """The only output is the header line, to stdout; a refusal names its reason on stderr, never a secret."""
    os.environ.setdefault("SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER", "1")
    try:
        headers = connections.worker_mcp_headers(args.worker, args.server, args.endpoint, workspace=args.workspace)
    except (connections.NoWorkerCredential, connections.WorkerMcpEndpointRefused) as e:
        print(f"worker-mcp-headers: refused, {e.reason}: {e.detail}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - only the mint's own errors are redacted, so only they are quoted
        why = str(e) if type(e).__name__ == "McpAuthError" else type(e).__name__
        print(f"worker-mcp-headers: failed, {why}", file=sys.stderr)
        return 1
    print(json.dumps(headers))
    return 0


def cmd_moved_mcp_servers(args) -> int:
    """One line per Claude Code MCP entry on a server that moved; the config is only read."""
    for e in connections.moved_mcp_servers(args.mcp_config):
        name = json.dumps(e["name"])
        to = f"{e['successor']} ({e['mcp_url']})" if e["mcp_url"] else e["successor"]
        command = connections.mcp_remove_command(e["name"], args.mcp_config)
        fix = f"Remove it with: {command}" if command else f"It is in {json.dumps(str(args.mcp_config))}; edit that file to remove it."
        print(f"MCP server {name} connects to {e['server']}, which moved to {to}; it will not connect. {fix}")
    return 0


def cmd_launch_plan(args) -> int:
    for e in connections.launch_plan(os.environ, workspace=args.workspace):
        print(f"{e['instance']}\t{e['token_ref']}\t{e['channel_dir']}\t{1 if e['primary'] else 0}")
    return 0


def cmd_sync_mcp_lanes(args) -> int:
    out = connections.sync_mcp_lanes(args.workspace, descriptor=args.descriptor)
    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    elif not out["ok"]:
        print(f"connections: MCP lanes not synced: {out['reason']}", file=sys.stderr)
    else:
        for key in ("written", "unchanged", "removed"):
            for slug in out[key]:
                print(f"{key}\t{slug}")
        for slug, reason in sorted(out["skipped"].items()):
            print(f"skipped\t{slug}\t{reason}")
    return 0 if out["ok"] else 1


def cmd_keep_lanes(args) -> int:
    connections.keep_lanes_bounded(max_s=args.max_s, repo=args.repo, logs_dir=args.logs_dir,
                                   workspace=args.workspace)
    return 0


def _launch_args(s) -> None:
    s.add_argument("instance")
    s.add_argument("--repo", type=Path, required=True)
    s.add_argument("--logs-dir", type=Path, required=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="connections", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workspace", type=Path, default=None, help="override the resolved workspace")
    sub = p.add_subparsers(dest="verb", required=True)
    s = sub.add_parser("list"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_list)
    s = sub.add_parser("add")
    s.add_argument("token")
    s.add_argument("--yes", action="store_true", help="save without asking; needs --expected-server")
    s.add_argument("--expected-server", default=None)
    s.add_argument("--added-by", default="owner", choices=connections.ADDED_BY)
    s.add_argument("--instance", default=None)
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("set-primary"); s.add_argument("instance"); s.set_defaults(fn=cmd_set_primary)
    s = sub.add_parser("promote"); _launch_args(s)
    s.add_argument("--park", action="store_true", help="stop the old primary's bridge and park its row")
    s.set_defaults(fn=cmd_promote)
    s = sub.add_parser("move"); s.add_argument("instance", nargs="?", default=None)
    s.add_argument("--repo", type=Path, default=None); s.add_argument("--logs-dir", type=Path, default=None)
    s.add_argument("--dry-run", action="store_true", help="check the existing secret on the successor; write nothing")
    s.set_defaults(fn=cmd_move)
    s = sub.add_parser("park"); s.add_argument("instance"); s.set_defaults(fn=cmd_park)
    sub.add_parser("park-legacy").set_defaults(fn=cmd_park_legacy)
    s = sub.add_parser("unpark"); _launch_args(s); s.set_defaults(fn=cmd_unpark)
    sub.add_parser("legacy-parked").set_defaults(fn=cmd_legacy_parked)
    s = sub.add_parser("remove"); s.add_argument("instance"); s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_remove)
    s = sub.add_parser("disconnect"); s.add_argument("instance"); s.set_defaults(fn=cmd_disconnect)
    s = sub.add_parser("known-servers"); s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_known_servers)
    s = sub.add_parser("launch"); _launch_args(s); s.add_argument("--env-only", action="store_true")
    s.set_defaults(fn=cmd_launch)
    s = sub.add_parser("stop"); s.add_argument("instance"); s.set_defaults(fn=cmd_stop)
    s = sub.add_parser("start"); _launch_args(s); s.set_defaults(fn=cmd_start)
    s = sub.add_parser("reconnect"); _launch_args(s); s.set_defaults(fn=cmd_reconnect)
    s = sub.add_parser("update-token"); s.add_argument("instance")
    s.add_argument("token", metavar="TOKEN|-",
                   help="'-' reads the new code from stdin (keeps it out of the process list); "
                        "a literal 'https://<gateway>|<secret>' works for scripts")
    s.add_argument("--repo", type=Path, required=True); s.add_argument("--logs-dir", type=Path, required=True)
    s.set_defaults(fn=cmd_update_token)
    sub.add_parser("import-env").set_defaults(fn=cmd_import_env)
    sub.add_parser("launch-plan").set_defaults(fn=cmd_launch_plan)
    s = sub.add_parser("keep-lanes"); s.add_argument("--repo", type=Path, required=True)
    s.add_argument("--logs-dir", type=Path, required=True); s.set_defaults(fn=cmd_keep_lanes)
    s.add_argument("--max-s", type=float, default=connections.LANE_PASS_MAX_S)
    s = sub.add_parser("worker-mcp-credential"); s.add_argument("--worker", default="")
    s.add_argument("--server", default="", help="the identity on this server, for a worker with several")
    s.add_argument("--allow-core", action="store_true",
                   help="a worker with no serving identity of its own acts through the core's agent (opt-in)")
    s.set_defaults(fn=cmd_worker_mcp_credential)
    s = sub.add_parser("worker-mcp-credential-argv"); s.add_argument("--worker", required=True)
    s.add_argument("--repo", type=Path, required=True); s.add_argument("--python", default="")
    s.add_argument("--server", default="", help="pin the identity the seat's proxy mints with to this server")
    s.add_argument("--allow-core", action="store_true", help="carry the pool's act-as-core opt-in into the argv")
    s.set_defaults(fn=cmd_worker_mcp_credential_argv)
    s = sub.add_parser("worker-mcp-config"); s.add_argument("--worker", required=True)
    s.add_argument("--repo", type=Path, required=True); s.add_argument("--python", default="")
    s.add_argument("--claude-config", type=Path, default=None,
                   help="the seat's Claude config file (default: $CLAUDE_CONFIG_DIR/.claude.json)")
    s.set_defaults(fn=cmd_worker_mcp_config)
    s = sub.add_parser("worker-mcp-headers"); s.add_argument("--worker", required=True)
    s.add_argument("--server", required=True)
    s.add_argument("--endpoint", default="", help="the MCP url the session loaded; without it nothing is minted")
    s.set_defaults(fn=cmd_worker_mcp_headers)
    s = sub.add_parser("lane-mcp-credential"); s.add_argument("--lane", required=True)
    s.set_defaults(fn=cmd_lane_mcp_credential)
    s = sub.add_parser("moved-mcp-servers")
    s.add_argument("--mcp-config", type=Path, default=None, help="the Claude Code config (default: discovered)")
    s.set_defaults(fn=cmd_moved_mcp_servers)
    sub.add_parser("primary").set_defaults(fn=cmd_primary)
    sub.add_parser("enabled").set_defaults(fn=cmd_enabled)
    s = sub.add_parser("sync-mcp-lanes"); s.add_argument("--json", action="store_true")
    s.add_argument("--descriptor", type=Path, default=None, help="the main MCP descriptor (default: discovered)")
    s.set_defaults(fn=cmd_sync_mcp_lanes)
    s = sub.add_parser("bridge-pid"); s.add_argument("instance", nargs="?", default="")
    s.set_defaults(fn=cmd_bridge_pid)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except connections.ConnectionsError as e:
        print(f"connections: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
