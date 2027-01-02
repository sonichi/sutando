#!/usr/bin/env python3
"""Ask the owner a question he will actually see, and record it.

Usage:
  python3 scripts/ask-owner.py "Merge #123 despite the absent CLA check?" \
      [--context "why it is blocked"] [--urgency live|durable] \
      [--task-file <workspace>/tasks/task-<id>.txt] \
      [--default "merge it" --reason "CI is green" --option "Hold=wait for the CLA" \
       --acts-on-answer self] \
      [--kind merge --pr <link> --changes "so that <after>, instead of <before>" \
       --code "<part>: <before> -> <after>" --code-short "<the main parts>" \
       --users-get-it "next release" --work-together "<why>"] \
      [--kind other] [--moot-when <trigger>] [--priority High|Medium|Low] [--unless-open] [--store-adapter <path>] [--question-gate <path>]
  python3 scripts/ask-owner.py --asked <ask-id> --question-id <question_id>
  python3 scripts/ask-owner.py --not-asked <ask-id> --why "<the error>"

The ask belongs to the store adapter an installed skill declares, resolved here across the
installed roots (src/skill_roots.py; --store-adapter overrides): with --task-file it routes
the question to that task's own conversation, records it as a row of the owner's room
database, holds it in the workspace outbox while the room is unreachable, and reminds.
With --default and/or --option, a question bound for AG2 Space is asked as a decision card
(one button per choice) instead of text; the owner's click comes back as a `hitl_click: true`
task, and `python3 src/pending_questions_reader.py clicks` hands it to the session that
asked. For an owner-tier task from the owner's own AG2 Space DM served with turn context, it is a
room question instead,
for any agent: the row is written, and the report gives the exact `room.question.ask` call for
the asking agent to make through its own MCP tool, then `--asked` (or `--not-asked`, which asks
it as text). Its answer is a new turn of that task, and `pending_questions_reader.py answered`
closes the row.
A question whose own text lists its choices ("1. … 2. …") without --option or --default is
refused (exit 2, nothing sent): the owner would get text with nothing to press.
--acts-on-answer says who acts on the answer: self, or the id of the agent that will. Naming another
agent is refused with exit 5 and nothing is sent or recorded: that agent cannot verify an answer
given in this conversation, so it must send the card itself, in its own conversation with the owner.
It is optional for now: a card without it is sent as before, with a one-line reminder on stderr.
Installed skills may each declare an `owner_question_gate` (skills/MANIFEST.md); every one runs, and a
question any of them refuses is not sent or recorded, each reason goes to stderr and the exit is 3,
which callers that pass the code on see. A gate that is configured but cannot run (any declaration
with its script missing, a load failure, or it raises) holds the question: nothing is sent or
recorded and the exit is 4, retryable once the gate is fixed. With no skill declaring a gate, nothing
changes. --question-gate adds one more gate; it never replaces a declared one. A gate whose `refusal` takes a third argument also gets the whole card: the choices, the
reason, and what --kind, --changes, --code, --code-short, --users-get-it, --work-together and --acts-on-answer say. --kind merge marks
a card that asks to merge a pull request. Ask as soon as the change exists, in parallel with its
reviews, and say on the card that it merges only once approved. The apps show a card's first line and what
Approve's line above the buttons says, and fold everything else behind "Details". So --changes, what the owner or a
user notices, becomes part of the question, and --code-short, after the size read from GitHub, stands above the
buttons. Each --code stands first under Details. A merge ask without them, or whose question would not be shown
whole, is refused (exit 3). --users-get-it says when
users get the change and --work-together why several pull requests share the card; both are shown as
lines after the context.
--moot-when says what makes the question pointless (src/state_triggers.py: pr:OWNER/REPO#N:merged|closed|deployed,
time:<ISO with offset>, reply:<room>/<@agent>). Once it happens the question closes by itself, with the reason on
the card, unless the owner answered first, and whoever asked is told. A --kind merge card has one by default:
every pull request it is about was merged or closed.
Otherwise it exits 0 after a non-empty question: every failure is printed, never raised. With
--unless-open, a question whose title matches one the store holds open is reported
(`already open: [<id>]`) and not filed again, so a carried list can be filed without doubling rows.

With no adapter this entry does only what core can: it queues the question to the
owner's DM on the bridge he was last active on, listing any --default/--option choices as text
(the proactive path; --task-file and the
routing it implies need the skill) and keeps one generic local record of the ask under
`<workspace>/state/ask-owner/`, which nothing lists, counts, closes or reminds — the
report says so.
"""
import argparse
import importlib.util
import inspect
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(REPO / "src"))
import pending_questions_reader as reader  # noqa: E402
import state_triggers  # noqa: E402
from hitl import held
from local_record import RecordDir, iso, new_name, write_text_whole
from proactive_routing import proactive_filename, proactive_worker
from result_publish import worker_published_path
from result_markers import neutralize_markers
from skill_roots import declared, declared_scripts, declared_values, skill_roots
from util_paths import host_label
from watched_tasks import REFUSED as ONLY_READ, file_only_read

