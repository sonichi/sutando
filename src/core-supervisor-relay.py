#!/usr/bin/env python3
"""core-supervisor-relay.py — the COMMUNICATOR (outbound ESCALATE).

Reads the monitor's `core-supervisor.json` signal (written by core-input-watch.py,
the M1 monitor) and, when the core hits a HARD blocker that only the user can
clear — `blocked-human` (login / an unrecognized prompt) or `logged-out` — routes
ONE "action needed" message to the owner wherever they are, reusing Sutando's
existing relay: a macOS notification always, plus an optional channel via
task-progress `notify.py` (Discord / Slack / Telegram / phone).

This is the ESCALATE layer's multi-channel surface (design: notes/design-core-
supervisor.md), complementing the in-app "Action needed" banner: the banner is
ONE surface; the communicator meets the user on whatever channel they're active
on. It NEVER acts on the core — sending a keystroke back into the prompt is the
separate, opt-in "actor" (M4). It only surfaces.

Why only blocked-human / logged-out escalate here:
  * They are user-actionable AND user-only: no seed or auto-answer can clear a
    /login or an unrecognized prompt — the human must.
  * `crashed` and `hung` are handled by RECOVER (bounded restart), not by nagging
    the user — a restart, not a human keystroke, is the fix. Escalating them here
    would be noise. (If a restart loop exhausts its budget, THAT escalation is the
    RECOVER layer's to raise, with its own message.)

Debounce: the (state, prompt) hash is persisted; a prompt that persists across
many monitor ticks escalates EXACTLY ONCE. A new/different prompt re-escalates.
This keeps the communicator high-signal — the owner is interrupted only when the
core enters a genuinely new stuck state.

Usage (one cycle — for a cron or the monitor loop to call each tick):
  core-supervisor-relay.py --signal <ws>/state/core-supervisor.json \
      --state-file <ws>/state/core-supervisor-relay.state \
      [--notify-source discord --notify-channel <id>] [--no-macos] [--dry-run]

The signal path is passed EXPLICITLY (--signal); this module never resolves the
workspace itself — the caller owns that (same discipline as the monitor's --out).
"""
from __future__ import annotations

import argparse
import hashlib
import glob
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import time

# Hard blockers only the USER can clear → escalate to the owner's channel.
# crashed/hung belong to RECOVER (restart), not to user-escalation.
HARD_ESCALATE = {"blocked-human", "logged-out", "signal-unreadable"}
# A signal file that exists but can't be parsed may be hiding a hard blocker, so it
# escalates once like one: a spurious notice costs a message, a suppressed one an outage.
UNREADABLE_SIGNAL = {
    "state": "signal-unreadable",
    "detail": "the core supervisor's status file is unreadable, so a blocked core can't be ruled out",
    "prompt": "",
}
# Gates the monitor answered by itself but the owner should still hear about:
# the core changed something (its model) without anyone asking.
SOFT_NOTICE_KINDS = {"fable-limit", "fable-limit-refused"}


def _soft_notice(signal: dict):
    """The auto-answer record worth a notice, or None."""
    aa = signal.get("auto_answered")
    if isinstance(aa, dict) and aa.get("kind") in SOFT_NOTICE_KINDS:
        return aa
    return None


def _sig_hash(signal: dict) -> str:
    """Stable hash of the escalation-relevant fields (state + prompt); a soft
    notice hashes its record's episode (else its time), so a re-typed switch is one notice."""
    aa = _soft_notice(signal)
    if aa and signal.get("state") not in HARD_ESCALATE:
        key = f"auto\x00{aa.get('kind')}\x00{aa.get('episode', aa.get('at'))}"
    else:
        key = f"{signal.get('state')}\x00{signal.get('prompt') or ''}"
    return hashlib.sha1(key.encode()).hexdigest()


def should_escalate(signal: dict, last_hash):
    """Pure decision. Returns (escalate: bool, new_last_hash: str|None).

    - Non-hard-blocker states never escalate; the persisted hash is left as-is so
      a later return to the SAME blocker (after a transient healthy tick) is still
      considered already-seen and does not double-notify.
    - A hard blocker escalates only when its (state,prompt) hash differs from the
      last escalated one (debounce) — a persistent prompt fires exactly once.
    - A soft notice (an allowlisted gate the monitor answered) fires once per
      answer record, on whichever state carries it first.
    """
    state = signal.get("state")
    if state not in HARD_ESCALATE and not _soft_notice(signal):
        return False, last_hash
    h = _sig_hash(signal)
    if h == last_hash:
        return False, last_hash
    return True, h


