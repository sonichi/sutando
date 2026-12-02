#!/usr/bin/env python3
"""A file attached to a reply is uploaded into the thread the reply text goes in.

Uploads go out before the result, so the room-scoped upload names the root the
broker will thread the answer under (`thread_root`); nothing else changes.

Task results:
  a) ask inside a thread                 -> every upload carries the task's thread_root
  b) top-level ask + [thread]            -> the upload carries the asking message, result "thread": "ask"
     an edited ask + [thread]            -> the same id the broker roots the reply on; it resolves the edit
  c) top-level ask, no marker            -> the upload body is exactly today's: filename + content_b64
  d) [channel:] redirect                 -> no thread_root: the answer leaves the asking room
  e) fields below task: in a task-last file are body -> never a root
  f) a malformed thread_root             -> top level, never re-rooted at the message inside the thread
  g) the ask's thread is in another room -> top level
  h) a task file a pool core claimed     -> its thread_root is still read
  i) a gateway that predates the field   -> the file still counts as sent (top level), and it is logged
  j) a gateway that refuses the root     -> one attempt, reported in-band, never re-sent without the root

Proactive messages:
  k) [thread: $root] + [file:]           -> the upload carries the root the text was posted under
  l) no thread                           -> the upload body is exactly today's
  m) a message about a task              -> the upload carries that task's thread
  n) [dm-only] + [channel:] + [thread:]  -> owner DM, top level: no root on the upload
  o) a refused root                      -> logged as not sent, one attempt
  p) an item stored under another thread -> the file goes where the stored text went

Loads src/remote-gateway-bridge.py in-process with an isolated workspace and a
fake `_req`; never runs the wrapper as a process.
Run: python3 tests/gateway-attachment-follows-thread.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from urllib.parse import quote

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
_SRC = REPO / "src" / "remote-gateway-bridge.py"
AGENT = "@agent:example.org"
OWNER_DM = "!dm:example.org"
ROOM = "!taskroom:example.org"
OTHER = "!other:example.org"
ROOT = "$threadroot:example.org"
ASK = "$ask:example.org"
PLAIN_UPLOAD = {"filename", "content_b64"}
FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Harness:
    """One bridge module over its own workspace. `gateway`: "threads" (echoes the root it
    posted under), "old" (ignores the field) or "refuses" (400 for an upload naming a root)."""

    def __init__(self, gateway: str = "threads"):
        self.ws = Path(tempfile.mkdtemp(prefix="gw-attach-thread-ws-"))
        cfg = Path(tempfile.mkdtemp(prefix="gw-attach-thread-cfg-"))
        for d in ("tasks", "results", "state", "logs"):
            (self.ws / d).mkdir()
        os.environ.update({
            "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws),
            "CLAUDE_CONFIG_DIR": str(cfg), "AG2_DEVICE_ENV": "",
            "REMOTE_TASK_URL": "http://127.0.0.1:9", "REMOTE_TASK_TOKEN": "t",
            "REMOTE_PROACTIVE_ROOM": "", "AGENT_MXID": AGENT,
            "DO_NOT_TRACK": "1", "SUTANDO_TELEMETRY": "0"})
        os.environ.pop("GATEWAY_INSTANCE", None)
        name = f"rgb_attach_thread_{time.monotonic_ns()}"
        spec = importlib.util.spec_from_file_location(name, _SRC)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        self.mod = mod
        self.media: list[dict] = []     # every upload attempt's body, in order
        self.media_paths: list[str] = []
        self.results: list[dict] = []
        self.posts: list[dict] = []     # proactive room messages
        self.logs: list[str] = []

        def fake_req(method, path, payload=None, timeout=None, **_kw):
            if path == "/v1/agents":
                return {"agents": [{"id": AGENT, "owner": "@o:example.org",
                                    "owner_dm_room": OWNER_DM}]}
            if path.endswith("/media"):
                self.media.append(json.loads(json.dumps(payload)))
                self.media_paths.append(path)
                asked = (payload or {}).get("thread_root")
                if asked and gateway == "refuses":
                    raise urllib.error.HTTPError(
                        "http://127.0.0.1:9" + path, 400, "invalid thread_root", None, None)
                answer = {"ok": True, "mxc": "mxc://example.org/m", "event_id": "$media"}
                if asked and gateway == "threads":
                    answer["thread_root"] = asked
                return answer
            if path == "/v1/results":
                self.results.append(json.loads(json.dumps(payload)))
                return {"ok": True}
            if path == "/v1/room" and (payload or {}).get("op") == "message":
                self.posts.append(json.loads(json.dumps(payload)))
            return {"ok": True, "event_id": "$evt"}

        mod._req = fake_req
        mod._log = lambda msg, *_a, **_k: self.logs.append(str(msg))
        mod._reenroll_identity = lambda: AGENT
        mod._route_withheld_review = lambda _artifact: True
        mod._ROUTING.update(owner_dm=OWNER_DM, loaded=True, next=time.time() + 3600)
        fd, self.file = tempfile.mkstemp(prefix="sutando-attach-thread-", suffix=".txt", dir="/tmp")
        os.write(fd, b"payload")
        os.close(fd)

    def close(self) -> None:
        if os.path.exists(self.file):
            os.unlink(self.file)

    def task(self, tid: str, *, thread_root: "str | None" = None, layout: str = "mid",
             source_room: str = ROOM, name: "str | None" = None, edit_of: "str | None" = None) -> None:
        """The gateway's own task file: routing fields below `task:` under `task_layout: mid`."""
        lines = [f"id: {tid}", "source: ag2space", f"channel_id: {ROOM}", "access_tier: owner"]
        if layout == "mid":
            lines.append("task_layout: mid")
        if edit_of is not None:
            lines.append(f"edit_of: {edit_of}")
        lines.append("task: please check")
        if thread_root is not None:
            lines += [f"thread_root: {thread_root}", f"source_room_id: {source_room}"]
        lines += [f"source_message_id: {ASK}", "user_id: @u:example.org"]
        (self.mod.TASKS_DIR / (name or f"{tid}.txt")).write_text("\n".join(lines) + "\n",
                                                                 encoding="utf-8")

    def answer(self, tid: str, body: str, **task) -> None:
        self.task(tid, **task)
        self.mod._record_task_room(tid, ROOM)
        (self.mod.RESULTS_DIR / f"{tid}.txt").write_text(body, encoding="utf-8")
        self.mod._post_ready_results({tid})

    def proactive(self, name: str, body: str) -> None:
        (self.ws / "state" / "last-owner-activity.json").write_text(json.dumps(
            {"ts": int(time.time()), "channel": "ag2space", "summary": "t"}))
        (self.mod.RESULTS_DIR / name).write_text(body, encoding="utf-8")
        self.mod._post_proactive()


