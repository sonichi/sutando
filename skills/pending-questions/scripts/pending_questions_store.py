"""Where an owner pending question is kept: one Question, one store, one outbox.

RoomDbStore keeps the "Pending questions" database through an injected DbClient;
it owns the schema, the row page and the ask-id-to-row map, and never names or
locates the capability behind the client — the adapter injects that, and
ScriptDbClient runs whatever script the adapter hands it. Rows carry their Host;
a host reads and writes only its own rows. Code never writes Status (the owner's
cell): its own marks live in the Recovery and Closed cells, and `effective_status`
lets the owner's terminal Status win over any of them. A row key is injective in
the ask id (`row_id`), and `complete` confirms the row by its Ask id cell, so no
other question's row can stand in for one.

Outbox extends the sibling hold (pending_questions_outbox.py: the record, its path
safety, the close records) with the replay: `flush` re-inserts each held question
through the normal add_row path (which resumes a row left incomplete) and deletes
the entry only once that exact ask id's row is confirmed complete AND the store-history
marker is committed — the local evidence is released after the durable fact, never
before; `replay_closes` applies the local close records, keeping any whose row the
store cannot confirm closed and complete. `reconcile_pending` is the explicit pass:
flush, closes, stale marks, then the one transitional ingest of the legacy file; any
row it lands or observes marks the store as used.
"""
from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager, nullcontext
import json
import re
import select
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Protocol

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
HERE = Path(__file__).resolve().parent
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import pending_questions_ledger as ledger
from pending_questions_outbox import Outbox as HeldRecords
from pending_questions_outbox import held_items, mark_store_used, one_line_title, waiting_item  # noqa: F401 — re-exported
from result_markers import neutralize_markers

STATUSES = ("Open", "Answered", "Resolved")
TERMINAL = ("Answered", "Resolved")
# A row born but not finished carries "incomplete@<host>" in Recovery until its body lands.
INCOMPLETE = "incomplete"
OPEN_RAW = [None, "open"]
PRIORITIES = ("High", "Medium", "Low")
APPROVE = "Approve"
# Bold field tokens the readers of a body act on, wherever they occur.
LEDGER_FIELD_RE = re.compile(
    r"\*\*(?=(?:Status|Options|Asked|Question|Sent|Ask id):\*\*)", re.IGNORECASE)
# An ask id a row key may carry verbatim; anything else is keyed by its full digest.
ANSWER_MAX = 400
ROW_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


class StoreError(Exception):
    """A store declining or failing to write; the message is the reason."""


class RateLimited(StoreError):
    """The room refused for too many requests, or a recent refusal is still being waited out."""


class GuardFailed(StoreError):
    """A guarded write whose preconditions (Host, Status) did not hold; nothing was written."""

    def __init__(self, ask_id: str, current: dict):
        shown = ", ".join(f"{k}={v}" for k, v in sorted(current.items())) or "no such row"
        super().__init__(f"{ask_id}: left as is ({shown})")
        self.current = current


_BODY_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


def safe_body(text: str) -> str:
    """Text as a row body may hold it: newlines and tabs kept, every other control character and
    lone surrogate replaced with U+FFFD. Nothing else changes, so custom content survives."""
    return _BODY_UNSAFE.sub("�", text)


def neutralize(text: str) -> str:
    """Owner-facing text made inert: result markers, ledger field tokens, comment openers."""
    return LEDGER_FIELD_RE.sub("** ", neutralize_markers(text or "")).replace("<!--", "<! --")


def ordered_options(default_action: Optional[str], options) -> list:
    """(label, consequence) pairs with Approve first; Approve carries the default.

    An option named like the default is the same choice as Approve: it lends Approve its
    consequence and is not shown again."""
    opts = [(str(a).strip(), str(b).strip()) for a, b in options or () if str(a).strip()]
    default = (default_action or "").strip().lower()
    same = [o for o in opts if o[0].lower() == APPROVE.lower() or (default and o[0].lower() == default)]
    rest = [o for o in opts if o not in same]
    approve = [o for o in same if o[0].lower() == APPROVE.lower()] or same
    if approve:
        lead = (APPROVE, approve[0][1] or (default_action or "").strip())
    else:
        lead = (APPROVE, (default_action or "").strip() or "yes, go ahead")
    if not rest:
        rest = [("Decline", "no; leave it as it is")]
    return [lead] + rest