def _is_login_class(signal: dict) -> bool:
    """Auth blockers need a GUI /login on the host — no reply or app tap can
    clear them (sonichi#2397). Root cause per #2402: a fresh CLAUDE_CONFIG_DIR
    always requires /login; a locked keychain (SSH spawn) only blocks
    completing it — hence the remedy must run from a GUI context."""
    return (signal.get("state") == "logged-out" or signal.get("kind") == "login"
            or (signal.get("kind") == "turn-rejected"
                and bool(_REFUSED_LOGIN.search(signal.get("prompt") or ""))))


def _limit_wording():
    """src/limit_wording.py, found from this file: loaded as a module, src/ need not be on sys.path."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import limit_wording
    return limit_wording


# A refused turn (monitor kind `turn-rejected`) carries the CLI's refusal line as its prompt;
# the line, not the kind, says whether the remedy is the limit wait or a GUI /login.
_REFUSED_LIMIT = re.compile(rf"usage credits|/usage-credits|{_limit_wording().HIT_LIMIT}", re.I)
_REFUSED_LOGIN = re.compile(r"/login|not logged in|OAuth access token", re.I)


def _is_refused_limit(signal: dict) -> bool:
    return (signal.get("kind") == "turn-rejected"
            and bool(_REFUSED_LIMIT.search(signal.get("prompt") or "")))


_RESET_AT = re.compile(r"resets?\s+(?:at\s+)?((?:[A-Z][a-z]{2}\s+\d{1,2}\s+at\s+)?\d{1,2}(?::\d{2})?\s*[ap]m)", re.I)



def _limit_remedy(signal: dict) -> str:
    """A usage-limit screen resumes by itself; a sign-in cannot clear it."""
    m = _RESET_AT.search(signal.get("prompt") or "")
    when = f"at {m.group(1)}" if m else "when the limit window resets"
    how = ("switch it to another model or runtime, or restart it, from the Runtime panel"
           f" on {_core_host_label() or 'the host'}")
    return (f" — the core hit its usage limit, not a login problem; it resumes"
            f" on its own {when}. Nothing to do unless you want it sooner: {how}; signing"
            " in under a different subscription for a fresh allowance also lifts it.")


#: A record older than this is a core that stopped beating; the socket it names
#: may no longer exist, so pointing the owner at it is worse than generic phrasing.
_ALIVE_STALE_SEC = 90
# Must match the launchers' ${SUTANDO_TMUX_SESSION:-sutando-core} (src/agent/start-cli.sh).
_DEFAULT_TMUX_SESSION = "sutando-core"


def _core_host_label() -> str:
    """Must match the label `core_heartbeat` WROTE the file under, not this
    process's hostname — DHCP drift makes those disagree and the read misses."""
    try:
        from util_paths import _host_label
        return _host_label()
    except Exception:
        return platform.node().split(".")[0]


def _derive_backend() -> "dict | None":
    """The core's own recorded backend, or None when it isn't knowable here.
    An embedded core records no tmux backend, and a stale record gets None."""
    try:
        import json
        import os
        import sys
        import time
        from pathlib import Path
        # Resolve src/ from THIS file, not ambient sys.path: run as a script sys.path[0]
        # is src/, but loaded as a module it is not, and the import would silently fail.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from workspace_default import resolve_workspace
        p = Path(resolve_workspace()) / "state" / "cores" / f"{_core_host_label()}.alive"
        if time.time() - p.stat().st_mtime > _ALIVE_STALE_SEC:
            return None
        d = json.loads(p.read_text())
        sock = (d.get("socket") or "").strip()
        # The socket is shared with sibling sessions (the watcher, and ${SESSION}-watcher
        # under Codex), so an attach without -t can land anywhere but the core prompt.
        sess = ((d.get("session") or "").strip()
                or os.environ.get("SUTANDO_TMUX_SESSION")
                or _DEFAULT_TMUX_SESSION)
        # A socket alone is the tmux case; anything else is not addressable as a console.
        return {"socket": sock, "session": sess} if sock else None
    except Exception:
        return None            # fail-open: an unknown target degrades to generic phrasing


