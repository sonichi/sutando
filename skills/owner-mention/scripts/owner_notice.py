#!/usr/bin/env python3
"""The owner-mention playbook's only writer of its result: dedupes, quotes, publishes.

Every mention is told at once. With --window-min above 0, one notice per room per window: a
mention inside it is kept as pending and goes out with the next notice that is sent, for that room or any other; a
pending line is never sent twice. A message already noted is skipped.

The backend (s.space `owner.mentioned_by_*`) queues both of its shapes in the owner DM, so the
result posts there and carries no redirect. The gateway folds the briefing onto one line
(`task: ...`), so the message is read from the LAST matrix.to link in the body: everything a
sender controls (their name, the room's name, the JSON-quoted excerpt) comes before the
server's own link, and only fixed text after it.

Lines leave state only with a durable result. The lines a notice drains are kept in a
`publishing` record until the publisher returns 0, or 3 (published, sync unconfirmed). Any other
exit marks it `failed`, and
its lines go out with this task's retry or, folded in, with the next notice. A record a crash
left `publishing` is settled, never blindly replayed, through the shared result lifecycle for
its exact task id: a ready result (live or archived) means published, a disposal claim or
delivery pin means the outcome is not known yet and the record is kept as it is, and nothing
means failed. A task whose own result already exists never writes it again. Every line is
made one line with nothing hidden in it, the message opens with `Mention notice:` (what the
owner's client reads as notices), and it is quoted with `result_markers.neutralize_markers`.
When the state cannot be read or written before the publish (a read-only turn) the note is
sent unbatched rather than lost, unless this task's result is already out or its outcome is
unknown; once the publisher has run, a state error is only reported.

Usage:
  owner_notice.py publish --task-file <task> <result path> [--window-min N] [--workspace DIR]
      the one-line note on stdin; prints `sent`, `batched` or `skip: <why>`
  owner_notice.py check
      a room answer on stdin; prints it when the Team result scan passes it, else exit 1
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
import ag2space_links, file_lock, local_task_protocol, result_markers, result_publish, team_result_guard  # noqa: E401,E402
from delivery import disposal, task_dispatch  # noqa: E402

PUBLISHER = REPO / "src" / "result_publish.py"
SKIP_BODY = "[no-send]"
WINDOW_MIN = 0  # a held mention goes out only with a later one, so nothing is held by default
PENDING_MAX = 20
SEEN_MAX = 500
# quote(safe=''): a room id is %21..., an event id %24..., only unreserved chars and %XX.
_LINK_RE = re.compile(r"https://matrix\.to/#/(%21[A-Za-z0-9._~%-]+)/(%24[A-Za-z0-9._~%-]+)")


def is_room_message(task_text: str) -> bool:
    """A room message that mentioned the owner, as against an owner.mentioned_by_* event."""
    headers = local_task_protocol.parse_task_headers(task_text).headers
    return headers.get("owner_mentioned", "").strip().lower() == "true" and not headers.get("event_type", "").startswith("owner.")


def mention_of(task_text: str) -> dict:
    """{room, event}: a room message's headers (its body is the sender's), else the platform's
    own link, the last in the body; None when absent."""
    parsed = local_task_protocol.parse_task_headers(task_text)
    if is_room_message(task_text):
        # The gateway writes source_message_id below `task:`; its declared layout makes that safe.
        headers = local_task_protocol.parse_task_headers_by_layout(task_text).headers
        return {"room": headers.get("channel_id"), "event": headers.get("source_message_id")}
    body = parsed.body
    links = _LINK_RE.findall(body)
    if not links:
        return {"room": None, "event": None}
    return {"room": unquote(links[-1][0]), "event": unquote(links[-1][1])}


def _state_path(workspace: Path) -> Path:
    return workspace / "state" / "owner-mention" / "notices.json"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def decide(state: dict, room: str, event: "str | None", note: str, now: float,
           window_s: float) -> "tuple[str, list[str]]":
    """('skip'|'batched'|'sent', lines to send). Mutates `state`."""
    seen = state.setdefault("seen", [])
    rooms = state.setdefault("rooms", {})
    if event and event in seen:
        return "skip", []
    if event:
        seen.append(event)
        del seen[:-SEEN_MAX]
    entry = rooms.setdefault(room, {"last": 0, "pending": []})
    due = []
    for other, rec in rooms.items():
        if other != room and rec.get("pending") and now - rec.get("last", 0) >= window_s:
            due += rec["pending"]
            rec.update(pending=[], last=now)
    if now - entry.get("last", 0) < window_s:
        entry["pending"] = (entry.get("pending") or []) + [note]
        del entry["pending"][:-PENDING_MAX]
        return ("sent", due) if due else ("batched", [])
    lines = [note] + (entry.get("pending") or []) + due
    entry.update(pending=[], last=now)
    return "sent", lines


# The owner's client reads a message as notices only when it opens with this; every later
# notice in it is an "Also:" line.
MARKER = "Mention notice:"
# Control, zero-width and bidi characters: a quoted name or excerpt never breaks or reorders a line.
_HIDDEN = re.compile("[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2028\u2029\u2066-\u2069]")
_OWN_MARKER = re.compile(r"^\s*mention notice:\s*", re.I)


def clean(note: str) -> str:
    """One line, nothing hidden in it, and no marker of its own: compose() adds that."""
    return _OWN_MARKER.sub("", " ".join(_HIDDEN.sub(" ", note).split()))


_ANY_LINK = re.compile(r"<?https://matrix\.to/\S+")
_ROOM_NAME = re.compile("\u00ab[^\u00bb]*\u00bb")


def stamped(note: str, mention: dict, task_text: str) -> str:
    """The note with its link, and a room message's room name, taken from the task and not from the note."""
    if is_room_message(task_text):
        name = local_task_protocol.parse_task_headers_by_layout(task_text).headers.get("room_name", "")
        name = clean(name).replace("\u00ab", "").replace("\u00bb", "")
        if name:
            quoted = f"\u00ab{name}\u00bb"
            note, found = _ROOM_NAME.subn(lambda _: quoted, note, count=1)
            note = note if found else f"{note} {quoted}"
    if mention["room"] and mention["event"]:
        link = ag2space_links.room_link(mention["room"], mention["event"])
        note = f"{' '.join(_ANY_LINK.sub('', note).split())} {link}"
    return note


