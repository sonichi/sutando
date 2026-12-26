#!/usr/bin/env python3
"""A pool worker's own agent identity: give one, show it, rotate it, take it away.

A worker can run as an agent of its own instead of through the core's. That agent is a
connection row naming the worker (src/connections.py, "a pool worker's own identity"): a lane
of its own that answers only what is addressed to that agent, hands every task it queues to the
worker, and posts nothing proactively. Retiring the worker (pool_manage retire) takes it away.

A worker holds at most one agent per server, so it can have one on each homeserver the core is
connected to: `--device-flow --lane INSTANCE` adds it on that core lane's server. `show` lists them
all; `rotate` and `remove` act on the one on `--server`, which may be left out while there is one.

    python3 pool_identity.py [--workspace WS] add <worker> --repo REPO --logs-dir DIR [TOKEN|-] [--yes --expected-server NAME] [--shared-dirs]
    python3 pool_identity.py [--workspace WS] add <worker> --device-flow --label LABEL [--display-name TEXT] [--lane INSTANCE] [--shared-dirs]
    python3 pool_identity.py [--workspace WS] show <worker> [--server SERVER]
    python3 pool_identity.py [--workspace WS] rotate <worker> --repo REPO --logs-dir DIR [TOKEN|-] [--server SERVER]
    python3 pool_identity.py [--workspace WS] rotate <worker> --device-flow --label LABEL [--lane INSTANCE]
    python3 pool_identity.py [--workspace WS] remove <worker> [--server SERVER]
    python3 pool_identity.py [--workspace WS] provision-begin <worker> [--role ROLE] [--lane INSTANCE]
    python3 pool_identity.py [--workspace WS] provision-wait <worker> --operation-id ID --name NAME
                                              [--display-name TEXT] [--role TEXT] [--timeout SECONDS] [--lane INSTANCE]
    python3 pool_identity.py [--workspace WS] provision-finish <worker> --claim-id ID --agent-id MXID [--lane INSTANCE]
    python3 pool_identity.py [--workspace WS] provision-abort <worker>
    python3 pool_identity.py [--workspace WS] retire-remote <worker> [--local-anyway]
    python3 pool_identity.py [--workspace WS] card-reply --task-file PATH
    python3 pool_identity.py [--workspace WS] link [<worker> ...] [--missing] [--lane INSTANCE]
    python3 pool_identity.py [--workspace WS] rooms <worker>
    python3 pool_identity.py [--workspace WS] worked <worker>
    python3 pool_identity.py [--workspace WS] hand-room <worker> --room ROOM [--wait SECONDS]
    python3 pool_identity.py [--workspace WS] join-room <worker> --room ROOM [--wait SECONDS]
    python3 pool_identity.py [--workspace WS] return-room <worker> --room ROOM [--binding KEY ...] [--wait SECONDS]

TOKEN is the agent's access token from its settings page in AG2 Space. Leave it out to type it
at a hidden prompt, or pass '-' to read it from stdin; it is stored in the secret vault, never in
a file, and never printed. `add` shows what the token's gateway says before anything is saved.

A worker's first agent (`add`, pasted or `--device-flow`) also moves the worker onto that agent's own task
and result folders before its lane starts, as `worker_lane.py migrate-dirs --apply` does: work already
delivered to it moves or is handed back, and the output says `dirs`. `--shared-dirs` keeps it on the shared
folders: use it only when something still reads this worker's work from the shared `tasks/` and `results/`
(`migrate-dirs --apply` switches it later). `rotate` never changes a worker's folders. `provision-*` does
not switch them either; run `migrate-dirs --apply` after it.

`--device-flow` needs no pasted token either (pool_device_connect.py): the core starts s.space's
device-connect flow for agent LABEL, sends the owner the approval link in their DM, waits until they
approve it in a browser (or the link expires, which it reports), checks the agent and its owner, and
saves the token in the vault. It prints one JSON line with the agent id and a status. The owner sees an
approval card (the text note when no card can be posted); once the link expires, the card's "Get a new
link" button replies "Get a new link for <worker>", and `card-reply` on that task starts the same flow again
in the background, for the owner only; a click that matches no card this agent posted prints
`forged_or_stale_click` with the one line to say, and nothing acts on it.

`link` is for a worker that was created without an agent of its own, or whose approval never landed
(pool_identity_request.py). `link <worker>` runs the step creation runs: the owner gets the approval
link now. `link --missing` posts one card per such worker in the owner's DM, each with a "Give <worker>
its own agent" button that starts that flow on a tap; a worker already asked is not asked again, but
an invite that was recorded and never reached the owner (an interrupted run, a note that could not be
queued) is delivered again. With neither, it lists them. One line per worker, and exit 0 unless one named
worker could not be asked or one invite could not be delivered.

The `provision-*` verbs need no pasted token (pool_provision.py). `provision-begin` prints the
SHA-256 the `agent.create` Action takes and a suggested name. `provision-wait` makes that call as
the core's own agent, asks again until the owner has approved it, and redeems the claim at once;
`provision-finish` redeems a claim an earlier call already returned, for the agent id it returned.
Both print the agent id and a status. `retire-remote` removes the identity once its server rejects
the token. Each prints one JSON line and never a secret.

`rooms` lists the rooms bound to a worker, and `worked` the unbound rooms it worked in as the core's
agent, one line of JSON. `hand-room` hands a bound room from the core's agent to the worker's own agent
(pool_room_handoff.py): the core invites it, waits up to SECONDS for it to join, leaves, and drops the
binding; the core never leaves a room the worker's agent is not confirmed in. Its `status` is handed,
waiting, unknown, skipped, not_bound or failed. `join-room` only invites the worker's agent and waits for
it; the core stays and no binding changes (joined, waiting, skipped or failed). `return-room` undoes a
hand-off: the worker's agent invites the core's agent back, and once it is joined the room is bound to the
worker again (each --binding, default the room's id) and the worker's agent leaves (returned, waiting,
skipped or failed).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
sys.path[:0] = [p for p in (str(_HERE), str(_REPO / "src")) if p not in sys.path]

import agent_card
import connections
import pool_device_connect
import pool_provision
import pool_room_handoff
import pool_roster as pr
from workspace_default import resolve_workspace


def live_worker(workspace: Path, name: str) -> str:
    """The roster id `name` (an id or a label) names; SystemExit when no live worker answers to it."""
    roster = pr.load_roster(workspace) or {}
    wid = pr.resolve_label(roster, name)
    row = (roster.get("workers") or {}).get(wid)
    if wid == pr.CORE or not isinstance(row, dict) or row.get("state") == "retired":
        raise SystemExit(f"pool_identity: no live pool worker {name!r}")
    return wid


def read_token(arg, prompt: str) -> str:
    if arg == "-":
        return sys.stdin.read().strip()
    if arg:
        return arg.strip()
    import getpass
    return getpass.getpass(prompt).strip()


def preview_text(p: dict) -> str:
    return "\n".join([f"server:  {p.get('server')}" + ("" if p.get("verified") else "  (unverified)"),
                      f"agent:   {p.get('agent_mxid') or '(the gateway did not name one agent)'}",
                      f"owner:   {p.get('owner_mxid') or '(the gateway named no owner)'}",
                      f"token:   {({True: 'accepted', False: 'REJECTED', None: 'not checked'})[p.get('authenticated')]}"]
                     + ([f"error:   {p['error']}"] if p.get("error") else []))


def reseat_after_add(ws: Path, repo, wid: str) -> dict:
    """A seat started before the worker had its own agent keeps acting as the core's until it restarts."""
    import pool_manage
    try:
        out = pool_manage.reseat(ws, repo or _REPO, wid)
    except Exception as e:  # noqa: BLE001 — the identity is saved; the restart is reported, never raised
        out = {"result": "failed", "why": f"{type(e).__name__}: {e}"}
    if out.get("result") not in ("reseated", "skipped"):
        print(f"worker {wid}'s seat has not restarted onto its own agent: {out.get('why') or out.get('result')}; "
              f"restart it with: pool_manage.py reseat {wid}", file=sys.stderr)
    return out