RECORDS = "ask-owner"
GATE = "owner_question_gate"
PLACEHOLDER = "so that <after>, instead of <before>"
CODE_PLACEHOLDER = "<part>: <before> -> <after>"
LINE_MAX = 220  # what fits in the question before it is hard to read on a phone
NO_CHANGES = (f"it does not say what is different. Pass --changes \"{PLACEHOLDER}\", filled in: the rest of the "
              "question, saying what the owner or a user notices, for example --changes \"so that a sync takes 60 "
              "seconds, instead of 90\". If nobody notices anything yet, say that: --changes \"which nobody notices "
              "yet and which prepares faster syncs\"")
NO_CODE = (f"it does not say what changes in the code. Pass --code \"{CODE_PLACEHOLDER}\" once for each main file or "
           "part, for example --code \"sync.py: reads each folder once per file -> reads each folder once\"")
NO_SHORT = ("it has no short form of the code changes. Pass --code-short with the one to three most important parts, for "
            "example --code-short \"sync.py now reads each folder once.\" It stands above the buttons, after the size")
# "part: before -> after", on one line, with something in each place.
_CODE = re.compile(r"[^\n]*?\S[^\n]*?[:：]\s*\S[^\n]*?(?:->|→)\s*\S[^\n]*")
_ENDS = "?？.。!！ "
_PR = re.compile(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)(?:/pull/|#)(\d+)(?:[/?#].*)?")
_SIZED = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+): ", re.M)  # the line of code_list that names a pull request
READ_LIMIT_S = 5.0  # the owner's card waits for this read
# A line that starts a listed choice: "1." "2)" "A)" "(b)" "Option A:".
_CHOICE = re.compile(r"^\s*(?:\(?(?:\d{1,2}|[A-Za-z])[.)]|option\s+\w+\s*[:.)-])\s+\S", re.I)


class GateUnavailable(RuntimeError):
    """The owner-question gate is configured but cannot run; the question waits until it can."""


def resolve_gates(ws: Path, override=None) -> list:
    """Every question gate's script, in skill order, then `override` when given: it adds a gate and
    never replaces one. [] when there is none. Every declaration counts: one whose script is missing
    or outside its skill raises GateUnavailable, even when another declaration works."""
    if override and not Path(override).is_file():
        raise GateUnavailable(f"--question-gate {override} is not a file")
    roots = skill_roots(ws)
    usable = declared_scripts(GATE, roots)
    broken = sorted({name for name, _ in declared_values(GATE, roots)} - {name for name, _ in usable})
    if broken:
        raise GateUnavailable(f"{', '.join(broken)} declares {GATE} but its script is missing or "
                              "outside the skill (an incomplete install)")
    return [script for _, script in sorted(usable)] + ([Path(override)] if override else [])


def _takes_card(fn) -> bool:
    params = list(inspect.signature(fn).parameters.values())
    return len(params) >= 3 or any(p.kind is p.VAR_POSITIONAL for p in params)


