#!/usr/bin/env python3
"""The owner's bare "switch account / model / core" request answered with its card, in code.

The core was told in CLAUDE.md to answer these with a card, and it did not always do so: it
answered in words, said "the card is above", or could not answer at all while its plan was at
its limit. So the core's task watcher (watch-tasks-stream.sh) asks this module first, before it
announces a task: a request it recognises gets its card posted here and a `[no-send]` result, and
the core never sees it. Anything else, or any failure, goes to the core as before.

The owner's tap on the account card is acted on here too, always (`tap`): its handler runs once, whatever the
core is doing. While the core cannot answer (out of usage, signed out, or under a limit hold), a click that
answers no card of this agent's is refused here in the card's fixed words; else the core answers it. The card's
Retry is plain words, which the limit hold acts on.

Recognised only when the whole message is the request: an owner-tier DM whose words, after
greetings and "please" / "can you" are dropped, are one of the phrases below, or a short question
in the owner's own words about which account / model / core is in use ("你在用什么模型", "现在用的什么
账号和什么模型", "which model are you using?", mixed Chinese and English), which gets one card per thing
asked, in the order account, model, core. "switch to sonnet" names its own choice, and a question
that asks why or about a failure needs an answer, so both stay with the core (and the limit hold). The card scripts check that the
room is the core's checked owner DM, so a card can never be posted anywhere else.

Anyone but the owner whose whole message asks the same (which account / model, or to switch) gets one line
from here, in a room or a DM, and never a card (`not_owner`): team the model's name as the model card reads
it (`model_card.py status`), a guest to ask the owner; the account is told to no one but the owner. A
message that says anything more is the core's, unanswered; its task block carries the same rule.

A pool worker's watcher asks with `--worker`: only the owner's bare model request in their DM with that
worker gets its card (the worker's own, model_card.py), and a tap on that card runs its handler here,
so a worker at its limit or busy with a long turn still answers. Everything else stays with the worker.

CLI: switch_card_intercept.py <task_file> --workspace W --results-dir R [--repo REPO] [--worker]
exit 0 = the card was posted and the task answered; 1 = not ours, or not done (the core takes it);
2 = recognised but its line not written (the watcher holds it and asks again, never the core).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parent
sys.path.insert(0, str(_SRC))

import card_tap_outcome  # noqa: E402
import card_words  # noqa: E402

POST_TIMEOUT_S = 45
ANSWERED, HELD = "switch-card-answered", "switch-card-held"

_ACCOUNT = ("switch account", "switch accounts", "switch my account", "change account", "change my account",
            "switch the account", "change the account", "another account", "use another account",
            "use a different account", "account", "accounts", "/account",
            "换账号", "换个账号", "换一个账号", "切换账号", "切账号", "换账户", "切换账户", "账号", "换号")
_MODEL = ("/model", "switch model", "switch models", "change model", "change the model", "switch the model",
          "switch my model", "change my model", "model", "models", "pick a model", "which model",
          "换模型", "换个模型", "换一个模型", "切换模型", "切模型", "模型")
_RUNTIME = ("switch core", "switch the core", "change core", "change the core", "switch runtime",
            "change runtime", "switch runtimes", "switch engine", "/core", "/runtime",
            "换 core", "换core", "切换 core", "切换core", "切 core", "切core", "换运行时", "切换运行时")

KINDS = {"account": _ACCOUNT, "model": _MODEL, "runtime": _RUNTIME}
SCRIPTS = {"account": ("account-switch", "account_card.py"),
           "model": ("model-switch", "model_card.py"),
           "runtime": ("runtime-switch", "runtime_card.py")}

_LEAD = re.compile(r"^(?:(?:hi|hey|hello|ok|okay|please|pls|plz|can you|could you|would you|can i|"
                   r"i want to|i'd like to|i want|let me|let's|help me|you|sutando|"
                   r"请|帮我|麻烦|你|能不能|可以|我要|我想)[\s,，]*)+", re.I)
_TAIL = re.compile(r"(?:[\s,，]*(?:please|pls|now|for me|thanks|thank you|吧|一下|呢|吗|啊))+$", re.I)
_MENTION = re.compile(r"@\S+")
_PUNCT = re.compile(r"[\s?？!！.。,，~～]+$")


def normalize(words: str) -> str:
    text = _MENTION.sub(" ", words or "").strip().lower()
    text = re.sub(r"\s+", " ", text)
    for _ in range(2):
        text = _PUNCT.sub("", text)
        text = _LEAD.sub("", text).strip()
        text = _TAIL.sub("", text).strip()
    return _PUNCT.sub("", text)


def kind_of(words: str) -> Optional[str]:
    """Which card the owner's whole message asks for, or None."""
    text = normalize(words)
    if not text or len(text) > 40:
        return None
    for kind, phrases in KINDS.items():
        if text in phrases:
            return kind
    return None