def dirs_said(wid: str, dirs: dict) -> str:
    """A first agent's folder state ("own", "migrating", "shared"); one that stopped says how to finish it."""
    if dirs.get("why"):
        print(f"worker {wid}'s folders: {dirs['why']}; finish with: worker_lane.py migrate-dirs "
              f"--worker {wid} --apply", file=sys.stderr)
    return str(dirs.get("state") or ("own" if dirs.get("own") else "shared"))


def cmd_device_flow(args, ws: Path, *, rotate: bool) -> int:
    """The device flow; a resend attempt (--resend-id) that ends without a new card says why and frees its button."""
    resend_id = getattr(args, "resend_id", None) or ""
    try:
        rc, why = _device_flow(args, ws, rotate=rotate)
    except Exception as e:
        pool_device_connect.resend_failed(ws, args.worker, resend_id, f"it stopped ({type(e).__name__})")
        raise
    if rc != 0:
        pool_device_connect.resend_failed(ws, args.worker, resend_id, why or "the approval flow did not start")
    return rc


def _device_flow(args, ws: Path, *, rotate: bool) -> tuple:
    wid = live_worker(ws, args.worker)
    if not args.label:
        print("pool_identity: --device-flow needs --label <the agent's name>", file=sys.stderr)
        return 2, "it was started without the agent's name"
    label = str(((pr.load_roster(ws) or {}).get("workers") or {}).get(wid, {}).get("label") or args.worker)
    def start_lane(row):
        if args.no_start:
            return None
        try:
            return connections.start_added(row, repo=args.repo or _REPO, logs_dir=args.logs_dir or ws / "logs",
                                           workspace=ws)
        except connections.ConnectionsError as e:
            return {"ok": False, "reason": str(e)}
    try:
        out = pool_device_connect.connect(
            wid, label=args.label, display_name=args.display_name or "", worker_label=label, rotate=rotate,
            workspace=ws, lane=args.lane, base=args.base or "", repo=args.repo, logs_dir=args.logs_dir,
            start_lane=start_lane, say=lambda text: print(text, file=sys.stderr, flush=True),
            own_dirs=not getattr(args, "shared_dirs", False) and not rotate)
    except pool_device_connect.DeviceConnectError as e:
        print(f"pool_identity: {e}", file=sys.stderr)
        print(json.dumps({"status": e.status}, sort_keys=True))
        return 1, str(e)
    launch = out.get("launch")
    started = launch is None or bool(launch.get("ok"))
    if not started:
        print(f"lane {out['row']['instance']} not started: {launch.get('reason')}", file=sys.stderr)
    status = out["status"] if started else "stored_lane_not_started"
    line = {"agent_id": out["agent_id"], "status": status}
    if "dirs" in out:
        line["dirs"] = dirs_said(wid, out["dirs"])
    if not rotate and not args.no_start:
        line["seat"] = reseat_after_add(ws, args.repo, wid).get("result")
    print(json.dumps(line, sort_keys=True))
    return (0, "") if started else (1, "")