# The HITL card is projected into AG2 Space rooms only (src/hitl/projector.py).
_CARD_SURFACE = re.compile(r"ag2[.-]?space")
#: How long a raised card may take to reach the owner before the relay sends its own alert.
CARD_WAIT_S = 120.0
#: The monitor raises the card in the tick it writes the signal; one relay pass (30 s) covers it.
CARD_RAISE_WAIT_S = 45.0


def _attach_command(be: dict) -> str:
    """The tmux attach line, shell-quoted: the default socket path holds a space."""
    return shlex.join(["tmux", "-S", be["socket"], "attach", "-t",
                       be.get("session") or _DEFAULT_TMUX_SESSION])


def card_store_for(signal_path: str) -> str:
    """The HITL store beside `signal_path`, found the way the monitor that wrote both finds it."""
    ws = os.path.dirname(os.path.dirname(os.path.abspath(signal_path)))
    return os.path.join(ws, "state", "hitl", "requirements")


def _card_verdict(signal: dict, surface: str, card_store, signal_age) -> str:
    """"carried" when the owner's s.space card already shows this block, "wait" while a raised
    card is still on its way, else "send": the relay's own alert is the only one."""
    if not card_store or not surface or not _CARD_SURFACE.search(surface):
        return "send"
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from hitl import core_card
        state = signal.get("state") or ""
        status = core_card.card_status(card_store, signal.get("session") or "", state,
                                       signal.get("kind"), signal.get("prompt"))
    except Exception:  # noqa: BLE001 - no card known for sure: send the alert
        return "send"
    if status == core_card.SHOWN:
        return "carried"
    age = CARD_WAIT_S if signal_age is None else signal_age
    if status == core_card.PENDING and age < CARD_WAIT_S:
        return "wait"
    # A store means this host raises cards; with none there, no card is coming.
    if (status == core_card.NONE and state in core_card.CARD_STATES and age < CARD_RAISE_WAIT_S
            and os.path.isdir(card_store)):
        return "wait"
    return "send"


