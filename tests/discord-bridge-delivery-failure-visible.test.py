#!/usr/bin/env python3
"""A Discord attachment failure must be visible, audited, and observable.

Regression: ``poll_results`` sent the text portion first, then Discord rejected
an oversized attachment with HTTP 413.  The broad exception handler printed to
the bridge console, archived the task/result, and sent no failure signal.  The
owner saw success-looking text with no attachment and the agent had no signal
to correct it.

Run: python3 tests/discord-bridge-delivery-failure-visible.test.py
"""

from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKSPACE = Path(tempfile.mkdtemp(prefix="sutando-discord-failure-test-"))
os.environ["SUTANDO_WORKSPACE"] = str(WORKSPACE)
os.environ["SUTANDO_TEST_MODE"] = "1"
os.environ["DISCORD_BOT_TOKEN"] = "test-token-not-real"


discord_stub = types.ModuleType("discord")


class _Intents:
    @staticmethod
    def default():
        return types.SimpleNamespace(message_content=False, members=False)


class _Client:
    def __init__(self, *_args, **_kwargs):
        self.user = None
        self.loop = types.SimpleNamespace(create_task=lambda *_a, **_k: None)

    def event(self, fn):
        return fn

    def is_ready(self):
        return True

    def get_channel(self, _channel_id):
        return None


class _DMChannel:
    pass


class _MessageReference:
    def __init__(self, message_id=None, channel_id=None, fail_if_not_exists=True):
        self.message_id = message_id
        self.channel_id = channel_id
        self.fail_if_not_exists = fail_if_not_exists


discord_stub.Intents = _Intents
discord_stub.Client = _Client
discord_stub.DMChannel = _DMChannel
discord_stub.MessageReference = _MessageReference
discord_stub.MessageType = types.SimpleNamespace(default=0, reply=1)
discord_stub.AllowedMentions = type("AllowedMentions", (), {})
discord_stub.File = lambda path: types.SimpleNamespace(path=path)
discord_stub.Object = lambda id: types.SimpleNamespace(id=id)
sys.modules["discord"] = discord_stub