def cmd_add(args, ws: Path) -> int:
    if args.device_flow:
        return cmd_device_flow(args, ws, rotate=False)
    wid = live_worker(ws, args.worker)
    token = read_token(args.token, f"Access token for {args.worker}'s own agent (hidden): ")
    preview = connections.preview_connection(token)
    if args.yes:
        if not args.expected_server:
            print("pool_identity: --yes needs --expected-server <the server the preview names>", file=sys.stderr)
            return 2
        expected = args.expected_server
    else:
        print(preview_text(preview))
        if input(f"Save this agent as {args.worker}'s own identity? [y/N] ").strip().lower() not in ("y", "yes"):
            print("not saved")
            return 1
        expected = str(preview.get("server") or "")
    first = not connections.worker_identities(wid, ws)
    try:
        with pool_device_connect.fenced(wid, ws):
            row, created = connections.add_worker_identity(wid, token, expected_server=expected, preview=preview,
                                                           workspace=ws)
        print(f"{'added' if created else 'already present:'} {row['instance']}: worker {wid} runs as "
              f"{row.get('agent_mxid') or '?'} (token in the vault as {row['token_ref']})")
        if created and first and not args.shared_dirs:
            print(f"dirs: {dirs_said(wid, pool_device_connect.switch_to_own_dirs(wid, ws))}")
        with pool_device_connect.fenced(wid, ws):
            launch = connections.start_added(row, repo=args.repo, logs_dir=args.logs_dir, workspace=ws)
    except pool_device_connect.DeviceConnectError:
        print(f"pool_identity: worker {wid} was retired; no lane was started for it", file=sys.stderr)
        return 1
    if created:
        print(f"seat: {reseat_after_add(ws, args.repo, wid).get('result')}")
    if launch is not None and not launch.get("ok"):
        print(f"lane {row['instance']} not started: {launch.get('reason')}", file=sys.stderr)
        return 1
    print(f"lane {row['instance']} running")
    return 0


