"""The owner's question card for a held item of the Hatch worker's list.

`owner_question` sends the card, checks it and ends it; this is where Hatch's files are, how its asker is told, and
what its worker sees: an owner's checked yes on the item it frees (`apply`)."""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

from ... import (_dirs, agent_actions, delivery_destination, diagnostics, owner_act, owner_question, owner_request,
                 proactive_routing, task_hold)
from ...result_markers import split_owner_ask
from ...task_io import attested_headers
from ...owner_question import (  # noqa: F401 - the names hold and its callers use
    ASK_TEXT_MAX, ENDED, MAY_STAND, NO_PLACE, NotAsked, UNCONFIRMED, answered_question, may_stand,
    not_asked_line, replay, run_out, unclear_open)
from . import cli as _cli, still_open
from .task_fields import own_words, task_fields, valid_mxid

# An approval in use is out of the list this long; after it, its outcome is unknown.
USED_QUIET_S = 3600.0
# How long an answer that cannot be checked is kept from the worker before it is listed as it came.
UNCHECKED_MAX_S = 600


class Hatch(owner_question.Host):
    def device_env(self) -> Path:
        return _cli.device_env_path()

    def fields(self, tid: str) -> "dict | None":
        return task_fields(self.task_dir / f"{tid}.txt", self.result_dir, self.instance)

    def answer(self, tid: str, body: str) -> None:
        _cli.answer_now(self.result_dir, self.task_dir, tid, self.instance, body)

    def settled(self, tid: str) -> bool:
        return _cli.task_settled(self.result_dir, tid)

    def hold_again(self, tid: str) -> None:
        _cli.hold(argparse.Namespace(result_file=str(self.result_dir / f"{tid}.txt"), ask=False))

    def connected(self) -> bool:
        return _cli.check_sparrow(Path(self.cfg.get("STATE_DIR") or _dirs.state_dir()),
                                  instance=self.instance)[0] == _cli.SPARROW_OK

    def say_once(self, name: str, body: str) -> None:
        notice = self.result_dir / name
        if not still_open._was_said(self.result_dir, notice):
            _cli._publish_once(notice, body)

    def tell_still_open(self, tid: str, record: dict) -> None:
        fields = self.fields(tid) or {}
        room, sender = fields.get("room_id") or "", fields.get("sender") or ""
        if not room or sender.lower() == record["owner"].lower():
            return  # the owner reads their own line
        body = (f"[channel: {room}]\n" + (f"[thread: {fields['thread_root']}]\n" if fields.get("thread_root") else "")
                + (f"{sender} " if valid_mxid(sender) else "") + still_open.OVERDUE_LINE + "\n")
        with delivery_destination.send_lock(self.result_dir):
            if not self.settled(tid):
                self.say_once(proactive_routing.about_task_filename(tid, int(record["refused_from"])), body)


    def tell(self, tid: str, key: str, body: str) -> None:
        fields = self.fields(tid) or {}
        if not fields.get("room_id"):
            return
        head = f"[channel: {fields['room_id']}]\n" + (f"[thread: {fields['thread_root']}]\n" if fields.get("thread_root") else "")
        stamp = int(hashlib.sha256(key.encode()).hexdigest()[:12], 16)
        with delivery_destination.send_lock(self.result_dir):
            self.say_once(proactive_routing.about_task_filename(tid, stamp), head + body)


def request(cfg: dict, result_dir: Path, task_dir: Path, tid: str, instance: str, answer: str) -> "tuple[str, bool]":
    """(what to post, whether the task now waits for the owner's card). An answer with no block comes back as it was."""
    got = split_owner_ask(answer)
    host = Hatch(cfg, result_dir, task_dir, instance)
    if (got.words is None and not got.problem) or host.settled(tid):
        return answer, False
    from . import runtime_text
    try:
        parsed = attested_headers((task_dir / f"{tid}.txt").read_text(encoding="utf-8", errors="replace"))
    except OSError:     # the task is gone: the answer still goes, without the block
        return f"{got.body}\n\n{owner_request.NO_CARD}", False
    message = parsed.body if "ask-owner]" in parsed.body.lower() else own_words(task_dir / f"{tid}.txt")
    dm = runtime_text.owner_dm_room(Path(cfg.get("STATE_DIR") or _dirs.state_dir()), instance, cfg.get("AGENT_MXID") or "")
    asked = owner_request.request(host, tid, parsed.headers, message, answer, dm=dm)
    if not asked.asked:
        return asked.body + (f"\n\n{asked.line}" if asked.line else ""), False
    task_hold.place(result_dir, tid)
    host.tell(tid, "asked", (f"{parsed.headers['user_id']} " if valid_mxid(parsed.headers.get("user_id") or "") else "")
              + asked.body + "\n\n" + asked.line + "\n")
    return "", True


def act_sweep(cfg: dict, result_dir: Path, task_dir: Path, instance: str = "") -> int:
    return owner_act.sweep(Hatch(cfg, result_dir, task_dir, instance))


def _start_act(cfg: dict, result_dir: Path, task_dir: Path, instance: str) -> None:
    """A yes is acted on at once, in a process of its own: the hook gives its step a few seconds, and an act may take
    longer. Two of them at one moment do it once (the record's lock); the keepalive pass stays the net."""
    from . import self_upgrade
    argv = [sys.executable, "-m", __name__, str(result_dir), str(task_dir), instance]
    self_upgrade._spawn(argv, Path(cfg.get("STATE_DIR") or _dirs.state_dir()) / "hatch-owner-act.log")