def compose_message(signal: dict, surface: str = "") -> str:
    """The owner-facing 'action needed' line: what's stuck + a prompt excerpt. `surface` is
    accepted for callers; on s.space the relay sends only when no card shows the block, so
    the text names no card anywhere."""
    aa = _soft_notice(signal)
    if aa and signal.get("state") not in HARD_ESCALATE and aa.get("kind") == "fable-limit-refused":
        typed = (aa.get("key") or ["/model"])[0]
        who = f"worker {signal['seat']}" if signal.get("seat") else "the core"
        return (f"ℹ️ Fable weekly limit reached — {who} had a turn refused, so its monitor typed"
                f" `{typed}`, and types `continue` once the pane is idle with an empty composer."
                " Whether the switch took is not checked: if its terminal still shows the Fable"
                " refusal, it did not. Agent Settings, Runtime, Model in the s.space app picks a model.")
    if aa and signal.get("state") not in HARD_ESCALATE:
        return ("ℹ️ Fable weekly limit reached — the core pressed Enter on the focused"
                " \"Switch to <fallback> and continue\" of Claude Code's limit dialog, which"
                " should leave it on the fallback model (Opus unless your model policy says"
                " otherwise) for this session. Nothing to do unless the terminal shows"
                " otherwise; Agent Settings, Runtime, Model in the s.space app changes it.")
    detail = signal.get("detail") or signal.get("state") or "core needs attention"
    kind = signal.get("kind")
    prompt = (signal.get("prompt") or "").strip()
    # The first READABLE line: on a login pane the first non-empty line is a box rule or an OAuth
    # URL fragment. Same filter as the escalation card; a failure here must not drop the notice.
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from prompt_excerpt import first_readable_line
        excerpt = first_readable_line(prompt)
    except Exception:  # noqa: BLE001 - the owner's only channel: never crash the escalation
        excerpt = next((ln.strip() for ln in prompt.splitlines() if ln.strip()), "")
    parts = [f"⚠️ Agent needs you — {detail}"]
    if kind and kind not in detail:
        parts.append(f"({kind})")
    msg = " ".join(parts)
    limited = kind in ("session-limit", "usage-limit") or _is_refused_limit(signal)
    if excerpt and not limited:
        # The remedy is the actionable half, so it keeps its length; the prompt
        # echo is what gives way to stay inside the message-length bound. A limit's
        # screen is not echoed: the CLI's own words there name a purchase.
        msg += f": {excerpt[:110]}"
    if kind == "turn-rejected":
        msg += (" — the core sits at its idle prompt but refuses every turn it is sent; each"
                " ends in that line, so nothing queued for it runs")
    if limited:
        msg += _limit_remedy(signal)
    elif signal.get("kind") == "fable-limit-unfocused":
        msg += (" — Claude Code's Fable weekly-limit dialog is up but the focused option is"
                " not \"Switch to <fallback> and continue\", so the core will not press Enter"
                " (that could spend credits). Pick the switch, or restart the core, in the Runtime panel.")
    elif signal.get("state") == "signal-unreadable":
        host = _core_host_label() or "the host"
        msg += (f" — check the core on {host}; restarting the engine rewrites the file."
                " If the core looks fine, no action is needed.")
    elif _is_login_class(signal):
        # Sent only where no card shows the block, so the one remedy left is the sign-in on the host.
        host = _core_host_label() or "the host"
        try:
            be = _derive_backend()
        except Exception:
            be = None
        where = f"`{_attach_command(be)}`" if be else "the Runtime panel"
        msg += (f" — needs a sign-in on {host}: run /login in the core terminal ({where})."
                " A chat reply can't resolve this.")
    else:
        host = _core_host_label() or "the host"
        # Guard at the CALL SITE too: this message is the owner's only channel
        # here, so nothing in derivation may crash the escalation.
        try:
            be = _derive_backend()
        except Exception:
            be = None
        # Same kind, excerpt and refusal note, under a head that says where the owner answers.
        why = f"{detail}, {kind}" if kind and kind not in detail else detail
        msg = f"⚠️ Sutando is waiting on you at its terminal on {host} ({why})" + msg[len(" ".join(parts)):]
        msg += "" if msg.endswith((".", "?", "!", "…")) else "."
        if be:
            # On its own line so it pastes as-is; it must name the session, or a shared
            # socket attaches to the wrong one.
            msg += f"\nOpen it with:\n```\n{_attach_command(be)}\n```\nA chat reply can't answer it."
        else:
            msg += " Open the core's terminal or the Runtime panel to answer it. A chat reply can't answer it."
    return msg


# ---- emit adapters (best-effort; a failed channel never crashes the cycle) --- #
def _macos_notify(message: str) -> bool:  # pragma: no cover - external I/O (osascript)
    """True only when osascript ran and exited 0."""
    try:
        script = ("on run argv\n"
                  "display notification (item 1 of argv) with title (item 2 of argv)\n"
                  "end run")
        r = subprocess.run(
            ["osascript", "-e", script, "--", message, "Sutando · Agent Shepherd"],
            capture_output=True, timeout=8)
        return r.returncode == 0
    except Exception:
        return False


