#!/usr/bin/env python3
"""The model the Claude core is running, as its own session reports it; the one answer for every reader.

Claude Code hands each status line refresh the session's model. The core's session, the one its
launcher marks and never a pool worker's, keeps the last one in state/core-session-model.json
(`record_statusline`, called by the status line command). `in_use` is what the runtime profile,
the model card and the recovery card read:

    1. the session's own report, when written since the launch state/core-runtime.json records
    2. else what a new session in the core's config dir would start on (its settings, then
       state/model-switch.json: core_limit_hold.launch_model)

Settings and the switch record say what was last chosen, by any session that shares the config
dir; only the report says what this session runs. Unknown is None, never a guess. A report that
changes during one launch (a /model in the core's pane) becomes the core's launch pick (core_model_pick).

    core_session_model.py show     {"model", "source"} as the readers see it
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workspace_default import status_read_path, write_status  # noqa: E402

VERSION = 1
FILE = "core-session-model.json"
#: An unchanged model is rewritten at most this often within one launch; a changed one at once.
REWRITE_AFTER_S = 60.0
SESSION, LAUNCH = "session", "settings"
FAMILIES = ("opus", "sonnet", "haiku", "fable")

_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*(\[[A-Za-z0-9._-]+\])?$")
_TAG = re.compile(r"\[[^\]]*\]$")
_FAMILY = re.compile(r"^claude-(%s)-" % "|".join(FAMILIES))
_READ = object()


def is_core_session(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether this process runs inside the core's own session: its launcher's mark, and no worker's."""
    env = os.environ if env is None else env
    return env.get("SUTANDO_CORE_SESSION") == "1" and not env.get("SUTANDO_INSTANCE_ID") \
        and not env.get("SUTANDO_WORKER_ID")


def status_model(status: Any) -> Optional[str]:
    """The model id of a status line input, with its context tag; None when it names no Claude model."""
    model = status.get("model") if isinstance(status, dict) else None
    mid = model.get("id") if isinstance(model, dict) else model
    if not isinstance(mid, str) or len(mid) > 64 or not _ID.fullmatch(mid):
        return None
    shown = model.get("display_name") if isinstance(model, dict) else None
    if not _TAG.search(mid) and isinstance(shown, str) and re.search(r"\b1M\b", shown):
        mid += "[1m]"  # the display name says the 1M context the id left out
    return mid if len(mid) <= 64 else None


