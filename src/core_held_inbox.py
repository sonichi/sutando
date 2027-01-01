#!/usr/bin/env python3
"""The core's inbox while a provider limit keeps the core from launching at all.

start-cli.sh refuses to launch a Claude Code core under a limit hold (core_limit_hold gate, exit 75),
and then nothing reads tasks/: the owner's messages get no answer and no card. This loop runs in the
core's place until the core is up again, started by start-cli.sh on that refusal:

- the owner's bare "switch account / model / core" gets its card (switch_card_intercept);
- every other owner message gets the account card, once each, for a usage limit (core_quota_notice),
  and stays queued for the core to answer once it is up;
- "retry now" and "switch to <model>" are acted on (core_limit_hold.handle_owner_actions);
- once the hold is lifted (by those, by an account change, or by its own time), the core is launched
  through start-cli.sh, at most once a minute. A launch refused again keeps the loop running; a launch
  that starts the core ends it.
- a loop launches only while it holds the inbox's launch (`reserve_launch`). An owner's runtime switch
  holds it from before it lifts the hold until it settles, so the core is never launched from here
  beside the switch's own restart; the switch then asks the loops to end (`stand_down`) when its core
  came up, and leaves them serving when the hold is back in force. A loop that finds a hold binding
  when it reads the request keeps serving it.

One loop per workspace (a lock under state/); it holds no task and writes no hold of its own.
CLI: core_held_inbox.py [--workspace W] [--repo R] [--interval S] [--once]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parent
sys.path.insert(0, str(_SRC))

HOLD_EXIT = 75
HELD = "switch-card-held"     # switch_card_intercept.HELD
LAUNCH_EVERY_S = 60
LOCK = ("state", "core-held-inbox.lock")
LAUNCH = ("state", "core-held-inbox.launch.lock")
# Held for its life by a loop that launches only under LAUNCH; a loop holding LOCK without it predates that.
CURRENT = ("state", "core-held-inbox.current.lock")
STAND_DOWN = ("state", "core-held-inbox.stand-down")
RESERVE_POLL_S = 1.0
CLAIM_POLL_S = 0.05


def _log(*parts) -> None:
    print("core-held-inbox:", *parts, file=sys.stderr, flush=True)


def launch_core(repo: Path) -> int:
    """start-cli.sh's own answer: 0 the core is up, 75 still held, other a failure."""
    env = {k: v for k, v in os.environ.items() if k not in ("SUTANDO_INSTANCE_ID", "GR_RID")}
    try:
        return subprocess.run(["bash", str(repo / "src" / "agent" / "start-cli.sh")], cwd=str(repo), env=env,
                              stdin=subprocess.DEVNULL, timeout=600).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        _log("launch failed:", type(exc).__name__)
        return 1


class HeldInbox:
    def __init__(self, workspace: Path, repo: Path = _REPO, *, now: Callable[[], float] = time.time,
                 launch: Optional[Callable[[Path], int]] = None, quota=None, intercept=None, log=_log):
        import core_limit_hold
        import core_quota_notice
        self.ws, self.repo, self.now, self.log = Path(workspace), Path(repo), now, log
        self.launch = launch or launch_core
        self.seen: set = set()
        self.last_launch = 0.0
        self.started = self.now()
        script = self.repo / "skills" / "account-switch" / "scripts" / "account_card.py"
        self.quota = quota if quota is not None else core_quota_notice.QuotaNotice(
            self.ws, "Claude Code", core_quota_notice.card_sender([sys.executable, str(script)], self.ws, log),
            log, runtime="claude",
            signin=lambda: core_limit_hold.account_fingerprint(core_limit_hold.launch_folder(self.ws)),
            model=lambda: core_limit_hold.launch_identity(self.ws)[0])
        if intercept is None:
            import switch_card_intercept
            intercept = lambda p: switch_card_intercept.intercept(p, self.ws, self.ws / "results", self.repo)  # noqa: E731
        self.intercept = intercept

    def pending(self) -> list:
        try:
            import task_queue
            return list(task_queue.pending_files(self.ws))
        except Exception:  # noqa: BLE001 - no queue read: nothing to do this tick
            return []

    def asked_to_stand_down(self) -> bool:
        """A stand-down asked since this loop started, taken once; an older one was for an earlier loop."""
        path = self.ws.joinpath(*STAND_DOWN)
        try:
            at = float(json.loads(path.read_text(encoding="utf-8")).get("at"))
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        if at < self.started:
            return False
        path.unlink(missing_ok=True)
        return True

    def binding(self, at: Optional[float] = None) -> Optional[dict]:
        """The launcher's own predicate: a hold another model family or account set does not stop it."""
        import core_limit_hold as clh
        return clh.binding_hold(self.ws, self.now() if at is None else at, clh.launch_identity(self.ws))

    def stands_down(self) -> bool:
        """Whether a stand-down asked of this loop ends it. The hold is read after the request is taken:
        asked once the caller's core came up, a hold binding by then is this loop's to serve."""
        if not self.asked_to_stand_down() or self.binding() is not None:
            return False
        self.log("standing down: the core is being launched elsewhere")
        return True

    def step(self) -> str:
        """One tick. 'launched' when the core came up, 'stood-down' when a caller launched it instead
        (either ends the loop), else what it did."""
        import core_limit_hold as clh
        import core_quota_notice
        at = self.now()
        lifted = clh.release_on_account_change(self.ws, at)
        if self.stands_down():
            return "stood-down"
        hold = self.binding(at)
        if hold:
            for path in self.pending():
                if path.name in self.seen:
                    continue
                self.seen.add(path.name)
                try:
                    if self.intercept(path) == HELD:
                        self.seen.discard(path.name)     # its line not written: asked again next tick
                except Exception as exc:  # noqa: BLE001
                    self.log(f"{path.name}: switch card failed ({type(exc).__name__})")
            if hold.get("kind") == "usage-limit":
                reset_at = hold.get("reset_at")
                reset = core_quota_notice.reset_from_epoch(reset_at, at) if reset_at else ""
                done = self.quota.hit(reset, reset_at, tasks=core_quota_notice.owner_waiting(self.ws),
                                      credits=core_quota_notice.credits_offered("", self.ws),
                                      **({"model": hold["model"]} if hold.get("all_models") is False and hold.get("model")
                                         else {"model": ""} if hold.get("all_models") else {}))
                if done:
                    self.log(f"quota: {done}")
            switch = self.repo / "scripts" / "switch-model.sh"
            clh.handle_owner_actions(self.ws, at, switch_cmd=str(switch) if switch.is_file() else None)
            hold = self.binding(at)
        if hold:
            return "held"
        if at - self.last_launch < LAUNCH_EVERY_S:
            return "waiting"
        launch = reserve_launch(self.ws)
        if launch is None:
            return "reserved"
        try:
            # Read again: the caller may have launched the core, or a hold been set, while this loop waited.
            if self.stands_down():
                return "stood-down"
            if self.binding() is not None:
                return "held"
            self.last_launch = at
            self.log("the hold is lifted" + (" (another account)" if lifted else "") + "; launching the core")
            rc = self.launch(self.repo)
        finally:
            launch.close()
        if rc == 0:
            return "launched"
        self.log(f"the core did not launch (rc={rc}); still watching its inbox")
        return "held" if rc == HOLD_EXIT else "failed"