def _macos_notifications_on() -> bool:
    """The owner's notifications.macos opt-in; off by default."""
    here = os.path.dirname(os.path.realpath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    from sutando_config import resolve_macos_notifications  # noqa: PLC0415
    return resolve_macos_notifications()


ALERT_FIELD = "space.ag2.agent_alert"


def alert_content(signal: dict) -> dict:
    """The structured tag a client groups this agent's alerts by; the relay never announces
    a clear, so the tag names only the agent and what it is stuck on. `has_non_purchase_actions`:
    the core's card for a hard block carries a way out that is not a purchase (Restart core,
    Sign in, a model switch), so a client that must hide purchases can still show the card."""
    state = str(signal.get("state") or "")
    return {ALERT_FIELD: {"agent": f"core@{_core_host_label()}", "state": state,
                          "kind": str(signal.get("kind") or ""),
                          "has_non_purchase_actions": state in ("blocked-human", "logged-out")}}


def _channel_notify(message: str, source: str, channel: str,
                    extra: "dict | None" = None) -> bool:  # pragma: no cover - external I/O (notify.py subprocess)
    """Route through the existing task-progress relay (notify.py). Returns True
    only when the send actually landed (notify.py exit 0), so the caller can
    decide whether to debounce — a failed or no-route send must NOT suppress a retry."""
    notify = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR", ""),
                          "skills", "task-progress", "scripts", "notify.py")
    if not os.path.isfile(notify):
        return False
    try:
        cmd = [sys.executable, notify, "--source", source, "--channel-id", channel,
               "--message", message]
        if extra:
            cmd += ["--extra-content", json.dumps(extra)]
        r = subprocess.run(cmd, capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def _load_last_hash(state_file):
    if not state_file:
        return None
    try:
        with open(state_file) as f:
            d = json.load(f)
        return d.get("last_hash") if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _save_last_hash(state_file, h):
    if not state_file:
        return
    try:
        # A cwd-relative --state-file (e.g. "relay.state") has an empty dirname;
        # os.makedirs("") raises FileNotFoundError (an OSError), which the except
        # below would swallow — silently disabling debounce persistence so the
        # relay re-escalates every cycle. Only create the dir when there is one.
        d = os.path.dirname(state_file)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"last_hash": h}, f)
        os.replace(tmp, state_file)
    except OSError:  # pragma: no cover - best-effort debounce persistence
        pass


def run_cycle(signal, state_file, *, macos=True, source="", channel="", dry_run=False,
              outcome=None, card_store=None, signal_age=None, alert_target=None):
    """One escalation cycle. Returns the message emitted, or None if suppressed.
    `outcome`, when given, receives "undelivered": the reason nothing landed, or None, and
    "card" when the owner's HITL card carries the block instead. `card_store` is the HITL
    store the monitor raises cards in; `signal_age` the signal file's age in seconds.
    `alert_target` (source, channel) replaces the target for a hard blocker only."""
    escalate, new_hash = should_escalate(signal, _load_last_hash(state_file))
    if not escalate:
        return None
    if alert_target and signal.get("state") in HARD_ESCALATE:
        source, channel = alert_target
    msg = compose_message(signal, surface=source)
    card = _card_verdict(signal, source, card_store, signal_age) if source and channel else "send"
    if card != "send":
        if outcome is not None:
            outcome.update(card=card, hash=new_hash, undelivered=None)
        if card == "carried" and not dry_run:
            _save_last_hash(state_file, new_hash)
        return None
    if dry_run:
        return msg
    # The app pops its own notification for a channel message the gateway accepted (2xx), so
    # macOS is the fallback only. Debounce on that send; macOS alone must not suppress it.
    if source and channel:
        delivered = _channel_notify(msg, source, channel, extra=alert_content(signal))
        if not delivered and macos:
            _macos_notify(msg)
        reason = "channel send failed"
    else:
        delivered = bool(_macos_notify(msg)) if macos else False
        reason = "no route and macOS " + ("notification failed" if macos else "disabled")
    if delivered:
        _save_last_hash(state_file, new_hash)
    if outcome is not None:
        outcome["undelivered"] = None if delivered else reason
        outcome["hash"] = new_hash
    return msg


# Kept apart from the debounce state, which stays empty until a real delivery.
UNDELIVERED_LOG_INTERVAL_S = 15 * 60


def _should_log_undelivered(state_file, h):
    """Once per signal hash, then at most every UNDELIVERED_LOG_INTERVAL_S."""
    if not state_file:
        return True
    side = state_file + ".undelivered"
    now = time.time()
    try:
        with open(side) as f:
            d = json.load(f)
        if (isinstance(d, dict) and d.get("hash") == h
                and now - float(d.get("logged_at", 0)) < UNDELIVERED_LOG_INTERVAL_S):
            return False
    except (OSError, ValueError, TypeError):
        pass
    try:
        tmp = side + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"hash": h, "logged_at": now}, f)
        os.replace(tmp, side)
    except OSError:  # pragma: no cover - best-effort log throttle
        pass
    return True