def _read(workspace: Path) -> Optional[dict]:
    try:
        data = json.loads(status_read_path(FILE, Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != VERSION:
        return None
    mid, at = data.get("id"), data.get("at")
    if not isinstance(mid, str) or len(mid) > 64 or not _ID.fullmatch(mid):
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    seen = data.get("seen")
    seen = float(seen) if isinstance(seen, (int, float)) and not isinstance(seen, bool) else float(at)
    return {"id": mid, "at": float(at), "seen": max(seen, float(at))}


REPORT_LOCK = FILE + ".lock"
#: The lock the core's own model switch holds while it writes its pick (switch-model.sh).
SWITCH_LOCK = ".model-switch.lock"


def _pending(workspace: Path) -> Optional[dict]:
    """A model change the core's pick has not followed yet: {"to", "at", "since"}, else None."""
    try:
        data = json.loads(status_read_path(FILE, Path(workspace)).read_text(encoding="utf-8"))
        p = data.get("pending")
        return {"to": str(p["to"]), "at": float(p["at"]), "since": float(p["since"])} \
            if isinstance(p, dict) and _ID.fullmatch(str(p.get("to"))) else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def record_statusline(workspace: Path, status: Any, env: Optional[Mapping[str, str]] = None,
                      now: Optional[float] = None) -> bool:
    """Keep the model of one status line refresh; True when written. Only the core's session writes.
    Reports are applied in order, one at a time: one no newer than the last applied is dropped."""
    from file_lock import locked_file
    from workspace_default import status_path
    mid = status_model(status)
    if not mid or not is_core_session(env):
        return False
    at = time.time() if now is None else now
    with locked_file(status_path(REPORT_LOCK, Path(workspace))):
        prev = _read(workspace)
        if prev and at <= prev["seen"]:
            return False
        before = observed(workspace)
        pending = _pending(workspace)
        if before and before != mid and prev:
            pending = {"to": mid, "at": at, "since": prev["at"]}
        # Throttled only while the saved report still counts: one from before this launch is replaced.
        # A throttled report still moves the watermark, so an older one held up meanwhile is dropped.
        if not pending and prev and prev["id"] == mid and at - prev["at"] < REWRITE_AFTER_S and before == mid:
            write_status(FILE, {"v": VERSION, "id": mid, "at": prev["at"], "seen": at}, workspace=Path(workspace))
            return False
        if pending and pending["to"] == mid and _follow(workspace, pending):
            pending = None
        record = {"v": VERSION, "id": mid, "at": at}
        write_status(FILE, {**record, "pending": pending} if pending else record, workspace=Path(workspace))
        return True


def _follow(workspace: Path, pending: dict) -> bool:
    """Settle `pending` under the core's switch lock; False (try again on a later report) while a switch holds it."""
    import os
    from file_lock import try_lock_fd, unlock_fd
    from workspace_default import status_path
    path = status_path(SWITCH_LOCK, Path(workspace))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return False
    try:
        if not try_lock_fd(fd):
            return False
        try:
            keep_pick(workspace, pending["to"], pending["since"], pending["at"])
        finally:
            unlock_fd(fd)
        return True
    finally:
        os.close(fd)


def keep_pick(workspace: Path, mid: str, since: float, changed_at: Optional[float] = None) -> bool:
    """The core's session moved to `mid` at `changed_at` (a /model typed in its pane, or the limit's own): its
    launch pick follows, so a relaunch does not undo it. Read under the core's switch lock, it stays when it
    already names `mid`, when the core's own switch wrote it at or after the change, or when it is a `default`
    that switch wrote since the report before (`since`): that report is what `default` resolved to."""
    try:
        import calendar
        import core_model_pick
        pick = core_model_pick.get(workspace)
        if pick and pick != "default" and same(pick, mid) and tagged(pick) == tagged(mid):
            return False
        try:
            rec = json.loads(status_read_path("model-switch.json", Path(workspace)).read_text(encoding="utf-8"))
            at = calendar.timegm(time.strptime(str(rec.get("ts")), "%Y-%m-%dT%H:%M:%SZ"))
        except (OSError, ValueError, TypeError, AttributeError):
            rec, at = {}, None
        ours = pick and rec.get("model") == pick and at is not None
        if ours and changed_at is not None and at >= int(changed_at):
            return False
        if ours and pick == "default" and at >= since - 1:
            return False
        core_model_pick.set(workspace, mid)
        return True
    except (OSError, ValueError):
        return False


def recorded_runtime(workspace: Path) -> Optional[str]:
    """The runtime state/core-runtime.json names, else None."""
    return _launch(workspace).get("runtime")


def _launch(workspace: Path) -> dict:
    try:
        launch = json.loads(status_read_path("core-runtime.json", Path(workspace)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return launch if isinstance(launch, dict) else {}


def observed(workspace: Path) -> Optional[str]:
    """The model the core's session last reported, when it reported during the recorded launch."""
    seen = _read(workspace)
    if not seen:
        return None
    launch = _launch(workspace)
    if launch.get("runtime") not in (None, "claude"):
        return None
    started = launch.get("started_at")
    if isinstance(started, (int, float)) and not isinstance(started, bool) and seen["at"] < started:
        return None  # an earlier launch's session said it
    return seen["id"]


def launch_model(workspace: Path) -> Optional[str]:
    """What a new session in the core's config dir would start on; None when nothing says."""
    try:
        import core_limit_hold
        return core_limit_hold.launch_model(Path(workspace), core_limit_hold._launch_config_dir())
    except Exception:  # noqa: BLE001 -- unreadable is unknown
        return None


def in_use(workspace: Path, launch: Any = _READ) -> dict:
    """{"model", "source"}: the model the core runs and who said so (SESSION or LAUNCH); model None
    when neither says. `launch` is the launch model when the caller already read it."""
    seen = observed(workspace)
    if seen:
        return {"model": seen, "source": SESSION}
    value = launch_model(workspace) if launch is _READ else launch
    return {"model": value, "source": LAUNCH} if value else {"model": None, "source": None}


def family(model: Any) -> Optional[str]:
    """The family an alias ("opus[1m]") or an id ("claude-opus-5-5") names, else None."""
    base = _TAG.sub("", model.strip().lower()) if isinstance(model, str) else ""
    if base in FAMILIES:
        return base
    hit = _FAMILY.match(base)
    return hit.group(1) if hit else None


def tagged(model: Any) -> bool:
    return isinstance(model, str) and bool(_TAG.search(model.strip()))


def same(a: Any, b: Any) -> bool:
    """Whether two names can be one model: one family, and one id when both are full ids."""
    fam = family(a)
    if not fam or fam != family(b):
        return False
    ids = [_TAG.sub("", m.strip().lower()) for m in (a, b)]
    return not (all(i.startswith("claude-") for i in ids) and ids[0] != ids[1])


def main(argv: Optional[list] = None) -> int:
    import argparse
    from workspace_default import resolve_workspace
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("command", choices=("show",))
    ap.parse_args(argv)
    print(json.dumps(in_use(resolve_workspace()), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