def _load_bridge():
    spec = importlib.util.spec_from_file_location(
        "discord_bridge_delivery_failure_test", REPO / "src" / "discord-bridge.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


class _RejectingDM(_DMChannel):
    def __init__(self):
        self.id = 1526767280925577328
        self.recipient = types.SimpleNamespace(name="owner")
        self.sent_text = []
        self.file_attempts = 0

    async def send(self, content=None, *, reference=None, file=None, **_kwargs):
        if file is not None:
            self.file_attempts += 1
            raise RuntimeError("413 Payload Too Large")
        self.sent_text.append(content)
        return types.SimpleNamespace(id=123)


async def _exercise():
    task_id = "task-1784556770535"
    channel = _RejectingDM()
    attachment = bridge.RESULTS_DIR / "oversized.mp4"
    attachment.parent.mkdir(parents=True, exist_ok=True)
    attachment.write_bytes(b"video")
    bridge.TASKS_DIR.mkdir(parents=True, exist_ok=True)
    (bridge.TASKS_DIR / f"{task_id}.txt").write_text(
        f"id: {task_id}\nsource: discord\naccess_tier: owner\n"
    )
    (bridge.RESULTS_DIR / f"{task_id}.txt").write_text(
        f"Your video is ready.\n[file: {attachment}]\n"
    )
    bridge.pending_replies.clear()
    bridge.pending_replies[task_id] = channel
    bridge.pending_task_tiers.clear()
    bridge.pending_task_tiers[task_id] = "owner"
    bridge.pending_reply_anchors.clear()
    bridge.save_pending_replies = lambda: None
    events = []
    bridge._emit_channel = lambda *args, **kwargs: events.append((args, kwargs))

    try:
        await asyncio.wait_for(bridge.poll_results(), timeout=0.25)
    except asyncio.TimeoutError:
        pass
    return task_id, channel, events


TECHNICAL = ("task-", "tier", "surface", "error", "413", "cut off", "boom", "⚠️", "did not see", "payload")
BIG = "A file with my answer was too big for Discord. Ask me if you want it another way."
PART = "Part of my last message couldn't be sent. I still have the text, so ask me if you want it."


def _plain(words):
    assert not [w for w in TECHNICAL if w in words.lower()], words


def _case_emit_channel_raises():
    """The observability emit is best-effort: if it raises, the log line and the audit row are still there."""
    def _raise(*_a, **_k):
        raise RuntimeError("emit boom")
    bridge._emit_channel = _raise
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        bridge._note_failed_answer(types.SimpleNamespace(id=7), "task-emit-raise", "owner", RuntimeError("orig"))
    assert "delivery failed: task=task-emit-raise tier=owner surface=discord error=orig" in out.getvalue(), out.getvalue()
    assert "\ttask-emit-raise\tfailed\tdiscord" in (WORKSPACE / "state" / "result-audit.log").read_text()
    bridge._emit_channel = lambda *_a, **_k: None


def _failed(task_id, place, tier, fate, user_id="42", asked_in=None, error=None, a_file=True, kind=""):
    answer = bridge.RESULTS_DIR / f"{task_id}.txt"
    answer.write_text("Here it is")
    (bridge.TASKS_DIR / f"{task_id}.txt").write_text(f"id: {task_id}\nsource: discord\nuser_id: {user_id}\n{kind}access_tier: {tier}\ntask: hi\n")
    send = bridge._answer_send(task_id, asked_in or place, answer, tier=tier)
    send.error, send.place, send.a_file = error or RuntimeError("cut off"), place, a_file
    assert send.start() and send.end(fate) is True
    said = sorted(p.read_text().strip() for p in bridge.RESULTS_DIR.glob(f"proactive-not-sent-{task_id}*"))
    for words in said:
        _plain(words)
    return said


def _case_who_hears_what():
    """Somebody who waits in a channel gets the line there; the owner hears whose answer it was, and where. The owner's
    own answers bring one line only."""
    fate, desk, dm = bridge.Fate, types.SimpleNamespace(id=123456789012345678), _RejectingDM()
    lead = "[channel: 123456789012345678]\n"
    assert _failed("task-101", desk, "team", fate.UNCONFIRMED) == sorted([
        f"{lead}<@42> {bridge.unsent_message.SAID[fate.UNCONFIRMED]}",
        "I couldn't confirm that my answer to <@42> in <#123456789012345678> arrived. I still have the text, so ask me if you want it."])
    assert _failed("task-102", dm, "team", fate.PARTLY) == sorted([
        f"[channel: {dm.id}]\n{PART}", "Part of my answer to <@42> in a direct message couldn't be sent. I still have the text, so ask me if you want it."])
    not_here = "I couldn't send my answer here. Please ask me again."
    for task_id, end in (("task-103", fate.REFUSED), ("task-122", fate.NO_CONNECTION)):
        assert _failed(task_id, desk, "guest", end, user_id="?") == sorted([f"{lead}{not_here}",
            "I couldn't deliver my answer to somebody in <#123456789012345678>. I still have the text, so ask me if you want it."])
    assert _failed("task-128", desk, "team", fate.REFUSED)[1] == f"{lead}<@42> {not_here}", "several people read there"
    assert _failed("task-123", dm, "team", fate.REFUSED)[1] == f"[channel: {dm.id}]\n{not_here}"
    # One person, one channel, one outage: one line with the number, and the owner reads of each.
    for n in range(130, 134):
        _failed(f"task-{n}", desk, "team", fate.NO_CONNECTION, user_id="42" if n < 133 else "43", kind=f"channel_id: {desk.id}\n")
    said = [p.read_text().strip() for n in range(130, 134) for p in bridge.RESULTS_DIR.glob(f"proactive-not-sent-task-{n}-asker*")]
    assert said == [f"{lead}<@42> I couldn't send 3 of my answers here. Please ask me again.", f"{lead}<@43> {not_here}"], said
    # An agent would ask again at once, and be refused again: it hears what happened, not the request.
    big = type("TooLarge", (Exception,), {"status": 413})("Payload Too Large")
    for task_id, error, words in (("task-126", None, "I couldn't send my answer here."),
                                  ("task-127", big, "A file with my answer was too big for Discord.")):
        assert f"{lead}{words}" in _failed(task_id, desk, "team", fate.REFUSED, error=error, kind="sender_kind: agent\n")
    assert f"{lead}I couldn't confirm that my last message arrived." in _failed("task-140", desk, "team", fate.UNCONFIRMED, kind="sender_kind: agent\n")
    assert _failed("task-124", desk, "owner", fate.REFUSED) == [bridge.unsent_message.given_up("discord")], "he hears it in his DM"
    assert _failed("task-104", desk, "owner", fate.PARTLY) == [f"{lead}{PART}"], "once, where he asked"
    assert _failed("task-109", desk, "owner", fate.PARTLY, asked_in=dm) == sorted([
        f"{lead}{PART}", "Part of my answer in <#123456789012345678> couldn't be sent. I still have the text, so ask me if you want it."])
    # The other person there reads nothing: one line, without a channel, so it goes to the owner only.
    assert _failed("task-113", dm, "owner", fate.PARTLY, asked_in=desk) == [
        "Part of my answer in a direct message couldn't be sent. I still have the text, so ask me if you want it."]
    assert _failed("task-114", dm, "owner", fate.UNCONFIRMED, asked_in=desk) == [
        "I couldn't confirm that my answer in a direct message arrived. I still have the text, so ask me if you want it."]
    assert _failed("task-105", dm, "owner", fate.PARTLY) == [PART]
    assert _failed("task-106", dm, "owner", fate.REFUSED) == [bridge.unsent_message.given_up("discord")]


def _case_a_file_that_is_too_big():
    """Known by the status of the refusal, never by its words."""
    fate, desk, dm = bridge.Fate, types.SimpleNamespace(id=99), _RejectingDM()
    big, words_only = RuntimeError("no"), RuntimeError("413 Payload Too Large")
    big.status = 413
    whole = "[channel: 99]\n" + BIG
    assert _failed("task-115", dm, "owner", fate.PARTLY, error=big) == [BIG]
    assert _failed("task-116", dm, "owner", fate.REFUSED, error=big) == [BIG]
    assert _failed("task-117", desk, "owner", fate.PARTLY, error=big) == [whole]
    assert _failed("task-118", desk, "team", fate.PARTLY, error=big) == sorted([
        whole.replace("A file", "<@42> A file"), "A file with my answer to <@42> in <#99> was too big for Discord. Ask me if you want it another way."])
    assert _failed("task-125", desk, "team", fate.REFUSED, error=big) == sorted([
        whole.replace("A file", "<@42> A file"), "A file with my answer to <@42> in <#99> was too big for Discord. Ask me if you want it another way."])
    assert _failed("task-119", dm, "owner", fate.PARTLY, error=words_only) == [PART]
    assert _failed("task-121", dm, "owner", fate.PARTLY, error=big, a_file=False) == [PART], "a text was refused"


def _case_whose_answer_when_the_task_is_put_away_or_cannot_be_read():
    desk = types.SimpleNamespace(id=99)
    archived = bridge.TASKS_DIR / "archive" / "2026-12" / "task-110.txt"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text("id: task-110\nuser_id: 42\ntask: hi\n")
    assert bridge._whose_answer(desk, "task-110") == "to <@42> in <#99>"
    (bridge.TASKS_DIR / "task-111.txt").mkdir()
    assert bridge._whose_answer(desk, "task-111") == "to somebody in <#99>"
    assert bridge._whose_answer(None, "task-112") == "to somebody"
    for odd in ("²", "٤٢", "1" * 21, "42>"):
        (bridge.TASKS_DIR / "task-120.txt").write_text(f"id: task-120\nuser_id: {odd}\ntask: hi\n")
        assert bridge._whose_answer(desk, "task-120") == "to somebody in <#99>", odd
        assert bridge._where(types.SimpleNamespace(id=odd)) == "", odd


def _case_empty_answer():
    for task_id, tier, want in (("task-107", "owner", "My answer came out empty, so there was nothing to send. Please ask me again."),
                                ("task-108", "team", "My answer to <@42> in <#99> came out empty, so nothing was sent. They would have to ask me again.")):
        answer = bridge.RESULTS_DIR / f"{task_id}.txt"
        answer.write_text("")
        (bridge.TASKS_DIR / f"{task_id}.txt").write_text(f"id: {task_id}\nsource: discord\nuser_id: 42\naccess_tier: {tier}\ntask: hi\n")
        bridge.pending_replies[task_id] = types.SimpleNamespace(id=99)
        for _ in range(bridge.result_router.EMPTY_RESULT_POLL_THRESHOLD):
            asyncio.run(bridge._note_empty_result(task_id, answer))
        said = [p.read_text().strip() for p in bridge.RESULTS_DIR.glob(f"proactive-not-sent-{task_id}*")]
        assert said == [want], said


def main():
    task_id, channel, events = asyncio.run(_exercise())
    assert channel.file_attempts == 1, "the attachment failure was not exercised"
    notices = [p.read_text() for p in bridge.RESULTS_DIR.glob("proactive-not-sent-*.to-discord.txt")]
    assert notices, "attachment failure was silent — no owner-visible failure notice"
    assert [n.strip() for n in notices] == [PART], notices

    audit = WORKSPACE / "state" / "result-audit.log"
    assert audit.exists(), "failed delivery did not reach the audit ledger"
    assert f"\t{task_id}\tfailed\tdiscord" in audit.read_text()
    assert not any(f"\t{task_id}\tdelivered\tdiscord" in line for line in audit.read_text().splitlines())

    error_events = [kwargs for _args, kwargs in events if kwargs.get("outcome") == "error"]
    assert error_events, "failed delivery did not emit channel.discord.out outcome=error"
    assert error_events[0]["data"]["task_id"] == task_id
    assert "413 Payload Too Large" in error_events[0]["data"]["error"]

    _case_emit_channel_raises()
    _case_who_hears_what()
    _case_empty_answer()
    _case_a_file_that_is_too_big()
    _case_whose_answer_when_the_task_is_put_away_or_cannot_be_read()

    print("PASS — Discord attachment failures are visible, audited, and observable")


if __name__ == "__main__":
    main()