# A short which/what question naming the account, model or core; why/failure questions and named
# choices ("to sonnet", "换成 opus") stay with the core.
_ASKS = re.compile(r"\b(?:what|which|who)\b|\?|？|什么|哪个|哪一个|哪|吗|是不是|还是|在用|现在用|using|current|are you on", re.I)
_NOT_A_LOOKUP = re.compile(r"\b(?:why|how come|fail(?:ed|s|ing)?|error|broken|switch(?:ed)? to|change(?:d)? to|"
                           r"to|into|and then)\b|为什么|怎么回事|怎么没|失败|报错|没切|切不|不能|换成|换到|切到|改成|"
                           r"sonnet|opus|haiku|gpt|gemini|luna|terra|\bsol\b", re.I)
_ABOUT = (("account", re.compile(r"\baccounts?\b|账号|账户|帐号", re.I)),
          ("model", re.compile(r"\bmodels?\b|模型", re.I)),
          ("runtime", re.compile(r"\bcore\b|\bruntime\b|\bengine\b|运行时|内核", re.I)))
# About the agent itself: "you"/"你" with a using verb ("are you using", "你在用"), or a Chinese using phrase with
# no subject at all ("现在用的什么账号"). "you" alone ("what do you think…") or "current" alone ("my current account balance") is not.
_YOU = re.compile(r"\b(?:you|your|you're|ur|u)\b|你|您", re.I)
_USING = re.compile(r"\b(?:using|use|on|running)\b|在用|用的|用什么|用哪|用着", re.I)
_ZH_USING = re.compile(r"在用|用的|用什么|用哪|用着")
_MINE = re.compile(r"\b(?:i|i'm|my|me|mine)\b|我", re.I)


def _about_self(text: str) -> bool:
    if _YOU.search(text):
        return bool(_USING.search(text))
    return bool(_ZH_USING.search(text)) and not _MINE.search(text)
_OTHER_THING = re.compile(r"\b(?:of|from|for|on (?:my|the|this))\b|\b(?:invoice|iphone|phone|car|bank|email|should|best|better)\b|我该|我应该|应该用|哪个好|写代码", re.I)
QUESTION_MAX = 60


def kinds_of(words: str) -> list:
    """The cards the owner's whole message asks for, in order: one for a bare request (kind_of), or
    one per thing a short "which account / model / core are you using" question names. Empty: not ours."""
    bare = kind_of(words)
    if bare:
        return [bare]
    text = normalize(words)
    asked = _ASKS.search(text) or re.search(r"[?？]\s*$", words or "")
    if not text or len(text) > QUESTION_MAX or not asked or _NOT_A_LOOKUP.search(text):
        return []
    if not _about_self(text) or _OTHER_THING.search(text):
        return []
    return [kind for kind, about in _ABOUT if about.search(text)]


def request(task_text: str, workspace: Optional[Path] = None) -> Optional[dict]:
    """{kind, room, reply_to} when the task is the owner's bare switch request in a DM, else None."""
    import local_task_protocol as ltp
    import task_envelope
    parsed = task_envelope.attested_task_headers(task_text, workspace)
    h = parsed.headers
    # The cards' own owner check (agent_card.owner_may_act), so the two never drift apart. A room (any
    # channel kind but the DM) is taken too: there it gets IN_ROOM, never a card (in_room).
    import agent_card
    if agent_card.owner_may_act(h, dm_only=False) is not None or not (h.get("channel_kind") or "").strip():
        return None
    if (h.get("interaction_type") or "message").strip() != "message" or not (h.get("channel_id") or "").strip():
        return None
    if (h.get("content_modalities") or "text").strip() not in ("", "text"):
        return None
    _reply, words = ltp.split_reply_context(ltp.sender_words(parsed))
    kinds = kinds_of(words)
    if not kinds:
        return None
    return {"kind": kinds[0], "kinds": kinds, "room": h["channel_id"].strip(),
            "reply_to": (h.get("source_message_id") or "").strip()}