def gate_refusal(question: str, context, script, card=None) -> str:
    """Why the gate at `script` refuses, or "" when it does not or there is none; a gate that fails
    to load or raises is GateUnavailable, never an allow."""
    if script is None:
        return ""
    try:
        spec = importlib.util.spec_from_file_location("owner_question_gate", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if _takes_card(mod.refusal):
            return str(mod.refusal(question, context, dict(card or {})) or "")
        return str(mod.refusal(question, context) or "")
    except Exception as e:  # noqa: BLE001 — any failure of a configured gate holds the question
        raise GateUnavailable(f"{script} failed ({type(e).__name__}: {e})") from e


def gate_refusals(question: str, context, scripts, card=None) -> list:
    """Each gate's refusal, in order; every gate runs, so one answer names everything to fix."""
    return [r for r in (gate_refusal(question, context, s, card) for s in scripts) if r]


def asked_line(question: str, changes) -> str:
    """The question with what changes in the same sentence: the apps fold whatever stands below it."""
    question, changes = question.strip(), (changes or "").strip().lstrip(",， ").rstrip(_ENDS)
    if not changes:
        return question
    comma, end = ("，", "？") if question.endswith("？") else (", ", "?")
    return question.rstrip(_ENDS) + comma + changes + end


def line_problem(line: str) -> str:
    """Why the owner would not see the whole question before opening "Details", or ""."""
    seen, length = held.headline(line), held.units(line)
    why = ("it has a line break" if len(line.splitlines()) > 1 else
           f"it is {length} characters long, and the most is {LINE_MAX}" if length > LINE_MAX else
           f"the apps show it only up to \u201c{seen}\u201d" if seen != line else "")
    return why and (f"the owner would not see the whole question: {why}. It is \u201c{line}\u201d. Make the question and "
                    f"--changes one sentence of at most {LINE_MAX} characters, and put links and the rest into --context; "
                    "for example: Merge #12, so that a sync takes 60 seconds, instead of 90?")


def pulls_size(refs, pulls) -> str:
    """The size of the change as GitHub counts it, never as the asker does."""
    if not refs or not all(pulls):
        return "size couldn't be read"
    files, added, removed = (sum(p[k] for p in pulls) for k in ("files", "added", "removed"))
    many = f" in {len(refs)} pull requests" if len(refs) > 1 else ""
    return f"{files:,} file{'' if files == 1 else 's'}, +{added:,} -{removed:,}{many}"


def code_note(size: str, short: str) -> str:
    """The line above the buttons, all an owner sees of the code without a tap."""
    return f"Code: {size}. {short.strip().rstrip('.')}. All parts under Details."


def code_list(code, refs, pulls) -> str:
    """Every code change, and each pull request's size: whole, for the text and for "Details"."""
    sizes = [f"{repo}#{n}: {pulls_size([(repo, n)], [p])}" for (repo, n), p in zip(refs, pulls)]
    return "\n".join(["What changes in the code:", *(f"- {c.strip()}" for c in code), *sizes])


def merge_problems(args) -> list:
    """What a merge card lacks, by its form only: every part, and a question that is shown whole."""
    out = []
    if (args.changes or "").strip() in ("", PLACEHOLDER):
        out.append(NO_CHANGES)
    bad = [c for c in args.code if not _CODE.fullmatch(c.strip()) or c.strip() == CODE_PLACEHOLDER]
    if bad or not args.code:
        out.append(NO_CODE + (f". This one has another form: \u201c{bad[0]}\u201d" if bad else ""))
    if not (args.code_short or "").strip():
        out.append(NO_SHORT)
    elif len(args.code_short.strip().splitlines()) > 1:
        out.append("--code-short has a line break: make it one line")
    if not args.pr:
        out.append("it names no pull request. Pass --pr <link> for each one; the size of the change is read from it")
    if args.option and not (args.default or "").strip():
        out.append("it has no Approve button, which carries the code changes. Pass --default with what Approve does")
    return out


def note_problem(note: str) -> str:
    over = held.units(note) - held.CLIENT_LINE_MAX
    return (f"--code-short is {over} characters too long: with the size, the line above the buttons is at most "
            f"{held.CLIENT_LINE_MAX} characters, and the apps drop a longer one. The line is \u201c{note}\u201d"
            if over > 0 else "")


def refused(problems: list) -> str:
    return "\n".join(["ask-owner: this card can't go out like this. Nothing was sent or recorded. Change this, then "
                      "ask again:", *(f"- {p}." for p in problems)])


def shown_context(context, users_get_it=None, work_together=None, code=""):
    """The context the owner reads: the code changes, the caller's own, then one line per other card field."""
    lines = [(context or "").strip()]
    if code:
        lines.insert(0, code + ("\n" if lines[0] else ""))
    if (users_get_it or "").strip():
        lines.append(f"Users get it: {users_get_it.strip()}")
    if (work_together or "").strip():
        lines.append(f"These work together: {work_together.strip()}")
    return "\n".join(x for x in lines if x) or context


def listed_choices(question: str) -> int:
    """How many lines of the question start a listed choice; --context is never counted, since
    numbered reasons or evidence there offer no choice."""
    return sum(1 for line in (question or "").splitlines() if _CHOICE.match(line))


def _option(text: str):
    label, sep, consequence = text.partition("=")
    if not sep or not label.strip():
        raise argparse.ArgumentTypeError("an option is 'Label=what it does'")
    return label.strip(), consequence.strip()


def _pr(text: str):
    m = _PR.fullmatch(text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"not a pull request: {text!r}; use its full link or owner/repo#N")
    return m[1], int(m[2])


def _trigger(text: str) -> str:
    try:
        return state_triggers.parse(text).text
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def moot_when(args) -> list:
    """The triggers that close this question by itself: the one given, else a merge card's pull requests."""
    if args.moot_when:
        return [args.moot_when]
    return [f"pr:{repo}#{number}:closed" for repo, number in dict.fromkeys(args.pr)] if args.kind == "merge" else []


def read_pulls(refs, limit: float = READ_LIMIT_S) -> list:
    """`files`, `added` and `removed` of each (repo, number), or {} where GitHub doesn't say. All are read at
    once, so that the whole read takes about `limit` seconds at most."""
    def read(ref) -> dict:
        try:
            out = subprocess.run(
                ["gh", "api", f"repos/{ref[0]}/pulls/{ref[1]}", "--jq",
                 "{files: .changed_files, added: .additions, removed: .deletions}"],
                capture_output=True, text=True, timeout=limit)
            found = json.loads(out.stdout) if out.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}
        return found if isinstance(found, dict) and all(
            isinstance(found.get(k), int) for k in ("files", "added", "removed")) else {}

    with ThreadPoolExecutor(max_workers=max(len(refs), 1)) as pool:
        return list(pool.map(read, refs))


