#!/usr/bin/env python3
"""One question before a late date goes out; the second send always passes.

What the owner alone reads is asked about any time well ahead (late_date.ahead), the rest by the narrower
late_date.late. The callers:
  check(path, text)          this skill's `result_gate`, run by src/result_publish.py
  check_message(room, thread, text, workspace)    this skill's `message_gate`, run by the room command line
  late_date_gate.py hook     PreToolUse: a `room.message.send` made through the room tools
  late_date_gate.py ask --where <room or thread> < body    any other sender; exit 4 and the question
  late_date_gate.py report [--days 7]                      what was asked, and what became of it

It never rewrites a text, and every fault of its own lets the text go out: a question is asked only
once it is on record, so nothing can be asked about twice.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# The next send to a place counts as the answer for this long; a text itself is remembered for a day.
PLACE_TTL_S, TEXT_TTL_S = 10 * 60, 24 * 3600
LOCK_S = 2
SEND_TOOL = re.compile(r"room_action_execute(?:_safe)?$")


def _question(found, to_owner: bool = False) -> str:
    more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
    if to_owner:
        return (f"This tells the owner a time well ahead{more}: \"{found[0][:200]}\" Ask yourself, in this order: "
                "(a) Is it work only an agent has to do? Start it now and leave the date out. "
                "(b) Does it wait for somebody else's pause, release or answer? Have you yourself asked them "
                "whether it can be sooner, or for an exception? If not, ask now. "
                "(c) Will it need the owner's yes? Ask for it now, in parallel with the reviews, not as the last "
                "step. (d) If it is a meeting or an outside event, or the date is right as it is, send the same "
                "text again: it goes out, and you are not asked about it again.")
    return (f"This sets a date well ahead{more}: \"{found[0][:200]}\" "
            "If only an agent has to do it, start it now or ask for it now, and leave the date out. "
            "If it waits for something, say what. Then send it again. If the date is right as it is, "
            "send the same text again: it goes out, and you are not asked about it again.")


def _workspace(workspace: Optional[Path]) -> Path:
    if workspace is not None:
        return Path(workspace)
    from workspace_default import resolve_workspace  # noqa: PLC0415
    return resolve_workspace(migrate=False)


def _instance() -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("SUTANDO_INSTANCE_ID", "").strip()) or "core"


def _on() -> bool:
    import skill_config  # noqa: PLC0415
    if not skill_config.enabled("LATE_DATE_CHECK", MANIFEST):
        return False
    only = skill_config.config_value("LATE_DATE_CHECK_ONLY", MANIFEST).replace(",", " ").split()
    return not only or _instance() in only


def _minutes() -> float:
    import skill_config  # noqa: PLC0415
    try:
        return max(0.0, float(skill_config.config_value("LATE_DATE_MINUTES", MANIFEST)))
    except ValueError:
        return 120.0


def _files(workspace: Path) -> Tuple[Path, Path]:
    folder = workspace / "state" / "late-date-check"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"asked-{_instance()}.json", folder / f"log-{_instance()}.jsonl"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _load(path: Path, now: float) -> dict:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return {k: {**v, "bodies": list(v["bodies"]), "where": v["where"], "sent": bool(v["sent"])}
                for k, v in rows.items() if now - v["at"] < TEXT_TTL_S}
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {}


def _save(path: Path, rows: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rows, f)
    os.replace(tmp, path)


def _log(path: Path, **row) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _answered(rows: dict, where: str, body: str, kind: str, now: float):
    """(the question this send answers, or None; whether the text goes out unasked)."""
    for row in rows.values():
        if body in row["bodies"]:
            return (None if row["sent"] else row), True
    for row in rows.values():
        if row["where"] == where and not row["sent"] and (kind == "task" or now - row["at"] < PLACE_TTL_S):
            return row, True
    return None, kind == "task" and any(row["where"] == where for row in rows.values())


def _result_to_owner(path: Path, text: str, workspace: Path) -> bool:
    """Whether the owner alone reads this result. A proactive one that names no room goes to his DM; a task
    that cannot be found is not his."""
    import connections, local_task_protocol as protocol, task_archive as archive  # noqa: PLC0415,E401
    from policy.egress import account_identity as account  # noqa: PLC0415
    headers = {"channel_kind": "dm"}
    if not path.name.startswith("proactive-"):
        task_id = archive.task_id_from_filename(path.name)
        tasks = connections.task_home(task_id, workspace)["tasks"]
        found = archive.find_task_file(tasks, task_id) or protocol.find_archived_task(tasks, task_id)
        if not found:
            return False
        headers, _ = account.sender_asked(found.read_text(encoding="utf-8", errors="replace"))
    return account.owner_only(text, headers, lambda room: connections.is_owner_dm(room, workspace))


def _for_owner(to_owner: Callable[[Path], bool], workspace: Path) -> bool:
    try:
        return bool(to_owner(workspace))
    except Exception:  # noqa: BLE001 - who reads it cannot be told: not the owner
        return False


def ask(where: str, text: str, *, kind: str, workspace: Optional[Path] = None,
        now: Optional[float] = None, to_owner: Callable[[Path], bool] = lambda workspace: False) -> str:
    """The question to put to the sender, or "" to let the text go. The same text is never asked about
    twice in a day, wherever it goes; a task's result never twice, whatever it says later; elsewhere the
    next send to the same place is the answer."""
    try:
        if not _on():
            return ""
        from file_lock import locked_file  # noqa: PLC0415
        from late_date import ahead, late  # noqa: PLC0415
        now = time.time() if now is None else now
        workspace = _workspace(workspace)
        owners = _for_owner(to_owner, workspace)
        found = (ahead if owners else late)(text, dt.datetime.fromtimestamp(now).astimezone(), _minutes())
        asked_path, log_path = _files(workspace)
        with locked_file(asked_path.with_suffix(".lock"), create_mode=0o600, timeout=LOCK_S):
            rows = _load(asked_path, now)
            place, body = _hash(f"{kind}\0{where}"), _hash(" ".join(text.split()))
            row, passes = _answered(rows, place, body, kind, now)
            if row:
                outcome = "unchanged" if body in row["bodies"] else "still dated" if found else "changed"
                row["sent"] = True
                row["bodies"] = sorted({*row["bodies"], body})
                _save(asked_path, rows)
                _log(log_path, at=now, event="sent", kind=kind, id=row["id"], outcome=outcome)
            if passes or not found:
                return ""
            ident = f"{int(now)}-{_hash(place + body)[:8]}"
            rows[ident] = {"id": ident, "at": now, "where": place, "bodies": [body], "sent": False}
            _save(asked_path, rows)
            _log(log_path, at=now, event="asked", kind=kind, id=ident, sentence=found[0][:300])
        return _question(found, owners)
    except Exception as exc:  # noqa: BLE001 - a fault here must never hold a message
        print(f"late-date-check: not checked ({type(exc).__name__})", file=sys.stderr)
        return ""


def _skipped(text: str) -> bool:
    import result_markers  # noqa: PLC0415
    return text.lstrip().startswith("[deduped:") or any(
        a.kind == "skip" for a in result_markers.parse_markers(text).actions)


def check(path, text: str, workspace: Optional[Path] = None) -> Tuple[str, str]:
    """(the question or "", the body, never altered)."""
    try:
        if _skipped(text):
            return "", text
    except Exception:  # noqa: BLE001
        return "", text
    name = Path(path).name

    def owners(ws: Path) -> bool:
        return _result_to_owner(Path(path), text, ws)
    if name.startswith("proactive-"):  # a retry often carries a new time in its file name
        return ask(re.sub(r"\d+", "#", name), text, kind="proactive", workspace=workspace, to_owner=owners), text
    return ask(name, text, kind="task", workspace=workspace, to_owner=owners), text


def check_message(room_id, thread_root, text: str, workspace: Optional[Path] = None) -> str:
    """The question for a message into a room, or "". Every path that sends one shares the record."""
    def owners(ws: Path) -> bool:
        import connections  # noqa: PLC0415
        return connections.is_owner_dm(room_id, ws)
    return ask(f"{room_id}\0{thread_root or ''}", text, kind="room", workspace=workspace, to_owner=owners)


def hook(payload, workspace: Optional[Path] = None) -> str:
    """The question for a PreToolUse payload that sends a room message, else ""."""
    call = payload.get("tool_input") if isinstance(payload, dict) else None
    if not isinstance(call, dict) or not SEND_TOOL.search(str(payload.get("tool_name") or "")):
        return ""
    args = call.get("arguments")
    if call.get("action") != "room.message.send" or not isinstance(args, dict):
        return ""
    body = args.get("body")
    if not isinstance(body, str):
        return ""
    return check_message(call.get("room_id"), args.get("thread_root"), body, workspace)


def report(workspace: Path, days: float, now: Optional[float] = None) -> str:
    """Counts per agent of this computer, then each sentence with what became of it."""
    since = (time.time() if now is None else now) - days * 86400
    out = []
    for path in sorted((workspace / "state" / "late-date-check").glob("log-*.jsonl")):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        sent = {r["id"]: r["outcome"] for r in rows if r["event"] == "sent"}
        asked = [r for r in rows if r["event"] == "asked" and r["at"] >= since]
        ends = [sent.get(r["id"], "not sent again") for r in asked]
        counts = ", ".join(f"{ends.count(e)} {e}" for e in sorted(set(ends))) or "nothing asked"
        out.append(f"{path.stem[4:]}: {len(asked)} asked ({counts})")
        out += [f"  [{end}] {r['sentence']}" for r, end in zip(asked, ends)]
    return "\n".join(out) or "no record yet"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hook")
    one = sub.add_parser("ask")
    one.add_argument("--where", required=True)
    counts = sub.add_parser("report")
    counts.add_argument("--days", type=float, default=7)
    args = parser.parse_args(argv)
    if args.cmd == "report":
        print(report(_workspace(None), args.days))
        return 0
    if args.cmd == "ask":
        question = ask(args.where, sys.stdin.read(), kind="room")
        if question:
            print(question, file=sys.stderr)
        return 4 if question else 0
    try:
        question = hook(json.load(sys.stdin))
    except Exception:  # noqa: BLE001
        return 0
    if question:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": question}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