def _limit(workspace: Path, now=time.time) -> dict:
    """The core's usage limit in force, as recorded; {} when none is (or it cannot be read)."""
    try:
        import core_quota_notice
        rec = json.loads(Path(workspace).joinpath(*core_quota_notice.FILE).read_text(encoding="utf-8"))
        return rec if core_quota_notice.in_force(rec, now()) else {}
    except (OSError, ValueError, TypeError, ImportError):
        return {}


def limit_lead(workspace: Path, now=time.time) -> str:
    """The limit in force, in the quota card's own words; '' when none is. Out of usage, the owner's ask
    for any card is answered by the limit's card first."""
    import core_quota_notice
    rec = _limit(workspace, now)
    return core_quota_notice.words(str(rec.get("name") or "The core"), str(rec.get("reset") or ""), credits=bool(rec.get("credits")),
                                   switched=bool(rec.get("switched"))) if rec else ""


def limit_in_room(workspace: Path, now=time.time) -> str:
    """The limit in force, as said in a shared room (no account, nothing that switches one); '' when none is."""
    import core_quota_notice
    rec = _limit(workspace, now)
    return core_quota_notice.room_words(str(rec.get("name") or "The core"), str(rec.get("reset") or "")) if rec else ""


# No switch is made in a room with other people in it, and no card that switches is posted there: the
# owner asking there is told so in one line, in their language, and the core never sees it.
IN_ROOM, IN_ROOM_ZH = card_words.IN_ROOM, card_words.IN_ROOM_ZH


def in_room(task_text: str, workspace: Optional[Path] = None) -> str:
    """The line a request in a room is answered with ('' in the owner's DM): IN_ROOM, or IN_ROOM_ZH when
    the owner wrote Chinese."""
    import local_task_protocol as ltp
    import task_envelope
    parsed = task_envelope.attested_task_headers(task_text, workspace)
    if (parsed.headers.get("channel_kind") or "").strip() == "dm":
        return ""
    _reply, words = ltp.split_reply_context(ltp.sender_words(parsed))
    return IN_ROOM_ZH if card_words.is_zh(words) else IN_ROOM


# Anyone but the owner asking which account or model, or to switch, is answered here (card_words).
MODEL_NAME, MODEL_NAME_ZH = card_words.MODEL_NAME, card_words.MODEL_NAME_ZH
MODEL_UNKNOWN, MODEL_UNKNOWN_ZH = card_words.MODEL_UNKNOWN, card_words.MODEL_UNKNOWN_ZH
ACCOUNT_OWNER_ONLY, ACCOUNT_OWNER_ONLY_ZH = card_words.ACCOUNT_OWNER_ONLY, card_words.ACCOUNT_OWNER_ONLY_ZH
SWITCH_OWNER_ONLY, SWITCH_OWNER_ONLY_ZH = card_words.SWITCH_OWNER_ONLY, card_words.SWITCH_OWNER_ONLY_ZH
ASK_OWNER, ASK_OWNER_ZH = card_words.ASK_OWNER, card_words.ASK_OWNER_ZH
STATUS_TIMEOUT_S = 30
SAY_TRIES = 3

# A bare request that asks to switch ("switch account", "/model"), not which one is in use ("account", "which model").
_SWITCHES = re.compile(r"\b(?:switch|change|another|different|pick)\b|^/|换|切", re.I)
sender_tier = card_words.sender_tier