def run(body: str, gateway: str = "threads", **task) -> Harness:
    h = Harness(gateway)
    try:
        h.answer("task-attach-1", body.format(f=h.file), **task)
    finally:
        h.close()
    return h


def nudge(name: str, body: str, gateway: str = "threads", task: "dict | None" = None) -> Harness:
    h = Harness(gateway)
    try:
        if task is not None:
            h.task(**task)
            # The host's route gate wants a signed task envelope; it has its own suite.
            h.mod.PROACTIVE_ROUTE_GATE = None
        h.proactive(name, body.format(f=h.file))
    finally:
        h.close()
    return h


def main() -> int:
    # a) the ask was inside a thread: the broker answers there, so the files go there
    h = run("here you go [file: {f}]\n", thread_root=ROOT)
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT,
          f"a) the upload carries the task's thread root, got {[m.get('thread_root') for m in h.media]}")
    check(all(quote(ROOM, safe="") in p for p in h.media_paths),
          f"a) uploaded to the task room, got {h.media_paths}")
    p = h.results[0] if h.results else {}
    check(len(h.results) == 1 and "thread" not in p and "thread_root" not in p,
          f"a) the result names no thread: the broker roots it by its own task record, got {p}")
    check("[file:" not in (p.get("body") or "") and "attachment not sent" not in (p.get("body") or ""),
          f"a) markers stripped, nothing reported unsent, got {p.get('body')!r}")
    check(not any("top level" in m for m in h.logs), "a) a threaded upload logs no downgrade")

    h = Harness()
    try:
        second = h.file + ".second.txt"
        Path(second).write_bytes(b"more")
        h.answer("task-attach-2", f"two files [file: {h.file}] [file: {second}]\n", thread_root=ROOT)
    finally:
        h.close()
        os.path.exists(second) and os.unlink(second)
    check([m.get("thread_root") for m in h.media] == [ROOT, ROOT],
          f"a) every file of the reply carries the root, got {[m.get('thread_root') for m in h.media]}")

    # b) a top-level ask whose result opens a thread: rooted on the asking message
    h = run("[thread]\nhere you go [file: {f}]\n")
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ASK,
          f"b) the upload carries the asking message, got {h.media}")
    p = h.results[0] if h.results else {}
    check(p.get("thread") == "ask" and p.get("body") == "here you go",
          f"b) the result still asks for the thread by flag only, got {p}")

    # The ask is an edit and its task records no thread: the bridge names the asking message,
    # exactly the event the broker roots a "thread": "ask" reply on, and the gateway resolves it.
    h = run("[thread]\nhere you go [file: {f}]\n", edit_of="$original:example.org")
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ASK,
          f"b) an edited ask's upload names the asking message, not the message it replaced, got {h.media}")
    check((h.results[0] if h.results else {}).get("thread") == "ask", "b) and its result asks for the thread")

    # c) an unthreaded reply: the request is what it was
    h = run("here you go [file: {f}]\n")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
          f"c) upload body unchanged for an unthreaded reply, got keys {[sorted(m) for m in h.media]}")
    check("thread" not in (h.results[0] if h.results else {"thread": 1}), "c) no thread on the result")

    # d) a redirected answer leaves the asking room, with or without the marker
    for n, lead in enumerate((f"[channel: {OTHER}]\n", f"[channel: {OTHER}]\n[thread]\n")):
        h = run(lead + "moved [file: {f}]\n", thread_root=ROOT)
        check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
              f"d{n}) a redirected answer's upload names no thread, got {h.media}")

    # e) only the gateway's own layout is trusted for fields below task:
    h = run("[thread]\nhere [file: {f}]\n", thread_root=ROOT, layout="last")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
          f"e) fields below task: in a task-last file are body, never a root, got {h.media}")

    # f) a malformed root is dropped, not replaced by the message inside the thread
    h = run("[thread]\nhere [file: {f}]\n", thread_root="not-an-event")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
          f"f) a malformed thread_root uploads at the top level, got {h.media}")

    # g) a root belongs to its own room
    h = run("here [file: {f}]\n", thread_root=ROOT, source_room="!elsewhere:example.org")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
          f"g) a thread in another room is not followed, got {h.media}")

    # h) a claimed task keeps its headers under its pool name
    h = run("here [file: {f}]\n", thread_root=ROOT, name="task-attach-1.claimed-core-1.txt")
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT,
          f"h) a claimed task file's thread root is read, got {h.media}")

    # i) an older gateway ignores the field: today's behaviour, never a failure
    h = run("here you go [file: {f}]\n", gateway="old", thread_root=ROOT)
    p = h.results[0] if h.results else {}
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT,
          f"i) the root is still offered, got {h.media}")
    check(len(h.results) == 1 and p.get("body") == "here you go",
          f"i) the file counts as sent: no in-band note, got {p.get('body')!r}")
    check(any("top level" in m and ROOM in m for m in h.logs),
          f"i) the top-level placement is logged, got {[m for m in h.logs if 'attach' in m]}")
    check(not (h.mod.RESULTS_DIR / "task-attach-1.txt").exists(), "i) the result is delivered and retired")

    # j) a refused root is a failed upload, reported like any other; never retried without it
    h = run("here you go [file: {f}]\n", gateway="refuses", thread_root=ROOT)
    p = h.results[0] if h.results else {}
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT,
          f"j) exactly one attempt, with the root, got {h.media}")
    check("[attachment not sent:" in (p.get("body") or "") and "HTTP 400" in (p.get("body") or ""),
          f"j) the refusal is reported in-band, got {p.get('body')!r}")
    check((p.get("body") or "").startswith("here you go"), f"j) the text is still delivered, got {p.get('body')!r}")

    # k) a proactive message's files follow its [thread:] root
    h = nudge("proactive-1.txt", f"[channel: {ROOM}]\n[thread: {ROOT}]\nstill on it\n" + "[file: {f}]\n")
    p = h.posts[0] if h.posts else {}
    check(len(h.posts) == 1 and p.get("thread_root") == ROOT and p.get("body") == "still on it",
          f"k) the text is posted in the thread, got {h.posts}")
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT and quote(ROOM, safe="") in h.media_paths[0],
          f"k) the upload carries the same root, to the same room, got {h.media}")

    # l) no thread: unchanged
    h = nudge("proactive-1.txt", f"[channel: {ROOM}]\nnew topic\n" + "[file: {f}]\n")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD,
          f"l) upload body unchanged for a top-level message, got {h.media}")

    # m) a message about a task takes that task's thread, and so do its files
    h = nudge("proactive-about-task-1761300000001--1761300000500.txt",
              f"[channel: {ROOM}]\nreceived\n" + "[file: {f}]\n",
              task={"tid": "task-1761300000001", "thread_root": ROOT})
    p = h.posts[0] if h.posts else {}
    check(p.get("thread_root") == ROOT, f"m) the text is in the task's thread, got {h.posts}")
    check(len(h.media) == 1 and h.media[0].get("thread_root") == ROOT,
          f"m) the upload carries the task's thread, got {h.media}")

    # n) a room's root never follows a message kept to the owner DM
    h = nudge("proactive-1.txt", f"[dm-only]\n[channel: {ROOM}]\n[thread: {ROOT}]\nprivate\n" + "[file: {f}]\n")
    p = h.posts[0] if h.posts else {}
    check(p.get("room_id") == OWNER_DM and "thread_root" not in p, f"n) owner DM, top level, got {h.posts}")
    check(len(h.media) == 1 and set(h.media[0]) == PLAIN_UPLOAD and quote(OWNER_DM, safe="") in h.media_paths[0],
          f"n) the upload names no thread, in the DM, got {h.media} {h.media_paths}")

    # o) a refused root on a proactive upload is logged, one attempt
    h = nudge("proactive-1.txt", f"[channel: {ROOM}]\n[thread: {ROOT}]\nupdate\n" + "[file: {f}]\n",
              gateway="refuses")
    check(len(h.posts) == 1 and len(h.media) == 1, f"o) one message, one upload attempt, got {len(h.posts)}, {h.media}")
    check(any("attachment NOT sent" in m and "HTTP 400" in m for m in h.logs),
          f"o) the refusal is logged, got {[m for m in h.logs if 'attach' in m]}")

    # p) the outbox sends what it stored first; the file follows that send, not the file's text now
    h = Harness()
    try:
        item_id = h.mod._proactive_item_id("proactive-1", "update", [h.file])
        stored = {"room_id": ROOM, "body": "update", "thread_root": ROOT, "attachments": [h.file]}
        h.mod._delivery_core("proactive").backend.publish(
            item_id, json.dumps(stored, sort_keys=True).encode("utf-8"))
        h.proactive("proactive-1.txt", f"[channel: {ROOM}]\n[thread: {ASK}]\nupdate\n[file: {h.file}]\n")
    finally:
        h.close()
    check([p.get("thread_root") for p in h.posts] == [ROOT], f"p) the stored thread is the one sent, got {h.posts}")
    check([m.get("thread_root") for m in h.media] == [ROOT],
          f"p) the upload follows the stored thread, got {[m.get('thread_root') for m in h.media]}")

    # q) a stored payload that names no usable thread sends the file to the top level
    for stored in ("not json", "[]", None, '{"thread_root": 5}', '{"thread_root": ""}'):
        check(h.mod._payload_thread_root(stored) is None, f"q) {stored!r} names no thread")
    check(h.mod._payload_thread_root(json.dumps({"thread_root": ROOT})) == ROOT,
          "q) a stored root is the thread")

    print(f"\n{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