def answer_check(answer: str) -> "tuple[str | None, str | None]":
    """(text to post, None), or (None, why) for a room answer the Team result scan holds back."""
    verdict = team_result_guard.classify_result_for_tier(answer, "team", REPO, honor_suppressions=False)
    if verdict.kind == team_result_guard.VERDICT_DELIVER:
        return verdict.body, None
    return None, verdict.reason or "held back"


def compose(lines: list) -> str:
    head, rest = lines[0], lines[1:]
    body = f"{MARKER} {head}"
    if rest:
        body += "\n" + "\n".join(f"Also: {x}" for x in rest)
    return result_markers.neutralize_markers(body.strip()) + "\n"


def published(result: str) -> "bool | None":
    """Whether `result` was published: True for a ready result of its exact task id (live or
    archived), None while a disposal claim or delivery pin holds it, else False."""
    path = Path(result)
    results, stem = path.parent, path.stem
    if task_dispatch.find_ready_result(results, stem) is not None:
        return True
    if disposal.find_claims(results, stem) or os.path.lexists(disposal.pin_path(results, stem)):
        return None
    return False


def publish(result: str, text: str, extra: list) -> int:
    return subprocess.run([sys.executable, str(PUBLISHER), *extra, result], input=text,
                          text=True).returncode


def _workspace(arg: "str | None") -> Path:
    if arg:
        return Path(arg)
    from workspace_default import resolve_workspace
    return resolve_workspace(migrate=False)