def not_owner(task_text: str, workspace: Optional[Path] = None) -> Optional[dict]:
    """{tier, kinds, switch, zh} when a sender who is not the owner asks which account or model the core is
    on, or asks it to switch (a bare request or a pick by name), in a room or a DM, and says nothing else;
    else None, and the core reads the message."""
    import local_task_protocol as ltp
    import task_envelope
    parsed = task_envelope.attested_task_headers(task_text, workspace)
    h = parsed.headers
    tier = sender_tier(h)
    if not tier or not (h.get("channel_kind") or "").strip() or not (h.get("channel_id") or "").strip():
        return None
    if (h.get("interaction_type") or "message").strip() != "message":
        return None
    if (h.get("content_modalities") or "text").strip() not in ("", "text"):
        return None
    _reply, words = ltp.split_reply_context(ltp.sender_words(parsed))
    said = card_words.lone_ask(words)
    bare = kind_of(said)
    kinds = list(dict.fromkeys(([bare] if bare else []) + sorted(card_words.owner_only_kinds(said))))
    switch = bool(bare and _SWITCHES.search(normalize(said))) or card_words.names_a_pick(normalize(said))
    if not switch and not set(kinds) & {"account", "model"}:
        return None     # a question about the core alone, or other words: the core's
    return {"tier": tier, "kinds": kinds, "switch": switch, "zh": card_words.is_zh(words)}


def model_name(workspace: Path, repo: Path = _REPO, run=subprocess.run) -> str:
    """The model in use as the model card names it (`model_card.py status`), '' when it cannot be read or
    no record says which: status names a default even then, with `model` null, and that is not a fact."""
    argv = [sys.executable, str(repo / "skills" / "model-switch" / "scripts" / "model_card.py"),
            "--workspace", str(workspace), "status"]
    try:
        done = run(argv, capture_output=True, text=True, timeout=STATUS_TIMEOUT_S, stdin=subprocess.DEVNULL)
        out = json.loads((done.stdout or "").strip().splitlines()[-1]) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return ""
    if not isinstance(out, dict) or not out.get("model") or not out.get("source"):
        return ""
    name = out.get("name")
    return " ".join(name.split()) if isinstance(name, str) else ""


def not_owner_line(asked: dict, workspace: Path, repo: Path = _REPO, run=subprocess.run) -> str:
    """What a sender who is not the owner is told: never the account, and the model's name to team only."""
    kinds = asked.get("kinds", ())
    told = asked["tier"] == "team" and not asked.get("switch") and "model" in kinds
    return card_words.not_owner_line(asked["tier"], kinds, bool(asked.get("switch")), bool(asked.get("zh")),
                                     model_name(workspace, repo, run) if told else "")


def say_in_room(results_dir: Path, filename: str, line: str) -> bool:
    """The answer to a request in a room: the one line, as the task's reply in that room."""
    import result_publish
    try:
        result_publish.publish_text(Path(results_dir) / filename, line + "\n")
    except result_publish.PublishedUnconfirmed:
        return True
    except OSError:
        return False
    return True


# An email address, or anything long enough to be a credential.
_PRIVATE = re.compile(r"[^\s@\"'<>()]+@[^\s@\"'<>()]+|[A-Za-z0-9_+=-]{24,}")


# "module.SomeError: text", bare or in brackets: the text is whatever raised it chose to say.
_RAISED = re.compile(r"(\()?\b((?:\w+\.)*[A-Z]\w+): .*")


def _unexpected(stderr: str) -> str:
    """The type of the exception a traceback in `stderr` ends with; '' when there is none."""
    _, found, last = stderr.rpartition("Traceback (most recent call last):")
    raised = [line for line in last.splitlines() if line[:1].strip()] if found else []
    return raised[0].split(":", 1)[0] if raised else ""


def last_error(done) -> str:
    """What a card script that failed said last, for the log: the `why` it printed, else its last stderr
    line; never its `say`, which can name an account. Of an exception, its type alone. One line, cut short, with
    _PRIVATE left out."""
    said = ""
    try:
        out = json.loads((done.stdout or "").strip().splitlines()[-1])
        said = str(out.get("why") or "") if isinstance(out, dict) else ""
    except (ValueError, IndexError):
        pass
    err = str(done.stderr or "").strip()
    said = said or _unexpected(err) or (err.splitlines() or ["no reason given"])[-1]
    said = _RAISED.sub(lambda m: f"({m[2]})" if m[1] else m[2], " ".join(said.split()))
    return _PRIVATE.sub("…", said)[:200]


def start_error(exc: BaseException) -> str:
    """Why a card script did not run, naming the file a failed start could not find."""
    missing = getattr(exc, "filename", None)
    return f"{type(exc).__name__}{f' ({missing})' if missing else ''}"


