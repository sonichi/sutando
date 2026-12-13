#!/usr/bin/env python3
"""Ask the owner a question he will actually see, and record it.

Usage:
  python3 scripts/ask-owner.py "Merge #123 despite the absent CLA check?" \
      [--context "why it is blocked"] [--urgency live|durable] \
      [--task-file <workspace>/tasks/task-<id>.txt] \
      [--default "merge it" --reason "CI is green" --option "Hold=wait for the CLA"] \
      [--priority High|Medium|Low] [--unless-open] [--store-adapter <path>]

The ask belongs to the store adapter an installed skill declares, resolved here across the
installed roots (src/skill_roots.py; --store-adapter overrides): with --task-file it routes
the question to that task's own conversation, records it as a row of the owner's room
database, holds it in the workspace outbox while the room is unreachable, and reminds.
With --default and/or --option, a question bound for AG2 Space is asked as a decision card
(one button per choice) instead of text; the owner's click comes back as a `hitl_click: true`
task, and `python3 src/pending_questions_reader.py clicks` hands it to the core.
A question whose own text lists its choices ("1. … 2. …") without --option or --default is
refused (exit 2, nothing sent): the owner would get text with nothing to press.
A question or --context that mentions a flaky test is refused (exit 3, nothing sent): a flaky
test goes to its author, through scripts/flaky-to-author.py, not to the owner. The exception is a
question that cites that flake's tracker (a github.com issue URL or OWNER/NAME#N), which GitHub
says is an open, assigned issue whose flaky key (src/flaky_key.py) names the test file and scenario
the question names; every Actions run the question cites must be recorded on it.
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
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(REPO / "src"))
import pending_questions_reader as reader  # noqa: E402
from local_record import RecordDir, iso, new_name, write_text_whole
from proactive_routing import proactive_filename, proactive_worker
from result_publish import worker_published_path
from result_markers import neutralize_markers
from flaky_key import read_key, runs_in
from skill_roots import declared
from util_paths import host_label

RECORDS = "ask-owner"
# A line that starts a listed choice: "1." "2)" "A)" "(b)" "Option A:".
_CHOICE = re.compile(r"^\s*(?:\(?(?:\d{1,2}|[A-Za-z])[.)]|option\s+\w+\s*[:.)-])\s+\S", re.I)

_FLAKY = re.compile(r"\bflak(?:y|ey|e|es|ed|iness)\b", re.I)
_ISSUE_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")
_ISSUE_REF = re.compile(r"(?<![\w/.-])([\w.-]+/[\w.-]+)#(\d+)\b")
FLAKY_FIX = ("python3 scripts/flaky-to-author.py --repo <owner/name> --test-file <path> "
             "--scenario <name> --run <url>")


def mentions_flaky(*texts) -> bool:
    return any(_FLAKY.search(t or "") for t in texts)


def cited_issues(*texts) -> list:
    """(repo, number) per issue URL or OWNER/NAME#N in the texts, first seen first."""
    found = []
    for t in texts:
        for m in list(_ISSUE_URL.finditer(t or "")) + list(_ISSUE_REF.finditer(t or "")):
            ref = (m.group(1), int(m.group(2)))
            if ref not in found:
                found.append(ref)
    return found


def gh_json(path: str):
    """GitHub's answer for one API path; raises when GitHub cannot say."""
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh rc={p.returncode} {p.stderr.strip()[:120]}")
    return json.loads(p.stdout)


def _names(text: str, word: str) -> bool:
    return re.search(rf"(?<![\w./-]){re.escape(word)}(?![\w-])", text) is not None