def _settle(inflight: dict) -> None:
    """A record left `publishing` by a crash: published, dropped; unknown, kept as it is;
    nothing at all, a definite failure."""
    for key, record in list(inflight.items()):
        if record.get("status") == "publishing":
            outcome = published(record.get("result", ""))
            if outcome:
                del inflight[key]
            elif outcome is False:
                record["status"] = "failed"


def run(task_text: str, note: str, result: str, extra: list, *, workspace: Path, now: float,
        window_s: float, publisher=publish) -> "tuple[str, int]":
    """(verdict, publisher return code). A drained line stays in a `publishing` record until
    the publisher returns 0; a failed one goes out with this task's retry or the next notice."""
    # The publisher may move a task's result to its task's home: look where it will really be.
    result = str(result_publish.worker_published_path(result, workspace=workspace))
    if is_room_message(task_text):
        window_s = 0      # each room message is told at once, as before; none waits for a later one
    m = mention_of(task_text)
    note = stamped(clean(note), m, task_text)
    room, key = m["room"] or "unknown", m["event"] or f"result:{result}"
    path = _state_path(workspace)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(file_lock.locked_file(path.with_suffix(".lock"), create_mode=0o600))
            state = _read(path)
            inflight = state.setdefault("publishing", {})
            _settle(inflight)
            if published(result) is not False:
                # This task's result is already out (a crashed retry): never overwrite it.
                _write(path, state)
                return "skip: already published", 0
            retry = inflight.pop(key, None)
            if retry is not None:
                lines, verdict = retry["lines"], "sent"
            else:
                verdict, lines = decide(state, room, m["event"], note, now, window_s)
            if verdict == "sent":
                for other in [k for k, r in inflight.items() if r.get("status") == "failed"]:
                    lines = lines + inflight.pop(other)["lines"]
                inflight[key] = {"status": "publishing", "result": result, "lines": lines}
            _write(path, state)
        except OSError as e:
            if published(result) is not False:
                print(f"owner_notice: state unwritable ({type(e).__name__}); result kept",
                      file=sys.stderr)
                return "skip: already published", 0
            print(f"owner_notice: state unwritable ({type(e).__name__}); sending unbatched",
                  file=sys.stderr)
            return "sent", publisher(result, compose([note]), extra)
        if verdict != "sent":
            rc = publisher(result, SKIP_BODY + "\n", extra)
            return ("skip: already noted" if verdict == "skip" else "batched"), rc
        rc = publisher(result, compose(lines), extra)
        if rc in (0, result_publish.EXIT_PUBLISHED_UNCONFIRMED):
            del inflight[key]
        else:
            inflight[key]["status"] = "failed"
        try:
            _write(path, state)
        except OSError as e:
            # The record stays `publishing` on disk; the next run settles it from the result.
            print(f"owner_notice: published, state not recorded ({type(e).__name__})",
                  file=sys.stderr)
        return "sent", rc


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--task-file", required=True, type=Path)
    p.add_argument("result")
    p.add_argument("--window-min", type=float, default=WINDOW_MIN)
    p.add_argument("--workspace")
    for flag in ("--title", "--outcome"):
        p.add_argument(flag)
    sub.add_parser("check", help="a room answer on stdin; prints what may be posted")
    args = ap.parse_args(argv)
    note = sys.stdin.read()
    if args.cmd == "check":
        text, why = answer_check(note)
        if text is None:
            print(f"owner_notice: do not post this answer ({why})", file=sys.stderr)
            return 1
        sys.stdout.write(text)
        return 0
    if not note.strip():
        print("owner_notice: empty note on stdin; nothing published", file=sys.stderr)
        return 2
    task_text = args.task_file.read_text(encoding="utf-8", errors="replace")
    extra = [x for flag in ("title", "outcome") if getattr(args, flag)
             for x in (f"--{flag}", getattr(args, flag))]
    verdict, rc = run(task_text, note, args.result, extra, workspace=_workspace(args.workspace),
                      now=time.time(), window_s=args.window_min * 60)
    print(verdict)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
