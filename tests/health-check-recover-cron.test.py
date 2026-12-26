#!/usr/bin/env python3
"""
Tests for the cron-layer death recovery (`recover_cron_if_dead`) in
src/health-check.py.

Motivated by the 2026-07-17 incident: the core session was ALIVE (23 days,
fresh heartbeat) but its IN-SESSION cron layer was dead — session crons are
registered per-session via CronCreate and auto-expire after 7 days, so the
long-lived core silently outlived its own crons. Scheduled work (the 6:04am
report, the morning briefing, the */5 main loop) stopped firing while every
liveness probe read healthy. "Core was not dead. Cron was dead."

Detection: fresh core heartbeat + core-status.json `ts` (stamped by every
main-loop pass) frozen beyond CRON_STALE_SEC. Recovery: type
`/schedule-crons` into the live core's tmux pane — a NUDGE, never a restart.

Covered invariants:
  a) fresh cron stamp                 → no action, no nudge, no DM
  b) stale stamp + alive core         → observed → confirmed → NUDGED once,
                                        DM wording says the CRON layer died,
                                        never that the core died
  c) core DOWN (no heartbeat)         → no action — that is the dead-core
                                        relaunch branch (PR #2160), not this
  d) cooldown after a nudge           → no second nudge inside the window
  e) core just booted                 → no action (hasn't had a main-loop
                                        period to stamp yet)
  f) stamp advances mid-confirm       → resets to observed, never nudges
  g) give-up cap (3/hr)               → DMs "gave up" once, stops nudging
  h) no stamp ever written            → no action (new install ≠ death)
  i) nudge launch fails               → no cooldown/history burned, retries
  j) concurrent invocation (lock)     → second caller no-ops with "locked"
  k) END-TO-END failure-mode exercise → REAL files in a temp workspace: fresh
     `.alive` mtime + stale core-status.json ts → nudged via the default
     detection fns; freshening the stamp file flips it back to no-action
  l) socket resolution fallbacks     → default-workspace branch, no cores
     dir, stale heartbeat, corrupt heartbeat all fall back to the default
     socket (env-overridable)
  m) tmux binary resolution          → existing candidate wins, none → PATH
  n) REAL nudge subprocess path      → fake tmux binary: missing session →
     False; live session → send-keys carries /schedule-crons + Enter on the
     right socket; failed send-keys → False; missing binary → False
  o) degraded state files            → defaulted args quiet on an empty
     workspace; corrupt / non-dict / unreadable+unwritable state never
     crash; unwritable parent degrades to 'locked' (no nudge)
  p) healthy pass clears observation → stale-observed then fresh stamp
     resets cron_first_seen so a future episode starts over
  q) give-up DM fails                → gave_up_at NOT recorded (re-DMs next
     pass), warning logged, still no nudge
  r) what comes of a nudge            → a success is told by day after a later pass, no effect
     after two tries once, a pane that stays busy once
  s) main() --recover-core wiring    → cron recovery runs after the wedge
     path EXCEPT when the wedge path just restarted the core

Run: python3 tests/health-check-recover-cron.test.py
Exit code: 0 on pass, 1 on fail.
"""