def same_question(question: str, refs, item: dict) -> bool:
    """An open card with this question: with nothing added, or about the same pull requests with its change in
    any words. The pull requests must match, or "Merge #1?" would be taken for "Merge #1, #2 and #3?"."""
    def words(text):
        return " ".join((text or "").split()).casefold()
    title, stem = words(item.get("title")), words(question).rstrip(_ENDS)
    there = {(repo.casefold(), int(n)) for repo, n in _SIZED.findall(item.get("body") or "")}
    return title == words(question) or bool(refs) and there == {(repo.casefold(), n) for repo, n in refs} and (
        title.startswith((stem + ",", stem + "，")))


def _asker(name: str, ws: Path):
    try:
        import connections  # noqa: PLC0415 — heavy loader
        return connections.proactive_author_agent(name, ws)
    except Exception:  # noqa: BLE001 — a missing asker never blocks the ask
        return None


def _speaker(name, ws: Path) -> str:
    try:
        import connections  # noqa: PLC0415 — heavy loader
        return connections.proactive_author_phrase(name, host_label(), ws)
    except Exception:  # noqa: BLE001 — an unreadable name never blocks the ask
        return f"a worker on {host_label()}" if proactive_worker(name or "") else f"the {host_label()} core"


def text_choices(default, options) -> list:
    """(label, what) per choice a card would offer: Approve first carrying a proposed default."""
    opts = [(a.strip(), b.strip()) for a, b in options or () if a.strip()]
    if (default or "").strip():
        opts = [("Approve", default.strip())] + [o for o in opts if o[0].lower() != "approve"]
    return opts