def cmd_show(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    rows = [connections.worker_identity(wid, ws, server=args.server)] if args.server \
        else connections.worker_identities(wid, ws)
    rows = [r for r in rows if r is not None]
    if not rows:
        print(f"{args.worker} has no agent of its own{' on ' + args.server if args.server else ''}; "
              "it answers through the core's")
        return 1
    keep = ("instance", "server", "agent_mxid", "agent_display_name", "token_ref", "added_by", "added_at", "disabled")
    shown = [{k: r.get(k) for k in keep} for r in rows]
    print(json.dumps(shown[0] if len(shown) == 1 else shown, indent=2, sort_keys=True))
    return 0


def cmd_rotate(args, ws: Path) -> int:
    if args.device_flow:
        return cmd_device_flow(args, ws, rotate=True)
    row = connections.worker_identity(live_worker(ws, args.worker), ws, server=args.server)
    if row is None:
        print(f"pool_identity: {args.worker} has no agent of its own to rotate"
              f"{' on ' + args.server if args.server else ''}", file=sys.stderr)
        return 1
    token = read_token(args.token, f"New access token for {args.worker}'s own agent (hidden): ")
    out = connections.update_token(str(row["instance"]), token, repo=args.repo, logs_dir=args.logs_dir, workspace=ws)
    print(f"rotated {out['instance']}; lane relaunched")
    return 0


def cmd_remove(args, ws: Path) -> int:
    roster = pr.load_roster(ws) or {}
    wid = pr.resolve_label(roster, args.worker)
    row = connections.remove_worker_identity(wid, server=args.server, workspace=ws)
    if row is None:
        print(f"{args.worker} has no agent of its own{' on ' + args.server if args.server else ''}")
        return 0
    print(f"removed {row['instance']} ({row.get('agent_mxid') or '?'}): lane stopped, row and vault secret gone; "
          "the agent stays on its server until the owner deletes it there")
    return 0


def cmd_provision_begin(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    row = ((pr.load_roster(ws) or {}).get("workers") or {}).get(wid) or {}
    out = pool_provision.begin(wid, role=args.role or str(row.get("label") or ""), workspace=ws, lane=args.lane)
    print(json.dumps(out, sort_keys=True))
    return 0


def _provisioned(args, ws: Path, out: dict, wid: str) -> int:
    """Start the new identity's lane and print the agent id and a status."""
    try:
        launch = None if args.no_start else connections.start_added(
            out["row"], repo=args.repo or _REPO, logs_dir=args.logs_dir or ws / "logs", workspace=ws)
    except connections.ConnectionsError as e:
        launch = {"ok": False, "reason": str(e)}
    started = launch is None or bool(launch.get("ok"))
    if not started:
        print(f"lane {out['row']['instance']} not started: {launch.get('reason')}", file=sys.stderr)
    line = {"agent_id": out["agent_id"], "status": "ok" if started else "stored_lane_not_started"}
    if not args.no_start:
        line["seat"] = reseat_after_add(ws, args.repo, wid).get("result")
    print(json.dumps(line, sort_keys=True))
    return 0 if started else 1


def cmd_provision_wait(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    return _provisioned(args, ws, pool_provision.provision(
        wid, args.operation_id, args.name, display_name=args.display_name or "", role=args.role or "",
        timeout=args.timeout, workspace=ws, lane=args.lane, say=lambda text: print(text, file=sys.stderr, flush=True)), wid)


def cmd_provision_finish(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    return _provisioned(args, ws, pool_provision.finish(wid, args.claim_id, args.agent_id, workspace=ws, lane=args.lane), wid)


def cmd_provision_abort(args, ws: Path) -> int:
    pool_provision.abort(pr.resolve_label(pr.load_roster(ws) or {}, args.worker))
    print(json.dumps({"status": "aborted"}))
    return 0


def cmd_retire_remote(args, ws: Path) -> int:
    roster = pr.load_roster(ws) or {}
    try:
        out = pool_provision.retire(pr.resolve_label(roster, args.worker), workspace=ws,
                                    local_anyway=args.local_anyway)
    except pool_provision.NotRetired as e:
        print(f"pool_identity: {e}", file=sys.stderr)
        return 3
    print(json.dumps(out, sort_keys=True))
    return 0 if out["status"] in ("retired", "no_identity") else 1


def cmd_card_reply(args, ws: Path) -> int:
    """A click on a worker approval card, read from the task it arrived as; the owner's only. Any other
    task prints agent_card's answer for it: a forged or stale click is refused in fixed words."""
    try:
        text = Path(args.task_file).read_text(encoding="utf-8")
    except OSError as e:
        print(json.dumps({"status": "refused", "why": f"the task file is unreadable ({type(e).__name__})"}))
        return 2
    headers, words = agent_card.reply_words(text)
    try:
        owner = str(pool_provision.core_lane(ws, None).get("owner_mxid") or "")
    except pool_provision.ProvisionError:
        owner = ""  # a card records its own lane; only one without it needs the core's owner
    verdict = agent_card.click_verdict(headers, words, ws, agent_card.lane_owner(ws, owner))
    other = agent_card.click_answer(verdict, words, (pool_device_connect.CARD_KIND,))
    if other is not None:
        print(json.dumps(other, sort_keys=True))
        return 1
    said = verdict.command
    row = ((pr.load_roster(ws) or {}).get("workers") or {}).get(said.target)
    if not isinstance(row, dict) or row.get("state") == "retired":
        print(json.dumps({"status": "refused", "why": f"no live pool worker {said.target!r}"}, sort_keys=True))
        return 2
    out = pool_device_connect.resend(said.target, workspace=ws)
    print(json.dumps(out, sort_keys=True))
    return 0 if out["status"] == "started" else 1


def cmd_link(args, ws: Path) -> int:
    """Ask the owner for an agent for workers that have none: named ones now, `--missing` by a card each."""
    import pool_identity_request as pir
    if args.missing:
        if args.worker:
            raise SystemExit("pool_identity: link takes workers or --missing, not both")
        rows = pir.invite_unlinked(ws, lane=args.lane)
        for r in rows:
            said = "card sent" if r.get("card") else "asked in the owner's DM"
            if r["status"] == "undelivered":
                said = f"not delivered ({r.get('why')}); run this again to retry"
            elif r["status"] != "invited":
                said = f"skipped ({r.get('why')})"
            print(f"{r['label']}: {said}")
        if not rows:
            print("every live pool worker has an agent of its own")
        return 1 if any(r["status"] == "undelivered" for r in rows) else 0
    if not args.worker:
        rows = pir.unlinked(ws)
        for r in rows:
            print(f"{r['label']}: no agent of its own" + (f" (approval {r['link']})" if r["link"] else ""))
        print(pir.link_prompt(ws) or "every live pool worker has an agent of its own")
        return 0
    rc = 0
    roster = (pr.load_roster(ws) or {}).get("workers") or {}
    for name in args.worker:
        wid = live_worker(ws, name)
        row = roster.get(wid) or {}
        out = pir.request(ws, wid, str(row.get("display_label") or row.get("label") or ""), lane=args.lane)
        print(f"{name}: {pir.describe(out)}")
        rc = rc or (0 if out.get("status") in ("requested", "approved", "starting") else 1)
    return rc


def cmd_rooms(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    server = str(pool_provision.core_lane(ws, None).get("server") or "")
    print(json.dumps({"worker": wid, "rooms": pool_room_handoff.bound_rooms(ws, wid, server)}, sort_keys=True))
    return 0


def cmd_worked(args, ws: Path) -> int:
    wid = live_worker(ws, args.worker)
    server = str(pool_provision.core_lane(ws, None).get("server") or "")
    print(json.dumps({"worker": wid, "rooms": pool_room_handoff.worked_rooms(ws, wid, server)}, sort_keys=True))
    return 0


def cmd_return_room(args, ws: Path) -> int:
    out = pool_room_handoff.return_room(live_worker(ws, args.worker), args.room, bindings=args.binding or None,
                                        workspace=ws, wait_s=args.wait)
    print(json.dumps(out, sort_keys=True))
    return 1 if out["status"] == "failed" else 0


def cmd_join_room(args, ws: Path) -> int:
    out = pool_room_handoff.join_room(live_worker(ws, args.worker), args.room, workspace=ws, wait_s=args.wait)
    print(json.dumps(out, sort_keys=True))
    return 1 if out["status"] == "failed" else 0


def cmd_hand_room(args, ws: Path) -> int:
    out = pool_room_handoff.hand_room(live_worker(ws, args.worker), args.room, workspace=ws, wait_s=args.wait)
    print(json.dumps(out, sort_keys=True))
    return 1 if out["status"] == "failed" else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pool_identity", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workspace", type=Path, default=None)
    sub = p.add_subparsers(dest="verb", required=True)
    a = sub.add_parser("add"); a.add_argument("worker"); a.add_argument("token", nargs="?", default=None)
    a.add_argument("--yes", action="store_true"); a.add_argument("--expected-server", default=None)
    a.set_defaults(fn=cmd_add)
    s = sub.add_parser("show"); s.add_argument("worker"); s.set_defaults(fn=cmd_show)
    s.add_argument("--server", default=None, help="only the agent on this server (default: every one)")
    r = sub.add_parser("rotate"); r.add_argument("worker"); r.add_argument("token", nargs="?", default=None)
    r.set_defaults(fn=cmd_rotate)
    r.add_argument("--server", default=None, help="the agent on this server, for a worker with several "
                   "(--device-flow takes the server of --lane)")
    for s in (a, r):
        # A pasted token needs --repo and --logs-dir; --device-flow defaults them.
        s.add_argument("--repo", type=Path, default=None); s.add_argument("--logs-dir", type=Path, default=None)
        s.add_argument("--device-flow", action="store_true"); s.add_argument("--label", default=None)
        s.add_argument("--display-name", default=None); s.add_argument("--lane", default=None)
        s.add_argument("--base", default=None, help=argparse.SUPPRESS); s.add_argument("--no-start", action="store_true")
        s.add_argument("--resend-id", default=None, help=argparse.SUPPRESS)
    a.add_argument("--shared-dirs", action="store_true",
                   help="keep the worker on the shared tasks/ and results/ (only while something still reads "
                        "its work there; worker_lane.py migrate-dirs --apply switches it later)")
    s = sub.add_parser("remove"); s.add_argument("worker"); s.set_defaults(fn=cmd_remove)
    s.add_argument("--server", default=None, help="the agent on this server, for a worker with several")
    s = sub.add_parser("provision-begin"); s.add_argument("worker"); s.add_argument("--role", default=None)
    s.add_argument("--lane", default=None); s.set_defaults(fn=cmd_provision_begin)
    s = sub.add_parser("provision-wait"); s.add_argument("worker"); s.add_argument("--operation-id", required=True)
    s.add_argument("--name", required=True); s.add_argument("--display-name", default=None)
    s.add_argument("--role", default=None)
    s.add_argument("--timeout", type=float, default=pool_provision.APPROVAL_TIMEOUT_S)
    s.set_defaults(fn=cmd_provision_wait)
    f = sub.add_parser("provision-finish"); f.add_argument("worker"); f.add_argument("--claim-id", required=True)
    f.add_argument("--agent-id", required=True); f.set_defaults(fn=cmd_provision_finish)
    for s in (s, f):
        s.add_argument("--lane", default=None); s.add_argument("--no-start", action="store_true")
        s.add_argument("--repo", type=Path, default=None); s.add_argument("--logs-dir", type=Path, default=None)
    s = sub.add_parser("provision-abort"); s.add_argument("worker"); s.set_defaults(fn=cmd_provision_abort)
    s = sub.add_parser("retire-remote"); s.add_argument("worker"); s.add_argument("--local-anyway", action="store_true")
    s.set_defaults(fn=cmd_retire_remote)
    s = sub.add_parser("card-reply"); s.add_argument("--task-file", required=True); s.set_defaults(fn=cmd_card_reply)
    s = sub.add_parser("link"); s.add_argument("worker", nargs="*"); s.add_argument("--missing", action="store_true")
    s.add_argument("--lane", default=None); s.set_defaults(fn=cmd_link)
    s = sub.add_parser("rooms"); s.add_argument("worker"); s.set_defaults(fn=cmd_rooms)
    s = sub.add_parser("worked"); s.add_argument("worker"); s.set_defaults(fn=cmd_worked)
    for verb, fn in (("hand-room", cmd_hand_room), ("join-room", cmd_join_room), ("return-room", cmd_return_room)):
        s = sub.add_parser(verb); s.add_argument("worker"); s.add_argument("--room", required=True)
        s.add_argument("--wait", type=float, default=0.0); s.set_defaults(fn=fn)
        if verb == "return-room":
            s.add_argument("--binding", action="append", default=[])
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verb in ("add", "rotate") and not args.device_flow and (args.repo is None or args.logs_dir is None):
        parser.error(f"{args.verb} with a token needs --repo and --logs-dir")
    ws = args.workspace if args.workspace is not None else resolve_workspace()
    try:
        return args.fn(args, Path(ws))
    except pr.AmbiguousWorkerName as e:
        print(f"pool_identity: {e}", file=sys.stderr)
        return 2
    except connections.Refusal as e:
        print(f"pool_identity: refused ({e.CODE}): {e}", file=sys.stderr)
        return 1
    except (connections.ConnectionsError, pool_provision.ProvisionError) as e:
        print(f"pool_identity: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