from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("health_check", REPO / "src" / "health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)

# Pin thresholds so the test is independent of any SUTANDO_* env override
# present in the runner's environment.
hc.CRON_STALE_SEC = 1800
hc.RECOVER_CONFIRM_SEC = 120
hc.RECOVER_COOLDOWN_SEC = 1800
hc.RECOVER_MAX_PER_HOUR = 3


class Harness:
    """Drives recover_cron_if_dead with injected, recording collaborators."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.sent: list[str] = []
        self.nudges = 0
        self.refused, self.hour, self.asked = "", 12, []
        self.send_ok = True

    def sender(self, text):
        self.sent.append(text)
        return self.send_ok

    def nudge(self, **kw):
        self.nudges += 1
        self.asked.append(kw)
        return self.refused

    def run(self, now, alive=True, status_ts=None, booted=False):
        return hc.recover_cron_if_dead(
            state_file=self.state_file,
            now=now,
            alive_fn=lambda: alive,
            status_ts_fn=lambda: status_ts,
            just_booted_fn=lambda: booted,
            nudge_fn=self.nudge,
            sender=self.sender,
            hour_fn=lambda at: self.hour,
        )


def case_a_fresh_stamp_no_action() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        # stamp 60s old — well inside CRON_STALE_SEC
        r = h.run(now=1_000_000, alive=True, status_ts=1_000_000 - 60)
        if r is not None:
            fails.append(f"a) fresh stamp acted: {r}")
        if h.nudges or h.sent:
            fails.append("a) fresh stamp triggered nudge/DM")
    return fails


def case_b_stale_stamp_alive_core_nudges() -> list[str]:
    """The incident shape: core alive, stamp frozen for an hour. First pass
    observes; a pass past the confirm window nudges ONCE and DMs with wording
    that blames the cron layer, not the core."""
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        frozen = 1_000_000 - 3600
        r0 = h.run(now=1_000_000, alive=True, status_ts=frozen)
        if not r0 or r0.get("action") != "observed":
            fails.append(f"b) first stale pass should observe, got {r0}")
        if h.nudges:
            fails.append("b) nudged on first observation (no confirm window)")
        r1 = h.run(now=1_000_060, alive=True, status_ts=frozen)  # +60s < CONFIRM
        if not r1 or r1.get("action") != "confirming":
            fails.append(f"b) within confirm window should be 'confirming', got {r1}")
        r2 = h.run(now=1_000_200, alive=True, status_ts=frozen)  # +200s > CONFIRM
        if not r2 or r2.get("action") != "nudged":
            fails.append(f"b) confirmed cron-death should nudge, got {r2}")
        if h.nudges != 1:
            fails.append(f"b) expected exactly one nudge, got {h.nudges}")
        if h.sent:
            fails.append(f"b) nothing is told before a scheduled pass has run, sent {h.sent}")
        # The nudge's own turn stamps the status too: no proof yet. A later pass is.
        h.run(now=1_000_260, status_ts=1_000_230)
        if h.sent:
            fails.append("b) the nudge's own turn is not a scheduled pass")
        for later in (1_001_300, 1_001_600):
            h.run(now=later, status_ts=later - 60)
        if len(h.sent) != 1 or "it runs again" not in h.sent[0]:
            fails.append(f"b) the success should be told once, after a pass, sent {h.sent}")
        if h.sent and ("core died" in h.sent[0].lower() or "core is down" in h.sent[0].lower()):
            fails.append(f"b) DM must NOT claim the core died, got: {h.sent[0]}")
    return fails


def case_c_dead_core_not_this_path() -> list[str]:
    """A core with NO fresh heartbeat is the dead-core relaunch's branch
    (PR #2160) — this path must not act, however stale the stamp."""
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        r = h.run(now=1_000_000, alive=False, status_ts=1_000_000 - 86400)
        if r is not None or h.nudges or h.sent:
            fails.append(f"c) acted on a dead core: {r}, nudges={h.nudges}")
    return fails


def case_d_cooldown_blocks_second_nudge() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        frozen = 1_000_000 - 3600
        h.run(now=1_000_000, status_ts=frozen)
        h.run(now=1_000_200, status_ts=frozen)               # nudge #1
        h.run(now=1_000_300, status_ts=frozen)               # re-observe (post-nudge reset)
        r = h.run(now=1_000_500, status_ts=frozen)           # confirmed but within cooldown
        if not r or r.get("action") != "cooldown":
            fails.append(f"d) inside cooldown should report 'cooldown', got {r}")
        if h.nudges != 1:
            fails.append(f"d) cooldown should leave a single nudge, got {h.nudges}")
    return fails


def case_e_just_booted_no_action() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        r = h.run(now=1_000_000, status_ts=1_000_000 - 7200, booted=True)
        if r is not None or h.nudges:
            fails.append(f"e) acted on a just-booted core: {r}, nudges={h.nudges}")
    return fails


def case_f_advancing_stamp_resets() -> list[str]:
    """Stamp advanced between passes (still older than the threshold, e.g. a
    slow drain) → something is stamping again → reset to observed, no nudge."""
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        h.run(now=1_000_000, status_ts=1_000_000 - 3600)
        r = h.run(now=1_000_200, status_ts=1_000_200 - 3000)  # advanced by 800
        if not r or r.get("action") != "observed":
            fails.append(f"f) advancing stamp should reset to 'observed', got {r}")
        if h.nudges:
            fails.append("f) nudged a cron layer that is stamping again")
    return fails


def case_g_give_up_cap() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        sf = Path(td) / "cron.json"
        h = Harness(sf)
        now = 2_000_000
        frozen = now - 7200
        # Pre-seed 3 nudges within the trailing hour, cooldown passed, and a
        # confirmed observation on the SAME frozen stamp — next action = give up.
        sf.write_text(json.dumps({
            "cron_first_seen": now - 500,
            "cron_status_ts": frozen,
            "last_nudge": now - hc.RECOVER_COOLDOWN_SEC - 10,
            "nudge_history": [now - 3000, now - 2000, now - hc.RECOVER_COOLDOWN_SEC - 10],
        }))
        r = h.run(now=now, status_ts=frozen)
        if not r or r.get("action") != "gave_up":
            fails.append(f"g) 4th nudge in an hour should give up, got {r}")
        if h.nudges:
            fails.append("g) gave-up state still nudged")
        if len(h.sent) != 1 or "gave up" not in h.sent[0].lower():
            fails.append(f"g) give-up should DM once with a 'gave up' message, sent {h.sent}")
        h.run(now=now + 60, status_ts=frozen)
        if len(h.sent) != 1:
            fails.append(f"g) give-up DM not deduped, sent {len(h.sent)}")
    return fails


def case_h_no_stamp_no_action() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        h = Harness(Path(td) / "cron.json")
        r = h.run(now=1_000_000, status_ts=None)
        if r is not None or h.nudges:
            fails.append(f"h) acted with no stamp ever written: {r}")
    return fails


def case_i_failed_nudge_does_not_burn_state() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        sf = Path(td) / "cron.json"
        h = Harness(sf)
        h.refused = "There's unsent text in the core's input"
        frozen = 1_000_000 - 3600
        h.run(now=1_000_000, status_ts=frozen)
        r = h.run(now=1_000_200, status_ts=frozen)            # confirmed → nudge FAILS
        if not r or r.get("action") != "nudge_failed":
            fails.append(f"i) failed nudge should report 'nudge_failed', got {r}")
        st = json.loads(sf.read_text())
        if st.get("last_nudge"):
            fails.append("i) failed nudge recorded a cooldown timestamp")
        if st.get("nudge_history"):
            fails.append("i) failed nudge recorded history (would count toward give-up)")
        if not st.get("cron_first_seen"):
            fails.append("i) failed nudge cleared the confirmation, would re-delay retry")
        if [m.split(": ")[-1] for m in h.sent] != [h.refused]:
            fails.append(f"i) the owner should hear the reason and nothing else, got {h.sent}")
        h.refused = ""
        r2 = h.run(now=1_004_000, status_ts=frozen)
        if not r2 or r2.get("action") != "nudged":
            fails.append(f"i) retry after failed nudge did not nudge, got {r2}")
    return fails


def case_i2_the_owner_hears_of_a_refusal_once_a_day_and_not_at_night() -> list[str]:
    fails = []
    draft, question = "There's unsent text in the core's input", "A question is open on the core's screen"
    with tempfile.TemporaryDirectory() as td:
        h, t = Harness(Path(td) / "cron.json"), 1_000_000
        frozen = t - 3600

        def passes(hours, start):
            for n in range(hours * 12):
                h.run(now=start + n * 300, status_ts=frozen)
            return start + hours * 3600
        h.refused, h.hour = draft, 3
        t = passes(4, t)
        if h.sent:
            fails.append(f"i2) nothing at night, sent {h.sent}")
        h.hour = 9
        t = passes(23, t)
        if len(h.sent) != 1 or draft not in h.sent[0]:
            fails.append(f"i2) one message in a day of refusals, sent {len(h.sent)}: {h.sent[:3]}")
        h.refused = question
        t = passes(1, t)
        if len(h.sent) != 2 or question not in h.sent[1]:
            fails.append(f"i2) another reason is another message, sent {h.sent}")
        # A message that can't be sent is not counted as told.
        h.refused, h.send_ok = "a third reason", False
        t = passes(1, t)
        h.send_ok, before = True, len(h.sent)
        t = passes(1, t)
        if len(h.sent) != before + 1:
            fails.append(f"i2) what could not be sent is told later, once, sent {len(h.sent) - before}")
        del h.sent[2:]
        h.refused = hc.NUDGE_BUSY
        t = passes(1, t)
        if len(h.sent) != 2:
            fails.append("i2) busy for a while passes by itself and is not told")
        # The schedule runs again, by whoever's hand, and stops again within the hour: that is a new case.
        h.run(now=t, status_ts=t - 10)
        h.refused, frozen = question, t - 10
        t = passes(2, t + hc.CRON_STALE_SEC)
        if len(h.sent) != 3:
            fails.append(f"i2) a new failure after a healthy time is told, sent {len(h.sent)}")
    return fails


def case_j_lock_prevents_concurrent_nudge() -> list[str]:
    if hc.fcntl is None:
        return []  # no POSIX locking on this platform; lock degrades to no-op
    import fcntl
    fails = []
    with tempfile.TemporaryDirectory() as td:
        sf = Path(td) / "cron.json"
        lock_path = sf.with_name(sf.name + ".lock")
        holder = open(lock_path, "w")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            h = Harness(sf)
            r = h.run(now=1_000_000, status_ts=1_000_000 - 3600)
            if r != {"action": "locked"}:
                fails.append(f"j) concurrent call should be 'locked', got {r}")
            if h.nudges:
                fails.append("j) concurrent call nudged despite held lock")
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            holder.close()
    return fails


def case_k_end_to_end_failure_mode() -> list[str]:
    """Exercise the ACTUAL failure mode against real files, using the DEFAULT
    detection collaborators (_any_core_alive, _core_status_ts,
    _core_started_within): a temp workspace holding a FRESH `.alive` heartbeat
    (mtime = now, started_at = 23 days ago — the incident's long-lived core)
    and a core-status.json whose ts froze an hour ago. Only the nudge + DM are
    injected. Must nudge. Then freshen the stamp → must go quiet."""
    fails = []
    saved_ws = hc.WORKSPACE_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            hc.WORKSPACE_DIR = ws
            now = time.time()
            cores = ws / "state" / "cores"
            cores.mkdir(parents=True)
            alive = cores / "testhost.alive"
            alive.write_text(json.dumps({
                "host": "testhost", "pid": 12345,
                "started_at": now - 23 * 86400,  # the 23-day core
                "last_beat_at": now, "status": "ok",
                "socket": "/tmp/sutando-test.sock", "schema_version": 1,
            }))
            os.utime(alive, (now, now))  # fresh heartbeat mtime → core ALIVE
            status = ws / "state" / "core-status.json"
            status.write_text(json.dumps({
                "status": "idle", "ts": now - 3600,  # stamp frozen an hour ago
            }))

            nudges = []
            sent = []
            kw = dict(
                state_file=ws / "state" / "cron-recovery.json",
                nudge_fn=lambda: nudges.append(1) or "",
                sender=lambda t: sent.append(t) or True,
            )
            r0 = hc.recover_cron_if_dead(now=now, **kw)
            if not r0 or r0.get("action") != "observed":
                fails.append(f"k) real stale stamp + fresh .alive should observe, got {r0}")
            r1 = hc.recover_cron_if_dead(now=now + hc.RECOVER_CONFIRM_SEC + 10, **kw)
            if not r1 or r1.get("action") != "nudged":
                fails.append(f"k) confirmed real cron-death should nudge, got {r1}")
            if len(nudges) != 1:
                fails.append(f"k) expected one nudge, got {len(nudges)}")

            # The socket resolver must surface the heartbeat's runtime-authored
            # socket (what the real nudge would use).
            sock = hc._live_core_socket(ws)
            if sock != "/tmp/sutando-test.sock":
                fails.append(f"k) _live_core_socket should read the heartbeat socket, got {sock}")

            # Freshen the stamp (cron fired again) → detection must go quiet.
            status.write_text(json.dumps({"status": "idle", "ts": now + 200}))
            r2 = hc.recover_cron_if_dead(now=now + 300, **kw)
            if r2 is not None:
                fails.append(f"k) fresh stamp should be quiet, got {r2}")
            if len(nudges) != 1:
                fails.append(f"k) fresh stamp still nudged, total {len(nudges)}")
    finally:
        hc.WORKSPACE_DIR = saved_ws
    return fails


def case_l_socket_resolution_fallbacks() -> list[str]:
    """_live_core_socket must fall back to the (env-overridable) default
    socket when there is no cores dir, only a STALE heartbeat, or a corrupt
    heartbeat file — and must honor the default-workspace branch."""
    fails = []
    saved_ws = hc.WORKSPACE_DIR
    saved_env = os.environ.get("SUTANDO_TMUX_SOCKET")
    try:
        os.environ["SUTANDO_TMUX_SOCKET"] = "/tmp/env-default.sock"
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            hc.WORKSPACE_DIR = ws
            # No cores dir at all → default, via the default-workspace branch.
            if hc._live_core_socket() != "/tmp/env-default.sock":
                fails.append("l) empty workspace should fall back to the env default socket")
            cores = ws / "state" / "cores"
            cores.mkdir(parents=True)
            # Stale heartbeat (old mtime) → not a live core → default.
            stale = cores / "stale.alive"
            stale.write_text(json.dumps({"socket": "/tmp/stale.sock"}))
            old = time.time() - 600
            os.utime(stale, (old, old))
            if hc._live_core_socket(ws) != "/tmp/env-default.sock":
                fails.append("l) stale heartbeat must not supply the socket")
            # Corrupt heartbeat (fresh mtime, garbage JSON) → skipped → default.
            corrupt = cores / "corrupt.alive"
            corrupt.write_text("not json{")
            if hc._live_core_socket(ws) != "/tmp/env-default.sock":
                fails.append("l) corrupt heartbeat must not crash or supply the socket")
            # NON-OBJECT heartbeat (fresh mtime, VALID json that isn't a mapping).
            # Distinct from the garbage case above: `null` / `[]` / `"x"` / `3` all
            # decode fine and then raise AttributeError on `.get`, which the
            # (OSError, ValueError) handler does NOT catch — one junk file took the
            # whole call down, and its caller `_rearm_core_crons()` is a RECOVERY path.
            nonobj = cores / "nonobject.alive"
            for raw in ("null", "[]", '"sock"', "3"):
                nonobj.write_text(raw)
                try:
                    got = hc._live_core_socket(ws)
                except Exception as exc:  # noqa: BLE001 — a crash IS the failure
                    fails.append(f"l) non-object heartbeat {raw!r} crashed: {type(exc).__name__}")
                    continue
                if got != "/tmp/env-default.sock":
                    fails.append(f"l) non-object heartbeat {raw!r} should fall back, got {got}")
            nonobj.unlink()
            # Fresh heartbeat with a socket beats the fallbacks.
            good = cores / "good.alive"
            good.write_text(json.dumps({"socket": "/tmp/live.sock"}))
            if hc._live_core_socket(ws) != "/tmp/live.sock":
                fails.append("l) fresh heartbeat socket should win over the default")
            # A junk PEER file must not hide a good one. This glob reads *.alive for
            # EVERY host, so one machine writing an unexpected shape must not blind
            # this host to its own live core.
            (cores / "peerjunk.alive").write_text("null")
            if hc._live_core_socket(ws) != "/tmp/live.sock":
                fails.append("l) a junk peer heartbeat must not mask a good one")
    finally:
        hc.WORKSPACE_DIR = saved_ws
        if saved_env is None:
            os.environ.pop("SUTANDO_TMUX_SOCKET", None)
        else:
            os.environ["SUTANDO_TMUX_SOCKET"] = saved_env
    return fails


def case_m_tmux_bin_resolution() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        fake = Path(td) / "tmux"
        fake.write_text("#!/bin/sh\nexit 0\n")
        if hc._resolve_tmux_bin(candidates=(str(Path(td) / "nope"), str(fake))) != str(fake):
            fails.append("m) existing candidate should be returned")
        if hc._resolve_tmux_bin(candidates=(str(Path(td) / "nope"),)) != "tmux":
            fails.append("m) no candidate should fall back to a PATH lookup ('tmux')")
    return fails


def case_n_nudge_goes_through_the_shared_sender() -> list[str]:
    """What the nudge asks of scripts/tmux-send-line.sh, and that only its exit 0 counts. The keys on a
    real tmux server: tests/a-line-for-claude-is-read-back.test.py."""
    fails, asked = [], []

    def sender(rc):
        def run(argv, **kw):
            asked.append(argv)
            if isinstance(rc, Exception):
                raise rc
            return type("R", (), {"returncode": rc})()
        return run
    if hc._default_cron_nudge(tmux_bin="/x/tmux", sock="/s", session="sutando-core", runner=sender(0)) != "":
        fails.append("n) a line that was sent has no refusal")
    if asked[0][1].rsplit("/", 1)[1] != "tmux-send-line.sh" or asked[0][2:] != [
            "sutando-core", "/schedule-crons", "--socket", "/s", "--runtime", "claude", "--refuse-if-pending"]:
        fails.append(f"n) the shared sender should be asked for /schedule-crons, got: {asked[0]!r}")
    for rc, words in ((3, "couldn't type"), (5, "unsent text"), (7, "couldn't type"), (9, "may still stand there"), (10, "couldn't type"),
                      (11, "A question is open"), (75, hc.NUDGE_BUSY), (124, hc.NUDGE_BUSY), (125, "may still stand there"),
                      (OSError("no bash"), "couldn't type"), (subprocess.TimeoutExpired("x", 1), "may still stand there")):
        said = hc._default_cron_nudge(tmux_bin="/x/tmux", sock="/s", session="sutando-core", runner=sender(rc))
        if words not in str(said):
            fails.append(f"n) exit {rc!r} of the sender should say {words!r}, got {said!r}")
    asked.clear()
    hc._default_cron_nudge(tmux_bin="/x/tmux", sock="/s", session="sutando-core", runner=sender(0), clear_own=True)
    if [a[-1] for a in asked] != ["--clear-own", "--refuse-if-pending"]:
        fails.append(f"n) our own line is taken out first, then the nudge goes, got {asked}")
    if hc._default_cron_nudge(tmux_bin="/x/tmux", sock="/s", session="not:a name", runner=sender(0)) != hc._NUDGE_FAILED:
        fails.append("n) a name that is no session's is a refusal, never an exception")
    # With nothing given, the socket comes from the live heartbeat and the session from the default.
    saved_ws, saved_session_env = hc.WORKSPACE_DIR, os.environ.pop("SUTANDO_TMUX_SESSION", None)
    try:
        with tempfile.TemporaryDirectory() as td:
            cores = Path(td) / "state" / "cores"
            cores.mkdir(parents=True)
            (cores / "h.alive").write_text(json.dumps({"socket": "/tmp/hb.sock"}))
            hc.WORKSPACE_DIR = Path(td)
            hc._default_cron_nudge(runner=sender(0))
            if asked[-1][2] != "sutando-core" or asked[-1][5] != "/tmp/hb.sock":
                fails.append(f"n) defaults must resolve heartbeat socket + canonical session, got: {asked[-1]!r}")
            # The real sender against a socket no server listens on: fails closed, never raises.
            if not hc._default_cron_nudge(sock=str(Path(td) / "no-server.sock"), session="sutando-core-test"):
                fails.append("n) a serverless socket should be a refusal")
            fails += _real_tmux_nudge_targets_only_the_core(Path(td))
    finally:
        hc.WORKSPACE_DIR = saved_ws
        if saved_session_env is not None:
            os.environ["SUTANDO_TMUX_SESSION"] = saved_session_env
    return fails


def _real_tmux_nudge_targets_only_the_core(tdp: Path) -> list[str]:
    """With the core gone, a bare target prefix-matches its `-watcher` session: the nudge must not type there."""
    tmux = shutil.which("tmux")
    if tmux is None:
        print("  skip  real tmux nudge target (tmux not installed)")
        return []
    fails, sock = [], str(tdp / "real.sock")
    try:
        subprocess.run([tmux, "-S", sock, "new-session", "-d", "-s", "sutando-core-watcher", "cat"], check=True)
        if not hc._default_cron_nudge(tmux_bin=tmux, sock=sock, session="sutando-core"):
            fails.append("n) with only the watcher session, the nudge must report the core missing")
        time.sleep(0.2)
        shown = subprocess.run([tmux, "-S", sock, "capture-pane", "-p", "-t", "=sutando-core-watcher:"], capture_output=True, text=True).stdout
        if "/schedule-crons" in shown:
            fails.append("n) the nudge typed into the watcher pane")
    finally:
        subprocess.run([tmux, "-S", sock, "kill-server"], check=False)
    return fails


def case_o_degraded_state_files() -> list[str]:
    """State-file damage must never crash recovery or fire a spurious nudge."""
    fails = []
    saved_ws = hc.WORKSPACE_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            hc.WORKSPACE_DIR = ws
            # Fully-defaulted call (real time, default state_file under the
            # patched workspace, default detection fns) on an empty workspace:
            # no heartbeat → not alive → quiet.
            r = hc.recover_cron_if_dead()
            if r is not None:
                fails.append(f"o) defaulted call on an empty workspace should be quiet, got {r}")
        frozen = 1_000_000 - 3600
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "cron.json"
            sf.write_text("garbage{{{")               # corrupt JSON
            h = Harness(sf)
            r = h.run(now=1_000_000, status_ts=frozen)
            if not r or r.get("action") != "observed":
                fails.append(f"o) corrupt state should reset to observed, got {r}")
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "cron.json"
            sf.write_text("[1, 2]")                    # valid JSON, wrong shape
            h = Harness(sf)
            r = h.run(now=1_000_000, status_ts=frozen)
            if not r or r.get("action") != "observed":
                fails.append(f"o) non-dict state should reset to observed, got {r}")
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "cron.json"
            sf.mkdir()                                 # unreadable AND unwritable as a file
            h = Harness(sf)
            r = h.run(now=1_000_000, status_ts=frozen)
            if not r or r.get("action") != "observed":
                fails.append(f"o) dir-shaped state (read+save both fail) should still observe, got {r}")
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "blocker"
            blocker.write_text("a file where a dir must go")
            h = Harness(blocker / "cron.json")         # parent mkdir + lock open both fail
            r = h.run(now=1_000_000, status_ts=frozen)
            if r != {"action": "locked"}:
                fails.append(f"o) unwritable state parent should degrade to 'locked', got {r}")
            if h.nudges:
                fails.append("o) degraded state paths must never nudge")
    finally:
        hc.WORKSPACE_DIR = saved_ws
    return fails


def case_p_healthy_pass_clears_observation() -> list[str]:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        sf = Path(td) / "cron.json"
        h = Harness(sf)
        h.run(now=1_000_000, status_ts=1_000_000 - 3600)   # observed
        r = h.run(now=1_000_100, status_ts=1_000_090)      # stamp fresh again
        if r is not None:
            fails.append(f"p) fresh stamp should be quiet, got {r}")
        st = json.loads(sf.read_text())
        if st.get("cron_first_seen") != 0 or st.get("cron_status_ts") is not None:
            fails.append(f"p) healthy pass must clear the observation, state: {st}")
    return fails


def case_q_giveup_dm_failure_not_silenced() -> list[str]:
    """A failed give-up DM must NOT record gave_up_at (a Slack outage would
    otherwise silence the alert for an hour) — the next pass re-DMs."""
    fails = []
    with tempfile.TemporaryDirectory() as td:
        sf = Path(td) / "cron.json"
        h = Harness(sf)
        h.send_ok = False
        now = 2_000_000
        frozen = now - 7200
        sf.write_text(json.dumps({
            "cron_first_seen": now - 500,
            "cron_status_ts": frozen,
            "last_nudge": now - hc.RECOVER_COOLDOWN_SEC - 10,
            "nudge_history": [now - 3000, now - 2000, now - hc.RECOVER_COOLDOWN_SEC - 10],
        }))
        r = h.run(now=now, status_ts=frozen)
        if not r or r.get("action") != "gave_up":
            fails.append(f"q) should give up, got {r}")
        if h.nudges:
            fails.append("q) gave-up state still nudged")
        st = json.loads(sf.read_text())
        if st.get("gave_up_at"):
            fails.append("q) failed give-up DM must not record gave_up_at")
        h.run(now=now + 60, status_ts=frozen)
        if len(h.sent) != 2:
            fails.append(f"q) failed give-up DM should retry next pass, sent {len(h.sent)}")
    return fails


def case_r_what_comes_of_a_nudge() -> list[str]:
    fails, t0 = [], 1_000_000

    def passes(h, hours, start, **kw):
        for n in range(int(hours * 12)):
            h.run(now=start + n * 300, **kw)
        return start + int(hours * 3600)
    with tempfile.TemporaryDirectory() as td:       # it lands, and no pass runs for six hours, and a day
        h = Harness(Path(td) / "a.json")
        t = passes(h, 6, t0, status_ts=t0 - 3600)
        if h.nudges != hc.NUDGE_TRIES or len(h.sent) != 1 or "didn't help" not in h.sent[0]:
            fails.append(f"r) two nudges and one word that they didn't help, got {h.nudges} and {h.sent}")
        passes(h, 24, t, status_ts=t0 - 3600)
        if not hc.NUDGE_TRIES < h.nudges <= 2 * hc.NUDGE_TRIES or len(h.sent) > 2:
            fails.append(f"r) the next day it tries again, got {h.nudges} nudges, {len(h.sent)} messages")
    with tempfile.TemporaryDirectory() as td:       # it lands at three at night, and works
        h = Harness(Path(td) / "b.json")
        h.hour = 3
        t = passes(h, 0.5, t0, status_ts=t0 - 3600)
        for n in range(12, 60):
            h.run(now=t + n * 300, status_ts=t + n * 300 - 60)
        if h.sent:
            fails.append(f"r) nothing at night, sent {h.sent}")
        h.hour, t = 8, t + 60 * 300
        for n in range(12):
            h.run(now=t + n * 300, status_ts=t + n * 300 - 60)
        if len(h.sent) != 1 or "it runs again" not in h.sent[0]:
            fails.append(f"r) one message in the morning, sent {h.sent}")
    with tempfile.TemporaryDirectory() as td:       # a success that could not be told is told later
        h = Harness(Path(td) / "c.json")
        h.send_ok = False
        t = passes(h, 0.5, t0, status_ts=t0 - 3600)
        h.run(now=t + 3600, status_ts=t + 3590)
        h.send_ok, h.sent = True, []
        for n in range(3):
            h.run(now=t + 3900 + n, status_ts=t + 3890)
        if len(h.sent) != 1:
            fails.append(f"r) told once the message goes, sent {h.sent}")
    with tempfile.TemporaryDirectory() as td:       # the core restarted meanwhile: its schedule came with it
        h = Harness(Path(td) / "d.json")
        t = passes(h, 0.5, t0, status_ts=t0 - 3600)
        h.run(now=t + 3600, status_ts=t + 3590, booted=True)
        h.run(now=t + 7200, status_ts=t + 7190)
        if h.sent:
            fails.append(f"r) a restart is not the nudge's success, sent {h.sent}")
    with tempfile.TemporaryDirectory() as td:       # the nudge's own turn stamped the status, then the core restarted
        h = Harness(Path(td) / "d2.json")
        h.run(now=t0, status_ts=t0 - 3600)
        h.run(now=t0 + 300, status_ts=t0 - 3600)
        h.run(now=t0 + 420, status_ts=t0 + 410)
        early = list(h.sent)
        h.run(now=t0 + 2100, status_ts=t0 + 2090, booted=True)
        h.run(now=t0 + 5700, status_ts=t0 + 5690)
        if h.nudges != 1 or early or h.sent:
            fails.append(f"r) a restart after a nudge that was stamped is not its success, {h.nudges} nudges, sent {h.sent}")
    with tempfile.TemporaryDirectory() as td:       # the pane stays busy all day
        h = Harness(Path(td) / "e.json")
        h.refused = hc.NUDGE_BUSY
        t = passes(h, 1.9, t0, status_ts=t0 - 3600)
        if h.sent:
            fails.append(f"r) busy for less than two hours is not told, sent {h.sent}")
        passes(h, 20, t, status_ts=t0 - 3600)
        if len(h.sent) != 1 or "for two hours" not in h.sent[0]:
            fails.append(f"r) busy all day is told once, sent {h.sent}")
    with tempfile.TemporaryDirectory() as td:       # our own line may still stand there: the next pass takes it out first
        h = Harness(Path(td) / "f.json")
        h.run(now=t0, status_ts=t0 - 3600)
        for n, h.refused in enumerate((hc._NUDGE_REFUSED[9], "another reason", "")):
            h.run(now=t0 + 300 + n * 300, status_ts=t0 - 3600)
        if h.asked[0] or h.asked[1] != {"clear_own": True} or any(h.asked[2:]):
            fails.append(f"r) only the nudge after our own line may stand there clears it first, got {h.asked}")
    return fails


def case_s_main_wiring_recover_flag() -> list[str]:
    """main() --recover-core runs the cron-layer check after the wedge path,
    EXCEPT when the wedge path just RESTARTED the core (a restart re-arms
    crons via startup; keystrokes into a relaunching pane are noise)."""
    import contextlib
    import io
    fails = []
    saved = (hc.run_all_checks, hc.recover_core_if_wedged, hc.recover_cron_if_dead, sys.argv)
    try:
        hc.run_all_checks = lambda: []
        for wedge_result, expect_cron in [
            ({"action": "restarted", "mode": "1m"}, False),
            ({"action": "observed"}, True),
            (None, True),
        ]:
            calls = []
            hc.recover_core_if_wedged = lambda wr=wedge_result: wr
            hc.recover_cron_if_dead = lambda: calls.append(1)
            sys.argv = ["health-check.py", "--recover-core", "--json"]
            with contextlib.redirect_stdout(io.StringIO()):
                hc.main()
            if bool(calls) != expect_cron:
                fails.append(
                    f"s) wedge={wedge_result and wedge_result.get('action')} → cron recovery "
                    f"{'skipped' if expect_cron else 'ran'} (calls={len(calls)})"
                )
    finally:
        hc.run_all_checks, hc.recover_core_if_wedged, hc.recover_cron_if_dead, sys.argv = saved
    return fails


def main() -> int:
    cases = [
        ("a", case_a_fresh_stamp_no_action),
        ("b", case_b_stale_stamp_alive_core_nudges),
        ("c", case_c_dead_core_not_this_path),
        ("d", case_d_cooldown_blocks_second_nudge),
        ("e", case_e_just_booted_no_action),
        ("f", case_f_advancing_stamp_resets),
        ("g", case_g_give_up_cap),
        ("h", case_h_no_stamp_no_action),
        ("i", case_i_failed_nudge_does_not_burn_state),
        ("i2", case_i2_the_owner_hears_of_a_refusal_once_a_day_and_not_at_night),
        ("j", case_j_lock_prevents_concurrent_nudge),
        ("k", case_k_end_to_end_failure_mode),
        ("l", case_l_socket_resolution_fallbacks),
        ("m", case_m_tmux_bin_resolution),
        ("n", case_n_nudge_goes_through_the_shared_sender),
        ("o", case_o_degraded_state_files),
        ("p", case_p_healthy_pass_clears_observation),
        ("q", case_q_giveup_dm_failure_not_silenced),
        ("r", case_r_what_comes_of_a_nudge),
        ("s", case_s_main_wiring_recover_flag),
    ]
    all_failures = []
    for label, fn in cases:
        try:
            fails = fn()
        except Exception as e:
            fails = [f"{label}) raised {type(e).__name__}: {e}"]
        if fails:
            all_failures.extend(fails)
            print(f"  ✗ case {label}")
            for f in fails:
                print(f"      {f}")
        else:
            print(f"  ✓ case {label}")
    if all_failures:
        print(f"\n{len(all_failures)} failure(s)")
        return 1
    print("\nAll cron-liveness recovery invariants hold.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