def _stderr_log(msg: str) -> None:
    print(f"switch-card: {msg}", file=sys.stderr, flush=True)


def post(req: dict, workspace: Path, repo: Path = _REPO, run=subprocess.run, log=_stderr_log) -> bool:
    """Every card the request asks for; True once any was posted, so the core never answers it twice."""
    kinds = req.get("kinds") or [req["kind"]]
    posted = [kind for kind in kinds if post_one(dict(req, kind=kind), workspace, repo, run, log)]
    return bool(posted)


def post_one(req: dict, workspace: Path, repo: Path = _REPO, run=subprocess.run, log=_stderr_log) -> bool:
    skill, script = SCRIPTS["account" if req.get("lead") else req["kind"]]
    argv = [sys.executable, str(repo / "skills" / skill / "scripts" / script), "--workspace", str(workspace),
            "post", "--room", req["room"]]
    if req.get("lead"):
        argv += ["--retry", "--lead", req["lead"]]      # the quota card: the limit first, then the account
    if req.get("reply_to"):
        argv += ["--reply-to", req["reply_to"]]
    try:
        done = run(argv, capture_output=True, text=True, timeout=POST_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"{script} post did not run: {start_error(exc)}")
        return False
    try:
        out = json.loads((done.stdout or "").strip().splitlines()[-1]) if done.returncode == 0 else None
    except (ValueError, IndexError):
        out = None
    if isinstance(out, dict) and out.get("status") == "posted":
        return True
    log(f"{script} post: exit {done.returncode}: {last_error(done)}")
    return False


def answer(results_dir: Path, filename: str, kind: str) -> bool:
    import result_publish
    try:
        result_publish.publish_text(Path(results_dir) / filename, f"[no-send] posted the {kind} card\n")
    except result_publish.PublishedUnconfirmed:
        return True
    except OSError:
        return False
    return True


def core_waits(workspace: Path, now=time.time) -> bool:
    """Whether the core cannot answer now: out of usage or signed out, as its quota card's record says, or
    under a limit hold."""
    import core_quota_notice
    if _limit(workspace, now):
        return True
    try:
        rec = json.loads(Path(workspace).joinpath(*core_quota_notice.FILE).read_text(encoding="utf-8"))
        if isinstance(rec, dict) and rec.get("since") and rec.get("why") == core_quota_notice.SIGNED_OUT:
            return True
    except (OSError, ValueError):
        pass
    try:
        import core_limit_hold
        return bool(core_limit_hold.active_hold(Path(workspace), now()))
    except Exception:  # noqa: BLE001 - no hold readable: the core takes its taps
        return False


# The card handlers a tap runs here whatever the core is doing: the account card's (which hands a "Runs on"
# pick to the runtime card's). Any other card's tap waits for the core.
TAP_HANDLERS = ("skills/account-switch/scripts/account_card.py reply",)
# A worker's own model card: its tap runs here whatever the worker is doing.
WORKER_TAP_HANDLERS = ("skills/model-switch/scripts/model_card.py reply",
                       "skills/account-switch/scripts/account_card.py reply")
TAP_TIMEOUT_S = card_tap_outcome.RUN_S