def main(argv: "list[str] | None" = None) -> int:
    result_dir, task_dir, instance = (sys.argv[1:] if argv is None else argv)[:3]
    _cli.set_instance(instance)
    act_sweep(_cli._installed_config(), Path(result_dir), Path(task_dir), instance)
    return 0


def ensure(cfg: dict, result_dir: Path, tid: str, fields: dict, dm: str, proposal: str = "",
           sleep=time.sleep) -> dict:
    return owner_question.ensure(Hatch(cfg, result_dir, Path(cfg.get("TASK_DIR") or _dirs.task_dir())), tid, fields, dm, proposal, sleep)


def _of(cfg: dict) -> Hatch:
    return Hatch(cfg, Path(cfg.get("RESULT_DIR") or _dirs.result_dir()), Path(cfg.get("TASK_DIR") or _dirs.task_dir()))


def read_only(cfg: dict, tid: str) -> "bool | None":
    return owner_question.read_only(_of(cfg), tid)


def only_read(cfg: dict, tid: str) -> bool:
    return owner_question.only_read(_of(cfg), tid)


def read_repeated(cfg: dict, result_dir: Path, task_dir: Path, tid: str, instance: str = "") -> None:
    owner_question.read_repeated(Hatch(cfg, result_dir, task_dir, instance), tid)


def use(cfg: dict, result_dir: Path, task_dir: Path, tid: str, instance: str = "") -> dict:
    return owner_question.use(Hatch(cfg, result_dir, task_dir, instance), tid)


def sweep(cfg: dict, result_dir: Path, task_dir: Path, instance: str = "", clock=time.monotonic) -> int:
    return owner_question.sweep(Hatch(cfg, result_dir, task_dir, instance), clock)


def _grant(record: dict, tid: str, task_dir: Path, result_dir: Path) -> dict:
    return {"proposal": record["prompt"], "task_file": str(task_dir / f"{tid}.txt"),
            "result_file": str(result_dir / f"{tid}.txt")}


def apply(items: list, cfg: dict, task_dir: Path, result_dir: Path, instance: str = "", now=time.time) -> list:
    """The open items as the worker may see them: an owner's checked yes is named on the item it frees and
    on the answer that brought it, and an answer that ended an item is closed here."""
    host, asks = Hatch(cfg, result_dir, task_dir, instance), task_hold.asks(result_dir)
    if not asks:
        return items
    by_question = {r["question_id"]: tid for tid, r in asks.items() if r.get("question_id")}
    unknown = any((q := answered_question(Path(i["task_file"]))) and q not in by_question for i in items)
    if unknown and unclear_open(host, asks):
        try:
            replay(host, asks)
            by_question = {r["question_id"]: tid for tid, r in asks.items() if r.get("question_id")}
        except (agent_actions.ActionError, NotAsked, OSError, ValueError) as e:
            print(f"NOTE hold: an unconfirmed card could not be looked up ({diagnostics.describe(e)})", file=sys.stderr)
    answers = {i["task_id"]: held for i in items if (held := by_question.get(answered_question(Path(i["task_file"]))))}
    unchecked = sorted((held for held in set(answers.values()) if asks[held]["state"] == "open"),
                       key=lambda held: (asks[held].get("read_at", 0), held))
    for held in unchecked[:1]:  # one a pass, before listing: the hook gives this step a few seconds
        try:
            asks[held] = owner_question.check(host, held)
            unchecked.remove(held)
            if asks[held].get("act") and asks[held]["state"] == "approved" and owner_request.switched_on(host):
                _start_act(cfg, result_dir, task_dir, instance)
        except (agent_actions.ActionError, NotAsked, OSError, ValueError) as e:
            print(f"NOTE hold: the answer for {held} could not be checked ({diagnostics.describe(e)})",
                  file=sys.stderr)
    out = []
    for item in items:
        tid = item["task_id"]
        held = answers.get(tid, tid)
        state = asks.get(held, {}).get("state")
        done = (result_dir / f"{held}.txt").exists()
        if held != tid:
            if held in unchecked and now() - _mtime(Path(item["task_file"]), now()) < UNCHECKED_MAX_S:
                continue
            if state in ENDED or (state in ("approved", "used") and done):
                _cli.answer_now(result_dir, task_dir, tid, instance, "[no-send]\n")
                continue
        elif done:
            continue
        if asks.get(held, {}).get("act"):
            state = ""          # the listener does what was approved: no worker is told of a yes
            if held != tid:
                _cli.answer_now(result_dir, task_dir, tid, instance, "[no-send]\n")
                continue
        if state == "approved" and run_out(asks[held]):
            continue        # closed by the next keepawake run
        if state == "approved":
            item = {**item, "owner_approved": _grant(asks[held], held, task_dir, result_dir)}
            item.pop("held", None)
        elif state == "used":
            if now() - asks[held].get("used_at", 0) < USED_QUIET_S:
                continue
            item = {**item, "owner_approval_used": _grant(asks[held], held, task_dir, result_dir)}
        out.append(item)
    return out


def _mtime(path: Path, default: float) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return default


if __name__ == "__main__":
    sys.exit(main())
