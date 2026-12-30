#!/usr/bin/env python3
"""A task result's files never go to a room its text is not going to.

The bridge uploads a result's `[file:]` / `[send:]` / `[attach:]` files before it posts
the result, into the room the task came from. A result that redirects with `[channel:]`
has its text sent by the broker to the room the body names, and that is decided only
after the result is accepted, so the bridge cannot follow it there. Such a result
uploads nothing and reports each file in its text.

A reply sent to another room:
  a) [channel: another room] + file   -> no upload; the text keeps its redirect line and
                                         says the file was not sent, by file name only
  b) two files, [thread], [send:]     -> every file reported, none uploaded; a reply
                                         that is only a file still says so
  c) a failed POST, then another pass -> no upload in either, one note per file
  d) a target that is no room id      -> not uploaded either: only the asking room is "here"

Unchanged:
  e) no redirect                      -> uploaded to the asking room, body as before
  f) [channel: the asking room]       -> uploaded to the asking room, redirect line kept
  g) [dm-only], in any room           -> uploaded to the task's room, where the broker
                                         posts an ordinary task's text; `dm_only` is sent
  h) [dm-only] + [channel:]           -> the parser drops the redirect: as g)
  i) no room recorded                 -> "origin room unknown"; under a redirect the note
                                         names the file only, as every note of one does
  j) a Signal task + [channel:]       -> uploaded on the task's own lease
  k) a non-owner result + [channel:]  -> withheld by the result guard: nothing uploaded,
                                         nothing sent to either room

Loads src/remote-gateway-bridge.py in-process against a scratch workspace with a fake
`_req`; never runs the wrapper as a process.
Run: python3 tests/gateway-redirected-result-attachments.test.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "remote-gateway-bridge.py"

AGENT = "@agent:server"
ROOM = "!asked:server"
OTHER = "!other:server"
ROOM_UPLOAD = "/v1/rooms/%21asked%3Aserver/media"
NOT_ATTACHED = "I couldn't attach a file to this message."
SIGNAL = {"v": 1, "cid": "cid-1", "route_attempt": 1,
          "source_root": "$root:server", "source_room": ROOM}


def _load(ws: Path):
    """Load the hyphenated bridge module against a scratch workspace."""
    os.environ["SUTANDO_TEST_WORKSPACE"] = str(ws)
    os.environ["CLAUDE_CONFIG_DIR"] = str(ws / "claude-config")
    os.environ.setdefault("REMOTE_TASK_TOKEN", "test-token-0123456789abcdef")
    os.environ.setdefault("REMOTE_TASK_URL", "https://gw.invalid/relay")
    os.environ["GATEWAY_INSTANCE"] = ""
    sys.path.insert(0, str(REPO / "src"))
    spec = importlib.util.spec_from_file_location("rgb_redirected_attach", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    with patch("workspace_default.resolve_workspace", return_value=ws):
        spec.loader.exec_module(mod)
    mod.WS = ws
    mod.TASKS_DIR = ws / "tasks"
    mod.RESULTS_DIR = ws / "results"
    mod.ARCHIVE_RESULTS_DIR = ws / "results" / "archive"
    mod.INFLIGHT_FILE = ws / "state" / "remote-task-inflight.json"
    mod.TASK_ROOMS_FILE = ws / "state" / "remote-task-rooms.json"
    mod.TASK_MEDIA_FILE = ws / "state" / "remote-task-media.json"
    mod.PENDING_ACK_FILE = ws / "state" / "remote-task-acks.json"
    mod.DEDUP_ALIAS_FILE = ws / "state" / "remote-dedup-alias.json"
    for d in (mod.TASKS_DIR, mod.RESULTS_DIR, ws / "state"):
        d.mkdir(parents=True, exist_ok=True)
    return mod


class RedirectedResultAttachments(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.mod = _load(self.ws)
        self.calls: "list[tuple[str, str, dict | None]]" = []
        self.fail_results = False
        patcher = patch.object(self.mod, "_req", side_effect=self._fake_req)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_req(self, method, path, payload=None, timeout=35):
        self.calls.append((method, path, payload))
        if self.fail_results and path == "/v1/results":
            raise urllib.error.URLError("down")
        return {}

    # -- fixtures ---------------------------------------------------------- #

    def _file(self, suffix: str = ".txt") -> str:
        """A file the owner may send: `/tmp/sutando-*` is allowlisted on every machine."""
        fd, fpath = tempfile.mkstemp(prefix="sutando-redirect-attach-", suffix=suffix, dir="/tmp")
        os.write(fd, b"payload")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(fpath) and os.unlink(fpath))
        self.assertTrue(self.mod.is_path_sendable(fpath), f"expected an allowlisted path: {fpath}")
        return fpath

    def _task(self, tid: str, room: str = ROOM, **extra) -> None:
        """A served task, queued by the gateway's own writer (it records the room)."""
        self.mod._write_task({"id": tid, "task": "please send the report", "source": "ag2space",
                              "channel_id": room, "access_tier": "owner",
                              "user_id": "@owner:server", **extra})

    def _answer(self, tid: str, body: str) -> None:
        (self.mod.RESULTS_DIR / f"{tid}.txt").write_text(body, encoding="utf-8")
        self.mod._post_ready_results({tid})

    def _uploads(self) -> "list[str]":
        return [path for _method, path, _payload in self.calls if path.endswith("/media")]

    def _posted(self) -> "list[dict]":
        return [payload for _method, path, payload in self.calls if path == "/v1/results"]

    def _one_post(self) -> dict:
        posted = self._posted()
        self.assertEqual(len(posted), 1, f"exactly one result POST, got {posted}")
        return posted[0]

    # -- a reply sent to another room -------------------------------------- #

    def test_a_redirected_reply_uploads_no_file_to_the_asking_room(self):
        fpath = self._file()
        self._task("task-redirect")
        self._answer("task-redirect", f"[channel: {OTHER}]\nhere is the report [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [],
                         "a redirected reply uploads no file to the asking room")
        body = self._one_post()["body"]
        self.assertEqual(
            body,
            f"[channel: {OTHER}]\nhere is the report\n"
            f"{NOT_ATTACHED}",
            "the text still goes where it was sent, and says its file did not")
        self.assertNotIn(os.path.dirname(fpath), body,
                         "the note travels to another room: it names the file, never its folder")

    def test_every_file_of_a_redirected_reply_is_reported(self):
        first, second = self._file(), self._file(".csv")
        self._task("task-redirect-two")
        self._answer("task-redirect-two",
                     f"[channel: {OTHER}]\n[thread]\ntwo files [send: {first}] [attach: {second}]\n")
        self.assertEqual(self._uploads(), [], "none of a redirected reply's files is uploaded")
        post = self._one_post()
        self.assertEqual(
            post["body"],
            f"[channel: {OTHER}]\ntwo files\n"
            f"{NOT_ATTACHED}\n"
            f"{NOT_ATTACHED}")
        self.assertNotIn("thread", post, "a redirected reply asks for no thread in the asking room")

    def test_a_redirected_reply_that_is_only_a_file_still_says_so(self):
        fpath = self._file()
        self._task("task-redirect-bare")
        self._answer("task-redirect-bare", f"[channel: {OTHER}]\n[file: {fpath}]\n")
        self.assertEqual(self._uploads(), [])
        self.assertEqual(
            self._one_post()["body"],
            f"[channel: {OTHER}]\n\n{NOT_ATTACHED}")

    def test_a_failed_post_and_the_pass_after_it_upload_nothing(self):
        fpath = self._file()
        self._task("task-redirect-retry")
        self.fail_results = True
        self._answer("task-redirect-retry", f"[channel: {OTHER}]\nlater [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [], "the failed pass uploaded nothing")
        self.assertEqual(self._one_post()["body"].count(NOT_ATTACHED), 1)
        self.assertTrue((self.mod.RESULTS_DIR / "task-redirect-retry.txt").exists(),
                        "a failed POST keeps the result for the next pass")
        self.fail_results = False
        self.mod._post_ready_results({"task-redirect-retry"})
        self.assertEqual(self._uploads(), [], "the next pass uploads nothing either")

    def test_a_redirect_that_names_no_room_id_keeps_the_file_back_too(self):
        # The bridge cannot tell which targets the broker follows: only the asking room is "here".
        fpath = self._file()
        self._task("task-redirect-foreign")
        self._answer("task-redirect-foreign", f"[channel: 1234567890]\nfor elsewhere [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [])
        self.assertIn(NOT_ATTACHED,
                      self._one_post()["body"])

    # -- unchanged --------------------------------------------------------- #

    def test_a_reply_in_the_asking_room_uploads_there(self):
        fpath = self._file()
        self._task("task-plain")
        self._answer("task-plain", f"here is the report [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [ROOM_UPLOAD])
        upload = next(p for _m, path, p in self.calls if path == ROOM_UPLOAD)
        self.assertEqual(sorted(upload), ["content_b64", "filename"], "the upload request is unchanged")
        self.assertEqual(upload["filename"], os.path.basename(fpath))
        post = self._one_post()
        self.assertEqual(post["body"], "here is the report")
        self.assertIs(post["dm_only"], False)

    def test_a_redirect_that_names_the_asking_room_uploads_there(self):
        fpath = self._file()
        self._task("task-same-room")
        self._answer("task-same-room", f"[channel: {ROOM}]\nhere is the report [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [ROOM_UPLOAD])
        self.assertEqual(self._one_post()["body"], f"[channel: {ROOM}]\nhere is the report")

    def test_a_private_reply_uploads_to_the_room_its_text_is_posted_in(self):
        # The broker reads `dm_only` only for a voice ask it posts itself, which carries no
        # room; an ordinary task's text is posted in the task's room, the owner's DM or not.
        for n, room in enumerate(("!dm:server", ROOM)):
            with self.subTest(room=room):
                self.calls.clear()
                fpath = self._file()
                self._task(f"task-private-{n}", room=room)
                self._answer(f"task-private-{n}", f"[dm-only]\nfor you [file: {fpath}]\n")
                safe = self.mod.urllib.parse.quote(room, safe="")
                self.assertEqual(self._uploads(), [f"/v1/rooms/{safe}/media"])
                post = self._one_post()
                self.assertEqual(post["body"], "for you")
                self.assertIs(post["dm_only"], True)

    def test_a_private_reply_never_redirects_so_its_file_stays_with_it(self):
        fpath = self._file()
        self._task("task-private-redirect")
        self._answer("task-private-redirect",
                     f"[channel: {OTHER}]\n[dm-only]\nfor you [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [ROOM_UPLOAD])
        post = self._one_post()
        self.assertEqual(post["body"], "for you", "the parser drops a private reply's redirect")
        self.assertIs(post["dm_only"], True)

    def test_a_task_with_no_room_is_reported_as_before(self):
        # A voice ask the broker posts itself is served without a room: nothing can be uploaded.
        for n, lead in enumerate(("", "[dm-only]\n")):
            with self.subTest(lead=lead):
                self.calls.clear()
                fpath = self._file()
                self._task(f"task-roomless-{n}", room="")
                self._answer(f"task-roomless-{n}", f"{lead}the report [file: {fpath}]\n")
                self.assertEqual(self._uploads(), [])
                self.assertIn(NOT_ATTACHED,
                              self._one_post()["body"])

    def test_a_redirected_reply_with_no_recorded_room_names_no_local_path(self):
        # No origin to compare the redirect with: the note still travels with the redirect.
        fpath = self._file()
        self._task("task-roomless-redirect", room="")
        self._answer("task-roomless-redirect",
                     f"[channel: {OTHER}]\nthe report [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [])
        body = self._one_post()["body"]
        self.assertEqual(
            body,
            f"[channel: {OTHER}]\nthe report\n"
            f"{NOT_ATTACHED}")
        self.assertNotIn(fpath, body, "the redirected text carries no local path")

    def test_the_name_of_a_file_is_for_the_owner_in_their_own_dm(self):
        fpath = self._file()
        name = os.path.basename(fpath)
        for n, (room, owner_dm, body, tier, want) in enumerate((
                ("!dm:server", "!dm:server", "the report", "owner", f"I couldn't attach {name}: it is too big."),
                (ROOM, "!dm:server", "the report", "owner", NOT_ATTACHED),
                ("!theirs:server", "!dm:server", "the report", "team", NOT_ATTACHED),
                ("!theirs:server", "!dm:server", "the report", "guest", NOT_ATTACHED),
                ("!dm:server", "", "the report", "owner", NOT_ATTACHED),
                ("!dm:server", "!dm:server", f"[channel: {OTHER}]\nthe report", "owner", NOT_ATTACHED))):
            with self.subTest(room=room, owner_dm=owner_dm, body=body, tier=tier):
                self.calls.clear()
                self._task(f"task-name-{n}", room=room)
                with patch.dict(self.mod._ROUTING, {"owner_dm": owner_dm}), \
                        patch.object(self.mod, "_guarded_result_body", lambda _t, text, **_k: (text, None)), \
                        patch.object(self.mod, "_owner_dm_send_hold", lambda _room: None), \
                        patch.object(self.mod, "_upload_attachment", return_value=(False, "HTTP 413")):
                    self._answer(f"task-name-{n}", f"{body} [file: {fpath}]\n")
                said = self._one_post()["body"]
                self.assertTrue(said.endswith(want), said)
                self.assertEqual(name in said, want is not NOT_ATTACHED)

    def test_somebody_joined_since_the_chat_was_last_read_no_name_is_shown(self):
        fpath = self._file()
        self._task("task-joined", room="!dm:server")
        asked = []
        with patch.dict(self.mod._ROUTING, {"owner_dm": "!dm:server"}), \
                patch.object(self.mod, "_guarded_result_body", lambda _t, text, **_k: (text, None)), \
                patch.object(self.mod, "_owner_dm_send_hold", lambda room: asked.append(room) or "has members besides the agent and its owner"), \
                patch.object(self.mod, "_upload_attachment", return_value=(False, "HTTP 413")):
            self._answer("task-joined", f"the report [file: {fpath}]\n")
        said = self._one_post()["body"]
        self.assertEqual((asked, NOT_ATTACHED in said, os.path.basename(fpath) in said), (["!dm:server"], True, False))

    def test_a_signal_file_that_is_refused_under_a_redirect_names_no_local_path(self):
        fpath = self._file()
        self._task("task-signal-refused", signal=dict(SIGNAL), thread_root="$root:server",
                   source_room_id=ROOM)
        with patch.object(self.mod, "_upload_task_attachment",
                          return_value=("note", "refused by the server")):
            self._answer("task-signal-refused",
                         f"[channel: {OTHER}]\nthe findings [file: {fpath}]\n")
        body = self._one_post()["body"]
        self.assertIn(
            f"{NOT_ATTACHED}", body)
        self.assertNotIn(fpath, body, "the redirected text carries no local path")

    def test_a_refused_file_with_no_redirect_is_named_without_its_path(self):
        fpath = self._file()
        self._task("task-refused-here")
        with patch.object(self.mod, "_upload_attachment", return_value=(False, "HTTP 413")):
            self._answer("task-refused-here", f"the report [file: {fpath}]\n")
        self.assertIn(NOT_ATTACHED, self._one_post()["body"])

    def test_a_signal_task_uploads_on_its_own_lease_whatever_the_body_names(self):
        fpath = self._file()
        self._task("task-signal", signal=dict(SIGNAL), thread_root="$root:server",
                   source_room_id=ROOM)
        self._answer("task-signal", f"[channel: {OTHER}]\nthe findings [file: {fpath}]\n")
        self.assertEqual(self._uploads(), ["/v1/tasks/task-signal/media"])
        self.assertEqual(self._one_post()["body"], f"[channel: {OTHER}]\nthe findings")

    def test_a_non_owner_redirect_is_withheld_before_any_upload(self):
        mod = self.mod
        mod.LOCAL_TIER = "team"
        mod._load_tier_map = lambda: {}
        mod._reenroll_identity = lambda: AGENT
        mod._route_withheld_review = lambda _artifact: True
        fpath = self._file()
        self._task("task-team", access_tier="team", user_id="@member:server")
        self._answer("task-team", f"[channel: {OTHER}]\nthe report [file: {fpath}]\n")
        self.assertEqual(self._uploads(), [])
        post = self._one_post()
        self.assertIs(post.get("no_send"), True, "the room gets nothing; the owner reviews it privately")
        for part in ("[channel:", "the report", os.path.basename(fpath)):
            self.assertNotIn(part, post["body"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