def tap(task_file: Path, text: str, workspace: Path, results_dir: Path, repo: Path = _REPO,
        run=subprocess.run, log=None, worker: bool = False, held: Optional[list] = None) -> str:
    """The owner's tap on a card, acted on in code: an account card's command runs its handler once, under a
    claim (card_tap_outcome), and while the core cannot answer a forged click is refused in the card's fixed
    words. ANSWERED; HELD when its answer or its outcome record was not written, or another holder has the
    task (never the core's: the watcher's retry answers it from the record); '' when the core takes it (not a
    tap, plain words, another card's command, a forged click it can answer, or a handler that never started).
    `held` receives the hold taken on the task, for the caller to release."""
    import agent_card
    import card_tap_outcome as outcome
    log = log or _stderr_log
    headers, said = agent_card.reply_words(text)
    if not agent_card.click_tagged(headers):
        return ""
    name, task = Path(task_file).name, Path(task_file).stem

    def reply(line: str) -> str:
        what, line = outcome.settle_reply(workspace, task, line)
        if what == "done":
            return ANSWERED
        if what != "publish":
            return HELD
        out = result_out(workspace, results_dir, task)
        if out is None:
            outcome.unlease(workspace, task)
            return HELD
        if out:
            outcome.published(workspace, task)      # written before its receipt was: never again
            return ANSWERED
        if not say_in_room(results_dir, name, line):
            outcome.unlease(workspace, task)
            return HELD
        outcome.published(workspace, task)
        return ANSWERED

    rec = outcome.read(workspace, task)
    if rec:
        if outcome.live(rec):
            log(f"{name}: a tap another run is still acting on; held until it can answer")
            return HELD
        if rec.get("by") == outcome.CORE and time.time() - float(rec.get("at") or 0) < outcome.WAIT_S \
                and not result_out(workspace, results_dir, task):
            log(f"{name}: a tap the core has just run; held while it answers")
            return HELD
        log(f"{name}: a tap already run; answered from its record")
        return reply(outcome.answer(rec))
    verdict = agent_card.click_verdict(headers, said, workspace, agent_card.lane_owner(workspace),
                                       platform_taps=agent_card.declared_platform_taps(workspace))
    handlers = WORKER_TAP_HANDLERS if worker else TAP_HANDLERS
    if worker and (verdict.verdict != agent_card.COMMAND or verdict.handler not in handlers
                   or not _worker_lane(workspace, verdict.lane)):
        return ""       # anything else, a forged click or a card posted on another lane included, is the worker's
    if verdict.verdict == agent_card.FORGED:
        if not core_waits(workspace):
            return ""
        log(f"{name}: a tap that answers no card of mine ({verdict.why}); refused while the core waits")
        return ANSWERED if say_in_room(results_dir, name, verdict.say) else HELD
    if verdict.verdict != agent_card.COMMAND or verdict.handler not in handlers:
        return ""
    if _hold(task_file, workspace, [] if held is None else held) == HELD:
        log(f"{name}: another holder has this tap; not acted on here")
        return HELD
    nonce = outcome.claim(workspace, task, limit_s=TAP_TIMEOUT_S)
    if nonce is None:
        if outcome.read(workspace, task):
            return HELD     # another run claimed it first: its outcome is told on the retry
        log(f"{name}: the tap's claim was not written; nothing ran, the core takes it")
        return ""
    script, verb = verdict.handler.split(" ")
    argv = [sys.executable, str(Path(repo) / script), "--workspace", str(workspace), verb, "--task-file",
            str(task_file)]
    done = None
    try:
        done = run(argv, capture_output=True, text=True, timeout=TAP_TIMEOUT_S, stdin=subprocess.DEVNULL,
                   cwd=str(repo), env={**os.environ, outcome.CLAIM_ENV: nonce})
    except OSError as exc:      # the handler never started: nothing ran
        outcome.release(workspace, task, nonce)
        log(f"{name}: the tap's handler did not start: {start_error(exc)}; the core takes it")
        return ""
    except subprocess.SubprocessError as exc:
        log(f"{name}: the tap's handler gave no outcome ({type(exc).__name__}); told as unconfirmed, never re-run")
        line = outcome.UNCONFIRMED
    else:
        line = outcome.answer_of(done.stdout)
        if not line:
            log(f"{name}: the tap's handler gave no answer it could read (exit {done.returncode}: {last_error(done)}); "
                "told as unconfirmed, never re-run")
            line = outcome.UNCONFIRMED
    if not outcome.finish(workspace, task, nonce, line):
        log(f"{name}: the tap's outcome was not recorded; held, its retry tells it as unconfirmed")
        return HELD
    failed = f" (exit {done.returncode}: {last_error(done)})" if done and done.returncode else ""
    log(f"{name}: a tap on the {verdict.command.kind} card acted on in code{failed}")
    return reply(line)


def result_out(workspace: Path, results_dir: Path, task: str) -> Optional[bool]:
    """Whether the task's result was published already: a ready result, live or archived (as
    task_disposition reads it), or an outbox that delivered it; None when that cannot be read."""
    try:
        import outbox
        import task_disposition
        if task_disposition.task_disposition(workspace, task) == task_disposition.ANSWERED:
            return True
        roots = [p for p in Path(results_dir).iterdir() if p.is_dir() and p.name.startswith(".outbox")]
    except FileNotFoundError:
        return False
    except Exception:  # noqa: BLE001 - cannot tell: held, never published a second time
        return None
    seen = [_outbox_says(outbox, root, task) for root in roots]
    return True if True in seen else None if None in seen else False