@dataclass
class Question:
    ask_id: str
    question: str
    context: Optional[str] = None
    asked_at: float = 0.0
    default_action: Optional[str] = None
    reason: Optional[str] = None
    options: tuple = ()
    priority: str = "Medium"
    asked_by: Optional[str] = None

    def to_dict(self) -> dict:
        return {**asdict(self), "options": [list(o) for o in self.options]}

    @classmethod
    def from_dict(cls, d: dict) -> "Question":
        return cls(str(d["ask_id"]), str(d["question"]), d.get("context"), float(d.get("asked_at") or 0),
                   d.get("default_action"), d.get("reason"),
                   tuple(tuple(o) for o in d.get("options") or ()), d.get("priority") or "Medium",
                   d.get("asked_by") or None)


# ---- the room database ---------------------------------------------------------

def _opt(ident: str, name: str, color: str, group: Optional[str] = None) -> dict:
    return {"id": ident, "name": name, "color": color, **({"group": group} if group else {})}


DB_SCHEMA = {
    "id": "pendingq",
    "name": "Pending questions",
    "props": [
        {"id": "name", "name": "Name", "type": "title"},
        {"id": "status", "name": "Status", "type": "status",
         "options": [_opt("open", "Open", "red", "todo"), _opt("answered", "Answered", "blue", "doing"),
                     _opt("resolved", "Resolved", "green", "done")]},
        {"id": "priority", "name": "Priority", "type": "select",
         "options": [_opt("high", "High", "red"), _opt("medium", "Medium", "yellow"),
                     _opt("low", "Low", "gray")]},
        {"id": "ask_id", "name": "Ask id", "type": "text"},
        {"id": "host", "name": "Host", "type": "text"},
        {"id": "asked_by", "name": "Asked by", "type": "text"},
        {"id": "recovery", "name": "Recovery", "type": "text"},
        {"id": "closed", "name": "Closed", "type": "text"},
        {"id": "answer", "name": "Answer", "type": "text"},
    ],
    "views": [
        {"id": "board", "name": "Board", "layout": "board", "groupBy": "status",
         "hidden": ["ask_id", "host", "recovery", "closed", "answer"],
         "filter": [{"prop": "recovery", "op": "empty"}, {"prop": "closed", "op": "empty"}]},
        {"id": "table", "name": "Table", "layout": "table", "hidden": ["host", "recovery", "closed", "answer"],
         "filter": [{"prop": "recovery", "op": "empty"}, {"prop": "closed", "op": "empty"}]},
    ],
}


def row_id(ask_id: str) -> str:
    """Injective: a key-safe id verbatim under `q-`, any other under `qh-` by its full sha256,
    so two distinct ask ids never share a row."""
    if ROW_SAFE_RE.match(ask_id):
        return "q-" + ask_id
    return "qh-" + hashlib.sha256(ask_id.encode("utf-8", "surrogatepass")).hexdigest()


def host_suffix(host: str) -> str:
    """What a host's row key carries after `~`, so two hosts' rows for one ask are two rows."""
    return hashlib.sha256(host.encode()).hexdigest()[:12]


def _page_text(text: str) -> str:
    """Neutralized, with no line able to open a page heading of its own."""
    return "\n".join("\\" + ln if ln.lstrip().startswith("#") else ln
                     for ln in neutralize(text).strip().splitlines())


def row_body(request: str, default_action: Optional[str], reason: Optional[str], options,
             sent_line: str) -> str:
    """The row page: Request, the proposed default with its reason, the options
    with Approve first, then the delivery record the reminder reads."""
    default = _page_text(default_action or "") or "None proposed — your call."
    if reason and reason.strip():
        default += " — " + _page_text(reason)
    opts = "\n".join(f"**{_page_text(a)}** -> {_page_text(b)}"
                     for a, b in ordered_options(default_action, options))
    return (f"# Request\n\n{_page_text(request)}\n\n# Proposed default action\n\n{default}\n\n"
            f"{opts}\n\n# Delivery\n\n{sent_line}\n")


def question_body(q: Question, sent_line: str) -> str:
    request = q.question.strip()
    if q.context and q.context.strip():
        request += "\n\n" + q.context.strip()
    return row_body(request, q.default_action, q.reason, q.options, sent_line)