def _lock(workspace: Path, which: tuple = LOCK):
    try:
        import fcntl
    except ModuleNotFoundError:
        from file_lock import FLOCK as fcntl
    path = Path(workspace).joinpath(*which)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


class Claim:
    """This workspace's inbox, watched by the loop holding it: LOCK, then CURRENT."""

    def __init__(self, lock, current):
        self.lock, self.current = lock, current

    @property
    def closed(self) -> bool:
        return self.lock.closed

    def close(self) -> None:
        if self.current is not None:
            self.current.close()
        self.lock.close()


def claim_inbox(workspace: Path, *, sleep: Callable[[float], None] = time.sleep, tries: int = 100) -> Optional[Claim]:
    """The inbox for this loop, else None when another loop watches it."""
    lock = _lock(workspace)
    if lock is None:
        return None
    # Only a probe (older_loop_watching) holds CURRENT apart from LOCK's holder, and only for an instant.
    for _ in range(tries):
        current = _lock(workspace, CURRENT)
        if current is not None:
            break
        sleep(CLAIM_POLL_S)
    return Claim(lock, current)


def older_loop_watching(workspace: Path) -> bool:
    """Whether the loop watching this inbox predates LAUNCH, so it would launch beside a switch's restart."""
    if not watching(workspace):
        return False
    fh = _lock(workspace, CURRENT)
    if fh is None:
        return False
    fh.close()
    return True


def watching(workspace: Path) -> bool:
    """Whether a loop watches this workspace's inbox now: one holds LOCK for as long as it runs."""
    fh = _lock(workspace)
    if fh is None:
        return True
    fh.close()
    return False


def reserve_launch(workspace: Path, wait_s: float = 0.0, *, sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.time):
    """This inbox's launch of the core, held until the returned handle is closed, else None when it is
    not free within `wait_s`. A loop launches only while it holds it."""
    deadline = clock() + wait_s
    while True:
        fh = _lock(workspace, LAUNCH)
        if fh is not None or clock() >= deadline:
            return fh
        sleep(RESERVE_POLL_S)


def stand_down(workspace: Path, *, clock: Callable[[], float] = time.time) -> None:
    """For a caller whose own launch brought the core up: every loop made before now ends at its next tick
    without launching, unless a hold binds by then. Written whether or not one watches yet: a loop
    claiming the inbox at this instant was made before it."""
    from local_record import write_text_whole
    write_text_whole(Path(workspace).joinpath(*STAND_DOWN), json.dumps({"at": clock()}))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default="")
    ap.add_argument("--repo", default=str(_REPO))
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    if a.workspace:
        ws = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    # Made first: a stand-down asked once the inbox is seen watched is dated after this loop started.
    inbox = HeldInbox(ws, Path(a.repo))
    lock = claim_inbox(ws)
    if lock is None:
        _log("another loop already watches this inbox")
        return 0
    _log(f"watching {ws / 'tasks'} while the core is held")
    while True:
        try:
            state = inbox.step()
        except Exception as exc:  # noqa: BLE001 - the loop outlives a bad tick
            _log("tick failed:", type(exc).__name__, exc)
            state = "failed"
        if a.once:
            return 0
        if state == "launched":
            return 0
        if state == "stood-down":
            lock.close()
            # A refusal's watcher exits while this loop holds the lock: a hold it set by then is served here.
            try:
                held = inbox.binding() is not None
            except Exception:  # noqa: BLE001 - unreadable: end, as before
                held = False
            lock = claim_inbox(ws) if held else None
            if lock is None:
                return 0
            _log("a hold binds again; still watching")
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
