#!/usr/bin/env python3
"""ensure-cron-room.py — attach a dedicated AG2 Space room to a cron's output.

Idempotent: a cron entry in crons.json opts in with `"room": "auto"`; this
helper creates ONE dedicated room, invites the owner, posts a self-identifying
first message, and rewrites the entry's `room` to the concrete room id. On the
next run the entry already has a `!id:...` — it is skipped. So re-running
/schedule-crons never makes duplicate rooms (the failure mode of ad-hoc
creation, 2026-07-11).

Connectivity-gated: if the agent is NOT connected to AG2 Space (no gateway
token resolvable), every entry is left untouched and the script exits 0 — a
non-ag2space install just never grows rooms.

Design constraints baked in (learned 2026-07-11):
  - The gateway has NO room-list API and `op:state` 502s (can't set/read a
    room name post-create). So identity rides on (a) the create-time `name`
    and (b) the identifying first message — never on a post-hoc state write.
  - Short per-call timeout + no long retries, so a slow gateway can't hang a
    whole batch past a caller's deadline. Each entry is written back to disk
    immediately, so a mid-batch abort never loses an already-created room id.

Usage:
  ensure-cron-room.py --crons-file <path> [--name <cron> | --all]
                      [--owner <mxid>] [--repo <repo-root>] [--dry-run]

Token: on an install with several connections, the primary's (the core's
connections.room_credential); otherwise resolved from $GATEWAY_TOKEN / $REMOTE_TASK_TOKEN / $AG2_REMOTE_TOKEN
(env first) else the `AG2_REMOTE_TOKEN=` line in <repo>/.env. Combined
`https://<gateway>|<secret>` form is split; a bare secret needs $GATEWAY_URL.
Owner mxid: --owner, else $AG2_OWNER_MXID, else the token's own account is not
discoverable here so we require one of those when creating.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "src"))
import write_outcome  # noqa: E402


class NoConnection(RuntimeError):
    """The room's server has no usable connection; never answered with another server's token."""


def _routed(repo, room):
    """(url, secret) the core's connections.room_credential names for `room` (None: the
    primary), or None to keep the env/.env chain. NoConnection on its refusal."""
    src = os.path.join(repo, "src")
    if not os.path.isfile(os.path.join(src, "connections.py")):
        return None
    if src not in sys.path:
        sys.path.insert(0, src)
    import connections
    try:
        got = connections.room_credential(room)
    except connections.ConnectionsError as e:
        raise NoConnection(str(e)) from None
    if got is None:
        return None
    url, token = got
    return url.rstrip("/"), connections.secret_of(token) or token.strip()


def resolve_token(repo, room=None):
    routed = _routed(repo, room)
    if routed is not None:
        return routed
    # Resolve gateway creds from the SAME alias set the existing clients use
    # (src/remote-gateway-bridge.py, skills/agent-room-ops/_gateway.py) — read
    # from BOTH process env and <repo>/.env (the persistent bridge/startup
    # setup), process env winning. Parsing only AG2_REMOTE_TOKEN from .env
    # mis-detected a split-token install (e.g. REMOTE_TASK_URL + REMOTE_TASK_TOKEN)
    # as "not connected" (review #2079).
    TOKEN_KEYS = ("GATEWAY_TOKEN", "RELAY_TOKEN", "REMOTE_TASK_TOKEN", "AG2_REMOTE_TOKEN")
    URL_KEYS = ("GATEWAY_URL", "RELAY_URL", "REMOTE_TASK_URL", "AG2_REMOTE_URL")
    vals = {k: os.environ.get(k) for k in TOKEN_KEYS + URL_KEYS}
    envp = os.path.join(repo, ".env")
    if os.path.isfile(envp):
        for line in open(envp):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k in vals and not vals.get(k):  # process env wins over .env
                vals[k] = v.strip().strip('"').strip("'")
    raw = next((vals[k] for k in TOKEN_KEYS if vals.get(k)), "")
    if not raw:
        return None, None
    # Combined onboarding form "https://<gateway>|<secret>" carries the URL in
    # the token; otherwise it's a bare secret and the URL comes from env.
    if "|" in raw and raw.split("|", 1)[0].startswith(("http://", "https://")):
        url_from_token, secret = raw.split("|", 1)
    else:
        url_from_token, secret = "", raw
    # URL precedence (same as the existing clients): explicit
    # GATEWAY_URL > RELAY_URL > REMOTE_TASK_URL > AG2_REMOTE_URL > url-from-token.
    url = next((vals[k] for k in URL_KEYS if vals.get(k)), url_from_token or "").rstrip("/")
    return (url or None), (secret or None)


LOOK = ("a room may have been made: look for it, then put its id into this entry's `room`, or delete its `room_unsure` "
        "to have one made")


def ensure_one(url, secret, owner, entry, dry_run, write=lambda: None):
    """Return (status_str, detail). Mutates entry['room'] on success; `write` keeps each change of the entry."""
    name = entry["name"]
    room = entry.get("room")
    if not room or room in (False, None):
        return "no-room-opt-in", ""
    if isinstance(room, str) and room.startswith("!"):
        return "exists", room  # already ensured — idempotent skip
    # room == "auto" (or truthy sentinel) → create a dedicated sub-room.
    if dry_run:
        return "would-create", f"Sutando · {name}"
    # CREATE-WITH-INVITE: op:create accepts an `invite:[mxid]` list and invites
    # at creation (owner E2E-confirmed 2026-07-11). This bypasses the separate
    # op:invite op, which is broker-broken (hangs ~30s → 502). Never call
    # op:invite here — it's unreliable and can queue duplicate invites.
    payload = {"op": "create", "name": f"Sutando · {name}"}
    if owner:
        payload["invite"] = [owner]
    if entry.get("room_unsure"):
        return "CHECK", LOOK
    headers = {"Authorization": f"Bearer {secret}", "User-Agent": "sutando-core/1.0"}

    def save(rid, unsure):
        entry["room"] = rid or room
        entry.pop("room_unsure", None)
        if unsure:
            entry["room_unsure"] = True
        write()
    got = write_outcome.create_room(url, payload, headers, save=save)
    if got.state == write_outcome.UNKNOWN:
        return "CREATE_UNSURE", f"{got.words()}. {LOOK}"
    if not got.done:
        return "CREATE_FAIL", got.why
    rid = entry["room"]
    body = (f"**[Sutando cron room: {name}]**\n"
            f"Schedule: `{entry.get('cron', 'dynamic')}`\n"
            f"This room receives the output of the **{name}** cron. "
            f"Created by ensure-cron-room (schedule-crons), invited at creation.")
    said = write_outcome.post_message(url, {"op": "message", "room_id": rid, "body": body}, headers)
    return "created", rid if said.done else f"{rid} (its first message: {said.words()})"


def write_whole(path, data):
    """All of it or nothing: a run that is stopped here must not cost the crons."""
    path = os.path.realpath(path)       # a linked file: the copy goes beside the real one, on its disk
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".crons-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--crons-file", required=True)
    ap.add_argument("--name", help="ensure only this cron; default = all opted-in")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--owner", default=os.environ.get("AG2_OWNER_MXID"))
    ap.add_argument("--repo", default=os.getcwd())
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    try:
        url, secret = resolve_token(a.repo)
    except NoConnection as e:
        print(f"ensure-cron-room: {e} — skipping, no rooms created.")
        return 0
    if not (url and secret):
        print("ensure-cron-room: not connected to AG2 Space (no gateway token) — skipping, no rooms created.")
        return 0

    data = json.load(open(a.crons_file))
    targets = [e for e in data if (a.name is None or e.get("name") == a.name)]
    opted = [e for e in targets if e.get("room")]
    if not opted:
        print("ensure-cron-room: no entries opted in (`\"room\": \"auto\"`) — nothing to do.")
        return 0

    # owner required only when an actual create is pending
    pending_create = [e for e in opted if not str(e.get("room", "")).startswith("!")]
    if pending_create and not a.owner and not a.dry_run:
        print("ensure-cron-room: --owner <mxid> (or $AG2_OWNER_MXID) required to invite for new rooms.", file=sys.stderr)
        return 2

    for e in opted:
        status, detail = ensure_one(url, secret, a.owner, e, a.dry_run, lambda: write_whole(a.crons_file, data))
        print(f"  {e['name']:22s} {status:14s} {detail}")
        if status == "created":
            time.sleep(0.2)
    if not a.dry_run:
        write_whole(a.crons_file, data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