def ask_without_store(question: str, context, ws: Path, why: str, default=None, reason=None,
                      options=()) -> list:
    """Core's part alone: the DM through the proactive path, then one generic local record.
    Returns the report lines; nothing raises past here."""
    from workspace_default import status_path  # noqa: PLC0415 — heavy loader
    name = new_name("ask")
    title = " ".join(neutralize_markers(question).split())[:240]
    lines = [f"recorded: NO STORE — {why}; nothing lists, counts, closes or reminds this question"]
    queued, send_error, asker, target = None, None, None, None
    try:
        target = worker_published_path(ws / "results" / proactive_filename(name, None), workspace=ws)
    except Exception as e:  # noqa: BLE001 — reported below; the record still says it was asked
        send_error = f"{type(e).__name__}: {e}"
    speaker = neutralize_markers(_speaker(target.name if target else None, ws))
    body = f"[dm-only]\nQuestion for you from {speaker} — it needs your word:\n\n" \
           f"{neutralize_markers(question).strip()}\n"
    if context and context.strip():
        body += f"\n{neutralize_markers(context).strip()}\n"
    choices = text_choices(default, options)
    if choices:
        if (reason or "").strip() and (default or "").strip():
            body += f"\nWhy Approve: {neutralize_markers(reason).strip()}\n"
        body += "\n" + "".join(f"- {neutralize_markers(label)}: {neutralize_markers(what)}\n" if what
                               else f"- {neutralize_markers(label)}\n" for label, what in choices)
        body += "\nReply here with the one you choose.\n"
    else:
        body += "\nReply here.\n"
    if target is not None:
        try:
            asker = _asker(target.name, ws)
            queued = write_text_whole(target, body)  # a drain claims it on sight
            lines.append(f"sent: queued owner-dm (last-active bridge) via results/{queued.name} "
                         "(a bridge drain delivers it; nothing re-raises it without the skill)")
        except Exception as e:  # noqa: BLE001 — the record below still says it was asked
            send_error = f"{type(e).__name__}: {e}"
    if queued is None:
        lines.append(f"sent: FAILED — {send_error} (ask by hand)")
    try:
        p = RecordDir(status_path(RECORDS, ws)).write(name, {
            "id": name, "title": title, "body": body, "created": iso(),
            "queued": queued.name if queued else None, "error": send_error, "asked_by": asker})
        lines.append(f"record: {p}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"record: FAILED — {type(e).__name__}: {e} (NOT recorded anywhere; ask by hand)")
    return lines


def _workspace(args) -> Path:
    if args.workspace:
        return Path(args.workspace)
    from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
    return resolve_workspace(migrate=False)


def follow_up(ap, args) -> int:
    """--asked / --not-asked: what became of a room question this command handed to its asker."""
    if bool(args.asked) == bool(args.not_asked):
        ap.error("give one of --asked or --not-asked")
    if args.asked and not args.question_id:
        ap.error("--asked needs --question-id")
    ws = _workspace(args)
    mod, why = reader._adapter(declared(reader.DECLARATION, ws, override=args.store_adapter))
    hook = "room_question_linked" if args.asked else "room_question_failed"
    if mod is None or not hasattr(mod, hook):
        print(f"ask-owner: not recorded — {why if mod is None else f'adapter {why} has no {hook}'}", file=sys.stderr)
        return 1
    try:
        out = (mod.room_question_linked(ws, args.asked, args.question_id) if args.asked
               else mod.room_question_failed(ws, args.not_asked, args.why or ""))
    except (LookupError, ValueError) as e:
        print(f"ask-owner: {e}; nothing changed", file=sys.stderr)
        return 1
    if args.not_asked and out["verdict"] != "text":
        print(f"ask-owner: [{args.not_asked}] not asked as text: {out['message']}",
              file=sys.stdout if out["verdict"] == "linked" else sys.stderr)
        return 0 if out["verdict"] == "linked" else 1
    if args.asked:
        print(f"linked: [{args.asked}] is room question {args.question_id} in {out['where']}; its answer comes "
              "back as a new turn of the task: run `python3 src/pending_questions_reader.py answered "
              "--task-file <that task>`")
    else:
        print("\n".join(mod.report_lines({"record": out.get("outbox") and f"outbox {out['outbox']}", **out})))
    if out.get("db_error"):
        print(f"room database: {out['db_error']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Send a pending question to the owner and record it.")
    ap.add_argument("question", nargs="?", default="")
    ap.add_argument("--context", default=None, help="one or two lines of why; choices go in --option")
    ap.add_argument("--urgency", choices=("live", "durable"), default="live",
                    help="live also fires the macOS notification; durable sends and records only")
    ap.add_argument("--task-file", default=None,
                    help="the task being worked: its source/channel is where the question goes")
    ap.add_argument("--default", "--default-action", dest="default", default=None,
                    help="the action taken on Approve")
    ap.add_argument("--reason", default=None, help="why that is the proposed default")
    ap.add_argument("--option", action="append", type=_option, default=[],
                    help="'Label=what it does', repeatable; Approve is always listed first")
    ap.add_argument("--acts-on-answer", metavar="self|AGENT_ID", default=None,
                    help="who acts on the answer: self, or another agent's id (refused, exit 5)")
    ap.add_argument("--kind", choices=("merge", "other"), default=None,
                    help="merge: this card asks to merge a pull request, and needs --pr, --changes, --code and --code-short; ask as soon as the change exists, in "
                         "parallel with its reviews, and say on the card that it merges only once approved. "
                         "other: it does not")
    ap.add_argument("--changes", metavar="CLAUSE", default=None,
                    help="needed with --kind merge: what the owner or a user NOTICES, before and after, as the rest of "
                         "the question: 'so that <after>, instead of <before>'. Not how it is built, why it was made or "
                         "whether tests pass. If nobody notices anything yet, say so: 'which nobody notices yet and "
                         "which prepares <what>'. It stands in the question itself, since the apps fold the rest")
    ap.add_argument("--code", action="append", default=[], metavar="'PART: BEFORE -> AFTER'",
                    help="needed with --kind merge, once for each main file or part: what changes in the code, in plain "
                         "words. All of them stand under Details")
    ap.add_argument("--code-short", metavar="TEXT", default=None,
                    help="needed with --kind merge: the one to three most important code changes, short. It stands above "
                         f"the buttons after the size, which is read from GitHub; at most {held.CLIENT_LINE_MAX} characters with it")
    ap.add_argument("--users-get-it", default=None,
                    help="when users get the change, e.g. 'live on merge', 'next release'")
    ap.add_argument("--work-together", metavar="WHY", default=None,
                    help="why more than one pull request shares this card")
    ap.add_argument("--pr", action="append", type=_pr, default=[], metavar="LINK",
                    help="needed with --kind merge: the pull request, its full link or owner/repo#N; repeat it when "
                         "several share the card. The size of the change is read from it")
    ap.add_argument("--moot-when", type=_trigger, default=None, metavar="TRIGGER",
                    help="close the question by itself, unless it is answered first, once this happens: "
                         "pr:OWNER/REPO#N:merged|closed|deployed, time:<ISO with offset>, or reply:<room>/<@agent>; "
                         "a --kind merge card closes when its pull request is merged or closed")
    ap.add_argument("--priority", choices=("High", "Medium", "Low"), default="Medium")
    ap.add_argument("--unless-open", action="store_true",
                    help="file nothing when an open question already has this title; a merge ask needs all its "
                         "parts even then")
    ap.add_argument("--store-adapter", default=None,
                    help="a store adapter file; default: the one an installed skill declares")
    ap.add_argument("--asked", metavar="ASK_ID", default=None,
                    help="the room question this ask printed was posted; with --question-id")
    ap.add_argument("--question-id", default=None, help="the question_id room.question.ask returned")
    ap.add_argument("--not-asked", metavar="ASK_ID", default=None,
                    help="the room question could not be posted; with --why; asks it as text instead")
    ap.add_argument("--why", default=None, help="why the room question could not be posted")
    ap.add_argument("--question-gate", default=None,
                    help="one more question-gate file, run after every one an installed skill declares")
    ap.add_argument("--workspace", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.asked or args.not_asked:
        return follow_up(ap, args)
    if not args.question.strip():
        print("ask-owner: the question is empty", file=sys.stderr)
        return 2
    if not args.default and not args.option and listed_choices(args.question) >= 2:
        print("ask-owner: the question lists choices but gives none as --option, so the owner would get "
              "text with nothing to press; pass each as --option 'Label=what it does' (and --default "
              "for the one you propose). Nothing was sent.", file=sys.stderr)
        return 2
    acts = (args.acts_on_answer or "").strip()
    if acts and acts != "self":
        print(f"ask-owner: {acts} acts on the answer, so {acts} must send this card itself, in its own "
              "conversation with the owner. Nothing was sent or recorded.", file=sys.stderr)
        return 5
    if (args.default or args.option) and not acts:
        print("ask-owner: this card is for something you will do yourself; if another agent will act on the "
              "answer, stop: that agent must ask (say which with --acts-on-answer self|<agent id>).", file=sys.stderr)
    ws = _workspace(args)
    if args.task_file and file_only_read(args.task_file) is not False:
        print(f"ask-owner: {ONLY_READ}.", file=sys.stderr)
        return 3
    card = {"default": args.default, "reason": args.reason, "options": list(args.option),
            "kind": args.kind, "changes": args.changes, "code": list(args.code),
            "code_short": args.code_short, "users_get_it": args.users_get_it, "work_together": args.work_together,
            "acts_on_answer": acts}
    try:
        refusals = gate_refusals(args.question, args.context, resolve_gates(ws, args.question_gate), card)
    except GateUnavailable as e:
        print(f"ask-owner: QUESTION GATE UNAVAILABLE: {e}. Nothing was sent or recorded; fix or "
              "reinstall the skill that declares it, then ask again.", file=sys.stderr)
        return 4
    asked = args.question.strip()
    args.question = asked_line(asked, args.changes)
    problems = merge_problems(args) if args.kind == "merge" else []
    if (args.changes or "").strip():
        problems += filter(None, [line_problem(args.question)])
    if problems:
        refusals.append(refused(problems))
    if refusals:
        print("\n".join(refusals), file=sys.stderr)
        return 3
    pulls = read_pulls(args.pr) if args.kind == "merge" else []
    note = code_note(pulls_size(args.pr, pulls), args.code_short) if args.kind == "merge" else ""
    if note_problem(note):
        print(refused([note_problem(note)]), file=sys.stderr)
        return 3
    args.context = shown_context(args.context, args.users_get_it, args.work_together,
                                 code_list(args.code, args.pr, pulls) if args.kind == "merge" else "")
    mod, why = reader._adapter(declared(reader.DECLARATION, ws, override=args.store_adapter))
    if mod is None or not hasattr(mod, "ask_owner"):
        why = why if mod is None else f"adapter {why} has no ask_owner"
        print(f"ask-owner: NO STORE ({why}); the owner is asked, and nothing holds the question — "
              "ask by hand if he does not answer", file=sys.stderr)
        print("\n".join(ask_without_store(args.question, args.context, ws, why, args.default,
                                           args.reason, args.option)))
        return 0
    dup = (reader.open_duplicate(ws, args.question, mod, lambda item: same_question(asked, args.pr, item))
           if args.unless_open else None)
    if dup is not None:
        print(f"already open: [{dup.get('ask_id')}] {dup.get('title')} — not filed again")
        return 0
    kw = dict(context=args.context, urgency=args.urgency, task_file=args.task_file, workspace=ws,
              default_action=args.default, reason=args.reason, options=args.option, priority=args.priority)
    if note:
        kw["approve_note"] = note
    overtaken = moot_when(args)
    if overtaken and "moot_when" in inspect.signature(mod.ask_owner).parameters:
        kw["moot_when"] = overtaken
    elif overtaken:
        print("ask-owner: this store cannot close a question by itself; close it when it is overtaken", file=sys.stderr)
    store, where = mod.room_store(ws)
    if store is None:
        print(f"room database: not used ({where}); the question is held in the outbox")
    out = mod.ask_owner(args.question, store=store, **kw)
    lines = mod.report_lines(out)
    if out.get("outbox") and out.get("db_error"):
        print(f"ask-owner: ROOM DATABASE WRITE FAILED ({out['db_error']}); the question is held in "
              f"{out['outbox']} until the next reconcile", file=sys.stderr)
    elif out.get("outbox"):
        print(f"ask-owner: the row landed but its history was not committed ({out.get('history_error')}); "
              f"the question stays held in {out['outbox']} until the next reconcile", file=sys.stderr)
    elif out.get("record") is None:
        print(f"ask-owner: NOT RECORDED ({out.get('db_error')}); the owner is asked but nothing holds the "
              "question — ask by hand if he does not answer", file=sys.stderr)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