def _outbox_says(outbox, root: Path, task: str) -> Optional[bool]:
    """False: this outbox positively has no item for the task. True: it holds one that was delivered or
    is on its way. None: unreadable, parked, or a send in doubt."""
    try:
        item = outbox.read_item(root, task)
    except Exception:  # noqa: BLE001
        return None
    if item is None:
        return False
    if item.get("status") == "DELIVERED" and not item.get("unreadable"):
        return True
    if item.get("unreadable") or item.get("status") == "PARKED" or outbox.dispatch_unsettled(item):
        return None
    return True


def _claimed(workspace: Path, task: str) -> bool:
    try:
        import card_tap_outcome
        return bool(card_tap_outcome.read(workspace, task))
    except Exception:  # noqa: BLE001
        return False


# While a recognised task is being answered here, the core's Stop hook must not hand it to the core too
# (task_delegation is its one "held" predicate). The result's publish clears the mark.
HOLD_TTL_S = 300


def _hold(task_file: Path, workspace: Path, held: list) -> Optional[str]:
    """'' once this run holds the task; HELD while another holder's live marker stands (the watcher
    retries); None when no hold could be taken, so nothing is posted and the core takes the task."""
    try:
        import task_delegation
        token = task_delegation.acquire(workspace, Path(task_file).stem, HOLD_TTL_S, task_file=task_file)
    except (OSError, ValueError, ImportError):
        return None
    if token is None:
        return HELD
    held.append(token)
    return ""


def _release(task_file: Path, workspace: Path, token: str) -> None:
    try:
        import task_delegation
        task_delegation.release(workspace, Path(task_file).stem, token)
    except (OSError, ValueError, ImportError):
        pass


def intercept(task_file: Path, workspace: Path, results_dir: Path, repo: Path = _REPO,
              run=subprocess.run, log=None, worker: bool = False) -> str:
    """ANSWERED, HELD (recognised, its line not written or another holder has it: never the core's, the
    watcher holds and retries it), or '' (not ours, or not done: the core takes it)."""
    held = []
    if worker:
        verdict = _worker_intercept(task_file, workspace, results_dir, repo, run, log, held)
    else:
        verdict = _intercept(task_file, workspace, results_dir, repo, run, log, held)
    if held and verdict != ANSWERED:
        _release(task_file, workspace, held[0])     # not answered: a held retry must find no hold of ours
    return verdict


def _intercept(task_file: Path, workspace: Path, results_dir: Path, repo: Path, run, log, held: list) -> str:
    log = log or _stderr_log
    try:
        text = Path(task_file).read_text(encoding="utf-8", errors="replace")
        tapped = tap(task_file, text, workspace, results_dir, repo, run, log, held=held)
        if tapped:
            return tapped
        import agent_triggers
        import task_envelope
        if agent_triggers.read_only_message(task_envelope.attested_task_headers(text, workspace).headers):
            return ""       # a message that is only read asks this agent nothing
        req = request(text, workspace)
    except Exception as exc:  # noqa: BLE001 - never stand between a task and the core
        if _claimed(workspace, Path(task_file).stem):
            log(f"{Path(task_file).name}: a claimed tap failed here ({type(exc).__name__}); held, never the core's")
            return HELD
        log(f"{Path(task_file).name}: not read ({type(exc).__name__}); the core takes it")
        return ""
    if req is None:
        try:
            asked = not_owner(text, workspace)
        except Exception as exc:  # noqa: BLE001 - never stand between a task and the core
            log(f"{Path(task_file).name}: not read ({type(exc).__name__}); the core takes it")
            return ""
        if asked is None:
            return ""
        hold = _hold(task_file, workspace, held)
        if hold is None or hold:
            log(f"{Path(task_file).name}: {'another holder has it' if hold else 'no hold taken'}; not answered here")
            return hold or ""
        line = not_owner_line(asked, workspace, repo, run)
        if not any(say_in_room(results_dir, Path(task_file).name, line) for _ in range(SAY_TRIES)):
            log(f"{Path(task_file).name}: the line to a {asked['tier']} sender was not written; held from the core")
            return HELD
        log(f"{Path(task_file).name}: a {asked['tier']} sender asked about the account or model; answered in one line")
        return ANSWERED
    hold = _hold(task_file, workspace, held)
    if hold is None or hold:
        log(f"{Path(task_file).name}: {'another holder has it' if hold else 'no hold taken'}; no card posted here")
        return hold or ""
    line = in_room(text, workspace)
    if line:
        line = limit_in_room(workspace) or line     # out of usage: the limit is the answer in a room too
        if not say_in_room(results_dir, Path(task_file).name, line):
            log(f"{Path(task_file).name}: the in-room line was not written; the core takes it")
            return ""
        log(f"{Path(task_file).name}: a {req['kind']} request in a room; answered in one line, no card")
        return ANSWERED
    lead = limit_lead(workspace)
    if lead:
        req = dict(req, lead=lead, kind="quota", kinds=["quota"])   # one limit card, whatever was asked
    if not post(req, workspace, repo, run, log):
        log(f"{Path(task_file).name}: the {req['kind']} card was not posted; the core takes it")
        return ""
    what = " and ".join(req.get("kinds") or [req["kind"]])
    if not answer(results_dir, Path(task_file).name, what):
        log(f"{Path(task_file).name}: the {req['kind']} card was posted but the result was not written")
        return ANSWERED  # the card is out; a core answer now would be a second reply
    log(f"{Path(task_file).name}: posted the {req['kind']} card; answered without the core")
    return ANSWERED