# Routability is src/progress_route.py's verdict; beyond it a source must be
# configured: these are, any other needs a contained channels/<source>/.env.
_DELIVERABLE_SURFACES = {"discord", "slack", "telegram", "ag2space"}


def _load_progress_route():
    """The shared route verdict, or a fail-closed stub that routes nothing."""
    try:
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from progress_route import delivery_route  # type: ignore
        return delivery_route
    except Exception:
        return lambda source, channel: None


_delivery_route = _load_progress_route()

# Must stay identical to notify.py's slug rule (sender/probe alignment): dots
# only BETWEEN alphanumerics, so traversal shapes never reach the path probe.
_SOURCE_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]|\.(?=[a-z0-9]))*$")


def _load_channel_env_containment():
    """The shared containment policy (src/channel_env_containment.py), or a
    fail-closed stub when it isn't importable this way. Mirrors
    _derive_backend's sys.path fix below: run as a script sys.path[0] is
    src/, but loaded as a module (tests) it is not."""
    try:
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from channel_env_containment import channel_env_is_contained  # type: ignore
        return channel_env_is_contained
    except Exception:
        return lambda env_path, channels_dir, source: False


# Single shared owner: src/channel_env_containment.py (see its docstring for
# the accept/refuse rule; also delegated to by notify.py).
_channel_env_is_contained = _load_channel_env_containment()


def _is_deliverable(source, channel):
    if not channel or _delivery_route(source, channel) is None:
        return False
    if source in _DELIVERABLE_SURFACES:
        return True
    if not source or not _SOURCE_SLUG_RE.match(source):
        return False
    # Probe for exactly what notify.py's sender reads: same three-tier base,
    # then the shared containment policy (review P1 x2 on #2701).
    base = (os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_HOME")
            or os.path.join(os.path.expanduser("~"), ".claude"))
    channels_dir = os.path.join(base, "channels")
    env_path = os.path.join(channels_dir, source, ".env")
    if not os.path.isfile(env_path):
        return False
    return _channel_env_is_contained(env_path, channels_dir, source)