def tracker_problem(repo: str, number: int, text: str) -> str:
    """Why issue repo#number is not the open, assigned tracker of the flake `text` asks about."""
    issue = gh_json(f"repos/{repo}/issues/{number}")
    if "pull_request" in issue:
        return "is a pull request"
    if issue.get("state") != "open":
        return "is not open"
    if not [a for a in issue.get("assignees") or [] if (a or {}).get("login")]:
        return "has no assignee"
    key = read_key(issue.get("body") or "")
    if key is None:
        return "is not a flaky-to-author tracker (no flaky key)"
    if key["repo"].lower() != repo.lower():
        return "has a key for another repo"
    if not (_names(text, key["scenario"]) and _names(text, key["file"])):
        return (f"tracks {key['scenario']} in {key['file']}, and the question does not name "
                "that scenario and file")
    asked = runs_in(text, repo)
    if asked:
        comments = gh_json(f"repos/{repo}/issues/{number}/comments?per_page=100")
        seen = runs_in("\n".join([issue.get("body") or ""] +
                                 [(c or {}).get("body") or "" for c in comments or []]), repo)
        missing = [r for r in asked if r not in seen]
        if missing:
            return f"does not record the run {missing[0]}"
    return ""


def flaky_refusal(question: str, context) -> str:
    """Why this flaky-test question may not go to the owner, or "" when it may."""
    if not mentions_flaky(question, context):
        return ""
    text = f"{question or ''}\n{context or ''}"
    refs = cited_issues(question, context)
    problems = []
    for repo, number in refs:
        try:
            why = tracker_problem(repo, number, text)
        except Exception as e:  # noqa: BLE001 — an unanswered check refuses, it never passes
            why = f"could not be checked ({type(e).__name__})"
        if not why:
            return ""
        problems.append(f"{repo}#{number} {why}")
    why = "; ".join(problems) if problems else "the question cites no flaky issue"
    return (f"ask-owner: a flaky test goes to its author, not to the owner, and {why}. "
            f"Run {FLAKY_FIX} ; it files or finds the issue assigned to the author and prints the ask "
            "for their agent. Cite that issue, with its test file and scenario, only if the owner is "
            "still needed. Nothing was sent.")


def listed_choices(question: str) -> int:
    """How many lines of the question start a listed choice; --context is never counted, since
    numbered reasons or evidence there offer no choice."""
    return sum(1 for line in (question or "").splitlines() if _CHOICE.match(line))


def _option(text: str):
    label, sep, consequence = text.partition("=")
    if not sep or not label.strip():
        raise argparse.ArgumentTypeError("an option is 'Label=what it does'")
    return label.strip(), consequence.strip()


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
    title = " ".join(neutralize_markers(question).split())[:120]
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Send a pending question to the owner and record it.")
    ap.add_argument("question")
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
    ap.add_argument("--priority", choices=("High", "Medium", "Low"), default="Medium")
    ap.add_argument("--unless-open", action="store_true",
                    help="file nothing when an open question already has this title")
    ap.add_argument("--store-adapter", default=None,
                    help="a store adapter file; default: the one an installed skill declares")
    ap.add_argument("--workspace", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if not args.question.strip():
        print("ask-owner: the question is empty", file=sys.stderr)
        return 2
    if not args.default and not args.option and listed_choices(args.question) >= 2:
        print("ask-owner: the question lists choices but gives none as --option, so the owner would get "
              "text with nothing to press; pass each as --option 'Label=what it does' (and --default "
              "for the one you propose). Nothing was sent.", file=sys.stderr)
        return 2
    refusal = flaky_refusal(args.question, args.context)
    if refusal:
        print(refusal, file=sys.stderr)
        return 3
    if args.workspace:
        ws = Path(args.workspace)
    else:
        from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
        ws = resolve_workspace(migrate=False)
    mod, why = reader._adapter(declared(reader.DECLARATION, ws, override=args.store_adapter))
    if mod is None or not hasattr(mod, "ask_owner"):
        why = why if mod is None else f"adapter {why} has no ask_owner"
        print(f"ask-owner: NO STORE ({why}); the owner is asked, and nothing holds the question — "
              "ask by hand if he does not answer", file=sys.stderr)
        print("\n".join(ask_without_store(args.question, args.context, ws, why, args.default,
                                           args.reason, args.option)))
        return 0
    dup = reader.open_duplicate(ws, args.question, mod) if args.unless_open else None
    if dup is not None:
        print(f"already open: [{dup.get('ask_id')}] {dup.get('title')} — not filed again")
        return 0
    kw = dict(context=args.context, urgency=args.urgency, task_file=args.task_file, workspace=ws,
              default_action=args.default, reason=args.reason, options=args.option, priority=args.priority)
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
