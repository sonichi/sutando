#!/usr/bin/env python3
"""The owner's model, runtime and account commands as plain text, for a conversation that has no cards.

    python3 src/switch_command.py --task-file TASK [--workspace WS] model   [show | list | switch NAME]
    python3 src/switch_command.py --task-file TASK [--workspace WS] runtime [show | list | switch NAME]
    python3 src/switch_command.py --task-file TASK [--workspace WS] account [show | list | switch NAME]

The core runs it for a task from Telegram, Discord, Slack, local chat or local voice and sends what it
prints as the task's answer. Which command the owner's words ask for is the core's reading; who may ask
is decided here, from the task's own headers:

- the owner only (`may_act`): an `access_tier: owner` task with no `collaborator`. A task with no tier
  is refused on every bridge. Anyone else gets the one line the cards give them (src/card_words.py),
  and nothing is read or switched for them;
- a private conversation only: a group or a channel is answered with the cards' own "ask me in our DM";
- a task that came through s.space is not answered here (exit 3): there the cards answer.

The facts and the switches are the card scripts' own (`SCRIPTS`, one JSON object each): this module
only words them. A switch answers at once that it started; how it ended is sent to the same bridge as
a proactive message (`say`, which the card scripts call for a `text:` address in place of a room).
So a switch is started only from a bridge a proactive message can be addressed to (`SWITCH_SOURCES`):
local chat and local voice can show and list, and are told where to ask for a switch.
`account switch` is refused in words that name where it can be done: no saved sign-in is read here.

Exit 0 answered (stdout is the answer), 1 the answer says it failed, 2 usage, 3 not this path.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parent
sys.path.insert(0, str(_SRC))

KINDS = ("model", "runtime", "account")
VERBS = ("show", "list", "switch")
SCRIPTS = {"account": ("account-switch", "account_card.py"),
           "model": ("model-switch", "model_card.py"),
           "runtime": ("runtime-switch", "runtime_card.py")}
RUN_TIMEOUT_S = 90

# A conversation with no cards, as the card scripts are given it in place of a room: "text:<source>".
TEXT = "text:"
SOURCES = ("telegram", "discord", "slack", "chat", "voice")
# The bridges a switch's outcome can be addressed to; elsewhere it could reach another conversation.
SWITCH_SOURCES = ("telegram", "discord", "slack")
SPACE_SOURCES = ("ag2space",)
# The line a switch answers with is the task's own answer, so it is not sent a second time.
ANSWERED_BY_TASK = ":switching"

NOT_HERE = "this conversation has cards: answer it with the card"
UNKNOWN_SOURCE = "I can't show or switch that from this channel yet. Ask me from Telegram, Discord, Slack or local chat."
NO_OUTCOME_PATH = ("I can't switch the {kind} from here yet: I could not tell you here how it ended. "
                   "Ask me from Telegram, Discord or Slack.")
NO_ANSWER = "I couldn't read that right now ({why}). Nothing changed."
NO_CODE = "Never send me a sign-in code or token here."
RUNTIME_NAMES = {"codex": "Codex", "claude": "Claude Code"}
RUNTIME_WORDS = {"codex": "codex", "claude": "claude", "claude code": "claude", "claude-code": "claude",
                 "claudecode": "claude"}
ACCOUNT_SWITCH_CLAUDE = ("I can't switch the account from here: a Claude Code core's saved sign-ins are kept by "
                         "the desktop app, and only it switches them. Switch there (Settings → Connections), or "
                         "sign in to the other account on the computer that runs the core. " + NO_CODE)
ACCOUNT_SWITCH_CODEX = ("I can't switch the account from here yet. Use the desktop app (Settings → Connections) "
                        "or the account card in a conversation that has cards. " + NO_CODE)
ACCOUNT_SWITCH_NO_STORE = ("I can't switch the account from here: no saved accounts exist on this computer, "
                           "because the desktop app that keeps them is not installed. Sign in to the other "
                           "account on the computer that runs the core. " + NO_CODE)


# ── who is asking, and where ──────────────────────────────────────────────────────────────────────

def address(source: str) -> str:
    return TEXT + source


def is_address(room) -> bool:
    return isinstance(room, str) and room.startswith(TEXT) and room[len(TEXT):] in SWITCH_SOURCES


def is_private(headers) -> bool:
    """Whether the task's conversation is the owner's alone, by what its own bridge wrote."""
    source = str(headers.get("source") or "").strip()
    channel = str(headers.get("channel_id") or "").strip()
    if source == "telegram":
        chat = str(headers.get("chat_id") or "").strip()
        return chat.isdigit()      # a group's id is negative
    if source == "discord":
        return (headers.get("channel_name") or "").strip() == "DM" and (headers.get("guild_name") or "").strip() == "DM"
    if source == "slack":
        return channel.startswith("D")
    if source == "chat":
        return channel == "local-chat"
    if source == "voice":
        return channel == "local-voice"
    return False


def may_act(headers) -> dict:
    """{ok} for the owner in a private conversation that has no cards; else {ok: False, why} with
    `why` one of "cards" (s.space answers it), "source", "not_owner" (with `tier`) or "room"."""
    import card_words
    import local_task_protocol as ltp
    source = str(headers.get("source") or "").strip()
    if source in SPACE_SOURCES or str(headers.get("channel_kind") or "").strip():
        return {"ok": False, "why": "cards"}
    if source not in SOURCES:
        return {"ok": False, "why": "source"}
    tier = ltp.canonical_access_tier(headers.get("access_tier"))
    if tier != "owner" or str(headers.get("collaborator") or "").strip():
        return {"ok": False, "why": "not_owner", "tier": card_words.sender_tier(headers) or "guest"}
    if not is_private(headers):
        return {"ok": False, "why": "room"}
    return {"ok": True, "source": source}


# ── the card scripts' facts and switches ──────────────────────────────────────────────────────────

def ask(kind: str, args: list, workspace: Path, repo: Path = _REPO, run=subprocess.run) -> dict:
    """The one JSON object a card script prints for `args`; {"status": "failed", "why"} when it gave none."""
    skill, script = SCRIPTS[kind]
    argv = [sys.executable, str(repo / "skills" / skill / "scripts" / script), "--workspace", str(workspace)] + args
    try:
        done = run(argv, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, stdin=subprocess.DEVNULL)
        out = json.loads((done.stdout or "").strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
        return {"status": "failed", "why": type(e).__name__}
    return out if isinstance(out, dict) else {"status": "failed", "why": "no answer"}


def _failed(out: dict) -> Optional[str]:
    return NO_ANSWER.format(why=str(out.get("why") or "no answer")) if out.get("status") == "failed" and not out.get("say") else None


# ── the words ─────────────────────────────────────────────────────────────────────────────────────

def model_words(verb: str, out: dict) -> str:
    using = f"I'm using {out.get('name') or 'the default model'}."
    if verb == "show":
        return f"{using} Ask me for the model list, or to switch to one by name."
    picks = [c for c in out.get("choices") or [] if isinstance(c, dict) and c.get("id")]
    if not picks:
        return f"{using} I can't read the list of models right now."
    lines = [f"- {c.get('title') or c['id']} ({c['id']})" + (" (in use)" if c.get("current") else "") for c in picks]
    return "\n".join([using, "Models I can switch to:"] + lines + ["Tell me which one to switch to."])


def runtime_words(verb: str, out: dict) -> str:
    now, nxt = str(out.get("runtime") or ""), str(out.get("next_start") or "")
    using = f"The core runs on {RUNTIME_NAMES.get(now, now or 'an unknown runtime')}."
    if nxt in RUNTIME_NAMES and nxt != now:
        using += f" Its next start is set to {RUNTIME_NAMES[nxt]}."
    if verb == "show":
        return f"{using} Ask me to switch it to {' or '.join(n for k, n in RUNTIME_NAMES.items() if k != now)}."
    lines = [f"- {name}" + (" (in use)" if key == now else "") for key, name in RUNTIME_NAMES.items()]
    return "\n".join([using, "Runtimes:"] + lines + ["A switch restarts the core after its current turn."])


def account_words(verb: str, out: dict) -> str:
    using = str(out.get("words") or "") or "I can't read which account the core is signed in to right now."
    if verb == "show":
        return using
    saved = [s for s in out.get("saved") or [] if isinstance(s, dict) and s.get("label")]
    if not saved:
        return f"{using}\nNo saved accounts on this computer."
    lines = [f"- {s['label']}" + (" (in use)" if s.get("current") else "") for s in saved]
    return "\n".join([using, "Saved accounts:"] + lines)


def account_switch_refusal(out: dict) -> str:
    if out.get("runtime") != "codex":
        return ACCOUNT_SWITCH_CLAUDE
    return ACCOUNT_SWITCH_CODEX if out.get("store") else ACCOUNT_SWITCH_NO_STORE


def refusal(verdict: dict, kind: str, verb: str, words: str, model_name=lambda: "") -> str:
    """What a task this path does not act on is told; "" for one the cards answer."""
    import card_words
    why = verdict.get("why")
    if why == "source":
        return UNKNOWN_SOURCE
    zh = card_words.is_zh(words)
    if why == "room":
        return card_words.IN_ROOM_ZH if zh else card_words.IN_ROOM
    if why == "not_owner":
        tier, switch = str(verdict.get("tier") or "guest"), verb != "show"
        told = model_name() if tier == "team" and not switch and kind == "model" else ""
        return card_words.not_owner_line(tier, [kind], switch, zh, told)
    return ""


# ── one command ───────────────────────────────────────────────────────────────────────────────────

def answer(kind: str, verb: str, name: str, source: str, workspace: Path, repo: Path = _REPO,
           run=subprocess.run) -> tuple:
    """(exit code, words) for the owner's command; every fact and every switch is a card script's."""
    if kind == "account":
        out = ask(kind, ["list"], workspace, repo, run)
        if _failed(out):
            return 1, _failed(out)
        return (0, account_switch_refusal(out)) if verb == "switch" else (0, account_words(verb, out))
    if verb != "switch":
        out = ask(kind, ["list" if kind == "model" and verb == "list" else "status"], workspace, repo, run)
        return (1, _failed(out)) if _failed(out) else (0, (model_words if kind == "model" else runtime_words)(verb, out))
    if source not in SWITCH_SOURCES:
        return 0, NO_OUTCOME_PATH.format(kind=kind)
    if not name:
        return 0, f"Which {kind}? Ask me for the {kind} list to see the choices."
    if kind == "runtime":
        rt = RUNTIME_WORDS.get(" ".join(name.lower().split()))
        if not rt:
            return 0, f"I can switch the core to {' or '.join(RUNTIME_NAMES.values())}, not to {name!r}."
        out = ask(kind, ["pick", "--to", address(source), "--runtime", rt], workspace, repo, run)
    else:
        out = ask(kind, ["pick", "--to", address(source), "--model", name], workspace, repo, run)
    if _failed(out):
        return 1, _failed(out)
    return (1 if out.get("status") == "failed" else 0), str(out.get("say") or out.get("why") or "Nothing changed.")


def command(task_text: str, kind: str, verb: str, name: str, workspace: Path, repo: Path = _REPO,
            run=subprocess.run) -> tuple:
    """(exit code, words): the gate first, then the command. Exit 3: the task is one the cards answer."""
    import local_task_protocol as ltp
    import task_envelope
    parsed = task_envelope.attested_task_headers(task_text, workspace)
    verdict = may_act(parsed.headers)
    if verdict["ok"]:
        return answer(kind, verb, name, verdict["source"], workspace, repo, run)
    if verdict["why"] == "cards":
        return 3, NOT_HERE
    _reply, words = ltp.split_reply_context(ltp.sender_words(parsed))

    def model_name() -> str:
        import switch_card_intercept
        return switch_card_intercept.model_name(workspace, repo, run)
    return 0, refusal(verdict, kind, verb, words, model_name)


# ── how a switch ended, told where it was asked ───────────────────────────────────────────────────

def say(workspace: Path, room: str, body: str, operation_id: str = "", now=time.time) -> Optional[dict]:
    """A card script's post to a `text:` address, as one proactive message on that bridge; None for a
    room (the script posts its card). The answer has a room post's shape, with no event."""
    if not is_address(room):
        return None
    if operation_id.endswith(ANSWERED_BY_TASK):
        return {"status": "posted", "event_id": ""}
    import proactive_routing
    import result_publish
    name = proactive_routing.proactive_filename(f"switch-{int(now() * 1000)}", room[len(TEXT):])
    try:
        result_publish.publish_text(Path(workspace) / "results" / name, body.rstrip("\n") + "\n")
    except result_publish.PublishedUnconfirmed:
        pass
    except OSError as e:
        return {"status": "failed", "why": f"the message could not be written ({type(e).__name__})"}
    return {"status": "posted", "event_id": ""}


def main(argv=None, *, run=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--task-file", required=True)
    ap.add_argument("--workspace", default=None)
    ap.add_argument("--repo", default=str(_REPO))
    ap.add_argument("kind", choices=KINDS)
    ap.add_argument("verb", nargs="?", default="show", choices=VERBS)
    ap.add_argument("name", nargs="*")
    a = ap.parse_args(argv)
    if a.workspace:
        ws = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    try:
        text = Path(a.task_file).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        print(f"switch-command: the task file is unreadable ({type(e).__name__})", file=sys.stderr)
        return 2
    code, words = command(text, a.kind, a.verb, " ".join(a.name).strip(), ws, Path(a.repo), run)
    print(words, file=sys.stderr if code == 3 else sys.stdout, flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