def resolve_active_target(activity_path):
    """Read state/last-owner-activity.json → (source, channel_id) for the owner's
    MOST-RECENTLY-ACTIVE channel, so a hard blocker reaches them where they are.

    Returns ("", "") — meaning "no channel target, macOS-only" — when the file is
    missing/malformed, the active surface isn't a deliverable channel, or no
    routable `channel_id` was recorded (older activity writers, or a non-message
    surface). Degrading to macOS-only is always safe; we never guess a channel.
    """
    try:
        with open(activity_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return "", ""
    except (OSError, ValueError):
        return "", ""
    source = str(data.get("channel", "")).strip()
    channel = str(data.get("channel_id", "")).strip()
    if _is_deliverable(source, channel):
        # Activity says where she was; bindings say whose room it is. A room
        # bound to a live worker is not the core's to post in.
        if not _core_may_speak(activity_path, channel):
            return "", ""
        return source, channel
    return "", ""


def resolve_owner_dm_target(activity_path, source=""):
    """(source, owner DM room) for a blocked-on-you alert, or None when no owner DM is known.
    A blocker is for the owner alone, so it never follows the last-active shared room.
    ("", "") when the DM is known but not the core's to post in: macOS-only."""
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from owner_room_access import owner_routing, owner_dm  # noqa: PLC0415
        dm = owner_dm(owner_routing(Path(activity_path).resolve().parent.parent))
    except Exception as exc:  # routing is best-effort; never block the alert
        print(f"core-supervisor-relay: owner DM unreadable ({exc})", file=sys.stderr)
        return None
    if not dm.startswith("!"):
        return None
    src = "ag2space" if source in ("", "discord", "slack", "telegram") else source
    if not _is_deliverable(src, dm):
        return None
    # A refused DM is still the only place for a blocker: silence, not the shared room.
    if not _core_may_speak(activity_path, dm):
        return "", ""
    return src, dm


def _core_may_speak(activity_path, channel) -> bool:
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from owner_channel import may_core_speak  # noqa: E402
    workspace = Path(activity_path).resolve().parent.parent
    try:
        allowed, why = may_core_speak(workspace, channel)
    except (OSError, ValueError) as exc:
        print(f"core-supervisor-relay: bindings unreadable ({exc}); staying silent", file=sys.stderr)
        return False
    if not allowed:
        print(f"core-supervisor-relay: not posting to {channel}: {why}", file=sys.stderr)
    return allowed


def relay_seat_notices(core_signal, state_file, **kw):
    """Soft notices from the pool seats' signals beside the core's. A seat's hard gates
    already reach the owner as its own HITL card, so only what it answered itself is sent.
    A sibling counts as a seat only when its signal names one (`--seat`), never by filename."""
    if os.path.basename(core_signal) != "core-supervisor.json":
        return []
    out = []
    for path in sorted(glob.glob(os.path.join(os.path.dirname(core_signal), "core-supervisor.*.json"))):
        seat = os.path.basename(path)[len("core-supervisor."):-len(".json")]
        try:
            with open(path) as f:
                signal = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(signal, dict) or not signal.get("seat") or not _soft_notice(signal):
            continue
        msg = run_cycle(signal, f"{state_file}.{seat}" if state_file else "", **kw)
        if msg:
            out.append(("DRY-RUN " if kw.get("dry_run") else "escalated: ") + msg)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Escalate a hard-blocked core to the owner.")
    ap.add_argument("--signal", required=True, help="path to core-supervisor.json")
    ap.add_argument("--state-file", default="", help="debounce state (last escalated hash)")
    ap.add_argument("--notify-source", default="", help="task-progress source (discord/slack/telegram)")
    ap.add_argument("--notify-channel", default="", help="channel/chat id for --notify-source")
    ap.add_argument("--active-from", default="",
                    help="path to state/last-owner-activity.json — auto-target the owner's "
                         "active channel when --notify-source/--notify-channel aren't given")
    ap.add_argument("--no-macos", action="store_true", help="suppress the macOS notification")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-seats", action="store_true",
                    help="skip the pool seats' core-supervisor.<seat>.json beside --signal")
    a = ap.parse_args(argv)
    macos = not a.no_macos and _macos_notifications_on()

    # Explicit --notify-* wins; else auto-resolve the owner's active channel.
    source, channel = a.notify_source, a.notify_channel
    alert_target = None
    if not (source and channel) and a.active_from:
        source, channel = resolve_active_target(a.active_from)
        alert_target = resolve_owner_dm_target(a.active_from, source)
        if alert_target is None:
            print("core-supervisor-relay: no owner DM known; blocker alert follows the "
                  "last-active channel", file=sys.stderr)
    if source and channel and _delivery_route(source, channel) is None:
        fallback = "macOS disabled, nothing to escalate to" if not macos \
            else "escalating by macOS notification only"
        print(f"--notify-source {source!r} / --notify-channel {channel!r} has no delivery "
              f"path; {fallback}", file=sys.stderr)
        source = channel = ""

    signal_age = None
    try:
        with open(a.signal) as f:
            signal_age = time.time() - os.fstat(f.fileno()).st_mtime
            signal = json.load(f)
    except FileNotFoundError:
        return 0  # no signal yet → nothing to escalate (degrade quietly)
    except (OSError, ValueError):
        signal = None
    if not isinstance(signal, dict):
        signal = dict(UNREADABLE_SIGNAL)

    if not a.no_seats:
        for line in relay_seat_notices(a.signal, a.state_file, macos=macos,
                                       source=source, channel=channel, dry_run=a.dry_run):
            print(line)
    outcome = {}
    msg = run_cycle(signal, a.state_file, macos=macos, card_store=card_store_for(a.signal), signal_age=signal_age,
                    source=source, channel=channel, dry_run=a.dry_run, outcome=outcome,
                    alert_target=alert_target)
    if msg and outcome.get("undelivered"):
        if _should_log_undelivered(a.state_file, outcome.get("hash")):
            print(f"not delivered: {outcome['undelivered']} (will retry): {msg}")
        return 0
    if msg:
        print(("DRY-RUN " if a.dry_run else "escalated: ") + msg)
        return 0
    if outcome.get("card"):
        print(f"no channel message: the owner's HITL card {'shows' if outcome['card'] == 'carried' else 'is on its way for'}"
              f" this block (state={signal.get('state')})")
        return 0
    print(f"no escalation (state={signal.get('state')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