def _worker_lane(workspace: Path, lane: str) -> bool:
    """Whether `lane` is the connection of one of the pool's workers: the lane its own cards are posted on."""
    import connections
    return bool(lane) and any(r.get("worker") and r.get("instance") == lane for r in connections.read_rows(workspace))


def worker_dm(workspace: Path, room: str) -> bool:
    """Whether `room` is the owner's checked DM with one of the pool's workers."""
    import connections
    return any(r.get("worker") and connections.owner_dm(r, workspace) == room
               for r in connections.read_rows(workspace)) if room else False


def _worker_intercept(task_file: Path, workspace: Path, results_dir: Path, repo: Path, run, log, held: list) -> str:
    """A worker's: a tap on its own model card, or the owner's bare model request in their DM with it."""
    log = log or _stderr_log
    name = Path(task_file).name
    try:
        text = Path(task_file).read_text(encoding="utf-8", errors="replace")
        tapped = tap(task_file, text, workspace, results_dir, repo, run, log, worker=True, held=held)
        if tapped:
            return tapped
        req = request(text, workspace)
        if req is None or req.get("kinds") not in (["model"], ["account"]) or in_room(text, workspace) \
                or not worker_dm(workspace, req["room"]):
            return ""
    except Exception as exc:  # noqa: BLE001 - never stand between a task and the worker
        if _claimed(workspace, Path(task_file).stem):
            log(f"{name}: a claimed tap failed here ({type(exc).__name__}); held, never the worker's")
            return HELD
        log(f"{name}: not read ({type(exc).__name__}); the worker takes it")
        return ""
    hold = _hold(task_file, workspace, held)
    if hold is None or hold:
        return hold or ""
    if not post(req, workspace, repo, run, log):
        log(f"{name}: the worker's card was not posted; the worker takes it")
        return ""
    kind = req["kinds"][0]
    if not answer(results_dir, name, kind):
        log(f"{name}: the worker's {kind} card was posted but the result was not written")
    log(f"{name}: posted the worker's {kind} card; answered without the worker")
    return ANSWERED


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("task_file")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--results-dir", required=True)
    ap.add_argument("--repo", default=str(_REPO))
    ap.add_argument("--worker", action="store_true", help="a pool worker's watcher: its own model card only")
    a = ap.parse_args(argv)
    verdict = intercept(Path(a.task_file), Path(a.workspace), Path(a.results_dir), Path(a.repo), worker=a.worker)
    if not verdict:
        return 1
    print(verdict, flush=True)  # the watcher needs this word, so a stub interpreter never swallows a task
    return 0 if verdict == ANSWERED else 2


if __name__ == "__main__":
    sys.exit(main())