class DbClient(Protocol):
    """Rows of one database, by the DATABASE.md shapes; every call ensures the
    database from `schema` first. Failures raise StoreError."""
    def add_row(self, schema: dict, row: str, cells: dict, body: str) -> dict: ...
    def row(self, schema: dict, row: str) -> Optional[dict]: ...
    def rows(self, schema: dict) -> list: ...
    def set_cells(self, schema: dict, row: str, cells: dict) -> None: ...
    def set_body(self, schema: dict, row: str, body: str) -> None: ...
    def guarded(self, schema: dict, row: str, cells: dict, expect: dict) -> dict: ...


RATE_LIMITED_RE = re.compile(r"\b(?:http|status(?: code)?|code)\W{0,3}429\b|\b429 too many|too many requests", re.I)
RETRY_AFTER_RE = re.compile(r"retry-after\W{0,4}(\d+)", re.I)
BACKOFF_BASE_S, BACKOFF_MAX_S = 300.0, 3600.0


class ScriptDbClient:
    """A DbClient that runs an injected script: one JSON request on stdin, one JSON reply on
    stdout, bounded by `timeout`; anything else is a StoreError. Inside `operation()`, with a
    `session_argv`, one process holds one connection for every request. A rate-limit refusal
    is remembered in `backoff_path`; no request is sent until its wait has passed."""

    def __init__(self, argv: list, timeout: float = 90.0, session_argv: Optional[list] = None,
                 backoff_path: Optional[Path] = None):
        self.argv, self.timeout = list(argv), timeout
        self.session_argv = list(session_argv) if session_argv else None
        self.backoff_path = Path(backoff_path) if backoff_path else None
        self._deadline = None
        self._proc = None
        self._wanted = False
        self._shut = False

    def shut(self) -> None:
        """No request starts after this; one in flight ends with its session."""
        self._shut = True

    @contextmanager
    def operation(self):
        previous = self._deadline
        deadline = time.monotonic() + self.timeout
        self._deadline = min(previous, deadline) if previous is not None else deadline
        opened = self._wanted is False and self.session_argv is not None
        if opened:
            self._wanted = True
        try:
            yield
        finally:
            self._deadline = previous
            if opened:
                self._wanted = False
                self._end_session()

    def writes_open(self) -> bool:
        """False once two thirds of the operation's time is used: what was written still has to be confirmed."""
        return self._deadline is None or self._deadline - time.monotonic() > self.timeout / 3

    def end_session(self):
        """Close the connection the writes went over; the next request opens a new one."""
        self._end_session()

    def _end_session(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
            proc.wait(10)
            proc.stdout.close()
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()

    def remaining_timeout(self):
        if self._shut:
            raise StoreError("room database: this client is closed")
        timeout = self.timeout
        if self._deadline is not None:
            timeout = min(timeout, self._deadline - time.monotonic())
            if timeout <= 0:
                raise StoreError("room database: operation deadline exceeded")
        return timeout

    def _backoff(self) -> dict:
        try:
            rec = json.loads(self.backoff_path.read_text()) if self.backoff_path else {}
            return rec if isinstance(rec, dict) else {}
        except (OSError, ValueError):
            return {}

    def _backed_off(self) -> bool:
        return float(self._backoff().get("until") or 0) > time.time()

    def _note_rate_limit(self, text: str) -> None:
        if not self.backoff_path:
            return
        n = int(self._backoff().get("n") or 0)
        sent = RETRY_AFTER_RE.search(text)
        wait = max(min(BACKOFF_BASE_S * 2 ** n, BACKOFF_MAX_S), float(sent.group(1)) if sent else 0.0)
        try:
            self.backoff_path.parent.mkdir(parents=True, exist_ok=True)
            self.backoff_path.write_text(json.dumps({"until": time.time() + wait, "n": n + 1}))
        except OSError:
            pass

    def _exchange(self, req: dict, timeout: float):
        """(reply, returncode, stderr) of one request, through the session when one is open."""
        if self._proc is None and self._wanted:
            try:
                self._proc = subprocess.Popen(self.session_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL, text=True)
            except OSError:
                self._wanted = False
        if self._proc is not None:
            proc = self._proc
            try:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                if not select.select([proc.stdout], [], [], timeout)[0]:
                    raise StoreError(f"room database: no reply within {timeout:.2f}s")
                line = proc.stdout.readline()
            except (OSError, StoreError) as e:
                proc.kill()
                proc.wait()
                self._proc = None
                raise (e if isinstance(e, StoreError) else StoreError(f"room database: session lost ({e})")) from None
            if not line:
                self._proc = None
                raise StoreError("room database: the session ended without a reply")
            return line, 0, ""
        try:
            r = subprocess.run(self.argv, input=json.dumps(req), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise StoreError(f"room database: no reply within {timeout:.2f}s") from None
        except OSError as e:
            raise StoreError(f"room database: could not run the adapter ({e})") from None
        return r.stdout, r.returncode, r.stderr

    def _call(self, req: dict):
        if self._backed_off():
            until = time.strftime("%H:%M:%S", time.localtime(float(self._backoff()["until"])))
            raise RateLimited(f"room database: rate limited; not tried again until {until}")
        out, code, err = self._exchange(req, self.remaining_timeout())
        try:
            reply = json.loads(out or "")
        except ValueError:
            reply = None
        if code != 0 or not isinstance(reply, dict) or not reply.get("ok"):
            why = (reply or {}).get("error") if isinstance(reply, dict) else None
            tail = " ".join((err or "").split())[-200:]
            msg = (f"room database: {why or 'adapter exit ' + str(code)}"
                   + (f" ({tail})" if tail and not why else ""))
            if RATE_LIMITED_RE.search(msg):
                self._note_rate_limit(msg)
                raise RateLimited(msg)
            raise StoreError(msg)
        if self.backoff_path and self._backoff():
            self.backoff_path.unlink(missing_ok=True)
        return reply.get("result")

    def add_row(self, schema, row, cells, body):
        return self._call({"op": "add_row", "schema": schema, "row": row, "cells": cells, "body": body})

    def row(self, schema, row):
        return self._call({"op": "row", "schema": schema, "row": row})

    def rows(self, schema):
        return self._call({"op": "rows", "schema": schema}) or []

    def set_cells(self, schema, row, cells):
        self._call({"op": "set_cells", "schema": schema, "row": row, "cells": cells})

    def set_body(self, schema, row, body):
        self._call({"op": "set_body", "schema": schema, "row": row, "body": body})

    def guarded(self, schema, row, cells, expect):
        return self._call({"op": "guarded", "schema": schema, "row": row, "cells": cells, "expect": expect})


def _option_id(prop_id: str, name: str) -> str:
    prop = next(p for p in DB_SCHEMA["props"] if p["id"] == prop_id)
    for o in prop["options"]:
        if o["name"].lower() == (name or "").strip().lower():
            return o["id"]
    raise StoreError(f"{prop['name']} has no option {name!r}; it has: "
                     + ", ".join(o["name"] for o in prop["options"]))


def owner_status(cells: dict) -> Optional[str]:
    names = {o["id"]: o["name"] for o in DB_SCHEMA["props"][1]["options"]}
    status = names.get(cells.get("status"))
    return status if status in TERMINAL else None


def _mark(cells: dict, prop: str) -> Optional[str]:
    """A mark counts only when the row's own Host wrote it ("<value>@<host>"): two hosts that
    both created one row on stale replicas merge to one Host, and the other's mark is ignored."""
    val, _, tag = str(cells.get(prop) or "").partition("@")
    return val if val and (tag or None) == (cells.get("host") or None) else None


# A click claim's close leaves its token in the Recovery cell ("click:<token>@<host>") beside a
# plain Closed mark, so a reader that predates tokens still reads the row as closed.
CLICK_MARK = "click:"


def click_token(cells: dict) -> Optional[str]:
    """The click claim token this row's own host left in Recovery, or None."""
    val = _mark(cells, "recovery") or ""
    return val[len(CLICK_MARK):] or None if val.startswith(CLICK_MARK) else None


def effective_status(cells: dict) -> str:
    """The owner's terminal Status wins; then the row's Closed mark; else Open."""
    closed = _mark(cells, "closed")
    return owner_status(cells) or (closed if closed in TERMINAL else None) or "Open"


def stale_marks(cells: dict) -> list:
    """Code marks the owning host clears: one beside the owner's terminal Status, or one
    another host wrote."""
    return [k for k in ("closed", "recovery") if cells.get(k) and (owner_status(cells) or not _mark(cells, k))]


def answer_cell(answer: str) -> str:
    return " ".join(neutralize(answer).split())[:ANSWER_MAX]


class RoomDbStore:
    """`lock` is a host-local mkdir lock every status transition of this database
    takes. `host` is this host's label: rows carry their origin host, and a host
    reads only its own (None: a single-host store, every row is its own). `link`
    is the database's page in the room, when the adapter knows it."""
    kind = "room-db"

    def __init__(self, client: DbClient, label: str = "the owner's DM room", lock: Optional[Path] = None,
                 host: Optional[str] = None, link: Optional[str] = None):
        self.client, self.label, self.lock = client, label, Path(lock) if lock else None
        self.host, self.link = host, link
        self.last_link: Optional[str] = None
        self._keys: dict = {}

    def operation(self):
        return getattr(self.client, "operation", nullcontext)()

    def _rid(self, ask_id: str) -> str:
        """This host's row for `ask_id`: the existing one it owns, else a new key that carries
        the host, so two hosts' rows for one ask id are two rows, never one shared row."""
        if not self.host:
            return row_id(ask_id)
        if ask_id not in self._keys:
            for r in self.client.rows(DB_SCHEMA) or []:
                c = r.get("cells") or {}
                if c.get("ask_id") and c.get("host") == self.host:
                    self._keys.setdefault(c["ask_id"], r["id"])
        return self._keys.get(ask_id) or f"{row_id(ask_id)}~{host_suffix(self.host)}"

    def where(self, ask_id: str) -> str:
        return f"{DB_SCHEMA['name']} database in {self.label}, row {self._rid(ask_id)}"

    def insert_raw(self, ask_id: str, title: str, body: str, priority: str = "Medium",
                   asked_by: Optional[str] = None) -> dict:
        cells = {"name": one_line_title(title), "status": _option_id("status", "Open"),
                 "priority": _option_id("priority", priority), "ask_id": ask_id}
        if self.host:
            cells["host"] = self.host
        if asked_by:
            cells["asked_by"] = asked_by
        res = self.client.add_row(DB_SCHEMA, self._rid(ask_id), cells, body) or {}
        self.last_link = res.get("link")
        return res

    def insert(self, q: Question, sent_line: str) -> dict:
        return self.insert_raw(q.ask_id, q.question, question_body(q, sent_line), q.priority, q.asked_by)

    def redeliver(self, q: Question, sent_line: str) -> None:
        """Rewrite this row's body with a new delivery record, in one body write under `lock`."""
        rid = self._rid(q.ask_id)
        self._locked(lambda: self.client.set_body(DB_SCHEMA, rid, question_body(q, sent_line)))

    def complete(self, ask_id: str) -> bool:
        """The row is present, carries this exact ask id (and this host), has a body and no
        incomplete mark: the confirmation an outbox entry is deleted on."""
        rid = self._rid(ask_id)
        r = self.client.row(DB_SCHEMA, rid)
        if not r or not (r.get("body") or "").strip():
            return False
        cells = r.get("cells") or {}
        if cells.get("ask_id") != ask_id or not self.owns(cells):
            return False
        if _mark(cells, "recovery") == INCOMPLETE:
            return False
        self._keys[ask_id] = rid
        return True

    def writes_open(self) -> bool:
        return getattr(self.client, "writes_open", lambda: True)()

    def saw_own_rows(self) -> bool:
        """Whether this view showed a row of this host. An empty, stale or wrong store proves nothing about one row."""
        return bool(self._keys)

    def fresh_rows(self) -> list:
        """Every row, read over a new connection: the connection that wrote holds its own copy of
        what it wrote, which proves nothing about the server."""
        end = getattr(self.client, "end_session", None)
        if end:
            end()
        return self.client.rows(DB_SCHEMA) or []

    def unconfirmed(self, rows: list, ask_id: str, closed: bool = False) -> Optional[str]:
        """Why `rows` (from `fresh_rows`) do not show the row complete (and, with `closed`,
        terminal); None when they do."""
        for r in rows:
            cells = r.get("cells") or {}
            if cells.get("ask_id") != ask_id or not self.owns(cells):
                continue
            if not (r.get("body") or "").strip() or _mark(cells, "recovery") == INCOMPLETE:
                return "its row is still incomplete (no body yet); kept until it lands"
            if closed and effective_status(cells) not in TERMINAL:
                return "its row is not closed on a new connection; kept"
            self._keys[ask_id] = r["id"]
            return None
        return "no row for it on a new connection; kept until one is seen"

    def shows_answer(self, rows: list, ask_id: str, answer: str) -> bool:
        """Whether this host's row among `rows` (from `fresh_rows`) has `answer` in its Answer cell."""
        return any(c.get("ask_id") == ask_id and self.owns(c) and c.get("answer") == answer_cell(answer)
                   for c in (r.get("cells") or {} for r in rows))

    def _locked(self, fn):
        remaining = getattr(self.client, "remaining_timeout", None)
        if remaining is not None:
            remaining()
        if self.lock is None:
            raise StoreError("the room database store has no lock; refusing an unserialized write")
        err, result = ledger.under_lock(self.lock, fn)
        if err:
            raise StoreError(err)
        return result

    def _guarded(self, ask_id: str, cells: dict, expect: dict) -> None:
        """Write `cells` only while every `expect` prop holds one of its listed raw values
        (and Host is this host), checked and written in one client call under `lock`."""
        if self.host:
            expect = {"host": [self.host], **expect}
        res = self._locked(lambda: self.client.guarded(DB_SCHEMA, self._rid(ask_id), cells, expect)) or {}
        if not res.get("written"):
            names = {o["id"]: o["name"] for o in DB_SCHEMA["props"][1]["options"]}
            current = {k: names.get(v, v) if k == "status" else v for k, v in (res.get("current") or {}).items()}
            raise GuardFailed(ask_id, {k: v for k, v in current.items() if v is not None})

    def _tag(self, value: str) -> str:
        return f"{value}@{self.host}" if self.host else value

    def close(self, ask_id: str, to: str, require_open: bool = False, token: Optional[str] = None,
              answer: Optional[str] = None) -> None:
        """Record a closure made by code in the Closed cell; Status stays the owner's.
        `require_open`: an owner's terminal Status refuses the close in the same guarded write.
        `token`: the click claim closing it, left in Recovery in the same write (see CLICK_MARK).
        `answer`: what closed it (the pressed option, or how it was closed), in the Answer cell of that write;
        the Closed cell keeps its `Answered@host` shape, which `_mark` and `effective_status` parse."""
        if to not in TERMINAL:
            raise StoreError(f"code only closes a row; {to!r} is not Answered or Resolved")
        expect = {"closed": [None], **({"status": OPEN_RAW} if require_open else {})}
        cells = {"closed": self._tag(to), **({"recovery": self._tag(CLICK_MARK + token)} if token else {})}
        if answer and answer.strip():
            cells["answer"] = answer_cell(answer)
        self._guarded(ask_id, cells, expect)

    def click_token_of(self, ask_id: str) -> Optional[str]:
        r = self.client.row(DB_SCHEMA, self._rid(ask_id))
        return click_token((r or {}).get("cells") or {})

    def clear(self, ask_id: str, props: list) -> None:
        """Remove stale code marks from this host's row; Status is not touched."""
        self._guarded(ask_id, {p: None for p in props}, {})

    def row_key(self, ask_id: str) -> str:
        """This host's row key for `ask_id` (its existing row's, else the key a new row takes)."""
        return self._rid(ask_id)

    def row_by_key(self, key: str) -> Optional[dict]:
        """One row by its key, whichever host owns it; read-only."""
        return self.client.row(DB_SCHEMA, key)

    def status_of(self, ask_id: str) -> Optional[str]:
        r = self.client.row(DB_SCHEMA, self._rid(ask_id))
        return effective_status((r or {}).get("cells") or {}) if r else None

    def entries(self) -> list:
        """This host's rows (every row of a single-host store), each with its effective status."""
        out = []
        for r in self.client.rows(DB_SCHEMA):
            cells = r.get("cells") or {}
            if not cells.get("ask_id") or not self.owns(cells):
                continue
            self._keys.setdefault(cells["ask_id"], r["id"])
            created = r.get("created")
            out.append({"ask_id": cells["ask_id"], "title": cells.get("name") or "",
                        "body": (r.get("body") or "").strip(), "host": cells.get("host") or None,
                        "priority": cells.get("priority") or None, "stale": stale_marks(cells),
                        "incomplete": _mark(cells, "recovery") == INCOMPLETE, "answer": cells.get("answer") or None,
                        "asked_at": created / 1000 if isinstance(created, (int, float)) else None,
                        "status": effective_status(cells), "owner_status": owner_status(cells),
                        "click_token": click_token(cells)})
        return out

    def open_entries(self) -> list:
        return [e for e in self.entries() if e["status"] == "Open" and not e["incomplete"]]

    def owns(self, row: dict) -> bool:
        return self.host is None or row.get("host") == self.host


# ---- the outbox -----------------------------------------------------------------

class Outbox(HeldRecords):
    """Core's held records, typed as Questions and replayed into a store."""

    def __init__(self, workspace):
        super().__init__(workspace)
        self.workspace = Path(workspace)

    def save(self, q: Question, sent_line: str, now: Optional[float] = None,  # type: ignore[override]
             redeliver: bool = False) -> Path:
        return super().save(q.to_dict(), sent_line, now, redeliver)

    def commit_history(self, ask_id: str) -> None:
        """The durable fact a confirmed row proves, committed before any local evidence goes."""
        try:
            mark_store_used(self.workspace, ask_id)
        except OSError as e:
            raise StoreError(f"store history not committed ({type(e).__name__}: {e}); the local record is kept") from None

    def entries(self) -> list:
        out = []
        for e in super().entries():
            try:
                out.append({**e, "question": Question.from_dict(e["question"])})
            except (KeyError, TypeError, ValueError) as ex:
                self._held._skip(e["path"], f"unreadable ({ex})")
        return out

    def flush(self, store) -> tuple:
        """Replay every held question into `store` through add_row (which resumes a row left
        incomplete); once that exact ask id's row is confirmed complete the history marker is
        committed, and only then is the entry deleted — a marker that cannot be written keeps
        the entry. (flushed ids, errors)."""
        flushed, errors, filed = [], [], []
        for e in self.entries():
            q = e["question"]
            if not store.writes_open():
                errors.append(f"stopped filing to leave time to confirm; {q.ask_id} and later wait for the next run")
                break
            try:
                store.insert(q, e["sent"] or f"**Sent:** record not kept; held in the outbox since {e['saved_at']}")
                filed.append(e)
            except RateLimited as ex:  # the rest stay held; the next pass waits
                errors.append(f"{q.ask_id}: {type(ex).__name__}: {ex}; the remaining questions stay held")
                break
            except Exception as ex:  # noqa: BLE001 — one entry's failure leaves the rest to try
                errors.append(f"{q.ask_id}: {type(ex).__name__}: {ex}")
        if not filed:
            return flushed, errors
        try:
            rows = store.fresh_rows()
        except Exception as ex:  # noqa: BLE001 — nothing is confirmed, so nothing is deleted
            return flushed, errors + [f"{e['ask_id']}: {type(ex).__name__}: {ex}" for e in filed]
        for e in filed:
            q = e["question"]
            try:
                why = store.unconfirmed(rows, q.ask_id)
                if why:
                    raise StoreError(why)
                if e.get("redeliver"):
                    store.redeliver(q, e["sent"])  # a row born with an older record takes this one
                self.commit_history(q.ask_id)
                self.delete(q.ask_id)
                flushed.append(q.ask_id)
            except Exception as ex:  # noqa: BLE001
                errors.append(f"{q.ask_id}: {type(ex).__name__}: {ex}")
        return flushed, errors

    def replay_closes(self, store) -> tuple:
        """Apply each local close record to its row. The record goes only once the row is
        closed by this replay or seen closed already AND complete (its body landed), both read over a new connection after the writes: a row
        this store view does not show is ambiguous (empty, stale or the wrong store) and an
        incomplete one is still being filed, so in both cases the record stays and is reported. One that no view ever
        shows is put aside after NO_ROW_TRIES (close_has_no_row). So is an answer for a row that was closed already
        without it: the row stays as it is.
        (closed ids, errors)."""
        closed, errors, written, no_row, shut = [], [], [], [], set()
        held = {e["ask_id"] for e in self.entries()}
        for ask_id, rec in self.closes().items():
            if not store.writes_open():
                errors.append(f"stopped closing to leave time to confirm; {ask_id} and later wait for the next run")
                break
            try:
                try:
                    store.close(ask_id, rec["status"], answer=rec.get("answer") or None)
                except GuardFailed as g:
                    if not g.current:
                        if ask_id not in held:
                            no_row.append(rec)
                        raise StoreError("its held entry has no row yet" if ask_id in held else
                                         "no row for it in this store view; kept until one is seen") from None
                    if effective_status(g.current) not in TERMINAL:
                        raise StoreError(f"its row is not closed ({g})") from None
                    shut.add(ask_id)
                written.append(rec)
            except RateLimited as ex:  # the rest keep their records; the next pass waits
                errors.append(f"close {ask_id}: {type(ex).__name__}: {ex}; the remaining closes are kept")
                break
            except Exception as ex:  # noqa: BLE001
                errors.append(f"close {ask_id}: {type(ex).__name__}: {ex}")
        if store.saw_own_rows():
            for rec in no_row:
                try:
                    aside = self.close_has_no_row(rec)
                except OSError as ex:
                    errors.append(f"close {rec['ask_id']}: not counted: {type(ex).__name__}: {ex}")
                    continue
                if aside:
                    print(f"pending-questions: dropped the close of {rec['ask_id']} ({rec['status']}): the room showed "
                          f"no row of this host for it; kept as closed/dropped/{aside.name}", file=sys.stderr)
        if not written:
            return closed, errors
        try:
            rows = store.fresh_rows()
        except Exception as ex:  # noqa: BLE001 — nothing is confirmed, so every record stays
            return closed, errors + [f"close {i}: {type(ex).__name__}: {ex}" for i in (r["ask_id"] for r in written)]
        for rec in written:
            ask_id, answer = rec["ask_id"], str(rec.get("answer") or "").strip()
            try:
                why = store.unconfirmed(rows, ask_id, closed=True)
                if why:
                    raise StoreError(why)
                self.commit_history(ask_id)
                aside = self.close_applied(rec, keep=bool(
                    ask_id in shut and rec["status"] == "Answered" and answer and not store.shows_answer(rows, ask_id, answer)))
                if aside:
                    print(f"pending-questions: the row of {ask_id} was closed without the answer saved here; "
                          f"kept as closed/dropped/{aside.name}", file=sys.stderr)
                closed.append(ask_id)
            except Exception as ex:  # noqa: BLE001
                errors.append(f"close {ask_id}: {type(ex).__name__}: {ex}")
        return closed, errors


def outbox_items(workspace) -> list:
    """Held questions still open, as waiting items not yet in the room (core's rendering)."""
    return held_items(workspace)


# ---- policy ---------------------------------------------------------------------

@dataclass
class WriteOutcome:
    link: Optional[str] = None
    complete: bool = False            # the row is confirmed present, with its body, not marked
    db_error: Optional[str] = None    # why it is not; the outbox entry stands


def write_question(q: Question, store, sent_line: str) -> WriteOutcome:
    """The room row, born with its delivery record, then confirmed. Failures are reported,
    never raised: the caller's outbox entry already holds the question."""
    out = WriteOutcome()
    if store is None:
        out.db_error = "no room database store"
        return out
    try:
        out.link = (store.insert(q, sent_line) or {}).get("link") or store.link
        out.complete = store.complete(q.ask_id)
        if not out.complete:
            out.db_error = "the row was not confirmed complete"
    except Exception as e:  # noqa: BLE001
        out.db_error = f"{type(e).__name__}: {e}"
    return out


def reconcile_pending(store, workspace, host: Optional[str]) -> dict:
    """The explicit pass with a reachable store: replay the outbox, apply local closes, clear
    stale marks on this host's rows, then the transitional ingest of the legacy file (its
    single call site). A row landed commits the history marker before its local evidence
    goes (flush, replay, ingest); a row merely observed commits it here — the one backfill
    for a workspace whose rows predate the marker, so no read ever has to write."""
    with getattr(store, "operation", nullcontext)():
        ob = Outbox(workspace)
        flushed, errors = ob.flush(store)
        closed, close_errors = ob.replay_closes(store)
        errors += close_errors
        seen = []
        try:
            for r in store.entries():
                seen.append(r["ask_id"])
                if r["stale"]:
                    store.clear(r["ask_id"], r["stale"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"stale marks: {type(e).__name__}: {e}")
        import pending_questions_compat as compat  # noqa: PLC0415 — transitional; see its docstring
        moved, ingest_errors = compat.ingest_legacy_file_entries(workspace, host, store)
        if seen:
            try:
                mark_store_used(workspace, min(seen))
            except OSError as e:
                errors.append(f"store history: {type(e).__name__}: {e}")
        try:
            ob.said_skipped()
        except OSError as e:
            errors.append(f"unreadable files: {type(e).__name__}: {e}")
        return {"flushed": flushed, "closed": closed, "moved": moved, "errors": errors + ingest_errors}
