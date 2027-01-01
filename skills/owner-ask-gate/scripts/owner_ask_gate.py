#!/usr/bin/env python3
"""The owner-ask gate: a result for the owner's DM must declare how it asks the owner for anything.

Declared as this skill's `result_gate` (skills/MANIFEST.md); `src/result_publish.py` runs
`check(path, text)` before publishing. It decides on structured signals only (a task's attested
`access_tier` and `channel_kind`, or a proactive file's name and markers; no skip marker) and on
one protocol line the author writes: `owner-ask: none | card <question_id> | link | none-possible <reason>`. It never reads the
body's prose. Valid lines are removed from every task's published body, gated or not.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

LINE = re.compile(r"^[ \t]*owner-ask:[^\n]*(?:\n|$)", re.M)
VALID = re.compile(r"^[ \t]*owner-ask:[ \t]*(none|link|card[ \t]+\S+|none-possible[ \t]+\S[^\n]*?)[ \t]*(?:\n|$)", re.M)
NOTED_CARDS = 3  # the newest ones: a long backlog must not bury the reply
EXEMPT_HEADERS = ("hitl_click", "card_click", "event_type", "playbook")
FIX = "ask with a question card (room.question.ask) or give one link and detect completion yourself"
FORMS = ("`owner-ask: card <question_id>`, `owner-ask: link`, `owner-ask: none` (nothing is asked of "
         "the owner) or `owner-ask: none-possible <reason>`")


def _note(msg: str) -> None:
    print(f"owner-ask-gate: {msg}", file=sys.stderr)


def _workspace(workspace: Optional[Path]) -> Path:
    if workspace is not None:
        return Path(workspace)
    from workspace_default import resolve_workspace  # noqa: PLC0415
    return resolve_workspace(migrate=False)


def _task_headers(path: Path, workspace: Path) -> Tuple[Optional[str], Optional[dict]]:
    import local_task_protocol as protocol, task_archive as archive  # noqa: PLC0415,E401
    from task_envelope import attested_task_headers  # noqa: PLC0415
    task_id = archive.task_id_from_filename(path.name)
    if task_id is None or not path.name.startswith("task-"):
        return None, None
    tasks_dir = path.parent.parent / "tasks"
    found = archive.find_task_file(tasks_dir, task_id) or protocol.find_archived_task(tasks_dir, task_id)
    if found is None:
        return task_id, None
    return task_id, attested_task_headers(found.read_text(encoding="utf-8"), workspace).headers


def _owner_dm(h: dict) -> bool:
    if (h.get("access_tier") or "owner").strip().casefold() != "owner":
        return False
    if (h.get("channel_kind") or "").strip().casefold() != "dm":
        return False
    if (h.get("source") or "").strip().casefold() == "cron":
        return False
    if (h.get("mentions_you") or "").strip().casefold() == "false":
        return False
    return not any((h.get(k) or "").strip() for k in EXEMPT_HEADERS)


def _config(key: str) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, manifest=MANIFEST)


def _enabled() -> bool:
    import skill_config  # noqa: PLC0415
    return skill_config.enabled("OWNER_ASK_GATE", MANIFEST)


def _skipped(text: str) -> bool:
    if text.lstrip().startswith("[deduped:"):
        return True
    import result_markers  # noqa: PLC0415
    return any(a.kind == "skip" for a in result_markers.parse_markers(text).actions)


def _proactive_to_owner(name: str, text: str) -> bool:
    """True for a proactive result with no destination tag, task, redirect or thread: the owner's DM."""
    import proactive_routing as routing  # noqa: PLC0415
    import result_markers  # noqa: PLC0415
    if routing.about_task(name) or routing.proactive_destination(name):
        return False
    return not any(a.kind in ("redirect", "thread", "thread-invalid", "thread-foreign")
                   for a in result_markers.parse_markers(text).actions)


def _note_open_cards(headers: dict, workspace: Path) -> None:
    """Name the sender's cards the owner may just have answered, each with the command that closes it: after the task
    of a press, its own card; after a message, those asked, or pressed, before it."""
    import pending_questions_reader as reader  # noqa: PLC0415
    try:
        wrote = datetime.fromisoformat(headers["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return
    cards = reader.open_cards(workspace)
    if headers.get("hitl_click") == "true":
        cards = [c for c in cards if c["pressed_at"] and c["event_id"] == headers.get("reply_to_event")]
    else:
        cards = [c for c in cards if max(c["asked_at"], c["pressed_at"] or 0) < wrote]
    for c in cards[-NOTED_CARDS:]:
        asks, ends = (("The owner pressed it. Have you acted on it (leave it if its task is still to come)?",
                        "ack {} --acted") if c["pressed_at"] else
                      ("Did the owner just answer it in words?", "resolve {} --answered --how chat"))
        _note(f"your card is still open: {c['question'][:80]!r}. {asks} Then: "
              f"python3 src/pending_questions_reader.py {ends.format(c['ask_id'])}")


def check(path, text: str, workspace: Optional[Path] = None) -> Tuple[str, str]:
    """(refusal or "", the body to publish). The note on open cards needs no switch: it refuses nothing."""
    refusal, body = _declared(path, text, workspace)
    if not refusal:
        try:
            ws = _workspace(workspace)
            _, headers = _task_headers(Path(path), ws)
            press = (headers or {}).get("hitl_click") == "true"
            if headers and _owner_dm({**headers, "hitl_click": ""}) and (press or not _skipped(text)):
                _note_open_cards(headers, ws)
        except Exception:  # noqa: BLE001 — a reminder never holds a result
            pass
    return refusal, body


def _declared(path, text: str, workspace: Optional[Path]) -> Tuple[str, str]:
    """`check` for the `owner-ask:` line alone, when its switch is on."""
    path = Path(path)
    stripped = VALID.sub("", text)
    try:
        if not _enabled() or _skipped(text):
            return "", stripped
        if path.name.startswith("proactive-"):
            task_id = path.stem
            if not _proactive_to_owner(path.name, text):
                return "", stripped
        else:
            task_id, headers = _task_headers(path, _workspace(workspace))
            if headers is None or not _owner_dm(headers):
                return "", stripped
        accepted = set(_config("OWNER_ASK_ACCEPTED").split())
    except Exception as exc:  # noqa: BLE001 — an unreadable task must not hold a result
        _note(f"task unreadable ({type(exc).__name__}: {exc}); not checked")
        return "", stripped
    values = VALID.findall(text)
    if len(LINE.findall(text)) != len(values):
        return f"{task_id}: a malformed `owner-ask:` line; use {FORMS}", text
    if len(values) != 1:
        found = "no `owner-ask:` line" if not values else "more than one `owner-ask:` line"
        return (f"{task_id} answers the owner with {found}, so it is not clear whether it asks the owner "
                f"to do anything; {FIX}, then add {FORMS}"), text
    kind = values[0].split(None, 1)[0]
    if kind not in accepted:
        return f"{task_id}: `owner-ask: {kind}` is not accepted here (accepted: {' '.join(sorted(accepted))})", text
    if kind == "none-possible":
        _note(f"{task_id}: no card or link possible: {values[0].split(None, 1)[1]}")
    return "", stripped
